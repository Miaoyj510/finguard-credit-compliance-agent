# -*- coding: utf-8 -*-
"""存储契约测试（切片 9.8）——**同一套断言跑两个后端**。

**为什么这样组织**：切片 9.8 加了 postgres 适配器，但 postgres 形态在演示
环境里不会被日常跑到——「加了适配器但没人验证过」正是评审里最常见的
「写了没测过」。所以这里把契约从后端里抽出来，
``tests/test_storage_contract.py`` 里的断言对 SQLite 与 postgres **一字不改**
地跑两遍：

    · SQLite  —— 每次全量回归都跑（``scripts/verify.py`` 会带上）
    · postgres —— 需要 ``FINGUARD_TEST_PG_DSN``；没配就**跳过并写明原因**
      （跳过 = 未评测，不等于通过；GATE-8 口径一致）

    FINGUARD_TEST_PG_DSN=postgresql://finguard:finguard@127.0.0.1:55432/finguard \\
        python -m unittest tests.test_storage_contract -v

**契约覆盖的是「留痕语义」，不是「SQL 长什么样」**：
只追加、版本号递增规则、幂等重存、链头锚点、外键、锁、回放零改动——
这些是 PRD 第 9 章与 GATE-8 真正承诺的东西，两个后端必须一模一样。
"""
from __future__ import annotations

import os
import unittest

from finguard.agents.replay import ReplayEngine
from finguard.storage.dossier import Dossier, DossierLayer
from finguard.storage.event_log import EventLogError
from finguard.storage.persistence import Repository, SqliteEventLog

#: postgres 测试用 DSN（不设则跳过 postgres 契约）
PG_DSN_ENV = "FINGUARD_TEST_PG_DSN"


def _case_payload(**extra):
    payload = {"amount": 1000, "product": "小微经营贷"}
    payload.update(extra)
    return payload


class StorageContractMixin:
    """**后端无关**的存储契约。

    子类必须提供：``make_repo()``（返回新仓库）、``supports_db_level_guard()``
    （是否支持「库级拒绝改写/删除」的强约束）、``reset()``。
    """

    def make_repo(self):
        raise NotImplementedError

    def supports_db_level_guard(self) -> bool:
        return True

    def tearDown(self):
        try:
            self.repo.close()
        except Exception:
            pass

    # ---------------- 案件 ----------------
    def test_案件存读往返(self):
        self.repo.save_case(
            "FG-C-001", case_type="corp_credit_review", product_type="小微经营贷",
            org_level="总行", business_date="2026-03-01", stage="S1",
            payload=_case_payload())
        row = self.repo.load_case("FG-C-001")
        self.assertIsNotNone(row)
        self.assertEqual(row["stage"], "S1")
        self.assertEqual(row["payload"]["amount"], 1000)
        self.assertEqual(row["business_date"], "2026-03-01")

    def test_不存在案件返回空而不是报错(self):
        self.assertIsNone(self.repo.load_case("FG-NOT-EXIST"))

    def test_案件重复保存是更新不是新增(self):
        for stage in ("S1", "S2"):
            self.repo.save_case(
                "FG-C-002", case_type="corp_credit_review", product_type="小微经营贷",
                org_level="总行", business_date="2026-03-01", stage=stage,
                payload=_case_payload())
        rows = [c for c in self.repo.list_cases() if c["case_id"] == "FG-C-002"]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["stage"], "S2")

    def test_列表按业务日倒序(self):
        for cid, day in (("FG-C-010", "2026-03-01"),
                         ("FG-C-011", "2026-05-01"),
                         ("FG-C-012", "2026-04-01")):
            self.repo.save_case(
                cid, case_type="corp_credit_review", product_type="小微经营贷",
                org_level="总行", business_date=day, stage="S1", payload={})
        days = [c["business_date"] for c in self.repo.list_cases()]
        self.assertEqual(days, sorted(days, reverse=True))

    def test_更新阶段(self):
        self.repo.save_case(
            "FG-C-003", case_type="corp_credit_review", product_type="小微经营贷",
            org_level="总行", business_date="2026-03-01", stage="S1", payload={})
        self.repo.update_stage("FG-C-003", "GATE_A")
        self.assertEqual(self.repo.load_case("FG-C-003")["stage"], "GATE_A")

    # ---------------- 事件与哈希链 ----------------
    def test_事件追加与链校验(self):
        self.repo.save_case(
            "FG-C-100", case_type="corp_credit_review", product_type="小微经营贷",
            org_level="总行", business_date="2026-03-01", stage="S1", payload={})
        log = SqliteEventLog(self.repo)
        log.append("FG-C-100", "stage_transition", {"to_stage": "S1"})
        log.append("FG-C-100", "stage_transition", {"to_stage": "S2"})
        events = log.events()
        self.assertEqual(len(events), 2)
        self.assertEqual([e.seq for e in events], [1, 2])
        self.assertTrue(log.verify().ok)

    def test_链头锚点存在且与链尾一致(self):
        self.repo.save_case(
            "FG-C-101", case_type="corp_credit_review", product_type="小微经营贷",
            org_level="总行", business_date="2026-03-01", stage="S1", payload={})
        log = SqliteEventLog(self.repo)
        log.append("FG-C-101", "x", {"a": 1})
        anchor = self.repo.load_anchor()
        self.assertIsNotNone(anchor)
        self.assertEqual(int(anchor["seq"]), 1)
        self.assertEqual(anchor["hash"], log.events()[0].hash)

    def test_改写事件内容则链校验失败(self):
        self.repo.save_case(
            "FG-C-102", case_type="corp_credit_review", product_type="小微经营贷",
            org_level="总行", business_date="2026-03-01", stage="S1", payload={})
        log = SqliteEventLog(self.repo)
        log.append("FG-C-102", "x", {"a": 1})
        log.append("FG-C-102", "x", {"a": 2})
        self._tamper_event_payload(1)
        self.assertFalse(log.verify().ok)

    def test_删尾被锚点检出(self):
        self.repo.save_case(
            "FG-C-103", case_type="corp_credit_review", product_type="小微经营贷",
            org_level="总行", business_date="2026-03-01", stage="S1", payload={})
        log = SqliteEventLog(self.repo)
        log.append("FG-C-103", "x", {"a": 1})
        log.append("FG-C-103", "x", {"a": 2})
        self._delete_event(2)
        self.assertFalse(log.verify().ok)

    def test_孤儿事件被外键拒绝(self):
        with self.assertRaises(Exception):
            self._insert_orphan_event()

    # ---------------- 卷宗与意见 ----------------
    def test_卷宗层幂等重存不升版本(self):
        self.repo.save_case(
            "FG-C-200", case_type="corp_credit_review", product_type="小微经营贷",
            org_level="总行", business_date="2026-03-01", stage="S1", payload={})
        dossier = Dossier("FG-C-200")
        snap = dossier.write(DossierLayer.L1, {"a": 1})
        first = self.repo.save_dossier_layer("FG-C-200", snap)
        second = self.repo.save_dossier_layer("FG-C-200", snap)
        self.assertEqual(first, 1)
        self.assertEqual(second, 1)      # 内容没变 → 不 bump

    def test_卷宗层改写则版本递增且旧版留痕(self):
        self.repo.save_case(
            "FG-C-201", case_type="corp_credit_review", product_type="小微经营贷",
            org_level="总行", business_date="2026-03-01", stage="S1", payload={})
        dossier = Dossier("FG-C-201")
        v1 = self.repo.save_dossier_layer(
            "FG-C-201", dossier.write(DossierLayer.L1, {"a": 1}))
        v2 = self.repo.save_dossier_layer(
            "FG-C-201", dossier.write(DossierLayer.L1, {"a": 2}))
        self.assertEqual((v1, v2), (1, 2))
        revisions = self.repo.load_dossier_layer_revisions("FG-C-201", DossierLayer.L1)
        self.assertEqual(len(revisions), 2)
        self.assertEqual(revisions[0]["payload"]["a"], 1)     # 旧版还在

    def test_卷宗读取还原六层容器(self):
        self.repo.save_case(
            "FG-C-202", case_type="corp_credit_review", product_type="小微经营贷",
            org_level="总行", business_date="2026-03-01", stage="S1", payload={})
        dossier = Dossier("FG-C-202")
        dossier.write(DossierLayer.L1, {"a": 1})
        dossier.write(DossierLayer.L2, {"b": 2})
        for layer in (DossierLayer.L1, DossierLayer.L2):
            self.repo.save_dossier_layer("FG-C-202", _snapshot(dossier, layer))
        loaded = self.repo.load_dossier("FG-C-202")
        self.assertTrue(loaded.has(DossierLayer.L1))
        self.assertTrue(loaded.has(DossierLayer.L2))

    def test_意见改写留痕(self):
        self.repo.save_case(
            "FG-C-300", case_type="corp_credit_review", product_type="小微经营贷",
            org_level="总行", business_date="2026-03-01", stage="S1", payload={})
        v1 = self.repo.save_opinion("FG-C-300", {"opinion_id": "OP-1", "text": "x"})
        v2 = self.repo.save_opinion("FG-C-300", {"opinion_id": "OP-1", "text": "y"})
        self.assertEqual((v1, v2), (1, 2))
        revisions = self.repo.load_opinion_revisions("FG-C-300", "OP-1")
        self.assertEqual(len(revisions), 2)
        self.assertEqual(revisions[0]["payload"]["text"], "x")

    def test_意见幂等重存不升版本(self):
        self.repo.save_case(
            "FG-C-301", case_type="corp_credit_review", product_type="小微经营贷",
            org_level="总行", business_date="2026-03-01", stage="S1", payload={})
        v1 = self.repo.save_opinion("FG-C-301", {"opinion_id": "OP-2", "text": "x"})
        v2 = self.repo.save_opinion("FG-C-301", {"opinion_id": "OP-2", "text": "x"})
        self.assertEqual(v1, v2)
        self.assertEqual(len(self.repo.load_opinion_revisions("FG-C-301", "OP-2")), 1)

    def test_意见读取带版本号(self):
        self.repo.save_case(
            "FG-C-302", case_type="corp_credit_review", product_type="小微经营贷",
            org_level="总行", business_date="2026-03-01", stage="S1", payload={})
        self.repo.save_opinion("FG-C-302", {"opinion_id": "OP-3", "text": "x"})
        opinions = self.repo.load_opinions("FG-C-302")
        self.assertEqual(len(opinions), 1)
        self.assertEqual(int(opinions[0]["revision"]), 1)

    # ---------------- 并发写 ----------------
    def test_并发追加事件链不乱(self):
        """**多线程同时追加**（切片 10.1）——链必须仍然连续、仍能整链校验。

        为什么这条在契约里：postgres 形态主打「多进程可同时写」，
        SQLite 形态是单写者。**同一个断言跑两个后端**意味着：
        换库之后「同时写会不会把链写歪」这件事有了可复算的答案，
        而不是一句「数据库会处理好的」。
        """
        import threading
        self.repo.save_case(
            "FG-C-500", case_type="corp_credit_review", product_type="小微经营贷",
            org_level="总行", business_date="2026-03-01", stage="S1", payload={})
        log = SqliteEventLog(self.repo)
        errors = []
        workers = 8
        per_worker = 6

        def work(idx: int) -> None:
            try:
                for i in range(per_worker):
                    log.append("FG-C-500", "stage_transition",
                               {"w": idx, "i": i})
            except Exception as exc:      # noqa: BLE001
                errors.append("%s: %s" % (type(exc).__name__, exc))

        threads = [threading.Thread(target=work, args=(i,)) for i in range(workers)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [], "并发追加抛错：%s" % errors[:3])
        events = log.events()
        self.assertEqual(len(events), workers * per_worker)
        # seq 必须**连续且无重复**
        seqs = [e.seq for e in events]
        self.assertEqual(seqs, list(range(1, len(events) + 1)),
                         "seq 不连续或重复——并发写把链写歪了")
        # 整链校验必须通过
        self.assertTrue(log.verify().ok, "并发追加后链校验失败")

    def test_并发追加后锚点与链尾一致(self):
        import threading
        self.repo.save_case(
            "FG-C-501", case_type="corp_credit_review", product_type="小微经营贷",
            org_level="总行", business_date="2026-03-01", stage="S1", payload={})
        log = SqliteEventLog(self.repo)

        def work(i: int) -> None:
            log.append("FG-C-501", "x", {"i": i})

        threads = [threading.Thread(target=work, args=(i,)) for i in range(10)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        anchor = self.repo.load_anchor()
        events = log.events()
        self.assertIsNotNone(anchor)
        self.assertEqual(int(anchor["seq"]), events[-1].seq)
        self.assertEqual(anchor["hash"], events[-1].hash)

    # ---------------- 接口契约 ----------------
    def test_仓库暴露锁(self):
        self.assertTrue(hasattr(self.repo, "_lock"))
        SqliteEventLog(self.repo)          # 无锁必须报错

    def test_缺锁的仓库拒绝构造事件日志(self):
        class FakeRepo:
            pass
        with self.assertRaises(EventLogError):
            SqliteEventLog(FakeRepo())

    def test_回放引擎吃落库事件零改动(self):
        self.repo.save_case(
            "FG-C-400", case_type="corp_credit_review", product_type="小微经营贷",
            org_level="总行", business_date="2026-03-01", stage="S1", payload={})
        log = SqliteEventLog(self.repo)
        log.append("FG-C-400", "stage_transition", {"to_stage": "S1"})
        log.append("FG-C-400", "stage_transition", {"to_stage": "S2"})
        dossier = Dossier("FG-C-400")
        result = ReplayEngine(log, dossier).replay("FG-C-400")
        self.assertEqual(result.trace.stages, ("S1", "S2"))

    # ---------------- 篡改工具（后端相关，子类实现） ----------------
    def _tamper_event_payload(self, seq: int) -> None:
        raise NotImplementedError

    def _delete_event(self, seq: int) -> None:
        raise NotImplementedError

    def _insert_orphan_event(self) -> None:
        raise NotImplementedError


def _snapshot(dossier: Dossier, layer: DossierLayer):
    for snap in dossier.layers():
        if snap.layer == layer:
            return snap
    raise AssertionError("层不存在：%s" % layer)


# =====================================================================
# 后端一：SQLite（每次全量回归都跑）
# =====================================================================

class TestSqliteContract(StorageContractMixin, unittest.TestCase):
    """SQLite 形态的存储契约。"""

    def setUp(self):
        self.repo = self.make_repo()

    def make_repo(self):
        return Repository(":memory:")

    def _tamper_event_payload(self, seq: int) -> None:
        # 模拟「有库权限的攻击者」：先拆只追加触发器再改——链重算必须兜住
        self.repo._conn.execute("DROP TRIGGER IF EXISTS events_no_update")
        self.repo._conn.execute(
            "UPDATE events SET payload = ? WHERE seq = ?",
            ('{"to_stage": "S9"}', seq))
        self.repo._conn.commit()

    def _delete_event(self, seq: int) -> None:
        self.repo._conn.execute("DROP TRIGGER IF EXISTS events_no_delete")
        self.repo._conn.execute("DELETE FROM events WHERE seq = ?", (seq,))
        self.repo._conn.commit()

    def _insert_orphan_event(self) -> None:
        self.repo._conn.execute(
            "INSERT INTO events (seq, case_id, kind, at, payload, prev_hash, hash)"
            " VALUES (999,'FG-NOPE','x','2026-01-01T00:00:00','{}','h','h')")


# =====================================================================
# 后端二：postgres（切片 9.8 · 生产形态）
# =====================================================================

class TestPostgresContract(StorageContractMixin, unittest.TestCase):
    """postgres 形态的存储契约。

    ⚠ **没配 DSN 就跳过 = 未评测，不是通过**（GATE-8 同一口径）：
    默认跳过并在报告里点名，避免「契约只在一个后端上跑过」被当成
    「两个后端都验过了」。

    跑法::

        docker compose --profile pg up -d postgres
        FINGUARD_TEST_PG_DSN=postgresql://finguard:finguard@127.0.0.1:55432/finguard \\
            python -m unittest tests.test_storage_contract -v
    """

    @classmethod
    def setUpClass(cls):
        dsn = os.environ.get(PG_DSN_ENV, "").strip()
        if not dsn:
            raise unittest.SkipTest(
                "未配置 %s：postgres 形态**未评测**（不是通过）" % PG_DSN_ENV)
        try:
            import psycopg
        except Exception as exc:
            raise unittest.SkipTest("缺可选依赖 psycopg：%s" % exc)
        try:
            with psycopg.connect(dsn, autocommit=True) as conn:
                with conn.cursor() as cur:
                    cur.execute("SELECT 1")
        except Exception as exc:
            raise unittest.SkipTest(
                "连不上 postgres（%s）：%s" % (PG_DSN_ENV, exc))
        cls.dsn = dsn

    def setUp(self):
        self.repo = self.make_repo()

    def make_repo(self):
        from finguard.storage.postgres_repo import PostgresRepository
        repo = PostgresRepository(self.dsn)
        self._truncate(repo)
        return repo

    def _truncate(self, repo) -> None:
        with repo._conn.cursor() as cur:
            cur.execute("TRUNCATE opinion_revisions, dossier_layer_revisions,"
                        " opinions, dossier_layers, events, chain_anchor, cases"
                        " RESTART IDENTITY CASCADE")
        repo._conn.commit()

    def _tamper_event_payload(self, seq: int) -> None:
        with self.repo._conn.cursor() as cur:
            cur.execute("DROP TRIGGER IF EXISTS events_no_update ON events")
            cur.execute("UPDATE events SET payload = %s WHERE seq = %s",
                        ('{"to_stage": "S9"}', seq))
        self.repo._conn.commit()

    def _delete_event(self, seq: int) -> None:
        with self.repo._conn.cursor() as cur:
            cur.execute("DROP TRIGGER IF EXISTS events_no_delete ON events")
            cur.execute("DELETE FROM events WHERE seq = %s", (seq,))
        self.repo._conn.commit()

    def _insert_orphan_event(self) -> None:
        try:
            with self.repo._conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO events (seq, case_id, kind, at, payload,"
                    " prev_hash, hash) VALUES (999,'FG-NOPE','x','2026-01-01T00:00:00',"
                    "'{}','h','h')")
            self.repo._conn.commit()
        except Exception:
            self.repo._conn.rollback()
            raise
