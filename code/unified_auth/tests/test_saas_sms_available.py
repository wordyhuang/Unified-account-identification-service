from django.test import override_settings

from apps.saas import services as saas_services
from services import sms_service

SMS_ENV_KEYS = (
    "SMS_PROVIDER",
    "SMS_ACCESS_KEY_ID",
    "SMS_ACCESS_KEY_SECRET",
    "SMS_SIGN_NAME",
    "SMS_TEMPLATE_CODE",
)


def _clear_sms_env(monkeypatch):
    for key in SMS_ENV_KEYS:
        monkeypatch.delenv(key, raising=False)


def _set_aliyun_env(monkeypatch):
    monkeypatch.setenv("SMS_PROVIDER", "aliyun")
    monkeypatch.setenv("SMS_ACCESS_KEY_ID", "ak")
    monkeypatch.setenv("SMS_ACCESS_KEY_SECRET", "sk")
    monkeypatch.setenv("SMS_SIGN_NAME", "UAIS")
    monkeypatch.setenv("SMS_TEMPLATE_CODE", "SMS_001")


class TestPlatformSmsConfigured:
    def test_missing_all_is_false(self, monkeypatch):
        _clear_sms_env(monkeypatch)
        assert sms_service.is_platform_sms_configured() is False

    def test_mock_provider_is_false(self, monkeypatch):
        _set_aliyun_env(monkeypatch)
        monkeypatch.setenv("SMS_PROVIDER", "mock")
        assert sms_service.is_platform_sms_configured() is False

    def test_aliyun_missing_one_credential_is_false(self, monkeypatch):
        for missing in SMS_ENV_KEYS[1:]:
            _set_aliyun_env(monkeypatch)
            monkeypatch.delenv(missing, raising=False)
            assert sms_service.is_platform_sms_configured() is False

    def test_aliyun_complete_is_true(self, monkeypatch):
        _set_aliyun_env(monkeypatch)
        assert sms_service.is_platform_sms_configured() is True


EMAIL_READY = dict(
    SAAS_SIGNUP_ENABLED=True,
    SAAS_SIGNUP_CHANNELS=["email", "sms"],
    EMAIL_HOST="smtp.test.com",
    EMAIL_PORT=587,
    EMAIL_HOST_USER="noreply@test.com",
)


class TestSignupConfigDependsOnSmsAvailability:
    def test_channels_include_sms_when_aliyun_ready(self, monkeypatch):
        _set_aliyun_env(monkeypatch)
        with override_settings(**EMAIL_READY):
            config = saas_services.get_signup_config()
        assert config["channels"] == ["email", "sms"]
        assert config["phone_verification_required"] is True
        assert config["enabled"] is True

    def test_channels_email_only_when_sms_mock(self, monkeypatch):
        _clear_sms_env(monkeypatch)
        monkeypatch.setenv("SMS_PROVIDER", "mock")
        with override_settings(**EMAIL_READY):
            config = saas_services.get_signup_config()
        assert config["channels"] == ["email"]
        assert config["phone_verification_required"] is False
        assert config["enabled"] is True

    def test_sms_channel_disabled_by_env(self, monkeypatch):
        _set_aliyun_env(monkeypatch)
        with override_settings(**{**EMAIL_READY, "SAAS_SIGNUP_CHANNELS": ["email"]}):
            config = saas_services.get_signup_config()
        assert config["channels"] == ["email"]
        assert config["phone_verification_required"] is False
