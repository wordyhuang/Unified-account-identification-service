import json
import time
import hmac
import hashlib
import pytest

pytestmark = pytest.mark.django_db


class TestGatewayOpenApiToken:
    """TC-GW-001~005: 获取应用 Access Token (POST /api/v1/open/token)"""

    def test_get_app_token_success(self, api_client, app):
        """TC-GW-001: 获取应用Token — 成功"""
        resp = api_client.post(
            "/api/v1/open/token",
            {"app_key": app.app_key, "app_secret": app.app_secret},
            content_type="application/json",
        )
        data = json.loads(resp.content)
        assert data["code"] == 0
        assert "access_token" in data["data"]
        assert data["data"]["expires_in"] == 7200

    def test_get_app_token_invalid_app_key(self, api_client):
        """TC-GW-002: 获取应用Token — 无效AppKey"""
        resp = api_client.post(
            "/api/v1/open/token",
            {"app_key": "invalid_key", "app_secret": "any_secret"},
            content_type="application/json",
        )
        data = json.loads(resp.content)
        assert data["code"] == -10501
        assert "AppKey" in data["message"] and "无效" in data["message"]

    def test_get_app_token_invalid_secret(self, api_client, app):
        """TC-GW-003: 获取应用Token — 无效AppSecret"""
        resp = api_client.post(
            "/api/v1/open/token",
            {"app_key": app.app_key, "app_secret": "wrong_secret"},
            content_type="application/json",
        )
        data = json.loads(resp.content)
        assert data["code"] < 0

    def test_get_app_token_missing_fields(self, api_client):
        """TC-GW-004: 获取应用Token — 缺少参数"""
        resp = api_client.post(
            "/api/v1/open/token",
            {"app_key": "only_key"},
            content_type="application/json",
        )
        data = json.loads(resp.content)
        assert data["code"] < 0

    def test_get_app_token_disabled_app(self, api_client, disabled_app):
        """TC-GW-005: 获取应用Token — 应用已禁用"""
        resp = api_client.post(
            "/api/v1/open/token",
            {"app_key": disabled_app.app_key, "app_secret": disabled_app.app_secret},
            content_type="application/json",
        )
        data = json.loads(resp.content)
        assert data["code"] == -10501


class TestGatewayTokenVerify:
    """TC-GW-006~008: 验证用户Token (POST /api/v1/open/token/verify)"""

    def test_verify_token_success(self, api_client, app_with_all_perms, app_headers, staff_user):
        """TC-GW-006: 验证Token — 有效Token"""
        from common.utils import create_access_token

        token = create_access_token({
            "user_id": staff_user.id,
            "tenant_id": staff_user.tenant_id,
            "user_type": staff_user.user_type,
        })
        resp = api_client.post(
            "/api/v1/open/token/verify",
            {"token": token},
            content_type="application/json",
            **app_headers,
        )
        data = json.loads(resp.content)
        assert data["code"] == 0
        assert data["data"]["valid"] is True
        assert data["data"]["user_id"] == staff_user.id
        assert data["data"]["tenant_id"] == staff_user.tenant_id
        assert data["data"]["user_type"] == "internal"

    def test_verify_token_invalid(self, api_client, app_with_all_perms, app_headers):
        """TC-GW-007: 验证Token — 无效Token"""
        resp = api_client.post(
            "/api/v1/open/token/verify",
            {"token": "invalid.jwt.token"},
            content_type="application/json",
            **app_headers,
        )
        data = json.loads(resp.content)
        assert data["code"] == 0
        assert data["data"]["valid"] is False
        assert data["data"]["user_id"] is None

    def test_verify_token_no_permission(self, api_client, app, app_headers):
        """TC-GW-008: 验证Token — 应用无权限"""
        from common.utils import create_access_token

        token = create_access_token({"user_id": 1, "tenant_id": 1, "user_type": "internal"})
        resp = api_client.post(
            "/api/v1/open/token/verify",
            {"access_token": token},
            content_type="application/json",
            **app_headers,
        )
        assert resp.status_code == 403


class TestGatewayUsers:
    """TC-GW-009~020: 用户管理接口"""

    def test_list_users(self, api_client, app_with_all_perms, app_headers, staff_user):
        """TC-GW-009: 查询用户列表 — 成功"""
        resp = api_client.get("/api/v1/open/users", **app_headers)
        data = json.loads(resp.content)
        assert data["code"] == 0
        assert "users" in data["data"]
        assert "total" in data["data"]

    def test_list_users_with_filters(self, api_client, app_with_all_perms, app_headers, staff_user):
        """TC-GW-010: 查询用户列表 — 带筛选参数"""
        resp = api_client.get(
            "/api/v1/open/users?user_type=internal&status=1&keyword=staff",
            **app_headers,
        )
        data = json.loads(resp.content)
        assert data["code"] == 0

    def test_get_user_detail(self, api_client, app_with_all_perms, app_headers, staff_user):
        """TC-GW-011: 获取用户详情 — 成功"""
        resp = api_client.get(f"/api/v1/open/users/{staff_user.id}", **app_headers)
        data = json.loads(resp.content)
        assert data["code"] == 0
        assert data["data"]["username"] == "staff_user"
        assert "tags" in data["data"]
        assert isinstance(data["data"]["tags"], list)

    def test_get_user_detail_not_found(self, api_client, app_with_all_perms, app_headers):
        """TC-GW-012: 获取用户详情 — 用户不存在"""
        resp = api_client.get("/api/v1/open/users/99999", **app_headers)
        data = json.loads(resp.content)
        assert data["code"] < 0

    def test_create_user_success(self, api_client, app_with_all_perms, app_headers, tenant_default):
        """TC-GW-013: 创建用户 — 成功"""
        resp = api_client.post(
            "/api/v1/open/users",
            {
                "username": "gateway_new_user",
                "password": "pass123456",
                "user_type": "internal",
                "nickname": "网关测试用户",
            },
            content_type="application/json",
            **app_headers,
        )
        data = json.loads(resp.content)
        assert data["code"] == 0
        assert data["data"]["username"] == "gateway_new_user"
        assert data["data"]["user_type"] == "internal"
        assert "tags" in data["data"]

    def test_create_user_duplicate_username(self, api_client, app_with_all_perms, app_headers, staff_user):
        """TC-GW-014: 创建用户 — 用户名已存在"""
        resp = api_client.post(
            "/api/v1/open/users",
            {"username": "staff_user", "password": "pass1234", "user_type": "internal"},
            content_type="application/json",
            **app_headers,
        )
        data = json.loads(resp.content)
        assert data["code"] == -10602
        assert "已存在" in data["message"]

    def test_create_user_missing_fields(self, api_client, app_with_all_perms, app_headers):
        """TC-GW-015: 创建用户 — 缺少必填字段"""
        resp = api_client.post(
            "/api/v1/open/users",
            {"username": "incomplete"},
            content_type="application/json",
            **app_headers,
        )
        data = json.loads(resp.content)
        assert data["code"] < 0

    def test_update_user_success(self, api_client, app_with_all_perms, app_headers, staff_user):
        """TC-GW-016: 更新用户信息 — 成功"""
        resp = api_client.put(
            f"/api/v1/open/users/{staff_user.id}",
            {"nickname": "UpdatedNickname", "email": "updated@example.com"},
            content_type="application/json",
            **app_headers,
        )
        data = json.loads(resp.content)
        assert data["code"] == 0
        staff_user.refresh_from_db()
        assert staff_user.nickname == "UpdatedNickname"

    def test_update_user_phone_duplicate(self, api_client, app_with_all_perms, app_headers, tenant_default, staff_user):
        """TC-GW-017: 更新用户 — 手机号本租户重复"""
        from apps.accounts.models import User

        other_user = User.objects.create_user(
            tenant=tenant_default, username="other_user", password="test1234", phone="13900139000"
        )
        resp = api_client.put(
            f"/api/v1/open/users/{other_user.id + 1 if other_user.id == staff_user.id else staff_user.id}",
            {"phone": "13900139000"},
            content_type="application/json",
            **app_headers,
        )
        data = json.loads(resp.content)
        assert data["code"] == -10602
        assert "已被占用" in data["message"]

    def test_update_user_status(self, api_client, app_with_all_perms, app_headers, staff_user):
        """TC-GW-018: 更新用户状态 — 禁用"""
        resp = api_client.patch(
            f"/api/v1/open/users/{staff_user.id}/status",
            {"status": 0},
            content_type="application/json",
            **app_headers,
        )
        data = json.loads(resp.content)
        assert data["code"] == 0
        assert data["data"]["status"] == 0
        assert "user_uuid" in data["data"]

    def test_update_user_status_enable(self, api_client, app_with_all_perms, app_headers, disabled_user):
        """TC-GW-019: 更新用户状态 — 启用"""
        resp = api_client.patch(
            f"/api/v1/open/users/{disabled_user.id}/status",
            {"status": 1},
            content_type="application/json",
            **app_headers,
        )
        data = json.loads(resp.content)
        assert data["code"] == 0
        assert data["data"]["status"] == 1

    def test_update_user_status_invalid(self, api_client, app_with_all_perms, app_headers, staff_user):
        """TC-GW-020: 更新用户状态 — 无效状态值"""
        resp = api_client.patch(
            f"/api/v1/open/users/{staff_user.id}/status",
            {"status": 99},
            content_type="application/json",
            **app_headers,
        )
        data = json.loads(resp.content)
        assert data["code"] < 0


class TestGatewayDepartments:
    """TC-GW-061~072: 部门管理接口"""

    def test_list_departments(self, api_client, app_with_all_perms, app_headers, department):
        """TC-GW-061: 查询部门列表 — 成功"""
        resp = api_client.get("/api/v1/open/departments", **app_headers)
        data = json.loads(resp.content)
        assert data["code"] == 0
        assert data["data"]["total"] == 1
        assert data["data"]["departments"][0]["name"] == "研发部"

    def test_list_departments_no_permission(self, api_client, app, app_headers):
        """TC-GW-062: 查询部门列表 — 应用无权限"""
        resp = api_client.get("/api/v1/open/departments", **app_headers)
        assert resp.status_code == 403

    def test_create_department(self, api_client, app_with_all_perms, app_headers, department):
        """TC-GW-063: 创建部门 — 成功（指定上级部门）"""
        resp = api_client.post(
            "/api/v1/open/departments",
            {"name": "前端组", "code": "FE", "parent_id": department.id, "sort_order": 2},
            content_type="application/json",
            **app_headers,
        )
        data = json.loads(resp.content)
        assert resp.status_code == 201
        assert data["code"] == 0
        assert data["data"]["name"] == "前端组"
        assert data["data"]["parent_id"] == department.id

    def test_create_department_duplicate_name(self, api_client, app_with_all_perms, app_headers, department):
        """TC-GW-064: 创建部门 — 名称重复"""
        resp = api_client.post(
            "/api/v1/open/departments",
            {"name": "研发部"},
            content_type="application/json",
            **app_headers,
        )
        data = json.loads(resp.content)
        assert data["code"] == -10602
        assert "已存在" in data["message"]

    def test_create_department_parent_not_found(self, api_client, app_with_all_perms, app_headers):
        """TC-GW-065: 创建部门 — 上级部门不存在"""
        resp = api_client.post(
            "/api/v1/open/departments",
            {"name": "测试组", "parent_id": 99999},
            content_type="application/json",
            **app_headers,
        )
        data = json.loads(resp.content)
        assert data["code"] == -10602
        assert "上级部门不存在" in data["message"]

    def test_get_department_detail(self, api_client, app_with_all_perms, app_headers, department):
        """TC-GW-066: 查询部门详情 — 成功"""
        resp = api_client.get(f"/api/v1/open/departments/{department.id}", **app_headers)
        data = json.loads(resp.content)
        assert data["code"] == 0
        assert data["data"]["id"] == department.id

    def test_get_department_detail_not_found(self, api_client, app_with_all_perms, app_headers):
        """TC-GW-067: 查询部门详情 — 部门不存在"""
        resp = api_client.get("/api/v1/open/departments/99999", **app_headers)
        data = json.loads(resp.content)
        assert data["code"] == -10602
        assert resp.status_code == 404

    def test_update_department(self, api_client, app_with_all_perms, app_headers, department):
        """TC-GW-068: 修改部门 — 成功"""
        resp = api_client.put(
            f"/api/v1/open/departments/{department.id}",
            {"name": "技术部", "code": "TECH", "sort_order": 5},
            content_type="application/json",
            **app_headers,
        )
        data = json.loads(resp.content)
        assert data["code"] == 0
        assert data["data"]["name"] == "技术部"
        assert data["data"]["code"] == "TECH"
        assert data["data"]["sort_order"] == 5

    def test_update_department_parent_self(self, api_client, app_with_all_perms, app_headers, department):
        """TC-GW-069: 修改部门 — 上级部门为自身"""
        resp = api_client.put(
            f"/api/v1/open/departments/{department.id}",
            {"parent_id": department.id},
            content_type="application/json",
            **app_headers,
        )
        data = json.loads(resp.content)
        assert data["code"] == -10602
        assert "自身" in data["message"]

    def test_update_department_duplicate_name(self, api_client, app_with_all_perms, app_headers, department, tenant_default):
        """TC-GW-073: 修改部门 — 名称与同租户其它部门重复"""
        from apps.accounts.models import Department

        Department.objects.create(tenant=tenant_default, name="市场部")
        resp = api_client.put(
            f"/api/v1/open/departments/{department.id}",
            {"name": "市场部"},
            content_type="application/json",
            **app_headers,
        )
        data = json.loads(resp.content)
        assert data["code"] == -10602
        assert "已存在" in data["message"]

    def test_update_department_parent_cycle(self, api_client, app_with_all_perms, app_headers, department, tenant_default):
        """TC-GW-074: 修改部门 — 上级部门为自己的下级（成环）"""
        from apps.accounts.models import Department

        child = Department.objects.create(tenant=tenant_default, name="子部门", parent=department)
        resp = api_client.put(
            f"/api/v1/open/departments/{department.id}",
            {"parent_id": child.id},
            content_type="application/json",
            **app_headers,
        )
        data = json.loads(resp.content)
        assert data["code"] == -10602
        assert "下级" in data["message"]

    def test_delete_department(self, api_client, app_with_all_perms, app_headers, department):
        """TC-GW-070: 删除部门 — 成功"""
        resp = api_client.delete(f"/api/v1/open/departments/{department.id}", **app_headers)
        data = json.loads(resp.content)
        assert data["code"] == 0
        from apps.accounts.models import Department

        assert not Department.objects.filter(id=department.id).exists()

    def test_delete_department_with_children(self, api_client, app_with_all_perms, app_headers, department, tenant_default):
        """TC-GW-071: 删除部门 — 存在子部门"""
        from apps.accounts.models import Department

        Department.objects.create(tenant=tenant_default, name="子部门", parent=department)
        resp = api_client.delete(f"/api/v1/open/departments/{department.id}", **app_headers)
        data = json.loads(resp.content)
        assert data["code"] == -10602
        assert "子部门" in data["message"]

    def test_department_tenant_isolation(self, api_client, app_with_all_perms, app_headers, tenant_b):
        """TC-GW-072: 部门详情 — 跨租户不可见"""
        from apps.accounts.models import Department

        other = Department.objects.create(tenant=tenant_b, name="B企业部门")
        resp = api_client.get(f"/api/v1/open/departments/{other.id}", **app_headers)
        data = json.loads(resp.content)
        assert data["code"] == -10602
        assert resp.status_code == 404


class TestGatewayUserGroupMembers:
    """TC-GW-073~077: 用户组成员清单 (GET /api/v1/open/user-groups/<id>/members)"""

    @pytest.fixture
    def user_group(self, tenant_default, staff_user, normal_user):
        from apps.users.models import UserGroup, UserGroupMember

        group = UserGroup.objects.create(tenant=tenant_default, name="测试组", code="test_group")
        UserGroupMember.objects.create(group=group, user=staff_user)
        UserGroupMember.objects.create(group=group, user=normal_user)
        return group

    def test_list_group_members(self, api_client, app_with_all_perms, app_headers, user_group, staff_user, normal_user):
        """TC-GW-073: 查询组成员 — 成功"""
        resp = api_client.get(
            f"/api/v1/open/user-groups/{user_group.id}/members", **app_headers
        )
        data = json.loads(resp.content)
        assert data["code"] == 0
        assert data["data"]["group_id"] == user_group.id
        assert data["data"]["group_name"] == "测试组"
        assert data["data"]["total"] == 2
        assert {i["username"] for i in data["data"]["items"]} == {
            staff_user.username, normal_user.username
        }

    def test_list_group_members_keyword(self, api_client, app_with_all_perms, app_headers, user_group):
        """TC-GW-074: 查询组成员 — 关键字过滤"""
        resp = api_client.get(
            f"/api/v1/open/user-groups/{user_group.id}/members?keyword=staff",
            **app_headers,
        )
        data = json.loads(resp.content)
        assert data["code"] == 0
        assert data["data"]["total"] == 1

    def test_list_group_members_no_permission(self, api_client, app, app_headers, user_group):
        """TC-GW-075: 查询组成员 — 应用无权限"""
        resp = api_client.get(
            f"/api/v1/open/user-groups/{user_group.id}/members", **app_headers
        )
        assert resp.status_code == 403
        assert json.loads(resp.content)["code"] == -10202

    def test_list_group_members_not_found(self, api_client, app_with_all_perms, app_headers, tenant_b):
        """TC-GW-076: 查询组成员 — 跨租户组不可见"""
        from apps.users.models import UserGroup

        other = UserGroup.objects.create(tenant=tenant_b, name="B企业组")
        resp = api_client.get(
            f"/api/v1/open/user-groups/{other.id}/members", **app_headers
        )
        data = json.loads(resp.content)
        assert resp.status_code == 404
        assert data["code"] == -10602

    def test_list_group_members_bad_page(self, api_client, app_with_all_perms, app_headers, user_group):
        """TC-GW-077: 查询组成员 — 分页参数非法"""
        resp = api_client.get(
            f"/api/v1/open/user-groups/{user_group.id}/members?page=abc",
            **app_headers,
        )
        data = json.loads(resp.content)
        assert resp.status_code == 400
        assert data["code"] == -10602

    def test_list_group_members_by_code(self, api_client, app_with_all_perms, app_headers, user_group):
        """TC-GW-078: 查询组成员 — 按组编码"""
        resp = api_client.get(
            f"/api/v1/open/user-groups/{user_group.code}/members", **app_headers
        )
        data = json.loads(resp.content)
        assert data["code"] == 0
        assert data["data"]["group_id"] == user_group.id
        assert data["data"]["group_name"] == "测试组"
        assert data["data"]["total"] == 2

    def test_list_group_members_by_code_not_found(self, api_client, app_with_all_perms, app_headers):
        """TC-GW-079: 查询组成员 — 组编码不存在"""
        resp = api_client.get(
            "/api/v1/open/user-groups/no_such_code/members", **app_headers
        )
        data = json.loads(resp.content)
        assert resp.status_code == 404
        assert data["code"] == -10602


class TestGatewayPermissionCheck:
    """TC-GW-021~024: 权限检查接口 (POST /api/v1/open/permissions/check)"""

    def test_check_permission_has(self, api_client, app_with_all_perms, app_headers, staff_user_role):
        """TC-GW-021: 检查权限 — 有权限"""
        resp = api_client.post(
            "/api/v1/open/permissions/check",
            {"user_id": staff_user_role.id, "permission_code": "user:read"},
            content_type="application/json",
            **app_headers,
        )
        data = json.loads(resp.content)
        assert data["code"] == 0
        assert data["data"]["has_permission"] is True
        assert "user_uuid" in data["data"]

    def test_check_permission_none(self, api_client, app_with_all_perms, app_headers, normal_user):
        """TC-GW-022: 检查权限 — 无权限"""
        resp = api_client.post(
            "/api/v1/open/permissions/check",
            {"user_id": normal_user.id, "permission_code": "nonexist:perm"},
            content_type="application/json",
            **app_headers,
        )
        data = json.loads(resp.content)
        assert data["code"] == 0
        assert data["data"]["has_permission"] is False

    def test_check_permission_invalid_user(self, api_client, app_with_all_perms, app_headers):
        """TC-GW-023: 检查权限 — 用户不存在"""
        resp = api_client.post(
            "/api/v1/open/permissions/check",
            {"user_id": 99999, "permission_code": "user:read"},
            content_type="application/json",
            **app_headers,
        )
        data = json.loads(resp.content)
        assert data["code"] < 0

    def test_check_permission_missing_fields(self, api_client, app_with_all_perms, app_headers):
        """TC-GW-024: 检查权限 — 缺少参数"""
        resp = api_client.post(
            "/api/v1/open/permissions/check",
            {"user_id": 1},
            content_type="application/json",
            **app_headers,
        )
        data = json.loads(resp.content)
        assert data["code"] < 0


class TestGatewayUserProfileByToken:
    """TC-GW-025~032: 通过Token获取/修改用户资料"""

    def test_get_profile_by_token_success(self, api_client, app_with_all_perms, app_headers, staff_user):
        """TC-GW-025: 获取用户资料 — 成功"""
        from common.utils import create_access_token

        token = create_access_token({
            "user_id": staff_user.id,
            "tenant_id": staff_user.tenant_id,
            "user_type": staff_user.user_type,
        })
        resp = api_client.get(
            "/api/v1/open/users/me/profile",
            {"access_token": token},
            **app_headers,
        )
        data = json.loads(resp.content)
        assert data["code"] == 0
        assert data["data"]["user_id"] == staff_user.id
        assert data["data"]["username"] == "staff_user"
        assert "tags" in data["data"]
        assert isinstance(data["data"]["tags"], list)

    def test_get_profile_by_token_invalid(self, api_client, app_with_all_perms, app_headers):
        """TC-GW-026: 获取用户资料 — 无效Token"""
        resp = api_client.get(
            "/api/v1/open/users/me/profile",
            {"access_token": "invalid.jwt.token"},
            **app_headers,
        )
        data = json.loads(resp.content)
        assert data["code"] < 0

    def test_get_profile_by_token_disabled_user(self, api_client, app_with_all_perms, app_headers, disabled_user):
        """TC-GW-027: 获取用户资料 — 用户已禁用"""
        from common.utils import create_access_token

        token = create_access_token({
            "user_id": disabled_user.id,
            "tenant_id": disabled_user.tenant_id,
            "user_type": disabled_user.user_type,
        })
        resp = api_client.get(
            "/api/v1/open/users/me/profile",
            {"access_token": token},
            **app_headers,
        )
        assert resp.status_code == 404

    def test_update_profile_by_token_success(self, api_client, app_with_all_perms, app_headers, staff_user):
        """TC-GW-028: 修改用户资料 — 成功"""
        from common.utils import create_access_token

        token = create_access_token({
            "user_id": staff_user.id,
            "tenant_id": staff_user.tenant_id,
            "user_type": staff_user.user_type,
        })
        resp = api_client.put(
            "/api/v1/open/users/me/profile",
            {
                "access_token": token,
                "real_name": "张三",
                "gender": "male",
                "job_title": "高级工程师",
                "company": "测试公司",
                "tags": ["技术", "管理"],
            },
            content_type="application/json",
            **app_headers,
        )
        data = json.loads(resp.content)
        assert data["code"] == 0
        assert data["data"]["profile_id"] > 0

    def test_update_profile_by_token_invalid(self, api_client, app_with_all_perms, app_headers):
        """TC-GW-029: 修改用户资料 — 无效Token"""
        resp = api_client.put(
            "/api/v1/open/users/me/profile",
            {"access_token": "invalid.jwt.token", "real_name": "测试"},
            content_type="application/json",
            **app_headers,
        )
        data = json.loads(resp.content)
        assert data["code"] < 0

    def test_update_profile_by_token_missing_token(self, api_client, app_with_all_perms, app_headers):
        """TC-GW-030: 修改用户资料 — 缺少Token"""
        resp = api_client.put(
            "/api/v1/open/users/me/profile",
            {"real_name": "测试"},
            content_type="application/json",
            **app_headers,
        )
        data = json.loads(resp.content)
        assert data["code"] < 0

    def test_update_profile_partial(self, api_client, app_with_all_perms, app_headers, staff_user):
        """TC-GW-031: 修改用户资料 — 部分更新"""
        from common.utils import create_access_token
        from apps.accounts.models import UserProfile

        UserProfile.objects.create(user=staff_user, real_name="旧名字", bio="旧简介", company="旧公司")
        token = create_access_token({
            "user_id": staff_user.id,
            "tenant_id": staff_user.tenant_id,
            "user_type": staff_user.user_type,
        })
        resp = api_client.put(
            "/api/v1/open/users/me/profile",
            {"access_token": token, "real_name": "新名字"},
            content_type="application/json",
            **app_headers,
        )
        data = json.loads(resp.content)
        assert data["code"] == 0

        profile = UserProfile.objects.get(user=staff_user)
        assert profile.real_name == "新名字"
        assert profile.bio == "旧简介"
        assert profile.company == "旧公司"

    def test_get_profile_no_permission(self, api_client, app, app_headers, staff_user):
        """TC-GW-032: 获取用户资料 — 应用无权限"""
        from common.utils import create_access_token

        token = create_access_token({
            "user_id": staff_user.id,
            "tenant_id": staff_user.tenant_id,
            "user_type": staff_user.user_type,
        })
        resp = api_client.get(
            "/api/v1/open/users/me/profile",
            {"access_token": token},
            **app_headers,
        )
        assert resp.status_code == 403


class TestGatewayWechatApi:
    """TC-GW-033~038: 微信小程序辅助接口"""

    def test_get_wechat_access_token_not_configured(self, api_client, app_with_all_perms, app_headers):
        """TC-GW-033: 获取微信AccessToken — 未配置"""
        resp = api_client.get("/api/v1/open/wechat/access_token", **app_headers)
        data = json.loads(resp.content)
        assert data["code"] == -10801

    def test_get_wechat_access_token_no_permission(self, api_client, app, app_headers):
        """TC-GW-034: 获取微信AccessToken — 无权限"""
        resp = api_client.get("/api/v1/open/wechat/access_token", **app_headers)
        assert resp.status_code == 403

    def test_get_wechat_phone_not_configured(self, api_client, app_with_all_perms, app_headers):
        """TC-GW-035: 获取微信手机号 — 未配置"""
        resp = api_client.post(
            "/api/v1/open/wechat/phone",
            {"code": "mock_code"},
            content_type="application/json",
            **app_headers,
        )
        data = json.loads(resp.content)
        assert data["code"] == -10801

    def test_get_wechat_phone_missing_code(self, api_client, app_with_all_perms, app_headers):
        """TC-GW-036: 获取微信手机号 — 缺少参数"""
        resp = api_client.post(
            "/api/v1/open/wechat/phone",
            {},
            content_type="application/json",
            **app_headers,
        )
        data = json.loads(resp.content)
        assert data["code"] < 0

    def test_get_wechat_phone_no_permission(self, api_client, app, app_headers):
        """TC-GW-037: 获取微信手机号 — 无权限"""
        resp = api_client.post(
            "/api/v1/open/wechat/phone",
            {"code": "mock_code"},
            content_type="application/json",
            **app_headers,
        )
        assert resp.status_code == 403


class TestGatewayAuthApi:
    """TC-GW-039~050: 用户认证接口"""

    def test_password_login_success(self, api_client, app_access_token, staff_user):
        """TC-GW-039: 密码登录 — 成功"""
        resp = api_client.post(
            f"/api/v1/auth/login?access_token={app_access_token}",
            {"username": "staff_user", "password": "test1234"},
            content_type="application/json",
        )
        data = json.loads(resp.content)
        assert data["code"] == 0
        assert "token" in data["data"]
        assert "refresh_token" in data["data"]
        assert data["data"]["user_id"] == staff_user.id

    def test_password_login_wrong_password(self, api_client, app_access_token, staff_user):
        """TC-GW-040: 密码登录 — 密码错误"""
        resp = api_client.post(
            f"/api/v1/auth/login?access_token={app_access_token}",
            {"username": "staff_user", "password": "wrong_pass"},
            content_type="application/json",
        )
        data = json.loads(resp.content)
        assert data["code"] == -10602
        assert "密码错误" in data["message"]

    def test_password_login_user_not_found(self, api_client, app_access_token):
        """TC-GW-041: 密码登录 — 用户不存在"""
        resp = api_client.post(
            f"/api/v1/auth/login?access_token={app_access_token}",
            {"username": "nonexist", "password": "test1234"},
            content_type="application/json",
        )
        data = json.loads(resp.content)
        assert data["code"] == -10101

    def test_password_login_disabled_user(self, api_client, app_access_token, disabled_user):
        """TC-GW-042: 密码登录 — 用户已禁用"""
        resp = api_client.post(
            f"/api/v1/auth/login?access_token={app_access_token}",
            {"username": "disabled_user", "password": "test1234"},
            content_type="application/json",
        )
        data = json.loads(resp.content)
        assert data["code"] == -10102
        assert "已被禁用" in data["message"]

    def test_sms_send_success(self, api_client, app_access_token):
        """TC-GW-043: 发送短信验证码 — 成功"""
        resp = api_client.post(
            f"/api/v1/auth/sms/send?access_token={app_access_token}",
            {"phone": "13800138000"},
            content_type="application/json",
        )
        data = json.loads(resp.content)
        assert data["code"] == 0
        assert data["data"]["phone"] == "13800138000"

    def test_sms_send_missing_phone(self, api_client, app_access_token):
        """TC-GW-044: 发送短信验证码 — 缺少手机号"""
        resp = api_client.post(
            f"/api/v1/auth/sms/send?access_token={app_access_token}",
            {},
            content_type="application/json",
        )
        data = json.loads(resp.content)
        assert data["code"] < 0

    def test_sms_login_success(self, api_client, app_access_token, tenant_default):
        """TC-GW-045: 短信登录 — 成功（新建外部用户）"""
        from django.core.cache import cache

        cache.set("sms:13800138000", "123456", timeout=300)
        resp = api_client.post(
            f"/api/v1/auth/sms/login?access_token={app_access_token}",
            {"phone": "13800138000", "code": "123456"},
            content_type="application/json",
        )
        data = json.loads(resp.content)
        assert data["code"] == 0
        assert "token" in data["data"]
        assert "refresh_token" in data["data"]
        assert data["data"]["is_new"] is True

    def test_sms_login_wrong_code(self, api_client, app_access_token, tenant_default):
        """TC-GW-046: 短信登录 — 验证码错误"""
        from django.core.cache import cache

        cache.set("sms:13800138000", "123456", timeout=300)
        resp = api_client.post(
            f"/api/v1/auth/sms/login?access_token={app_access_token}",
            {"phone": "13800138000", "code": "654321"},
            content_type="application/json",
        )
        data = json.loads(resp.content)
        assert data["code"] == -10301

    def test_sms_verify_success(self, api_client, app_access_token, tenant_default):
        """TC-GW-057: 短信验证码验证 — 成功"""
        from django.core.cache import cache

        cache.set("sms:13800138000", "123456", timeout=300)
        resp = api_client.post(
            f"/api/v1/auth/sms/verify?access_token={app_access_token}",
            {"phone": "13800138000", "code": "123456"},
            content_type="application/json",
        )
        data = json.loads(resp.content)
        assert data["code"] == 0
        assert data["data"]["verified"] is True

    def test_sms_verify_wrong_code(self, api_client, app_access_token, tenant_default):
        """TC-GW-058: 短信验证码验证 — 验证码错误"""
        from django.core.cache import cache

        cache.set("sms:13800138000", "123456", timeout=300)
        resp = api_client.post(
            f"/api/v1/auth/sms/verify?access_token={app_access_token}",
            {"phone": "13800138000", "code": "654321"},
            content_type="application/json",
        )
        data = json.loads(resp.content)
        assert data["code"] == -10301

    def test_sms_verify_expired(self, api_client, app_access_token, tenant_default):
        """TC-GW-059: 短信验证码验证 — 验证码已过期"""
        resp = api_client.post(
            f"/api/v1/auth/sms/verify?access_token={app_access_token}",
            {"phone": "13800138001", "code": "123456"},
            content_type="application/json",
        )
        data = json.loads(resp.content)
        assert data["code"] == -10302
        assert "已过期" in data["message"]

    def test_sms_verify_missing_fields(self, api_client, app_access_token):
        """TC-GW-060: 短信验证码验证 — 缺少参数"""
        resp = api_client.post(
            f"/api/v1/auth/sms/verify?access_token={app_access_token}",
            {"phone": "13800138000"},
            content_type="application/json",
        )
        data = json.loads(resp.content)
        assert data["code"] < 0

    def test_refresh_token_success(self, api_client, app_access_token, staff_user):
        """TC-GW-047: 刷新Token — 成功"""
        # 先登录获取 refresh_token
        login_resp = api_client.post(
            f"/api/v1/auth/login?access_token={app_access_token}",
            {"username": "staff_user", "password": "test1234"},
            content_type="application/json",
        )
        refresh_token = json.loads(login_resp.content)["data"]["refresh_token"]

        resp = api_client.post(
            f"/api/v1/auth/token/refresh?access_token={app_access_token}",
            {"refresh_token": refresh_token},
            content_type="application/json",
        )
        data = json.loads(resp.content)
        assert data["code"] == 0
        assert "token" in data["data"]
        assert "refresh_token" in data["data"]

    def test_refresh_token_invalid(self, api_client, app_access_token):
        """TC-GW-048: 刷新Token — 无效Token"""
        resp = api_client.post(
            f"/api/v1/auth/token/refresh?access_token={app_access_token}",
            {"refresh_token": "invalid_refresh_token"},
            content_type="application/json",
        )
        data = json.loads(resp.content)
        assert data["code"] < 0

    def test_get_auth_userinfo(self, api_client, app_access_token, staff_auth_headers):
        """TC-GW-049: 获取当前用户信息 — 成功"""
        resp = api_client.get(f"/api/v1/auth/me?access_token={app_access_token}", **staff_auth_headers)
        data = json.loads(resp.content)
        assert data["code"] == 0
        assert data["data"]["username"] == "staff_user"
        assert "tags" in data["data"]

    def test_update_auth_me(self, api_client, app_access_token, staff_auth_headers, staff_user):
        """TC-GW-051: 更新当前用户信息 — 成功"""
        resp = api_client.put(
            f"/api/v1/auth/me?access_token={app_access_token}",
            {"nickname": "NewNickname", "email": "new@example.com"},
            content_type="application/json",
            **staff_auth_headers,
        )
        data = json.loads(resp.content)
        assert data["code"] == 0
        staff_user.refresh_from_db()
        assert staff_user.nickname == "NewNickname"

    def test_change_password_success(self, api_client, app_access_token, staff_auth_headers):
        """TC-GW-052: 修改密码 — 成功"""
        resp = api_client.patch(
            f"/api/v1/auth/me/password?access_token={app_access_token}",
            {"old_password": "test1234", "new_password": "newpass1234"},
            content_type="application/json",
            **staff_auth_headers,
        )
        data = json.loads(resp.content)
        assert data["code"] == 0

    def test_change_password_wrong_old(self, api_client, app_access_token, staff_auth_headers):
        """TC-GW-053: 修改密码 — 原密码错误"""
        resp = api_client.patch(
            f"/api/v1/auth/me/password?access_token={app_access_token}",
            {"old_password": "wrong_pass", "new_password": "newpass1234"},
            content_type="application/json",
            **staff_auth_headers,
        )
        data = json.loads(resp.content)
        assert data["code"] == -10602
        assert "原密码错误" in data["message"]

    def test_get_auth_me_profile(self, api_client, app_access_token, staff_auth_headers):
        """TC-GW-054: 获取用户资料 — 成功"""
        resp = api_client.get(f"/api/v1/auth/me/profile?access_token={app_access_token}", **staff_auth_headers)
        data = json.loads(resp.content)
        assert data["code"] == 0
        assert "id" in data["data"]
        assert "tags" in data["data"]

    def test_update_auth_me_profile(self, api_client, app_access_token, staff_auth_headers):
        """TC-GW-055: 更新用户资料 — 成功"""
        resp = api_client.put(
            f"/api/v1/auth/me/profile?access_token={app_access_token}",
            {"real_name": "张三", "gender": "male", "job_title": "工程师", "company": "测试公司"},
            content_type="application/json",
            **staff_auth_headers,
        )
        data = json.loads(resp.content)
        assert data["code"] == 0
        assert "profile_id" in data["data"]

    def test_logout(self, api_client, app_access_token, staff_auth_headers):
        """TC-GW-056: 登出 — 成功"""
        resp = api_client.post(f"/api/v1/auth/logout?access_token={app_access_token}", **staff_auth_headers)
        data = json.loads(resp.content)
        assert data["code"] == 0