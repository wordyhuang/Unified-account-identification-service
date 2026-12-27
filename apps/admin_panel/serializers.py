import csv
import io
from rest_framework import serializers
from apps.accounts.models import User, Tenant, Department
from apps.applications.models import Application
from apps.rbac.models import Role, ApiPermission, AppRoleBinding


class SuperAdminCreateTenantSerializer(serializers.Serializer):
    name = serializers.CharField(max_length=128)
    slug = serializers.SlugField(max_length=64)


class SuperAdminUpdateTenantSerializer(serializers.Serializer):
    name = serializers.CharField(max_length=128, required=False)
    slug = serializers.SlugField(max_length=64, required=False)
    status = serializers.BooleanField(required=False)


class AdminCreateUserSerializer(serializers.Serializer):
    username = serializers.CharField(max_length=64, required=False, allow_blank=True)
    password = serializers.CharField(max_length=256, min_length=8, required=False, allow_blank=True)
    user_type = serializers.ChoiceField(choices=["internal", "external"])
    nickname = serializers.CharField(max_length=128, required=False, allow_null=True)
    email = serializers.EmailField(max_length=128, required=False, allow_null=True)
    phone = serializers.CharField(max_length=20, required=False, allow_null=True)
    department = serializers.CharField(max_length=128, required=False, allow_null=True)
    dept_id = serializers.IntegerField(required=False, allow_null=True)
    is_staff = serializers.BooleanField(required=False, default=False)


class AdminUpdateUserSerializer(serializers.Serializer):
    nickname = serializers.CharField(max_length=128, required=False, allow_null=True)
    email = serializers.EmailField(max_length=128, required=False, allow_null=True)
    phone = serializers.CharField(max_length=20, required=False, allow_null=True)
    department = serializers.CharField(max_length=128, required=False, allow_null=True)
    dept_id = serializers.IntegerField(required=False, allow_null=True)
    user_type = serializers.ChoiceField(choices=["internal", "external"], required=False)
    is_staff = serializers.BooleanField(required=False, allow_null=True)


class AdminUserStatusSerializer(serializers.Serializer):
    status = serializers.ChoiceField(choices=[0, 1])


class AdminResetPasswordSerializer(serializers.Serializer):
    new_password = serializers.CharField(max_length=256, min_length=8)


class AdminCreateAppSerializer(serializers.Serializer):
    name = serializers.CharField(max_length=128)
    callback_urls = serializers.ListField(child=serializers.URLField(), required=False, allow_null=True)
    cors_origins = serializers.ListField(child=serializers.URLField(), required=False, allow_null=True)
    default_access_user_types = serializers.ListField(
        child=serializers.ChoiceField(choices=["internal", "external"]),
        required=False, allow_null=True,
    )
    registration_page_url = serializers.URLField(max_length=512, required=False, allow_blank=True, allow_null=True)
    registration_success_url = serializers.URLField(max_length=512, required=False, allow_blank=True, allow_null=True)
    webhook_url = serializers.URLField(max_length=512, required=False, allow_blank=True, allow_null=True)
    password_change_mode = serializers.ChoiceField(
        choices=["builtin", "custom"], required=False, default="builtin"
    )
    password_change_page_url = serializers.URLField(max_length=512, required=False, allow_blank=True, allow_null=True)


class AdminUpdateAppSerializer(serializers.Serializer):
    name = serializers.CharField(max_length=128, required=False)
    callback_urls = serializers.ListField(child=serializers.URLField(), required=False, allow_null=True)
    cors_origins = serializers.ListField(child=serializers.URLField(), required=False, allow_null=True)
    default_access_user_types = serializers.ListField(
        child=serializers.ChoiceField(choices=["internal", "external"]),
        required=False, allow_null=True,
    )
    registration_page_url = serializers.URLField(max_length=512, required=False, allow_blank=True, allow_null=True)
    registration_success_url = serializers.URLField(max_length=512, required=False, allow_blank=True, allow_null=True)
    webhook_url = serializers.URLField(max_length=512, required=False, allow_blank=True, allow_null=True)
    password_change_mode = serializers.ChoiceField(choices=["builtin", "custom"], required=False)
    password_change_page_url = serializers.URLField(max_length=512, required=False, allow_blank=True, allow_null=True)
    role_ids = serializers.ListField(child=serializers.IntegerField(), required=False, allow_null=True)
    wechat_mp_app_id = serializers.CharField(max_length=64, required=False, allow_null=True, allow_blank=True)
    wechat_mp_app_secret = serializers.CharField(max_length=512, required=False, allow_null=True, allow_blank=True)
    wechat_web_app_id = serializers.CharField(max_length=64, required=False, allow_null=True, allow_blank=True)
    wechat_web_app_secret = serializers.CharField(max_length=512, required=False, allow_null=True, allow_blank=True)
    wechat_work_corpid = serializers.CharField(max_length=64, required=False, allow_null=True, allow_blank=True)
    wechat_work_agentid = serializers.CharField(max_length=64, required=False, allow_null=True, allow_blank=True)
    wechat_work_secret = serializers.CharField(max_length=512, required=False, allow_null=True, allow_blank=True)
    wechat_work_login_redirect_uri = serializers.URLField(max_length=512, required=False, allow_blank=True, allow_null=True)
    wechat_work_bind_redirect_uri = serializers.URLField(max_length=512, required=False, allow_blank=True, allow_null=True)
    wechat_work_login_enabled = serializers.BooleanField(required=False)
    wechat_work_force_bind = serializers.BooleanField(required=False)
    unpersisted_user_policy = serializers.ChoiceField(
        choices=("auto_create", "pass_without_persist"),
        required=False, allow_null=False, allow_blank=False,
    )
    wechat_work_auto_group_ids = serializers.ListField(
        child=serializers.IntegerField(), required=False, allow_null=True,
    )


class AdminTenantSmsConfigSerializer(serializers.Serializer):
    sms_provider = serializers.ChoiceField(
        choices=["", "mock", "aliyun"], required=False, allow_null=True, default=""
    )
    sms_access_key_id = serializers.CharField(max_length=256, required=False, allow_null=True, allow_blank=True)
    sms_access_key_secret = serializers.CharField(max_length=512, required=False, allow_null=True, allow_blank=True)
    sms_sign_name = serializers.CharField(max_length=64, required=False, allow_null=True, allow_blank=True)
    sms_template_code = serializers.CharField(max_length=64, required=False, allow_null=True, allow_blank=True)


class AdminAppStatusSerializer(serializers.Serializer):
    status = serializers.ChoiceField(choices=[True, False])


class AdminCreateRoleSerializer(serializers.Serializer):
    name = serializers.CharField(max_length=64)
    code = serializers.CharField(max_length=64)
    permission_ids = serializers.ListField(child=serializers.IntegerField(), required=False, default=list)


class AdminUpdateRoleSerializer(serializers.Serializer):
    name = serializers.CharField(max_length=64, required=False)
    permission_ids = serializers.ListField(child=serializers.IntegerField(), required=False)


class AdminBatchUserStatusSerializer(serializers.Serializer):
    user_ids = serializers.ListField(child=serializers.IntegerField(), min_length=1)
    status = serializers.ChoiceField(choices=[0, 1])


class AdminBatchUserTypeSerializer(serializers.Serializer):
    user_ids = serializers.ListField(child=serializers.IntegerField(), min_length=1)
    user_type = serializers.ChoiceField(choices=["internal", "external"])


class AdminBatchUserDeleteSerializer(serializers.Serializer):
    user_ids = serializers.ListField(child=serializers.IntegerField(), min_length=1)


class AdminDepartmentSerializer(serializers.Serializer):
    name = serializers.CharField(max_length=128)
    code = serializers.CharField(max_length=64, required=False, allow_null=True, allow_blank=True)
    parent_id = serializers.IntegerField(required=False, allow_null=True)
    sort_order = serializers.IntegerField(required=False, default=0)


class AdminDepartmentUpdateSerializer(serializers.Serializer):
    name = serializers.CharField(max_length=128, required=False)
    code = serializers.CharField(max_length=64, required=False, allow_null=True, allow_blank=True)
    parent_id = serializers.IntegerField(required=False, allow_null=True)
    sort_order = serializers.IntegerField(required=False)


class AdminAppRoleSerializer(serializers.Serializer):
    role_ids = serializers.ListField(child=serializers.IntegerField(), min_length=0)


class AdminCopyRoleSerializer(serializers.Serializer):
    name = serializers.CharField(max_length=64)
    code = serializers.CharField(max_length=64)


class AdminUserImportSerializer(serializers.Serializer):
    csv_content = serializers.CharField()


class AdminImpersonateSerializer(serializers.Serializer):
    tenant_id = serializers.IntegerField()


class AdminUserGroupSerializer(serializers.Serializer):
    name = serializers.CharField(max_length=64)
    code = serializers.CharField(max_length=64, required=False, allow_blank=True)
    description = serializers.CharField(max_length=256, required=False, allow_blank=True)
    status = serializers.BooleanField(required=False, default=True)


class AdminUserGroupUpdateSerializer(serializers.Serializer):
    name = serializers.CharField(max_length=64, required=False)
    code = serializers.CharField(max_length=64, required=False, allow_blank=True)
    description = serializers.CharField(max_length=256, required=False, allow_blank=True)
    status = serializers.BooleanField(required=False)


class AdminUserGroupMembersSerializer(serializers.Serializer):
    user_ids = serializers.ListField(child=serializers.IntegerField(), allow_empty=True)


class AdminAppGroupsSerializer(serializers.Serializer):
    group_ids = serializers.ListField(child=serializers.IntegerField(), allow_empty=True)
