from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('accounts', '0027_auto_20261227_2054'),
    ]

    operations = [
        migrations.AddField(
            model_name='wechatworkbindticket',
            name='import_phone',
            field=models.BooleanField(default=True, verbose_name='导入企业微信手机号'),
        ),
    ]
