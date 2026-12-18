"""邀请码「注册需审核」流程测试：待审入库、管理端审核、审批后建号。"""
import json

import pytest
from django.contrib.auth.hashers import check_password

from apps.accounts.models import User, UserProfile
from apps.invites.models import InviteCode, RegistrationApplication


pytestmark = pytest.mark.django_db


@pytest.fixture
def review_code(tenant_default):
    """需审核的邀请码：注册提交后进入待审核列表。"""
    return InviteCode.objects.create(
        tenant=tenant_default,
        code="e" * 32,
        short_code="e1f2a3b4",
        remark="校招邀请",
        user_type="external",
        max_uses=10,
        requires_review=True,
    )


@pytest.fixture
def direct_code(tenant_default):
    """不需审核的邀请码：注册直接建号。"""
    return InviteCode.objects.create(
        tenant=tenant_default,
        code="f" * 32,
        short_code="f1e2d3c4",
        user_type="external",
        max_uses=10,
    )


def _register(api_client, code, payload):
    return api_client.post(
        f"/api/v1/public/invite/{code.code}/register",
        payload,
        content_type="application/json",
    )


class TestInviteCodeReviewFlag:
    def test_create_with_requires_review(self, api_client, staff_auth_headers):
        resp = api_client.post(
            "/api/v1/admin/invite-codes",
            {"remark": "需审核", "requires_review": True},
            content_type="application/json",
            **staff_auth_headers,
        )
        data = json.loads(resp.content)
        assert data["code"] == 0
        assert data["data"]["requires_review"] is True

    def test_create_with_review_and_auto_groups(self, api_client, staff_auth_headers, tenant_default):
        """需审核 + 审核通过入组：多个用户组随码保存并回显。"""
        from apps.users.models import UserGroup

        group_a = UserGroup.objects.create(tenant=tenant_default, name="审核组A", code="rev_a")
        group_b = UserGroup.objects.create(tenant=tenant_default, name="审核组B", code="rev_b")
        resp = api_client.post(
            "/api/v1/admin/invite-codes",
            {"remark": "需审核入组", "requires_review": True,
             "auto_group_ids": [group_a.id, group_b.id]},
            content_type="application/json",
            **staff_auth_headers,
        )
        data = json.loads(resp.content)
        assert data["code"] == 0
        assert data["data"]["requires_review"] is True
        assert data["data"]["auto_group_ids"] == [group_a.id, group_b.id]

    def test_default_not_require_review(self, api_client, staff_auth_headers):
        resp = api_client.post(
            "/api/v1/admin/invite-codes",
            {"remark": "直接注册"},
            content_type="application/json",
            **staff_auth_headers,
        )
        data = json.loads(resp.content)
        assert data["data"]["requires_review"] is False

    def test_patch_requires_review(self, api_client, staff_auth_headers, direct_code):
        resp = api_client.patch(
            f"/api/v1/admin/invite-codes/{direct_code.id}",
            {"requires_review": True},
            content_type="application/json",
            **staff_auth_headers,
        )
        data = json.loads(resp.content)
        assert data["code"] == 0
        direct_code.refresh_from_db()
        assert direct_code.requires_review is True

    def test_public_info_exposes_flag(self, api_client, review_code):
        resp = api_client.get(f"/api/v1/public/invite/{review_code.code}")
        data = json.loads(resp.content)
        assert data["code"] == 0
        assert data["data"]["requires_review"] is True


class TestRegisterPending:
    def test_register_creates_pending_application(self, api_client, review_code, tenant_default):
        resp = _register(api_client, review_code, {
            "username": "pending_user", "password": "pass123456",
            "phone": "13800001234", "nickname": "待审用户",
        })
        data = json.loads(resp.content)
        assert data["code"] == 0
        assert data["data"]["pending"] is True
        assert data["data"]["redirect_url"] is None

        # 不直接建号，注册信息落待审表
        assert not User.objects.filter(tenant=tenant_default, username="pending_user").exists()
        application = RegistrationApplication.objects.get(username="pending_user")
        assert application.status == "pending"
        assert application.user_type == "external"
        assert application.extra_values["phone"] == "13800001234"
        assert check_password("pass123456", application.password_hash)

        review_code.refresh_from_db()
        assert review_code.used_count == 1

    def test_direct_code_still_creates_user(self, api_client, direct_code, tenant_default):
        resp = _register(api_client, direct_code, {"username": "direct_user", "password": "pass123456"})
        data = json.loads(resp.content)
        assert data["code"] == 0
        assert data["data"].get("pending") is not True
        assert User.objects.filter(tenant=tenant_default, username="direct_user").exists()

    def test_duplicate_pending_username_rejected(self, api_client, review_code):
        payload = {"username": "same_name", "password": "pass123456"}
        assert json.loads(_register(api_client, review_code, payload).content)["code"] == 0
        data = json.loads(_register(api_client, review_code, payload).content)
        assert data["code"] == -10602
        assert RegistrationApplication.objects.filter(username="same_name").count() == 1

    def test_duplicate_pending_phone_rejected(self, api_client, review_code):
        _register(api_client, review_code, {
            "username": "phone_a", "password": "pass123456", "phone": "13800005678",
        })
        data = json.loads(_register(api_client, review_code, {
            "username": "phone_b", "password": "pass123456", "phone": "13800005678",
        }).content)
        assert data["code"] == -10602

    def test_pending_username_conflict_with_existing_user(self, api_client, review_code, normal_user):
        data = json.loads(_register(api_client, review_code, {
            "username": normal_user.username, "password": "pass123456",
        }).content)
        assert data["code"] == -10602


class TestAdminReview:
    def test_list_pending_applications(self, api_client, staff_auth_headers, review_code):
        _register(api_client, review_code, {"username": "list_user", "password": "pass123456"})
        resp = api_client.get(
            "/api/v1/admin/registration-applications?status=pending",
            **staff_auth_headers,
        )
        data = json.loads(resp.content)
        assert data["code"] == 0
        assert data["data"]["total"] == 1
        item = data["data"]["items"][0]
        assert item["username"] == "list_user"
        assert item["status"] == "pending"
        assert item["invite_short_code"] == review_code.short_code
        assert data["data"]["pending_count"] == 1

    def test_list_requires_staff(self, api_client, normal_auth_headers, review_code):
        resp = api_client.get(
            "/api/v1/admin/registration-applications",
            **normal_auth_headers,
        )
        assert resp.status_code == 403

    def test_approve_creates_user(self, api_client, staff_auth_headers, review_code, tenant_default):
        _register(api_client, review_code, {
            "username": "approved_user", "password": "pass123456",
            "phone": "13800002222", "nickname": "通过用户",
        })
        application = RegistrationApplication.objects.get(username="approved_user")
        resp = api_client.patch(
            f"/api/v1/admin/registration-applications/{application.id}",
            {"status": "approved"},
            content_type="application/json",
            **staff_auth_headers,
        )
        data = json.loads(resp.content)
        assert data["code"] == 0

        user = User.objects.get(tenant=tenant_default, username="approved_user")
        assert user.check_password("pass123456")
        assert user.user_type == "external"
        assert user.phone == "13800002222"
        assert user.nickname == "通过用户"

        application.refresh_from_db()
        assert application.status == "approved"
        assert application.created_user_id == user.id
        assert application.reviewed_by == "staff_user"
        assert application.reviewed_at is not None

    def test_approve_puts_user_into_auto_groups(self, api_client, staff_auth_headers, tenant_default):
        """审核通过建号后，按邀请码配置自动加入所选用户组（可多个）。"""
        from apps.users.models import UserGroup, UserGroupMember

        group_a = UserGroup.objects.create(tenant=tenant_default, name="研发一组", code="dev_a")
        group_b = UserGroup.objects.create(tenant=tenant_default, name="研发二组", code="dev_b")
        code = InviteCode.objects.create(
            tenant=tenant_default,
            code="h" * 32,
            short_code="h1a2b3c4",
            user_type="external",
            max_uses=10,
            requires_review=True,
            auto_group_ids=[group_a.id, group_b.id],
        )
        _register(api_client, code, {"username": "group_user", "password": "pass123456"})
        application = RegistrationApplication.objects.get(username="group_user")
        resp = api_client.patch(
            f"/api/v1/admin/registration-applications/{application.id}",
            {"status": "approved"},
            content_type="application/json",
            **staff_auth_headers,
        )
        assert json.loads(resp.content)["code"] == 0

        user = User.objects.get(tenant=tenant_default, username="group_user")
        member_group_ids = set(
            UserGroupMember.objects.filter(user=user).values_list("group_id", flat=True)
        )
        assert member_group_ids == {group_a.id, group_b.id}

    def test_approve_applies_profile_fields(self, api_client, staff_auth_headers, tenant_default):
        code = InviteCode.objects.create(
            tenant=tenant_default,
            code="g" * 32,
            short_code="g1g2g3g4",
            user_type="external",
            requires_review=True,
            fields=[{"key": "phone", "required": False}, {"key": "real_name", "required": False}],
        )
        _register(api_client, code, {
            "username": "profile_user", "password": "pass123456",
            "phone": "13800003333", "real_name": "张三",
        })
        application = RegistrationApplication.objects.get(username="profile_user")
        resp = api_client.patch(
            f"/api/v1/admin/registration-applications/{application.id}",
            {"status": "approved"},
            content_type="application/json",
            **staff_auth_headers,
        )
        assert json.loads(resp.content)["code"] == 0
        user = User.objects.get(username="profile_user")
        assert user.phone == "13800003333"
        profile = UserProfile.objects.get(user=user)
        assert profile.real_name == "张三"

    def test_approve_username_conflict(self, api_client, staff_auth_headers, review_code, tenant_default):
        _register(api_client, review_code, {"username": "race_user", "password": "pass123456"})
        application = RegistrationApplication.objects.get(username="race_user")
        # 提交后同名账号被直接创建（例如另一邀请码注册）
        User.objects.create(tenant=tenant_default, username="race_user", user_type="external")
        resp = api_client.patch(
            f"/api/v1/admin/registration-applications/{application.id}",
            {"status": "approved"},
            content_type="application/json",
            **staff_auth_headers,
        )
        data = json.loads(resp.content)
        assert data["code"] == -10602
        application.refresh_from_db()
        assert application.status == "pending"

    def test_reject_application(self, api_client, staff_auth_headers, review_code, tenant_default):
        _register(api_client, review_code, {"username": "reject_user", "password": "pass123456"})
        application = RegistrationApplication.objects.get(username="reject_user")
        resp = api_client.patch(
            f"/api/v1/admin/registration-applications/{application.id}",
            {"status": "rejected", "review_note": "信息不完整"},
            content_type="application/json",
            **staff_auth_headers,
        )
        assert json.loads(resp.content)["code"] == 0
        application.refresh_from_db()
        assert application.status == "rejected"
        assert application.review_note == "信息不完整"
        assert not User.objects.filter(tenant=tenant_default, username="reject_user").exists()

    def test_review_twice_rejected(self, api_client, staff_auth_headers, review_code):
        _register(api_client, review_code, {"username": "twice_user", "password": "pass123456"})
        application = RegistrationApplication.objects.get(username="twice_user")
        api_client.patch(
            f"/api/v1/admin/registration-applications/{application.id}",
            {"status": "rejected"},
            content_type="application/json",
            **staff_auth_headers,
        )
        resp = api_client.patch(
            f"/api/v1/admin/registration-applications/{application.id}",
            {"status": "approved"},
            content_type="application/json",
            **staff_auth_headers,
        )
        assert json.loads(resp.content)["code"] == -10602
