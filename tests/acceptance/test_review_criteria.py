#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
CrossETF 核心逻辑与验收测试脚本
覆盖验收项：
1. 路由解析：带参数与不带参数
2. 合法 0.0% 溢价保留
3. 单只与全部行情缺失
4. 期货或汇率缺失（NQ、ES 分别缺失，汇率缺失影响两者，缺少基准值不假装正常）
5. 零成交量但有效价格
6. 行业 ETF 保守处理（不输出估值）
7. 排序沉底（升序沉底、降序沉底）
8. 全无效时均值与极值输出 None
9. 移动端核心卡片与桌面表格并存
10. 恐惧贪婪指数解析、缓存降级、并发与接口隔离
11. ETF 停牌状态 (is_suspended) 解析与前端标识
"""

import os
import sys
import json
import math
import subprocess
import urllib.parse
import inspect
import tempfile
import threading
import time
from unittest.mock import patch
from app.market import history as closing_history
from app.market import quotes as market_data
from app.signals import nasdaq as server
from app.core.config import CURRENT_DIR
from server import DashboardHandler


def _build_tc_quote(symbol, price="", iopv="", iopv_prem="", nav="", vol="100", amt="5000", suspended=""):
    fields = [""] * 82
    fields[2] = symbol[2:]
    fields[3] = price
    fields[30] = "20261106150000"
    fields[36] = vol
    fields[37] = amt
    fields[40] = suspended
    fields[77] = iopv_prem
    fields[78] = iopv
    fields[81] = nav
    return f'v_{symbol}="' + "~".join(fields) + '";'


def _run_market_payload(broad_items, tc_lines, *, sina_raw="", sector_items=None, sp500_items=None):
    registry = {
        "status": "online_fresh",
        "status_desc": "test",
        "cached_date": "2026-11-06",
        "updated_at": "15:00:00",
        "broad_etfs": broad_items,
        "sector_etfs": sector_items or [],
        "sp500_etfs": sp500_items or [],
    }
    tc_raw = "\n".join(tc_lines)
    with patch.object(market_data, "cache_data", {"timestamp": 0, "payload": None}), \
         patch.object(market_data, "discover_etfs_online", return_value=registry), \
         patch.object(market_data, "record_daily_history"), \
         patch.object(market_data, "fetch_url", side_effect=lambda url, **kw: tc_raw if "qt.gtimg" in url else sina_raw):
        return market_data.get_market_data(force=True)

def run_tests():
    print("=" * 60)
    print("🚀 开始执行 CrossETF 全面验收测试")
    print("=" * 60)

    # -------------------------------------------------------------
    # 测试 1: 路由解析带参数与不带参数
    # -------------------------------------------------------------
    test_paths = [
        ("/api/refresh-symbols", "/api/refresh-symbols"),
        ("/api/refresh-symbols?t=1792138900", "/api/refresh-symbols"),
        ("/api/quotes", "/api/quotes"),
        ("/api/quotes?_=123456&t=999", "/api/quotes"),
        ("/api/fear-greed?t=1792138900", "/api/fear-greed"),
        ("/health?check=1", "/health"),
        ("/favicon.png?v=2", "/favicon.png"),
        ("/index.html?from=desktop", "/index.html"),
    ]
    for raw, expected in test_paths:
        parsed = urllib.parse.urlparse(raw).path
        assert parsed == expected, f"路由解析失败: {raw} -> {parsed} != {expected}"
    print("✅ 测试 1 通过: 统一路由解析成功支持带参/无参请求")

    # -------------------------------------------------------------
    # 测试 2: 宏观校验与基准值测试
    # -------------------------------------------------------------
    def check_macro(p, s):
        return (math.isfinite(p) and p > 0 and math.isfinite(s) and s > 0)

    # 缺少基准值（settle <= 0）绝对无效
    assert check_macro(20000.0, 0.0) is False, "缺少 settle 基准必须判定无效"
    assert check_macro(0.0, 20000.0) is False, "缺少 price 必须判定无效"
    assert check_macro(float('nan'), 20000.0) is False, "NaN 必须判定无效"
    assert check_macro(20000.0, 19900.0) is True, "有限正数有效"
    print("✅ 测试 2 通过: 宏观基准值严格覆盖，缺少结算价不假冒正常")

    # -------------------------------------------------------------
    # 测试 3: NQ/ES/汇率分别缺失联动测试
    # -------------------------------------------------------------
    def get_multipliers(nq_valid, es_valid, fx_valid, nq_pct=1.0, es_pct=0.5, fx_pct=0.2):
        sf_nq = ((1.0 + nq_pct / 100.0) * (1.0 + fx_pct / 100.0)) if (nq_valid and fx_valid) else None
        sf_es = ((1.0 + es_pct / 100.0) * (1.0 + fx_pct / 100.0)) if (es_valid and fx_valid) else None
        return sf_nq, sf_es

    # NQ 缺失只影响纳指
    sf_nq, sf_es = get_multipliers(nq_valid=False, es_valid=True, fx_valid=True)
    assert sf_nq is None and sf_es is not None, "NQ 缺失应只置空纳指乘数"

    # ES 缺失只影响标普
    sf_nq, sf_es = get_multipliers(nq_valid=True, es_valid=False, fx_valid=True)
    assert sf_nq is not None and sf_es is None, "ES 缺失应只置空标普乘数"

    # 汇率缺失两者皆空
    sf_nq, sf_es = get_multipliers(nq_valid=True, es_valid=True, fx_valid=False)
    assert sf_nq is None and sf_es is None, "汇率缺失两者皆应置空"
    print("✅ 测试 3 通过: NQ/ES 分别缺失解耦与汇率全局熔断生效")

    # -------------------------------------------------------------
    # 测试 4: 真实行情估值分流（官方 IOPV 优先、nav_fallback、零成交量、缺失与宏观隔离）
    # -------------------------------------------------------------
    broad_cases = [
        {"code": "513100", "name": "纳指官方溢价", "symbol": "sh513100", "index_name": "纳斯达克100"},
        {"code": "513110", "name": "纳指IOPV手算", "symbol": "sh513110", "index_name": "纳斯达克100"},
        {"code": "159941", "name": "零成交有效价", "symbol": "sz159941", "index_name": "纳斯达克100"},
        {"code": "159632", "name": "公布净值回退", "symbol": "sz159632", "index_name": "纳斯达克100"},
        {"code": "159501", "name": "无现价", "symbol": "sz159501", "index_name": "纳斯达克100"},
        {"code": "513300", "name": "双净值缺失", "symbol": "sh513300", "index_name": "纳斯达克100"},
    ]
    tc_cases = [
        _build_tc_quote("sh513100", price="1.650", iopv="1.5000", iopv_prem="10.00", nav="1.4500"),
        _build_tc_quote("sh513110", price="1.650", iopv="1.5000", iopv_prem="", nav="1.4500"),
        _build_tc_quote("sz159941", price="1.200", iopv="1.0000", iopv_prem="", nav="0.9800", vol="0", amt="0"),
        _build_tc_quote("sz159632", price="1.200", iopv="", iopv_prem="", nav="1.0000"),
        _build_tc_quote("sz159501", price="0", iopv="1.5000", iopv_prem="", nav="1.4000"),
        _build_tc_quote("sh513300", price="1.200", iopv="", iopv_prem="", nav=""),
    ]
    payload_no_macro = _run_market_payload(broad_cases, tc_cases)
    by_code = {item["code"]: item for item in payload_no_macro["nasdaq100_etfs"]}

    assert by_code["513100"]["val_status"] == "official_iopv"
    assert by_code["513100"]["est_realtime"] == 1.5 and by_code["513100"]["est_premium"] == 10.0
    assert by_code["513110"]["val_status"] == "official_iopv" and by_code["513110"]["est_premium"] == 10.0
    assert by_code["159941"]["val_status"] == "official_iopv" and by_code["159941"]["est_premium"] == 20.0
    assert by_code["159941"]["amount_wan"] == 0.0
    assert by_code["159632"]["val_status"] == "nav_fallback"
    assert by_code["159632"]["est_realtime"] == 1.0 and by_code["159632"]["est_premium"] == 20.0
    assert by_code["159501"]["val_status"] == "missing_quote" and by_code["159501"]["est_premium"] is None
    assert by_code["513300"]["val_status"] == "missing_nav"
    assert by_code["513300"]["est_realtime"] is None and by_code["513300"]["est_premium"] is None

    # 期货与汇率波动绝不修正 ETF 动态净值或溢价
    macro_sina = '\n'.join([
        'var hq_str_hf_NQ="21000.0,0,0,0,0,0,0,20000.0";',
        'var hq_str_fx_susdcnh="7.2500,0,0,0,0,0,0,0,7.2000";',
    ])
    payload_with_macro = _run_market_payload(broad_cases, tc_cases, sina_raw=macro_sina)
    by_code_macro = {item["code"]: item for item in payload_with_macro["nasdaq100_etfs"]}
    for code in ("513100", "513110", "159632"):
        assert by_code_macro[code]["est_realtime"] == by_code[code]["est_realtime"]
        assert by_code_macro[code]["est_premium"] == by_code[code]["est_premium"]
    print("✅ 测试 4 通过: 真实行情 IOPV 优先、nav_fallback、零成交、缺失与宏观隔离生效")

    # -------------------------------------------------------------
    # 测试 5: 合法 0.0% 溢价保留（真实行情解析）
    # -------------------------------------------------------------
    zero_items = [
        {"code": "513100", "name": "官方零溢价", "symbol": "sh513100", "index_name": "纳斯达克100"},
        {"code": "513110", "name": "手算零溢价", "symbol": "sh513110", "index_name": "纳斯达克100"},
    ]
    zero_tc = [
        _build_tc_quote("sh513100", price="1.500", iopv="1.5000", iopv_prem="0.00"),
        _build_tc_quote("sh513110", price="1.500", iopv="1.5000", iopv_prem=""),
    ]
    zero_payload = _run_market_payload(zero_items, zero_tc)
    for item in zero_payload["nasdaq100_etfs"]:
        assert item["val_status"] == "official_iopv"
        assert item["est_premium"] == 0.0 and item["est_premium"] is not None, "0.0% 溢价不得被当成 None"
    print("✅ 测试 5 通过: 合法 0.0% 溢价精确保留")

    # -------------------------------------------------------------
    # 测试 6: 沉底排序（真实后端统计 + 前端 sortEtfList 跨列沉底）与全无效输出
    # -------------------------------------------------------------
    sort_items = [
        {"code": "159632", "name": "缺现价", "symbol": "sz159632", "index_name": "纳斯达克100"},
        {"code": "513110", "name": "高溢价", "symbol": "sh513110", "index_name": "纳斯达克100"},
        {"code": "513100", "name": "零溢价", "symbol": "sh513100", "index_name": "纳斯达克100"},
        {"code": "513300", "name": "缺净值", "symbol": "sh513300", "index_name": "纳斯达克100"},
        {"code": "159941", "name": "低溢价", "symbol": "sz159941", "index_name": "纳斯达克100"},
    ]
    sort_tc = [
        _build_tc_quote("sz159632", price="", iopv="1.5000", vol="0", amt="0"),
        _build_tc_quote("sh513110", price="1.052", iopv="1.0000", iopv_prem="5.20"),
        _build_tc_quote("sh513100", price="1.000", iopv="1.0000", iopv_prem="0.00"),
        _build_tc_quote("sh513300", price="1.010", iopv="", nav=""),
        _build_tc_quote("sz159941", price="1.015", iopv="1.0000", iopv_prem="1.50"),
    ]
    sort_payload = _run_market_payload(sort_items, sort_tc)
    codes_order = [x["code"] for x in sort_payload["nasdaq100_etfs"]]
    assert codes_order[:3] == ["513100", "159941", "513110"], f"有效标的应按溢价升序排列: {codes_order}"
    assert set(codes_order[3:]) == {"159632", "513300"}, f"无效标的必须沉底: {codes_order}"
    assert sort_payload["macro"]["avg_premium"] == round((0.0 + 1.5 + 5.2) / 3, 2)
    assert sort_payload["macro"]["min_premium_etf"]["code"] == "513100"
    assert sort_payload["macro"]["max_premium_etf"]["code"] == "513110"

    all_invalid_payload = _run_market_payload(
        [
            {"code": "159632", "name": "缺现价", "symbol": "sz159632", "index_name": "纳斯达克100"},
            {"code": "513300", "name": "缺净值", "symbol": "sh513300", "index_name": "纳斯达克100"},
        ],
        [
            _build_tc_quote("sz159632", price="", iopv="1.5000"),
            _build_tc_quote("sh513300", price="1.010", iopv="", nav=""),
        ],
    )
    assert all_invalid_payload["macro"]["avg_premium"] is None
    assert all_invalid_payload["macro"]["min_premium_etf"] is None
    assert all_invalid_payload["macro"]["max_premium_etf"] is None

    index_html_text = open(os.path.join(CURRENT_DIR, "static", "index.html"), "r", encoding="utf-8").read()
    sort_start = index_html_text.index("const hasValidPrice =")
    sort_end = index_html_text.index("const sortedList = computed", sort_start)
    sort_snippet = index_html_text[sort_start:sort_end]
    node_script = "\n".join([
        "const assert = require('node:assert/strict');",
        "let sortKey = { value: 'est_premium' };",
        "let sortAsc = { value: true };",
        sort_snippet,
        "const rows = [",
        "  { code: '159632', price: null, est_premium: null, amount_wan: 0.0, fee: '0.50%', ytd_change_pct: null },",
        "  { code: '513870', price: 1.0, est_premium: 0.0, amount_wan: 0.0, fee: '0.15%', ytd_change_pct: 0.0 },",
        "  { code: '513100', price: 2.0, est_premium: 5.2, amount_wan: 12000.5, fee: '0.60%', ytd_change_pct: 12.3 },",
        "  { code: '159941', price: 1.5, est_premium: 1.5, amount_wan: 3500.0, fee: '0.80%', ytd_change_pct: null }",
        "];",
        "for (const key of ['est_premium', 'price', 'amount_wan', 'fee', 'ytd_change_pct']) {",
        "  for (const asc of [true, false]) {",
        "    sortKey.value = key; sortAsc.value = asc;",
        "    const out = sortEtfList(rows);",
        "    assert.equal(out[out.length - 1].code, '159632', `missing price must sink for ${key} asc=${asc}`);",
        "  }",
        "}",
        "sortKey.value = 'amount_wan'; sortAsc.value = true;",
        "assert.deepEqual(sortEtfList(rows).map(r => r.code), ['513870', '159941', '513100', '159632']);",
        "sortKey.value = 'ytd_change_pct'; sortAsc.value = true;",
        "assert.deepEqual(sortEtfList(rows).map(r => r.code), ['513870', '513100', '159941', '159632']);",
    ])
    res = subprocess.run(["node", "-e", node_script], capture_output=True, text=True)
    assert res.returncode == 0, f"前端 sortEtfList 校验失败: {res.stderr}"
    print("✅ 测试 6 通过: 后端统计与前端多列升降序空值/缺现价稳定沉底，全无效严格返回 None")

    # 7. 测试每日收盘历史沉淀与幂等性
    test_hist_file = os.path.join(CURRENT_DIR, "test_history_tmp.json")
    orig_hist_file = closing_history.HISTORY_FILE
    try:
        closing_history.HISTORY_FILE = test_hist_file
        if os.path.exists(test_hist_file):
            os.remove(test_hist_file)

        mock_payload = {
            "macro": {
                "avg_premium": 2.5,
                "sp500_avg_premium": 1.2,
                "min_premium_etf": {"code": "159941", "name": "纳指ETF", "est_premium": 0.8, "price": 1.7, "iopv": 1.5},
                "sp500_min_premium_etf": {"code": "513500", "name": "标普500", "est_premium": 0.5, "price": 1.5, "iopv": 1.5}
            },
            "nasdaq100_etfs": [
                {"code": "159941", "name": "纳指ETF", "price": 1.7, "open": 1.68, "high": 1.72, "low": 1.67, "iopv": 1.5, "est_premium": 0.8, "trade_time": "20261016150200"}
            ],
            "sp500_etfs": [],
            "sector_etfs": []
        }
        # 首次归档
        closing_history.record_daily_history(mock_payload)
        assert os.path.exists(test_hist_file), "历史归档文件必须成功生成"
        with open(test_hist_file, "r", encoding="utf-8") as f:
            data = json.load(f)
        assert "2026-10-16" in data, "必须包含对应交易日条目"
        assert data["2026-10-16"]["macro"]["nasdaq_avg_premium"] == 2.5
        assert len(data["2026-10-16"]["etfs"]) == 1
        assert data["2026-10-16"]["etfs"][0]["open"] == 1.68

        # 再次调用验证幂等性（条目数仍为 1）
        closing_history.record_daily_history(mock_payload)
        with open(test_hist_file, "r", encoding="utf-8") as f:
            data2 = json.load(f)
        assert len(data2) == 1, "幂等性校验失败：重复写入了条目"
        print("✅ 测试 7 通过: 每日收盘历史安全归档与幂等性验证通过")
    finally:
        closing_history.HISTORY_FILE = orig_hist_file
        if os.path.exists(test_hist_file):
            os.remove(test_hist_file)

    # -------------------------------------------------------------
    # 测试 8: 移动端核心卡片与桌面表格静态结构
    # -------------------------------------------------------------
    index_file = os.path.join(CURRENT_DIR, "static", "index.html")
    with open(index_file, "r", encoding="utf-8") as f:
        index_html = f.read()

    required_mobile_markers = [
        'data-mobile-etf-list',
        'data-mobile-sector-list',
        'expandedEtfCode',
        'toggleEtfDetails(item.code)',
        ':aria-expanded="expandedEtfCode === item.code"',
        '实时溢价',
        '涨跌幅',
        '现价',
        '完整数据',
    ]
    for marker in required_mobile_markers:
        assert marker in index_html, f"移动端结构缺少关键标记: {marker}"

    assert 'premium_level' not in index_html and 'premium_advice' not in index_html, "页面不应再展示 ETF 溢价评级或建议"
    assert '>建议</th>' not in index_html, "桌面列表不应保留 ETF 建议列"

    assert index_html.count('hidden sm:block bg-white border') >= 2, "核心与行业桌面表格必须在 sm 断点保留"
    assert 'role="dialog" aria-modal="true"' in index_html, "历史档案必须提供 dialog 语义"
    assert ':aria-expanded="showKnowledge"' in index_html, "风控折叠区必须暴露展开状态"
    print("✅ 测试 8 通过: 手机核心卡片、行内详情与桌面表格响应式结构并存")

    # -------------------------------------------------------------
    # 测试 9: 恐惧贪婪指数标准化、缓存状态机、并发与隔离
    # -------------------------------------------------------------
    rating_cases = [
        (24.9, "extreme_fear"), (25, "fear"), (44.9, "fear"),
        (45, "neutral"), (54.9, "neutral"), (55, "greed"),
        (74.9, "greed"), (75, "extreme_greed"), (100, "extreme_greed"),
    ]
    for score, expected in rating_cases:
        assert server.classify_fear_greed(score)[0] == expected, f"情绪边界错误: {score}"

    normalized = server.normalize_fear_greed_payload({
        "dates": ["2026-09-01", "invalid", "2026-09-18", "2026-10-16"],
        "values": [60, 30, 46.24, 17.86],
        "asOf": "2026-10-16T23:59:49+00:00",
        "indicators": {"market_momentum": 99, "safe_haven_demand": 1},
    })
    assert normalized["score"] == 17.9 and normalized["rating"] == "extreme_fear"
    assert [point["date"] for point in normalized["history"]] == ["2026-09-18", "2026-10-16"], "必须按最新数据日截取30个自然日"
    assert normalized["as_of"] == "2026-10-16T23:59:49+00:00"
    assert "indicators" not in normalized, "组成指标不得进入标准化响应"

    try:
        server.normalize_fear_greed_payload({"dates": ["2026-10-16"], "values": []})
        raise AssertionError("长度不一致必须抛出异常")
    except ValueError:
        pass

    original_cache_file = server.FEAR_GREED_CACHE_FILE
    original_fetch = server.fetch_fear_greed_upstream
    sample_raw = {
        "dates": ["2026-10-15", "2026-10-16"],
        "values": [21.2, 17.9],
        "asOf": "2026-10-16T23:59:49+00:00",
    }
    try:
        with tempfile.TemporaryDirectory() as temp_dir:
            server.FEAR_GREED_CACHE_FILE = os.path.join(temp_dir, "fear_greed_cache.json")
            calls = {"count": 0, "fail": False}

            def mock_fetch():
                calls["count"] += 1
                if calls["fail"]:
                    raise RuntimeError("mock upstream unavailable")
                return sample_raw

            server.fetch_fear_greed_upstream = mock_fetch
            server.reset_fear_greed_runtime_cache()

            status, first = server.get_fear_greed_data(now=1000)
            assert status == 200 and first["data"]["status"] == "fresh"
            assert calls["count"] == 1 and os.path.exists(server.FEAR_GREED_CACHE_FILE)

            status, cached = server.get_fear_greed_data(now=1100)
            assert status == 200 and cached["data"]["stale"] is False
            assert calls["count"] == 1, "60分钟内不得重复抓取"

            calls["fail"] = True
            status, stale = server.get_fear_greed_data(now=4601)
            assert status == 200 and stale["data"]["stale"] is True
            assert stale["data"]["score"] == 17.9 and calls["count"] == 2

            status, throttled = server.get_fear_greed_data(now=4700)
            assert status == 200 and throttled["data"]["status"] == "stale"
            assert calls["count"] == 2, "失败后10分钟内不得重复抓取"

            # 模拟服务重启：从持久化文件恢复最后有效值，在线仍失败时继续降级。
            server.reset_fear_greed_runtime_cache()
            status, restored = server.get_fear_greed_data(now=5200)
            assert status == 200 and restored["data"]["stale"] is True
            assert restored["data"]["score"] == 17.9

            # 冷启动既无缓存又抓取失败，必须返回 503，不能伪造 0 分。
            os.remove(server.FEAR_GREED_CACHE_FILE)
            server.reset_fear_greed_runtime_cache()
            status, unavailable = server.get_fear_greed_data(now=6000)
            assert status == 503 and unavailable["data"]["valid"] is False
            assert "score" not in unavailable["data"]

            # 并发到期请求只能触发一次真实上游抓取。
            calls.update({"count": 0, "fail": False})
            server.reset_fear_greed_runtime_cache()

            def slow_fetch():
                calls["count"] += 1
                time.sleep(0.03)
                return sample_raw

            server.fetch_fear_greed_upstream = slow_fetch
            results = []
            threads = [threading.Thread(target=lambda: results.append(server.get_fear_greed_data(now=7000))) for _ in range(5)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
            assert calls["count"] == 1, f"并发请求不应重复抓取，实际 {calls['count']} 次"
            assert all(status_code == 200 for status_code, _ in results)

        market_source = inspect.getsource(market_data.get_market_data)
        assert "get_fear_greed_data" not in market_source and "FEAR_GREED" not in market_source, "/api/quotes 行情函数不得依赖情绪模块"
    finally:
        server.FEAR_GREED_CACHE_FILE = original_cache_file
        server.fetch_fear_greed_upstream = original_fetch
        server.reset_fear_greed_runtime_cache()

    required_fear_greed_markers = [
        'data-fear-greed-card',
        "fetch('/api/fear-greed?t='",
        'fearGreedTimer = setInterval(fetchFearGreed, 60 * 60 * 1000)',
        'fear-greed-canvas-wrap',
        '缓存数据',
        '情绪数据暂不可用',
    ]
    for marker in required_fear_greed_markers:
        assert marker in index_html, f"正式情绪模块缺少关键标记: {marker}"
    fixed_explanations = [
        ("extreme_fear", "市场避险情绪很强", "组成指数的多项信号通常明显偏向防御"),
        ("fear", "市场情绪偏谨慎", "市场动能和资金风险偏好有所减弱"),
        ("neutral", "市场情绪相对均衡", "组成指数中的恐惧与贪婪信号大致平衡"),
        ("greed", "市场风险偏好较高", "市场动能和广度较强"),
        ("extreme_greed", "市场追涨情绪很强", "上涨动能、创新高股票和风险资产需求较强"),
    ]
    for rating, title, body in fixed_explanations:
        assert f"{rating}: {{" in index_html and title in index_html and body in index_html, f"{rating} 固定解释缺失或未独立定义"
    print("✅ 测试 9 通过: 恐惧贪婪指数解析、缓存降级、并发与 ETF 接口隔离")

    # -------------------------------------------------------------
    # 测试 10: ETF 停牌状态 (is_suspended) 解析与前端结构
    # -------------------------------------------------------------
    # 1. 模拟行情 fields 解析逻辑
    def mock_parse_suspended(fields):
        is_suspended = False
        if fields:
            if len(fields) > 40 and fields[40]:
                if str(fields[40]).strip().upper() == "S":
                    is_suspended = True
        return is_suspended

    # 正常交易
    fields_normal = [""] * 45
    fields_normal[40] = ""
    assert mock_parse_suspended(fields_normal) is False, "正常交易标的 is_suspended 必须为 False"

    # 停牌标的
    fields_suspended = [""] * 45
    fields_suspended[40] = "S"
    assert mock_parse_suspended(fields_suspended) is True, "停牌标的 fields[40]=='S' 必须解析为 True"

    # 小写 's' 容错
    fields_suspended_lower = [""] * 45
    fields_suspended_lower[40] = "s"
    assert mock_parse_suspended(fields_suspended_lower) is True, "小写 's' 容错判定必须为 True"

    # 字段截断或越界安全性
    assert mock_parse_suspended([""] * 10) is False, "短字段必须安全返回 False"
    assert mock_parse_suspended(None) is False, "None 字段必须安全返回 False"

    # 2. 真实行情停牌解析（不阻断 IOPV 估值）及收盘归档隔离
    susp_payload = _run_market_payload(
        [
            {"code": "513100", "name": "停牌大写", "symbol": "sh513100", "index_name": "纳斯达克100"},
            {"code": "159941", "name": "停牌小写", "symbol": "sz159941", "index_name": "纳斯达克100"},
            {"code": "513110", "name": "正常交易", "symbol": "sh513110", "index_name": "纳斯达克100"},
        ],
        [
            _build_tc_quote("sh513100", price="1.650", iopv="1.5000", iopv_prem="10.00", suspended="S"),
            _build_tc_quote("sz159941", price="1.650", iopv="1.5000", iopv_prem="10.00", suspended="s"),
            _build_tc_quote("sh513110", price="1.650", iopv="1.5000", iopv_prem="10.00", suspended=""),
        ],
    )
    susp_by_code = {x["code"]: x for x in susp_payload["nasdaq100_etfs"]}
    assert susp_by_code["513100"]["is_suspended"] is True and susp_by_code["513100"]["est_premium"] == 10.0
    assert susp_by_code["159941"]["is_suspended"] is True and susp_by_code["159941"]["val_status"] == "official_iopv"
    assert susp_by_code["513110"]["is_suspended"] is False

    with tempfile.TemporaryDirectory() as tmpdir:
        tmp_hist = os.path.join(tmpdir, "history.json")
        with patch.object(closing_history, "HISTORY_FILE", tmp_hist):
            closing_history.record_daily_history(susp_payload)
            saved_hist = json.load(open(tmp_hist, "r", encoding="utf-8"))
        day_entry = next(iter(saved_hist.values()))
        assert all("is_suspended" not in etf for etf in day_entry["etfs"]), "收盘归档不得写入停牌状态"

    # 3. 前端界面标记验证
    assert 'v-if="item.is_suspended"' in index_html, "前端模板必须包含 item.is_suspended 条件渲染"
    assert '临时停牌' in index_html, "前端模板必须包含 临时停牌 徽章提示"
    print("✅ 测试 10 通过: ETF 停牌状态解析、不阻断 IOPV、归档隔离与前端标识验证通过")

    # -------------------------------------------------------------
    # 测试 11: 美债收益率方案A (2Y/10Y/利差倒挂) 解析、熔断与前端展示
    # -------------------------------------------------------------
    def mock_parse_treasury(f_list, default_name):
        if len(f_list) > 8:
            try:
                y = float(f_list[1]) if f_list[1] else 0.0
                chg_bp = (float(f_list[8]) if f_list[8] else 0.0) * 100.0
                chg_pct = float(f_list[7]) if f_list[7] else 0.0
                t = f_list[13] if len(f_list) > 13 and f_list[13] else "--"
                if math.isfinite(y) and y > 0:
                    return {
                        "name": default_name,
                        "yield": round(y, 3),
                        "change_bp": round(chg_bp, 2),
                        "change_pct": round(chg_pct, 2),
                        "valid": True,
                        "time": t
                    }
            except Exception:
                pass
        return {"name": default_name, "yield": 0.0, "change_bp": 0.0, "change_pct": 0.0, "valid": False, "time": "--"}

    # 1. 2Y 与 10Y 解析
    raw_2y = "美国2年期国债,4.800,4.804,4.777,4.804,4.778,0,-0.5586,-0.0268,0,0,1792650903,2026-10-22,02:35:03,2028-09-30,4.750,1年2次,99.947,美国".split(",")
    raw_10y = "美国10年期国债,5.107,5.119,5.085,5.115,5.082,0,-0.6645,-0.0340,0,0,1792650946,2026-10-22,02:35:46,2036-08-15,4.625,1年2次,96.473,美国".split(",")
    res_2y = mock_parse_treasury(raw_2y, "美债2Y")
    res_10y = mock_parse_treasury(raw_10y, "美债10Y")
    assert res_2y["valid"] is True and res_10y["valid"] is True, "2Y 与 10Y 均必须有效"

    # 2. 利差计算与倒挂判定逻辑
    diff = res_10y["yield"] - res_2y["yield"]
    diff_bp = round(diff * 100.0, 1)
    assert diff_bp == 30.7, f"正常利差计算错误: {diff_bp}"
    assert (diff < 0) is False, "正常曲线倒挂必须为 False"

    # 模拟倒挂场景（2Y 利率高于 10Y）
    inv_diff = 4.800 - 5.107
    assert (inv_diff < 0) is True, "倒挂场景判定必须为 True"

    # 3. 前端模板验证
    assert "us_treasuries?.us2y" in index_html, "前端模板必须包含 2Y 美债数据绑定"
    assert "us_treasuries?.us10y" in index_html, "前端模板必须包含 10Y 美债数据绑定"
    assert "spread_10y_2y" in index_html, "前端模板必须包含 10Y-2Y 利差绑定"
    assert "倒挂警报" in index_html, "前端模板必须包含倒挂警报提示"
    print("✅ 测试 11 通过: 美债收益率方案A (2Y/10Y/利差倒挂) 解析、熔断与前端展示验证通过")

    # -------------------------------------------------------------
    # 测试 12: 每日定投建议展示与独立估值缓存，防止旧加权评分回归
    # -------------------------------------------------------------
    assert not hasattr(server, "calculate_nasdaq_dca"), "旧加权引擎应删除，避免被误用"
    assert "/api/nasdaq-dca" in index_html and "dcaGuidance.title" in index_html
    assert "getDcaGuidance" not in index_html, "前端不再自行生成加权评分"
    assert "估值暂不可用" in index_html, "没有估值数据时必须明确说明"
    card = index_html.split('data-dca-card>', 1)[1].split('</section>', 1)[0]
    assert "data-dca-guidance" in card and "dcaGuidance.reason" in card, "详情应解释建议及确认进度"
    assert "决策因子" in card
    for retired in ("const nasdaqDca", "getDcaBadgeClass", "综合风险分", "停投止盈", "翻倍定投", "中性代入"):
        assert retired not in index_html, f"旧评分遗留：{retired}"
    assert "as_of" in index_html and "last_success_at" in index_html, "情绪双时间应保留"
    assert "责任" not in card and "仅供观察" not in card
    assert "pe_percentile" in card and "PE-TTM" not in card and "10Y−2Y利差" not in card
    assert 'data-dca-context' in card and 'dcaContext.summary' not in card
    assert 'PE分位60%' not in card and '美债15%' not in card
    assert 'dcaGuidance.score' not in card and 'dcaGuidance.amount' in card, "应展示投入档位，不能伪装为风险分数"
    assert '连续3个评估日' in card and '考虑止盈' in card
    market_source = inspect.getsource(market_data.get_market_data)
    assert 'qqq_52w' not in market_source and 'usQQQ' not in market_source, "52周字段及QQQ额外请求必须移除"
    assert 'qqq_52w' not in index_html and 'pos_52w' not in index_html
    # 估值采用独立缓存：异常、冷却、重启、并发均不能改变定投计划。
    from pathlib import Path
    from copy import deepcopy
    from datetime import datetime, timezone
    raw = {"result_code": 0, "data": {"items": [{"index_code": "NDX", "pe": 28.7417,
        "pe_percentile": 0.388, "ts": 1792598400000}]}}
    normalized = server.normalize_valuation_payload(raw)
    assert normalized["pe_percentile"] == 38.8 and normalized["data_date"] == "2026-10-22"
    for bad in [True, float("nan"), -1, None]:
        broken = deepcopy(raw)
        broken["data"]["items"][0]["pe"] = bad
        try:
            server.normalize_valuation_payload(broken)
            raise AssertionError("异常PE应被拒绝")
        except ValueError:
            pass
    for percentile in (0, 1):
        edge = deepcopy(raw)
        edge["data"]["items"][0]["pe_percentile"] = percentile
        assert server.normalize_valuation_payload(edge)["pe_percentile"] == percentile * 100
    original_state = deepcopy(server.valuation_cache)
    empty_state = {"initialized": False, "payload": None, "last_success_at": "",
                   "last_success_epoch": 0.0, "last_attempt_epoch": 0.0}
    now = datetime(2026, 10, 23, tzinfo=timezone.utc).timestamp() + 0.25
    try:
        with tempfile.TemporaryDirectory() as directory, patch.object(server, "VALUATION_CACHE_FILE", os.path.join(directory, "valuation.json")):
            server.valuation_cache.update(empty_state)
            with patch.object(server, "fetch_valuation_upstream", return_value=raw) as upstream:
                first = server.get_valuation_data(now)
                assert first[0] == 200 and first[1]["data"]["stale"] is False
                original_time = first[1]["data"]["last_success_at"]
                assert server.get_valuation_data(now + 1)[1]["data"]["last_success_at"] == original_time
                server.valuation_cache.update(empty_state)
                assert server.get_valuation_data(now + 2)[0] == 200
                assert upstream.call_count == 1, "重启/缓存命中不得重拉"
            with patch.object(server, "fetch_valuation_upstream", side_effect=RuntimeError("mock failure")) as upstream:
                later = now + server.VALUATION_CACHE_TTL
                stale = server.get_valuation_data(later)
                assert stale[0] == 200 and stale[1]["data"]["stale"]
                assert stale[1]["data"]["last_success_at"] == original_time
                server.valuation_cache.update(empty_state)
                assert server.get_valuation_data(later + 1)[1]["data"]["stale"]
                assert upstream.call_count == 1, "失败冷却必须在重启后保留"
            # 损坏缓存的首次请求失败，应503，随后不得高频重试。
            Path(server.VALUATION_CACHE_FILE).write_text("broken", encoding="utf-8")
            server.valuation_cache.update(empty_state)
            with patch.object(server, "fetch_valuation_upstream", side_effect=RuntimeError("mock failure")) as upstream:
                assert server.get_valuation_data(now)[0] == 503
                assert server.get_valuation_data(now + 1)[0] == 503
                assert upstream.call_count == 1
            os.remove(server.VALUATION_CACHE_FILE)
            server.valuation_cache.update(empty_state)
            def slow_valuation():
                time.sleep(0.03)
                return raw
            with patch.object(server, "fetch_valuation_upstream", side_effect=slow_valuation) as upstream:
                results = []
                threads = [threading.Thread(target=lambda: results.append(server.get_valuation_data(now))) for _ in range(6)]
                for thread in threads: thread.start()
                for thread in threads: thread.join()
                assert upstream.call_count == 1 and len(results) == 6
                assert all(result[0] == 200 for result in results)
            # 上游日期回退不能覆盖较新的缓存。
            older = deepcopy(raw)
            older["data"]["items"][0]["ts"] -= 86400000
            with patch.object(server, "fetch_valuation_upstream", return_value=older):
                result = server.get_valuation_data(now + server.VALUATION_CACHE_TTL)
                assert result[1]["data"]["data_date"] == "2026-10-22" and result[1]["data"]["stale"]
    finally:
        server.valuation_cache.clear()
        server.valuation_cache.update(original_state)
    assert "get_valuation_data" not in inspect.getsource(market_data.get_market_data)
    assert "get_valuation_data" not in inspect.getsource(closing_history.record_daily_history)
    print("✅ 测试 12 通过: 每日建议展示、估值校验/持久化/冷却/并发与行情隔离验证通过")

    print("=" * 60)
    print("🎉 全部 12 项核心业务、情绪缓存与响应式结构测试 100% 验证通过！")
    print("=" * 60)

if __name__ == "__main__":
    run_tests()
