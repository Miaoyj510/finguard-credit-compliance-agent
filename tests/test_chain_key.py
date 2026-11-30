# -*- coding: utf-8 -*-
"""切片 9.5：链密钥（FINGUARD_CHAIN_KEY）与 revision 列。

**两组能力，各堵一个评审点名的洞**：

    · **G8-15 链密钥**——纯 sha256 只防朴素篡改：拿到库权限、掌握算法的人
      可以把整条链重算一遍（连锚点一起改），校验照样说 ok。
      HMAC 把「能不能重算」绑到只有服务端持有的密钥上。
    · **G8-16 revision**——同一份意见 / 同一层卷宗再次写入，此前是**整行覆盖、
      旧内容不留痕**。现在版本号 +1，旧版本进历史表，可逐版回看。

另外两条纪律：**没密钥就验不过**（fail-closed，不降级放行）、
**密钥不进库**（DB 里搜不到密钥本身）。
"""
from __future__ import annotations

import io
import json
import os
import shutil
import sqlite3
import tempfile
import unittest

from finguard.storage.dossier import DossierLayer, LayerSnapshot
from finguard.storage.event_log import (
    HMAC_PREFIX,
    EventLog,
    chain_key_from_env,
    compute_hash,
    hash_algorithm,
)
from finguard.storage.persistence import Repository, SqliteEventLog

KEY = "chain-key-for-test-2026"
OTHER_KEY = "another-key-2026"


class ChainKeyFixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="finguard-chain-")
        self.path = os.path.join(self.tmp, "chain.db")
        self.repo = Repository(self.path)
        self.log = SqliteEventLog(self.repo, chain_key=KEY)

    def tearDown(self):
        try:
            self.repo.close()
        except Exception:
            pass
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _case(self, case_id="FG-1"):
        self.repo.save_case(
            case_id, case_type="corp_credit_review", product_type="小额经营贷",
            org_level="二级分行", business_date="2026-10-28", stage="S0_RECEIVED")


class TestDowngradeGuards(ChainKeyFixture):
    """评审 9.5 加固：逐行选算法必须配一条单向规则，锚点必须 keyed。"""

    def test_裸行跟在hmac行后判算法降级(self):
        """逐行按前缀选算法 = 把 hmac 行重写成裸 sha256 即可绕过的入口。
        规则：出现第一条 hmac 行后不允许再出现裸行（链只会更强）。"""
        self._case()
        plain = SqliteEventLog(self.repo, chain_key="")
        plain.append("FG-1", "case_received", {"x": 1})       # 旧式裸行（legacy 允许）
        self.log.append("FG-1", "gate_signed", {"g": "A"})    # keyed 行
        plain.append("FG-1", "opinion_drafted", {"x": 3})     # 攻击者补写的裸行
        result = self.log.verify()
        self.assertFalse(result.ok)
        self.assertIn("降级", result.reason)

    def test_内存日志同样检降级(self):
        log = EventLog()
        log.append("FG-1", "a", {})
        log.append("FG-1", "b", {}, key=KEY)
        log.append("FG-1", "c", {})
        result = log.verify(key=KEY)
        self.assertFalse(result.ok)
        self.assertIn("降级", result.reason)

    def test_锚点被改写时proof拦住截断(self):
        """锚点此前是普通行：拆触发器 → 删尾 → 把锚点改成新链尾，
        截断检测就失效了。proof 绑密钥后，没有密钥写不出合法锚点。"""
        self._case()
        for i in range(4):
            self.log.append("FG-1", "case_received", {"i": i})
        conn = sqlite3.connect(self.path)
        conn.execute("DROP TRIGGER events_no_delete")
        conn.execute("DELETE FROM events WHERE seq > 2")
        row = conn.execute("SELECT hash FROM events WHERE seq=2").fetchone()
        conn.execute("UPDATE chain_anchor SET seq=2, hash=? WHERE id=1", (row[0],))
        conn.commit()
        conn.close()
        result = self.log.verify()
        self.assertFalse(result.ok, "锚点被改写后仍报 ok——proof 没起作用")
        self.assertIn("证明", result.reason)

    def test_历史版本表只追加(self):
        """改写留痕的承诺死法之一就是历史表本身可改——必须有同款触发器。"""
        repo = self.repo
        repo.save_case("FG-H", case_type="t", product_type="p", org_level="o",
                       business_date="2026-01-01", stage="S1")
        repo.save_opinion("FG-H", {"opinion_id": "OP-1", "rationale": "初稿"})
        repo.save_opinion("FG-H", {"opinion_id": "OP-1", "rationale": "改写"})
        with self.assertRaises(sqlite3.IntegrityError):
            repo._conn.execute(
                "UPDATE opinion_revisions SET payload='{}' WHERE revision=1")
        with self.assertRaises(sqlite3.IntegrityError):
            repo._conn.execute(
                "DELETE FROM opinion_revisions WHERE revision=1")
        repo.close()

    def test_内容未变的重存不递增版本(self):
        """评审裁决（确认问题 ③）：幂等重存不 bump、不写历史——
        否则重试/双击把版本计数变成噪声，「被改过 N 次」不再可信。"""
        repo = self.repo
        repo.save_case("FG-I", case_type="t", product_type="p", org_level="o",
                       business_date="2026-01-01", stage="S1")
        first = repo.save_opinion("FG-I", {"opinion_id": "OP-1", "rationale": "同一份"})
        again = repo.save_opinion("FG-I", {"opinion_id": "OP-1", "rationale": "同一份"})
        self.assertEqual(first, 1)
        self.assertEqual(again, 1, "内容没变却 bump 了版本")
        self.assertEqual(len(repo.load_opinion_revisions("FG-I", "OP-1")), 1)
        changed = repo.save_opinion("FG-I", {"opinion_id": "OP-1", "rationale": "改写"})
        self.assertEqual(changed, 2)
        self.assertEqual(len(repo.load_opinion_revisions("FG-I", "OP-1")), 2)
        repo.close()


class TestChainKey(ChainKeyFixture):
    def test_有密钥时写入的是hmac(self):
        self._case()
        event = self.log.append("FG-1", "case_received", {"x": 1})
        self.assertTrue(event.hash.startswith(HMAC_PREFIX))
        self.assertEqual(hash_algorithm(event.hash), "hmac-sha256")

    def test_同密钥校验通过(self):
        self._case()
        self.log.append("FG-1", "case_received", {"x": 1})
        self.log.append("FG-1", "opinion_drafted", {"x": 2})
        self.assertTrue(self.log.verify().ok)

    def test_无密钥校验不通过(self):
        """fail-closed：链用密钥写的，没密钥就判不过，不降级放行。"""
        self._case()
        self.log.append("FG-1", "case_received", {"x": 1})
        result = SqliteEventLog(self.repo, chain_key="").verify(key="")
        self.assertFalse(result.ok)
        self.assertIn("链密钥", result.reason)

    def test_错密钥校验不通过(self):
        self._case()
        self.log.append("FG-1", "case_received", {"x": 1})
        other = SqliteEventLog(self.repo, chain_key=OTHER_KEY)
        self.assertFalse(other.verify().ok)
        self.assertFalse(self.log.verify(key=OTHER_KEY).ok)

    def test_篡改内容在密钥模式下仍能检出(self):
        self._case()
        self.log.append("FG-1", "case_received", {"x": 1})
        conn = sqlite3.connect(self.path)
        conn.execute("DROP TRIGGER events_no_update")
        conn.execute("UPDATE events SET payload='{\"x\": 999}' WHERE seq=1")
        conn.commit()
        conn.close()
        self.assertFalse(self.log.verify().ok)

    def test_库里搜不到密钥本身(self):
        self._case()
        self.log.append("FG-1", "case_received", {"x": 1})
        with io.open(self.path, "rb") as fh:
            blob = fh.read()
        self.assertNotIn(KEY.encode("utf-8"), blob)

    def test_密钥来自环境变量(self):
        os.environ["FINGUARD_CHAIN_KEY"] = "env-key-2026"
        try:
            self.assertEqual(chain_key_from_env(), "env-key-2026")
        finally:
            os.environ.pop("FINGUARD_CHAIN_KEY", None)
        self.assertEqual(chain_key_from_env(), "")

    def test_旧sha256链与新hmac链共存(self):
        """存量行是纯 hex，按前缀逐行选算法——不需要迁移历史数据。"""
        self._case()
        legacy = SqliteEventLog(self.repo, chain_key="")
        legacy.append("FG-1", "legacy_event", {"x": 0})
        self.log.append("FG-1", "new_event", {"x": 1})
        events = self.log.events()
        self.assertEqual(hash_algorithm(events[0].hash), "sha256")
        self.assertEqual(hash_algorithm(events[1].hash), "hmac-sha256")
        self.assertTrue(self.log.verify().ok)


class TestInMemoryChainKey(unittest.TestCase):
    def test_进程内日志同样支持密钥(self):
        log = EventLog(chain_key=KEY)
        event = log.append("FG-1", "case_received", {"x": 1})
        self.assertTrue(event.hash.startswith(HMAC_PREFIX))
        self.assertTrue(log.verify().ok)
        self.assertFalse(log.verify(key="").ok, "没给密钥却验过了")

    def test_无密钥时哈希与旧算法一致(self):
        """没有密钥就不能悄悄换算法——存量链必须照样验得过。"""
        digest = compute_hash(1, "FG-1", "k", "2026-11-29T00:00:00", {"a": 1}, "prev")
        self.assertFalse(digest.startswith(HMAC_PREFIX))
        self.assertEqual(len(digest), 64)


class TestRevision(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="finguard-rev-")
        self.repo = Repository(os.path.join(self.tmp, "rev.db"))
        self.repo.save_case(
            "FG-1", case_type="corp_credit_review", product_type="小额经营贷",
            org_level="二级分行", business_date="2026-10-28", stage="S0_RECEIVED")

    def tearDown(self):
        try:
            self.repo.close()
        except Exception:
            pass
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _opinion(self, rationale):
        return {
            "opinion_id": "OP-1",
            "rule_id": "R-CR-013",
            "rule_version": "3.2.0",
            "rationale": rationale,
        }

    def test_首次保存版本号为1(self):
        self.assertEqual(self.repo.save_opinion("FG-1", self._opinion("初稿")), 1)

    def test_再次保存版本号递增且旧版本留痕(self):
        self.repo.save_opinion("FG-1", self._opinion("初稿"))
        self.assertEqual(self.repo.save_opinion("FG-1", self._opinion("改写稿")), 2)
        history = self.repo.load_opinion_revisions("FG-1", "OP-1")
        self.assertEqual(len(history), 2)
        self.assertEqual(history[0]["payload"]["rationale"], "初稿")
        self.assertEqual(history[1]["payload"]["rationale"], "改写稿")

    def test_读取的意见带版本号(self):
        self.repo.save_opinion("FG-1", self._opinion("初稿"))
        self.repo.save_opinion("FG-1", self._opinion("改写稿"))
        opinions = self.repo.load_opinions("FG-1")
        self.assertEqual(opinions[0]["revision"], 2)
        self.assertEqual(opinions[0]["rationale"], "改写稿")

    def test_卷宗层同样留版本(self):
        layer = DossierLayer.L5
        snap1 = LayerSnapshot(layer=layer, payload={"a": 1}, content_hash="h1",
                               written_at="2026-11-29T00:00:00")
        snap2 = LayerSnapshot(layer=layer, payload={"a": 2}, content_hash="h2",
                               written_at="2026-11-29T01:00:00")
        self.assertEqual(self.repo.save_dossier_layer("FG-1", snap1), 1)
        self.assertEqual(self.repo.save_dossier_layer("FG-1", snap2), 2)
        history = self.repo.load_dossier_layer_revisions("FG-1", layer)
        self.assertEqual(len(history), 2)
        self.assertEqual(history[0]["payload"], {"a": 1})
        dossier = self.repo.load_dossier("FG-1")
        self.assertEqual(dossier.layers()[0].revision, 2)


class TestMigration(unittest.TestCase):
    """老库（无 revision 列）必须能继续用——不迁移就是直接报错。"""

    def test_老库自动补列且数据不丢(self):
        tmp = tempfile.mkdtemp(prefix="finguard-mig-")
        try:
            path = os.path.join(tmp, "old.db")
            conn = sqlite3.connect(path)
            conn.executescript(
                "CREATE TABLE cases (case_id TEXT PRIMARY KEY, case_type TEXT,"
                " product_type TEXT, org_level TEXT, business_date TEXT, stage TEXT,"
                " payload TEXT, created_at TEXT, updated_at TEXT);"
                "CREATE TABLE opinions (case_id TEXT, opinion_id TEXT, payload TEXT,"
                " written_at TEXT, PRIMARY KEY (case_id, opinion_id));")
            conn.execute(
                "INSERT INTO opinions VALUES ('FG-1','OP-1','{\"rationale\":\"旧稿\"}',"
                "'2026-11-01T00:00:00')")
            conn.execute(
                "INSERT INTO cases VALUES ('FG-1','corp_credit_review','小额经营贷',"
                "'二级分行','2026-10-28','S0_RECEIVED','{}','2026-11-01T00:00:00',"
                "'2026-11-01T00:00:00')")
            conn.commit()
            conn.close()

            repo = Repository(path)
            try:
                columns = {r["name"] for r in
                           repo._conn.execute("PRAGMA table_info(opinions)").fetchall()}
                self.assertIn("revision", columns)
                old = repo.load_opinions("FG-1")
                self.assertEqual(old[0]["rationale"], "旧稿")
                revision = repo.save_opinion(
                    "FG-1", {"opinion_id": "OP-1", "rationale": "新稿"})
                self.assertEqual(revision, 2)
                history = repo.load_opinion_revisions("FG-1", "OP-1")
                self.assertEqual(history[0]["payload"]["rationale"], "旧稿")
            finally:
                repo.close()
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
