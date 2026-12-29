import json

import pytest
from django.db import connection

from apps.applications.models import Application

pytestmark = pytest.mark.django_db

ALL_SECRET_FIELDS = (
    "app_secret",
    "wechat_mp_app_secret",
    "wechat_web_app_secret",
    "wechat_work_secret",
)


def test_applications_template_alert_is_explicitly_closed(api_client):
    resp = api_client.get("/admin-panel/applications/")
    assert resp.status_code == 200
    html = resp.content.decode("utf-8")
    alert_start = html.index('<el-alert v-if="formSecretFailedLabels.length"')
    alert_end = html.index("</el-alert>", alert_start)
    form_pos = html.index("<wd-data-form", alert_start)
    # in-DOM 模板中自定义标签不能自闭合，表单项必须位于警告节点外部
    assert form_pos > alert_end


def _corrupt_app_secrets(app_id):
    with connection.cursor() as cursor:
        cursor.execute(
            "UPDATE application SET app_secret = %s, wechat_mp_app_secret = %s, "
            "wechat_web_app_secret = %s, wechat_work_secret = %s WHERE id = %s",
            ["enc:v1:broken", "enc:v1:broken", "enc:v1:broken", "enc:v1:broken", app_id],
        )


def test_app_list_and_detail_survive_undecryptable_secrets(
    api_client, staff_auth_headers, app
):
    _corrupt_app_secrets(app.id)

    resp = api_client.get("/api/v1/admin/applications?page=1&page_size=10", **staff_auth_headers)
    body = json.loads(resp.content)
    assert resp.status_code == 200
    assert body["code"] == 0
    item = [a for a in body["data"]["apps"] if a["id"] == app.id][0]
    assert set(item["secret_decrypt_failed"]) == set(ALL_SECRET_FIELDS)
    assert item["wechat_mp_app_secret"] == "***"
    assert item["wechat_web_app_secret"] == "***"
    assert item["wechat_work_secret"] == "***"

    detail = api_client.get(f"/api/v1/admin/applications/{app.id}", **staff_auth_headers)
    detail_body = json.loads(detail.content)
    assert detail_body["code"] == 0
    assert set(detail_body["data"]["secret_decrypt_failed"]) == set(ALL_SECRET_FIELDS)

    status_resp = api_client.patch(
        f"/api/v1/admin/applications/{app.id}/status",
        {"status": False},
        content_type="application/json",
        **staff_auth_headers,
    )
    assert json.loads(status_resp.content)["code"] == 0

    roles_resp = api_client.get(f"/api/v1/admin/applications/{app.id}/roles", **staff_auth_headers)
    assert json.loads(roles_resp.content)["code"] == 0
    groups_resp = api_client.get(f"/api/v1/admin/applications/{app.id}/groups", **staff_auth_headers)
    assert json.loads(groups_resp.content)["code"] == 0


def test_admin_can_reenter_wechat_secrets_and_regenerate_app_secret(
    api_client, staff_auth_headers, app
):
    _corrupt_app_secrets(app.id)

    update_resp = api_client.put(
        f"/api/v1/admin/applications/{app.id}",
        {
            "name": "密钥恢复测试应用",
            "wechat_mp_app_secret": "new-mp-secret",
            "wechat_web_app_secret": "new-web-secret",
            "wechat_work_secret": "new-work-secret",
        },
        content_type="application/json",
        **staff_auth_headers,
    )
    update_body = json.loads(update_resp.content)
    assert update_resp.status_code == 200
    assert update_body["code"] == 0
    assert update_body["data"]["name"] == "密钥恢复测试应用"
    assert update_body["data"]["secret_decrypt_failed"] == ["app_secret"]
    assert update_body["data"]["wechat_work_secret"] == "***"

    secret_resp = api_client.get(
        f"/api/v1/admin/applications/{app.id}/secret", **staff_auth_headers
    )
    secret_body = json.loads(secret_resp.content)
    assert secret_body["code"] == 0
    assert secret_body["data"]["decrypt_failed"] is True
    assert secret_body["data"]["app_secret"] == ""

    regenerate_resp = api_client.post(
        f"/api/v1/admin/applications/{app.id}/regenerate-secret", **staff_auth_headers
    )
    regenerate_body = json.loads(regenerate_resp.content)
    assert regenerate_resp.status_code == 200
    assert regenerate_body["code"] == 0
    new_secret = regenerate_body["data"]["app_secret"]
    assert new_secret

    # 重新生成并保存后，应用可正常按当前密钥解密
    saved_app = Application.objects.get(id=app.id)
    assert saved_app.name == "密钥恢复测试应用"
    assert saved_app.app_secret == new_secret
    assert saved_app.wechat_mp_app_secret == "new-mp-secret"
    assert saved_app.wechat_web_app_secret == "new-web-secret"
    assert saved_app.wechat_work_secret == "new-work-secret"

    secret_after = api_client.get(
        f"/api/v1/admin/applications/{app.id}/secret", **staff_auth_headers
    )
    after_body = json.loads(secret_after.content)
    assert after_body["code"] == 0
    assert after_body["data"]["decrypt_failed"] is False
    assert after_body["data"]["app_secret"] == new_secret
