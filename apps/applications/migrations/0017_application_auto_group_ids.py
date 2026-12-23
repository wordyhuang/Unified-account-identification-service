from django.db import migrations

import common.fields


class Migration(migrations.Migration):

    dependencies = [
        ("applications", "0016_application_wechat_work_login_enabled"),
    ]

    operations = [
        migrations.AddField(
            model_name="application",
            name="auto_group_ids",
            field=common.fields.CompatibleJSONField(
                blank=True,
                default=list,
                help_text="企业微信登录自动创建新用户时自动加入的用户组ID列表",
                null=True,
                verbose_name="自动落库用户组ID列表",
            ),
        ),
    ]
