from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("applications", "0010_callback_cors_separation"),
    ]

    operations = [
        migrations.AddField(
            model_name="application",
            name="password_change_mode",
            field=models.CharField(
                choices=[("builtin", "平台自带"), ("custom", "应用自定义")],
                default="builtin",
                max_length=16,
                verbose_name="密码修改页模式",
            ),
        ),
        migrations.AddField(
            model_name="application",
            name="password_change_page_url",
            field=models.URLField(
                blank=True,
                default="",
                max_length=512,
                verbose_name="应用自定义密码修改页地址",
            ),
        ),
    ]
