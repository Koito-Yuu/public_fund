import threading
import unittest
from datetime import date

from fundlib import datasource as ds
from fundlib import service
from fundlib import store


class DisclosureWindowTest(unittest.TestCase):
    def test_quarterly_report_window(self):
        self.assertFalse(ds.disclosure_window("2026Q3", date(2026, 9, 29)))
        self.assertTrue(ds.disclosure_window("2026Q3", date(2026, 10, 1)))
        self.assertTrue(ds.disclosure_window("2026Q3", date(2026, 10, 15)))
        self.assertFalse(ds.disclosure_window("2026Q3", date(2026, 10, 16)))
        self.assertFalse(ds.disclosure_window("2026Q3", date(2026, 12, 20)))

    def test_semiannual_and_annual_window(self):
        self.assertTrue(ds.disclosure_window("2026Q2", date(2026, 8, 29)))
        self.assertFalse(ds.disclosure_window("2026Q2", date(2026, 8, 30)))
        self.assertTrue(ds.disclosure_window("2026Q4", date(2027, 3, 31)))
        self.assertFalse(ds.disclosure_window("2026Q4", date(2027, 4, 1)))

    def test_invalid_quarter(self):
        self.assertFalse(ds.disclosure_window("bad"))


class DatasourceHelpersTest(unittest.TestCase):
    def setUp(self):
        self._offline = store.OFFLINE

    def tearDown(self):
        store.OFFLINE = self._offline

    def test_quarter_helpers(self):
        self.assertEqual(ds.quarter_to_date("2026Q3"), "2026-09-30")
        self.assertEqual(ds.prev_quarter("2026Q1"), "2025Q4")
        self.assertEqual(ds.prev_quarter("2026Q3"), "2026Q2")
        self.assertEqual(ds.prev_year_quarter("2026Q1"), "2025Q1")
        self.assertEqual(ds.disclosure_kind("2026Q2"), "full")
        self.assertEqual(ds.disclosure_kind("2026Q3"), "top10")
        recent = ds.recent_quarters(6)
        self.assertEqual(len(recent), 6)
        self.assertRegex(recent[0], r"^\d{4}Q[1-4]$")

    def test_category_of(self):
        self.assertEqual(ds.category_of("货币型"), "货币型")
        self.assertEqual(ds.category_of("股票型"), "股票型")
        self.assertEqual(ds.category_of("混合型-偏股"), "混合型")
        self.assertEqual(ds.category_of("QDII"), "QDII")
        self.assertEqual(ds.category_of(None), "其他")

    def test_secid_mapping(self):
        self.assertEqual(ds._em_secid("600519"), "1.600519")
        self.assertEqual(ds._em_secid("300308"), "0.300308")
        self.assertEqual(ds._em_secid("920045"), "0.920045")
        self.assertIsNone(ds._em_secid("abc"))
        self.assertEqual(ds._em_secucode("600519"), "600519.SH")
        self.assertEqual(ds._em_secucode("000001"), "000001.SZ")
        self.assertEqual(ds._em_secucode("920045"), "920045.BJ")

    def test_offline_blocks_network(self):
        store.OFFLINE = True
        with self.assertRaises(ds.DataError):
            ds._req("https://example.invalid/never")
        with self.assertRaises(ds.DataError):
            ds._ak(lambda: 1)


class ServiceHelpersTest(unittest.TestCase):
    def test_bounded_cache_lru(self):
        cache = {}
        service._bounded_put(cache, "a", 1, 2)
        service._bounded_put(cache, "b", 2, 2)
        self.assertEqual(service._bounded_get(cache, "a"), 1)  # a 变为最近使用
        service._bounded_put(cache, "c", 3, 2)
        self.assertNotIn("b", cache)
        self.assertIn("a", cache)
        self.assertIn("c", cache)

    def test_num_and_pct_change(self):
        self.assertEqual(service._num("1.236", 2), 1.24)
        self.assertIsNone(service._num(float("nan")))
        self.assertIsNone(service._num(None))
        self.assertAlmostEqual(service._pct_change(110, 100), 10.0, places=6)
        self.assertIsNone(service._pct_change(1, 0))
        self.assertIsNone(service._pct_change(None, 10))

    def test_parse_scale(self):
        # Data_fluctuationScale 实际格式：series 为按报告期排列的点列表
        scale = service._parse_scale({
            "scale": {
                "categories": ["2024-12-31", "2025-06-30"],
                "series": [
                    {"y": 10.0, "mom": "10%"},
                    {"y": 12.5, "mom": "25.0%"},
                ],
            }
        })
        self.assertEqual(scale["latest"], 12.5)
        self.assertEqual(scale["mom"], 25.0)
        self.assertEqual(scale["latest_date"], "2025-06-30")

    def test_fund_base_name(self):
        self.assertEqual(service._fund_base_name("华夏成长混合A"), "华夏成长混合")
        self.assertEqual(service._fund_base_name("易方达蓝筹精选混合（QDII）C类"), "易方达蓝筹精选混合")

    def test_spawn_refresh_dedupes(self):
        started = threading.Event()
        release = threading.Event()
        calls = []

        def job():
            calls.append(1)
            started.set()
            release.wait(2)

        service._spawn_refresh("test:tag", job)
        self.assertTrue(started.wait(1))
        service._spawn_refresh("test:tag", job)
        release.set()
        # 等待后台线程收尾
        import time
        for _ in range(50):
            with service._refresh_guard:
                if "test:tag" not in service._refresh_inflight:
                    break
            time.sleep(0.02)
        self.assertEqual(len(calls), 1)


if __name__ == "__main__":
    unittest.main()
