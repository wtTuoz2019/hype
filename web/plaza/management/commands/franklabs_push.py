from django.core.management.base import BaseCommand

from plaza.telegram_notify import push_franklabs_new_events


class Command(BaseCommand):
    help = "把 franklabs 新开单按信号文字+按钮推到 Telegram 群（需 TELEGRAM_PUSH_FRANKLABS=1）"

    def add_arguments(self, parser):
        parser.add_argument("--limit", type=int, default=20)

    def handle(self, *args, **options):
        result = push_franklabs_new_events(limit=int(options.get("limit") or 20))
        self.stdout.write(str(result))
