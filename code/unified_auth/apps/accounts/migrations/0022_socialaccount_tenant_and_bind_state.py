from django.db import migrations, models
import django.db.models.deletion


def backfill_social_account_tenant(apps, schema_editor):
    SocialAccount = apps.get_model("accounts", "SocialAccount")
    User = apps.get_model("accounts", "User")
    tenant_map = dict(User.objects.values_list("id", "tenant_id"))
    batch = []
    for social in SocialAccount.objects.only("id", "user_id").iterator():
        tenant_id = tenant_map.get(social.user_id)
        if tenant_id is None:
            continue
        social.tenant_id = tenant_id
        batch.append(social)
        if len(batch) >= 500:
            SocialAccount.objects.bulk_update(batch, ["tenant"])
            batch = []
    if batch:
        SocialAccount.objects.bulk_update(batch, ["tenant"])


class Migration(migrations.Migration):

    dependencies = [
        ("accounts", "0021_alter_wechatworkauthstate_mode"),
    ]

    operations = [
        migrations.AddField(
            model_name="socialaccount",
            name="tenant",
            field=models.ForeignKey(
                null=True,
                on_delete=django.db.models.deletion.CASCADE,
                related_name="social_accounts",
                to="accounts.tenant",
                verbose_name="所属租户",
            ),
        ),
        migrations.RunPython(backfill_social_account_tenant, migrations.RunPython.noop),
        migrations.AlterField(
            model_name="socialaccount",
            name="tenant",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.CASCADE,
                related_name="social_accounts",
                to="accounts.tenant",
                verbose_name="所属租户",
            ),
        ),
        migrations.AlterUniqueTogether(
            name="socialaccount",
            unique_together={("tenant", "provider", "open_id")},
        ),
        migrations.AddField(
            model_name="wechatworkauthstate",
            name="bind_user_id",
            field=models.IntegerField(blank=True, null=True, verbose_name="绑定目标用户ID"),
        ),
    ]
