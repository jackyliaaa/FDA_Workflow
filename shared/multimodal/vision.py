"""多模态看图压缩与视觉模型分析中间件（Pillow 压缩控成本 + 物理参数防幻觉强制人工核对）。"""

from __future__ import annotations

import base64
import io
import json
import re
from typing import Any, Literal

from openai import OpenAI
from PIL import Image, UnidentifiedImageError

from shared.config import WorkspaceSettings, get_settings
from shared.domain_rules.guards import to_simplified_chinese

MAX_IMAGE_BYTES = 10 * 1024 * 1024
_JSON_BLOCK_RE = re.compile(r"\{.*\}", re.DOTALL)


def compress_image_to_base64(
    content: bytes,
    *,
    max_dim: int = 1024,
    quality: int = 80,
) -> tuple[str, dict[str, Any]]:
    """校验并压缩上传图片至 max_dim 以内 JPEG base64 Data URI，降低视觉 Token 成本。"""
    if not content or len(content) > MAX_IMAGE_BYTES:
        raise ValueError("请上传 1B 至 10MB 以内的有效图片文件（JPG / PNG / WEBP）。")
    try:
        with Image.open(io.BytesIO(content)) as img:
            orig_w, orig_h = img.size
            rgb = img.convert("RGB")
            rgb.thumbnail((max_dim, max_dim))
            new_w, new_h = rgb.size
            buf = io.BytesIO()
            rgb.save(buf, format="JPEG", quality=quality, optimize=True)
            compressed = buf.getvalue()
    except (UnidentifiedImageError, OSError, ValueError) as exc:
        raise ValueError("无法解析图片文件，请上传未损坏的 JPG / PNG / WEBP 图片。") from exc

    b64 = base64.b64encode(compressed).decode("ascii")
    stats = {
        "orig_width": orig_w,
        "orig_height": orig_h,
        "new_width": new_w,
        "new_height": new_h,
        "orig_kb": round(len(content) / 1024, 1),
        "compressed_kb": round(len(compressed) / 1024, 1),
    }
    return f"data:image/jpeg;base64,{b64}", stats


def _extract_json(text: str) -> dict[str, Any] | None:
    m = _JSON_BLOCK_RE.search(text or "")
    if not m:
        return None
    try:
        obj = json.loads(m.group(0))
        return obj if isinstance(obj, dict) else None
    except ValueError:
        return None


def analyze_image_with_vlm(
    content: bytes,
    *,
    scene: Literal["damage_audit", "product_listing"],
    prompt_hint: str = "",
    use_llm: bool = True,
    settings: WorkspaceSettings | None = None,
) -> dict[str, Any]:
    """压缩图片并调用视觉模型（或规则兜底），所有提取物理参数强制标红人工核对。"""
    data_uri, stats = compress_image_to_base64(content)
    parsed: dict[str, Any] | None = None
    vision_mode = "deterministic_fallback"

    if use_llm:
        ws = settings or get_settings()
        if scene == "damage_audit":
            sys_prompt = (
                "你是跨境售后定责视觉专家。请根据买家破损实拍图输出纯 JSON：\n"
                '{"responsibility_label":"物流压坏|疑似出厂瑕疵|配件缺失|需进一步核实",'
                '"damage_summary_zh":"30字内客观描述破损部位","detected_specs":["提取到的型号/划痕/尺寸/电压等"]}'
            )
        else:
            sys_prompt = (
                "你是亚马逊视觉卖点提炼专家。请根据产品实拍图输出纯 JSON：\n"
                '{"selling_points_zh":["卖点1","卖点2","卖点3"],'
                '"suggested_keywords":["kw1","kw2","kw3"],"detected_specs":["提取到的尺寸/重量/电压/件数"]}'
            )
        for base_url, api_key, model, mode_name in (
            (ws.primary_llm_base_url, ws.primary_llm_api_key, ws.primary_llm_model, "primary_vlm"),
            (
                ws.fallback_llm_base_url,
                ws.fallback_llm_api_key,
                ws.fallback_llm_model,
                "fallback_vlm",
            ),
        ):
            if not (api_key and base_url and model):
                continue
            try:
                client = OpenAI(api_key=api_key, base_url=base_url, timeout=14.0)
                resp = client.chat.completions.create(
                    model=model,
                    messages=[
                        {"role": "system", "content": sys_prompt},
                        {
                            "role": "user",
                            "content": [
                                {"type": "text", "text": prompt_hint or "请分析此图片。"},
                                {"type": "image_url", "image_url": {"url": data_uri}},
                            ],
                        },
                    ],
                    max_tokens=400,
                )
                obj = _extract_json(resp.choices[0].message.content or "")
                if obj:
                    parsed = obj
                    vision_mode = mode_name
                    break
            except Exception:
                continue

    if scene == "damage_audit":
        resp_label = to_simplified_chinese(
            str((parsed or {}).get("responsibility_label") or "疑似运输压损/外观瑕疵（待核实）")
        )
        summary = to_simplified_chinese(
            str((parsed or {}).get("damage_summary_zh") or "")
            or f"已完成实拍图压缩（{stats['orig_width']}x{stats['orig_height']} → "
            f"{stats['new_width']}x{stats['new_height']}），建议核对外包装缓冲与仓内出库质检记录。"
        )
        specs = [
            to_simplified_chinese(str(s))
            for s in ((parsed or {}).get("detected_specs") or ["外观破损位置", "外箱完整度"])
        ]
        return {
            "scene": scene,
            "vision_mode": vision_mode,
            "compression_stats": stats,
            "responsibility_label": resp_label,
            "damage_summary_zh": summary,
            "detected_specs": specs,
            "requires_manual_verification": True,
            "manual_check_banner": (
                "🔴 视觉识别防幻觉红线：图片提取的破损程度、型号及物理规格参数"
                "必须由运营/仓库人工核对原图与质检单后方可定责退款！"
            ),
        }

    selling_points = [
        to_simplified_chinese(str(s))
        for s in (
            (parsed or {}).get("selling_points_zh")
            or [
                "人体工学外观与紧凑机身设计，适配居家与差旅场景",
                "表面防滑耐磨工艺处理，细节做工清晰可见",
                "开箱即用配套齐全（物理参数请对照 ERP 实测值核验）",
            ]
        )
    ]
    keywords = [
        str(k).strip()
        for k in (
            (parsed or {}).get("suggested_keywords") or ["ergonomic design", "portable", "durable"]
        )
        if str(k).strip()
    ]
    specs = [
        to_simplified_chinese(str(s))
        for s in ((parsed or {}).get("detected_specs") or ["包装件数", "外观尺寸与电压标识"])
    ]
    return {
        "scene": scene,
        "vision_mode": vision_mode,
        "compression_stats": stats,
        "selling_points_zh": selling_points,
        "suggested_keywords": keywords,
        "detected_specs": specs,
        "requires_manual_verification": True,
        "manual_check_banner": (
            "🔴 物理参数防幻觉红线：凡从实拍图提取的尺寸、重量、电压、功率或包装件数，"
            "上架前必须与实物包装及 ERP 档案人工核对一致！"
        ),
    }
