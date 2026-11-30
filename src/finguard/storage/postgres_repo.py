# -*- coding: utf-8 -*-
"""postgres 适配器（切片 9.8 · 生产形态存储）。

**为什么现在做**：切片 9.0 的 ``Repository`` 是 SQLite 形态（标准库自带、
零安装），适合本机 16GB / 无 GPU 的演示环境；但 PRD 第 9 章与 GATE-8 都要求
「生产形态可用多进程并发写入 + 独立数据库实例」。本模块补上这一形态，
**并刻意不动 SQLite 主路径一行**——演示环境继续零依赖跑。

**设计口径（评审会盯的几点，写在前面）**

1. **同一套接口，两个方言**。``PostgresRepository`` 与 ``Repository`` 暴露
   **完全相同的方法**（含 ``_lock``），所以 ``SqliteEventLog``、切片 6 的
   ``ReplayEngine``、切片 9.0 的 ``ApiApp`` **一行都不用改**——
   换库只换构造函数。
2. **SQL 重复是刻意的取舍**。SQLite 与 postgres 的 DDL、upsert 语法、
   只追加触发器写法差别太大，硬抽一层「方言抽象」会把两条路径都写坏。
   代价是两处 SQL 要手工保持同步——补偿手段是
   ``tests/test_storage_contract.py``：**同一套契约断言跑两个后端**，
   后端行为漂移会被测试挡住，而不是靠人肉评审发现。
3. **链头证明共用同一份计算**（``persistence.anchor_proof``），
   避免「两个后端算出两种 proof」这种最难查的偏差。
4. **并发写入有真实串行化点**：会话级 advisory lock 把
   「取 seq → 算 prev_hash → 落库」这三步圈成一个临界区；
   落库时再用链头锚点 ``FOR UPDATE`` + 一致性校验做二次保险。
   进程崩溃时 advisory lock 随连接断开由 postgres 自动释放。

**依赖**：``psycopg``（psycopg 3）是**可选依赖**——没装时本模块导入成功但
构造 ``PostgresRepository`` 报「缺依赖」，集成测试标记为跳过（不假装通过）。
"""
from __future__ import annotations

import json
import threading
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from ..storage.dossier import Dossier, DossierLayer, LayerSnapshot
from ..storage.event_log import GENESIS_HASH, Event
from ..storage.persistence import _synchronized, anchor_proof, utc_now

__all__ = [
    "PostgresRepository",
    "POSTGRES_SCHEMA",
    "PostgresError",
    "psycopg_available",
]


#: 会话级 advisory lock 的键。用途：把「取 seq → 算 prev_hash → 落库」
#: 圈成临界区，避免两个写进程拿到同一个 seq。
ADVISORY_LOCK_KEY = 7_146_821_337


class PostgresError(RuntimeError):
    """postgres 形态的存储错误（缺依赖、连接失败、链位冲突等）。"""


def psycopg_available() -> bool:
    """本机是否装了 psycopg 3（可选依赖探测）。"""
    try:
        import psycopg  # noqa: F401
    except Exception:
        return False
    return True


#: postgres DDL。语义与 SQLite 形态的 ``SCHEMA`` **逐条对应**：
#: 同样的表、同样的列、同样的主键、同样的只追加触发器。
POSTGRES_SCHEMA = """
CREATE TABLE IF NOT EXISTS cases (
    case_id        TEXT PRIMARY KEY,
    case_type      TEXT NOT NULL,
    product_type   TEXT NOT NULL,
    org_level      TEXT NOT NULL,
    business_date  TEXT NOT NULL,
    stage          TEXT NOT NULL,
    payload        TEXT NOT NULL,
    created_at     TEXT NOT NULL,
    updated_at     TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS events (
    seq        BIGINT PRIMARY KEY,
    case_id    TEXT NOT NULL REFERENCES cases(case_id),
    kind       TEXT NOT NULL,
    at         TEXT NOT NULL,
    payload    TEXT NOT NULL,
    prev_hash  TEXT NOT NULL,
    hash       TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_events_case ON events(case_id, seq);

CREATE TABLE IF NOT EXISTS chain_anchor (
    id         INTEGER PRIMARY KEY CHECK (id = 1),
    seq        BIGINT NOT NULL,
    hash       TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    proof      TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS dossier_layers (
    case_id      TEXT NOT NULL REFERENCES cases(case_id),
    layer        TEXT NOT NULL,
    payload      TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    written_at   TEXT NOT NULL,
    revision     INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY (case_id, layer)
);

CREATE TABLE IF NOT EXISTS dossier_layer_revisions (
    case_id      TEXT NOT NULL REFERENCES cases(case_id),
    layer        TEXT NOT NULL,
    revision     INTEGER NOT NULL,
    payload      TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    written_at   TEXT NOT NULL,
    PRIMARY KEY (case_id, layer, revision)
);

CREATE TABLE IF NOT EXISTS opinions (
    case_id     TEXT NOT NULL REFERENCES cases(case_id),
    opinion_id  TEXT NOT NULL,
    payload     TEXT NOT NULL,
    written_at  TEXT NOT NULL,
    revision    INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY (case_id, opinion_id)
);

CREATE TABLE IF NOT EXISTS opinion_revisions (
    case_id     TEXT NOT NULL REFERENCES cases(case_id),
    opinion_id  TEXT NOT NULL,
    revision    INTEGER NOT NULL,
    payload     TEXT NOT NULL,
    written_at  TEXT NOT NULL,
    PRIMARY KEY (case_id, opinion_id, revision)
);

-- 只追加：从「约定」升级为「库级约束」。语义与 SQLite 形态的
-- RAISE(ABORT, ...) 触发器等价——改写或删除历史版本行直接报错。
CREATE OR REPLACE FUNCTION fg_reject_mutation() RETURNS trigger AS $$
BEGIN
    RAISE EXCEPTION '% 只追加：% 被拒绝', TG_TABLE_NAME, TG_OP
        USING ERRCODE = 'integrity_constraint_violation';
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS events_no_update ON events;
CREATE TRIGGER events_no_update BEFORE UPDATE ON events
FOR EACH ROW EXECUTE FUNCTION fg_reject_mutation();

DROP TRIGGER IF EXISTS events_no_delete ON events;
CREATE TRIGGER events_no_delete BEFORE DELETE ON events
FOR EACH ROW EXECUTE FUNCTION fg_reject_mutation();

DROP TRIGGER IF EXISTS opinion_revisions_no_update ON opinion_revisions;
CREATE TRIGGER opinion_revisions_no_update BEFORE UPDATE ON opinion_revisions
FOR EACH ROW EXECUTE FUNCTION fg_reject_mutation();

DROP TRIGGER IF EXISTS opinion_revisions_no_delete ON opinion_revisions;
CREATE TRIGGER opinion_revisions_no_delete BEFORE DELETE ON opinion_revisions
FOR EACH ROW EXECUTE FUNCTION fg_reject_mutation();

DROP TRIGGER IF EXISTS dossier_layer_revisions_no_update ON dossier_layer_revisions;
CREATE TRIGGER dossier_layer_revisions_no_update BEFORE UPDATE ON dossier_layer_revisions
FOR EACH ROW EXECUTE FUNCTION fg_reject_mutation();

DROP TRIGGER IF EXISTS dossier_layer_revisions_no_delete ON dossier_layer_revisions;
CREATE TRIGGER dossier_layer_revisions_no_delete BEFORE DELETE ON dossier_layer_revisions
FOR EACH ROW EXECUTE FUNCTION fg_reject_mutation();
"""


class PostgresRepository:
    """postgres 形态的仓库——与 ``Repository`` **同接口**。

    与 SQLite 形态的差别只有三处（其余行为逐条对齐）：

        1. **多进程可同时写**（SQLite 形态是单写者约束）；
        2. 落库前的 DDL 与迁移走 postgres 方言；
        3. ``close()`` 不做 WAL checkpoint（postgres 没有 WAL 边文件）。

    **接口对齐是硬要求**：``SqliteEventLog`` 要求仓库暴露 ``_lock``，
    ``ApiApp`` 要求 ``save_case/load_case/list_cases/...`` 一应俱全——
    少一个方法，切片 6 的回放与切片 9.0 的 API 就会在生产形态下炸。
    """

    #: 供上层判别后端（``type(repo).__name__`` 之外的显式标记）
    backend = "postgres"

    def __init__(self, dsn: str) -> None:
        if not psycopg_available():
            raise PostgresError(
                "缺可选依赖 psycopg（psycopg 3）——postgres 形态无法启动；"
                "安装：pip install \"psycopg[binary]\"")
        try:
            import psycopg
            from psycopg.rows import dict_row
        except Exception as exc:       # pragma: no cover - 依赖缺失分支
            raise PostgresError("psycopg 导入失败：%s" % exc)
        self.dsn = dsn
        self.path = dsn
        self._lock = threading.RLock()
        self._pg_lock_held = False
        self._closed = False
        try:
            self._conn = psycopg.connect(dsn, autocommit=False)
            self._conn.row_factory = dict_row
            with self._conn.cursor() as cur:
                cur.execute(POSTGRES_SCHEMA)
            self._conn.commit()
            self._migrate()
        except Exception:
            try:
                self._conn.close()
            except Exception:
                pass
            raise

    # ---------------- 内部工具 ----------------
    def _rows(self, sql: str, params: Sequence[Any] = ()) -> List[Dict[str, Any]]:
        with self._conn.cursor() as cur:
            cur.execute(sql, tuple(params))
            out = [dict(r) for r in cur.fetchall()]
        self._conn.rollback()      # 读事务立刻结束，连接保持空闲
        return out

    def _one(self, sql: str, params: Sequence[Any] = ()) -> Optional[Dict[str, Any]]:
        rows = self._rows(sql, params)
        return rows[0] if rows else None

    def _write(self, sql: str, params: Sequence[Any] = ()) -> None:
        with self._conn.cursor() as cur:
            cur.execute(sql, tuple(params))
        self._conn.commit()

    def _acquire_write_lock(self) -> None:
        """会话级 advisory lock——把「取 seq → 落库」圈成临界区。"""
        if self._pg_lock_held:
            return
        with self._conn.cursor() as cur:
            cur.execute("SELECT pg_advisory_lock(%s)", (ADVISORY_LOCK_KEY,))
        self._conn.commit()
        self._pg_lock_held = True

    def _release_write_lock(self) -> None:
        if not self._pg_lock_held:
            return
        try:
            # 先 rollback：上一条语句若失败，事务处于 aborted 状态，
            # 此时任何语句都报 "current transaction is aborted"——
            # 不清掉就 unlock 不了，advisory lock 会一直挂着挡住别的写进程。
            try:
                self._conn.rollback()
            except Exception:
                pass
            with self._conn.cursor() as cur:
                cur.execute("SELECT pg_advisory_unlock(%s)", (ADVISORY_LOCK_KEY,))
            self._conn.commit()
        except Exception:
            try:
                self._conn.rollback()
            except Exception:
                pass
        finally:
            self._pg_lock_held = False

    # ---------------- 案件 ----------------
    @_synchronized
    def save_case(
        self,
        case_id: str,
        *,
        case_type: str,
        product_type: str,
        org_level: str,
        business_date: str,
        stage: str,
        payload: Optional[Mapping[str, Any]] = None,
    ) -> None:
        now = utc_now()
        body = json.dumps(dict(payload or {}), ensure_ascii=False, sort_keys=True)
        self._write(
            "INSERT INTO cases (case_id, case_type, product_type, org_level,"
            " business_date, stage, payload, created_at, updated_at)"
            " VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)"
            " ON CONFLICT (case_id) DO UPDATE SET"
            " case_type=excluded.case_type, product_type=excluded.product_type,"
            " org_level=excluded.org_level, business_date=excluded.business_date,"
            " stage=excluded.stage, payload=excluded.payload,"
            " updated_at=excluded.updated_at",
            (case_id, case_type, product_type, org_level, business_date,
             stage, body, now, now),
        )

    @_synchronized
    def load_case(self, case_id: str) -> Optional[Dict[str, Any]]:
        row = self._one("SELECT * FROM cases WHERE case_id = %s", (case_id,))
        if row is None:
            return None
        row["payload"] = json.loads(row["payload"])
        return row

    @_synchronized
    def list_cases(self) -> Tuple[Dict[str, Any], ...]:
        rows = self._rows(
            "SELECT * FROM cases ORDER BY business_date DESC, case_id")
        return tuple(rows)

    @_synchronized
    def update_stage(self, case_id: str, stage: str) -> None:
        self._write(
            "UPDATE cases SET stage = %s, updated_at = %s WHERE case_id = %s",
            (stage, utc_now(), case_id),
        )

    # ---------------- 事件 ----------------
    @_synchronized
    def next_seq(self) -> int:
        """下一个事件序号。**先取写锁**——与随后的 append_event 组成临界区。"""
        self._acquire_write_lock()
        row = self._one("SELECT MAX(seq) AS m FROM events")
        return 1 if row is None or row["m"] is None else int(row["m"]) + 1

    @_synchronized
    def last_hash(self) -> str:
        row = self._one("SELECT hash FROM events ORDER BY seq DESC LIMIT 1")
        return GENESIS_HASH if row is None else row["hash"]

    @_synchronized
    def append_event(
        self,
        case_id: str,
        kind: str,
        payload: Mapping[str, Any],
        at: str,
        prev_hash: str,
        digest: str,
        seq: int,
        key: str = "",
    ) -> Event:
        body = json.dumps(dict(payload), ensure_ascii=False, sort_keys=True)
        proof = anchor_proof(key, seq, digest)
        try:
            with self._conn.cursor() as cur:
                # 链头锚点先落一行再 FOR UPDATE 锁住——首次写入也要有串行化点。
                cur.execute(
                    "INSERT INTO chain_anchor (id, seq, hash, updated_at, proof)"
                    " VALUES (1, 0, %s, %s, '')"
                    " ON CONFLICT (id) DO NOTHING",
                    (GENESIS_HASH, at),
                )
                cur.execute(
                    "SELECT seq, hash FROM chain_anchor WHERE id = 1 FOR UPDATE")
                anchor = cur.fetchone()
                if anchor is not None:
                    if int(anchor["seq"]) != int(seq) - 1:
                        raise PostgresError(
                            "链位冲突：要追加 seq=%s，但链头在 seq=%s"
                            "（并发写入或链被外部改动）" % (seq, anchor["seq"]))
                    if anchor["hash"] != prev_hash:
                        raise PostgresError(
                            "链位冲突：prev_hash 与链头不符（并发写入或链被外部改动）")
                cur.execute(
                    "INSERT INTO events (seq, case_id, kind, at, payload,"
                    " prev_hash, hash) VALUES (%s,%s,%s,%s,%s,%s,%s)",
                    (seq, case_id, kind, at, body, prev_hash, digest),
                )
                cur.execute(
                    "UPDATE chain_anchor SET seq=%s, hash=%s, updated_at=%s, proof=%s"
                    " WHERE id = 1",
                    (seq, digest, at, proof),
                )
            self._conn.commit()
        except Exception:
            try:
                self._conn.rollback()
            except Exception:
                pass
            raise
        finally:
            self._release_write_lock()
        return Event(seq=seq, case_id=case_id, kind=kind, at=at,
                    payload=dict(payload), prev_hash=prev_hash, hash=digest)

    @_synchronized
    def load_anchor(self) -> Optional[Dict[str, Any]]:
        row = self._one(
            "SELECT seq, hash, updated_at, proof FROM chain_anchor WHERE id = 1")
        if row is None:
            return None
        if int(row["seq"]) == 0 and row["hash"] == GENESIS_HASH:
            return None            # 只有占位行 = 还没有任何事件
        return row

    @_synchronized
    def load_events(self, case_id: Optional[str] = None) -> Tuple[Event, ...]:
        if case_id is None:
            rows = self._rows("SELECT * FROM events ORDER BY seq")
        else:
            rows = self._rows(
                "SELECT * FROM events WHERE case_id = %s ORDER BY seq", (case_id,))
        return tuple(
            Event(seq=int(r["seq"]), case_id=r["case_id"], kind=r["kind"], at=r["at"],
                  payload=json.loads(r["payload"]), prev_hash=r["prev_hash"],
                  hash=r["hash"])
            for r in rows
        )

    # ---------------- 卷宗 ----------------
    @_synchronized
    def save_dossier_layer(self, case_id: str, snapshot: LayerSnapshot) -> int:
        """保存一层卷宗，**返回版本号**（口径与 SQLite 形态一致）。

        内容未变（content_hash 相同）**不递增**——重试/双击不制造版本噪声。
        """
        layer = snapshot.layer.value
        row = self._one(
            "SELECT revision, content_hash FROM dossier_layers"
            " WHERE case_id=%s AND layer=%s", (case_id, layer))
        if row is not None and row["content_hash"] == snapshot.content_hash:
            return int(row["revision"])          # 幂等重存
        revision = (int(row["revision"]) + 1) if row is not None else 1
        body = json.dumps(dict(snapshot.payload), ensure_ascii=False, sort_keys=True)
        self._write(
            "INSERT INTO dossier_layers"
            " (case_id, layer, payload, content_hash, written_at, revision)"
            " VALUES (%s,%s,%s,%s,%s,%s)"
            " ON CONFLICT (case_id, layer) DO UPDATE SET"
            " payload=excluded.payload, content_hash=excluded.content_hash,"
            " written_at=excluded.written_at, revision=excluded.revision",
            (case_id, layer, body, snapshot.content_hash, snapshot.written_at,
             revision),
        )
        self._write(
            "INSERT INTO dossier_layer_revisions"
            " (case_id, layer, revision, payload, content_hash, written_at)"
            " VALUES (%s,%s,%s,%s,%s,%s)"
            " ON CONFLICT (case_id, layer, revision) DO UPDATE SET"
            " payload=excluded.payload, content_hash=excluded.content_hash,"
            " written_at=excluded.written_at",
            (case_id, layer, revision, body, snapshot.content_hash,
             snapshot.written_at),
        )
        return revision

    @_synchronized
    def load_dossier_layer_revisions(self, case_id: str, layer: Any) -> Tuple[Dict[str, Any], ...]:
        layer_value = layer.value if hasattr(layer, "value") else str(layer)
        rows = self._rows(
            "SELECT revision, payload, content_hash, written_at"
            " FROM dossier_layer_revisions"
            " WHERE case_id=%s AND layer=%s ORDER BY revision",
            (case_id, layer_value))
        return tuple({
            "revision": int(r["revision"]),
            "content_hash": r["content_hash"],
            "written_at": r["written_at"],
            "payload": json.loads(r["payload"]),
        } for r in rows)

    @_synchronized
    def load_dossier(self, case_id: str) -> Dossier:
        dossier = Dossier(case_id)
        rows = self._rows(
            "SELECT * FROM dossier_layers WHERE case_id = %s ORDER BY layer",
            (case_id,))
        for row in rows:
            layer = DossierLayer(row["layer"])
            dossier._layers[layer] = LayerSnapshot(
                layer=layer,
                payload=json.loads(row["payload"]),
                content_hash=row["content_hash"],
                written_at=row["written_at"],
                revision=int(row["revision"]),
            )
        return dossier

    # ---------------- 迁移 ----------------
    def _migrate(self) -> None:
        """给**老库**补列 / 补历史版本（与 SQLite 形态的 ``_migrate`` 同口径）。

        postgres 9.6+ 支持 ``ADD COLUMN IF NOT EXISTS``，所以这里用 PG 原生写法；
        老行的内容补进历史表——否则「旧稿」这一版就永远没了。
        """
        for sql in (
            "ALTER TABLE opinions ADD COLUMN IF NOT EXISTS revision"
            " INTEGER NOT NULL DEFAULT 1",
            "ALTER TABLE dossier_layers ADD COLUMN IF NOT EXISTS revision"
            " INTEGER NOT NULL DEFAULT 1",
            "ALTER TABLE chain_anchor ADD COLUMN IF NOT EXISTS proof"
            " TEXT NOT NULL DEFAULT ''",
        ):
            self._write(sql)
        self._write(
            "INSERT INTO opinion_revisions"
            " (case_id, opinion_id, revision, payload, written_at)"
            " SELECT case_id, opinion_id, revision, payload, written_at FROM opinions"
            " ON CONFLICT (case_id, opinion_id, revision) DO NOTHING")
        self._write(
            "INSERT INTO dossier_layer_revisions"
            " (case_id, layer, revision, payload, content_hash, written_at)"
            " SELECT case_id, layer, revision, payload, content_hash, written_at"
            " FROM dossier_layers"
            " ON CONFLICT (case_id, layer, revision) DO NOTHING")

    # ---------------- 意见 ----------------
    @_synchronized
    def save_opinion(self, case_id: str, opinion: Any) -> int:
        """保存一条意见，**返回版本号**（口径与 SQLite 形态一致）。

        内容变了才 +1 并把旧版写进历史表；**内容没变不递增**
        （重试 / 双击 / 回放补存都不该制造版本噪声）。
        """
        payload = opinion.to_dict() if hasattr(opinion, "to_dict") else dict(opinion)
        opinion_id = payload.get("opinion_id", "")
        body = json.dumps(payload, ensure_ascii=False, sort_keys=True)
        row = self._one(
            "SELECT revision, payload FROM opinions"
            " WHERE case_id=%s AND opinion_id=%s", (case_id, opinion_id))
        if row is not None and row["payload"] == body:
            return int(row["revision"])          # 幂等重存
        revision = (int(row["revision"]) + 1) if row is not None else 1
        moment = utc_now()
        self._write(
            "INSERT INTO opinions (case_id, opinion_id, payload, written_at, revision)"
            " VALUES (%s,%s,%s,%s,%s)"
            " ON CONFLICT (case_id, opinion_id) DO UPDATE SET"
            " payload=excluded.payload, written_at=excluded.written_at,"
            " revision=excluded.revision",
            (case_id, opinion_id, body, moment, revision),
        )
        self._write(
            "INSERT INTO opinion_revisions"
            " (case_id, opinion_id, revision, payload, written_at)"
            " VALUES (%s,%s,%s,%s,%s)"
            " ON CONFLICT (case_id, opinion_id, revision) DO UPDATE SET"
            " payload=excluded.payload, written_at=excluded.written_at",
            (case_id, opinion_id, revision, body, moment),
        )
        return revision

    @_synchronized
    def load_opinion_revisions(self, case_id: str, opinion_id: str) -> Tuple[Dict[str, Any], ...]:
        rows = self._rows(
            "SELECT revision, payload, written_at FROM opinion_revisions"
            " WHERE case_id=%s AND opinion_id=%s ORDER BY revision",
            (case_id, opinion_id))
        return tuple({
            "revision": int(r["revision"]),
            "written_at": r["written_at"],
            "payload": json.loads(r["payload"]),
        } for r in rows)

    @_synchronized
    def load_opinions(self, case_id: str) -> Tuple[Dict[str, Any], ...]:
        rows = self._rows(
            "SELECT payload, revision FROM opinions WHERE case_id = %s"
            " ORDER BY opinion_id", (case_id,))
        out = []
        for row in rows:
            payload = json.loads(row["payload"])
            payload["revision"] = int(row["revision"])
            out.append(payload)
        return tuple(out)

    # ---------------- 关闭 ----------------
    @_synchronized
    def close(self) -> None:
        conn = getattr(self, "_conn", None)
        if conn is not None:
            self._release_write_lock()
            try:
                conn.close()
            except Exception:
                pass
            self._conn = None
        self._closed = True
