import json

from django.db import migrations, models


def backfill_identity_type(apps, schema_editor):
    """从既有 extra_data 回填企业微信身份类型，无法判断的保持为空"""
    SocialAccount = apps.get_model("accounts", "SocialAccount")
    for social in SocialAccount.objects.exclude(extra_data__isnull=True).iterator():
        extra = social.extra_data
        if isinstance(extra, str):
            try:
                extra = json.loads(extra)
            except (ValueError, TypeError):
                extra = None
        if not isinstance(extra, dict):
            continue
        identity_type = extra.get("identity_type")
        if identity_type in ("internal", "external"):
            social.identity_type = identity_type
            social.save(update_fields=["identity_type"])


class Migration(migrations.Migration):

    dependencies = [
        ("accounts", "0018_auto_20261217_2356"),
    ]

    operations = [
        migrations.AddField(
            model_name="socialaccount",
            name="identity_type",
            field=models.CharField(
                blank=True,
                choices=[("internal", "企业内部成员"), ("external", "企业外部联系人")],
                max_length=16,
                null=True,
                verbose_name="第三方身份类型",
            ),
        ),
        migrations.RunPython(backfill_identity_type, migrations.RunPython.noop),
    ]
