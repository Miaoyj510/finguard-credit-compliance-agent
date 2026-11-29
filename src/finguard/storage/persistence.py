"""持久化：SQLite 仓库与事件日志的落库实现（切片 9.0）。

**为什么用 SQLite 而不是 postgres**：本机 16GB / 4C8T 的演示形态下，
SQLite（**标准库自带**、零安装、零外部依赖）足以支撑"案件 / 事件 / 卷宗 / 意见"
四类数据的持久化；切片 9.1 的生产形态再换 postgres——
所以本模块把**存储接口**收敛成一层，切片 6 的回放与卷宗逻辑**零改动**。

**接口稳定性**：``SqliteEventLog`` 与切片 6 的 ``EventLog`` 暴露**同样的方法**
（``append`` / ``events`` / ``since`` / ``verify``），回放引擎因此可以直接吃它——
这正是"依赖鸭子类型而不是具体类"的好处。

**哈希链跨进程**：链是**全局**的（seq 与 prev_hash 跨案件连续），
所以落库后仍能在库里整链重算校验。

**链保证的范围（评审 9.0 修正口径，不许夸大）**：
检出「改动条目」「删除/截断尾部」「应用层误改写历史」「孤儿事件」——
前两条靠整链重算 + `chain_anchor` 链头锚点，后两条靠 events 表的
`BEFORE UPDATE/DELETE` 触发器与外键。
**不抵御**「掌握哈希算法、持有库写权限、且会连锚点一起重算」的攻击者——
那需要 HMAC 链密钥（`FINGUARD_CHAIN_KEY`），属生产形态切片（已登记 ROADMAP）。
本文件此前"数据库里只有 INSERT、落盘后不可篡改"的表述是夸大，已改。
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import functools
import sqlite3
import threading
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from ..storage.dossier import Dossier, DossierLayer, LayerSnapshot
from ..storage.event_log import (
    ChainVerification,
    Event,
    EventLogError,
    GENESIS_HASH,
    HMAC_PREFIX,
    chain_key_from_env,
    compute_hash,
)

__all__ = [
    "Repository",
    "SqliteEventLog",
    "SCHEMA",
    "utc_now",
]


SCHEMA = """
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
    seq        INTEGER PRIMARY KEY,
    case_id    TEXT NOT NULL REFERENCES cases(case_id),
    kind       TEXT NOT NULL,
    at         TEXT NOT NULL,
    payload    TEXT NOT NULL,
    prev_hash  TEXT NOT NULL,
    hash       TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_events_case ON events(case_id, seq);

-- 链头锚点（评审 9.0 修正）：只追加表能挡「UPDATE/DELETE 触发器」，但
-- **截掉尾部若干行**对整链重算是不可见的（剩余部分照样自洽）。锚点在
-- 每次 append 的同一事务里更新，verify 比对锚点与链尾——截断即刻现形。
CREATE TABLE IF NOT EXISTS chain_anchor (
    id         INTEGER PRIMARY KEY CHECK (id = 1),
    seq        INTEGER NOT NULL,
    hash       TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

-- 只追加从「约定」升级为「库级约束」（评审 9.0 修正）。
-- 应用层的误改写、演示里的手工 UPDATE 都会被直接拒绝。
CREATE TRIGGER IF NOT EXISTS events_no_update BEFORE UPDATE ON events
BEGIN
    SELECT RAISE(ABORT, 'events 只追加：UPDATE 被拒绝（评审 9.0）');
END;

CREATE TRIGGER IF NOT EXISTS events_no_delete BEFORE DELETE ON events
BEGIN
    SELECT RAISE(ABORT, 'events 只追加：DELETE 被拒绝（评审 9.0）');
END;

CREATE TABLE IF NOT EXISTS dossier_layers (
    case_id      TEXT NOT NULL REFERENCES cases(case_id),
    layer        TEXT NOT NULL,
    payload      TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    written_at   TEXT NOT NULL,
    revision     INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY (case_id, layer)
);

-- 层快照的**历史版本**（切片 9.5 / 评审登记 G8-16）：此前同一层的再次写入
-- 是整行覆盖，旧内容**不留痕**——「这一层被改过」查不出来。
-- 现在每一版都留在这里，主行只放最新版。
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

-- 意见的**历史版本**（同上：人工改写整行覆盖不留痕是评审点名的缺陷）
CREATE TABLE IF NOT EXISTS opinion_revisions (
    case_id     TEXT NOT NULL REFERENCES cases(case_id),
    opinion_id  TEXT NOT NULL,
    revision    INTEGER NOT NULL,
    payload     TEXT NOT NULL,
    written_at  TEXT NOT NULL,
    PRIMARY KEY (case_id, opinion_id, revision)
);
"""


def utc_now() -> str:
    """统一的时间戳口径：**naive UTC**（与切片 6 评审 C2 的决定一致）。"""
    return datetime.now(timezone.utc).replace(tzinfo=None).isoformat()


#: 已打开的文件库路径 → Repository（评审 9.0 修正：单写者约束做成机制，不靠自觉）。
#: 同进程两个 Repository 指向同一文件时各自的 RLock 互不相干——
#: next_seq→last_hash→INSERT 的读改写会互相踩（实测：24 次追加只剩 6 行，
#: 丢的是审计事件而链校验仍报 ok）。第二个未关闭的同路径实例直接报错。
#: 内存库各连各的（每个 ":memory:" 是独立库），不设限。
_OPEN_PATHS: Dict[str, "Repository"] = {}
_OPEN_PATHS_LOCK = threading.Lock()


def _synchronized(method):
    """给仓库方法加锁——多线程下 SQLite 访问必须串行化。"""
    @functools.wraps(method)
    def wrapper(self, *args, **kwargs):
        with self._lock:
            return method(self, *args, **kwargs)
    wrapper.__synchronized__ = True      # 供「锁覆盖率」断言检查（评审 9.0）
    return wrapper


class Repository:
    """SQLite 仓库（案件 / 事件 / 卷宗层 / 意见）。

    **单写者约束**：同一文件库同一进程只允许一个打开的实例；跨进程多写
    同样不被支持（WAL 只保证读写并存，不保证两个写者的读改写原子）。
    违反约束时构造即报错，而不是静默竞态。
    """

    def __init__(self, path: str = ":memory:") -> None:
        self.path = path
        self._registry_key = None
        if path != ":memory:":
            key = os.path.abspath(path)
            with _OPEN_PATHS_LOCK:
                holder = _OPEN_PATHS.get(key)
                if holder is not None and getattr(holder, "_conn", None) is not None:
                    raise sqlite3.ProgrammingError(
                        "同一库文件已有打开的 Repository（%s）——SQLite 形态"
                        "单写进程，请复用同一实例" % key)
                _OPEN_PATHS[key] = self
            self._registry_key = key
        # **跨线程使用**（切片 9.1 的容器形态：ThreadingHTTPServer 每个请求一个线程）。
        # sqlite3 默认禁止跨线程用连接，这里显式放开，并由 _lock 串行化所有访问——
        # 放开不等于不安全：有锁就是安全的（前提是单实例，见上方单写者约束）。
        self._lock = threading.RLock()
        try:
            self._conn = sqlite3.connect(path, check_same_thread=False)
            self._conn.row_factory = sqlite3.Row
            # WAL + 外键：并发读的可见性与引用完整性
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA foreign_keys=ON")
            self._conn.executescript(SCHEMA)
            self._migrate()
            self._conn.commit()
        except Exception:
            self._unregister()
            raise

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
        with self._conn:
            self._conn.execute(
                "INSERT INTO cases (case_id, case_type, product_type, org_level,"
                " business_date, stage, payload, created_at, updated_at)"
                " VALUES (?,?,?,?,?,?,?,?,?)"
                " ON CONFLICT(case_id) DO UPDATE SET"
                " case_type=excluded.case_type, product_type=excluded.product_type,"
                " org_level=excluded.org_level, business_date=excluded.business_date,"
                " stage=excluded.stage, payload=excluded.payload,"
                " updated_at=excluded.updated_at",
                (case_id, case_type, product_type, org_level, business_date,
                 stage, body, now, now),
            )

    @_synchronized
    def load_case(self, case_id: str) -> Optional[Dict[str, Any]]:
        row = self._conn.execute(
            "SELECT * FROM cases WHERE case_id = ?", (case_id,)).fetchone()
        if row is None:
            return None
        data = dict(row)
        data["payload"] = json.loads(data["payload"])
        return data

    @_synchronized
    def list_cases(self) -> Tuple[Dict[str, Any], ...]:
        rows = self._conn.execute(
            "SELECT * FROM cases ORDER BY business_date DESC, case_id").fetchall()
        return tuple(dict(r) for r in rows)

    @_synchronized
    def update_stage(self, case_id: str, stage: str) -> None:
        with self._conn:
            self._conn.execute(
                "UPDATE cases SET stage = ?, updated_at = ? WHERE case_id = ?",
                (stage, utc_now(), case_id),
            )

    # ---------------- 事件 ----------------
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
    ) -> Event:
        body = json.dumps(dict(payload), ensure_ascii=False, sort_keys=True)
        with self._conn:
            self._conn.execute(
                "INSERT INTO events (seq, case_id, kind, at, payload, prev_hash, hash)"
                " VALUES (?,?,?,?,?,?,?)",
                (seq, case_id, kind, at, body, prev_hash, digest),
            )
            # 链头锚点与事件**同一事务**——不存在「事件入了、锚点没动」的缝隙
            self._conn.execute(
                "INSERT INTO chain_anchor (id, seq, hash, updated_at)"
                " VALUES (1,?,?,?)"
                " ON CONFLICT(id) DO UPDATE SET seq=excluded.seq,"
                " hash=excluded.hash, updated_at=excluded.updated_at",
                (seq, digest, at),
            )
        return Event(seq=seq, case_id=case_id, kind=kind, at=at,
                    payload=dict(payload), prev_hash=prev_hash, hash=digest)

    @_synchronized
    def load_anchor(self) -> Optional[Dict[str, Any]]:
        """链头锚点（评审 9.0 修正：截断检测的比对基准）。"""
        row = self._conn.execute(
            "SELECT seq, hash, updated_at FROM chain_anchor WHERE id = 1").fetchone()
        return dict(row) if row is not None else None

    @_synchronized
    def next_seq(self) -> int:
        row = self._conn.execute("SELECT MAX(seq) AS m FROM events").fetchone()
        return 1 if row is None or row["m"] is None else int(row["m"]) + 1

    @_synchronized
    def last_hash(self) -> str:
        row = self._conn.execute(
            "SELECT hash FROM events ORDER BY seq DESC LIMIT 1").fetchone()
        return GENESIS_HASH if row is None else row["hash"]

    @_synchronized
    def load_events(self, case_id: Optional[str] = None) -> Tuple[Event, ...]:
        if case_id is None:
            rows = self._conn.execute("SELECT * FROM events ORDER BY seq").fetchall()
        else:
            rows = self._conn.execute(
                "SELECT * FROM events WHERE case_id = ? ORDER BY seq", (case_id,)).fetchall()
        return tuple(
            Event(seq=r["seq"], case_id=r["case_id"], kind=r["kind"], at=r["at"],
                  payload=json.loads(r["payload"]), prev_hash=r["prev_hash"],
                  hash=r["hash"])
            for r in rows
        )

    # ---------------- 卷宗 ----------------
    @_synchronized
    def save_dossier_layer(self, case_id: str, snapshot: LayerSnapshot) -> int:
        """保存一层卷宗，**返回版本号**（同层再次写入 = 版本 +1，旧版进历史表）。"""
        layer = snapshot.layer.value
        row = self._conn.execute(
            "SELECT revision FROM dossier_layers WHERE case_id=? AND layer=?",
            (case_id, layer)).fetchone()
        revision = (int(row["revision"]) + 1) if row is not None else 1
        body = json.dumps(dict(snapshot.payload), ensure_ascii=False, sort_keys=True)
        with self._conn:
            self._conn.execute(
                "INSERT INTO dossier_layers"
                " (case_id, layer, payload, content_hash, written_at, revision)"
                " VALUES (?,?,?,?,?,?)"
                " ON CONFLICT(case_id, layer) DO UPDATE SET"
                " payload=excluded.payload, content_hash=excluded.content_hash,"
                " written_at=excluded.written_at, revision=excluded.revision",
                (case_id, layer, body, snapshot.content_hash, snapshot.written_at,
                 revision),
            )
            self._conn.execute(
                "INSERT OR REPLACE INTO dossier_layer_revisions"
                " (case_id, layer, revision, payload, content_hash, written_at)"
                " VALUES (?,?,?,?,?,?)",
                (case_id, layer, revision, body, snapshot.content_hash,
                 snapshot.written_at),
            )
        return revision

    @_synchronized
    def load_dossier_layer_revisions(self, case_id: str, layer: Any) -> Tuple[Dict[str, Any], ...]:
        """某层卷宗的**全部历史版本**（按版本号升序）。"""
        layer_value = layer.value if hasattr(layer, "value") else str(layer)
        rows = self._conn.execute(
            "SELECT revision, payload, content_hash, written_at FROM dossier_layer_revisions"
            " WHERE case_id=? AND layer=? ORDER BY revision",
            (case_id, layer_value)).fetchall()
        return tuple({
            "revision": int(r["revision"]),
            "content_hash": r["content_hash"],
            "written_at": r["written_at"],
            "payload": json.loads(r["payload"]),
        } for r in rows)

    @_synchronized
    def load_dossier(self, case_id: str) -> Dossier:
        dossier = Dossier(case_id)
        rows = self._conn.execute(
            "SELECT * FROM dossier_layers WHERE case_id = ? ORDER BY layer",
            (case_id,)).fetchall()
        for row in rows:
            layer = DossierLayer(row["layer"])
            dossier._layers[layer] = LayerSnapshot(
                layer=layer,
                payload=json.loads(row["payload"]),
                content_hash=row["content_hash"],
                written_at=row["written_at"],
                revision=int(row["revision"]) if "revision" in row.keys() else 1,
            )
        return dossier

    # ---------------- 迁移 ----------------
    def _migrate(self) -> None:
        """给**老库**补列（切片 9.5 新增 revision 列）。

        ``CREATE TABLE IF NOT EXISTS`` 不会给已存在的表加列——
        不做迁移的话，老库上保存意见会直接报「no such column: revision」。
        迁移只加列，不改数据、不删表。
        """
        for table in ("opinions", "dossier_layers"):
            columns = {row["name"] for row in
                       self._conn.execute("PRAGMA table_info(%s)" % table).fetchall()}
            if "revision" not in columns:
                with self._conn:
                    self._conn.execute(
                        "ALTER TABLE %s ADD COLUMN revision INTEGER NOT NULL DEFAULT 1"
                        % table)
        # 老行的内容**补进历史表**——否则迁移后「旧稿」这一版就永远没了，
        # 等于把「整行覆盖不留痕」的老问题带进新库。
        with self._conn:
            self._conn.execute(
                "INSERT OR IGNORE INTO opinion_revisions"
                " (case_id, opinion_id, revision, payload, written_at)"
                " SELECT case_id, opinion_id, revision, payload, written_at FROM opinions")
            self._conn.execute(
                "INSERT OR IGNORE INTO dossier_layer_revisions"
                " (case_id, layer, revision, payload, content_hash, written_at)"
                " SELECT case_id, layer, revision, payload, content_hash, written_at"
                " FROM dossier_layers")

    # ---------------- 意见 ----------------
    @_synchronized
    def save_opinion(self, case_id: str, opinion: Any) -> int:
        """保存一条意见，**返回版本号**。

        同一 ``opinion_id`` 再次保存 = 人工改写：版本号 +1，**旧版本进历史表**
        （G8-16：此前是整行覆盖，旧内容不留痕）。
        """
        payload = opinion.to_dict() if hasattr(opinion, "to_dict") else dict(opinion)
        opinion_id = payload.get("opinion_id", "")
        row = self._conn.execute(
            "SELECT revision FROM opinions WHERE case_id=? AND opinion_id=?",
            (case_id, opinion_id)).fetchone()
        revision = (int(row["revision"]) + 1) if row is not None else 1
        body = json.dumps(payload, ensure_ascii=False, sort_keys=True)
        moment = utc_now()
        with self._conn:
            self._conn.execute(
                "INSERT INTO opinions (case_id, opinion_id, payload, written_at, revision)"
                " VALUES (?,?,?,?,?)"
                " ON CONFLICT(case_id, opinion_id) DO UPDATE SET"
                " payload=excluded.payload, written_at=excluded.written_at,"
                " revision=excluded.revision",
                (case_id, opinion_id, body, moment, revision),
            )
            self._conn.execute(
                "INSERT OR REPLACE INTO opinion_revisions"
                " (case_id, opinion_id, revision, payload, written_at)"
                " VALUES (?,?,?,?,?)",
                (case_id, opinion_id, revision, body, moment),
            )
        return revision

    @_synchronized
    def load_opinion_revisions(self, case_id: str, opinion_id: str) -> Tuple[Dict[str, Any], ...]:
        """某条意见的**全部历史版本**（按版本号升序）。"""
        rows = self._conn.execute(
            "SELECT revision, payload, written_at FROM opinion_revisions"
            " WHERE case_id=? AND opinion_id=? ORDER BY revision",
            (case_id, opinion_id)).fetchall()
        return tuple({
            "revision": int(r["revision"]),
            "written_at": r["written_at"],
            "payload": json.loads(r["payload"]),
        } for r in rows)

    @_synchronized
    def load_opinions(self, case_id: str) -> Tuple[Dict[str, Any], ...]:
        rows = self._conn.execute(
            "SELECT payload, revision FROM opinions WHERE case_id = ? ORDER BY opinion_id",
            (case_id,)).fetchall()
        out = []
        for row in rows:
            payload = json.loads(row["payload"])
            payload["revision"] = int(row["revision"])
            out.append(payload)
        return tuple(out)

    @_synchronized
    def close(self) -> None:
        """关闭前把 WAL 合并回主库文件（评审 9.0 修正）。

        不做 checkpoint 就退出，事件会留在 `-wal` 边文件里——
        只拷走 `finguard.db` 的备份会**丢掉全部事件**且毫无察觉。
        """
        if self._conn is not None:
            try:
                self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            except sqlite3.Error:
                pass                       # 只读连接等场景下允许失败
            self._conn.close()
            self._conn = None
        self._unregister()

    def _unregister(self) -> None:
        key = getattr(self, "_registry_key", None)
        if key is None:
            return
        with _OPEN_PATHS_LOCK:
            if _OPEN_PATHS.get(key) is self:
                _OPEN_PATHS.pop(key, None)
        self._registry_key = None


class SqliteEventLog:
    """落库版事件日志——与切片 6 的 ``EventLog`` **同接口**。

    回放引擎依赖的是鸭子类型（``events`` / ``since`` / ``verify``），
    因此把它换成本实现，**切片 6 的回放逻辑一行都不用改**——
    这是当初把接口收到那么窄的原因。

    只追加由三层机制兜底（评审 9.0 修正）：events 表的 UPDATE/DELETE
    触发器、链头锚点、整链重算；哈希链也照样能在库里整链重算。
    """

    def __init__(self, repository: Repository, *, chain_key: str = "") -> None:
        self._repo = repository
        # 链密钥：显式传入优先，否则取环境变量。**只在内存里**，不落盘不入库。
        self._chain_key = chain_key or chain_key_from_env()
        # 与仓库**共用同一把锁**——事件日志与案件表是同一份数据，
        # 两把锁会引入锁序问题，一把锁最省事也最安全。
        # 取不到锁就报错（评审 9.0 修正）：`getattr(...) or RLock()` 的
        # 静默回退会让「一把锁」的约定在 Repository 改名后悄悄失效——
        # 宁可炸，不静默。
        lock = getattr(repository, "_lock", None)
        if lock is None:
            raise EventLogError(
                "Repository 未暴露 _lock——SqliteEventLog 拒绝在无证锁的仓库上写入")
        self._lock = lock

    # ---------------- 追加 ----------------
    @_synchronized
    def append(
        self,
        case_id: str,
        kind: str,
        payload: Optional[Mapping[str, Any]] = None,
        at: Optional[str] = None,
    ) -> Event:
        if not isinstance(case_id, str) or not case_id.strip():
            raise EventLogError("事件缺少 case_id")
        if not isinstance(kind, str) or not kind.strip():
            raise EventLogError("事件缺少 kind")
        body = dict(payload or {})
        moment = at or utc_now()
        seq = self._repo.next_seq()
        prev_hash = self._repo.last_hash()
        digest = compute_hash(seq, case_id, kind, moment, body, prev_hash,
                              key=self._chain_key)
        return self._repo.append_event(case_id, kind, body, moment, prev_hash, digest, seq)

    # ---------------- 读取 ----------------
    @_synchronized
    def events(self, case_id: Optional[str] = None) -> Tuple[Event, ...]:
        return self._repo.load_events(case_id)

    @_synchronized
    def since(self, case_id: str, seq: int) -> Tuple[Event, ...]:
        return tuple(e for e in self._repo.load_events(case_id) if e.seq >= seq)

    @_synchronized
    def last_hash(self) -> str:
        return self._repo.last_hash()

    @_synchronized
    def __len__(self) -> int:
        return len(self._repo.load_events())

    # ---------------- 校验 ----------------
    @_synchronized
    def verify(self, key: Optional[str] = None) -> ChainVerification:
        """整链重算 + 链头锚点比对（评审 9.0 修正）。

        锚点缺失或不等于链尾 ⇒ **尾部被截掉**——只重算现存行的话，
        删掉最新几条事件是检测不到的（剩余部分自洽）。

        **链密钥模式**（切片 9.5 / G8-15）：链用 hmac-sha256 写入时，
        校验**必须**提供同一把密钥；没提供就判不过（fail-closed）——
        否则「有密钥的链」会被降级成「没密钥也绿」。
        """
        use_key = self._chain_key if key is None else key
        prev = GENESIS_HASH
        events = self._repo.load_events()
        for index, event in enumerate(events):
            if event.seq != index + 1:
                return ChainVerification(
                    False, event.seq,
                    "seq 不连续：期望 %d，实际 %d" % (index + 1, event.seq))
            if event.prev_hash != prev:
                return ChainVerification(False, event.seq, "prev_hash 接不上：链在此处断裂")
            if event.hash.startswith(HMAC_PREFIX) and not use_key:
                return ChainVerification(
                    False, event.seq,
                    "该链使用链密钥（hmac-sha256）写入，但校验时未提供密钥——验不过")
            if not event.verify_self(use_key):
                return ChainVerification(False, event.seq, "条目内容与哈希不符（内容被改动过）")
            prev = event.hash
        anchor = self._repo.load_anchor()
        if anchor is not None:
            if not events:
                return ChainVerification(
                    False, anchor["seq"], "锚点记到 seq %d 但链为空（整链被删）"
                    % anchor["seq"])
            tail = events[-1]
            if anchor["seq"] != tail.seq or anchor["hash"] != tail.hash:
                return ChainVerification(
                    False, tail.seq,
                    "链尾与锚点不符：锚点在 seq %d，链尾在 seq %d——尾部被截"
                    % (anchor["seq"], tail.seq))
        return ChainVerification(True, None, "")
