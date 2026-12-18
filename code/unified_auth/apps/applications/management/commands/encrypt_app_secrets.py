from django.core.management.base import BaseCommand
from django.db import connection

from apps.applications.models import Application
from common.field_crypto import encrypt_value, is_encrypted


SECRET_FIELDS = (
    "app_secret",
    "wechat_mp_app_secret",
    "wechat_web_app_secret",
    "wechat_work_secret",
)


class Command(BaseCommand):
    help = "将应用表中存量的明文 Secret 加密回填为密文（可重复执行，已加密值自动跳过）"

    def handle(self, *args, **options):
        quote = connection.ops.quote_name
        table = quote(Application._meta.db_table)
        columns = ", ".join(quote(name) for name in ("id",) + SECRET_FIELDS)
        with connection.cursor() as cursor:
            cursor.execute(f"SELECT {columns} FROM {table}")
            rows = cursor.fetchall()

        updated_fields = 0
        updated_rows = 0
        for row in rows:
            row_id = row[0]
            raw_values = row[1:]
            updates = {}
            for field_name, raw_value in zip(SECRET_FIELDS, raw_values):
                if raw_value in (None, "") or is_encrypted(raw_value):
                    continue
                updates[field_name] = encrypt_value(raw_value)
            if not updates:
                continue
            assignments = ", ".join(f"{quote(name)} = %s" for name in updates)
            with connection.cursor() as cursor:
                cursor.execute(
                    f"UPDATE {table} SET {assignments} WHERE {quote('id')} = %s",
                    list(updates.values()) + [row_id],
                )
            updated_rows += 1
            updated_fields += len(updates)

        self.stdout.write(
            self.style.SUCCESS(
                f"应用 Secret 加密回填完成：处理 {updated_rows} 条记录，加密 {updated_fields} 个字段"
            )
        )
