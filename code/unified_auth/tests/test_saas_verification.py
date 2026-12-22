import re
from datetime import timedelta

import pytest
from django.test import override_settings
from django.utils import timezone

from apps.audit.models import AuditLog
from apps.saas import services as saas_services
from apps.saas.models import PlatformVerificationCode
from common.errors import BusinessError, ErrorCode
from services import email_service, sms_service

pytestmark = pytest.mark.django_db

BASE_SETTINGS = dict(
    SAAS_SIGNUP_ENABLED=True,
    SAAS_SIGNUP_CHANNELS=["email", "sms"],
    EMAIL_HOST="smtp.test.com",
    EMAIL_PORT=587,
    EMAIL_HOST_USER="noreply@test.com",
    SAAS_SIGNUP_CODE_TTL_SECONDS=600,
    SAAS_SIGNUP_CODE_COOLDOWN_SECONDS=60,
    SAAS_SIGNUP_CODE_DAILY_LIMIT=10,
    SAAS_SIGNUP_CODE_IP_HOURLY_LIMIT=10,
    SAAS_SIGNUP_CODE_MAX_ATTEMPTS=5,
    SAAS_SIGNUP_DAILY_SMS_TOTAL=1000,
)


def _capture_email(monkeypatch):
    sent = []

    def fake_send_mail(subject, message, from_email, recipient_list, fail_silently=False):
        sent.append({"subject": subject, "message": message, "to": recipient_list})

    monkeypatch.setattr(email_service, "send_mail", fake_send_mail)

    def last_code():
        match = re.search(r"验证码为：(\d+)", sent[-1]["message"])
        return match.group(1) if match else None

    return sent, last_code


def _enable_aliyun(monkeypatch):
    monkeypatch.setenv("SMS_PROVIDER", "aliyun")
    monkeypatch.setenv("SMS_ACCESS_KEY_ID", "ak")
    monkeypatch.setenv("SMS_ACCESS_KEY_SECRET", "sk")
    monkeypatch.setenv("SMS_SIGN_NAME", "UAIS")
    monkeypatch.setenv("SMS_TEMPLATE_CODE", "SMS_001")


def _capture_sms(monkeypatch, result=(True, "发送成功")):
    sent = []

    def fake_send_sms(phone, code, tenant=None):
        sent.append({"phone": phone, "code": code, "tenant": tenant})
        return result

    monkeypatch.setattr(sms_service, "send_sms", fake_send_sms)
    return sent


class TestSendSignupCodeEmail:
    def test_send_email_success(self, monkeypatch):
        sent, code_of = _capture_email(monkeypatch)
        monkeypatch.setenv("SMS_PROVIDER", "mock")
        with override_settings(**BASE_SETTINGS):
            result = saas_services.send_signup_code(
                "email", " Owner@Example.com ", ip_address="10.0.0.1"
            )

        assert result == {"expires_in": 600, "cooldown": 60, "channel": "email"}
        code = code_of()
        assert code and len(code) == 6 and code.isdigit()
        assert sent[0]["to"] == ["owner@example.com"]

        record = PlatformVerificationCode.objects.get()
        assert record.target == "owner@example.com"
        assert record.channel == "email"
        assert record.purpose == "signup"
        assert record.code_hash != code
        assert code not in record.code_hash
        assert record.used_at is None
        assert record.attempts == 0
        assert record.ip_address == "10.0.0.1"

        log = AuditLog.objects.get(action="platform.signup.code_sent")
        assert log.detail["channel"] == "email"
        assert log.detail["target"] == "ow***@example.com"
        assert "owner@example.com" not in str(log.detail)

    def test_cooldown_rejects_within_60_seconds(self, monkeypatch):
        _capture_email(monkeypatch)
        monkeypatch.setenv("SMS_PROVIDER", "mock")
        with override_settings(**BASE_SETTINGS):
            saas_services.send_signup_code("email", "owner@example.com", ip_address="10.0.0.1")
            with pytest.raises(BusinessError) as exc:
                saas_services.send_signup_code("email", "owner@example.com", ip_address="10.0.0.1")
        assert exc.value.code == ErrorCode.RATE_LIMIT_EXCEEDED
        assert PlatformVerificationCode.objects.count() == 1

    def test_target_daily_limit(self, monkeypatch):
        _capture_email(monkeypatch)
        monkeypatch.setenv("SMS_PROVIDER", "mock")
        settings = {
            **BASE_SETTINGS,
            "SAAS_SIGNUP_CODE_COOLDOWN_SECONDS": 0,
            "SAAS_SIGNUP_CODE_DAILY_LIMIT": 2,
        }
        with override_settings(**settings):
            saas_services.send_signup_code("email", "owner@example.com", ip_address="10.0.0.1")
            saas_services.send_signup_code("email", "owner@example.com", ip_address="10.0.0.1")
            with pytest.raises(BusinessError) as exc:
                saas_services.send_signup_code("email", "owner@example.com", ip_address="10.0.0.1")
        assert exc.value.code == ErrorCode.RATE_LIMIT_EXCEEDED
        assert PlatformVerificationCode.objects.count() == 2

    def test_ip_hourly_limit_per_channel(self, monkeypatch):
        _capture_email(monkeypatch)
        monkeypatch.setenv("SMS_PROVIDER", "mock")
        settings = {
            **BASE_SETTINGS,
            "SAAS_SIGNUP_CODE_COOLDOWN_SECONDS": 0,
            "SAAS_SIGNUP_CODE_IP_HOURLY_LIMIT": 2,
        }
        with override_settings(**settings):
            saas_services.send_signup_code("email", "a@example.com", ip_address="10.0.0.9")
            saas_services.send_signup_code("email", "b@example.com", ip_address="10.0.0.9")
            with pytest.raises(BusinessError) as exc:
                saas_services.send_signup_code("email", "c@example.com", ip_address="10.0.0.9")
            assert exc.value.code == ErrorCode.RATE_LIMIT_EXCEEDED
            # 其它 IP 不受影响
            assert saas_services.send_signup_code(
                "email", "c@example.com", ip_address="10.0.0.10"
            )["channel"] == "email"

    def test_old_code_invalidated_by_new_send(self, monkeypatch):
        sent, code_of = _capture_email(monkeypatch)
        monkeypatch.setenv("SMS_PROVIDER", "mock")
        settings = {**BASE_SETTINGS, "SAAS_SIGNUP_CODE_COOLDOWN_SECONDS": 0}
        with override_settings(**settings):
            saas_services.send_signup_code("email", "owner@example.com")
            old_code = code_of()
            saas_services.send_signup_code("email", "owner@example.com")
            new_code = code_of()
            records = list(PlatformVerificationCode.objects.order_by("id"))
            assert records[0].used_at is not None
            assert records[1].used_at is None
            with pytest.raises(BusinessError) as exc:
                saas_services.verify_signup_code("email", "owner@example.com", old_code)
            assert exc.value.code == ErrorCode.SIGNUP_CODE_INVALID
            assert saas_services.verify_signup_code(
                "email", "owner@example.com", new_code
            ).id == records[1].id

    def test_email_send_failure_marks_code_used(self, monkeypatch):
        def boom(*args, **kwargs):
            raise RuntimeError("smtp down")

        monkeypatch.setattr(email_service, "send_mail", boom)
        monkeypatch.setenv("SMS_PROVIDER", "mock")
        with override_settings(**BASE_SETTINGS):
            with pytest.raises(BusinessError) as exc:
                saas_services.send_signup_code("email", "owner@example.com")
        assert exc.value.code == ErrorCode.SIGNUP_SEND_FAILED
        record = PlatformVerificationCode.objects.get()
        assert record.used_at is not None
        assert not AuditLog.objects.filter(action="platform.signup.code_sent").exists()


class TestSendSignupCodeSms:
    def test_sms_success(self, monkeypatch):
        _enable_aliyun(monkeypatch)
        sent = _capture_sms(monkeypatch)
        with override_settings(**BASE_SETTINGS):
            result = saas_services.send_signup_code(
                "sms", "+86 138-0013-8000", ip_address="10.0.0.2"
            )
        assert result["channel"] == "sms"
        assert len(sent) == 1
        assert sent[0]["phone"] == "13800138000"
        assert sent[0]["tenant"] is None
        code = sent[0]["code"]
        assert len(code) == 6 and code.isdigit()
        record = PlatformVerificationCode.objects.get()
        assert record.target == "13800138000"
        assert record.channel == "sms"
        assert record.code_hash != code
        log = AuditLog.objects.get(action="platform.signup.code_sent")
        assert log.detail["target"] == "138****8000"

    def test_sms_channel_unavailable_when_mock(self, monkeypatch):
        monkeypatch.setenv("SMS_PROVIDER", "mock")
        with override_settings(**BASE_SETTINGS):
            with pytest.raises(BusinessError) as exc:
                saas_services.send_signup_code("sms", "13800138000")
        assert exc.value.code == ErrorCode.SIGNUP_SEND_FAILED
        assert not PlatformVerificationCode.objects.exists()

    def test_sms_platform_daily_total_gate(self, monkeypatch):
        _enable_aliyun(monkeypatch)
        _capture_sms(monkeypatch)
        settings = {
            **BASE_SETTINGS,
            "SAAS_SIGNUP_CODE_COOLDOWN_SECONDS": 0,
            "SAAS_SIGNUP_DAILY_SMS_TOTAL": 1,
        }
        with override_settings(**settings):
            saas_services.send_signup_code("sms", "13800138000", ip_address="10.0.0.3")
            with pytest.raises(BusinessError) as exc:
                saas_services.send_signup_code("sms", "13900139000", ip_address="10.0.0.4")
        assert exc.value.code == ErrorCode.RATE_LIMIT_EXCEEDED
        assert PlatformVerificationCode.objects.filter(channel="sms").count() == 1

    def test_sms_send_failure_marks_code_used(self, monkeypatch):
        _enable_aliyun(monkeypatch)
        _capture_sms(monkeypatch, result=(False, "余额不足"))
        with override_settings(**BASE_SETTINGS):
            with pytest.raises(BusinessError) as exc:
                saas_services.send_signup_code("sms", "13800138000")
        assert exc.value.code == ErrorCode.SIGNUP_SEND_FAILED
        assert PlatformVerificationCode.objects.get().used_at is not None


class TestSendSignupCodeGuards:
    def test_signup_disabled(self, monkeypatch):
        monkeypatch.setenv("SMS_PROVIDER", "mock")
        with override_settings(**{**BASE_SETTINGS, "SAAS_SIGNUP_ENABLED": False}):
            with pytest.raises(BusinessError) as exc:
                saas_services.send_signup_code("email", "owner@example.com")
        assert exc.value.code == ErrorCode.SIGNUP_DISABLED

    def test_email_channel_unavailable_when_unconfigured(self, monkeypatch):
        monkeypatch.setenv("SMS_PROVIDER", "mock")
        with override_settings(**{**BASE_SETTINGS, "EMAIL_HOST": ""}):
            with pytest.raises(BusinessError) as exc:
                saas_services.send_signup_code("email", "owner@example.com")
        assert exc.value.code == ErrorCode.SIGNUP_SEND_FAILED

    @pytest.mark.parametrize(
        "channel,target",
        [
            ("email", "not-an-email"),
            ("email", ""),
            ("sms", "12345"),
            ("sms", "23800138000"),
            ("wechat", "13800138000"),
        ],
    )
    def test_invalid_channel_or_target(self, monkeypatch, channel, target):
        monkeypatch.setenv("SMS_PROVIDER", "mock")
        with override_settings(**BASE_SETTINGS):
            with pytest.raises(BusinessError) as exc:
                saas_services.send_signup_code(channel, target)
        assert exc.value.code == ErrorCode.PARAM_INVALID


class TestVerifySignupCode:
    def _send(self, monkeypatch, settings=None):
        sent, code_of = _capture_email(monkeypatch)
        monkeypatch.setenv("SMS_PROVIDER", "mock")
        with override_settings(**(settings or BASE_SETTINGS)):
            saas_services.send_signup_code("email", "owner@example.com")
        return code_of()

    def test_verify_success_without_consume(self, monkeypatch):
        code = self._send(monkeypatch)
        record = saas_services.verify_signup_code("email", "owner@example.com", code)
        record.refresh_from_db()
        assert record.used_at is None
        # 未消费可重复校验
        who = saas_services.verify_signup_code("email", "owner@example.com", code)
        assert who.id == record.id

    def test_verify_consume_marks_used_and_single_use(self, monkeypatch):
        code = self._send(monkeypatch)
        record = saas_services.verify_signup_code(
            "email", "owner@example.com", code, consume=True
        )
        record.refresh_from_db()
        assert record.used_at is not None
        with pytest.raises(BusinessError) as exc:
            saas_services.verify_signup_code("email", "owner@example.com", code, consume=True)
        assert exc.value.code == ErrorCode.SIGNUP_CODE_INVALID
        assert "已失效" in exc.value.message

    def test_no_record(self):
        with pytest.raises(BusinessError) as exc:
            saas_services.verify_signup_code("email", "none@example.com", "123456")
        assert exc.value.code == ErrorCode.SIGNUP_CODE_INVALID

    def test_empty_code(self):
        with pytest.raises(BusinessError) as exc:
            saas_services.verify_signup_code("email", "owner@example.com", "")
        assert exc.value.code == ErrorCode.PARAM_INVALID

    def test_expired_code(self, monkeypatch):
        code = self._send(monkeypatch)
        PlatformVerificationCode.objects.update(
            expires_at=timezone.now() - timedelta(seconds=1)
        )
        with pytest.raises(BusinessError) as exc:
            saas_services.verify_signup_code("email", "owner@example.com", code)
        assert exc.value.code == ErrorCode.SIGNUP_CODE_EXPIRED

    def test_wrong_code_increments_attempts_and_invalidates_after_max(self, monkeypatch):
        settings = {**BASE_SETTINGS, "SAAS_SIGNUP_CODE_MAX_ATTEMPTS": 3}
        code = self._send(monkeypatch, settings)
        for index in range(3):
            with override_settings(**settings):
                with pytest.raises(BusinessError) as exc:
                    saas_services.verify_signup_code("email", "owner@example.com", "000000")
            assert exc.value.code == ErrorCode.SIGNUP_CODE_INVALID
            record = PlatformVerificationCode.objects.get()
            assert record.attempts == index + 1
        record = PlatformVerificationCode.objects.get()
        assert record.used_at is not None
        with override_settings(**settings):
            with pytest.raises(BusinessError) as exc:
                saas_services.verify_signup_code("email", "owner@example.com", code)
        assert exc.value.code == ErrorCode.SIGNUP_CODE_INVALID

    def test_attempts_reached_max_without_used_at(self, monkeypatch):
        code = self._send(monkeypatch)
        PlatformVerificationCode.objects.update(attempts=5)
        with pytest.raises(BusinessError) as exc:
            saas_services.verify_signup_code("email", "owner@example.com", code)
        assert exc.value.code == ErrorCode.SIGNUP_CODE_INVALID
        assert PlatformVerificationCode.objects.get().used_at is not None

    def test_sms_message_label(self):
        with pytest.raises(BusinessError) as exc:
            saas_services.verify_signup_code("sms", "13800138000", "123456")
        assert exc.value.code == ErrorCode.SIGNUP_CODE_INVALID
        assert "短信" in exc.value.message
