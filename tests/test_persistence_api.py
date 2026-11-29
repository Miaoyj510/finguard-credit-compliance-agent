"""切片 9.0 · 持久化与只读 API 断言。

三个关键证据：

    1. **跨进程哈希链**：换一个 Repository 实例（模拟另一个进程）打开同一个库，
       链仍能整链重算通过——只追加的保证从内存搬到了文件。
    2. **回放引擎零改动**：切片 6 的 ``ReplayEngine`` 直接吃落库版事件日志，
       一行都不用改——当初把接口收窄到鸭子类型的好处。
    3. **契约不许漂移**：每个端点的响应必须含契约声明的必填字段。
"""
from __future__ import annotations

import os
import sqlite3
import tempfile
import shutil
import threading
import unittest

from finguard.agents.replay import ReplayEngine
from finguard.api.contracts import ROUTES, route_for
from finguard.api.server import ApiApp, ApiError, validate_response
from finguard.storage.dossier import Dossier, DossierLayer
from finguard.storage.persistence import Repository, SqliteEventLog


class TestRepository(unittest.TestCase):
    def setUp(self):
        self.repo = Repository()

    def test_案件存读往返(self):
        self.repo.save_case(
            "FG-1", case_type="corp_credit_review", product_type="小额经营贷",
            org_level="二级分行", business_date="2026-10-28", stage="S3",
            payload={"coverage": {"judged": 1}},
        )
        row = self.repo.load_case("FG-1")
        self.assertEqual(row["stage"], "S3")
        self.assertEqual(row["payload"]["coverage"]["judged"], 1)

    def test_案件重复保存是更新不是插入(self):
        for stage in ("S3", "S4"):
            self.repo.save_case(
                "FG-1", case_type="t", product_type="p", org_level="o",
                business_date="2026-10-28", stage=stage,
            )
        self.assertEqual(len(self.repo.list_cases()), 1)
        self.assertEqual(self.repo.load_case("FG-1")["stage"], "S4")

    def test_卷宗层与意见存读(self):
        from finguard.domain.post import PostDisposition
        # 外键（评审 9.0 修正）：卷宗/意见必须挂在已受理的案件下——
        # 孤儿层在审计上无从解释「这是谁的卷宗」。
        self.repo.save_case("FG-1", case_type="t", product_type="p",
                            org_level="o", business_date="2026-01-01", stage="S1")
        dossier = Dossier("FG-1")
        snapshot = dossier.write(DossierLayer.L5, {"gates": {"GATE-A": {"signed_by": "u"}}})
        self.repo.save_dossier_layer("FG-1", snapshot)
        loaded = self.repo.load_dossier("FG-1")
        self.assertEqual(len(loaded.layers()), 1)
        # 只写了一层 -> 六层不齐 -> 判不完整且不可取证（PRD 8.9）
        verification = loaded.verify()
        self.assertEqual(verification.completeness.value, "不完整")
        self.assertEqual(len(verification.missing_layers), 5)
        self.assertFalse(verification.usable_for_audit)


class TestCrossProcessChain(unittest.TestCase):
    """哈希链从内存搬到文件后，跨进程仍然可校验。"""

    def setUp(self):
        handle, self.path = tempfile.mkstemp(suffix=".db")
        os.close(handle)
        os.remove(self.path)

    def tearDown(self):
        for suffix in ("", "-wal", "-shm"):
            p = self.path + suffix
            if os.path.exists(p):
                os.remove(p)

    def _seed_case(self, repo, case_id="FG-1"):
        """受理事件先于后续事件——外键要求案件行存在（评审 9.0 修正）。"""
        repo.save_case(case_id, case_type="corp_credit_review",
                       product_type="小额经营贷", org_level="一级分行",
                       business_date="2026-01-01", stage="S0_RECEIVED")

    def test_另一进程打开库仍能整链校验(self):
        first = Repository(self.path)
        self._seed_case(first)
        log = SqliteEventLog(first)
        log.append("FG-1", "stage_transition", {"to_stage": "S1"})
        log.append("FG-1", "gate_signed", {"gate_id": "GATE-A"})
        first.close()

        second = Repository(self.path)          # 模拟另一个进程
        log2 = SqliteEventLog(second)
        self.assertEqual(len(log2.events()), 2)
        self.assertTrue(log2.verify().ok)
        self.assertEqual([e.seq for e in log2.events()], [1, 2])
        second.close()

    def test_落库事件被改动则链校验失败(self):
        repo = Repository(self.path)
        self._seed_case(repo)
        log = SqliteEventLog(repo)
        log.append("FG-1", "stage_transition", {"to_stage": "S1"})
        repo.close()
        conn = sqlite3.connect(self.path)
        # 评审 9.0：库级触发器先拦一道——「手滑 UPDATE」根本执行不进去
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute("UPDATE events SET payload = ? WHERE seq = 1",
                         ('{"to_stage": "S9"}',))
        conn.rollback()
        # 再模拟「有库权限的攻击者」：先拆触发器再改——链重算必须兜住
        conn.execute("DROP TRIGGER events_no_update")
        conn.execute("UPDATE events SET payload = ? WHERE seq = 1",
                     ('{"to_stage": "S9"}',))
        conn.commit()
        conn.close()

        repo2 = Repository(self.path)
        result = SqliteEventLog(repo2).verify()
        self.assertFalse(result.ok)
        self.assertEqual(result.broken_seq, 1)
        repo2.close()

    def test_删尾检测_锚点与链头不符即断链(self):
        """整链重算对「删掉最新几条」是盲的——剩余部分自洽。
        锚点（append 同事务写入的链头指针）让截断即刻现形（评审 9.0 修正）。"""
        repo = Repository(self.path)
        self._seed_case(repo)
        log = SqliteEventLog(repo)
        for i in range(5):
            log.append("FG-1", "stage_transition", {"to_stage": "S%d" % i})
        repo.close()
        conn = sqlite3.connect(self.path)
        conn.execute("DROP TRIGGER events_no_delete")      # 攻击者拆触发器
        conn.execute("DELETE FROM events WHERE seq >= 4")  # 截掉尾部两条
        conn.commit()
        conn.close()

        repo2 = Repository(self.path)
        result = SqliteEventLog(repo2).verify()
        self.assertFalse(result.ok, "尾部被删后链仍报 ok——锚点没起作用")
        self.assertIn("锚点", result.reason)
        repo2.close()

    def test_删除与改写在库级被拒(self):
        """应用/脚本侧的误操作（UPDATE/DELETE events）由触发器直接拒绝。"""
        repo = Repository(self.path)
        self._seed_case(repo)
        log = SqliteEventLog(repo)
        log.append("FG-1", "stage_transition", {"to_stage": "S1"})
        with self.assertRaises(sqlite3.IntegrityError):
            repo._conn.execute("UPDATE events SET kind = 'x' WHERE seq = 1")
        with self.assertRaises(sqlite3.IntegrityError):
            repo._conn.execute("DELETE FROM events WHERE seq = 1")
        repo.close()

    def test_孤儿事件与孤儿卷宗层被外键拒绝(self):
        """没有受理事件/案件行的写入不该静默入库（评审 9.0 修正）。"""
        repo = Repository(self.path)
        log = SqliteEventLog(repo)
        with self.assertRaises(sqlite3.IntegrityError):
            log.append("FG-NOPE", "stage_transition", {"to_stage": "S1"})
        with self.assertRaises(sqlite3.IntegrityError):
            repo.save_opinion("FG-NOPE", {"opinion_id": "OP-1"})
        repo.close()

    def test_同文件重复打开被拒_关闭后可重开(self):
        """单写者约束机制化：同路径两个未关闭实例 = 静默竞态丢事件。"""
        first = Repository(self.path)
        with self.assertRaises(sqlite3.ProgrammingError):
            Repository(self.path)
        first.close()
        second = Repository(self.path)     # 关闭后允许重开（另一进程模拟）
        try:
            self.assertEqual(len(SqliteEventLog(second).events()), 0)
        finally:
            second.close()                 # Windows 下必须在 tearDown 删文件前释放句柄

    def test_无证锁仓库拒绝构造事件日志(self):
        """`getattr(...) or RLock()` 的静默回退会悄悄丢掉「一把锁」约定。"""
        class FakeRepo:
            pass
        with self.assertRaises(Exception):
            SqliteEventLog(FakeRepo())

    def test_所有触库方法都带锁(self):
        """锁覆盖率静态断言：任何碰 `self._conn` 的公开方法必须被
        `_synchronized` 包过——漏一个就是并发下的静默数据竞争。"""
        import inspect
        for cls in (Repository, SqliteEventLog):
            for name, method in inspect.getmembers(cls, inspect.isfunction):
                if name.startswith("_"):
                    continue
                try:
                    src = inspect.getsource(method)
                except (OSError, TypeError):
                    continue
                if "_conn" in src or "_repo." in src:
                    self.assertTrue(getattr(method, "__synchronized__", False),
                                    "%s.%s 触碰库但没加锁" % (cls.__name__, name))

    def test_回放引擎吃落库事件零改动(self):
        """切片 6 的 ReplayEngine 直接吃 SqliteEventLog——接口是鸭子类型。"""
        repo = Repository(self.path)
        self._seed_case(repo)
        log = SqliteEventLog(repo)
        log.append("FG-1", "stage_transition", {"to_stage": "S1"})
        log.append("FG-1", "stage_transition", {"to_stage": "S2"})
        dossier = Dossier("FG-1")
        engine = ReplayEngine(log, dossier)
        result = engine.replay("FG-1")
        self.assertEqual(result.trace.stages, ("S1", "S2"))
        repo.close()


class TestApiContract(unittest.TestCase):
    def setUp(self):
        self.repo = Repository()
        self.app = ApiApp(self.repo)
        self.repo.save_case(
            "FG-1", case_type="corp_credit_review", product_type="小额经营贷",
            org_level="二级分行", business_date="2026-10-28", stage="S3",
            payload={"coverage": {"judged": 41, "not_applicable": 9, "unresolved": 2}},
        )

    def test_每个端点都有契约(self):
        for route in ROUTES:
            self.assertTrue(route.response, "%s 缺响应契约" % route.path)

    def test_健康检查(self):
        status, payload = self.app.handle("GET", "/api/health")
        self.assertEqual(status, 200)
        self.assertEqual(payload["status"], "ok")

    def test_案件列表(self):
        status, payload = self.app.handle("GET", "/api/cases")
        self.assertEqual(status, 200)
        self.assertEqual(payload["count"], 1)
        self.assertEqual(payload["cases"][0]["case_id"], "FG-1")

    def test_案件详情含覆盖度与意见(self):
        status, payload = self.app.handle("GET", "/api/cases/FG-1")
        self.assertEqual(status, 200)
        self.assertEqual(payload["coverage"]["judged"], 41)
        self.assertIsInstance(payload["opinions"], list)

    def test_事件端点给出链校验结果(self):
        log = SqliteEventLog(self.repo)
        log.append("FG-1", "stage_transition", {"to_stage": "S1"})
        status, payload = self.app.handle("GET", "/api/cases/FG-1/events")
        self.assertEqual(status, 200)
        self.assertTrue(payload["chain_ok"])
        self.assertEqual(payload["count"], 1)

    def test_卷宗端点给齐全性(self):
        status, payload = self.app.handle("GET", "/api/cases/FG-1/dossier")
        self.assertEqual(status, 200)
        self.assertEqual(payload["completeness"], "不完整")
        self.assertFalse(payload["usable_for_audit"])

    def test_回放端点与引擎一致(self):
        log = SqliteEventLog(self.repo)
        log.append("FG-1", "stage_transition", {"to_stage": "S1"})
        status, payload = self.app.handle("GET", "/api/cases/FG-1/replay")
        self.assertEqual(status, 200)
        self.assertEqual(payload["trace"]["stages"], ["S1"])

    def test_非法查询参数得到400而非炸线程(self):
        """评审 9.0 修正：`?from_seq=abc` 此前抛 ValueError 炸穿 handler——
        keep-alive 下连接被掐，客户端拿不到任何 HTTP 响应。"""
        self.repo.save_opinion("FG-1", {"opinion_id": "OP-1"})  # 确保案件可回放
        status, payload = self.app.handle("GET", "/api/cases/FG-1/replay",
                                          {"from_seq": "abc"})
        self.assertEqual(status, 400)
        self.assertIn("from_seq", payload["error"])
        status, payload = self.app.handle("GET", "/api/cases/FG-1/replay",
                                          {"from_seq": "-3"})
        self.assertEqual(status, 400)

    def test_不存在案件的卷宗与回放是404(self):
        """「查无此案」与「六层不齐」在审计上是两回事（评审 9.0 修正）；
        空卷宗 × 空事件还会自洽出 matches_dossier=true 的假证据。"""
        for path in ("/api/cases/FG-NOPE/dossier", "/api/cases/FG-NOPE/replay"):
            status, payload = self.app.handle("GET", path)
            self.assertEqual(status, 404, "%s 应 404，实际 %s：%s"
                             % (path, status, payload))

    def test_响应类型漂移被契约拦住(self):
        """Field.type 此前没人校验——case_count 变字符串照样出门，
        接口形状就是这么悄悄漂的（评审 9.0 修正）。"""
        from finguard.api.contracts import ROUTES as RS
        health = next(r for r in RS if r.path == "/api/health")
        with self.assertRaises(ApiError):
            validate_response(health, {"status": "ok", "version": "0.1",
                                       "case_count": "3", "event_count": None})
        # bool 不算 int
        with self.assertRaises(ApiError):
            validate_response(health, {"status": "ok", "version": "0.1",
                                       "case_count": True, "event_count": 0})
        validate_response(health, {"status": "ok", "version": "0.1",
                                   "case_count": 3, "event_count": 0})

    def test_未知端点404(self):
        status, _ = self.app.handle("GET", "/api/nope")
        self.assertEqual(status, 404)

    def test_缺检索词400(self):
        status, _ = self.app.handle("GET", "/api/knowledge/search")
        self.assertEqual(status, 400)

    def test_响应缺字段被契约拦住(self):
        route = route_for("GET", "/api/health")
        with self.assertRaises(ApiError):
            validate_response(route, {"status": "ok"})

    def test_检索端点只返回引用(self):
        from finguard.knowledge.chunker import PolicyDocument, chunk_policy_clauses
        from finguard.knowledge.corpus import DocStore
        doc = PolicyDocument(
            doc_id="DOC-1", title="制度", source_ref="〔2025〕1 号", version="1",
            body="第一章 总则\n第一条 申报月营收与流水偏离的应当说明理由并计算偏离幅度。\n",
            acl=("role:内控合规审查岗",),
        )
        store = DocStore(chunk_policy_clauses(doc))
        app = ApiApp(self.repo, doc_store=store)
        status, payload = app.handle("GET", "/api/knowledge/search", {"q": "申报月营收 流水"})
        self.assertEqual(status, 200)
        self.assertTrue(payload["count"] >= 1)
        for hit in payload["hits"]:
            for banned in ("verdict", "severity", "结论", "命中"):
                self.assertNotIn(banned, hit)


class TestThreadedAccess(unittest.TestCase):
    """多线程访问（切片 9.1 容器形态暴露的缺陷）。

    只读 API 跑在 ``ThreadingHTTPServer`` 上，**每个请求一个线程**；
    SQLite 连接默认禁止跨线程使用——不修就会在容器里直接 500。
    本组断言锁住这个修复：并发读写都不许抛 ``ProgrammingError``，
    且哈希链在并发写入后仍能整链校验。
    """

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="finguard-thread-")
        self.path = os.path.join(self.tmp, "thread.db")
        self.repo = Repository(self.path)
        self.log = SqliteEventLog(self.repo)

    def tearDown(self):
        try:
            self.repo.close()
        except Exception:
            pass
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_并发读写不抛跨线程错误(self):
        errors = []

        def run(index):
            try:
                for i in range(5):
                    case_id = "FG-T-%02d" % index
                    self.repo.save_case(
                        case_id, case_type="corp_credit_review",
                        product_type="小额经营贷", org_level="一级分行",
                        business_date="2026-01-01", stage="S0_RECEIVED",
                    )
                    self.log.append(case_id, "case_received", {"i": i})
                    self.repo.list_cases()
                    self.log.verify()
            except Exception as exc:          # noqa: BLE001 - 测试要收集所有异常
                errors.append("%s: %s" % (exc.__class__.__name__, exc))

        threads = [threading.Thread(target=run, args=(i,)) for i in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
        self.assertEqual(errors, [], "并发访问抛错：%s" % errors[:3])

    def test_并发写入后哈希链仍可整链校验(self):
        errors = []

        def run(index):
            try:
                for i in range(5):
                    case_id = "FG-C-%02d" % index
                    self.repo.save_case(
                        case_id, case_type="corp_credit_review",
                        product_type="小额经营贷", org_level="一级分行",
                        business_date="2026-01-01", stage="S0_RECEIVED",
                    )
                    self.log.append(case_id, "case_received", {"i": i})
            except Exception as exc:          # noqa: BLE001
                errors.append(str(exc))

        threads = [threading.Thread(target=run, args=(i,)) for i in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
        self.assertEqual(errors, [])
        result = self.log.verify()
        self.assertTrue(result.ok, "并发写入后哈希链校验失败：%s" % result)
