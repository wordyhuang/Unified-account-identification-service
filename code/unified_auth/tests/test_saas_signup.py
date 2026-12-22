import re
from datetime import timedelta

import pytest
from django.db import IntegrityError
from django.utils import timezone

from apps.accounts.models import Tenant, User
from apps.audit.models import AuditLog
from apps.rbac.models import Role, RolePermission, UserRole
from apps.saas import services as saas_services
from apps.saas.models import PlatformVerificationCode
from common.errors import BusinessError, ErrorCode
from common.utils import decode_access_token
from services import email_service, sms_service

pytestmark = pytest.mark.django_db

EMAIL = "owner@xinghe.test"
PHONE = "13800138000"


def _signup_data(**overrides):
    data = {
        "tenant_name": "星河科技",
        "slug": "xinghe-tech",
        "username": "xinghe_admin",
        "email": EMAIL,
        "email_code": "",
        "phone": PHONE,
        "phone_code": "",
        "password": "Passw0rd!",
        "agreed_terms": True,
    }
    data.update(overrides)
    return data


def _install_email_capture(monkeypatch):
    state = {"code": None, "sent": []}

    def fake_send_mail(subject, message, from_email, recipient_list, fail_silently=False):
        state["code"] = re.search(r"验证码为：(\d+)", message).group(1)
        state["sent"].append(recipient_list)

    monkeypatch.setattr(email_service, "send_mail", fake_send_mail)
    return state


def _install_sms_capture(monkeypatch):
    state = {"code": None, "phones": []}

    def fake_send_sms(phone, code, tenant=None):
        state["code"] = code
        state["phones"].append(phone)
        return True, "发送成功"

    monkeypatch.setattr(sms_service, "send_sms", fake_send_sms)
    return state


def _enable_aliyun(monkeypatch):
    monkeypatch.setenv("SMS_PROVIDER", "aliyun")
    monkeypatch.setenv("SMS_ACCESS_KEY_ID", "ak")
    monkeypatch.setenv("SMS_ACCESS_KEY_SECRET", "sk")
    monkeypatch.setenv("SMS_SIGN_NAME", "UAIS")
    monkeypatch.setenv("SMS_TEMPLATE_CODE", "SMS_001")


@pytest.fixture
def saas_settings(settings, monkeypatch):
    monkeypatch.setenv("SMS_PROVIDER", "mock")
    settings.SAAS_SIGNUP_ENABLED = True
    settings.SAAS_SIGNUP_CHANNELS = ["email", "sms"]
    settings.EMAIL_HOST = "smtp.test.com"
    settings.EMAIL_PORT = 587
    settings.EMAIL_HOST_USER = "noreply@test.com"
    settings.SAAS_SIGNUP_CODE_COOLDOWN_SECONDS = 0
    settings.SAAS_SIGNUP_CODE_DAILY_LIMIT = 10
    settings.SAAS_SIGNUP_CODE_IP_HOURLY_LIMIT = 10
    settings.SAAS_SIGNUP_CODE_MAX_ATTEMPTS = 5
    settings.SAAS_SIGNUP_IP_DAILY_LIMIT = 3
    settings.PLATFORM_TERMS_VERSION = "v1.0"
    return settings


def _issue_email_code(monkeypatch, email=EMAIL):
    state = _install_email_capture(monkeypatch)
    saas_services.send_signup_code("email", email, ip_address="10.0.0.1")
    return state["code"]


class TestRegisterTenantDegradedSuccess:
    def test_signup_success_without_sms(self, saas_settings, monkeypatch, permissions):
        email_code = _issue_email_code(monkeypatch)

        def sms_must_not_be_called(*args, **kwargs):
            raise AssertionError("降级态不应发送短信")

        monkeypatch.setattr(sms_service, "send_sms", sms_must_not_be_called)

        result = saas_services.register_tenant(
            _signup_data(email_code=email_code),
            ip_address="10.0.0.1",
            user_agent="pytest-agent",
        )

        tenant = Tenant.objects.get(slug="xinghe-tech")
        assert tenant.name == "星河科技"
        assert tenant.status is True
        assert tenant.source == "self_service"
        assert tenant.contact_email == EMAIL
        assert tenant.contact_phone == PHONE
        assert tenant.terms_version == "v1.0"
        assert tenant.terms_accepted_at is not None
        assert tenant.registered_ip == "10.0.0.1"

        user = User.objects.get(tenant=tenant, username="xinghe_admin")
        assert user.is_staff is True
        assert user.is_superuser is False
        assert user.user_type == "internal"
        assert user.status == 1
        assert user.email == EMAIL
        assert user.phone == PHONE
        assert user.check_password("Passw0rd!")
        assert user.password != "Passw0rd!"
        assert user.last_login_at is not None

        role = Role.objects.get(tenant=tenant, code="admin")
        assert role.name == "管理员"
        assert set(role.permissions.values_list("id", flat=True)) == set(
            p.id for p in permissions
        )
        assert UserRole.objects.filter(user=user, role=role).exists()

        code_record = PlatformVerificationCode.objects.get(
            target=EMAIL, channel="email", purpose="signup"
        )
        assert code_record.used_at is not None

        assert AuditLog.objects.filter(
            tenant=tenant, action="platform.signup.create", actor_id=user.id
        ).exists()
        assert AuditLog.objects.filter(
            tenant=tenant, action="admin.login", actor_id=user.id
        ).exists()

        assert result["tenant"]["id"] == tenant.id
        assert result["tenant"]["slug"] == "xinghe-tech"
        assert result["admin"] == {"user_id": user.id, "username": "xinghe_admin"}
        assert result["is_staff"] is True
        assert result["is_superuser"] is False

        payload = decode_access_token(result["access_token"])
        assert payload["user_id"] == user.id
        assert payload["tenant_id"] == tenant.id
        assert payload["user_type"] == "internal"
        assert payload["provider"] == "password"
        assert payload["login_mode"] == "admin"
        assert payload["sid"]
        assert payload["token_type"] == "access"
        refresh_payload = decode_access_token(result["refresh_token"])
        assert refresh_payload["token_type"] == "refresh"
        assert refresh_payload["sid"] == payload["sid"]

    def test_normalizes_email_and_phone(self, saas_settings, monkeypatch, permissions):
        body_email = "Owner.Case@Xinghe.Test"
        email_code = _issue_email_code(monkeypatch, body_email)
        result = saas_services.register_tenant(
            _signup_data(
                email=" " + body_email + " ",
                email_code=email_code,
                phone="+86 138-0013-8000",
                tenant_name="星河科技",
            ),
            ip_address="10.0.0.1",
        )
        tenant = Tenant.objects.get(id=result["tenant"]["id"])
        assert tenant.contact_email == "owner.case@xinghe.test"
        assert tenant.contact_phone == "13800138000"

    def test_phone_duplicate_not_blocked_in_degraded_mode(
        self, saas_settings, monkeypatch, permissions
    ):
        Tenant.objects.create(
            name="既有自助租户",
            slug="existing-co",
            source="self_service",
            contact_phone=PHONE,
            contact_email="other@xinghe.test",
        )
        email_code = _issue_email_code(monkeypatch)
        result = saas_services.register_tenant(
            _signup_data(email_code=email_code), ip_address="10.0.0.1"
        )
        assert result["tenant"]["slug"] == "xinghe-tech"

    def test_username_same_as_non_staff_user_allowed(
        self, saas_settings, monkeypatch, permissions, normal_user
    ):
        email_code = _issue_email_code(monkeypatch)
        result = saas_services.register_tenant(
            _signup_data(email_code=email_code, username="normal_user"),
            ip_address="10.0.0.1",
        )
        user = User.objects.get(id=result["admin"]["user_id"])
        assert user.tenant.slug == "xinghe-tech"

    def test_manual_tenant_same_email_not_blocking(
        self, saas_settings, monkeypatch, permissions
    ):
        Tenant.objects.create(
            name="手工租户", slug="manual-co", source="manual", contact_email=EMAIL
        )
        email_code = _issue_email_code(monkeypatch)
        result = saas_services.register_tenant(
            _signup_data(email_code=email_code), ip_address="10.0.0.1"
        )
        assert result["tenant"]["slug"] == "xinghe-tech"


class TestRegisterTenantDualVerification:
    def test_dual_confirm_success(self, saas_settings, monkeypatch, permissions):
        _enable_aliyun(monkeypatch)
        email_state = _install_email_capture(monkeypatch)
        sms_state = _install_sms_capture(monkeypatch)
        saas_services.send_signup_code("email", EMAIL, ip_address="10.0.0.1")
        saas_services.send_signup_code("sms", PHONE, ip_address="10.0.0.1")

        result = saas_services.register_tenant(
            _signup_data(email_code=email_state["code"], phone_code=sms_state["code"]),
            ip_address="10.0.0.1",
        )
        assert sms_state["phones"] == [PHONE]
        tenant = Tenant.objects.get(id=result["tenant"]["id"])
        assert tenant.contact_phone == PHONE
        assert PlatformVerificationCode.objects.filter(channel="sms", used_at__isnull=False).exists()

    def test_dual_requires_phone_code(self, saas_settings, monkeypatch, permissions):
        _enable_aliyun(monkeypatch)
        email_code = _issue_email_code(monkeypatch)
        with pytest.raises(BusinessError) as exc:
            saas_services.register_tenant(
                _signup_data(email_code=email_code, phone_code=""), ip_address="10.0.0.1"
            )
        assert exc.value.code == ErrorCode.PARAM_INVALID
        assert "手机验证码" in exc.value.message

    def test_phone_duplicate_blocks_when_sms_available(
        self, saas_settings, monkeypatch, permissions
    ):
        _enable_aliyun(monkeypatch)
        Tenant.objects.create(
            name="既有自助租户",
            slug="existing-co",
            source="self_service",
            contact_phone=PHONE,
            contact_email="other@xinghe.test",
        )
        email_state = _install_email_capture(monkeypatch)
        sms_state = _install_sms_capture(monkeypatch)
        saas_services.send_signup_code("email", EMAIL, ip_address="10.0.0.1")
        saas_services.send_signup_code("sms", PHONE, ip_address="10.0.0.1")
        with pytest.raises(BusinessError) as exc:
            saas_services.register_tenant(
                _signup_data(email_code=email_state["code"], phone_code=sms_state["code"]),
                ip_address="10.0.0.1",
            )
        assert exc.value.code == ErrorCode.SIGNUP_TARGET_REGISTERED
        assert "手机号" in exc.value.message


class TestRegisterTenantValidationFailures:
    def test_signup_disabled(self, saas_settings, monkeypatch, permissions):
        saas_settings.SAAS_SIGNUP_ENABLED = False
        with pytest.raises(BusinessError) as exc:
            saas_services.register_tenant(_signup_data(), ip_address="10.0.0.1")
        assert exc.value.code == ErrorCode.SIGNUP_DISABLED

    def test_email_not_configured_means_disabled(self, saas_settings, permissions):
        saas_settings.EMAIL_HOST = ""
        with pytest.raises(BusinessError) as exc:
            saas_services.register_tenant(_signup_data(), ip_address="10.0.0.1")
        assert exc.value.code == ErrorCode.SIGNUP_DISABLED

    @pytest.mark.parametrize(
        "overrides",
        [
            {"tenant_name": ""},
            {"tenant_name": "A"},
            {"tenant_name": "A" * 65},
            {"tenant_name": "<script>alert(1)</script>"},
            {"slug": "ab"},
            {"slug": "-abc"},
            {"slug": "abc-"},
            {"slug": "Abc"},
            {"username": "ab"},
            {"username": "bad name"},
            {"email": "not-an-email"},
            {"email_code": ""},
            {"phone": ""},
            {"phone": "12345"},
            {"phone": "23800138000"},
            {"password": "short"},
            {"agreed_terms": False},
        ],
    )
    def test_field_validation_errors(self, saas_settings, monkeypatch, permissions, overrides):
        with pytest.raises(BusinessError) as exc:
            saas_services.register_tenant(_signup_data(**overrides), ip_address="10.0.0.1")
        assert exc.value.code == ErrorCode.PARAM_INVALID

    def test_reserved_slug_rejected(self, saas_settings, monkeypatch, permissions):
        email_code = _issue_email_code(monkeypatch)
        with pytest.raises(BusinessError) as exc:
            saas_services.register_tenant(
                _signup_data(slug="admin", email_code=email_code), ip_address="10.0.0.1"
            )
        assert exc.value.code == ErrorCode.SIGNUP_SLUG_UNAVAILABLE

    def test_occupied_slug_rejected(self, saas_settings, monkeypatch, permissions):
        Tenant.objects.create(name="占用", slug="taken-co")
        email_code = _issue_email_code(monkeypatch)
        with pytest.raises(BusinessError) as exc:
            saas_services.register_tenant(
                _signup_data(slug="taken-co", email_code=email_code), ip_address="10.0.0.1"
            )
        assert exc.value.code == ErrorCode.SIGNUP_SLUG_UNAVAILABLE

    def test_wrong_email_code(self, saas_settings, monkeypatch, permissions):
        _issue_email_code(monkeypatch)
        with pytest.raises(BusinessError) as exc:
            saas_services.register_tenant(
                _signup_data(email_code="000000"), ip_address="10.0.0.1"
            )
        assert exc.value.code == ErrorCode.SIGNUP_CODE_INVALID

    def test_expired_email_code(self, saas_settings, monkeypatch, permissions):
        email_code = _issue_email_code(monkeypatch)
        PlatformVerificationCode.objects.update(
            expires_at=timezone.now() - timedelta(seconds=1)
        )
        with pytest.raises(BusinessError) as exc:
            saas_services.register_tenant(
                _signup_data(email_code=email_code), ip_address="10.0.0.1"
            )
        assert exc.value.code == ErrorCode.SIGNUP_CODE_EXPIRED

    def test_username_occupied_by_other_tenant_staff(
        self, saas_settings, monkeypatch, permissions, staff_user
    ):
        email_code = _issue_email_code(monkeypatch)
        with pytest.raises(BusinessError) as exc:
            saas_services.register_tenant(
                _signup_data(email_code=email_code, username="staff_user"),
                ip_address="10.0.0.1",
            )
        assert exc.value.code == ErrorCode.SIGNUP_USERNAME_OCCUPIED

    def test_email_registered_by_self_service_tenant(
        self, saas_settings, monkeypatch, permissions
    ):
        Tenant.objects.create(
            name="既有自助租户",
            slug="existing-co",
            source="self_service",
            contact_email=EMAIL,
        )
        email_code = _issue_email_code(monkeypatch)
        with pytest.raises(BusinessError) as exc:
            saas_services.register_tenant(
                _signup_data(email_code=email_code), ip_address="10.0.0.1"
            )
        assert exc.value.code == ErrorCode.SIGNUP_TARGET_REGISTERED
        assert "邮箱" in exc.value.message

    def test_ip_daily_limit(self, saas_settings, monkeypatch, permissions):
        saas_settings.SAAS_SIGNUP_IP_DAILY_LIMIT = 1
        Tenant.objects.create(
            name="同IP既有租户",
            slug="same-ip-co",
            source="self_service",
            registered_ip="10.0.0.1",
            contact_email="other@xinghe.test",
            contact_phone="13900139000",
        )
        email_code = _issue_email_code(monkeypatch)
        with pytest.raises(BusinessError) as exc:
            saas_services.register_tenant(
                _signup_data(email_code=email_code), ip_address="10.0.0.1"
            )
        assert exc.value.code == ErrorCode.RATE_LIMIT_EXCEEDED


class TestRegisterTenantTransaction:
    def test_failure_inside_transaction_rolls_back_and_keeps_code(
        self, saas_settings, monkeypatch, permissions
    ):
        email_code = _issue_email_code(monkeypatch)

        def boom(*args, **kwargs):
            raise IntegrityError("unexpected constraint")

        monkeypatch.setattr(RolePermission.objects, "bulk_create", boom)
        with pytest.raises(BusinessError) as exc:
            saas_services.register_tenant(
                _signup_data(email_code=email_code), ip_address="10.0.0.1"
            )
        assert exc.value.code == ErrorCode.PARAM_INVALID
        assert not Tenant.objects.filter(slug="xinghe-tech").exists()
        assert not User.objects.filter(username="xinghe_admin").exists()
        assert not Role.objects.filter(code="admin").exists()
        record = PlatformVerificationCode.objects.get(target=EMAIL, channel="email")
        assert record.used_at is None

    def test_concurrent_slug_conflict_maps_to_slug_unavailable(
        self, saas_settings, monkeypatch, permissions
    ):
        email_code = _issue_email_code(monkeypatch)
        original_verify = saas_services.verify_signup_code

        def racing_verify(channel, target, code, consume=False, purpose="signup"):
            if consume and channel == "email":
                # 模拟并发注册在同事务内抢先写入相同 slug
                Tenant.objects.create(name="竞争租户", slug="xinghe-tech")
            return original_verify(channel, target, code, consume=consume, purpose=purpose)

        monkeypatch.setattr(saas_services, "verify_signup_code", racing_verify)
        with pytest.raises(BusinessError) as exc:
            saas_services.register_tenant(
                _signup_data(email_code=email_code), ip_address="10.0.0.1"
            )
        assert exc.value.code == ErrorCode.SIGNUP_SLUG_UNAVAILABLE
        assert not Tenant.objects.filter(slug="xinghe-tech").exists()
        record = PlatformVerificationCode.objects.get(target=EMAIL, channel="email")
        assert record.used_at is None


class TestCheckSlugAvailable:
    def test_available(self, tenant_default):
        result = saas_services.check_slug_available("brand-new")
        assert result == {"available": True, "reason": ""}

    def test_invalid_format(self):
        for slug in ("", "ab", "-abc", "abc-", "Abc", "a_b", "a" * 33):
            result = saas_services.check_slug_available(slug)
            assert result["available"] is False
            assert result["reason"]

    def test_reserved(self, tenant_default):
        result = saas_services.check_slug_available("admin")
        assert result["available"] is False
        assert "保留" in result["reason"]

    def test_occupied(self, tenant_default):
        Tenant.objects.create(name="占用", slug="taken-co")
        result = saas_services.check_slug_available("taken-co")
        assert result["available"] is False
        assert "占用" in result["reason"]
