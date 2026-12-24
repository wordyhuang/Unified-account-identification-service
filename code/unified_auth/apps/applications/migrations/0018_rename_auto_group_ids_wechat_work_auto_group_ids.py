from django.db import migrations


class Migration(migrations.Migration):

    dependencies = [
        ("applications", "0017_application_auto_group_ids"),
    ]

    operations = [
        migrations.RenameField(
            model_name="application",
            old_name="auto_group_ids",
            new_name="wechat_work_auto_group_ids",
        ),
    ]
