from django.core.management.base import BaseCommand
from django.db.models import Q
from django.utils import timezone

from apps.accounts.models import WeChatWorkAuthState


class Command(BaseCommand):
    help = "按批清理已过期或已使用的企业微信登录 state 记录"

    def add_arguments(self, parser):
        parser.add_argument("--batch-size", type=int, default=1000)
        parser.add_argument("--dry-run", action="store_true")

    def handle(self, *args, **options):
        batch_size = max(1, int(options["batch_size"]))
        now = timezone.now()
        queryset = WeChatWorkAuthState.objects.filter(
            Q(expires_at__lte=now) | Q(used_at__isnull=False)
        )
        if options["dry_run"]:
            self.stdout.write(
                "[dry-run] 待清理企业微信登录 state 数量: {}".format(queryset.count())
            )
            return

        total = 0
        while True:
            ids = list(queryset.values_list("id", flat=True)[:batch_size])
            if not ids:
                break
            deleted, _ = WeChatWorkAuthState.objects.filter(id__in=ids).delete()
            total += deleted
        self.stdout.write("已清理企业微信登录 state 记录: {}".format(total))
