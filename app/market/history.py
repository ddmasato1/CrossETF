#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""跨境ETF收盘档案的初始化、归档和只读查询。"""

import math
import os
import sys
import time
from datetime import datetime

from app.core.config import DATA_DIR
from app.core.storage import file_lock, read_json, read_bytes, write_json, initialize_json

HISTORY_FILE = os.path.join(DATA_DIR, "history_daily.json")
GROUPS = (("nasdaq100_etfs", "nasdaq100"), ("sector_etfs", "nasdaq_tech"), ("sp500_etfs", "sp500"))

# 仅记住已成功解析的交易日，缓存键包含原子替换后的文件标识。
_known_days = (None, frozenset())


def history_revision():
    try:
        stat = os.stat(HISTORY_FILE)
    except OSError:
        return None
    return (HISTORY_FILE, stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)


def _load_history():
    global _known_days
    revision = history_revision()
    data = read_json(HISTORY_FILE, default={})
    if not isinstance(data, dict):
        raise ValueError("history must be an object")
    _known_days = revision, frozenset(data)
    return data


def ensure_data_storage():
    """确保持久化数据目录存在，且冷启动时由种子模板初始化历史数据"""
    os.makedirs(DATA_DIR, exist_ok=True)
    example_file = os.path.join(DATA_DIR, "history_daily.json.example")
    try:
        if initialize_json(HISTORY_FILE, example_file):
            print(f"[Init] 已从种子文件初始化收盘历史档案: {os.path.basename(HISTORY_FILE)}", flush=True)
    except Exception as e:
        print(f"[Warning] Failed to initialize history from example: {e}", file=sys.stderr)


def record_daily_history(payload):
    """至少一只有现价，所有报价时间须同一工作日且均收盘。未确认则等待下轮。"""
    stamps = set()
    for group, _ in GROUPS:
        for item in (payload or {}).get(group) or []:
            price = item.get("price")
            if type(price) not in (float, int) or not math.isfinite(price) or price <= 0:
                continue
            stamp = item.get("trade_time")
            if not isinstance(stamp, str) or len(stamp) not in (12, 14) or not stamp.isdigit():
                return
            stamps.add(stamp)
    if not stamps:
        return
    days = set()
    for stamp in stamps:
        try:
            moment = datetime.fromisoformat(stamp[:8] + "T" + stamp[8:])
        except ValueError:
            return
        if moment.hour < 15 or moment.weekday() >= 5:
            return
        days.add(moment.date())
    if len(days) != 1:
        return
    trade_date = days.pop().isoformat()
    with file_lock(HISTORY_FILE):
        _record_closed_day(payload, trade_date)


def _record_closed_day(payload, trade_date):
    try:
        revision, days = _known_days
        if trade_date in days and revision and revision == history_revision():
            return
        history_data = _load_history()
    except Exception as exc:
        print(f"[Warning] 保留无法读取的原档案: {exc}", file=sys.stderr)
        return
    if trade_date in history_data:
        return

    macro = payload.get("macro", {})

    def best(key):
        item = macro.get(key)
        if item:
            return {"code": item["code"], "name": item["name"], "premium": item.get("est_premium"),
                    "close": item.get("price"), "iopv": item.get("iopv")}

    fields = ("code", "name", "open", "high", "low", "iopv", "change_pct", "amount_wan")
    record = {
        "date": trade_date,
        "archive_time": time.strftime("%Y-%m-%d %H:%M:%S"),
        "macro": {
            "nasdaq_avg_premium": macro.get("avg_premium"),
            "sp500_avg_premium": macro.get("sp500_avg_premium"),
            "nasdaq_best": best("min_premium_etf"),
            "sp500_best": best("sp500_min_premium_etf"),
        },
        "etfs": [
            {**{key: item.get(key) for key in fields}, "category": category,
             "close": item.get("price"), "premium": item.get("est_premium")}
            for group, category in GROUPS for item in payload.get(group) or []
        ],
    }

    # 原子安全写入
    history_data[trade_date] = record
    try:
        write_json(HISTORY_FILE, history_data, ensure_ascii=False, indent=2)
        print(f"[{time.strftime('%H:%M:%S')}] 💾 [收盘归档] 已成功沉淀 {trade_date} 收盘历史数据至 {os.path.basename(HISTORY_FILE)}", flush=True)
    except Exception as e:
        print(f"[Error] Failed to write history file: {e}", file=sys.stderr)


def read_history(days_limit=None):
    try:
        with file_lock(HISTORY_FILE):
            history = _load_history()
    except Exception as exc:
        print(f"[Error] Reading history file: {exc}", file=sys.stderr)
        history = {}
    dates = sorted(history, reverse=True)
    if days_limit and days_limit > 0:
        dates = dates[:days_limit]
    return {day: history[day] for day in dates}


def has_archived_date(day):
    try:
        with file_lock(HISTORY_FILE):
            revision, days = _known_days
            if revision and revision == history_revision():
                return day in days
            return day in _load_history()
    except Exception:
        return False


def read_history_bytes():
    return read_bytes(HISTORY_FILE)
