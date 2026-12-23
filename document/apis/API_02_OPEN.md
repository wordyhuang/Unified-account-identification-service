> **文档创建时间**: 2026-10-17 14:10:00
> **最后修改时间**: 2026-12-23 10:00:00
> **当前版本**: V\_1.6
> **适用对象**: 对接本服务的 AI Agent、外部应用开发者
> **核心目标**: 提供 `/api/v1/open/*` 全部开放接口的完整定义、认证签名算法与权限码清单
> **文档简略描述**: V\_1.6 拉取用户接口（用户列表 / 用户详情 / 创建 / 修改）用户对象新增绑定的微信、企业微信标识字段与 `social_accounts` 绑定列表

***

# 开放 API 子文档 `/api/v1/open/`

> AI 对接前请先读本文件。

## 大纲

- [1. 认证与签名算法](#1-认证与签名算法)
- [2. 权限码清单](#2-权限码清单)
- [3. 接口清单](#3-接口清单)
- [4. 轮询缓存指引](#4-轮询缓存指引)
- [5. 常见错误码](#5-常见错误码)
- [6. 文档版本与变更记录](#6-文档版本与变更记录)

***

## 1. 认证与签名算法

除 `POST /api/v1/open/token`（用应用凭证换取应用 Token，无需认证）外，所有 `/api/v1/open/*` 接口必须使用以下**两种应用认证方式之一**：

| 认证方式             | 凭证                                      | 说明                                          |
| ---------------- | --------------------------------------- | ------------------------------------------- |
| 方式一：AppKey + 签名  | `X-App-Key`、`X-Timestamp`、`X-Signature` | 服务端到服务端调用（推荐）                               |
| 方式二：URL 应用 Token | `?access_token=<应用 access_token>`       | 先调用 `POST /api/v1/open/token` 换取，有效期 7200 秒 |

两种方式都未提供时返回 401 `-10501`（缺少认证参数）。

### 方式一：签名算法（HMAC-SHA256）

1. 取 URL query 参数组成 `params`（服务端在中间件阶段不解析请求 body，body 参数不参与签名）。
2. 将 `params` 序列化为**紧凑 JSON**（不排序键、不转义中文）：`json.dumps(params, ensure_ascii=False, separators=(",", ":"))`。
3. 待签串：`string_to_sign = 紧凑JSON + X-Timestamp`（直接拼接，无换行、无 path、无 method）。
4. 计算 `signature = HMAC_SHA256(key=app_secret明文, message=string_to_sign)`，输出**小写 hex**。
5. `X-Timestamp` 为 Unix 秒级时间戳，与服务器偏差超过 **300 秒**返回 401 `-10003`（请求已过期）。

服务端兼容：当请求不带任何 query 参数时，按 `params = {}`（即 `"{}"`）计算签名。

Python 示例（无 query 参数的 GET）：

```python
import hmac, hashlib, time, requests

app_key = "your_app_key"
app_secret = "your_plain_app_secret"
timestamp = str(int(time.time()))
string_to_sign = "{}" + timestamp
signature = hmac.new(
    app_secret.encode("utf-8"),
    string_to_sign.encode("utf-8"),
    hashlib.sha256,
).hexdigest()

resp = requests.get(
    "https://your-host/api/v1/open/users",
    headers={"X-App-Key": app_key, "X-Timestamp": timestamp, "X-Signature": signature},
)
```

带 query 参数时（例如 `?access_token=xxx`），`params` 必须包含全部 query 键值：

```python
import json
params = {"access_token": user_access_token}
string_to_sign = json.dumps(params, ensure_ascii=False, separators=(",", ":")) + timestamp
```

### 方式二：应用 Access Token（URL 参数）

1. `POST /api/v1/open/token`，body 传 `app_key` + `app_secret`，返回应用级 `access_token`（JWT，有效期 7200 秒）。
2. 调用其他开放接口时在 URL 上追加 `?access_token=<应用 access_token>`。

### 终端用户 Token

终端用户 Token 不参与中间件认证，而是由具体端点参数传入：

| 端点                                      | 参数位置                  | 参数名            |
| --------------------------------------- | --------------------- | -------------- |
| `POST /api/v1/open/token/verify`        | body                  | `token`        |
| `GET/PUT /api/v1/open/users/me/profile` | query（GET）或 body（PUT） | `access_token` |

**租户约束**：应用与终端用户必须属于同一租户。`/token/verify` 对非本租户用户 Token 返回 `valid=false`；`/users/me/profile` 返回 403 `-10201`。

***

## 2. 权限码清单

| 权限码                       | 说明                 | 方法与路径                                      |
| ------------------------- | ------------------ | ------------------------------------------ |
| `token:verify`            | 验证用户 Token         | POST `/api/v1/open/token/verify`           |
| `user:read`               | 查询用户列表             | GET `/api/v1/open/users`                   |
| `user:read_detail`        | 查询用户详情             | GET `/api/v1/open/users/:id`               |
| `user:create`             | 创建用户               | POST `/api/v1/open/users`                  |
| `user:update`             | 修改用户               | PUT `/api/v1/open/users/:id`               |
| `user:status`             | 启用/禁用用户            | PATCH `/api/v1/open/users/:id/status`      |
| `permission:check`        | 校验用户权限             | POST `/api/v1/open/permissions/check`      |
| `user:profile:read`       | 按用户 Token 读资料      | GET `/api/v1/open/users/me/profile`        |
| `user:profile:update`     | 按用户 Token 改资料      | PUT `/api/v1/open/users/me/profile`        |
| `user:profile:read_app`   | 应用级读用户资料           | GET `/api/v1/open/users/:id/profile`       |
| `user:profile:update_app` | 应用级改用户资料           | PUT `/api/v1/open/users/:id/profile`       |
| `department:read`         | 查询部门列表             | GET `/api/v1/open/departments`             |
| `department:read_detail`  | 查询部门详情             | GET `/api/v1/open/departments/:id`         |
| `department:create`       | 创建部门               | POST `/api/v1/open/departments`            |
| `department:update`       | 修改部门               | PUT `/api/v1/open/departments/:id`         |
| `department:delete`       | 删除部门               | DELETE `/api/v1/open/departments/:id`      |
| `user_group:read_members` | 读取用户组成员清单          | GET `/api/v1/open/user-groups/:id/members` |
| `wechat:access_token`     | 获取微信 access\_token | GET `/api/v1/open/wechat/access_token`     |
| `wechat:phone`            | 获取微信用户手机号          | POST `/api/v1/open/wechat/phone`           |

> 应用的权限通过「应用 → 角色 → 权限」链路授权，配置入口见 `API_03_ADMIN.md` 中的“应用权限配置”。应用调用未授权的端点返回 403 `-10202`。

***

## 3. 接口清单

### 3.1 获取应用 Token `POST /api/v1/open/token`

- 权限码: 无（该端点免认证）
- 入参: `{ "app_key": "...", "app_secret": "..." }`
- 出参:
  ```json
  {
    "access_token": "eyJ...",
    "expires_in": 7200
  }
  ```

***

### 3.2 验证用户 Token `POST /api/v1/open/token/verify`

- 权限码: `token:verify`
- 入参: `{ "token": "用户JWT" }`
- 出参:
  ```json
  {
    "valid": true,
    "user_id": 123,
    "tenant_id": 1,
    "user_type": "internal"
  }
  ```
- Token 无效、非用户 Token 或跨租户时返回 `valid=false`，其余字段为 `null`。

***

### 3.3 用户列表 `GET /api/v1/open/users`

- 权限码: `user:read`
- Query: 无过滤参数（返回应用所属租户下全部用户）
- 出参: `{ "users": [...], "total": 12 }`，用户对象字段见下表

**用户对象社交标识字段（3.3 用户列表、3.4 用户详情、3.5 创建用户、3.6 修改用户共用）**

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `wechat_open_id` | string \| null | 绑定的微信（小程序 / 网页）`open_id`，多绑定时取最早一条；未绑定为 `null` |
| `wechat_union_id` | string \| null | 绑定的微信 `union_id`；未绑定或未返回时为 `null` |
| `wechat_work_userid` | string \| null | 绑定的企业微信内部成员 `userid`；未绑定为 `null` |
| `wechat_work_openid` | string \| null | 绑定的企业微信外部联系人 `openid`；未绑定为 `null` |
| `wechat_work_corpid` | string \| null | 绑定的企业微信 `corpid`；未绑定为 `null` |
| `social_accounts` | array | 该用户全部社交绑定列表（含多微信 / 多企业微信绑定），每项包含 `id`、`provider`、`provider_display`、`open_id`、`union_id`、`identity_type`、`corpid`、`userid`、`openid`、`scope`、`created_at`；无绑定为空数组 `[]` |

***

### 3.4 用户详情 `GET /api/v1/open/users/<id>`

- 权限码: `user:read_detail`
- 跨租户用户按不存在处理，返回 404 `-10101`。
- 用户对象字段同 3.3，含绑定的微信 / 企业微信标识与 `social_accounts`。

***

### 3.5 创建用户 `POST /api/v1/open/users`

- 权限码: `user:create`
- 入参字段: `username`（可选）、`password`（必填，≥8 位）、`user_type`（`internal`/`external`，默认 `internal`）、`email`、`phone`、`nickname`、`dept_code`、`role_codes`
- `username` 未提供时自动生成：优先手机号，其次邮箱前缀，最后 `user_` + 随机串；生成结果在租户内保持唯一。
- 出参: 同 3.4 用户详情。

***

### 3.6 修改用户 `PUT /api/v1/open/users/<id>`

- 权限码: `user:update`
- 入参字段（均可选）: `nickname`、`email`、`phone`、`avatar`、`department`、`dept_code`、`role_codes`
- 出参: 同 3.4 用户详情。

***

### 3.7 启用/禁用用户 `PATCH /api/v1/open/users/<id>/status`

- 权限码: `user:status`
- 入参: `{ "status": 1 }`（`1` 启用、`0` 禁用）
- 出参: `{ "user_id": 123, "user_uuid": "...", "status": 1 }`

***

### 3.8 校验用户权限 `POST /api/v1/open/permissions/check`

- 权限码: `permission:check`
- 入参: `{ "user_id": 123, "permission_code": "user:read" }`
- 出参:
  ```json
  {
    "user_id": 123,
    "user_uuid": "...",
    "permission_code": "user:read",
    "has_permission": true
  }
  ```
- 用户不存在返回 404 `-10101`。

***

### 3.9 通过用户 Token 读资料 `GET /api/v1/open/users/me/profile`

- 权限码: `user:profile:read`
- 参数: `access_token`（用户 JWT，query 或 body 均可）
- 出参: 资料对象（`user_id`、`username`、`nickname`、`avatar`、`real_name`、`gender`、`birthday`、`job_title`、`company`、`employee_id`、`hire_date`、`bio`、`interests`、`tags`、`extra_data` 等）
- 敏感字段（`id_card`、`address`、`emergency_phone`、`work_email`、`work_phone`、`wechat`、`qq`、`weibo`）返回脱敏值。
- 用户 Token 与应用租户不一致返回 403 `-10201`。

***

### 3.10 通过用户 Token 改资料 `PUT /api/v1/open/users/me/profile`

- 权限码: `user:profile:update`
- Body: `access_token`（用户 JWT）+ 待更新资料字段
- 出参: `{ "profile_id": 1 }`

***

### 3.11 应用级读用户资料 `GET /api/v1/open/users/<id>/profile`

- 权限码: `user:profile:read_app`
- 无需用户 Token，按 `user_id` 读取（限定应用所属租户）
- 出参与脱敏规则同 3.9。

***

### 3.12 应用级改用户资料 `PUT /api/v1/open/users/<id>/profile`

- 权限码: `user:profile:update_app`
- Body: 待更新资料字段（无需用户 Token）
- 出参: `{ "profile_id": 1 }`

***

### 3.13 获取微信 AccessToken `GET /api/v1/open/wechat/access_token`

- 权限码: `wechat:access_token`
- 服务端按微信 AppID 自动缓存，避免触发微信配额。
- 出参: `{ "access_token": "...", "source": "cache" | "wechat", "app_id": "..." }`
- 应用未配置微信参数返回 400/401 `-10801`；微信接口失败返回 502 `-10802`。

***

### 3.14 获取微信用户手机号 `POST /api/v1/open/wechat/phone`

- 权限码: `wechat:phone`
- 入参: `{ "code": "微信小程序 getPhoneNumber 返回的 code" }`
- 无需终端用户 Token。

***

### 3.15 部门列表 `GET /api/v1/open/departments`

- 权限码: `department:read`
- 出参: `{ "departments": [...], "total": 12 }`
- 仅返回应用所属租户下的部门。

***

### 3.16 创建部门 `POST /api/v1/open/departments`

- 权限码: `department:create`
- 入参: `{ "name": "研发部", "code": "RD", "parent_id": 1, "sort_order": 0 }`
- `name` 必填且在同一租户内唯一；`parent_id` 必须属于同一租户。

***

### 3.17 部门详情 `GET /api/v1/open/departments/<id>`

- 权限码: `department:read_detail`
- 跨租户部门按不存在处理，返回 404 `-10602`。

***

### 3.18 修改部门 `PUT /api/v1/open/departments/<id>`

- 权限码: `department:update`
- 入参: `{ "name": "...", "code": "...", "parent_id": <id|null>, "sort_order": 0 }`
- 传 `parent_id: null` 表示清除上级部门；不允许将自身或自身子孙部门设为上级。

***

### 3.19 删除部门 `DELETE /api/v1/open/departments/<id>`

- 权限码: `department:delete`
- 存在子部门时返回 400；删除成功后该部门下用户的 `dept_id` 置空。

***

### 3.20 用户组成员清单 `GET /api/v1/open/user-groups/<id|code>/members`

- 权限码: `user_group:read_members`（应用级接口，无需管理员身份）
- 路径参数 `group_ref` 支持两种写法：数字视为用户组 ID，非数字视为用户组编码（`code`），如 `/api/v1/open/user-groups/1/members` 与 `/api/v1/open/user-groups/RD_TEAM/members` 等价。
- 入参（query）:
  | 参数          | 类型     | 必填 | 说明                  |
  | ----------- | ------ | -- | ------------------- |
  | `keyword`   | string | 否  | 按用户名 / 昵称 / 手机号模糊匹配 |
  | `page`      | int    | 否  | 页码，默认 1，最小 1        |
  | `page_size` | int    | 否  | 每页条数，默认 20，范围 1-100 |
- 出参:
  ```json
  {
    "group_id": 1,
    "group_name": "研发组",
    "items": [
      {
        "user_id": 10,
        "username": "zhangsan",
        "nickname": "张三",
        "user_type": "internal",
        "phone": "13800138000",
        "status": 1,
        "joined_at": "2026-12-01T10:00:00"
      }
    ],
    "total": 25,
    "page": 1,
    "page_size": 20
  }
  ```
- 成员按加入时间倒序返回；仅可读取应用所属租户下的用户组。
- 错误: 用户组不存在或跨租户 → 404 `-10602`（message「用户组不存在」）；`page`/`page_size` 非数字 → 400 `-10602`（message「分页参数格式错误」）；应用未授权 → 403 `-10202`。
- 管理端的同功能页面接口见 `API_03_ADMIN.md` §2.10 `GET /api/v1/admin/user-groups/<id>/members`。

***

## 4. 轮询缓存指引

> 对接方若以“定时重复请求”方式使用 `token/verify`，强烈建议在自己服务的本地做缓存：
>
> - 用户 Token 是 JWT，本地可直接解析 `exp`（过期时间），在过期前视为有效。
> - 缓存键: 用户 Token 原文；缓存值: `valid / user_id / user_type`。
> - 缓存时长: `min(JWT exp - now, 客户端自定义上限)`。
> - 不要每次轮询都请求本服务，会浪费双方计算资源。

***

## 5. 常见错误码

| code   | 含义                       |
| ------ | ------------------------ |
| 0      | 成功                       |
| -10001 | Token 已过期                |
| -10002 | Token 无效                 |
| -10003 | 签名无效 / 请求已过期             |
| -10101 | 用户不存在                    |
| -10102 | 用户已被禁用                   |
| -10201 | 权限不足（如用户 Token 与应用租户不一致） |
| -10202 | 无接口调用权限（应用未授权该端点）        |
| -10401 | 请求过于频繁                   |
| -10501 | AppKey 无效 / 缺少认证参数       |
| -10502 | 应用已被禁用                   |
| -10601 | 缺少必要参数                   |
| -10602 | 参数格式错误                   |
| -10801 | 微信应用未配置                  |
| -10802 | 微信 API 调用失败              |

***

## 6. 文档版本与变更记录

| 版本     | 日期         | 变更说明                                                                                                                                                                                                                                                                           |
| ------ | ---------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| V\_1.0 | 2026-10-17 | 从原合订版 `gateway_openapi_documentation_v2.md` 拆出独立子文档                                                                                                                                                                                                                            |
| V\_1.1 | 2026-11-26 | 补充租户约束：用户 Token 必须与应用所属租户一致，跨租户按无效处理                                                                                                                                                                                                                                           |
| V\_1.2 | 2026-12-05 | 新增部门管理开放接口 `GET/POST/PUT/DELETE /api/v1/open/departments` 及 `department:*` 权限码                                                                                                                                                                                                 |
| V\_1.3 | 2026-12-10 | 按真实实现重写：修正签名算法（紧凑 JSON + timestamp，不含 path/method）、端点路径（`token/verify`、`permissions/check`、`users/me/profile`、`wechat/phone`）、权限码清单补齐至 18 条（新增 `user:read_detail`/`user:status`/`user:profile:read_app`/`user:profile:update_app`）、新增应用 Token 与应用级资料读写接口、错误码表更新为 `-10xxx` 真实编码 |
| V\_1.4 | 2026-12-10 | 新增公开 API `GET /api/v1/open/user-groups/<id>/members`（权限码 `user_group:read_members`），支持关键字搜索与分页，无需管理员身份；权限码清单增至 19 条                                                                                                                                                            |
| V\_1.5 | 2026-12-10 | 用户组成员清单端点的路径段支持数字组 ID 或组编码 `code` 查询（权限中间件同步将 `user-groups` 后的资源段归一为 `:id`）                                                                                                                                                                                                    |
| V\_1.6 | 2026-12-23 | 拉取用户接口（用户列表 / 详情 / 创建 / 修改）用户对象新增 `wechat_open_id`、`wechat_union_id`、`wechat_work_userid`、`wechat_work_openid`、`wechat_work_corpid`、`social_accounts` 字段；社交绑定项新增 `union_id` |
