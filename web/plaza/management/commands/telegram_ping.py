from django.conf import settings
from django.core.management.base import BaseCommand

from plaza.signal_card import format_signal_text
from plaza.telegram_notify import send_text


class Command(BaseCommand):
    help = "往 TELEGRAM_NOTIFY_CHAT_ID 发测试消息，确认机器人能发到群"

    def add_arguments(self, parser):
        parser.add_argument("--card", action="store_true", help="发一条示例开单文字")

    def handle(self, *args, **options):
        chat = (settings.TELEGRAM_NOTIFY_CHAT_ID or "").strip()
        token = (settings.TELEGRAM_BOT_TOKEN or "").strip()
        if not token:
            self.stderr.write("缺少 TELEGRAM_BOT_TOKEN")
            return
        if not chat:
            self.stderr.write(
                "缺少 TELEGRAM_NOTIFY_CHAT_ID。把机器人拉进群后，打开 "
                f"https://api.telegram.org/bot{token[:10]}…/getUpdates 查看 chat.id"
            )
            return
        if options.get("card"):
            send_text(
                format_signal_text(
                    {
                        "name": "测试交易员",
                        "action": "加仓",
                        "symbol": "BTC",
                        "side": "做空",
                        "leverage": "49x | 全仓",
                        "qty": "+5 BTC",
                        "price": "45,000.00 USDT",
                        "entry": "53,032.46 USDT",
                        "size": "50 BTC",
                        "liq": "75,094.89 USDT",
                        "when": "2026-12-22 13:33",
                    }
                )
            )
            self.stdout.write(self.style.SUCCESS(f"已发送示例开单到 {chat}"))
            return
        send_text("AlphaScope 测试：群通知已接通。打开对应开关后，新开单会按信号格式推到这里。")
        self.stdout.write(self.style.SUCCESS(f"已发送到 {chat}"))
