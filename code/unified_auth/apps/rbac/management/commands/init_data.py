import os
from django.core.management.base import BaseCommand
from apps.accounts.models import Tenant, User
from apps.rbac.models import ApiPermission, Role, RolePermission


PERMISSIONS = [
    {"code": "token:verify", "name": "验证Token", "description": "验证用户身份Token的有效性，用于开放API的Token认证", "method": "POST", "path": "/api/v1/open/token/verify", "category": "auth"},
    {"code": "user:read", "name": "读取用户列表", "description": "查询和获取用户的基本信息", "method": "GET", "path": "/api/v1/open/users", "category": "user"},
    {"code": "user:read_detail", "name": "读取用户详情", "description": "获取单个用户的详细信息", "method": "GET", "path": "/api/v1/open/users/:id", "category": "user"},
    {"code": "user:create", "name": "创建用户", "description": "在指定租户下创建新的用户账号", "method": "POST", "path": "/api/v1/open/users", "category": "user"},
    {"code": "user:update", "name": "修改用户", "description": "更新现有用户的信息，如昵称、邮箱、手机号等", "method": "PUT", "path": "/api/v1/open/users/:id", "category": "user"},
    {"code": "user:status", "name": "修改用户状态", "description": "启用或禁用用户账号", "method": "PATCH", "path": "/api/v1/open/users/:id/status", "category": "user"},
    {"code": "permission:check", "name": "校验权限", "description": "校验用户是否拥有指定的操作权限", "method": "POST", "path": "/api/v1/open/permissions/check", "category": "permission"},
    {"code": "user:profile:read", "name": "读取用户资料", "description": "通过用户Token读取用户的完整资料信息", "method": "GET", "path": "/api/v1/open/users/me/profile", "category": "user"},
    {"code": "user:profile:update", "name": "修改用户资料", "description": "通过用户Token更新用户的个人资料信息", "method": "PUT", "path": "/api/v1/open/users/me/profile", "category": "user"},
    {"code": "user:profile:read_app", "name": "读取用户资料(应用级)", "description": "应用按user_id读取指定用户的完整资料信息，无需用户Token", "method": "GET", "path": "/api/v1/open/users/:id/profile", "category": "user"},
    {"code": "user:profile:update_app", "name": "修改用户资料(应用级)", "description": "应用按user_id更新指定用户的个人资料信息，无需用户Token", "method": "PUT", "path": "/api/v1/open/users/:id/profile", "category": "user"},
    {"code": "department:read", "name": "读取部门列表", "description": "查询当前租户下的部门列表", "method": "GET", "path": "/api/v1/open/departments", "category": "department"},
    {"code": "department:read_detail", "name": "读取部门详情", "description": "获取单个部门的详细信息", "method": "GET", "path": "/api/v1/open/departments/:id", "category": "department"},
    {"code": "department:create", "name": "创建部门", "description": "在当前租户下创建新的部门", "method": "POST", "path": "/api/v1/open/departments", "category": "department"},
    {"code": "department:update", "name": "修改部门", "description": "更新部门名称、编码、上级部门与排序", "method": "PUT", "path": "/api/v1/open/departments/:id", "category": "department"},
    {"code": "department:delete", "name": "删除部门", "description": "删除部门（存在子部门时禁止删除）", "method": "DELETE", "path": "/api/v1/open/departments/:id", "category": "department"},
    {"code": "user_group:read_members", "name": "读取用户组成员", "description": "按用户组 ID 查询组内成员清单（关键字搜索、分页）", "method": "GET", "path": "/api/v1/open/user-groups/:id/members", "category": "user_group"},
    {"code": "wechat:access_token", "name": "获取微信AccessToken", "description": "获取微信小程序的接口调用凭证access_token，系统自动按AppID缓存", "method": "GET", "path": "/api/v1/open/wechat/access_token", "category": "wechat"},
    {"code": "wechat:phone", "name": "获取微信用户手机号", "description": "通过微信小程序临时code获取用户的真实手机号码", "method": "POST", "path": "/api/v1/open/wechat/phone", "category": "wechat"},
]


class Command(BaseCommand):
    help = "初始化系统预置数据"

    def handle(self, *args, **options):
        tenant, _ = Tenant.objects.get_or_create(
            slug="default",
            defaults={"name": "默认企业"},
        )
        self.stdout.write(f"Tenant: {tenant.name}")

        for perm in PERMISSIONS:
            obj, created = ApiPermission.objects.get_or_create(
                code=perm["code"],
                defaults=perm,
            )
            if not created:
                for k, v in perm.items():
                    setattr(obj, k, v)
                obj.save(update_fields=[k for k in perm.keys() if k != "code"])
        self.stdout.write(f"Created {len(PERMISSIONS)} permissions")

        admin_role, _ = Role.objects.get_or_create(
            tenant=tenant, code="admin",
            defaults={"name": "管理员"},
        )
        all_perms = ApiPermission.objects.all()
        for perm in all_perms:
            RolePermission.objects.get_or_create(
                role=admin_role, permission=perm
            )
        self.stdout.write(f"Admin role: {admin_role.name} with {all_perms.count()} permissions")

        if not User.objects.filter(username="admin", tenant__slug="platform").exists():
            User.objects.create_superuser(
                username="admin",
                password=os.getenv("ADMIN_INIT_PASSWORD", "admin123456"),
            )
            self.stdout.write("Created default admin: admin")
        else:
            self.stdout.write("Admin user already exists, skipped")

        self.stdout.write(self.style.SUCCESS("Init complete"))
