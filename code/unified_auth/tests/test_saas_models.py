from datetime import timedelta

import pytest
from django.utils import timezone

from apps.accounts.models import Tenant
from apps.saas.models import PlatformVerificationCode


pytestmark = pytest.mark.django_db


class TestTenantSaasFields:
    def test_defaults_for_manual_tenant(self, tenant_default):
        tenant = Tenant.objects.get(pk=tenant_default.pk)
        assert tenant.source == "manual"
        assert tenant.contact_email is None
        assert tenant.contact_phone is None
        assert tenant.suspend_reason == ""
        assert tenant.terms_version == ""
        assert tenant.terms_accepted_at is None
        assert tenant.registered_ip == ""
        assert tenant.quota_overrides is None

    def test_self_service_tenant_fields(self):
        accepted_at = timezone.now()
        tenant = Tenant.objects.create(
            name="自助企业",
            slug="selfco",
            source="self_service",
            contact_email="owner@example.com",
            contact_phone="13800138000",
            terms_version="v1.0",
            terms_accepted_at=accepted_at,
            registered_ip="127.0.0.1",
            quota_overrides={"max_apps": 10},
        )
        tenant.refresh_from_db()
        assert tenant.source == "self_service"
        assert tenant.contact_email == "owner@example.com"
        assert tenant.contact_phone == "13800138000"
        assert tenant.terms_version == "v1.0"
        assert tenant.terms_accepted_at is not None
        assert tenant.registered_ip == "127.0.0.1"
        assert tenant.quota_overrides == {"max_apps": 10}


class TestPlatformVerificationCode:
    def test_create_and_defaults(self):
        code = PlatformVerificationCode.objects.create(
            target="user@example.com",
            channel="email",
            code_hash="hash-value",
            expires_at=timezone.now() + timedelta(seconds=600),
            ip_address="127.0.0.1",
        )
        assert code.purpose == "signup"
        assert code.attempts == 0
        assert code.used_at is None
        assert code.created_at is not None

    def test_latest_unused_query(self):
        expires_at = timezone.now() + timedelta(seconds=600)
        PlatformVerificationCode.objects.create(
            target="13800138000", channel="sms", code_hash="old",
            expires_at=expires_at, ip_address="127.0.0.1",
        )
        latest = PlatformVerificationCode.objects.create(
            target="13800138000", channel="sms", code_hash="new",
            expires_at=expires_at, ip_address="127.0.0.1",
        )
        PlatformVerificationCode.objects.create(
            target="13800138000", channel="sms", code_hash="used",
            expires_at=expires_at, used_at=timezone.now(), ip_address="127.0.0.1",
        )
        found = (
            PlatformVerificationCode.objects.filter(
                target="13800138000",
                channel="sms",
                purpose="signup",
                used_at__isnull=True,
            )
            .order_by("-created_at", "-id")
            .first()
        )
        assert found.pk == latest.pk
