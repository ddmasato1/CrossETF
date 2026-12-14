#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""跨境ETF标的、行情计算和后台收盘调度；独立于HTTP请求。"""

import math
import os
import re
import sys
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor

from app.core.config import APP_VERSION, DATA_DIR
from app.market.history import record_daily_history, has_archived_date
from app.core.storage import read_json, write_json

CACHE_TTL = 3
SYMBOLS_CACHE_FILE = os.path.join(DATA_DIR, "nasdaq_symbols_cache.json")

# 内置名单同时提供线上匹配费率，避免同一代码维护两份数值。
def _etf(code, name, fee, index_name, **extra):
    symbol = ("sh" if code.startswith("513") else "sz") + code
    return dict(code=code, name=name, symbol=symbol, fee=fee, index_name=index_name, **extra)


NDX = "纳斯达克100指数(^NDX)"
SPX = "标普500指数(^SPX)"
DEFAULT_BROAD_ETFS = [
    _etf("513390", "纳指100ETF博时", "0.65%", NDX),
    _etf("513110", "纳指ETF华泰柏瑞", "1.00%", NDX),
    _etf("159513", "纳斯达克100ETF大成", "1.00%", NDX),
    _etf("159632", "纳斯达克ETF华安", "0.80%", NDX),
    _etf("159659", "纳斯达克100ETF招商", "0.65%", NDX),
    _etf("159660", "纳指ETF汇添富", "0.65%", NDX),
    _etf("513870", "纳指ETF富国", "0.60%", NDX),
    _etf("513300", "纳斯达克ETF华夏", "0.80%", NDX),
    _etf("159696", "纳指ETF易方达", "0.60%", NDX),
    _etf("159941", "纳指ETF广发", "1.00%", NDX),
    _etf("159501", "纳指ETF嘉实", "0.60%", NDX),
    _etf("513100", "纳指ETF国泰", "0.80%", NDX),
]
DEFAULT_SECTOR_ETFS = [
    _etf("159509", "纳指科技ETF景顺", "1.00%", "纳斯达克科技市值加权指数(NDXT)", note="跟踪科技细分指数，非纳指100宽基"),
    _etf("513290", "纳指生物科技ETF汇添富", "0.65%", "纳斯达克生物科技指数(NBI)", note="跟踪生物科技细分指数，非纳指100宽基"),
]
DEFAULT_SP500_ETFS = [
    _etf("513500", "标普500ETF博时", "0.80%", SPX),
    _etf("159612", "标普500ETF国泰", "0.75%", SPX),
    _etf("159655", "标普500ETF华夏", "0.75%", SPX),
    _etf("513650", "标普500ETF南方", "0.75%", SPX),
]
ETF_TOTAL_FEES = {x["code"]: x["fee"] for x in DEFAULT_BROAD_ETFS + DEFAULT_SECTOR_ETFS + DEFAULT_SP500_ETFS}

# 行情内存缓存
cache_data = {
    "timestamp": 0,
    "payload": None
}
market_data_lock = threading.Lock()

# 标的池内存缓存
symbols_registry = {
    "status": "uninitialized",
    "status_desc": "尚未初始化",
    "cached_date": "",
    "updated_at": "",
    "broad_etfs": [],
    "sector_etfs": [],
    "sp500_etfs": []
}


def fetch_url(url, referer=None, timeout=4):
    """通用 HTTP 请求封装"""
    headers = {
        "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    }
    if referer:
        headers["Referer"] = referer
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            for encoding in ["gbk", "utf-8", "gb2312"]:
                try:
                    return raw.decode(encoding)
                except UnicodeDecodeError:
                    continue
            return raw.decode("utf-8", errors="ignore")
    except Exception as e:
        print(f"[Warning] Fetching {url}: {e}", file=sys.stderr)
        return ""


def discover_etfs_online(force=False):
    """
    标的池管理状态机：
    1. 首选尝试在线抓取天天基金官方全量公募库；
    2. 在线拉取成功后，自动持久化写入本地 nasdaq_symbols_cache.json；
    3. 若当天在线获取失败，自动读取前日缓存兜底，保障服务平稳可用。
    """
    today_str = time.strftime("%Y-%m-%d")
    now_str = time.strftime("%Y-%m-%d %H:%M:%S")

    # 如果非强制刷新，且内存中已是当日最新在线数据，直接复用
    if not force and symbols_registry["broad_etfs"] and (symbols_registry["cached_date"] == today_str) and (symbols_registry["status"] == "online_fresh"):
        return symbols_registry

    # 尝试在线抓取
    url = "http://fund.eastmoney.com/js/fundcode_search.js"
    content = fetch_url(url, timeout=5)

    broad_list = []
    sector_list = []
    sp500_list = []

    if content:
        # 正则提取全量公募基金 [代码, 拼音, 名称, 类型, 全拼]
        items = re.findall(r'\[\"(\d{6})\",\"([^\"]*)\",\"([^\"]+)\",\"([^\"]+)\",\"([^\"]+)\"\]', content)
        for code, _, name, _, _ in items:
            if not code.startswith(("159", "513")) or "ETF" not in name:
                continue
            if "纳指" in name or "纳斯达克" in name:
                # 生物科技优先于科技。
                if "生物" in name or "医药" in name:
                    index, note = "纳斯达克生物科技指数(NBI)", "跟踪生物科技细分指数，非纳指100宽基"
                elif "科技" in name:
                    index, note = "纳斯达克科技市值加权指数(NDXT)", "跟踪科技细分指数，非纳指100宽基"
                elif "半导体" in name:
                    index, note = "纳斯达克半导体细分指数", "跟踪半导体行业细分指数，非纳指100宽基"
                else:
                    index, note = NDX, "纳指100核心综合宽基"
                group = broad_list if index == NDX else sector_list
                group.append(_etf(code, name, ETF_TOTAL_FEES.get(code, "0.65%"), index,
                                  is_sector=index != NDX, note=note))
            if any(k in name for k in ("标普500", "S&P500", "S&P 500")):
                if not any(k in name for k in ("油气", "生物", "消费", "红利", "信息", "科技", "医药")):
                    sp500_list.append(_etf(code, name, ETF_TOTAL_FEES.get(code, "0.75%"), SPX,
                                           is_sector=False, note="标普500核心宽基"))

    # 路径 1: 在线拉取成功 -> 更新内存并持久化写入本地缓存
    if broad_list or sp500_list:
        log_msg = f"[Sync] 标的在线拉取成功并已持久化缓存: 宽基 {len(broad_list)} 只, 细分 {len(sector_list)} 只, 标普500 {len(sp500_list)} 只"
        groups = dict(broad_etfs=broad_list, sector_etfs=sector_list, sp500_etfs=sp500_list,
                      cached_date=today_str, updated_at=now_str)
        symbols_registry.update(groups, status="online_fresh", last_log=log_msg,
                                status_desc=f"🟢 当日在线最新 ({now_str})")
        try:
            cache_payload = dict(groups, status="cached_fallback", broad_count=len(broad_list),
                                 sector_count=len(sector_list), sp500_count=len(sp500_list))
            write_json(SYMBOLS_CACHE_FILE, cache_payload, ensure_ascii=False, indent=2)
            print(log_msg)
        except Exception as e:
            print(f"[Warning] 写入本地缓存失败: {e}", file=sys.stderr)

        return symbols_registry

    try:
        saved = read_json(SYMBOLS_CACHE_FILE, default=None)
        if isinstance(saved, dict):
            day = saved.get("cached_date", "")
            symbols_registry.update(
                status="cached_fallback", status_desc=f"🟡 自动使用前日缓存 ({saved.get('cached_date', '历史')})",
                cached_date=day, updated_at=saved.get("updated_at", ""),
                broad_etfs=saved.get("broad_etfs") or DEFAULT_BROAD_ETFS,
                sector_etfs=saved.get("sector_etfs") or DEFAULT_SECTOR_ETFS,
                sp500_etfs=saved.get("sp500_etfs") or DEFAULT_SP500_ETFS,
                last_log=f"[Fallback] ⚠️ 在线拉取失败/未响应，已自动降级使用前日持久化缓存 (缓存日期: {day})")
            print(symbols_registry["last_log"])
            return symbols_registry
    except Exception as e:
        print(f"[Warning] 读取前日缓存失败: {e}", file=sys.stderr)

    symbols_registry.update(
        status="emergency_default", status_desc="🔴 极冷启动且无网，使用出厂预置标的",
        cached_date=today_str, updated_at=now_str, broad_etfs=DEFAULT_BROAD_ETFS,
        sector_etfs=DEFAULT_SECTOR_ETFS, sp500_etfs=DEFAULT_SP500_ETFS,
        last_log="[Fallback] 首次启动无网络且无前日缓存，使用出厂预置标的池")
    print(symbols_registry["last_log"])
    return symbols_registry


def _number(fields, index, digits=None, *, positive=False):
    """逐字段容错。坏成交量或净值不能吞掉同一行的官方溢价。"""
    try:
        value = float(fields[index])
    except (IndexError, ValueError, TypeError, OverflowError):
        return None
    if not math.isfinite(value):
        return None
    if digits is not None:
        value = round(value, digits)
    return value if not positive or value > 0 else None


def _relative_quote(fields, *, fx=False, oil=False):
    """期货对昨结算价，汇率对前收盘价。原油允许非正现价。"""
    current, base = ("rate", "close") if fx else ("price", "settle")
    empty = None if oil else 0.0
    result = {current: empty, base: empty, "change": empty, "change_pct": empty,
              "valid": False, "time": "--"}
    if oil:
        result["date"] = ""
    if len(fields) < (14 if oil else 4 if fx else 9):
        return result
    price = _number(fields, 1 if fx else 0, positive=not oil)
    baseline = _number(fields, 3 if fx else 7, positive=True)
    if price is None or baseline is None:
        return result
    change = price - baseline
    pct = change / baseline * 100
    if not math.isfinite(change) or not math.isfinite(pct):
        return result
    digits = 4 if fx else 2
    result.update({current: round(price, digits), base: round(baseline, digits),
                   "change": round(change, digits), "change_pct": round(pct, 3 if fx else 2),
                   "valid": True, "time": fields[0 if fx else 6]})
    if oil:
        result.update(date=fields[12], time=fields[6] or "--")
    return result


def parse_crude_oil_quote(fields):
    return _relative_quote(fields, oil=True)


def _index(fields):
    price, pct = _number(fields, 1, 2), _number(fields, 2, 2)
    if len(fields) < 3 or (fields[1] and price is None) or (fields[2] and pct is None):
        return {"price": 0.0, "change_pct": 0.0, "time": "--"}
    return {"price": price or 0.0, "change_pct": pct or 0.0, "time": fields[3] if len(fields) > 3 else "--"}


def _treasury(fields, years):
    result = {"name": f"美债{years}Y", "yield": 0.0, "change_bp": 0.0,
              "change_pct": 0.0, "valid": False, "time": "--"}
    if len(fields) > 8:
        rate = _number(fields, 1, 3, positive=True)
        change = _number(fields, 8) if fields[8] else 0.0
        pct = _number(fields, 7, 2) if fields[7] else 0.0
        if rate and change is not None and pct is not None and math.isfinite(change * 100):
            result.update({"yield": rate, "change_bp": round(change * 100, 2), "change_pct": pct,
                           "valid": True, "time": fields[13] if len(fields) > 13 and fields[13] else "--"})
    return result


def _parse_macro(raw):
    quotes = {}
    for line in raw.split(";"):
        name, sep, values = line.strip().partition("=")
        if sep:
            symbol = name.strip().removeprefix("var ").lstrip().removeprefix("hq_str_")
            quotes[symbol] = values.strip('"\n\r ').split(",")

    nq = _relative_quote(quotes.get("hf_NQ", []))
    es = _relative_quote(quotes.get("hf_ES", []))
    fx = _relative_quote(quotes.get("fx_susdcnh", []), fx=True)
    bonds = {f"us{y}y": _treasury(quotes.get(f"globalbd_us{y}yt", []), y) for y in (2, 5, 10, 30)}
    spread = {"name": "10Y-2Y利差", "spread": 0.0, "spread_bp": 0.0, "is_inverted": False, "valid": False}
    if bonds["us10y"]["valid"] and bonds["us2y"]["valid"]:
        diff = bonds["us10y"]["yield"] - bonds["us2y"]["yield"]
        if math.isfinite(diff * 100):
            spread.update(spread=round(diff, 3), spread_bp=round(diff * 100, 1), is_inverted=diff < 0, valid=True)
    bonds["spread_10y_2y"] = spread

    def scale(future):
        if future["valid"] and fx["valid"]:
            value = (1 + future["change_pct"] / 100) * (1 + fx["change_pct"] / 100)
            if math.isfinite(value):
                return round(value, 5)

    return {
        "cme_nq": nq, "cme_es": es, "usd_cnh": fx,
        "crude_oil": {"wti": parse_crude_oil_quote(quotes.get("hf_CL", [])),
                      "brent": parse_crude_oil_quote(quotes.get("hf_OIL", []))},
        "ndx_index": _index(quotes.get("gb_$ndx", [])),
        "spx_index": _index(quotes.get("gb_$spx", [])),
        "us_treasuries": bonds, "scale_factor": scale(nq), "sp500_scale_factor": scale(es),
    }


def _parse_etf(item, fields, is_sector=False):
    price = _number(fields, 3, 3, positive=True)
    nav = _number(fields, 81, 4, positive=True)
    iopv = _number(fields, 78, 4, positive=True)
    official = _number(fields, 77, 2)
    estimate = iopv or nav
    premium = None
    if price is None:
        status, description = "missing_quote", "无有效场内现价"
    elif estimate is None:
        status, description = "missing_nav", "官方IOPV与净值数据缺失"
    else:
        if iopv is not None:
            status, description = "official_iopv", "交易所官方IOPV估值"
            premium = official
        else:
            status, description = "nav_fallback", "基准公布净值估算(IOPV未发布)"
        if premium is None:
            value = (price - estimate) / estimate * 100
            if math.isfinite(value):
                premium = round(value, 2)

    amount = _number(fields, 37)
    amount_str = "--"
    if amount is not None and amount >= 0:
        amount = round(amount, 1)
        amount_str = f"{amount / 10000:.2f} 亿" if amount >= 10000 else f"{amount:.0f} 万"
    else:
        amount = 0.0
    try:
        volume = max(0, int(fields[36]))
    except (IndexError, ValueError, TypeError):
        volume = 0

    result = {
        "code": item["code"], "name": item["name"],
        "market": "SH" if item["symbol"].startswith("sh") else "SZ",
        "fee": item.get("fee", "0.65%"), "index_name": item.get("index_name", "纳斯达克100"),
        "val_status": status, "status_desc": description,
        "is_suspended": len(fields) > 40 and fields[40].strip().upper() == "S",
        "price": price, "change": _number(fields, 31, 3), "change_pct": _number(fields, 32, 2),
        "ytd_change_pct": _number(fields, 62, 2) if price is not None else None,
        "nav_t1": nav, "iopv": iopv, "iopv_premium": official,
        "est_realtime": estimate, "est_premium": premium,
        "amount_wan": amount, "amount_str": amount_str, "volume_hand": volume,
        "open": _number(fields, 5, 3, positive=True),
        "high": _number(fields, 33, 3, positive=True), "low": _number(fields, 34, 3, positive=True),
        "trade_time": fields[30].strip() if len(fields) > 30 else "",
    }
    if is_sector:
        result["note"] = item.get("note", "细分行业标的")
    return result


def _group(items, quotes, sector=False):
    valid, missing = [], []
    for item in items:
        row = _parse_etf(item, quotes.get(item["code"], []), sector)
        (missing if row["est_premium"] is None else valid).append(row)
    if not valid:
        return missing, None, None, None
    valid.sort(key=lambda x: x["est_premium"])
    total = sum(row["est_premium"] for row in valid)
    avg = round(total / len(valid), 2) if math.isfinite(total) else None
    return valid + missing, avg, valid[0], valid[-1]


def get_market_data(force=False):
    """获取并综合计算所有宏观指数、期货及各 ETF 实时溢价率"""
    cached = cache_data["payload"]
    if not force and cached and 0 <= time.time() - cache_data["timestamp"] < CACHE_TTL:
        return cached

    with market_data_lock:
        now = time.time()
        if not force and cache_data["payload"] and 0 <= now - cache_data["timestamp"] < CACHE_TTL:
            return cache_data["payload"]

        # 确保标的池已就绪（在线拉取或前日缓存降级）
        registry = discover_etfs_online()
        active_broad_etfs = registry["broad_etfs"]
        active_sector_etfs = registry["sector_etfs"]
        active_sp500_etfs = registry["sp500_etfs"]

        all_symbols = [item["symbol"] for item in active_broad_etfs + active_sector_etfs + active_sp500_etfs]
        tc_url = "http://qt.gtimg.cn/q=" + ",".join(all_symbols)
        sina_url = "http://hq.sinajs.cn/list=hf_NQ,hf_ES,hf_CL,hf_OIL,fx_susdcnh,gb_$ndx,gb_$spx,globalbd_us2yt,globalbd_us5yt,globalbd_us10yt,globalbd_us30yt"

        # 保留外层单轮刷新锁。两路独立 I/O 只需一个额外工作线程。
        with ThreadPoolExecutor(max_workers=1) as worker:
            tc = worker.submit(fetch_url, tc_url)
            sina_raw = fetch_url(sina_url, referer="https://finance.sina.com.cn")
            tc_raw = tc.result()

        quote_map = {}
        for line in tc_raw.strip().split(";"):
            line = line.strip()
            if not line or "=" not in line:
                continue
            var_name, val = line.split("=", 1)
            fields = val.strip('"\n\r ').split("~")
            if len(fields) < 30:
                continue
            code = fields[2]
            quote_map[code] = fields

        nasdaq100_list, avg_premium, min_premium_etf, max_premium_etf = _group(active_broad_etfs, quote_map)
        sp500_list, sp500_avg_premium, sp500_min_premium_etf, sp500_max_premium_etf = _group(active_sp500_etfs, quote_map)
        sector_list = _group(active_sector_etfs, quote_map, sector=True)[0]

        payload = {
            "code": 200,
            "message": "success",
            "version": APP_VERSION,
            "timestamp": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now)),
            "registry_info": {
                "status": registry["status"],
                "status_desc": registry["status_desc"],
                "cached_date": registry["cached_date"],
                "updated_at": registry["updated_at"],
                "last_log": registry.get("last_log", ""),
                "broad_count": len(nasdaq100_list),
                "sector_count": len(sector_list),
                "sp500_count": len(sp500_list),
            },
            "macro": {
                **_parse_macro(sina_raw),
                "avg_premium": avg_premium,
                "sp500_avg_premium": sp500_avg_premium,
                "total_count": len(nasdaq100_list),
                "sp500_count": len(sp500_list),
                "min_premium_etf": min_premium_etf,
                "max_premium_etf": max_premium_etf,
                "sp500_min_premium_etf": sp500_min_premium_etf,
                "sp500_max_premium_etf": sp500_max_premium_etf,
            },
            "nasdaq100_etfs": nasdaq100_list,
            "nasdaq_tech_etfs": sector_list,
            "sector_etfs": sector_list,
            "sp500_etfs": sp500_list,
        }

        # 静默沉淀收盘数据。
        try:
            record_daily_history(payload)
        except Exception as e:
            print(f"[Error] record_daily_history error: {e}", file=sys.stderr)

        cache_data["payload"] = payload
        cache_data["timestamp"] = time.time()
        return payload


def daily_collector_daemon():
    """
    后台自主收盘数据采集守护线程
    - 针对云主机/服务器常驻运行场景
    - 巡检周期：每 60 秒检查一次
    - 触发窗口：工作日 15:02 ~ 15:30（收盘后且各交易所行情已完全固化）
    - 幂等性：若今日已沉淀，绝不重复抓取
    """
    while True:
        try:
            now_lt = time.localtime()
            # 周一至周五工作日 (tm_wday: 0=周一 ... 4=周五)
            if now_lt.tm_wday < 5:
                # 下午 15:02 到 15:30 之间
                if now_lt.tm_hour == 15 and 2 <= now_lt.tm_min <= 30:
                    today_str = time.strftime("%Y-%m-%d", now_lt)

                    already_archived = has_archived_date(today_str)

                    if not already_archived:
                        print(f"[{time.strftime('%H:%M:%S')}] ⏰ [Daemon] 检测到工作日已收盘且今日尚未归档，自主触发收盘采集...", flush=True)
                        get_market_data(force=True)
        except Exception as e:
            print(f"[Daemon Error] {e}", file=sys.stderr)

        time.sleep(60)


def start_daily_collector_daemon():
    """启动后台守护线程"""
    t = threading.Thread(target=daily_collector_daemon, daemon=True, name="DailyCollectorDaemon")
    t.start()
    print("🤖 [Daemon] 每日收盘自主采集守护线程已就绪 (工作日 15:02 自动巡检)")


def refresh_symbols():
    with market_data_lock:
        cache_data["payload"] = None
        return discover_etfs_online(force=True)
