"""应用级企业微信登录启用开关：关闭后保留登录信息，阻断该应用相关接口调用。"""
import hashlib
import hmac
import json
import secrets
import time
from datetime import timedelta
from urllib.parse import parse_qs, urlparse

import pytest
from django.test import Client
from django.utils import timezone

from apps.accounts.models import SocialAccount, WeChatWorkBindTicket
from apps.applications.models import Application
from apps.audit.models import AuditLog
from apps.wework.bind_channel import hash_token
from common.errors import ErrorCode

CORPID = "ww1234567890"
AGENTID = "1000002"
WB_SECRET = "ww_secret_abc"
REDIRECT_URI = "https://app.example.com/wework/callback"
SELF_HOSTED_LOGIN_PATH = "/api/v1/wework/self_hosted/login_sessions"
HOSTED_AUTHORIZE_PATH = "/api/v1/auth/wechat_work/authorize"
HOSTED_CALLBACK_PATH = "/api/v1/auth/wechat_work/callback"
BIND_PAGE_PATH = "/wework/bind"

pytestmark = pytest.mark.django_db


def _json(resp):
    return json.loads(resp.content)


@pytest.fixture
def ww_app(tenant_default):
    return Application.objects.create(
        tenant=tenant_default,
        name="企微开关测试应用",
        app_key="switchkey001",
        app_secret="switch_app_secret",
        callback_urls=[REDIRECT_URI],
        default_access_user_types=["internal", "external"],
        wechat_work_corpid=CORPID,
        wechat_work_agentid=AGENTID,
        wechat_work_secret=WB_SECRET,
        unpersisted_user_policy="auto_create",
    )


@pytest.fixture
def ww_app_b(tenant_b):
    return Application.objects.create(
        tenant=tenant_b,
        name="企微开关测试应用B",
        app_key="switchkey002",
        app_secret="switch_app_secret_b",
        callback_urls=[REDIRECT_URI],
        default_access_user_types=["internal", "external"],
        wechat_work_corpid="ww_b_0001",
        wechat_work_agentid="2000003",
        wechat_work_secret="ww_secret_b",
        unpersisted_user_policy="auto_create",
    )


def _post_signed(client, app, path, payload=None):
    raw_body = json.dumps(payload or {}, ensure_ascii=False).encode("utf-8")
    timestamp = str(int(time.time()))
    nonce = secrets.token_hex(8)
    body_hash = hashlib.sha256(raw_body).hexdigest()
    source = "\n".join(["POST", path, app.app_key, timestamp, nonce, body_hash])
    signature = hmac.new(
        app.app_secret.encode("utf-8"), source.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    return client.post(
        path,
        data=raw_body,
        content_type="application/json",
        HTTP_X_APP_KEY=app.app_key,
        HTTP_X_TIMESTAMP=timestamp,
        HTTP_X_NONCE=nonce,
        HTTP_X_SIGNATURE=signature,
    )


def _disable(app):
    app.wechat_work_login_enabled = False
    app.save(update_fields=["wechat_work_login_enabled"])


# ==================== 编辑应用管理接口 ====================


def test_admin_app_update_switch(staff_auth_headers, ww_app):
    client = Client()
    detail_path = f"/api/v1/admin/applications/{ww_app.id}"

    resp = client.get(detail_path, **staff_auth_headers)
    assert resp.status_code == 200
    assert _json(resp)["data"]["wechat_work_login_enabled"] is True

    resp = client.put(
        detail_path,
        data=json.dumps({"wechat_work_login_enabled": False}),
        content_type="application/json",
        **staff_auth_headers,
    )
    assert resp.status_code == 200
    assert _json(resp)["data"]["wechat_work_login_enabled"] is False

    ww_app.refresh_from_db()
    assert ww_app.wechat_work_login_enabled is False
    # 关闭开关不清空企业微信配置
    assert ww_app.wechat_work_corpid == CORPID
    assert ww_app.wechat_work_agentid == AGENTID
    assert ww_app.wechat_work_secret == WB_SECRET

    log = AuditLog.objects.filter(
        action="admin.app.update", resource_id=ww_app.id
    ).order_by("-id").first()
    assert log is not None
    assert log.detail["wechat_work_login_enabled"] is False


def test_admin_app_update_auto_group_ids(staff_auth_headers, ww_app, tenant_default, tenant_b):
    from apps.users.models import UserGroup
    group1 = UserGroup.objects.create(tenant=tenant_default, name="自动组1")
    group2 = UserGroup.objects.create(tenant=tenant_default, name="自动组2")
    disabled_group = UserGroup.objects.create(
        tenant=tenant_default, name="停用自动组", status=False,
    )
    other_group = UserGroup.objects.create(tenant=tenant_b, name="其他租户自动组")
    client = Client()
    detail_path = f"/api/v1/admin/applications/{ww_app.id}"

    resp = client.put(
        detail_path,
        data=json.dumps({"wechat_work_auto_group_ids": [group2.id, group1.id, group2.id]}),
        content_type="application/json",
        **staff_auth_headers,
    )
    assert resp.status_code == 200
    assert _json(resp)["data"]["wechat_work_auto_group_ids"] == [group2.id, group1.id]
    ww_app.refresh_from_db()
    assert ww_app.wechat_work_auto_group_ids == [group2.id, group1.id]

    resp = client.put(
        detail_path,
        data=json.dumps({"wechat_work_auto_group_ids": [disabled_group.id]}),
        content_type="application/json",
        **staff_auth_headers,
    )
    assert resp.status_code == 400
    resp = client.put(
        detail_path,
        data=json.dumps({"wechat_work_auto_group_ids": [other_group.id]}),
        content_type="application/json",
        **staff_auth_headers,
    )
    assert resp.status_code == 400
    ww_app.refresh_from_db()
    assert ww_app.wechat_work_auto_group_ids == [group2.id, group1.id]

    resp = client.put(
        detail_path,
        data=json.dumps({"wechat_work_auto_group_ids": []}),
        content_type="application/json",
        **staff_auth_headers,
    )
    assert resp.status_code == 200
    ww_app.refresh_from_db()
    assert ww_app.wechat_work_auto_group_ids == []


# ==================== 关闭后阻断 ====================


def test_disabled_blocks_self_hosted_login_and_keeps_config(ww_app):
    _disable(ww_app)
    client = Client()
    resp = _post_signed(
        client, ww_app, SELF_HOSTED_LOGIN_PATH, {"redirect_uri": REDIRECT_URI}
    )
    body = _json(resp)
    assert resp.status_code == 403
    assert body["code"] == ErrorCode.WECHAT_WORK_LOGIN_DISABLED

    ww_app.refresh_from_db()
    assert ww_app.wechat_work_corpid == CORPID
    assert ww_app.wechat_work_agentid == AGENTID
    assert ww_app.wechat_work_secret == WB_SECRET


def test_disabled_blocks_hosted_authorize(ww_app):
    _disable(ww_app)
    client = Client()
    resp = client.get(
        f"{HOSTED_AUTHORIZE_PATH}?app_key={ww_app.app_key}&redirect_uri={REDIRECT_URI}"
    )
    assert resp.status_code == 403
    assert _json(resp)["code"] == ErrorCode.WECHAT_WORK_LOGIN_DISABLED


def test_disabled_blocks_hosted_callback(ww_app):
    client = Client()
    # 开启状态下获取合法 state
    resp = client.get(
        f"{HOSTED_AUTHORIZE_PATH}?app_key={ww_app.app_key}&redirect_uri={REDIRECT_URI}"
    )
    assert resp.status_code == 200
    authorize_url = _json(resp)["data"]["authorize_url"]
    state = parse_qs(urlparse(authorize_url).query)["state"][0]

    _disable(ww_app)
    resp = client.get(f"{HOSTED_CALLBACK_PATH}?code=fake_code&state={state}")
    assert resp.status_code == 302
    query = parse_qs(urlparse(resp["Location"]).query)
    assert query["error_code"][0] == str(ErrorCode.WECHAT_WORK_LOGIN_DISABLED)


def test_disabled_blocks_bind_page_and_keeps_ticket(ww_app, tenant_default, staff_user):
    raw_ticket = "ww_bind_ticket_for_switch_test"
    ticket = WeChatWorkBindTicket.objects.create(
        ticket_hash=hash_token(raw_ticket),
        app=ww_app,
        tenant=tenant_default,
        user=staff_user,
        redirect_uri=REDIRECT_URI,
        scene="qr",
        expires_at=timezone.now() + timedelta(minutes=10),
    )
    _disable(ww_app)

    client = Client()
    resp = client.get(f"{BIND_PAGE_PATH}?ticket={raw_ticket}")
    assert resp.status_code == 403
    assert "企业微信登录已关闭" in resp.content.decode("utf-8")

    # 绑定票据信息保留且未被消费
    ticket.refresh_from_db()
    assert ticket.ticket_used_at is None
    assert ticket.completed_at is None


def test_reenable_restores_login(ww_app):
    _disable(ww_app)
    client = Client()
    resp = _post_signed(
        client, ww_app, SELF_HOSTED_LOGIN_PATH, {"redirect_uri": REDIRECT_URI}
    )
    assert resp.status_code == 403

    ww_app.wechat_work_login_enabled = True
    ww_app.save(update_fields=["wechat_work_login_enabled"])
    resp = _post_signed(
        client, ww_app, SELF_HOSTED_LOGIN_PATH, {"redirect_uri": REDIRECT_URI}
    )
    assert resp.status_code == 200


def test_other_application_not_affected(ww_app, ww_app_b):
    _disable(ww_app)
    client = Client()
    resp = _post_signed(
        client, ww_app_b, SELF_HOSTED_LOGIN_PATH, {"redirect_uri": REDIRECT_URI}
    )
    assert resp.status_code == 200


def test_bound_user_cannot_login_when_login_disabled(ww_app, tenant_default, normal_user):
    SocialAccount.objects.create(
        user=normal_user,
        tenant=tenant_default,
        provider="wechat_work",
        open_id=f"{CORPID}:zhangsan",
    )
    _disable(ww_app)
    client = Client()
    resp = _post_signed(
        client, ww_app, SELF_HOSTED_LOGIN_PATH, {"redirect_uri": REDIRECT_URI}
    )
    assert resp.status_code == 403
    assert _json(resp)["code"] == ErrorCode.WECHAT_WORK_LOGIN_DISABLED

    resp = client.get(
        f"{HOSTED_AUTHORIZE_PATH}?app_key={ww_app.app_key}&redirect_uri={REDIRECT_URI}"
    )
    assert resp.status_code == 403
    assert _json(resp)["code"] == ErrorCode.WECHAT_WORK_LOGIN_DISABLED


def test_bound_user_cannot_login_when_app_disabled(ww_app, tenant_default, normal_user):
    SocialAccount.objects.create(
        user=normal_user,
        tenant=tenant_default,
        provider="wechat_work",
        open_id=f"{CORPID}:zhangsan",
    )
    ww_app.status = False
    ww_app.save(update_fields=["status"])
    client = Client()
    resp = _post_signed(
        client, ww_app, SELF_HOSTED_LOGIN_PATH, {"redirect_uri": REDIRECT_URI}
    )
    assert resp.status_code == 403
    assert _json(resp)["code"] == ErrorCode.APP_DISABLED

    resp = client.get(
        f"{HOSTED_AUTHORIZE_PATH}?app_key={ww_app.app_key}&redirect_uri={REDIRECT_URI}"
    )
    assert resp.status_code == 403
    assert _json(resp)["code"] == ErrorCode.APP_DISABLED
