from django.db import migrations
from django.utils import timezone


def retire_legacy_single_bind_codes(apps, schema_editor):
    BindCode = apps.get_model("invites", "WeChatWorkBindCode")
    now = timezone.now()
    for code_obj in BindCode.objects.filter(mode="single").iterator():
        if code_obj.max_uses != 1 or code_obj.expires_at is None:
            code_obj.status = 0
            code_obj.max_uses = 1
            code_obj.expires_at = now
            code_obj.save(update_fields=["status", "max_uses", "expires_at", "updated_at"])


class Migration(migrations.Migration):

    dependencies = [
        ("invites", "0009_wechatworkbindcode"),
    ]

    operations = [
        migrations.RunPython(retire_legacy_single_bind_codes, migrations.RunPython.noop),
    ]
