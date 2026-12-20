import math
import unittest
from datetime import date, timedelta

from fundlib import analytics as an


class SliceRangeTest(unittest.TestCase):
    def test_year_spans_on_leap_day(self):
        points = [["2023-01-03", 1.0], ["2024-02-29", 1.2]]
        for span in ("1y", "3y", "5y"):
            out = an.slice_range(points, span)
            self.assertTrue(out)

    def test_ytd_and_month_span(self):
        points = [["2023-12-29", 2.0], ["2024-01-02", 2.1], ["2024-03-29", 2.2]]
        self.assertEqual(an.slice_range(points, "ytd"), points[1:])
        self.assertEqual(len(an.slice_range(points, "1m")), 1)

    def test_all_returns_copy(self):
        points = [["2024-01-02", 1.0]]
        out = an.slice_range(points, "all")
        self.assertEqual(out, points)
        self.assertIsNot(out, points)


class MetricsTest(unittest.TestCase):
    def test_metrics_basic(self):
        points = [["2023-01-02", 1.0], ["2023-12-29", 1.1]]
        m = an.metrics(points)
        self.assertEqual(m["total_return"], 10.0)
        self.assertEqual(m["max_drawdown"], 0.0)
        self.assertEqual(m["win_rate"], 100.0)
        self.assertIsNone(m["volatility"])

    def test_metrics_empty(self):
        m = an.metrics([["2024-01-02", 1.0]])
        self.assertEqual(m["days"], 0)
        self.assertIsNone(m["total_return"])

    def test_drawdown_series(self):
        out = an.drawdown_series([["2024-01-02", 100], ["2024-01-03", 120], ["2024-01-04", 90]])
        self.assertEqual([x[1] for x in out], [0.0, 0.0, -25.0])

    def test_downsample(self):
        points = [[f"2024-01-{i:02d}", i] for i in range(1, 21)]
        out = an.downsample(points, max_points=5)
        self.assertLessEqual(len(out), 7)
        self.assertEqual(out[-1], points[-1])


class HoldingChangeTest(unittest.TestCase):
    def test_actions_and_stats(self):
        latest = [
            {"code": "A", "name": "甲", "weight": 8.0, "shares_wan": 120, "value_wan": 1000},
            {"code": "B", "name": "乙", "weight": 2.0, "shares_wan": 50, "value_wan": 500},
            {"code": "C", "name": "丙", "weight": 3.0, "shares_wan": 10, "value_wan": 100},
        ]
        previous = [
            {"code": "A", "name": "甲", "weight": 5.0, "shares_wan": 100, "value_wan": 900},
            {"code": "B", "name": "乙", "weight": 6.0, "shares_wan": 100, "value_wan": 800},
            {"code": "D", "name": "丁", "weight": 4.0, "shares_wan": 20, "value_wan": 200},
        ]
        res = an.holding_change(latest, previous)
        actions = {item["code"]: item["action"] for item in res["items"]}
        self.assertEqual(actions["C"], "新进")
        self.assertEqual(actions["D"], "清仓")
        self.assertEqual(actions["A"], "加仓")
        self.assertEqual(actions["B"], "减仓")
        self.assertEqual(res["new_count"], 1)
        self.assertEqual(res["exit_count"], 1)
        self.assertAlmostEqual(res["retention"], 66.7, places=1)

    def test_empty_previous(self):
        res = an.holding_change([], [])
        self.assertEqual(res["items"], [])
        self.assertIsNone(res["retention"])


class RiskMetricsTest(unittest.TestCase):
    def _series(self, n=60, sign=0):
        start = date(2024, 1, 1)
        days = []
        d = start
        while len(days) < n:
            if d.weekday() < 5:
                days.append(d)
            d += timedelta(days=1)
        pv = [100.0]
        bv = [100.0]
        for i in range(1, n):
            if sign > 0:
                rp = 0.002 + 0.001 * (i % 3)
                rb = 0.001 + 0.001 * (i % 2)
            else:
                rp = 0.004 if i % 3 else -0.006
                rb = 0.003 if i % 4 else -0.004
            pv.append(pv[-1] * (1 + rp))
            bv.append(bv[-1] * (1 + rb))
        return (
            [[d.isoformat(), v] for d, v in zip(days, pv)],
            [[d.isoformat(), v] for d, v in zip(days, bv)],
        )

    def test_standard_outputs(self):
        pts, bench = self._series()
        res = an.risk_metrics(pts, bench)
        self.assertGreaterEqual(res["observations"], 50)
        self.assertIsNotNone(res["beta"])
        self.assertIsNotNone(res["tracking_error"])
        self.assertIsNotNone(res["sortino"])
        self.assertIsNotNone(res["downside_deviation"])

    def test_sortino_none_without_downside(self):
        pts, bench = self._series(sign=1)
        res = an.risk_metrics(pts, bench)
        self.assertIsNone(res["downside_deviation"])
        self.assertIsNone(res["sortino"])

    def test_insufficient_data(self):
        res = an.risk_metrics([["2024-01-02", 100.0]], [])
        self.assertEqual(res["observations"], 0)


class BacktestTest(unittest.TestCase):
    def test_strategies_and_metrics(self):
        start = date(2024, 1, 1)
        days = []
        d = start
        while len(days) < 120:
            if d.weekday() < 5:
                days.append(d.isoformat())
            d += timedelta(days=1)
        nav = {
            "A": [[day, 100 + i] for i, day in enumerate(days)],
            "B": [[day, 100 + (i % 7)] for i, day in enumerate(days)],
        }
        bench = {"name": "沪深300", "values": [[day, 100 + i * 0.5] for i, day in enumerate(days)]}
        res = an.portfolio_backtest(nav, {"A": 60, "B": 40}, "3y", bench)
        self.assertEqual(set(res["strategies"]), {"none", "monthly", "quarterly", "annual"})
        self.assertEqual(res["strategies"]["none"]["rebalances"], 0)
        self.assertGreater(res["strategies"]["monthly"]["rebalances"], 0)
        self.assertIsNotNone(res["benchmark"])
        self.assertEqual(len(res["contributions"]), 2)
        self.assertAlmostEqual(sum(c["weight"] for c in res["contributions"]), 100.0, places=1)

    def test_no_data(self):
        res = an.portfolio_backtest({}, {}, "3y")
        self.assertEqual(res["strategies"], {})


class HelpersTest(unittest.TestCase):
    def test_rank_parse_and_manager_years(self):
        self.assertEqual(an.rank_parse("12/340")[:2], (12, 340))
        self.assertEqual(an.rank_parse("--"), (None, None, None))
        self.assertEqual(an.rank_parse(None), (None, None, None))
        self.assertEqual(an.manager_years("8年又180天"), 8 + 180 / 365)
        self.assertEqual(an.manager_years("3年"), 3.0)
        self.assertIsNone(an.manager_years(""))

    def test_overlap_matrix(self):
        res = an.overlap_matrix({
            "A": [{"code": "1", "weight": 8}, {"code": "2", "weight": 2}],
            "B": [{"code": "1", "weight": 5}, {"code": "2", "weight": 7}],
        })
        self.assertEqual(res["matrix"], [[10.0, 7.0], [7.0, 12.0]])

    def test_portfolio_holdings(self):
        res = an.portfolio_holdings([
            {"code": "A", "name": "甲", "weight": 50, "holdings": [{"code": "1", "name": "X", "weight": 10}]},
            {"code": "B", "name": "乙", "weight": 50, "holdings": [{"code": "1", "name": "X", "weight": 20}]},
        ])
        self.assertEqual(res["stocks"][0]["code"], "1")
        self.assertEqual(res["stocks"][0]["fund_count"], 2)
        self.assertAlmostEqual(res["stocks"][0]["weight"], 15.0, places=2)


if __name__ == "__main__":
    unittest.main()
