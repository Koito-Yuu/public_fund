"""Upstream data adapters for East Money / Tiantian Fund / Cninfo.

All network access lives here. Everything is cached in SQLite so repeated
dashboard requests never hammer upstream endpoints.
"""

from __future__ import annotations

import json
import math
import re
import threading
import time
import zlib
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from io import StringIO
from typing import Any, Callable

import pandas as pd
import requests

from . import store

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)
BASE_HEADERS = {
    "User-Agent": UA,
    "Accept": "*/*",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
}

TTL_UNIVERSE = 12 * 3600
TTL_MARKET = 2 * 3600
TTL_HOLDINGS = 6 * 3600
TTL_PINGZHONG = 12 * 3600
TTL_QUOTE = 1800
TTL_INDUSTRY = 7 * 24 * 3600
TTL_AUM = 24 * 3600
TTL_BENCHMARK = 12 * 3600
TTL_EXTRA = 12 * 3600
TTL_HOLDER = 24 * 3600
TTL_FLOWS = 7 * 24 * 3600

_session = requests.Session()
_session.headers.update(BASE_HEADERS)

_FETCH_LOCK_STRIPES = 64
_fetch_locks = [threading.Lock() for _ in range(_FETCH_LOCK_STRIPES)]

_universe_mem: list = [0.0, None, None]
_UNIVERSE_MEM_TTL = 1800
_quote_mem: dict[str, tuple[float, dict]] = {}
_industry_miss: dict[str, float] = {}
_holder_mem: list = [0.0, None]
_company_mem: list = [0.0, None]

_DETAIL_MEM_MAX = 512
_detail_mem: dict[str, tuple[float, Any]] = {}


def _mem_get(key: str, ttl: float) -> Any | None:
    item = _detail_mem.get(key)
    if not item:
        return None
    if store.OFFLINE or time.time() - item[0] < ttl:
        # 命中后移到末尾，实现近似 LRU
        _detail_mem.pop(key, None)
        _detail_mem[key] = item
        return item[1]
    return None


def _mem_set(key: str, value: Any) -> None:
    if key in _detail_mem:
        _detail_mem.pop(key, None)
    elif len(_detail_mem) >= _DETAIL_MEM_MAX:
        _detail_mem.pop(next(iter(_detail_mem)), None)
    _detail_mem[key] = (time.time(), value)


def _cached_detail(key: str, ttl: float) -> Any | None:
    cached = _mem_get(key, ttl)
    if cached is not None:
        return cached
    cached = store.cache_get(key, ttl)
    if cached is not None:
        _mem_set(key, cached)
    return cached


_bg_inflight: set[str] = set()
_bg_guard = threading.Lock()


def _refresh_bg(tag: str, fn) -> None:
    """后台刷新已过期的数据源缓存（stale-while-revalidate），同一来源只保留一个刷新任务。"""
    with _bg_guard:
        if tag in _bg_inflight:
            return
        _bg_inflight.add(tag)

    def _run():
        try:
            fn()
        except Exception:
            pass
        finally:
            with _bg_guard:
                _bg_inflight.discard(tag)

    threading.Thread(target=_run, daemon=True, name=f"datasource-refresh:{tag}").start()


class DataError(RuntimeError):
    pass


class NotFoundError(DataError):
    pass


def _lock_for(key: str) -> threading.Lock:
    # 使用固定数量的分段锁，避免每个基金代码常驻一把锁导致内存无限增长。
    index = zlib.crc32(key.encode("utf-8")) % _FETCH_LOCK_STRIPES
    return _fetch_locks[index]


def _offline_blocked() -> DataError:
    return DataError("离线只读模式：该数据未包含在预热快照中")


def _req(
    url: str,
    params: dict | None = None,
    *,
    headers: dict | None = None,
    timeout: int = 20,
    tries: int = 3,
) -> requests.Response:
    if store.OFFLINE:
        raise _offline_blocked()
    last: Exception | None = None
    for attempt in range(tries):
        try:
            resp = _session.get(url, params=params, headers=headers, timeout=timeout)
            if resp.status_code == 200:
                return resp
            last = DataError(f"HTTP {resp.status_code} for {url}")
        except requests.RequestException as exc:  # network hiccup
            last = exc
        time.sleep(0.6 * (attempt + 1))
    raise DataError(str(last) if last else f"request failed: {url}")


def _ak(fn: Callable, *args, tries: int = 2, **kwargs):
    if store.OFFLINE:
        raise _offline_blocked()
    last: Exception | None = None
    for attempt in range(max(1, tries)):
        try:
            return fn(*args, **kwargs)
        except Exception as exc:  # akshare wraps many upstream errors
            last = exc
            if attempt + 1 < max(1, tries):
                time.sleep(1.0 + attempt)
    raise DataError(f"{getattr(fn, '__name__', 'akshare call')} failed: {last}")


# ---------------------------------------------------------------- quarters ---

_QUARTER_END = {1: "03-31", 2: "06-30", 3: "09-30", 4: "12-31"}


def quarter_to_date(quarter: str) -> str:
    year, q = quarter.split("Q")
    return f"{year}-{_QUARTER_END[int(q)]}"


def date_to_quarter(value: str) -> str:
    d = pd.Timestamp(value)
    return f"{d.year}Q{(d.month - 1) // 3 + 1}"


def prev_year_quarter(quarter: str) -> str:
    year, q = quarter.split("Q")
    return f"{int(year) - 1}Q{q}"


def prev_quarter(quarter: str) -> str:
    year, q = quarter.split("Q")
    if int(q) == 1:
        return f"{int(year) - 1}Q4"
    return f"{year}Q{int(q) - 1}"


def recent_quarters(count: int = 9) -> list[str]:
    import calendar

    today = date.today()
    # The latest report period is the last *completed* quarter, plus a
    # disclosure lag: Q1/Q3 reports are due within ~15 days after quarter end.
    q = (today.month - 1) // 3 + 1
    year = today.year
    month = q * 3
    last_end = date(year, month, calendar.monthrange(year, month)[1])
    if today < last_end + pd.Timedelta(days=15):
        q -= 1
        if q == 0:
            q = 4
            year -= 1
    out = []
    for _ in range(count):
        out.append(f"{year}Q{q}")
        q -= 1
        if q == 0:
            q = 4
            year -= 1
    return out


def quarter_label(quarter: str) -> str:
    year, q = quarter.split("Q")
    return f"{year}年{'一二三四'[int(q) - 1]}季度"


def disclosure_kind(quarter: str) -> str:
    return "full" if quarter.endswith(("Q2", "Q4")) else "top10"


# 定期报告法定披露期（自然日近似）：季报 15 天、中报 60 天、年报 90 天
_DISCLOSURE_LAG_DAYS = {"Q1": 15, "Q2": 60, "Q3": 15, "Q4": 90}


def disclosure_window(quarter: str, today: date | None = None) -> bool:
    """报告期是否仍处于法定披露窗口内（窗口内数据可能仍在陆续更新）。"""
    try:
        end = date.fromisoformat(quarter_to_date(quarter))
    except (ValueError, TypeError):
        return False
    today = today or date.today()
    lag = _DISCLOSURE_LAG_DAYS.get(str(quarter)[-2:], 15)
    return end <= today <= end + timedelta(days=lag)


# ---------------------------------------------------------------- universe ---

_CATEGORY_RULES = (
    ("货币", "货币型"),
    ("FOF", "FOF"),
    ("REIT", "REITs"),
    ("QDII", "QDII"),
    ("海外", "QDII"),
    ("全球", "QDII"),
    ("债券", "债券型"),
    ("固收", "债券型"),
    ("指数", "指数型"),
    ("ETF", "指数型"),
    ("联接", "指数型"),
    ("股票", "股票型"),
    ("混合", "混合型"),
)


def category_of(fund_type: str | None) -> str:
    if not fund_type:
        return "其他"
    text = str(fund_type).upper()
    for needle, cat in _CATEGORY_RULES:
        if needle in text:
            return cat
    return "其他"


def _num(value: Any) -> float | None:
    if value is None:
        return None
    try:
        out = float(str(value).replace("%", "").replace(",", "").strip())
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def _int(value: Any) -> int | None:
    out = _num(value)
    return int(out) if out is not None else None


def _text(value: Any) -> str | None:
    if value is None or (isinstance(value, float) and not math.isfinite(value)):
        return None
    text = str(value).strip()
    return text or None


def _build_universe() -> list[dict]:
    import akshare as ak

    name_df = _ak(ak.fund_name_em)
    name_df = name_df.rename(
        columns={
            "基金代码": "code",
            "基金简称": "name",
            "基金类型": "type",
            "拼音缩写": "pinyin",
            "拼音全称": "pinyin_full",
        }
    )
    name_df["code"] = name_df["code"].astype(str).str.zfill(6)

    try:
        rank_df = _ak(ak.fund_open_fund_rank_em, symbol="全部")
    except DataError:
        rank_df = pd.DataFrame()

    if not rank_df.empty:
        rank_df = rank_df.rename(
            columns={
                "基金代码": "code",
                "基金简称": "rank_name",
                "日期": "nav_date",
                "单位净值": "nav",
                "累计净值": "acc_nav",
                "日增长率": "day_pct",
                "近1周": "r1w",
                "近1月": "r1m",
                "近3月": "r3m",
                "近6月": "r6m",
                "近1年": "r1y",
                "近2年": "r2y",
                "近3年": "r3y",
                "今年来": "ytd",
                "成立来": "since",
                "手续费": "fee_raw",
            }
        )
        rank_df["code"] = rank_df["code"].astype(str).str.zfill(6)
        keep = [
            "code", "rank_name", "nav_date", "nav", "acc_nav", "day_pct",
            "r1w", "r1m", "r3m", "r6m", "r1y", "r2y", "r3y", "ytd", "since", "fee_raw",
        ]
        rank_df = rank_df[[c for c in keep if c in rank_df.columns]].drop_duplicates("code")
    else:
        rank_df = pd.DataFrame(columns=["code"])

    try:
        rating_df = _ak(ak.fund_rating_all)
    except DataError:
        rating_df = pd.DataFrame()

    if not rating_df.empty:
        rating_df = rating_df.rename(
            columns={
                "代码": "code",
                "简称": "rating_name",
                "基金经理": "manager",
                "基金公司": "company",
                "5星评级家数": "five_star",
                "上海证券": "rating_sh",
                "招商证券": "rating_cms",
                "济安金信": "rating_jax",
                "晨星评级": "rating_ms",
                "手续费": "fee_decimal",
                "类型": "rating_type",
            }
        )
        rating_df["code"] = rating_df["code"].astype(str).str.zfill(6)
        rating_df = rating_df.drop_duplicates("code")
        rating_df = rating_df[
            [
                "code", "rating_name", "manager", "company", "five_star",
                "rating_sh", "rating_cms", "rating_jax", "rating_ms",
                "fee_decimal", "rating_type",
            ]
        ]

    df = name_df[["code", "name", "type"]].merge(rank_df, on="code", how="outer")
    df = df.merge(rating_df, on="code", how="left")
    if "rating_name" in df:
        df["name"] = df["name"].fillna(df["rating_name"])
    df["name"] = df["name"].fillna(df["code"])
    if "rating_type" in df.columns:
        df["type"] = df["rating_type"].fillna(df["type"])

    records: list[dict] = []
    for row in df.to_dict("records"):
        code = str(row.get("code") or "").zfill(6)
        if not code or code == "000000":
            continue
        fee = _num(row.get("fee_raw"))
        if fee is None and _num(row.get("fee_decimal")) is not None:
            fee = round(float(_num(row.get("fee_decimal"))) * 100, 4)
        rating_values = [
            _num(row.get("rating_sh")),
            _num(row.get("rating_cms")),
            _num(row.get("rating_jax")),
            _num(row.get("rating_ms")),
        ]
        ratings = [x for x in rating_values if x is not None and x > 0]
        fund_type = str(row.get("type") or "其他")
        records.append(
            {
                "code": code,
                "name": _text(row.get("name")) or code,
                "type": fund_type,
                "category": category_of(fund_type),
                "company": _text(row.get("company")),
                "manager": _text(row.get("manager")),
                "fee": fee,
                "rating_max": max(ratings) if ratings else None,
                "rating_ms": _num(row.get("rating_ms")),
                "five_star": _int(row.get("five_star")),
                "rating_sh": _num(row.get("rating_sh")),
                "rating_cms": _num(row.get("rating_cms")),
                "rating_jax": _num(row.get("rating_jax")),
                "nav": _num(row.get("nav")),
                "acc_nav": _num(row.get("acc_nav")),
                "nav_date": str(row.get("nav_date")) if row.get("nav_date") else None,
                "day_pct": _num(row.get("day_pct")),
                "r1w": _num(row.get("r1w")),
                "r1m": _num(row.get("r1m")),
                "r3m": _num(row.get("r3m")),
                "r6m": _num(row.get("r6m")),
                "r1y": _num(row.get("r1y")),
                "r2y": _num(row.get("r2y")),
                "r3y": _num(row.get("r3y")),
                "ytd": _num(row.get("ytd")),
                "since": _num(row.get("since")),
            }
        )
    records.sort(key=lambda x: x["code"])
    return records


def fund_universe(force: bool = False) -> list[dict]:
    now = time.time()
    if not force and _universe_mem[1] is not None and now - _universe_mem[0] < _UNIVERSE_MEM_TTL:
        return _universe_mem[1]
    if not force:
        cached = store.cache_get("universe:v2", TTL_UNIVERSE)
        if cached:
            _universe_mem[0], _universe_mem[1], _universe_mem[2] = now, cached, None
            return cached
        if not store.OFFLINE:
            stale = store.cache_get("universe:v2")
            if stale:
                _universe_mem[0], _universe_mem[1], _universe_mem[2] = now, stale, None
                _refresh_bg("universe", lambda: fund_universe(force=True))
                return stale
    with _lock_for("universe"):
        if not force:
            cached = store.cache_get("universe:v2", TTL_UNIVERSE)
            if cached:
                _universe_mem[0], _universe_mem[1], _universe_mem[2] = now, cached, None
                return cached
        records = _build_universe()
        if records:
            store.cache_set("universe:v2", records)
            _universe_mem[0], _universe_mem[1], _universe_mem[2] = time.time(), records, None
        return records


def universe_map() -> dict[str, dict]:
    rows = fund_universe()
    cached = _universe_mem[2]
    if cached is not None and _universe_mem[1] is rows:
        return cached
    mapping = {r["code"]: r for r in rows}
    if _universe_mem[1] is rows:
        _universe_mem[2] = mapping
    return mapping


def search_funds(query: str, limit: int = 12) -> list[dict]:
    q = (query or "").strip().lower()
    if not q:
        return []
    rows = fund_universe()
    scored = []
    for r in rows:
        name = (r.get("name") or "").lower()
        code = r["code"]
        if code == q:
            score = 0
        elif code.startswith(q):
            score = 1
        elif q in name:
            score = 2
        else:
            continue
        scored.append((score, -(r.get("r1y") or -999), r))
    scored.sort(key=lambda x: (x[0], x[1]))
    return [
        {
            "code": r["code"],
            "name": r.get("name"),
            "type": r.get("type"),
            "category": r.get("category"),
            "r1y": r.get("r1y"),
        }
        for _, _, r in scored[:limit]
    ]


# ------------------------------------------------------------- fund detail ---

def _js_var(text: str, name: str) -> Any | None:
    match = re.search(
        r"var\s+" + re.escape(name) + r"\s*=\s*(.*?);",
        text,
        re.S,
    )
    if not match:
        return None
    raw = match.group(1).strip()
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        if raw.startswith('"') and raw.endswith('"'):
            return raw[1:-1]
        return None


def fund_pingzhong(code: str) -> dict:
    key = f"pingzhong:v2:{code}"
    cached = _cached_detail(key, TTL_PINGZHONG)
    if cached:
        return cached
    with _lock_for(key):
        cached = _cached_detail(key, TTL_PINGZHONG)
        if cached:
            return cached
        resp = _req(
            f"https://fund.eastmoney.com/pingzhongdata/{code}.js",
            headers={"Referer": "https://fund.eastmoney.com/"},
            timeout=20,
        )
        text = resp.content.decode("utf-8", errors="ignore")
        payload = {
            "code": code,
            "name": _js_var(text, "fS_name"),
            "net_worth": _js_var(text, "Data_netWorthTrend") or [],
            "ac_worth": _js_var(text, "Data_ACWorthTrend") or [],
            "scale": _js_var(text, "Data_fluctuationScale"),
            "holders": _js_var(text, "Data_holderStructure"),
            "asset": _js_var(text, "Data_assetAllocation"),
            "evaluation": _js_var(text, "Data_performanceEvaluation"),
            "managers": _js_var(text, "Data_currentFundManager") or [],
            "grand_total": _js_var(text, "Data_grandTotal"),
            "source_rate": _js_var(text, "fund_sourceRate"),
            "rate": _js_var(text, "fund_Rate"),
            "raw_len": len(text),
        }
        if not payload["name"]:
            raise DataError(f"未找到基金 {code} 的净值数据")
        store.cache_set(key, payload)
        _mem_set(key, payload)
        return payload


def _clean_holdings_tables(html: str) -> list[dict]:
    labels = re.findall(r"<h4[^>]*>(.*?)</h4>", html, re.S)
    try:
        tables = pd.read_html(StringIO(html), converters={"股票代码": str})
    except Exception:
        # New funds / bond funds sometimes return an empty content block.
        return []
    out: list[dict] = []
    for idx, table in enumerate(tables):
        label = labels[idx] if idx < len(labels) else ""
        match = re.search(r"(\d{4}-\d{2}-\d{2})", label)
        if not match:
            continue
        report_date = match.group(1)
        table = table.copy()
        table.columns = [re.sub(r"[\s\u00a0]+", "", str(c)) for c in table.columns]

        def col(*needles: str) -> str | None:
            for c in table.columns:
                if all(n in c for n in needles):
                    return c
            return None

        c_code = col("股票代码")
        c_name = col("股票名称")
        c_weight = col("占净值比例")
        c_shares = col("持股数")
        c_value = col("持仓市值")
        if not (c_code and c_name and c_weight):
            continue
        rows = []
        for row in table.to_dict("records"):
            code = str(row.get(c_code) or "").strip()
            if not re.fullmatch(r"[0-9A-Za-z]{4,6}", code):
                continue
            name = str(row.get(c_name) or "").strip()
            weight = _num(row.get(c_weight))
            if weight is None:
                continue
            rows.append(
                {
                    "code": code,
                    "name": name,
                    "weight": round(weight, 3),
                    "shares_wan": _num(row.get(c_shares)) if c_shares else None,
                    "value_wan": _num(row.get(c_value)) if c_value else None,
                }
            )
        if not rows:
            continue
        rows.sort(key=lambda x: x["weight"], reverse=True)
        rows = rows[:10]
        out.append(
            {
                "date": report_date,
                "quarter": date_to_quarter(report_date),
                "stocks": rows,
            }
        )
    dedup: dict[str, dict] = {}
    for item in out:
        dedup[item["quarter"]] = item
    return sorted(dedup.values(), key=lambda x: x["date"], reverse=True)


def fund_holdings(code: str, years: int = 3) -> list[dict]:
    key = f"holdings:{code}"
    cached = _cached_detail(key, TTL_HOLDINGS)
    if cached is not None:
        return cached
    with _lock_for(key):
        cached = _cached_detail(key, TTL_HOLDINGS)
        if cached is not None:
            return cached
        this_year = date.today().year
        merged: dict[str, dict] = {}
        headers = {"Referer": f"https://fundf10.eastmoney.com/ccmx_{code}.html"}
        for year in range(this_year, this_year - years, -1):
            try:
                resp = _req(
                    "https://fundf10.eastmoney.com/FundArchivesDatas.aspx",
                    {
                        "type": "jjcc",
                        "code": code,
                        "topline": "10000",
                        "year": str(year),
                        "month": "",
                        "rt": str(time.time()),
                    },
                    headers=headers,
                )
            except DataError:
                continue
            text = resp.text
            match = re.search(r'content:"(.*?)",arryear', text, re.S)
            if not match:
                continue
            html = (
                match.group(1)
                .replace("\\'", "'")
                .replace('\\"', '"')
                .replace("\\/", "/")
            )
            for item in _clean_holdings_tables(html):
                merged[item["quarter"]] = item
        result = sorted(merged.values(), key=lambda x: x["date"], reverse=True)
        store.cache_set(key, result)
        _mem_set(key, result)
        return result


def fund_industry_alloc(code: str, years: int = 2) -> list[dict]:
    key = f"industry:{code}"
    cached = _cached_detail(key, TTL_INDUSTRY)
    if cached is not None:
        return cached
    with _lock_for(key):
        cached = _cached_detail(key, TTL_INDUSTRY)
        if cached is not None:
            return cached
        headers = {"Referer": "https://fundf10.eastmoney.com/"}
        by_date: dict[str, list[dict]] = {}
        this_year = date.today().year
        for year in range(this_year, this_year - years, -1):
            try:
                resp = _req(
                    "https://api.fund.eastmoney.com/f10/HYPZ/",
                    {
                        "fundCode": code,
                        "year": str(year),
                        "callback": f"jQuery1_{int(time.time())}",
                    },
                    headers=headers,
                )
            except DataError:
                continue
            text = resp.text
            start, end = text.find("("), text.rfind(")")
            if start < 0 or end <= start:
                continue
            try:
                payload = json.loads(text[start + 1 : end])
            except json.JSONDecodeError:
                continue
            data = payload.get("Data") or {}
            for quarter in data.get("QuarterInfos") or []:
                for item in quarter.get("HYPZInfo") or []:
                    report_date = item.get("FSRQ") or quarter.get("JZRQ")
                    name = item.get("HYMC")
                    weight = _num(item.get("ZJZBL"))
                    if not report_date or not name or weight is None:
                        continue
                    by_date.setdefault(report_date, []).append(
                        {
                            "name": name,
                            "weight": round(weight, 3),
                            "value_wan": _num(item.get("SZ")),
                        }
                    )
        result = [
            {
                "date": d,
                "quarter": date_to_quarter(d),
                "items": sorted(items, key=lambda x: x["weight"], reverse=True),
            }
            for d, items in by_date.items()
        ]
        result.sort(key=lambda x: x["date"], reverse=True)
        store.cache_set(key, result)
        _mem_set(key, result)
        return result


def fund_extra(code: str) -> dict:
    key = f"extra:{code}"
    cached = _cached_detail(key, TTL_EXTRA)
    if cached is not None:
        return cached
    with _lock_for(key):
        cached = _cached_detail(key, TTL_EXTRA)
        if cached is not None:
            return cached
        import akshare as ak

        out: dict[str, Any] = {"basic": {}, "achievement": [], "analysis": []}
        try:
            basic_df = _ak(ak.fund_individual_basic_info_xq, symbol=code)
            basic = {}
            for row in basic_df.to_dict("records"):
                value = row.get("value")
                if value is None or (isinstance(value, float) and math.isnan(value)):
                    value = None
                if value is not None and str(value) == "<NA>":
                    value = None
                basic[str(row.get("item"))] = value
            out["basic"] = basic
        except Exception:
            pass
        try:
            ach = _ak(ak.fund_individual_achievement_xq, symbol=code)
            rows = []
            for row in ach.to_dict("records"):
                rows.append(
                    {
                        "type": row.get("业绩类型"),
                        "period": row.get("周期"),
                        "return": _num(row.get("本产品区间收益")),
                        "drawdown": _num(row.get("本产品最大回撒")),
                        "rank_text": row.get("周期收益同类排名"),
                    }
                )
            out["achievement"] = rows
        except Exception:
            pass
        try:
            analysis = _ak(ak.fund_individual_analysis_xq, symbol=code)
            out["analysis"] = [
                {
                    "period": row.get("周期"),
                    "risk_return": _num(row.get("较同类风险收益比")),
                    "anti_risk": _num(row.get("较同类抗风险波动")),
                    "volatility": _num(row.get("年化波动率")),
                    "sharpe": _num(row.get("年化夏普比率")),
                    "drawdown": _num(row.get("最大回撤")),
                }
                for row in analysis.to_dict("records")
            ]
        except Exception:
            pass
        store.cache_set(key, out)
        _mem_set(key, out)
        return out


# --------------------------------------------------------- managers / scale ---

_manager_mem: list = [0.0, None]
_scale_mem: list = [0.0, None]


def manager_universe(force: bool = False) -> dict:
    now = time.time()
    if not force and _manager_mem[1] is not None and now - _manager_mem[0] < 600:
        return _manager_mem[1]
    cached = store.cache_get("manager_universe:v1", 24 * 3600)
    if cached and not force:
        _manager_mem[0], _manager_mem[1] = now, cached
        return cached
    if not force and not store.OFFLINE:
        stale = store.cache_get("manager_universe:v1")
        if stale:
            _manager_mem[0], _manager_mem[1] = now, stale
            _refresh_bg("manager_universe", lambda: manager_universe(force=True))
            return stale
    with _lock_for("manager_universe"):
        cached = store.cache_get("manager_universe:v1", 24 * 3600)
        if cached and not force:
            _manager_mem[0], _manager_mem[1] = now, cached
            return cached
        import akshare as ak

        try:
            df = _ak(ak.fund_manager_em)
        except DataError:
            return {"managers": [], "fund_map": {}}
        managers: dict[tuple, dict] = {}
        fund_map: dict[str, dict] = {}
        for row in df.to_dict("records"):
            name = str(row.get("姓名") or "").strip()
            company = str(row.get("所属公司") or "").strip()
            code = str(row.get("现任基金代码") or "").strip().zfill(6)
            fund_name = str(row.get("现任基金") or "").strip()
            if not name or not company or not re.fullmatch(r"\d{6}", code):
                continue
            days = _num(row.get("累计从业时间")) or 0
            years = round(days / 365.25, 2)
            aum = _num(row.get("现任基金资产总规模"))
            best = _num(row.get("现任基金最佳回报"))
            key = (name, company)
            manager = managers.setdefault(
                key,
                {
                    "name": name,
                    "company": company,
                    "years": years,
                    "aum": aum or 0,
                    "best_return": best,
                    "fund_codes": [],
                    "fund_names": [],
                },
            )
            manager["years"] = max(manager["years"], years)
            manager["aum"] = max(manager["aum"], aum or 0)
            if best is not None:
                manager["best_return"] = (
                    best if manager["best_return"] is None else max(manager["best_return"], best)
                )
            if code not in manager["fund_codes"]:
                manager["fund_codes"].append(code)
                manager["fund_names"].append(fund_name)
            entry = fund_map.setdefault(
                code,
                {"manager_years": 0.0, "manager_aum": 0.0, "managers": []},
            )
            entry["manager_years"] = max(entry["manager_years"], years)
            entry["manager_aum"] = max(entry["manager_aum"], aum or 0)
            if name not in entry["managers"]:
                entry["managers"].append(name)
        manager_list = sorted(
            managers.values(), key=lambda x: x.get("aum") or 0, reverse=True
        )
        for manager in manager_list:
            manager["fund_count"] = len(manager["fund_codes"])
        payload = {"managers": manager_list, "fund_map": fund_map}
        store.cache_set("manager_universe:v1", payload)
        _manager_mem[0], _manager_mem[1] = time.time(), payload
        return payload


def fund_scale_map(force: bool = False) -> dict:
    now = time.time()
    if not force and _scale_mem[1] is not None and now - _scale_mem[0] < 600:
        return _scale_mem[1]
    cached = store.cache_get("fund_scale_map:v1", 24 * 3600)
    if cached and not force:
        _scale_mem[0], _scale_mem[1] = now, cached
        return cached
    if not force and not store.OFFLINE:
        stale = store.cache_get("fund_scale_map:v1")
        if stale:
            _scale_mem[0], _scale_mem[1] = now, stale
            _refresh_bg("fund_scale_map", lambda: fund_scale_map(force=True))
            return stale
    with _lock_for("fund_scale_map"):
        cached = store.cache_get("fund_scale_map:v1", 24 * 3600)
        if cached and not force:
            _scale_mem[0], _scale_mem[1] = now, cached
            return cached
        import akshare as ak

        try:
            df = _ak(ak.fund_scale_open_sina)
        except DataError:
            return {}
        result = {}
        for row in df.to_dict("records"):
            code = str(row.get("基金代码") or "").strip().zfill(6)
            shares = _num(row.get("最近总份额"))
            nav = _num(row.get("单位净值"))
            if not re.fullmatch(r"\d{6}", code) or not shares or not nav:
                continue
            scale = shares * nav / 1e8
            if scale <= 0 or scale > 1e6:
                continue
            result[code] = {
                "scale": round(scale, 2),
                "established": str(row.get("成立日期"))[:10] if row.get("成立日期") else None,
                "shares": shares,
                "nav": nav,
            }
        store.cache_set("fund_scale_map:v1", result)
        _scale_mem[0], _scale_mem[1] = time.time(), result
        return result


def fund_holder_rows(code: str) -> list[dict]:
    try:
        resp = _req(
            "https://fundf10.eastmoney.com/FundArchivesDatas.aspx",
            {"type": "cyrjg", "code": code, "rt": str(time.time())},
            headers={"Referer": f"https://fundf10.eastmoney.com/cyrjg_{code}.html"},
            timeout=20,
            tries=2,
        )
    except DataError:
        return []
    match = re.search(r'content:"(.*?)"\s*[,}]', resp.text, re.S)
    if not match:
        return []
    html = match.group(1).replace("\\'", "'").replace('\\"', '"')
    try:
        tables = pd.read_html(StringIO(html))
    except Exception:
        return []
    if not tables:
        return []
    df = tables[0].copy()
    df.columns = [re.sub(r"[\s\u00a0]+", "", str(c)) for c in df.columns]

    def col(*needles: str) -> str | None:
        for c in df.columns:
            if all(n in c for n in needles):
                return c
        return None

    c_date = col("公告日期") or col("日期")
    c_inst = col("机构")
    c_indiv = col("个人")
    c_internal = col("内部")
    c_shares = col("总份额")
    rows = []
    for row in df.to_dict("records"):
        day = str(row.get(c_date))[:10]
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
            continue
        rows.append(
            {
                "code": code,
                "date": day,
                "institution": _num(row.get(c_inst)) if c_inst else None,
                "individual": _num(row.get(c_indiv)) if c_indiv else None,
                "internal": _num(row.get(c_internal)) if c_internal else None,
                "total_shares": _num(row.get(c_shares)) if c_shares else None,
            }
        )
    rows.sort(key=lambda x: x["date"], reverse=True)
    return rows




def fund_manager_history(code: str) -> list[dict]:
    key = f"manager_history:v1:{code}"
    cached = _cached_detail(key, 7 * 24 * 3600)
    if cached is not None:
        return cached
    with _lock_for(key):
        cached = _cached_detail(key, 7 * 24 * 3600)
        if cached is not None:
            return cached
        try:
            resp = _req(
                f"https://fundf10.eastmoney.com/jjjl_{code}.html",
                headers={"Referer": "https://fundf10.eastmoney.com/"},
                timeout=20,
                tries=2,
            )
            tables = pd.read_html(StringIO(resp.text))
        except (DataError, ValueError):
            return []
        table = None
        for candidate in tables:
            cols = [str(c) for c in candidate.columns]
            if "起始期" in cols and "基金经理" in cols:
                table = candidate
                break
        if table is None:
            return []
        rows = []
        for row in table.to_dict("records"):
            start = str(row.get("起始期") or "")[:10]
            if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", start):
                continue
            end = str(row.get("截止期") or "")[:10]
            if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", end):
                end = None
            rows.append(
                {
                    "start": start,
                    "end": end,
                    "manager": str(row.get("基金经理") or "").strip(),
                    "period": str(row.get("任职期间") or "").strip(),
                    "return": _num(row.get("任职回报")),
                    "current": end is None,
                }
            )
        rows.sort(key=lambda x: x["start"])
        store.cache_set(key, rows)
        _mem_set(key, rows)
        return rows


# ---------------------------------------------------------- fund reports ---

def _notice_pages(art_code: str, max_pages: int = 20) -> str:
    try:
        resp = _req(
            "https://np-cnotice-fund.eastmoney.com/api/content/ann",
            {"art_code": art_code, "client_source": "web_fund", "show_all": "1"},
            headers={"Referer": "https://fund.eastmoney.com/"},
            timeout=30,
            tries=2,
        )
        payload = resp.json()
        text = (payload.get("data") or {}).get("notice_content") or ""
        if text:
            return text
    except (DataError, ValueError):
        pass

    chunks = []
    for page in range(1, max_pages + 1):
        try:
            resp = _req(
                "https://np-cnotice-stock.eastmoney.com/api/content/ann",
                {"art_code": art_code, "client_source": "web", "page_index": str(page)},
                headers={"Referer": "https://fund.eastmoney.com/"},
                timeout=25,
                tries=2,
            )
            payload = resp.json()
        except (DataError, ValueError):
            break
        text = (payload.get("data") or {}).get("notice_content") or ""
        if not text:
            break
        chunks.append(text)
        if len(text) < 5000:
            break
        time.sleep(0.03)
    return "\n".join(chunks)


def _clean_report(text: str) -> str:
    text = text.replace("\r", "\n").replace("\u3000", " ").replace("\xa0", " ")
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{2,}", "\n", text)
    text = re.sub(r"(?<=[\u4e00-\u9fa5，。；：、）】])\n(?=[\u4e00-\u9fa5（【])", "", text)
    text = re.sub(r"(?<=[\u4e00-\u9fa5])\s+(?=[\u4e00-\u9fa5])", "", text)
    return text.strip()


def _find_section_start(text: str, start_word: str):
    matches = list(re.finditer(re.escape(start_word), text))
    for match in matches:
        tail = text[match.end() : match.end() + 100]
        if "......" in tail or "…" in tail:
            continue
        return match
    return matches[0] if matches else None


def _report_section(text: str, starts: list[str], stops: list[str], limit: int = 4000) -> str:
    for start_word in starts:
        match = _find_section_start(text, start_word)
        if match is None:
            continue
        rest = text[match.end() :].lstrip("：: \n")
        end = len(rest)
        for stop in stops:
            pos = rest.find(stop, 0, limit * 2)
            if pos > 30:
                end = min(end, pos)
        stop_heading = re.search(
            r"(?:4\.\d(?:\.\d+)?|5\.\d)\s*(?:报告期内|管理人对|管理人内部|投资组合报告|§)",
            rest[: limit + 500],
        )
        if stop_heading:
            end = min(end, stop_heading.start())
        snippet = rest[: min(end, limit)].strip()
        if snippet:
            return snippet
    return ""


def fund_report(code: str, report_type: str = "latest") -> dict:
    key = f"report:v4:{report_type}:{code}"
    fail_key = f"report:fail:v2:{report_type}:{code}"
    cached = _cached_detail(key, 7 * 24 * 3600)
    if cached is not None:
        return cached
    failed = _cached_detail(fail_key, 900)
    if failed is not None:
        return failed
    with _lock_for(key):
        cached = _cached_detail(key, 7 * 24 * 3600)
        if cached is not None:
            return cached
        try:
            resp = _req(
                "https://api.fund.eastmoney.com/f10/JJGG",
                {"fundcode": code, "pageIndex": "1", "pageSize": "200", "type": "0"},
                headers={"Referer": f"https://fundf10.eastmoney.com/jjgg_{code}.html"},
            )
            items = (resp.json() or {}).get("Data") or []
        except (DataError, ValueError):
            return {"available": False, "reports": []}
        candidates = []
        for item in items:
            title = str(item.get("TITLE") or "")
            if "摘要" in title:
                continue
            if "季度报告" in title:
                kind = "季报"
            elif "半年度报告" in title:
                kind = "中报"
            elif "年度报告" in title:
                kind = "年报"
            else:
                continue
            candidates.append({**item, "kind": kind})
        if not candidates:
            result = {"available": False, "reports": []}
            store.cache_set(key, result)
            _mem_set(key, result)
            return result
        if report_type == "annual":
            annual = [item for item in candidates if item["kind"] == "年报"]
            semi = [item for item in candidates if item["kind"] == "中报"]
            candidates = annual or semi or candidates
        latest = candidates[0]
        is_annual = latest["kind"] in ("年报", "中报")
        text = _clean_report(_notice_pages(latest["ID"], 40 if is_annual else 15))
        strategy = _report_section(
            text,
            [
                "报告期内基金投资策略和运作分析",
                "投资策略和运作分析",
                "投资策略和业绩表现的说明",
                "投资策略和业绩表现",
            ],
            ["报告期内基金的业绩表现", "4.4.2", "4.5 管理人对", "4.5管理人对", "§5"],
            3200,
        )
        performance = _report_section(
            text,
            ["报告期内基金的业绩表现", "基金业绩表现"],
            ["4.5 管理人对", "4.5管理人对", "4.6", "5.1", "§5"],
            1400,
        )
        outlook = _report_section(
            text,
            [
                "管理人对宏观经济、证券市场及行业走势的简要展望",
                "宏观经济、证券市场及行业走势的简要展望",
                "市场展望",
                "后市展望",
            ],
            ["4.6", "5.1", "§5", "§6"],
            2600,
        )
        if not strategy:
            strategy = _report_section(text, ["4.4"], ["4.5", "4.6", "§5"], 1600)
        result = {
            "available": bool(text),
            "title": latest.get("TITLE"),
            "date": latest.get("PUBLISHDATEDesc"),
            "kind": latest.get("kind"),
            "id": latest.get("ID"),
            "requested_type": report_type,
            "source": f"https://fund.eastmoney.com/gonggao/{code},{latest.get('ID')}.html",
            "strategy": strategy,
            "performance": performance,
            "outlook": outlook,
            "text_length": len(text),
        }
        if result["available"]:
            store.cache_set(key, result)
            _mem_set(key, result)
        else:
            store.cache_set(fail_key, result)
            _mem_set(fail_key, result)
        return result


# ------------------------------------------------------------------ quotes ---

def _tencent_symbol(code: str) -> str | None:
    if not re.fullmatch(r"\d{6}", code):
        return None
    if code.startswith("920"):
        return f"bj{code}"
    if code.startswith(("6", "9")):
        return f"sh{code}"
    if code.startswith(("0", "3")):
        return f"sz{code}"
    if code.startswith(("4", "8")):
        return f"bj{code}"
    return None


def _fetch_tencent_quotes(codes: list[str]) -> list[dict]:
    symbols = [_tencent_symbol(c) for c in codes]
    symbols = [s for s in symbols if s]
    if not symbols:
        return []
    resp = _req(
        "https://qt.gtimg.cn/q=" + ",".join(symbols),
        headers={"Referer": "https://finance.qq.com/"},
        timeout=20,
    )
    text = resp.content.decode("gbk", errors="ignore")
    out = []
    for line in text.splitlines():
        match = re.search(r'v_(?:sh|sz|bj)(\d{6})="(.*)";', line)
        if not match:
            continue
        code, body = match.group(1), match.group(2)
        parts = body.split("~")
        if len(parts) < 47:
            continue

        def num(idx: int) -> float | None:
            try:
                value = float(parts[idx])
            except (ValueError, IndexError):
                return None
            return value if math.isfinite(value) else None

        pe = num(39)
        pb = num(46)
        out.append(
            {
                "code": code,
                "name": parts[1],
                "price": num(3),
                "pct": num(32),
                "pe": pe if pe and pe > 0 else None,
                "pb": pb if pb and pb > 0 else None,
                "float_cap": (num(44) or 0) * 1e8 or None,
                "mktcap": (num(45) or 0) * 1e8 or None,
            }
        )
    return out


def _em_secid(code: str) -> str | None:
    if not re.fullmatch(r"\d{6}", code):
        return None
    # 北交所（4/8 开头及 920）使用市场代码 0，沪市 1，深市 0
    if code.startswith(("4", "8", "920")):
        return f"0.{code}"
    if code.startswith(("6", "9")):
        return f"1.{code}"
    return f"0.{code}"


def _fetch_eastmoney_quotes(codes: list[str]) -> list[dict]:
    """东方财富 push2 批量行情：单次可拉 100+ 只，含 PE/PB/总市值/流通市值。"""
    secids = [s for s in (_em_secid(c) for c in codes) if s]
    if not secids:
        return []
    resp = _req(
        "https://push2.eastmoney.com/api/qt/ulist.np/get",
        {
            "fltt": "2",
            "invt": "2",
            "secids": ",".join(secids),
            "fields": "f12,f14,f2,f3,f9,f23,f20,f21",
        },
        headers={"Referer": "https://quote.eastmoney.com/"},
        timeout=20,
    )
    payload = resp.json()
    diff = (payload.get("data") or {}).get("diff") or []
    out = []
    for item in diff:
        code = str(item.get("f12") or "")
        if not code:
            continue
        pe = _num(item.get("f9"))
        pb = _num(item.get("f23"))
        out.append(
            {
                "code": code,
                "name": item.get("f14") or "",
                "price": _num(item.get("f2")),
                "pct": _num(item.get("f3")),
                "pe": pe if pe and pe > 0 else None,
                "pb": pb if pb and pb > 0 else None,
                "float_cap": _num(item.get("f21")) or None,
                "mktcap": _num(item.get("f20")) or None,
            }
        )
    return out


_AK_SPOT = {"ts": 0.0, "rows": {}, "fail": 0.0}
_AK_SPOT_TTL = 600
_AK_SPOT_LOCK = threading.Lock()


def _fetch_akshare_quotes(codes: list[str]) -> list[dict]:
    """akshare（东方财富）A 股实时行情快照：全市场拉取一次后缓存复用。"""
    import akshare as ak

    now = time.time()
    rows = _AK_SPOT["rows"]
    fresh = bool(rows) and now - float(_AK_SPOT["ts"]) <= _AK_SPOT_TTL
    if not fresh:
        with _AK_SPOT_LOCK:
            now = time.time()
            rows = _AK_SPOT["rows"]
            fresh = bool(rows) and now - float(_AK_SPOT["ts"]) <= _AK_SPOT_TTL
            if not fresh:
                if now - float(_AK_SPOT["fail"]) < 120:
                    if not rows:
                        raise DataError("akshare 实时行情暂不可用")
                else:
                    try:
                        df = _ak(ak.stock_zh_a_spot_em, tries=1)
                    except DataError:
                        _AK_SPOT["fail"] = now
                        if not rows:
                            raise
                    else:
                        parsed: dict[str, dict] = {}
                        for item in df.to_dict("records"):
                            code = str(item.get("代码") or "").zfill(6)
                            if len(code) != 6 or not code.isdigit():
                                continue
                            pe = _num(item.get("市盈率-动态"))
                            pb = _num(item.get("市净率"))
                            parsed[code] = {
                                "code": code,
                                "name": item.get("名称") or "",
                                "price": _num(item.get("最新价")),
                                "pct": _num(item.get("涨跌幅")),
                                "pe": pe if pe and pe > 0 else None,
                                "pb": pb if pb and pb > 0 else None,
                                "float_cap": _num(item.get("流通市值")) or None,
                                "mktcap": _num(item.get("总市值")) or None,
                            }
                        if parsed:
                            _AK_SPOT["rows"] = parsed
                            _AK_SPOT["ts"] = now
                            _AK_SPOT["fail"] = 0.0
                            rows = parsed
                        else:
                            _AK_SPOT["fail"] = now
                            if not rows:
                                raise DataError("akshare 实时行情返回为空")
    if not rows:
        return []
    return [dict(rows[c]) for c in codes if c in rows]


def _fetch_quotes(codes: list[str]) -> list[dict]:
    """行情主源为 akshare 实时快照；akshare 不可用时降级到腾讯批量行情兜底。"""
    out: dict[str, dict] = {}
    try:
        for item in _fetch_akshare_quotes(codes):
            out[item["code"]] = item
    except DataError:
        pass
    missing = [c for c in codes if c not in out]
    if missing:
        for i in range(0, len(missing), 60):
            try:
                for item in _fetch_tencent_quotes(missing[i : i + 60]):
                    out[item["code"]] = item
            except DataError:
                continue
        if not out:
            try:
                for item in _fetch_eastmoney_quotes(missing):
                    out[item["code"]] = item
            except (DataError, ValueError):
                pass
    return list(out.values())


def _em_secucode(code: str) -> str:
    if code.startswith(("4", "8", "920")):
        suffix = "BJ"
    elif code.startswith(("6", "9")):
        suffix = "SH"
    else:
        suffix = "SZ"
    return f"{code}.{suffix}"


def _fetch_industry_batch(codes: list[str]) -> list[dict]:
    """东方财富数据中心批量接口，一次取多只股票的申万一级/二级行业。"""
    secucodes = [_em_secucode(c) for c in codes if re.fullmatch(r"\d{6}", c)]
    if not secucodes:
        return []
    flt = "(SECUCODE in (" + ",".join('"' + s + '"' for s in secucodes) + "))(BOARD_RANK<=2)"
    resp = _req(
        "https://datacenter.eastmoney.com/securities/api/data/v1/get",
        {
            "reportName": "RPT_F10_CORETHEME_BOARDTYPE",
            "columns": "SECUCODE,BOARD_NAME,BOARD_RANK",
            "filter": flt,
            "pageNumber": "1",
            "pageSize": str(min(len(secucodes) * 3, 500)),
            "source": "HSF10",
            "client": "PC",
        },
        headers={"Referer": "https://emweb.securities.eastmoney.com/"},
        timeout=20,
    )
    payload = resp.json()
    rows = ((payload.get("result") or {}).get("data") or []) if payload.get("success") else []
    by_code: dict[str, dict] = {}
    for row in rows:
        code = str(row.get("SECUCODE") or "").split(".")[0]
        name = row.get("BOARD_NAME")
        if not code or not name:
            continue
        try:
            rank = int(row.get("BOARD_RANK") or 99)
        except (TypeError, ValueError):
            rank = 99
        entry = by_code.setdefault(code, {})
        if rank == 1:
            entry["industry"] = name
        elif rank == 2:
            entry["industry_l2"] = name
    out = []
    for code, item in by_code.items():
        if item.get("industry"):
            out.append(
                {
                    "code": code,
                    "industry": item["industry"],
                    "industry_l2": item.get("industry_l2") or item["industry"],
                }
            )
    return out


def stock_quotes_cached(codes: list[str]) -> dict[str, dict]:
    """Quote rows already present in SQLite, without any network refresh."""
    if not codes:
        return {}
    rows = store.stocks_get([c for c in dict.fromkeys(codes) if _tencent_symbol(c)])
    return {code: row for code, row in rows.items() if row}


def stock_quotes(codes: list[str], max_age: float = TTL_QUOTE) -> dict[str, dict]:
    codes = [c for c in dict.fromkeys(codes) if _tencent_symbol(c)]
    if not codes:
        return {}
    if store.OFFLINE:
        rows = store.stocks_get(codes)
        return {c: rows[c] for c in codes if c in rows}
    now = time.time()
    mem_rows = {
        c: _quote_mem[c][1]
        for c in codes
        if c in _quote_mem and now - _quote_mem[c][0] <= max_age
    }
    db_codes = [c for c in codes if c not in mem_rows]
    cached = store.stocks_get(db_codes)
    cached.update(mem_rows)
    stale = [
        c
        for c in codes
        if c not in cached or now - (cached[c].get("updated_at") or 0) > max_age
    ]
    if stale:
        fresh: list[dict] = []
        for i in range(0, len(stale), 120):
            fresh.extend(_fetch_quotes(stale[i : i + 120]))
            time.sleep(0.08)
        if fresh:
            store.stocks_upsert(fresh)

    all_rows = store.stocks_get(codes)
    missing_industry = [
        c
        for c in codes
        if c in all_rows
        and (
            not all_rows[c].get("industry")
            or all_rows[c].get("industry") in ("其他", "未分类")
        )
        and now - _industry_miss.get(c, 0) > 7 * 24 * 3600
    ][:300]  # 单次最多补抓 300 只，按批请求避免逐只扇出
    if missing_industry:
        chunks = [missing_industry[i : i + 50] for i in range(0, len(missing_industry), 50)]

        def _fetch_industry_chunk(chunk: list[str]):
            try:
                return chunk, _fetch_industry_batch(chunk), True
            except (DataError, ValueError):
                return chunk, [], False

        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(_fetch_industry_chunk, chunks))
        industries = []
        for chunk, found, ok in results:
            by_code = {item["code"]: item for item in found}
            for code in chunk:
                item = by_code.get(code)
                if item:
                    industries.append(item)
                elif ok:
                    # 仅请求成功但确实无行业数据时才记为未命中；网络失败留待下次重试
                    _industry_miss[code] = now
        if industries:
            store.stocks_set_industry(industries)
            for item in industries:
                row = all_rows.get(item["code"])
                if row:
                    row["industry"] = item["industry"]
                    row["industry_l2"] = item["industry_l2"]
    for code, row in all_rows.items():
        _quote_mem[code] = (now, row)
    return {c: all_rows[c] for c in codes if c in all_rows}



# ------------------------------------------------------------------ market ---

def _fetch_market(quarter: str) -> list[dict]:
    report_date = quarter_to_date(quarter)
    rows: dict[str, dict] = {}
    headers = {"Referer": "https://data.eastmoney.com/"}
    page = 1
    pages = 1
    while page <= pages:
        resp = _req(
            "https://data.eastmoney.com/dataapi/zlsj/list",
            {
                "date": report_date,
                "type": "1",
                "zjc": "0",
                "sortField": "HOULD_NUM",
                "sortDirec": "1",
                "pageNum": str(page),
                "pageSize": "500",
                "p": str(page),
                "pageNo": str(page),
            },
            headers=headers,
        )
        try:
            payload = resp.json()
        except ValueError as exc:
            raise DataError(f"全市场持仓接口返回异常: {exc}") from exc
        if page == 1:
            pages = int(payload.get("pages") or 0)
        data = payload.get("data") or []
        if not data:
            break
        for item in data:
            code = str(item.get("SECURITY_CODE") or "")
            if not code:
                continue
            rows[code] = {
                "code": code,
                "name": item.get("SECURITY_NAME_ABBR"),
                "fund_count": _int(item.get("HOULD_NUM")) or 0,
                "total_shares": _num(item.get("TOTAL_SHARES")),
                "hold_value": _num(item.get("HOLD_VALUE")),
                "free_ratio": _num(item.get("FREESHARES_RATIO")),
                "change": item.get("HOLDCHA"),
                "change_shares": _num(item.get("HOLDCHA_NUM")),
                "change_ratio": _num(item.get("HOLDCHA_RATIO")),
                "change_value": _num(item.get("HOLDCHA_VALUE")),
            }
        page += 1
        time.sleep(0.12)
    return list(rows.values())


def market_quarter(quarter: str, force: bool = False, max_age: float | None = None) -> list[dict]:
    if max_age is None:
        max_age = 1800 if quarter >= recent_quarters(1)[0] else 7 * 24 * 3600
    if store.OFFLINE:
        rows = store.market_rows(quarter)
        if rows:
            return rows
        raise DataError(f"离线只读模式：{quarter} 未包含在预热快照中")
    ts = store.market_quarter_ts(quarter)
    if not force and ts and time.time() - ts < max_age:
        rows = store.market_rows(quarter)
        if rows:
            return rows
    with _lock_for(f"market:{quarter}"):
        ts = store.market_quarter_ts(quarter)
        if not force and ts and time.time() - ts < max_age:
            rows = store.market_rows(quarter)
            if rows:
                return rows
        try:
            rows = _fetch_market(quarter)
        except Exception:
            cached = store.market_rows(quarter)
            if cached:
                return cached
            raise
        if rows:
            store.market_replace(quarter, rows)
            store.meta_set(f"market_ts:{quarter}", str(time.time()))
        return store.market_rows(quarter)


def stock_extremes(quarter: str) -> dict[str, float | None]:
    rows = store.market_rows(quarter)
    values = [r["hold_value"] for r in rows if r.get("hold_value")]
    counts = [r["fund_count"] for r in rows if r.get("fund_count")]
    return {
        "max_value": max(values) if values else None,
        "max_count": max(counts) if counts else None,
        "total_value": sum(values) if values else 0,
        "total_count": sum(counts) if counts else 0,
    }


# -------------------------------------------------------------- other data ---

def company_aum() -> list[dict]:
    now = time.time()
    if _company_mem[1] is not None and now - _company_mem[0] < 3600:
        return _company_mem[1]
    cached = store.cache_get("company_aum", TTL_AUM)
    if cached:
        _company_mem[0], _company_mem[1] = now, cached
        return cached
    with _lock_for("company_aum"):
        cached = store.cache_get("company_aum", TTL_AUM)
        if cached:
            _company_mem[0], _company_mem[1] = now, cached
            return cached
        import akshare as ak

        try:
            df = _ak(ak.fund_aum_em)
        except DataError:
            return []
        rows = []
        for row in df.to_dict("records"):
            rows.append(
                {
                    "company": row.get("基金公司"),
                    "established": str(row.get("成立时间")) if row.get("成立时间") else None,
                    "aum": _num(row.get("全部管理规模")),
                    "fund_count": _int(row.get("全部基金数")),
                    "manager_count": _int(row.get("全部经理数")),
                    "updated": str(row.get("更新日期")) if row.get("更新日期") else None,
                }
            )
        rows.sort(key=lambda x: x.get("aum") or 0, reverse=True)
        store.cache_set("company_aum", rows)
        _company_mem[0], _company_mem[1] = time.time(), rows
        return rows


def market_holder_structure() -> dict:
    now = time.time()
    if _holder_mem[1] is not None and now - _holder_mem[0] < 600:
        return _holder_mem[1]
    cached = store.cache_get("holder_market:v1", TTL_HOLDER)
    if cached:
        _holder_mem[0], _holder_mem[1] = now, cached
        return cached
    with _lock_for("holder_market"):
        cached = store.cache_get("holder_market:v1", TTL_HOLDER)
        if cached:
            _holder_mem[0], _holder_mem[1] = now, cached
            return cached
        import akshare as ak

        try:
            df = _ak(ak.fund_hold_structure_em)
        except DataError:
            return {"dates": [], "institution": [], "individual": [], "internal": [], "latest": None}
        if df.empty:
            return {"dates": [], "institution": [], "individual": [], "internal": [], "latest": None}
        df = df.copy()
        # 天天基金当前列名存在“比列”错别字，按位置兼容更稳。
        cols = list(df.columns)
        date_col = next((c for c in cols if "日期" in str(c)), cols[1])
        count_col = next((c for c in cols if "家数" in str(c)), cols[2])
        inst_col = next((c for c in cols if "机构" in str(c)), cols[3])
        indiv_col = next((c for c in cols if "个人" in str(c)), cols[4])
        internal_col = next((c for c in cols if "内部" in str(c)), cols[5])
        share_col = next((c for c in cols if "总份额" in str(c)), cols[6] if len(cols) > 6 else None)
        rows = []
        for row in df.to_dict("records"):
            day = str(row.get(date_col))[:10]
            if not day or day == "NaT":
                continue
            rows.append(
                {
                    "date": day,
                    "fund_count": _int(row.get(count_col)),
                    "institution": _num(row.get(inst_col)),
                    "individual": _num(row.get(indiv_col)),
                    "internal": _num(row.get(internal_col)),
                    "total_shares": _num(row.get(share_col)) if share_col else None,
                }
            )
        rows.sort(key=lambda x: x["date"])
        if not rows:
            return {"dates": [], "institution": [], "individual": [], "internal": [], "latest": None}
        latest = rows[-1]
        prev = rows[-2] if len(rows) > 1 else None
        payload = {
            "dates": [r["date"] for r in rows],
            "fund_count": [r["fund_count"] for r in rows],
            "institution": [r["institution"] for r in rows],
            "individual": [r["individual"] for r in rows],
            "internal": [r["internal"] for r in rows],
            "total_shares": [r["total_shares"] for r in rows],
            "latest": latest,
            "prev": prev,
            "source": "天天基金 · 基金数据 · 持有人结构（全市场合计）",
        }
        store.cache_set("holder_market:v1", payload)
        _holder_mem[0], _holder_mem[1] = time.time(), payload
        return payload


def fund_share_flows(code: str) -> list[dict]:
    key = f"flows:{code}"
    cached = _cached_detail(key, TTL_FLOWS)
    if cached is not None:
        return cached
    with _lock_for(key):
        cached = _cached_detail(key, TTL_FLOWS)
        if cached is not None:
            return cached
        try:
            resp = _req(
                "https://fundf10.eastmoney.com/FundArchivesDatas.aspx",
                {"type": "gmbd", "code": code, "rt": str(time.time())},
                headers={"Referer": f"https://fundf10.eastmoney.com/gmbd_{code}.html"},
            )
        except DataError:
            return []
        text = resp.text
        match = re.search(r'content:"(.*?)"\s*[,}]', text, re.S)
        if not match:
            return []
        html = match.group(1).replace("\\'", "'").replace('\\"', '"')
        try:
            tables = pd.read_html(StringIO(html))
        except Exception:
            return []
        if not tables:
            return []
        df = tables[0].copy()
        df.columns = [re.sub(r"[\s\u00a0]+", "", str(c)) for c in df.columns]

        def col(*needles: str) -> str | None:
            for c in df.columns:
                if all(n in c for n in needles):
                    return c
            return None

        c_date = col("日期")
        c_sub = col("申购")
        c_red = col("赎回")
        c_shares = col("期末总份额")
        c_assets = col("期末净资产")
        c_change = col("净资产变动率")
        rows = []
        for row in df.to_dict("records"):
            day = str(row.get(c_date))[:10]
            if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
                continue
            sub = _num(row.get(c_sub)) if c_sub else None
            red = _num(row.get(c_red)) if c_red else None
            rows.append(
                {
                    "date": day,
                    "subscription": sub,
                    "redemption": red,
                    "net": round((sub or 0) - (red or 0), 4) if sub is not None or red is not None else None,
                    "total_shares": _num(row.get(c_shares)) if c_shares else None,
                    "net_assets": _num(row.get(c_assets)) if c_assets else None,
                    "asset_change": _num(row.get(c_change)) if c_change else None,
                }
            )
        rows.sort(key=lambda x: x["date"], reverse=True)
        store.cache_set(key, rows)
        _mem_set(key, rows)
        return rows


def stock_kline(code: str, days: int = 320) -> list[list]:
    """个股前复权日线：通过 akshare（腾讯证券）获取，按日期区间换算交易日数量。"""
    symbol = _tencent_symbol(code)
    if not symbol:
        return []
    key = f"stock:kline:v2:{code}:{days}"
    cached = _cached_detail(key, 3600)
    if cached is not None:
        return cached
    with _lock_for(key):
        cached = _cached_detail(key, 3600)
        if cached is not None:
            return cached
        import akshare as ak

        end = date.today()
        start = end - timedelta(days=int(days * 1.75) + 20)
        try:
            df = _ak(
                ak.stock_zh_a_hist_tx,
                symbol=symbol,
                start_date=start.strftime("%Y%m%d"),
                end_date=end.strftime("%Y%m%d"),
                adjust="qfq",
            )
        except DataError:
            return []
        values = []
        for item in df.to_dict("records"):
            day = str(item.get("date"))[:10]
            close = _num(item.get("close"))
            if re.fullmatch(r"\d{4}-\d{2}-\d{2}", day) and close is not None:
                values.append([day, close])
        values = values[-days:]
        if values:
            store.cache_set(key, values)
            _mem_set(key, values)
        return values


BENCHMARK_INDICES: tuple[dict, ...] = (
    {"id": "hs300", "name": "沪深300", "code": "000300", "symbol": "sh000300"},
    {"id": "sse", "name": "上证指数", "code": "000001", "symbol": "sh000001"},
    {"id": "szse", "name": "深证成指", "code": "399001", "symbol": "sz399001"},
    {"id": "csi500", "name": "中证500", "code": "000905", "symbol": "sh000905"},
    {"id": "csi1000", "name": "中证1000", "code": "000852", "symbol": "sh000852"},
    {"id": "csi800", "name": "中证800", "code": "000906", "symbol": "sh000906"},
    {"id": "chinext", "name": "创业板指", "code": "399006", "symbol": "sz399006"},
    {"id": "star50", "name": "科创50", "code": "000688", "symbol": "sh000688"},
    {"id": "sse50", "name": "上证50", "code": "000016", "symbol": "sh000016"},
    {"id": "csi_a500", "name": "中证A500", "code": "000510", "symbol": "sh000510"},
)
BENCHMARK_BY_ID: dict[str, dict] = {row["id"]: row for row in BENCHMARK_INDICES}
BENCHMARK_DEFAULT = "hs300"


def benchmark_catalog() -> list[dict]:
    return [{"id": row["id"], "name": row["name"]} for row in BENCHMARK_INDICES]


def _index_klines_akshare_em(code: str) -> list[list]:
    """akshare（东方财富）指数日线：一次返回指数发布以来完整历史。"""
    import akshare as ak

    df = _ak(
        ak.index_zh_hist_em,
        symbol=code,
        period="daily",
        start_date="19900101",
        end_date="20500101",
    )
    values = []
    for item in df.to_dict("records"):
        day = str(item.get("日期"))[:10]
        close = _num(item.get("收盘"))
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", day) and close is not None:
            values.append([day, close])
    return values


def _index_klines_akshare_tx(symbol: str) -> list[list]:
    """akshare（腾讯证券）指数日线兜底。"""
    import akshare as ak

    df = _ak(
        ak.stock_zh_a_hist_tx,
        symbol=symbol,
        start_date="19900101",
        end_date=date.today().strftime("%Y%m%d"),
        adjust="",
    )
    values = []
    for item in df.to_dict("records"):
        day = str(item.get("date"))[:10]
        close = _num(item.get("close"))
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", day) and close is not None:
            values.append([day, close])
    return values


def benchmark_series(benchmark_id: str = BENCHMARK_DEFAULT) -> dict:
    spec = BENCHMARK_BY_ID.get(benchmark_id) or BENCHMARK_BY_ID[BENCHMARK_DEFAULT]
    bid = spec["id"]
    key = f"benchmark:{bid}:v3"
    cached = _cached_detail(key, TTL_BENCHMARK)
    if cached:
        return cached
    with _lock_for(key):
        cached = _cached_detail(key, TTL_BENCHMARK)
        if cached:
            return cached
        values: list[list] = []
        source = ""
        try:
            values = _index_klines_akshare_em(spec["code"])
            source = "akshare · 东方财富"
        except (DataError, ValueError):
            values = []
        if len(values) < 60:
            try:
                fallback = _index_klines_akshare_tx(spec["symbol"])
                if len(fallback) > len(values):
                    values = fallback
                    source = "akshare · 腾讯证券"
            except (DataError, ValueError):
                pass
        result = {"id": bid, "name": spec["name"], "values": values, "source": source}
        if values:
            store.cache_set(key, result)
            _mem_set(key, result)
        return result


def data_freshness_note() -> str:
    now = datetime.now(timezone.utc).astimezone()
    return now.strftime("%Y-%m-%d %H:%M")
