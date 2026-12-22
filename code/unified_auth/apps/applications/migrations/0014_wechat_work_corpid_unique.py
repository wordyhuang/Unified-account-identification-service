from django.db import migrations, models
from django.db.models import Count


def normalize_wechat_work_corpid(apps, schema_editor):
    """空字符串/空白 CorpID 统一规范化为 NULL，并拦截重复非空配置"""
    Application = apps.get_model("applications", "Application")
    for app in Application.objects.exclude(wechat_work_corpid__isnull=True).iterator():
        raw_value = app.wechat_work_corpid or ""
        stripped = raw_value.strip()
        normalized = stripped or None
        if normalized != app.wechat_work_corpid:
            Application.objects.filter(pk=app.pk).update(wechat_work_corpid=normalized)

    duplicates = list(
        Application.objects.exclude(wechat_work_corpid__isnull=True)
        .values("wechat_work_corpid")
        .annotate(total=Count("id"))
        .filter(total__gt=1)
        .values_list("wechat_work_corpid", flat=True)
    )
    if duplicates:
        raise RuntimeError(
            "存在重复的企业微信 CorpID 配置，请先清理后再执行迁移: {}".format(
                ", ".join(str(item) for item in duplicates)
            )
        )


class Migration(migrations.Migration):

    dependencies = [
        ("applications", "0013_encrypt_application_secrets"),
    ]

    operations = [
        migrations.RunPython(normalize_wechat_work_corpid, migrations.RunPython.noop),
        migrations.AddConstraint(
            model_name="application",
            constraint=models.UniqueConstraint(
                fields=("wechat_work_corpid",),
                name="uniq_application_wechat_work_corpid",
            ),
        ),
    ]
