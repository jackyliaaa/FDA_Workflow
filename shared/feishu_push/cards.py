"""飞书 Card JSON 2.0 可交互审批卡片构造器（支持局部状态回刷、全分类审批与预警提醒）。"""

from __future__ import annotations

from typing import Any

from shared.domain_rules.guards import to_simplified_chinese

_SITE_LABELS = {"US": "🇺🇸 美国站（US）", "DE": "🇩🇪 德国站（DE）", "JP": "🇯🇵 日本站（JP）"}


def _md(content: str) -> dict[str, Any]:
    return {"tag": "markdown", "content": content}


def _kpi_col(content: str) -> dict[str, Any]:
    return {
        "tag": "column",
        "width": "weighted",
        "weight": 1,
        "vertical_align": "top",
        "elements": [_md(content)],
    }


def _action_btn(label: str, btn_type: str, value: dict[str, str]) -> dict[str, Any]:
    return {
        "tag": "column",
        "width": "auto",
        "vertical_align": "center",
        "elements": [
            {
                "tag": "button",
                "text": {"tag": "plain_text", "content": label},
                "type": btn_type,
                "size": "small",
                "behaviors": [{"type": "callback", "value": value}],
            }
        ],
    }


def _action_row(
    approve_label: str, approve_action: str, base_val: dict[str, str]
) -> dict[str, Any]:
    return {
        "tag": "column_set",
        "flex_mode": "none",
        "horizontal_spacing": "8px",
        "columns": [
            _action_btn(approve_label, "primary", {"action": approve_action, **base_val}),
            _action_btn("❌ 驳回", "danger", {"action": "reject", **base_val}),
            _action_btn("⏭ 跳过", "default", {"action": "skip", **base_val}),
        ],
    }


def _format_item_markdown(*, idx: int, item: dict[str, str], currency: str, color: str) -> str:
    term = item.get("term", "").strip()
    zh = to_simplified_chinese(item.get("zh", "").strip())
    decision = item.get("decision", "").strip()
    asin = item.get("asin", "").strip()
    acos = item.get("acos", "").strip()
    reason = to_simplified_chinese(item.get("reason", "").strip())
    inv_warn = to_simplified_chinese(item.get("inventory_warning", "").strip())

    lines = [f"**{idx}. {term}**"]
    if zh:
        lines.append(f"<font color='grey'>直译：{zh}</font>")
    parts = [
        f"花费 **{item.get('spend', '0')} {currency}**",
        f"点击 **{item.get('clicks', '0')}**",
        f"订单 **{item.get('orders', '0')}**",
    ]
    if acos:
        parts.append(f"ACOS **{acos}**")
    parts.append(f"<font color='{color}'>{decision}</font>")
    if asin:
        parts.append(f"ASIN: {asin}")
    lines.append(" · ".join(parts))
    if inv_warn:
        lines.append(f"<font color='orange'>⚠️ 库存联动：{inv_warn}</font>")
    if reason:
        lines.append(f"**原因**：{reason}")
    return "\n".join(lines)


def _format_state_badge(state: dict[str, str], *, default_dry_run: bool = True) -> str:
    act = state.get("action", "")
    op = state.get("operator", "运营")
    ts = state.get("handled_at", "")
    suf = f"（{op} / {ts}）" if ts else f"（{op}）"
    raw_dry = state.get("dry_run")
    is_dry = default_dry_run if raw_dry is None else (str(raw_dry).lower() not in {"0", "false"})
    mode_lbl = (
        "DRY-RUN"
        if is_dry
        else ("实盘已执行" if str(state.get("executed") or "") in {"1", "true"} else "实盘已确认")
    )
    badges = {
        "approve": f"<font color='green'>✅ 已确认否词{suf} · {mode_lbl}</font>",
        "approve_bid_down": f"<font color='green'>✅ 已确认降价{suf} · {mode_lbl}</font>",
        "approve_harvest": f"<font color='green'>✅ 已确认提词{suf} · {mode_lbl}</font>",
        "reject": f"<font color='red'>❌ 已驳回{suf} · 已加入白名单</font>",
        "skip": f"<font color='grey'>⏭ 已跳过{suf} · 暂缓观察</font>",
    }
    return badges.get(act, f"<font color='grey'>已处理{suf}</font>")


def _append_interactive_group(
    target: list[dict[str, Any]],
    items: list[dict[str, str]],
    *,
    currency: str,
    color: str,
    approve_action: str,
    approve_label: str,
    default_prefix: str,
    card_id: str,
    states: dict[str, dict[str, str]],
    limit: int,
    dry_run: bool = True,
    site: str = "",
    empty_tip: str = "",
    group_title: str = "",
    overflow_notes: list[str] | None = None,
) -> None:
    if not items:
        if empty_tip:
            target.append(_md(f"<font color='grey'>{empty_tip}</font>"))
        return
    if group_title:
        target.append(_md(f"**{group_title}（{len(items)} 条）**"))
    shown = items[:limit] if limit > 0 else []
    for idx, item in enumerate(shown, start=1):
        raw_id = item.get("item_id") or f"{default_prefix}_{idx:02d}"
        item_id = _prefix_site_item_id(site, raw_id) if site else raw_id
        target.append(
            _md(_format_item_markdown(idx=idx, item=item, currency=currency, color=color))
        )
        if item_id in states:
            target.append(_md(_format_state_badge(states[item_id], default_dry_run=dry_run)))
        else:
            raw_val = {
                "site": site,
                "card_id": card_id,
                "item_id": item_id,
                "search_term": item.get("term", ""),
                "match_type": item.get("match_type", "NEGATIVE_EXACT"),
                "campaign_id": item.get("campaign_id", ""),
                "ad_group_id": item.get("ad_group_id", ""),
                "target_id": item.get("target_id", ""),
                "asin": item.get("asin", ""),
                "spend": item.get("spend", "0"),
            }
            base_val = (
                {k: v for k, v in raw_val.items() if v}
                if site
                else {k: v for k, v in raw_val.items() if k != "site"}
            )
            target.append(_action_row(approve_label, approve_action, base_val))
    if overflow_notes is not None and len(items) > len(shown):
        rest = items[len(shown) :]
        preview = "、".join(
            f"{it.get('term', '')}（{it.get('spend', '0')} {currency}）" for it in rest[:4]
        )
        overflow_notes.append(
            f"{group_title}另有 **{len(rest)}** 条（{preview}{' 等' if len(rest) > 4 else ''}）"
        )


def _format_ngram_line(g: dict[str, str], currency: str, *, include_clicks: bool) -> str:
    try:
        orders_int = int(str(g.get("orders") or "0") or 0)
    except ValueError:
        orders_int = 0
    head = (
        f"- **{g.get('ngram', '')}**（{g.get('n', '1')}-gram）："
        f"命中 {g.get('term_count', '0')} 词"
    )
    if orders_int > 0:
        acos_txt = g.get("acos") or "偏高"
        clicks_part = (
            f" · 累计 {g.get('clicks', '0')} 点击 {orders_int} 单"
            if include_clicks
            else f" · {orders_int} 单"
        )
        return (
            f"{head}{clicks_part}（ACOS {acos_txt}） · "
            f"花费 **{g.get('spend', '0')} {currency}**（高ACOS评估，禁直接否根）"
        )
    clicks_part = f" · 累计 {g.get('clicks', '0')} 点击 0 单" if include_clicks else ""
    return f"{head}{clicks_part} · 浪费 **{g.get('spend', '0')} {currency}**"


def _banner_md(owner_open_id: str, promo_mode_active: bool, *, promo_text: str) -> str | None:
    banners = ([f"负责人：<at id={owner_open_id}></at>"] if owner_open_id else []) + (
        [promo_text] if promo_mode_active else []
    )
    return "　｜　".join(banners) if banners else None


def _card_shell(
    title: str, subtitle: str, template: str, elements: list[dict[str, Any]]
) -> dict[str, Any]:
    return {
        "msg_type": "interactive",
        "card": {
            "schema": "2.0",
            "config": {"wide_screen_mode": True, "update_multi": True},
            "header": {
                "title": {"tag": "plain_text", "content": title},
                "subtitle": {"tag": "plain_text", "content": subtitle},
                "template": template,
            },
            "body": {
                "direction": "vertical",
                "padding": "12px 12px 12px 12px",
                "elements": elements,
            },
        },
    }


def _format_extra_blocks(
    *,
    ngrams: list[dict[str, str]],
    inv_alerts: list[dict[str, str]],
    protected: list[dict[str, str]],
    degraded: list[str],
    currency: str,
) -> list[str]:
    blocks: list[str] = []
    if ngrams:
        lines = [_format_ngram_line(g, currency, include_clicks=False) for g in ngrams[:3]]
        blocks.append("🧬 **烧钱词根预警**\n" + "\n".join(lines))
    if inv_alerts:
        lines = [
            f"- **{a.get('asin', '')}**（{a.get('sku', '')}）："
            f"{to_simplified_chinese(str(a.get('warning', '')))}"
            for a in inv_alerts[:3]
        ]
        blocks.append("⚠️ **FBA 低库存联动预警**\n" + "\n".join(lines))
    if protected:
        pts = [
            f"**{p.get('term', '')}**（{to_simplified_chinese(p.get('zh', '').strip())}）"
            if p.get("zh", "").strip()
            else f"**{p.get('term', '')}**"
            for p in protected[:3]
        ]
        blocks.append(f"🛡️ **归因延迟保护词（严禁误杀）**：{'、'.join(pts)}")
    if degraded:
        deg_text = "\n".join(f"- {to_simplified_chinese(w)}" for w in degraded[:3])
        blocks.append(f"<font color='orange'>⚠️ **系统降级告警**</font>\n{deg_text}")
    return blocks


def build_ppc_inspection_card(
    *,
    site: str,
    currency: str,
    reference_date: str,
    cutoff_date: str,
    total_settled_spend: str,
    negative_items: list[dict[str, str]],
    bid_down_items: list[dict[str, str]],
    harvest_items: list[dict[str, str]],
    dry_run: bool = True,
    total_settled_orders: int | None = None,
    overall_acos_pct: str | None = None,
    protected_items: list[dict[str, str]] | None = None,
    bulk_draft_count: int | None = None,
    card_id: str = "",
    item_states: dict[str, dict[str, str]] | None = None,
    owner_open_id: str = "",
    ngram_findings: list[dict[str, str]] | None = None,
    inventory_alerts: list[dict[str, str]] | None = None,
    degraded_warnings: list[str] | None = None,
    promo_mode_active: bool = False,
) -> dict[str, Any]:
    """构造飞书 Card JSON 2.0 可交互审批卡片。"""
    protected, states = protected_items or [], item_states or {}
    ngrams, inv_alerts, degraded = (
        ngram_findings or [],
        inventory_alerts or [],
        degraded_warnings or [],
    )

    orders_field = (
        f"**已归因出单 / ACOS**\n{total_settled_orders} 单 · {overall_acos_pct or '已剔除近72h'}"
        if total_settled_orders is not None
        else f"**归因统计截止**\n{cutoff_date}"
    )
    draft_str = (
        f"{bulk_draft_count} 条"
        if bulk_draft_count is not None
        else f"{len(negative_items) + len(bid_down_items) + len(harvest_items)} 条"
    )

    elements: list[dict[str, Any]] = []
    if banner := _banner_md(
        owner_open_id,
        promo_mode_active,
        promo_text="🔥 <font color='orange'>**大促保护模式已开启**</font>（已放宽阈值）",
    ):
        elements.append(_md(banner))
    if degraded:
        wlines = "\n".join(f"- {to_simplified_chinese(w)}" for w in degraded[:4])
        elements.append(_md(f"<font color='orange'>⚠️ **系统降级告警**</font>\n{wlines}"))

    elements.extend(
        [
            {
                "tag": "column_set",
                "flex_mode": "bisect",
                "horizontal_spacing": "12px",
                "columns": [
                    _kpi_col(f"**已归因总花费**\n{total_settled_spend} {currency}"),
                    _kpi_col(orders_field),
                ],
            },
            {
                "tag": "column_set",
                "flex_mode": "bisect",
                "horizontal_spacing": "12px",
                "columns": [
                    _kpi_col(
                        f"**🔴 建议否词 / 🟡 降价观察**\n"
                        f"{len(negative_items)} 条 / {len(bid_down_items)} 条"
                    ),
                    _kpi_col(f"**🟢 提词拓词 / 📦 草稿行**\n{len(harvest_items)} 条 / {draft_str}"),
                ],
            },
            {"tag": "hr"},
            _md(f"🔴 **高危建议否词（Top {min(len(negative_items), 8)}）**"),
        ]
    )

    for items, tip, color, act, lbl, pfx, lim, hdr in [
        (negative_items, "暂无高危建议否词", "red", "approve", "✅ 确认否词", "neg", 8, ""),
        (
            bid_down_items,
            "暂无建议降价观察词",
            "orange",
            "approve_bid_down",
            "✅ 确认降价",
            "bid",
            5,
            "🟡 **核心相关高 ACOS 降价观察**",
        ),
        (
            harvest_items,
            "暂无潜力提词拓词",
            "green",
            "approve_harvest",
            "✅ 确认提词",
            "harv",
            5,
            "🟢 **高转化潜力提词拓词**",
        ),
    ]:
        if hdr:
            elements.extend([{"tag": "hr"}, _md(hdr)])
        _append_interactive_group(
            elements,
            items,
            currency=currency,
            color=color,
            approve_action=act,
            approve_label=lbl,
            default_prefix=pfx,
            card_id=card_id,
            states=states,
            limit=lim,
            dry_run=dry_run,
            empty_tip=tip,
        )

    if ngrams:
        lines = [_format_ngram_line(g, currency, include_clicks=True) for g in ngrams[:5]]
        elements.extend([{"tag": "hr"}, _md("🧬 **烧钱词根预警**\n" + "\n".join(lines))])
    if inv_alerts:
        lines = [
            f"- **{a.get('asin', '')}**（{a.get('sku', '')}）："
            f"{to_simplified_chinese(str(a.get('warning', '')))}"
            for a in inv_alerts[:4]
        ]
        elements.extend([{"tag": "hr"}, _md("⚠️ **FBA 低库存联动预警**\n" + "\n".join(lines))])
    if protected:
        blocks = [
            _format_item_markdown(idx=i, item=it, currency=currency, color="blue")
            for i, it in enumerate(protected[:5], start=1)
        ]
        elements.extend(
            [{"tag": "hr"}, _md("🛡️ **归因延迟保护提醒（严禁误杀）**"), _md("\n\n".join(blocks))]
        )

    mode_tag = "DRY-RUN 预览模式（审批仅模拟执行）" if dry_run else "已生成待确认草稿"
    elements.extend(
        [
            {"tag": "hr"},
            _md(
                f"<font color='grey'>🛡️ 安全护栏：{mode_tag}。"
                "支持点击上方按钮直接审批或核对 Bulk 草稿表后导入。</font>"
            ),
        ]
    )
    return _card_shell(
        f"【{site}站】亚马逊 PPC 搜索词巡检日报",
        f"巡检基准日：{reference_date} · 归因截止：{cutoff_date}（已剔除近 72h）",
        "green",
        elements,
    )


def count_card_components(node: Any) -> int:
    """递归统计飞书 Card JSON 2.0 中含 'tag' 的组件/元素总数（上限 200）。"""
    if isinstance(node, dict):
        return (1 if "tag" in node else 0) + sum(count_card_components(v) for v in node.values())
    if isinstance(node, list):
        return sum(count_card_components(it) for it in node)
    return 0


def _prefix_site_item_id(site: str, raw_item_id: str) -> str:
    prefix = f"{site.upper()}::"
    return raw_item_id if raw_item_id.startswith(prefix) else f"{prefix}{raw_item_id}"


def _allocate_interactive_slots(
    site_sections: list[dict[str, Any]], max_interactive_total: int
) -> list[dict[str, int]]:
    """在总交互词条预算内，按站点公平分配可点击审批按钮槽位。"""
    base_neg = 3 if max_interactive_total >= max(len(site_sections), 1) * 3 else 1
    allocs: list[dict[str, int]] = []
    used = 0
    for sec in site_sections:
        n_c = min(len(sec.get("negative_items") or []), base_neg)
        b_c = min(len(sec.get("bid_down_items") or []), 1)
        h_c = min(len(sec.get("harvest_items") or []), 1)
        while used + n_c + b_c + h_c > max_interactive_total:
            if h_c > 0:
                h_c -= 1
            elif b_c > 0:
                b_c -= 1
            elif n_c > 0:
                n_c -= 1
            else:
                break
        used += n_c + b_c + h_c
        allocs.append({"neg": n_c, "bid": b_c, "harv": h_c})

    while used < max_interactive_total:
        progressed = False
        for idx, sec in enumerate(site_sections):
            for key, fld in [
                ("neg", "negative_items"),
                ("bid", "bid_down_items"),
                ("harv", "harvest_items"),
            ]:
                if used < max_interactive_total and allocs[idx][key] < len(sec.get(fld) or []):
                    allocs[idx][key] += 1
                    used += 1
                    progressed = True
                    break
        if not progressed:
            break
    return allocs


def build_multi_site_ppc_card(
    *,
    site_sections: list[dict[str, Any]],
    reference_date: str,
    card_id: str = "",
    item_states: dict[str, dict[str, str]] | None = None,
    expanded_sites: list[str] | set[str] | None = None,
    dry_run: bool = True,
    max_interactive_total: int = 12,
) -> dict[str, Any]:
    """构造支持多站点折叠/展开的飞书 Card JSON 2.0 汇总审批卡片。"""
    states = item_states or {}
    expanded_set = {s.strip().upper() for s in (expanded_sites or []) if str(s).strip()}
    sites_str = " / ".join(str(s.get("site") or "US").upper() for s in site_sections) or "ALL"

    totals = {
        k: sum(len(s.get(k) or []) for s in site_sections)
        for k in ("negative_items", "bid_down_items", "harvest_items", "inventory_alerts")
    }
    overview = [
        f"共 **{len(site_sections)}** 个站点（{sites_str}）",
        f"🔴 建议否词 **{totals['negative_items']}**",
        f"🟡 降价观察 **{totals['bid_down_items']}**",
        f"🟢 提词拓词 **{totals['harvest_items']}**",
    ]
    if totals["inventory_alerts"] > 0:
        overview.append(f"⚠️ FBA低库存预警 **{totals['inventory_alerts']}**")

    elements: list[dict[str, Any]] = [
        _md(
            " · ".join(overview) + "\n<font color='grey'>💡 默认收起节省群聊空间，"
            "点击下方站点标题即可展开明细与审批按钮，再点收起。</font>"
        )
    ]
    slot_allocs = _allocate_interactive_slots(site_sections, max_interactive_total)

    for sec_idx, sec in enumerate(site_sections):
        site = str(sec.get("site") or "US").upper()
        currency = str(sec.get("currency") or "USD")
        negs = list(sec.get("negative_items") or [])
        bids = list(sec.get("bid_down_items") or [])
        harvs = list(sec.get("harvest_items") or [])
        inv_alerts = list(sec.get("inventory_alerts") or [])

        header_metrics = (
            f"**{_SITE_LABELS.get(site, f'🌐 {site}站')}**　｜　"
            f"花费 **{sec.get('total_settled_spend') or '0'} {currency}** · "
            f"🔴否词 {len(negs)} · 🟡降价 {len(bids)} · 🟢提词 {len(harvs)}"
            + (f" · ⚠️库存预警({len(inv_alerts)})" if inv_alerts else "")
        )
        kpi_parts = [
            f"归因截止 {sec.get('cutoff_date') or ''}",
            f"出单 **{sec.get('total_settled_orders') or 0}** 单",
            f"整体 ACOS **{sec.get('overall_acos_pct') or 'N/A'}**",
            f"草稿 **{int(sec.get('bulk_draft_count') or 0)}** 条",
        ]
        if sec.get("data_source"):
            kpi_parts.append(f"数据源 {sec['data_source']}")
        kpi_line = " · ".join(kpi_parts)
        if banner := _banner_md(
            str(sec.get("owner_open_id") or "").strip(),
            bool(sec.get("promo_mode_active")),
            promo_text="🔥 <font color='orange'>**大促保护模式**</font>",
        ):
            kpi_line = banner + "\n" + kpi_line

        panel_elements: list[dict[str, Any]] = [_md(kpi_line)]
        alloc = slot_allocs[sec_idx]
        overflow: list[str] = []
        for g_title, g_items, g_key, g_color, g_act, g_lbl, g_pfx in [
            ("🔴 高危建议否词", negs, "neg", "red", "approve", "✅ 确认否词", "neg"),
            ("🟡 降价观察", bids, "bid", "orange", "approve_bid_down", "✅ 确认降价", "bid"),
            ("🟢 提词拓词", harvs, "harv", "green", "approve_harvest", "✅ 确认提词", "harv"),
        ]:
            _append_interactive_group(
                panel_elements,
                g_items,
                currency=currency,
                color=g_color,
                approve_action=g_act,
                approve_label=g_lbl,
                default_prefix=g_pfx,
                card_id=card_id,
                states=states,
                limit=alloc[g_key],
                dry_run=dry_run,
                site=site,
                group_title=g_title,
                overflow_notes=overflow,
            )
        if not negs and not bids and not harvs:
            panel_elements.append(_md("<font color='grey'>当前站点暂无待审批建议词</font>"))
        if overflow:
            panel_elements.append(
                _md(
                    "<font color='grey'>📋 其余词条："
                    + "；".join(overflow)
                    + "，请前往企业工作台审批或查看 Bulk 草稿。</font>"
                )
            )
        extra_blocks = _format_extra_blocks(
            ngrams=list(sec.get("ngram_findings") or []),
            inv_alerts=inv_alerts,
            protected=list(sec.get("protected_items") or []),
            degraded=[str(w) for w in (sec.get("degraded_warnings") or []) if w],
            currency=currency,
        )
        if extra_blocks:
            panel_elements.append(_md("\n\n".join(extra_blocks)))

        elements.append(
            {
                "tag": "collapsible_panel",
                "element_id": f"panel_{site.lower()}",
                "expanded": site in expanded_set,
                "border": {"color": "grey", "corner_radius": "6px"},
                "vertical_spacing": "8px",
                "padding": "8px 10px 10px 10px",
                "header": {
                    "title": {"tag": "markdown", "content": header_metrics},
                    "vertical_align": "center",
                    "padding": "6px 8px 6px 8px",
                    "icon": {
                        "tag": "standard_icon",
                        "token": "down-bold_outlined",
                        "color": "grey",
                        "size": "16px 16px",
                    },
                    "icon_position": "right",
                    "icon_expanded_angle": -180,
                },
                "elements": panel_elements,
            }
        )

    mode_tag = "DRY-RUN 预览模式（审批仅模拟执行）" if dry_run else "已生成待确认草稿"
    elements.extend(
        [
            {"tag": "hr"},
            _md(
                f"<font color='grey'>🛡️ 安全护栏：{mode_tag} · "
                "支持展开各站点直接审批，或前往企业工作台查看全量明细。</font>"
            ),
        ]
    )
    return _card_shell(
        f"🌍 亚马逊全站点 PPC 搜索词巡检汇总（{sites_str}）",
        f"巡检基准日：{reference_date} · 点击站点栏展开详情，再点收起",
        "blue",
        elements,
    )


def build_escalation_feishu_card(esc: dict[str, Any]) -> dict[str, Any]:
    """构造转交广告主管二级审批的飞书可交互卡片。"""
    esc_id = str(esc.get("id") or "")
    site = str(esc.get("site") or "US").upper()
    store_id = str(esc.get("store_id") or "default")
    act_labels = {
        "approve": "确认否词",
        "approve_bid_down": "确认降价",
        "approve_harvest": "确认提词",
    }
    act_label = act_labels.get(str(esc.get("action") or ""), str(esc.get("action") or ""))
    mgr_oid = str(esc.get("assigned_manager_open_id") or "").strip()
    mgr_name = str(esc.get("assigned_manager_name") or "广告主管")
    status = str(esc.get("status") or "pending").strip().lower()
    elements: list[dict[str, Any]] = []
    if mgr_oid:
        elements.append(_md(f"待审批主管：<at id={mgr_oid}></at>（{mgr_name}）"))
    elements.append(
        _md(
            f"**申请人**：{esc.get('requester_name', '网页端运营')} · "
            f"**站点/店铺**：{site} / {store_id}\n"
            f"**申请动作**：{act_label} · **搜索词**：`{esc.get('search_term', '')}`\n"
            f"**ASIN / 活动**：{esc.get('asin') or '-'} / {esc.get('campaign_id') or '-'}\n"
            f"<font color='orange'>**拦截原因**：{esc.get('blocked_reason', '')}</font>"
        )
    )
    template = "orange"
    if status == "approved":
        template = "green"
        rev = str(esc.get("reviewer_name") or mgr_name)
        dec_id = esc.get("decision_id")
        dec_txt = f"（决策 #{dec_id}）" if dec_id else ""
        elements.append(_md(f"<font color='green'>✅ 主管 {rev} 已批准通过{dec_txt}</font>"))
    elif status == "rejected":
        template = "red"
        rev = str(esc.get("reviewer_name") or mgr_name)
        elements.append(_md(f"<font color='red'>❌ 主管 {rev} 已驳回该转交申请</font>"))
    else:
        elements.append(
            {
                "tag": "column_set",
                "flex_mode": "none",
                "horizontal_spacing": "8px",
                "columns": [
                    _action_btn(
                        "✅ 主管批准通过",
                        "primary",
                        {"action": "escalation_approve", "escalation_id": esc_id, "site": site},
                    ),
                    _action_btn(
                        "❌ 主管驳回",
                        "danger",
                        {"action": "escalation_reject", "escalation_id": esc_id, "site": site},
                    ),
                ],
            }
        )
    return _card_shell(
        f"⚠️ PPC 二级审批转交单 #{esc_id}（{site}站）",
        f"运营 {esc.get('requester_name', '')} 权限受限，需主管审批确认",
        template,
        elements,
    )
