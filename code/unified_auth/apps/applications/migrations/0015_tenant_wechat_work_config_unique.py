from django.db import migrations, models


def normalize_wechat_work_fields(apps, schema_editor):
    Application = apps.get_model("applications", "Application")
    for app in Application.objects.filter(wechat_work_corpid="").iterator():
        app.wechat_work_corpid = None
        app.save(update_fields=["wechat_work_corpid"])
    for app in Application.objects.filter(wechat_work_agentid="").iterator():
        app.wechat_work_agentid = None
        app.save(update_fields=["wechat_work_agentid"])


class Migration(migrations.Migration):

    dependencies = [
        ("applications", "0014_wechat_work_corpid_unique"),
    ]

    operations = [
        migrations.RunPython(normalize_wechat_work_fields, migrations.RunPython.noop),
        migrations.RemoveConstraint(
            model_name="application",
            name="uniq_application_wechat_work_corpid",
        ),
        migrations.AddConstraint(
            model_name="application",
            constraint=models.UniqueConstraint(
                fields=("tenant", "wechat_work_corpid", "wechat_work_agentid"),
                name="uniq_application_tenant_wechat_work_config",
            ),
        ),
    ]
