import importlib

import pytest
from django.conf import settings

import config.settings as settings_module


class TestSaasSettingDefaults:
    def test_signup_defaults(self):
        assert settings.SAAS_SIGNUP_ENABLED is False
        assert settings.SAAS_SIGNUP_CHANNELS == ["email", "sms"]
        assert settings.SAAS_SIGNUP_CODE_TTL_SECONDS == 600
        assert settings.SAAS_SIGNUP_CODE_COOLDOWN_SECONDS == 60
        assert settings.SAAS_SIGNUP_CODE_DAILY_LIMIT == 10
        assert settings.SAAS_SIGNUP_CODE_IP_HOURLY_LIMIT == 10
        assert settings.SAAS_SIGNUP_CODE_MAX_ATTEMPTS == 5
        assert settings.SAAS_SIGNUP_IP_DAILY_LIMIT == 3
        assert settings.SAAS_SIGNUP_DAILY_SMS_TOTAL == 1000
        assert settings.SAAS_SIGNUP_CAPTCHA_ENABLED is False
        assert settings.SAAS_RESERVED_SLUGS == [
            "platform", "default", "admin", "www", "api", "oauth",
            "superadmin", "system", "root", "support", "mail", "static", "media",
        ]

    def test_free_quota_defaults(self):
        assert settings.SAAS_FREE_MAX_APPS == 3
        assert settings.SAAS_FREE_MAX_USERS == 100
        assert settings.SAAS_FREE_DAILY_API_CALLS == 100000
        assert settings.SAAS_FREE_DAILY_SMS == 20

    def test_terms_defaults(self):
        assert settings.PLATFORM_TERMS_VERSION == "v1.0"
        assert settings.PLATFORM_TERMS_URL == "/terms"
        assert settings.PLATFORM_PRIVACY_URL == "/privacy"

    def test_email_settings_exposed(self):
        for name in (
            "EMAIL_HOST",
            "EMAIL_PORT",
            "EMAIL_HOST_USER",
            "EMAIL_HOST_PASSWORD",
            "EMAIL_USE_TLS",
            "EMAIL_FROM_NAME",
        ):
            assert hasattr(settings, name)


class TestSaasEnvOverride:
    def test_env_values_override_defaults(self, monkeypatch):
        monkeypatch.setenv("SAAS_SIGNUP_ENABLED", "True")
        monkeypatch.setenv("SAAS_FREE_MAX_APPS", "5")
        monkeypatch.setenv("SAAS_SIGNUP_CHANNELS", "email")
        monkeypatch.setenv("SAAS_RESERVED_SLUGS", "admin,root")
        monkeypatch.setenv("PLATFORM_TERMS_VERSION", "v2.0")
        try:
            importlib.reload(settings_module)
            assert settings_module.SAAS_SIGNUP_ENABLED is True
            assert settings_module.SAAS_FREE_MAX_APPS == 5
            assert settings_module.SAAS_SIGNUP_CHANNELS == ["email"]
            assert settings_module.SAAS_RESERVED_SLUGS == ["admin", "root"]
            assert settings_module.PLATFORM_TERMS_VERSION == "v2.0"
        finally:
            monkeypatch.undo()
            importlib.reload(settings_module)
