from rest_framework import serializers


class SignupCodeSerializer(serializers.Serializer):
    channel = serializers.CharField(max_length=16)
    target = serializers.CharField(max_length=128)
    captcha_token = serializers.CharField(
        required=False, allow_blank=True, allow_null=True, max_length=256, default=""
    )


class SignupSerializer(serializers.Serializer):
    tenant_name = serializers.CharField(max_length=64)
    slug = serializers.CharField(max_length=32)
    username = serializers.CharField(max_length=32)
    email = serializers.CharField(max_length=128)
    email_code = serializers.CharField(max_length=12)
    phone = serializers.CharField(max_length=20)
    phone_code = serializers.CharField(
        required=False, allow_blank=True, allow_null=True, max_length=12, default=""
    )
    password = serializers.CharField(max_length=128, trim_whitespace=False)
    agreed_terms = serializers.BooleanField(required=False, default=False)
