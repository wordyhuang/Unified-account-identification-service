import pytest
from django.test import override_settings

from common.errors import BusinessError, ErrorCode
from services import email_service


class TestEmailConfigured:
    def test_not_configured_without_host(self):
        with override_settings(EMAIL_HOST="", EMAIL_PORT=25, EMAIL_HOST_USER=""):
            assert email_service.is_email_configured() is False

    def test_not_configured_without_user(self):
        with override_settings(EMAIL_HOST="smtp.test.com", EMAIL_PORT=587, EMAIL_HOST_USER=""):
            assert email_service.is_email_configured() is False

    def test_configured_with_host_port_user(self):
        with override_settings(
            EMAIL_HOST="smtp.test.com", EMAIL_PORT=587, EMAIL_HOST_USER="noreply@test.com"
        ):
            assert email_service.is_email_configured() is True


class TestSendVerificationEmail:
    def test_send_success_uses_expected_params(self, monkeypatch):
        sent = []

        def fake_send_mail(subject, message, from_email, recipient_list, fail_silently=False):
            sent.append({
                "subject": subject,
                "message": message,
                "from_email": from_email,
                "recipient_list": recipient_list,
                "fail_silently": fail_silently,
            })

        monkeypatch.setattr(email_service, "send_mail", fake_send_mail)
        with override_settings(
            EMAIL_HOST="smtp.test.com",
            EMAIL_PORT=587,
            EMAIL_HOST_USER="noreply@test.com",
            EMAIL_FROM_NAME="统一账号识别服务",
            SAAS_SIGNUP_CODE_TTL_SECONDS=600,
        ):
            email_service.send_verification_email("owner@example.com", "123456")

        assert len(sent) == 1
        item = sent[0]
        assert "统一账号识别服务" in item["subject"]
        assert "注册验证码" in item["subject"]
        assert "123456" in item["message"]
        assert "10 分钟" in item["message"]
        assert "统一账号识别服务" in item["from_email"]
        assert "noreply@test.com" in item["from_email"]
        assert item["recipient_list"] == ["owner@example.com"]
        assert item["fail_silently"] is False

    def test_not_configured_raises_send_failed(self, monkeypatch):
        called = []
        monkeypatch.setattr(email_service, "send_mail", lambda *a, **k: called.append(a))
        with override_settings(EMAIL_HOST="", EMAIL_PORT=25, EMAIL_HOST_USER=""):
            with pytest.raises(BusinessError) as exc:
                email_service.send_verification_email("owner@example.com", "123456")
        assert exc.value.code == ErrorCode.SIGNUP_SEND_FAILED
        assert called == []

    def test_send_exception_maps_to_send_failed_without_leaking(self, monkeypatch):
        def boom(*args, **kwargs):
            raise RuntimeError("SMTP internal secret detail 550")

        monkeypatch.setattr(email_service, "send_mail", boom)
        with override_settings(
            EMAIL_HOST="smtp.test.com", EMAIL_PORT=587, EMAIL_HOST_USER="noreply@test.com"
        ):
            with pytest.raises(BusinessError) as exc:
                email_service.send_verification_email("owner@example.com", "123456")
        assert exc.value.code == ErrorCode.SIGNUP_SEND_FAILED
        assert "SMTP internal secret detail" not in exc.value.message
