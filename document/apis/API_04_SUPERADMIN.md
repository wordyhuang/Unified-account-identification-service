> **文档创建时间**: 2026-10-17 14:10:00
> **最后修改时间**: 2026-12-20 01:45:00
> **当前版本**: V_1.2
> **适用对象**: 对接本服务的 AI Agent、平台运营方、超级管理员
> **核心目标**: 提供 `/api/v1/superadmin/*` 全部超级管理员接口的完整清单
> **文档简略描述**: V_1.2 新增租户暂停/恢复接口（§2.8）、租户列表/详情 SaaS 扩展字段（来源、联系方式、管理员、配额用量等）及平台配置 SaaS 只读分组说明

---

# 超级管理员 API 子文档 `/api/v1/superadmin/`

> AI 对接前请先读本文件。

## 大纲

- [1. 认证要求](#1-认证要求)
- [2. 接口清单](#2-接口清单)
- [3. 文档版本与变更记录](#3-文档版本与变更记录)

---

## 1. 认证要求

- Header: `Authorization: Bearer <access_token>`
- 超级管理员 Token 由 `POST /api/v1/admin/login` 使用**环境变量配置的超管账号密码**登录签发，Token 内含 `is_superadmin: true` 声明；`AdminAuthenticationMiddleware` 以该声明判定超管身份（数据库用户的 `is_superuser` 字段不授予超管 API 权限）
- 可跨租户操作，需特别注意数据影响面
- 超管 Token 未模拟租户时访问 `/api/v1/admin/*` 返回 403 `-10201`（提示先模拟租户）；模拟模式下（`impersonated: true`）禁止访问 `/api/v1/superadmin/*`（仅允许 `POST /impersonate/exit`）

---

## 2. 接口清单

### 2.1 平台总览

| 方法  | 路径                    | 功能         |
| --- | --------------------- | ---------- |
| GET | `/global-stats`       | 平台总览统计     |
| GET | `/platform-config`    | 全局配置查看（邮件/短信/安全策略/限流/SaaS 开放注册只读分组，敏感项显示 `***`） |

### 2.2 租户管理

| 方法             | 路径                  | 功能         |
| -------------- | ------------------- | ---------- |
| GET/POST       | `/tenants`          | 租户列表（`search`、`status`、`page`、`page_size`，含 SaaS 扩展字段）/ 创建（`name`、`slug`、`status`） |
| GET/PUT/POST/DELETE | `/tenants/<id>` | 租户详情（含 SaaS 扩展字段）/ 编辑（PUT 与 POST 等价）/ 删除 |
| POST           | `/tenants/<id>/suspend` | 暂停租户并撤销该租户全部活跃会话（§2.8） |
| POST           | `/tenants/<id>/resume`  | 恢复租户（§2.8） |

### 2.3 审计 / 统计

| 方法   | 路径                  | 功能         |
| ---- | ------------------- | ---------- |
| GET  | `/audit-logs`        | 全局审计日志    |
| GET  | `/audit-logs/export` | 审计日志导出     |
| GET  | `/api-stats`         | 全局 API 调用统计 |

### 2.4 模拟进入租户

| 方法   | 路径                        | 功能       |
| ---- | ------------------------- | -------- |
| POST | `/impersonate/<tenant_id>` | 模拟进入租户   |
| POST | `/impersonate/exit`       | 退出模拟模式   |

### 2.5 趋势 / 排行

| 方法  | 路径                                | 功能         |
| --- | --------------------------------- | ---------- |
| GET | `/stats/tenant-growth`           | 租户增长趋势     |
| GET | `/stats/tenant-activity-ranking` | 租户活跃度排行    |
| GET | `/stats/global-user-growth`      | 全局用户增长     |
| GET | `/stats/global-login-trend`      | 全局登录趋势     |
| GET | `/stats/global-login-distribution` | 全局登录分布     |
| GET | `/stats/app-call-ranking`        | 应用调用排行     |

### 2.6 统计报表（✅ V_1.1 新增）

| 方法   | 路径                        | 功能               |
| ---- | ------------------------- | ---------------- |
| POST | `/report/tenants`         | 租户统计报表（用户数、应用数、API 调用量等） |
| POST | `/report/apps`            | 应用统计报表（调用量、错误量等）  |
| POST | `/report/endpoint-stats`  | 接口维度调用量报表        |

- `/report/tenants` 入参：`search`、`page`、`page_size`（≤100）、`date_from`、`date_to`、`sort_by`（默认 `created_at`）、`sort_order`（`asc`/`desc`）
- `/report/apps` 入参：`search`、`tenant_id`、`page`、`page_size`（≤100）、`date_from`、`date_to`、`sort_by`、`sort_order`
- `/report/endpoint-stats` 入参：`tenant_id`、`app_id`、`stat_type`（`app` / `tenant` / `all`，`all` 按 `api_path` 合并）、`page`、`page_size`（≤200）
- 三个报表均返回 `items`（或列表）+ `total` + `page` + `page_size`

### 2.7 workdesktop-ai 版本管理（✅ V_1.1 新增）

| 方法   | 路径                             | 功能                      |
| ---- | ------------------------------ | ----------------------- |
| GET  | `/workdesktop-version`         | 查看当前本地版本与官方最近 10 个可用版本 |
| POST | `/workdesktop-version/install` | 安装 / 回退到指定版本（body `{ "version": "x.y.z" }`） |

- 版本列表来自官方 npm 源；`current` 为平台本地当前版本，`latest` 为官方最新版本
- 安装时先下载并校验 UMD/CSS 文件内容，全部通过后原子替换落盘，失败不会留下半个文件；操作写审计日志 `admin.workdesktop.upgrade`
- `version` 必须为 `x.y.z` 且在该可用版本列表内，否则 400 `-10602`

### 2.8 租户暂停 / 恢复与 SaaS 扩展字段（✅ V_1.2 新增）

| 方法 | 路径                      | 功能                 |
| --- | ----------------------- | ------------------ |
| POST | `/tenants/<id>/suspend` | 暂停租户（`status=false`），记录停用原因并撤销该租户全部活跃会话 |
| POST | `/tenants/<id>/resume`  | 恢复租户（`status=true`），清空停用原因 |

**暂停**：`POST /api/v1/superadmin/tenants/<id>/suspend`，body `{"reason": "违规使用"}`（`reason` 可选，截断 255 字符）

```json
{
  "code": 0,
  "message": "success",
  "data": {
    "id": 1,
    "name": "示例团队",
    "status": false,
    "suspend_reason": "违规使用",
    "revoked_sessions": 3
  }
}
```

- `revoked_sessions` 为本次被撤销的活跃会话数量；若缓存不可用返回 503
- 写审计日志 `superadmin.tenant.suspend`，`detail` 含停用原因与撤销会话数

**恢复**：`POST /api/v1/superadmin/tenants/<id>/resume`

```json
{"code": 0, "message": "success", "data": {"id": 1, "name": "示例团队", "status": true, "suspend_reason": ""}}
```

- 写审计日志 `superadmin.tenant.resume`
- 恢复后旧会话仍保持失效，需重新登录；暂停期间该租户所有登录入口、存量 Token 与开放 API 统一返回 403 `-10205`（`/api/v1/open/token/verify` 返回 `valid=false`）
- 非超管访问返回 403，租户不存在返回 404

**租户列表扩展字段**（`GET /tenants` 每项）：`id`、`uuid`、`name`、`slug`、`status`、`source`（`self_service` 自助注册 / 其他为手工创建）、`contact_email`、`contact_phone`、`admin_username`、`user_count`、`app_count`、`quota_usage`（`apps/users/daily_api_calls/daily_sms` 各含 `used`/`limit`）、`suspend_reason`、`created_at`、`updated_at`

**租户详情扩展字段**（`GET /tenants/<id>`）：在列表字段基础上增加 `quota_overrides`、`terms_version`、`registered_ip`

---

## 3. 文档版本与变更记录

| 版本    | 日期         | 变更说明                     |
| ----- | ---------- | ------------------------ |
| V_1.0 | 2026-10-17 | 从原 README 概览拆出独立子文档         |
| V_1.2 | 2026-12-20 | 新增 §2.8 租户暂停/恢复接口（含会话撤销 `revoked_sessions`）；租户列表/详情新增 SaaS 扩展字段；`/platform-config` 新增「SaaS 开放注册」只读分组 |
| V_1.1 | 2026-12-10 | 与实现对齐：认证改为超管 Token 的 `is_superadmin` 声明（环境变量凭据登录签发）；租户详情补 PUT/POST/DELETE；新增 §2.6 统计报表、§2.7 workdesktop-ai 版本管理 |
