"""shared/ 公共底座单元测试：多站点报表解析、Decimal 指标计算、时区归因、字节校验与飞书签名。"""

from __future__ import annotations

import io
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

import openpyxl
import pytest

from shared.domain_rules import (
    attribution_cutoff_date,
    calc_acos_pct,
    calc_cpc,
    calc_ctr_pct,
    calc_cvr_pct,
    calc_roas,
    calc_spend_share_pct,
    get_marketplace_config,
    is_asin_term,
    site_today,
    to_simplified_chinese,
    validate_search_term_bytes,
)
from shared.excel_parsers import (
    MissingRequiredColumnsError,
    parse_decimal_amount,
    parse_search_term_report,
)
from shared.feishu_push import (
    FeishuAppBot,
    FeishuAppBotError,
    build_multi_site_ppc_card,
    build_ppc_inspection_card,
)

SAMPLES_DIR = (
    Path(__file__).resolve().parent.parent / "agents" / "ad_neg_keywords" / "evals" / "samples"
)


def test_parse_eu_and_us_decimal_amounts() -> None:
    """欧站小数逗号（1.199,85 €）与美/日站千位符清洗应精确转为 Decimal。"""
    assert parse_decimal_amount("1.199,85 €", eu_number_format=True) == Decimal("1199.85")
    assert parse_decimal_amount("26,40 €", eu_number_format=True) == Decimal("26.40")
    assert parse_decimal_amount("$1,099.80", eu_number_format=False) == Decimal("1099.80")
    assert parse_decimal_amount("￥7,980", eu_number_format=False) == Decimal("7980")
    assert parse_decimal_amount("", eu_number_format=True) == Decimal("0")


def test_parse_multi_site_sample_csv_encodings() -> None:
    """三站原始样本（UTF-8-SIG / CP1252 / CP932）应自动探测编码并完整解析。"""
    us = parse_search_term_report(
        SAMPLES_DIR / "01_US_Sponsored_Products_Search_Term_Report.csv", site="US"
    )
    assert us.encoding_used == "utf-8-sig"
    assert us.total_rows == 374

    de = parse_search_term_report(
        SAMPLES_DIR / "02_DE_Sponsored_Products_Search_Term_Report_EU.csv", site="DE"
    )
    assert de.encoding_used == "cp1252"
    assert de.total_rows == 138
    assert any(r.spend == Decimal("3.87") for r in de.rows)

    jp = parse_search_term_report(
        SAMPLES_DIR / "03_JP_Sponsored_Products_Search_Term_Report_SJIS.csv", site="JP"
    )
    assert jp.encoding_used == "cp932"
    assert jp.total_rows == 107


def test_parse_xlsx_in_memory() -> None:
    """支持 .xlsx 离线表格上传解析。"""
    wb = openpyxl.Workbook()
    ws = wb.active
    assert ws is not None
    ws.append(
        [
            "Date",
            "Campaign Name",
            "Customer Search Term",
            "Impressions",
            "Clicks",
            "Spend",
            "7 Day Total Sales",
            "7 Day Total Orders (#)",
        ]
    )
    ws.append(["2026-12-01", "CMP-US-TEST", "wireless earbuds", 1000, 20, "$25.50", "$100.00", 2])
    buf = io.BytesIO()
    wb.save(buf)

    parsed = parse_search_term_report(buf.getvalue(), site="US", filename="test_report.xlsx")
    assert parsed.encoding_used == "xlsx"
    assert parsed.total_rows == 1
    assert parsed.rows[0].spend == Decimal("25.50")


def test_missing_required_columns_raises_readable_error() -> None:
    """缺失核心计算列必须显式报错，严禁静默填 0。"""
    bad_csv = b"Date,Campaign Name,Customer Search Term\n2026-12-01,CMP-1,earbuds\n"
    with pytest.raises(MissingRequiredColumnsError) as exc_info:
        parse_search_term_report(bad_csv, site="US", filename="bad.csv")
    assert "缺少核心计算列" in str(exc_info.value)


def test_metrics_zero_division_protection() -> None:
    """所有比率公式在分母为 0 时应安全返回 None 或 0.00，不抛 ZeroDivisionError。"""
    assert calc_ctr_pct(0, 0) is None
    assert calc_cpc(Decimal("10.00"), 0) is None
    assert calc_cvr_pct(0, 0) is None
    assert calc_acos_pct(Decimal("10.00"), Decimal("0")) is None
    assert calc_roas(Decimal("100.00"), Decimal("0")) is None
    assert calc_spend_share_pct(Decimal("10.00"), Decimal("0")) == Decimal("0.00")

    assert calc_acos_pct(Decimal("107.36"), Decimal("274.95")) == Decimal("39.05")
    assert calc_cpc(Decimal("48.68"), 35, 2) == Decimal("1.39")


def test_marketplace_timezone_and_attribution_cutoff() -> None:
    """显式绑定站点时区并正确计算 3 天归因截止日。"""
    assert get_marketplace_config("DE").eu_number_format is True
    now_utc = datetime(2026, 12, 10, 2, 0, tzinfo=UTC)
    # UTC 02:00 在美西（UTC-8）仍为前一天 12-09，在东京（UTC+9）已是 12-10
    assert site_today("US", now_utc) == date(2026, 12, 9)
    assert site_today("JP", now_utc) == date(2026, 12, 10)
    assert attribution_cutoff_date("US", date(2026, 12, 10), 3) == date(2026, 12, 7)


def test_utf8_byte_guard_and_asin_detection() -> None:
    """UTF-8 字节硬校验（德/日多字节字符）与 ASIN 识别。"""
    ok_ascii, n_ascii = validate_search_term_bytes("a" * 249)
    assert ok_ascii is True and n_ascii == 249

    # 日文每字 3 字节：84 * 3 = 252 > 249
    ok_jp, n_jp = validate_search_term_bytes("あ" * 84)
    assert ok_jp is False and n_jp == 252

    assert is_asin_term("b09x8899aa") is True
    assert is_asin_term("012345678X") is True
    assert is_asin_term("b08compet01") is False  # 11 位伪 ASIN 必须被严格 10 位规则拒绝
    assert is_asin_term("bluetooth earbuds") is False


def test_feishu_app_bot_dry_run_and_missing_creds(monkeypatch: pytest.MonkeyPatch) -> None:
    """飞书应用机器人默认 dry_run=True 不发起任何网络请求；dry_run=False 缺凭据时报错。"""
    import httpx

    def _forbid_network(*args: object, **kwargs: object) -> None:
        raise AssertionError("dry_run=True 时禁止发起任何网络请求")

    monkeypatch.setattr(httpx, "post", _forbid_network)

    card = build_ppc_inspection_card(
        site="US",
        currency="USD",
        reference_date="2026-12-10",
        cutoff_date="2026-12-07",
        total_settled_spend="123.45",
        negative_items=[
            {
                "item_id": "neg_01",
                "term": "wired headphones 3.5mm jack",
                "zh": "有线耳机 3.5毫米插孔",
                "decision": "精准否定",
                "match_type": "NEGATIVE_EXACT",
                "campaign_id": "CMP-US-SP-EARBUD-AUTO",
                "ad_group_id": "AG-01",
                "asin": "B09X8899AA",
                "spend": "44.80",
                "clicks": "32",
                "orders": "0",
                "acos": "0单",
                "reason": "买家要3.5mm有线耳机，本品纯无线不兼容",
            },
            {
                "item_id": "neg_02",
                "term": "ipad keyboard case",
                "zh": "iPad 键盘壳",
                "decision": "精准否定",
                "match_type": "NEGATIVE_EXACT",
                "campaign_id": "CMP-US-SP-MECHKB-BROAD",
                "ad_group_id": "AG-02",
                "asin": "B09K7755BB",
                "spend": "49.30",
                "clicks": "29",
                "orders": "0",
                "acos": "0单",
                "reason": "找iPad键盘壳的，与本品完全无关",
            },
        ],
        bid_down_items=[],
        harvest_items=[],
        dry_run=True,
        total_settled_orders=5,
        overall_acos_pct="18.50%",
        bulk_draft_count=2,
        card_id="ppc_test_card_01",
    )
    assert card["card"]["schema"] == "2.0"
    assert card["card"]["config"]["update_multi"] is True
    assert card["card"]["header"]["template"] == "green"
    elements = card["card"]["body"]["elements"]
    assert elements[0]["tag"] == "column_set"
    assert elements[4]["content"].startswith("**1. wired headphones 3.5mm jack**\n")
    btn_row = elements[5]
    assert btn_row["tag"] == "column_set"
    actions = [c["elements"][0]["behaviors"][0]["value"]["action"] for c in btn_row["columns"]]
    assert actions == ["approve", "reject", "skip"]
    assert btn_row["columns"][0]["elements"][0]["behaviors"][0]["value"]["item_id"] == "neg_01"

    # 测试局部回刷：neg_01 已确认后按钮替换为状态标签，neg_02 按钮保持不变
    updated_card = build_ppc_inspection_card(
        site="US",
        currency="USD",
        reference_date="2026-12-10",
        cutoff_date="2026-12-07",
        total_settled_spend="123.45",
        negative_items=[
            {
                "item_id": "neg_01",
                "term": "wired headphones 3.5mm jack",
                "decision": "精准否定",
                "spend": "44.80",
                "clicks": "32",
                "orders": "0",
            },
            {
                "item_id": "neg_02",
                "term": "ipad keyboard case",
                "decision": "精准否定",
                "spend": "49.30",
                "clicks": "29",
                "orders": "0",
            },
        ],
        bid_down_items=[],
        harvest_items=[],
        card_id="ppc_test_card_01",
        item_states={
            "neg_01": {"action": "approve", "operator": "运营A", "handled_at": "22:10:00"}
        },
    )
    upd_els = updated_card["card"]["body"]["elements"]
    assert upd_els[5]["tag"] == "markdown"
    assert "已确认否词" in upd_els[5]["content"]
    assert upd_els[7]["tag"] == "column_set"

    bot = FeishuAppBot(app_id="", app_secret="")
    res = bot.send_card(card, chat_id="", dry_run=True)
    assert res["sent"] is False
    assert res["dry_run"] is True

    with pytest.raises(FeishuAppBotError):
        bot.send_card(card, chat_id="oc_demo", dry_run=False)


def test_to_simplified_chinese_and_feishu_card_normalization() -> None:
    """推送中的翻译与诊断原因应强制转为简体中文，同时保持原始搜索词不变。"""
    assert to_simplified_chinese("無線藍牙耳機 降噪") == "无线蓝牙耳机 降噪"
    assert to_simplified_chinese("保護殼 鍵盤") == "保护壳 键盘"
    assert to_simplified_chinese("寵物自動餵食器 貓糧 乾糧") == "宠物自动喂食器 猫粮 干粮"
    assert to_simplified_chinese("3.5mm有線耳機 轉接頭") == "3.5mm有线耳机 转接头"
    assert to_simplified_chinese("補聴器 骨伝導") == "补听器 骨传导"

    single_card = build_ppc_inspection_card(
        site="JP",
        currency="JPY",
        reference_date="2026-12-10",
        cutoff_date="2026-12-07",
        total_settled_spend="5000",
        negative_items=[
            {
                "item_id": "neg_01",
                "term": "補聴器 高齢者",
                "zh": "助聽器 老人用 無線耳機",
                "decision": "精准否定",
                "spend": "2400",
                "clicks": "18",
                "orders": "0",
                "reason": "買家找醫療助聽器，與本品無關",
            }
        ],
        bid_down_items=[],
        harvest_items=[],
    )
    single_md = "\n".join(
        el.get("content", "")
        for el in single_card["card"]["body"]["elements"]
        if el.get("tag") == "markdown"
    )
    assert "**1. 補聴器 高齢者**" in single_md
    assert "直译：助听器 老人用 无线耳机" in single_md
    assert "买家找医疗助听器，与本品无关" in single_md
    assert "無線耳機" not in single_md
    assert "無關" not in single_md

    multi_card = build_multi_site_ppc_card(
        site_sections=[
            {
                "site": "JP",
                "currency": "JPY",
                "cutoff_date": "2026-12-07",
                "total_settled_spend": "5000",
                "negative_items": [
                    {
                        "item_id": "neg_01",
                        "term": "補聴器 高齢者",
                        "zh": "助聽器 保護殼 鍵盤",
                        "decision": "精准否定",
                        "spend": "2400",
                        "clicks": "18",
                        "orders": "0",
                        "reason": "純有線設備配件，完全不相容",
                    }
                ],
                "bid_down_items": [],
                "harvest_items": [],
            }
        ],
        reference_date="2026-12-10",
        expanded_sites={"JP"},
    )
    panel = next(
        el for el in multi_card["card"]["body"]["elements"] if el.get("tag") == "collapsible_panel"
    )
    panel_md = "\n".join(
        el.get("content", "") for el in panel["elements"] if el.get("tag") == "markdown"
    )
    assert "**1. 補聴器 高齢者**" in panel_md
    assert "直译：助听器 保护壳 键盘" in panel_md
    assert "纯有线设备配件，完全不相容" in panel_md
    assert "不相容" in panel_md
    assert "保護殼" not in panel_md
    assert "鍵盤" not in panel_md


def test_dirty_data_and_corrupted_xlsx_rejected() -> None:
    """空白花费、小数点击、负数金额及损坏 .xlsx 必须显式报错，严禁静默按 0 或截断入账。"""
    from shared.excel_parsers import SearchTermParseError, parse_int_metric

    # 合法 Excel 浮点整数字符串仍应正常解析
    assert parse_int_metric("10.0") == 10

    # 小数点击 10.9 必须报错
    with pytest.raises(SearchTermParseError):
        parse_int_metric("10.9")

    # 空白花费必须报错
    blank_spend_csv = (
        b"Date,Campaign Name,Customer Search Term,Impressions,Clicks,Spend,"
        b"7 Day Total Sales,7 Day Total Orders (#)\n"
        b"2026-12-01,CMP-1,earbuds,100,12,,0,0\n"
    )
    with pytest.raises(SearchTermParseError, match="为空"):
        parse_search_term_report(blank_spend_csv, site="US", filename="blank.csv")

    # 负数花费必须报错
    neg_spend_csv = (
        b"Date,Campaign Name,Customer Search Term,Impressions,Clicks,Spend,"
        b"7 Day Total Sales,7 Day Total Orders (#)\n"
        b"2026-12-01,CMP-1,earbuds,100,12,-19.99,0,0\n"
    )
    with pytest.raises(SearchTermParseError, match="不允许负数"):
        parse_search_term_report(neg_spend_csv, site="US", filename="neg.csv")

    # 小数点击 10.9 在报表中必须报错
    dec_clicks_csv = (
        b"Date,Campaign Name,Customer Search Term,Impressions,Clicks,Spend,"
        b"7 Day Total Sales,7 Day Total Orders (#)\n"
        b"2026-12-01,CMP-1,earbuds,100,10.9,15.00,0,0\n"
    )
    with pytest.raises(SearchTermParseError, match="非零小数"):
        parse_search_term_report(dec_clicks_csv, site="US", filename="dec_clicks.csv")

    # 损坏的 .xlsx 必须抛出 SearchTermParseError（由 FastAPI 转为 400）
    with pytest.raises(SearchTermParseError, match="损坏或格式无效"):
        parse_search_term_report(b"not-a-valid-xlsx-zip", site="US", filename="broken.xlsx")

    # 美站 10.123 不得被当成欧式千位点 10123，必须拒收；欧站 1.234 应解析为 1234
    with pytest.raises(SearchTermParseError, match="非零小数"):
        parse_int_metric("10.123", eu_number_format=False)
    assert parse_int_metric("1.234", eu_number_format=True) == 1234

    # 旧版 .xls 必须给出友好转换提示
    with pytest.raises(SearchTermParseError, match=r"\.xls"):
        parse_search_term_report(b"dummy-xls", site="US", filename="legacy.xls")


def test_lingxing_client_token_cache_and_pagination(monkeypatch: pytest.MonkeyPatch) -> None:
    """验证 LingxingAdsClient 鉴权 token 缓存复用，以及 _safe_live_list 多页拉取防截断。"""
    from shared.erp_clients.lingxing_client import LingxingAdsClient

    cli = LingxingAdsClient(mode="live", app_id="k", app_secret="s")
    token_calls = 0
    page_calls: list[int] = []

    class _Resp:
        def __init__(self, payload: dict[str, object]) -> None:
            self._payload = payload

        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, object]:
            return self._payload

    def _fake_post(url: str, **kwargs: object) -> _Resp:
        nonlocal token_calls
        token_calls += 1
        return _Resp({"data": {"access_token": "tok_cached_1", "expires_in": 3600}})

    def _fake_get(url: str, params: dict[str, object] | None = None, **kwargs: object) -> _Resp:
        pg = int((params or {}).get("page") or 1)
        page_calls.append(pg)
        if pg == 1:
            return _Resp({"data": {"list": [{"id": i} for i in range(100)]}})
        return _Resp({"data": {"list": [{"id": 100}, {"id": 101}]}})

    import httpx

    monkeypatch.setattr(httpx, "post", _fake_post)
    monkeypatch.setattr(httpx, "get", _fake_get)

    rows = cli.fetch_products()
    assert len(rows) == 102
    assert page_calls == [1, 2]
    assert token_calls == 1
