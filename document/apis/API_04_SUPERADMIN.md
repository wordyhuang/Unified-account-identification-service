> **文档创建时间**: 2026-10-17 14:10:00
> **最后修改时间**: 2026-12-10 11:20:00
> **当前版本**: V_1.1
> **适用对象**: 对接本服务的 AI Agent、平台运营方、超级管理员
> **核心目标**: 提供 `/api/v1/superadmin/*` 全部超级管理员接口的完整清单
> **文档简略描述**: V_1.1 与实现对齐：修正认证要求（超管 Token 的 `is_superadmin` 声明）、租户详情支持 PUT/POST/DELETE、补充统计报表与 workdesktop-ai 版本管理端点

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
| GET | `/platform-config`    | 全局配置查看（邮件/短信/安全策略分组，敏感项显示 `***`） |

### 2.2 租户管理

| 方法             | 路径                  | 功能         |
| -------------- | ------------------- | ---------- |
| GET/POST       | `/tenants`          | 租户列表（`search`、`status`、`page`、`page_size`）/ 创建（`name`、`slug`、`status`） |
| GET/PUT/POST/DELETE | `/tenants/<id>` | 租户详情 / 编辑（PUT 与 POST 等价）/ 删除 |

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

---

## 3. 文档版本与变更记录

| 版本    | 日期         | 变更说明                     |
| ----- | ---------- | ------------------------ |
| V_1.0 | 2026-10-17 | 从原 README 概览拆出独立子文档         |
| V_1.1 | 2026-12-10 | 与实现对齐：认证改为超管 Token 的 `is_superadmin` 声明（环境变量凭据登录签发）；租户详情补 PUT/POST/DELETE；新增 §2.6 统计报表、§2.7 workdesktop-ai 版本管理 |
