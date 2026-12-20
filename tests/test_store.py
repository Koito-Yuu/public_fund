import tempfile
import threading
import time
import unittest
from pathlib import Path

from fundlib import store


class StoreTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        store.DB_PATH = Path(cls.tmp.name) / "test.db"
        store._initialized = False
        store.init()

    @classmethod
    def tearDownClass(cls):
        store.OFFLINE = False
        store._initialized = False
        try:
            while True:
                conn = store._pool.get_nowait()
                conn.close()
        except Exception:
            pass
        cls.tmp.cleanup()

    def setUp(self):
        store.OFFLINE = False

    def test_cache_ttl_and_offline(self):
        store.cache_set("k1", {"a": 1})
        self.assertEqual(store.cache_get("k1", 60), {"a": 1})
        with store._write_lock, store.connect() as conn:
            conn.execute("UPDATE cache SET fetched_at = ? WHERE key = ?", (time.time() - 3600, "k1"))
        self.assertIsNone(store.cache_get("k1", 60))
        store.OFFLINE = True
        try:
            self.assertEqual(store.cache_get("k1", 60), {"a": 1})
        finally:
            store.OFFLINE = False

    def test_cache_prefix_returns_latest(self):
        store.cache_set("pfx:a", {"v": 1})
        store.cache_set("pfx:b", {"v": 2})
        with store._write_lock, store.connect() as conn:
            conn.execute("UPDATE cache SET fetched_at = 100 WHERE key = 'pfx:a'")
            conn.execute("UPDATE cache SET fetched_at = 200 WHERE key = 'pfx:b'")
        self.assertEqual(store.cache_get_prefix("pfx:"), {"v": 2})
        self.assertIsNone(store.cache_get_prefix("nope:"))

    def test_to_builtin(self):
        class FakeNum:
            def item(self):
                return 3

        out = store.to_builtin({"a": float("nan"), "b": float("inf"), "c": [1, FakeNum()], "d": {1: "x"}})
        self.assertEqual(out, {"a": None, "b": None, "c": [1, 3], "d": {"1": "x"}})

    def test_stocks_upsert_preserves_pe_pb(self):
        store.stocks_upsert([
            {
                "code": "600519", "name": "贵州茅台", "industry": "食品饮料", "industry_l2": "白酒Ⅱ",
                "price": 1500.0, "pct": 1.0, "pe": 22.0, "pb": 7.0,
                "mktcap": 1.9e12, "float_cap": 1.9e12,
            }
        ])
        store.stocks_upsert([
            {
                "code": "600519", "name": "贵州茅台", "industry": None, "industry_l2": None,
                "price": None, "pct": None, "pe": None, "pb": None,
                "mktcap": None, "float_cap": None,
            }
        ])
        row = store.stocks_get(["600519"])["600519"]
        self.assertEqual(row["pe"], 22.0)
        self.assertEqual(row["pb"], 7.0)
        self.assertEqual(row["price"], 1500.0)
        self.assertEqual(row["industry"], "食品饮料")

    def test_stocks_set_industry_keeps_quotes(self):
        store.stocks_set_industry([{"code": "000001", "industry": "银行", "industry_l2": "银行Ⅱ"}])
        row = store.stocks_get(["000001"])["000001"]
        self.assertEqual(row["industry"], "银行")
        self.assertEqual(row["industry_l2"], "银行Ⅱ")

    def test_portfolio_crud(self):
        pid = store.portfolio_save("测试组合", [{"code": "000001", "name": "华夏成长", "weight": 100}])
        self.assertGreater(pid, 0)
        items = store.portfolio_list()
        target = next(x for x in items if x["id"] == pid)
        self.assertEqual(target["name"], "测试组合")
        pid2 = store.portfolio_save("测试组合", [{"code": "000001", "name": "华夏成长", "weight": 50}])
        self.assertEqual(pid, pid2)
        self.assertEqual(store.portfolio_list()[0]["items"][0]["weight"], 50)
        self.assertTrue(store.portfolio_delete(pid))
        self.assertFalse(store.portfolio_delete(pid))

    def test_market_replace_and_quarters(self):
        store.market_replace("2099Q1", [
            {"code": "000001", "name": "平安银行", "fund_count": 10, "total_shares": 1.0,
             "hold_value": 100.0, "free_ratio": 1.0, "change": "新进", "change_shares": 1.0,
             "change_ratio": 10.0, "change_value": 5.0},
        ])
        self.assertTrue(store.market_available("2099Q1"))
        self.assertIn("2099Q1", store.market_quarters())
        rows = store.market_rows("2099Q1")
        self.assertEqual(rows[0]["code"], "000001")

    def test_init_fast_path_does_not_block_on_write_lock(self):
        done = threading.Event()

        def worker():
            store.init()
            store.meta_get("anything")
            done.set()

        thread = threading.Thread(target=worker)
        with store._write_lock:
            thread.start()
            self.assertTrue(done.wait(timeout=1.0))
        thread.join()


if __name__ == "__main__":
    unittest.main()
