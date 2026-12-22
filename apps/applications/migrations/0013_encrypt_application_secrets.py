from django.db import migrations
import common.fields


class Migration(migrations.Migration):

    dependencies = [
        ("applications", "0012_auto_20261217_2356"),
    ]

    operations = [
        migrations.AlterField(
            model_name="application",
            name="app_secret",
            field=common.fields.EncryptedCharField(max_length=512, verbose_name="AppSecret"),
        ),
        migrations.AlterField(
            model_name="application",
            name="wechat_mp_app_secret",
            field=common.fields.EncryptedCharField(max_length=512, null=True, blank=True, verbose_name="微信小程序AppSecret"),
        ),
        migrations.AlterField(
            model_name="application",
            name="wechat_web_app_secret",
            field=common.fields.EncryptedCharField(max_length=512, null=True, blank=True, verbose_name="微信网页AppSecret"),
        ),
        migrations.AlterField(
            model_name="application",
            name="wechat_work_secret",
            field=common.fields.EncryptedCharField(max_length=512, null=True, blank=True, verbose_name="企业微信Secret"),
        ),
    ]
