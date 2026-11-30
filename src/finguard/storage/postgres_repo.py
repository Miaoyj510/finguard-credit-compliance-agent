# -*- coding: utf-8 -*-
"""postgres 适配器（切片 9.8 · 生产形态存储；切片 10.1 重构为连接池）。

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

**切片 10.1 的实测驱动重构（本文件被改写的全部理由）**

第一版适配器是「**一条连接 + 一把全局锁**」。切片 10.1 的压测把代价量化了：

    并发 50 · SQLite 形态   1 702 RPS · 错误率 0.0029% · P95 67.9 ms
    并发 50 · postgres 形态    211 RPS · 错误率 12.2%    · P95 427 ms

差距不是「postgres 慢」，而是**架构把并发掐死了**：所有线程抢同一把 RLock、
共用同一条连接、每次读还多一次 rollback。**这就是「50—100 并发」这类
承诺必须实测的原因**——不测就只能写出来，不能验证。

本版改成：

    · **连接池**（默认 16 条，``FINGUARD_PG_POOL_SIZE`` 可调）——
      读路径 checkout/checkin，真正并行；
    · **不再有全局锁包住整个操作**——并发交给池与数据库的行锁；
      ``_lock`` 属性仍在（``SqliteEventLog`` 要求它存在），只用于池的簿记；
    · **链位分配原子化**：``reserve_seq()`` 用
      ``UPDATE chain_anchor SET seq = seq + 1 … RETURNING seq, hash``
      一步拿到「下一个 seq + 当前链头哈希」，
      **行锁一直持有到事件落库提交**——并发写天然串行，且不需要 advisory lock；
    · 写路径**一次 checkout、一次事务**，跨 ``reserve_seq`` → ``append_event``
      保持在**同一条连接**上（否则事务断了，链位就会跳号）。

**依赖**：``psycopg``（psycopg 3）是**可选依赖**——没装时本模块导入成功但
构造 ``PostgresRepository`` 报「缺依赖」，集成测试标记为跳过（不假装通过）。
"""
from __future__ import annotations

import os
import queue
import threading
from contextlib import contextmanager
from typing import Any, Dict, Iterator, List, Mapping, Optional, Sequence, Tuple

from ..storage.dossier import Dossier, DossierLayer, LayerSnapshot
from ..storage.event_log import GENESIS_HASH, Event
from ..storage.persistence import anchor_proof, utc_now

__all__ = [
    "PostgresRepository",
    "POSTGRES_SCHEMA",
    "PostgresError",
    "psycopg_available",
]


#: 连接池默认大小。postgres 默认 max_connections=100，池开到 100 会把库打满；
#: 16 条对本项目的只读 API 足够，**并发放大靠多进程/多实例**（PRD 7.6.3）。
DEFAULT_POOL_SIZE = 16

#: 环境变量：连接池大小
POOL_SIZE_ENV = "FINGUARD_PG_POOL_SIZE"


class PostgresError(RuntimeError):
    """postgres 形态的存储错误（缺依赖、连接失败、链位冲突等）。"""


def psycopg_available() -> bool:
    """本机是否装了 psycopg 3（可选依赖探测）。"""
    try:
        import psycopg  # noqa: F401
    except Exception:
        return False
    return True


def _pool_size_from_env() -> int:
    raw = os.environ.get(POOL_SIZE_ENV, "").strip()
    if not raw:
        return DEFAULT_POOL_SIZE
    try:
        value = int(raw)
    except ValueError:
        return DEFAULT_POOL_SIZE
    return value if value > 0 else DEFAULT_POOL_SIZE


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

    与 SQLite 形态的差别只有四处（其余行为逐条对齐）：

        1. **多进程可同时写**（SQLite 形态是单写者约束）；
        2. 落库前的 DDL 与迁移走 postgres 方言；
        3. **连接池 + 无全局锁**（读路径真并行，见文件头「切片 10.1 实测驱动重构」）；
        4. ``close()`` 不做 WAL checkpoint（postgres 没有 WAL 边文件）。

    **接口对齐是硬要求**：``SqliteEventLog`` 要求仓库暴露 ``_lock``，
    ``ApiApp`` 要求 ``save_case/load_case/list_cases/...`` 一应俱全——
    少一个方法，切片 6 的回放与切片 9.0 的 API 就会在生产形态下炸。
    """

    #: 供上层判别后端
    backend = "postgres"

    #: 事件日志是否必须与仓库**共用一把锁**。
    #: SQLite 形态必须共用（单连接 + 单写者）；postgres 形态**不需要**——
    #: 池与行锁已经保证了正确性，共用反而会把读路径串行化。
    shared_event_lock = False

    def __init__(self, dsn: str, *, pool_size: Optional[int] = None) -> None:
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
        self._lock = threading.RLock()          # 池的簿记 + 兼容性要求存在
        self._pool_size = pool_size or _pool_size_from_env()
        self._idle: "queue.LifoQueue" = queue.LifoQueue(maxsize=self._pool_size)
        self._pool_lock = threading.Lock()
        self._created = 0
        self._local = threading.local()          # 写路径的连接亲和性
        self._closed = False
        self._psycopg = psycopg
        self._dict_row = dict_row
        try:
            # **专用连接**：只用于 DDL / 迁移 / 运维直查（契约测试的篡改也走它）。
            # 不进池——DDL 会拿 ACCESS EXCLUSIVE 锁，混进池里会挡住正在读的行。
            self._conn = psycopg.connect(dsn, autocommit=True)
            self._conn.row_factory = dict_row
            with self._conn.cursor() as cur:
                cur.execute(POSTGRES_SCHEMA)
            self._migrate()
        except Exception:
            try:
                self._conn.close()
            except Exception:
                pass
            raise

    # ---------------- 连接池 ----------------
    def _new_conn(self):
        conn = self._psycopg.connect(self.dsn, autocommit=True)
        conn.row_factory = self._dict_row
        return conn

    def _checkout(self):
        """取一条连接：先拿空闲的；没有就新建（受池大小上限约束）；再没有就等。"""
        try:
            return self._idle.get_nowait()
        except queue.Empty:
            pass
        with self._pool_lock:
            create = self._created < self._pool_size
            if create:
                self._created += 1
        if create:
            try:
                return self._new_conn()
            except Exception:
                with self._pool_lock:
                    self._created -= 1
                raise
        try:
            return self._idle.get(timeout=30)
        except queue.Empty:
            raise PostgresError(
                "连接池耗尽（pool_size=%d，等待 30s 仍无空闲连接）" % self._pool_size)

    def _checkin(self, conn) -> None:
        """归还连接：**带着未结束事务的一律先回滚**，否则会把脏事务带给下一个使用者。"""
        try:
            status = conn.info.transaction_status
            idle = self._psycopg.pq.TransactionStatus.IDLE
            if status != idle:
                conn.rollback()
        except Exception:
            self._discard(conn)
            return
        try:
            self._idle.put_nowait(conn)
        except queue.Full:
            self._discard(conn)

    def _discard(self, conn) -> None:
        try:
            conn.close()
        except Exception:
            pass
        with self._pool_lock:
            if self._created > 0:
                self._created -= 1

    @contextmanager
    def _borrow(self) -> Iterator[Any]:
        """借一条连接做只读操作（自动归还）。"""
        conn = self._checkout()
        try:
            yield conn
        finally:
            self._checkin(conn)

    # ---------------- 写路径（连接亲和 + 单事务） ----------------
    def _acquire_write(self):
        """checkout 一条连接并**开启事务**，持有到 ``append_event`` 提交。

        为什么必须持有：**链位分配与事件落库必须在同一个事务里**——
        跨连接跨事务，链就会跳号（``reserve_seq`` 分配的号没落地，
        下一次分配就跳过去了）。
        """
        conn = getattr(self._local, "write_conn", None)
        if conn is not None:
            return conn
        conn = self._checkout()
        try:
            conn.execute("BEGIN")
        except Exception:
            self._checkin(conn)
            raise
        self._local.write_conn = conn
        return conn

    def abort_write(self) -> None:
        """放弃进行中的写事务（回滚 + 归还连接）。

        reserve_seq 之后、append_event 提交之前出异常时由
        ``SqliteEventLog.append`` 调用——否则 chain_anchor 行锁随悬挂事务
        一直被持有，其他写入者全部阻塞，且已分配的 seq 被烧掉（链跳号）。
        """
        self._release_write(commit=False)

    def _release_write(self, commit: bool = True) -> None:
        conn = getattr(self._local, "write_conn", None)
        if conn is None:
            return
        self._local.write_conn = None
        try:
            if commit:
                conn.execute("COMMIT")
            else:
                conn.rollback()
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            self._discard(conn)
            return
        self._checkin(conn)

    # ---------------- 案件 ----------------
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
        body = _json(dict(payload or {}))
        with self._borrow() as conn:
            conn.execute(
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

    def load_case(self, case_id: str) -> Optional[Dict[str, Any]]:
        with self._borrow() as conn:
            row = conn.execute(
                "SELECT * FROM cases WHERE case_id = %s", (case_id,)).fetchone()
        if row is None:
            return None
        data = dict(row)
        data["payload"] = _loads(data["payload"])
        return data

    def list_cases(self) -> Tuple[Dict[str, Any], ...]:
        with self._borrow() as conn:
            rows = conn.execute(
                "SELECT * FROM cases ORDER BY business_date DESC, case_id"
            ).fetchall()
        return tuple(dict(r) for r in rows)

    def update_stage(self, case_id: str, stage: str) -> None:
        with self._borrow() as conn:
            conn.execute(
                "UPDATE cases SET stage = %s, updated_at = %s WHERE case_id = %s",
                (stage, utc_now(), case_id),
            )

    # ---------------- 事件与哈希链 ----------------
    def reserve_seq(self) -> Tuple[int, str]:
        """原子地分配「下一个 seq」并返回「当前链头哈希」。

        **一步到位**（切片 10.1）：``UPDATE … RETURNING`` 在同一条语句里
        拿到新 seq 与旧哈希，**行锁一直持有到事件落库提交**——
        并发写天然串行，不需要 advisory lock，也不需要「先查再写」的两步窗口。
        """
        conn = self._acquire_write()
        row = conn.execute(
            "UPDATE chain_anchor SET seq = seq + 1 WHERE id = 1"
            " RETURNING seq, hash").fetchone()
        if row is None:
            conn.execute(
                "INSERT INTO chain_anchor (id, seq, hash, updated_at, proof)"
                " VALUES (1, 0, %s, %s, '') ON CONFLICT (id) DO NOTHING",
                (GENESIS_HASH, utc_now()))
            row = conn.execute(
                "UPDATE chain_anchor SET seq = seq + 1 WHERE id = 1"
                " RETURNING seq, hash").fetchone()
        if row is None:                       # pragma: no cover - 理论不可达
            self._release_write(commit=False)
            raise PostgresError("链头锚点行无法建立——事件无法落库")
        return int(row["seq"]), row["hash"]

    def next_seq(self) -> int:
        """下一个事件序号（**只读预览**，不占号）。

        写路径请用 ``reserve_seq()``——本方法不保证并发下的唯一性。
        """
        with self._borrow() as conn:
            row = conn.execute("SELECT MAX(seq) AS m FROM events").fetchone()
        return 1 if row is None or row["m"] is None else int(row["m"]) + 1

    def last_hash(self) -> str:
        with self._borrow() as conn:
            row = conn.execute(
                "SELECT hash FROM events ORDER BY seq DESC LIMIT 1").fetchone()
        return GENESIS_HASH if row is None else row["hash"]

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
        body = _json(dict(payload))
        proof = anchor_proof(key, seq, digest)
        conn = self._acquire_write()
        try:
            anchor = conn.execute(
                "SELECT seq, hash FROM chain_anchor WHERE id = 1").fetchone()
            if anchor is not None:
                if int(anchor["seq"]) != int(seq) or anchor["hash"] != prev_hash:
                    raise PostgresError(
                        "链位冲突：要追加 seq=%s / prev=%s，链头在 seq=%s / hash=%s"
                        "（并发写入或链被外部改动）"
                        % (seq, prev_hash[:12], anchor["seq"], anchor["hash"][:12]))
            conn.execute(
                "INSERT INTO events (seq, case_id, kind, at, payload,"
                " prev_hash, hash) VALUES (%s,%s,%s,%s,%s,%s,%s)",
                (seq, case_id, kind, at, body, prev_hash, digest),
            )
            conn.execute(
                "UPDATE chain_anchor SET hash=%s, updated_at=%s, proof=%s"
                " WHERE id = 1", (digest, at, proof))
            self._release_write(commit=True)
        except Exception:
            self._release_write(commit=False)
            raise
        return Event(seq=seq, case_id=case_id, kind=kind, at=at,
                    payload=dict(payload), prev_hash=prev_hash, hash=digest)

    def load_anchor(self) -> Optional[Dict[str, Any]]:
        with self._borrow() as conn:
            row = conn.execute(
                "SELECT seq, hash, updated_at, proof FROM chain_anchor WHERE id = 1"
            ).fetchone()
        if row is None:
            return None
        if int(row["seq"]) == 0 and row["hash"] == GENESIS_HASH:
            return None            # 只有占位行 = 还没有任何事件
        return dict(row)

    def load_events(self, case_id: Optional[str] = None) -> Tuple[Event, ...]:
        with self._borrow() as conn:
            if case_id is None:
                rows = conn.execute("SELECT * FROM events ORDER BY seq").fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM events WHERE case_id = %s ORDER BY seq",
                    (case_id,)).fetchall()
        return tuple(
            Event(seq=int(r["seq"]), case_id=r["case_id"], kind=r["kind"], at=r["at"],
                  payload=_loads(r["payload"]), prev_hash=r["prev_hash"],
                  hash=r["hash"])
            for r in rows
        )

    # ---------------- 卷宗 ----------------
    def save_dossier_layer(self, case_id: str, snapshot: LayerSnapshot) -> int:
        """保存一层卷宗，**返回版本号**（口径与 SQLite 形态一致）。

        内容未变（content_hash 相同）**不递增**——重试/双击不制造版本噪声。
        「读旧版 → 算新版本号 → 写新版 → 写历史」在**同一事务**里完成，
        并发写不会算出两个相同的版本号。
        """
        layer = snapshot.layer.value
        body = _json(dict(snapshot.payload))
        conn = self._checkout()
        try:
            conn.execute("BEGIN")
            row = conn.execute(
                "SELECT revision, content_hash FROM dossier_layers"
                " WHERE case_id=%s AND layer=%s", (case_id, layer)).fetchone()
            if row is not None and row["content_hash"] == snapshot.content_hash:
                conn.execute("COMMIT")
                return int(row["revision"])          # 幂等重存
            revision = (int(row["revision"]) + 1) if row is not None else 1
            conn.execute(
                "INSERT INTO dossier_layers"
                " (case_id, layer, payload, content_hash, written_at, revision)"
                " VALUES (%s,%s,%s,%s,%s,%s)"
                " ON CONFLICT (case_id, layer) DO UPDATE SET"
                " payload=excluded.payload, content_hash=excluded.content_hash,"
                " written_at=excluded.written_at, revision=excluded.revision",
                (case_id, layer, body, snapshot.content_hash,
                 snapshot.written_at, revision),
            )
            conn.execute(
                "INSERT INTO dossier_layer_revisions"
                " (case_id, layer, revision, payload, content_hash, written_at)"
                " VALUES (%s,%s,%s,%s,%s,%s)"
                " ON CONFLICT (case_id, layer, revision) DO UPDATE SET"
                " payload=excluded.payload, content_hash=excluded.content_hash,"
                " written_at=excluded.written_at",
                (case_id, layer, revision, body, snapshot.content_hash,
                 snapshot.written_at),
            )
            conn.execute("COMMIT")
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            raise
        finally:
            self._checkin(conn)
        return revision

    def load_dossier_layer_revisions(self, case_id: str, layer: Any) -> Tuple[Dict[str, Any], ...]:
        layer_value = layer.value if hasattr(layer, "value") else str(layer)
        with self._borrow() as conn:
            rows = conn.execute(
                "SELECT revision, payload, content_hash, written_at"
                " FROM dossier_layer_revisions"
                " WHERE case_id=%s AND layer=%s ORDER BY revision",
                (case_id, layer_value)).fetchall()
        return tuple({
            "revision": int(r["revision"]),
            "content_hash": r["content_hash"],
            "written_at": r["written_at"],
            "payload": _loads(r["payload"]),
        } for r in rows)

    def load_dossier(self, case_id: str) -> Dossier:
        with self._borrow() as conn:
            rows = conn.execute(
                "SELECT * FROM dossier_layers WHERE case_id = %s ORDER BY layer",
                (case_id,)).fetchall()
        dossier = Dossier(case_id)
        for row in rows:
            layer = DossierLayer(row["layer"])
            dossier._layers[layer] = LayerSnapshot(
                layer=layer,
                payload=_loads(row["payload"]),
                content_hash=row["content_hash"],
                written_at=row["written_at"],
                revision=int(row["revision"]),
            )
        return dossier

    # ---------------- 迁移 ----------------
    def _migrate(self) -> None:
        """给**老库**补列 / 补历史版本（与 SQLite 形态的 ``_migrate`` 同口径）。"""
        conn = self._conn
        for sql in (
            "ALTER TABLE opinions ADD COLUMN IF NOT EXISTS revision"
            " INTEGER NOT NULL DEFAULT 1",
            "ALTER TABLE dossier_layers ADD COLUMN IF NOT EXISTS revision"
            " INTEGER NOT NULL DEFAULT 1",
            "ALTER TABLE chain_anchor ADD COLUMN IF NOT EXISTS proof"
            " TEXT NOT NULL DEFAULT ''",
        ):
            conn.execute(sql)
        conn.execute(
            "INSERT INTO opinion_revisions"
            " (case_id, opinion_id, revision, payload, written_at)"
            " SELECT case_id, opinion_id, revision, payload, written_at FROM opinions"
            " ON CONFLICT (case_id, opinion_id, revision) DO NOTHING")
        conn.execute(
            "INSERT INTO dossier_layer_revisions"
            " (case_id, layer, revision, payload, content_hash, written_at)"
            " SELECT case_id, layer, revision, payload, content_hash, written_at"
            " FROM dossier_layers"
            " ON CONFLICT (case_id, layer, revision) DO NOTHING")

    # ---------------- 意见 ----------------
    def save_opinion(self, case_id: str, opinion: Any) -> int:
        """保存一条意见，**返回版本号**（口径与 SQLite 形态一致）。

        内容变了才 +1 并把旧版写进历史表；**内容没变不递增**
        （重试 / 双击 / 回放补存都不该制造版本噪声）。
        """
        payload = opinion.to_dict() if hasattr(opinion, "to_dict") else dict(opinion)
        opinion_id = payload.get("opinion_id", "")
        body = _json(payload)
        moment = utc_now()
        conn = self._checkout()
        try:
            conn.execute("BEGIN")
            row = conn.execute(
                "SELECT revision, payload FROM opinions"
                " WHERE case_id=%s AND opinion_id=%s", (case_id, opinion_id)).fetchone()
            if row is not None and row["payload"] == body:
                conn.execute("COMMIT")
                return int(row["revision"])          # 幂等重存
            revision = (int(row["revision"]) + 1) if row is not None else 1
            conn.execute(
                "INSERT INTO opinions (case_id, opinion_id, payload, written_at,"
                " revision) VALUES (%s,%s,%s,%s,%s)"
                " ON CONFLICT (case_id, opinion_id) DO UPDATE SET"
                " payload=excluded.payload, written_at=excluded.written_at,"
                " revision=excluded.revision",
                (case_id, opinion_id, body, moment, revision),
            )
            conn.execute(
                "INSERT INTO opinion_revisions"
                " (case_id, opinion_id, revision, payload, written_at)"
                " VALUES (%s,%s,%s,%s,%s)"
                " ON CONFLICT (case_id, opinion_id, revision) DO UPDATE SET"
                " payload=excluded.payload, written_at=excluded.written_at",
                (case_id, opinion_id, revision, body, moment),
            )
            conn.execute("COMMIT")
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            raise
        finally:
            self._checkin(conn)
        return revision

    def load_opinion_revisions(self, case_id: str, opinion_id: str) -> Tuple[Dict[str, Any], ...]:
        with self._borrow() as conn:
            rows = conn.execute(
                "SELECT revision, payload, written_at FROM opinion_revisions"
                " WHERE case_id=%s AND opinion_id=%s ORDER BY revision",
                (case_id, opinion_id)).fetchall()
        return tuple({
            "revision": int(r["revision"]),
            "written_at": r["written_at"],
            "payload": _loads(r["payload"]),
        } for r in rows)

    def load_opinions(self, case_id: str) -> Tuple[Dict[str, Any], ...]:
        with self._borrow() as conn:
            rows = conn.execute(
                "SELECT payload, revision FROM opinions WHERE case_id = %s"
                " ORDER BY opinion_id", (case_id,)).fetchall()
        out = []
        for row in rows:
            payload = _loads(row["payload"])
            payload["revision"] = int(row["revision"])
            out.append(payload)
        return tuple(out)

    # ---------------- 关闭 ----------------
    def close(self) -> None:
        conn = getattr(self, "_conn", None)
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
            self._conn = None
        # 关掉池里的空闲连接
        while True:
            try:
                idle = self._idle.get_nowait()
            except queue.Empty:
                break
            try:
                idle.close()
            except Exception:
                pass
        with self._pool_lock:
            self._created = 0
        self._closed = True


def _json(payload: Any) -> str:
    import json
    return json.dumps(payload, ensure_ascii=False, sort_keys=True)


def _loads(text: str) -> Any:
    import json
    return json.loads(text)
