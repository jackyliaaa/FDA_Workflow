"""供人工运行或任务计划程序调用的单次 FBA 批处理。"""

import argparse
import sys
from datetime import date
from pathlib import Path

from pydantic import TypeAdapter

from agents.fba_stock_alert.analysis import AlertReport
from agents.fba_stock_alert.reports import MAX_FILE_BYTES
from agents.fba_stock_alert.service import build_card, from_reports
from shared.config import get_settings
from shared.feishu_push.app_bot import FeishuAppBot, FeishuAppBotError
from shared.feishu_push.webhook import send_webhook_card


def _read(path: Path) -> tuple[str, bytes]:
    with path.open("rb") as handle:
        return path.name, handle.read(MAX_FILE_BYTES + 1)


def main() -> int:
    parser = argparse.ArgumentParser(description="读取库存和销量报表，运行 FBA 断货预警")
    parser.add_argument("--inventory", required=True, type=Path)
    parser.add_argument("--sales", required=True, type=Path)
    parser.add_argument("--site", required=True, choices=["US", "DE", "JP"])
    parser.add_argument("--store", required=True)
    parser.add_argument("--reference-date", type=date.fromisoformat)
    parser.add_argument("--transport", default="webhook", choices=["webhook", "app"])
    parser.add_argument("--send", action="store_true", help="显式发送真实飞书通知")
    args = parser.parse_args()

    try:
        report = from_reports(
            _read(args.inventory),
            _read(args.sales),
            site=args.site,
            store=args.store,
            reference_date=args.reference_date,
        )
        card = build_card(report)
        # 输出可重跑的报告。预览时不会读取飞书配置或访问网络。
        sys.stdout.buffer.write(TypeAdapter(AlertReport).dump_json(report, indent=2) + b"\n")
        sys.stdout.buffer.flush()
        if not args.send:
            print("DRY-RUN：预警报告已生成，未发送飞书。", file=sys.stderr)
            return 0
        settings = get_settings()
        if args.transport == "app":
            FeishuAppBot(settings.feishu_app_id, settings.feishu_app_secret).send_card(
                card,
                settings.fba_feishu_chat_id,
                dry_run=False,
            )
        else:
            send_webhook_card(
                card,
                settings.fba_feishu_webhook_url,
                signing_secret=settings.fba_feishu_webhook_secret,
                dry_run=False,
            )
        print("飞书预警已发送。", file=sys.stderr)
        return 0
    except (OSError, ValueError, FeishuAppBotError) as exc:
        print(str(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
