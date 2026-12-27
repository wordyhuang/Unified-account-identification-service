> **文档创建时间**: 2026-10-17 14:10:00
> **最后修改时间**: 2026-12-28 01:15:00
> **当前版本**: V\_1.22
> **适用对象**: 对接本服务的 AI Agent、Web 管理后台前端开发者、企业管理员
> **核心目标**: 提供 `/api/v1/admin/*` 全部企业管理后台接口的完整清单与认证要求
> **文档简略描述**: V\_1.22 应用配置新增企业微信「扫码登录 redirect_uri」`wechat_work_login_redirect_uri` 与「扫码绑定 redirect_uri」`wechat_work_bind_redirect_uri`（`PUT /applications/<id>` 可保存，传空字符串 `""` 清空，`null`/不传不修改），登录/绑定流程优先使用配置值且不再要求登记 `callback_urls`，请求 `redirect_uri` 可省略（传入则必须一致）；`callback_urls` 仍仅用于 OAuth2 授权码流程（企微流程仅在两个新字段均为空时回退兼容）。V\_1.21 按备案限制清理过时/无效说明：删除 §2.7 企业微信绑定码管理接口（`/wechat-work-bind-codes`，依赖不可用的托管绑定页）及入参/审计说明；强制绑定白名单移除 `/api/v1/auth/wechat_work/*`，改为公开绑定与统一回调接口；V\_1.20 §2.7 微信绑定码说明与 `wechat_work_force_bind`（强制绑定企业微信）等更新保留；V\_1.18 §2.9 管理端登录补充强制改密闭环；V\_1.17 应用编辑接口新增 `wechat_work_auto_group_ids`

***

# 企业管理后台 API 子文档 `/api/v1/admin/`

> AI 对接前请先读本文件。

## 大纲

- [1. 认证要求](#1-认证要求)
- [2. 接口清单](#2-接口清单)
- [3. 文档版本与变更记录](#3-文档版本与变更记录)

***

## 1. 认证要求

- Header: `Authorization: Bearer <access_token>`
- 用户必须满足 `is_staff = True` 或 `is_superuser = True`（由 `AdminAuthenticationMiddleware` 统一校验）
- **权限模型**：管理端接口一律按管理员身份校验，**不走**开放 API 的「应用 → 角色 → 权限项」体系；§2.6 的 `/permissions` 仅用于查询可分配给应用的接口权限项，供开放 API 授权配置使用
- 数据范围: 当前管理员所属租户内的数据
- **超级管理员**：未模拟租户时无租户上下文，访问 `/api/v1/admin/*` 一律返回 403 `-10201`（提示先模拟租户），平台级操作请使用 `/api/v1/superadmin/*`；通过 `POST /api/v1/superadmin/impersonate/<tenant_id>` 取得模拟 Token 后方可访问租户接口

***

## 2. 接口清单

### 2.1 仪表盘

| 方法  | 路径                              | 功能     |
| --- | ------------------------------- | ------ |
| GET | `/stats`                        | 仪表盘统计  |
| GET | `/recent-activities`            | 最近操作动态 |
| GET | `/stats/login-trend`            | 登录趋势   |
| GET | `/stats/login-distribution`     | 登录方式分布 |
| GET | `/stats/user-growth`            | 用户增长趋势 |
| GET | `/stats/user-type-distribution` | 用户类型分布 |
| GET | `/stats/active-users`           | 活跃用户统计 |

### 2.2 用户管理

| 方法             | 路径                                        | 功能                         |
| -------------- | ----------------------------------------- | -------------------------- |
| GET/POST       | `/users`                                  | 用户列表 / 创建                  |
| GET/PUT/DELETE | `/users/<id>`                             | 用户详情 / 编辑 / 删除             |
| PATCH/POST     | `/users/<id>/status`                      | 用户状态切换                     |
| POST           | `/users/<id>/reset-password`              | 重置密码（见下方说明）                |
| GET/PUT        | `/users/<id>/roles`                       | 用户角色管理                     |
| GET/PUT        | `/users/<id>/profile`                     | 用户资料管理                     |
| GET/PUT        | `/users/<id>/tags`                        | 用户标签查看（GET）/ 全量替换（PUT）     |
| POST           | `/users/<id>/tags/bind`                   | 追加绑定标签                     |
| DELETE         | `/users/<id>/tags/unbind`                 | 解绑标签                       |
| GET            | `/users/<id>/social-accounts`             | 查看用户社交绑定（V\_1.12）          |
| DELETE         | `/users/<id>/social-accounts/<social_id>` | 解绑用户社交绑定（V\_1.12）          |
| POST           | `/users/<id>/merge`                       | 合并来源用户社交绑定并禁用来源用户（V\_1.12） |
| POST           | `/users/batch-status`                     | 批量启用 / 禁用                  |
| POST           | `/users/batch-user-type`                  | 批量修改用户类型                   |
| POST           | `/users/batch-delete`                     | 批量删除用户                     |
| POST           | `/users/import`                           | 用户导入（CSV）                  |
| GET            | `/users/export`                           | 用户导出（CSV 附件）               |

> **批量操作 ✅ V\_1.9 补充**：三个批量端点均为 POST，`user_ids` 为必填非空数组。
>
> - `batch-status`：`{ "user_ids": [1,2], "status": 1 }`（1 启用 / 0 禁用），响应 `updated_count`
> - `batch-user-type`：`{ "user_ids": [1,2], "user_type": "internal" }`（`internal` / `external`），响应 `updated_count`
> - `batch-delete`：`{ "user_ids": [1,2] }`，响应 `deleted_count`

> **用户标签 ✅ V\_1.9 补充**：`GET/PUT /users/<id>/tags` 中 PUT 为**全量替换**（`{ "tag_ids": [1,2] }`）；`/tags/bind` 追加绑定（POST，`{ "tag_ids": [...] }`）；`/tags/unbind` 解绑（DELETE，body `{ "tag_ids": [...] }`）。非本租户标签自动忽略。

> **用户导入/导出 ✅ V\_1.9 修正**：`/users/import` 仅支持 POST，body 为 `{ "csv_content": "<CSV 文本>" }`，表头为「用户名/用户类型/昵称/邮箱/手机号/部门」，可选「密码」列（默认 `12345678`）；逐行导入，返回 `{ "created": n, "errors": [{ "row": 行号, "message": "..." }] }`。`/users/export` 为 GET，直接返回 `text/csv` 附件（UTF-8 BOM），非 JSON。

> **重置密码 ✅ V\_1.1 更新**：`POST /users/<id>/reset-password` 不再接收 `new_password` 参数。服务端生成 12 位随机密码（含大写/小写/数字/符号），响应 `data` 为 `{ "password": "...", "must_change_password": true }`，随机密码**仅本次响应返回一次**；同时该用户被置为强制改密（下次登录后仅可访问个人信息与改密接口，其余请求 403/-10104，见 API\_01\_AUTH §4）。用户序列化（GET /users）新增 `must_change_password` 字段。

### 2.3 应用管理

| 方法       | 路径                                     | 功能                |
| -------- | -------------------------------------- | ----------------- |
| GET/POST | `/applications`                        | 应用列表 / 创建         |
| GET/PUT  | `/applications/<id>`                   | 应用详情 / 编辑         |
| PATCH    | `/applications/<id>/status`            | 应用状态切换            |
| POST     | `/applications/<id>/regenerate-secret` | 重新生成应用密钥（需用户主动点击） |
| GET      | `/applications/<id>/secret`            | 只读查看当前密钥          |
| GET      | `/applications/<id>/permissions`       | 查看当前应用拥有的权限       |
| GET      | `/applications/<id>/api-stats`         | 应用 API 调用统计       |
| GET/PUT  | `/applications/<id>/groups`            | 应用准入用户组绑定（见下方说明）  |
| GET      | `/applications/<id>/access-diagnosis`  | 准入诊断（`?user_id=`） |

> **准入用户组 ✅ V\_1.9 新增**：`GET/PUT /applications/<id>/groups` 管理应用的可见用户组绑定。
>
> - PUT 全量替换：`{ "group_ids": [1,2] }`，空数组即解绑全部；单个应用最多绑定 **20** 个组；存在非本租户组时整批拒绝 400
> - 响应含 `group_ids`、`group_mode`、`open_app`：`open_app=true`（勾选了外部用户的应用）时用户组不生效；内部应用绑定组后 `group_mode=true`，用户需命中组才可准入
> - `GET /applications/<id>/access-diagnosis?user_id=<id>` 返回指定用户能否访问该应用及原因、`group_mode`、`matched_group`、`user_group_ids`

> 权限配置链路: `应用 → 角色（AppRoleBinding）→ 权限`。绑定入口在 `PUT /applications/<id>` 与 `PUT /applications/<id>/roles` 传入 `role_ids`。**角色必须属于当前租户**：存在跨租户或不存在角色时整批拒绝，返回 400 `-10602` 并列出非法 id。

> **企业微信自动落库用户组 ✅ V\_1.17 新增**：落库用户组按登录渠道分开配置，当前企业微信渠道字段为 `wechat_work_auto_group_ids`（整数数组），`PUT /applications/<id>` 支持保存，详情接口序列化返回该字段（默认 `[]`）。
>
> - 仅当企业微信渠道登录自动创建新用户时生效：新用户自动加入所选本租户启用用户组；命中已有用户不调整用户组，`pass_without_persist` 不涉及，其他登录渠道不受影响
> - 保存时校验所有 ID 必须存在、启用且属于当前租户，否则返回 400；传 `[]` 表示清空配置，传 `null` 表示不修改
> - 若应用已启用「访问用户组」准入，需同时选择已绑定的准入组，否则新用户仍无法通过准入校验

> **强制绑定企业微信 ✅ V\_1.20 新增**：应用配置新增布尔字段 `wechat_work_force_bind`（默认 `false`），`PUT /applications/<id>` 支持保存，应用详情/列表序列化返回该字段。
>
> - 开启后，未绑定当前应用企业微信（CorpID）的用户经账号密码等非企微方式登录成功后，除绑定闭环白名单路径（`/api/v1/auth/me`、`/api/v1/auth/me/social-accounts*`、`logout`、`token/refresh`，以及公开绑定与统一回调接口 `/api/v1/wework/public/bind_sessions`、`/api/v1/wework/self_hosted/callback`）外，业务请求被拦截返回 `403 / -10804`（`data.wechat_work_bind_required=true`），完成绑定后实时恢复（详见 API\_01\_AUTH §4.1）
> - 仅在应用启用、已开启 `wechat_work_login_enabled` 且企业微信配置完整时生效；关闭企业微信登录或停用应用后自动失效，避免用户被永久锁定
> - 说明：企业微信自动落库用户组仅在「企微登录 → 我没有账号 → 新建账号」时生效；已有账号登录绑定不调整用户组

**两个地址白名单 ✅ V\_1.2 更新（原共用 callback\_urls，现已按用途分离）**：

| 字段              | 类型       | 语义                       | 消费方                                                                                     |
| --------------- | -------- | ------------------------ | --------------------------------------------------------------------------------------- |
| `callback_urls` | URL 列表   | **授权回调地址**（精确 URL 匹配）    | OAuth2 授权码流程的 `redirect_uri` 白名单；企业微信流程仅在对应 redirect_uri 配置项为空时回退兼容使用（V\_1.22 起企微登录/绑定不再需要在此登记）                                                      |
| `cors_origins`  | URL/域 列表 | **跨域/页面对接域**（origin 级匹配） | 动态 CORS 放行；`registration_page_url` / `registration_success_url` / `webhook_url` 的同源信任基准 |

> 存量数据：迁移 0010 已自动把原 `callback_urls` 的 origin 复制到 `cors_origins`，存量应用行为不变。创建/编辑时两个字段均可独立传参，应用序列化同时返回两者。

**企业微信扫码登录/绑定 redirect\_uri ✅ V\_1.22 新增**：应用配置新增以下两个字段（也可在管理后台「应用管理 → 编辑应用 → 微信配置 → 企业微信（选填）」填写），创建/编辑可传，应用详情/列表序列化返回（空值为 `""`）：

| 字段                              | 类型       | 说明 |
| ------------------------------- | -------- | --- |
| `wechat_work_login_redirect_uri` | URL(512) | 企业微信扫码登录 `redirect_uri`（企业微信 OAuth 授权回调地址）；非空时登录物料/托管授权均使用该值，请求可省略 `redirect_uri`，不再校验 `callback_urls` |
| `wechat_work_bind_redirect_uri`  | URL(512) | 企业微信扫码绑定 `redirect_uri`；非空时绑定物料/托管绑定/绑定票据均使用该值，请求可省略 `redirect_uri`，不再校验 `callback_urls` |

校验与生效规则：

- 字段值须为合法 URL（`http`/`https` 均接受，由管理端可信托管配置；未配置时旧请求级 `redirect_uri` 仍强制 HTTPS），最长 512 字符；
- `PUT /applications/<id>` 传入 `null` 或不传表示不修改；传入空字符串 `""` 表示清空（恢复兼容模式）；
- 配置后：登录/绑定请求传入的 `redirect_uri` 若与配置值不一致，返回 400 `-10602`「redirect_uri 必须与企业微信设置中的扫码登录/扫码绑定 redirect_uri一致」；统一回调校验 `state.redirect_uri` 与配置值一致，不一致返回 400 `-10602`；
- 未配置（为空）时保留兼容逻辑：请求 `redirect_uri` 必填（HTTPS 且命中 `callback_urls`），托管流程回退 `WECHAT_WORK_CALLBACK_URL` / `WECHAT_WORK_BIND_CALLBACK_URL` 等旧环境变量；
- 该配置不影响 OAuth2 授权流程，`callback_urls` 对 OAuth2 的语义保持不变。

**邀请注册页接入（✅ V\_1.2 新增）**：创建/编辑应用可直接传以下三个字段，序列化同样返回：

| 字段                         | 类型       | 说明                             |
| -------------------------- | -------- | ------------------------------ |
| `registration_page_url`    | URL(512) | 接入方自建注册页；绑定本应用的邀请码短链会 302 到此地址 |
| `registration_success_url` | URL(512) | 注册成功后浏览器跳转地址                   |
| `webhook_url`              | URL(512) | 注册成功事件回调地址                     |

校验规则：三个地址非空时，其 origin 必须命中该应用 `cors_origins` 白名单（否则 400「…必须与跨域/页面对接域白名单同源，且不能指向内网地址」）；生产环境（DEBUG=False）拒绝内网/回环地址。

**密码修改页接入（✅ V\_1.10 新增）**：创建/编辑应用支持以下字段，序列化同样返回：

| 字段                         | 类型       | 说明                                  |
| -------------------------- | -------- | ----------------------------------- |
| `password_change_mode`     | string   | `builtin`（平台自带，默认）/ `custom`（应用自定义） |
| `password_change_page_url` | URL(512) | 应用自定义密码修改页地址；模式为 `custom` 时必填       |

校验规则：

- `password_change_mode` 仅允许 `builtin` / `custom`；
- 模式为 `custom` 时 `password_change_page_url` 必填，否则 400；
- 地址非空时 origin 必须命中该应用 `cors_origins` 白名单、不得含内网/回环地址（同注册页校验）；
- 运行时若地址校验不通过自动回退到平台自带密码修改页。

### 2.4 角色管理

| 方法       | 路径                 | 功能                                                       |
| -------- | ------------------ | -------------------------------------------------------- |
| GET/POST | `/roles`           | 角色列表 / 创建（`name`、`code`、`permission_ids`）                |
| GET/PUT  | `/roles/<id>`      | 角色详情 / 编辑（`name`、`permission_ids`）                       |
| POST     | `/roles/<id>/copy` | 复制角色：body `{ "name": "...", "code": "..." }`，权限集从源角色完整复制 |

### 2.5 部门管理

| 方法             | 路径                  | 功能           |
| -------------- | ------------------- | ------------ |
| GET/POST       | `/departments`      | 部门列表（树形）/ 创建 |
| GET/PUT/DELETE | `/departments/<id>` | 部门管理         |

### 2.6 审计 / 权限

| 方法  | 路径                   | 功能     |
| --- | -------------------- | ------ |
| GET | `/audit-logs`        | 审计日志列表 |
| GET | `/audit-logs/export` | 审计日志导出 |
| GET | `/permissions`       | 权限列表   |

### 2.7 邀请码、资料补全码与微信绑定码

邀请码用于自助注册，资料补全码用于引导用户自助补全资料；均支持短链与二维码分发，详见设计文档 5.16 与 API\_05\_PUBLIC。微信绑定码用于将微信账号绑定到指定用户，首版仅提供管理端生成、启停与删除，用户侧核销接口后续接入。

| 方法               | 路径                               | 功能                                   |
| ---------------- | -------------------------------- | ------------------------------------ |
| GET/POST         | `/invite-codes`                  | 邀请码列表（search/status/分页）/ 创建          |
| GET/PATCH/DELETE | `/invite-codes/<id>`             | 邀请码详情 / 配置修改 / 删除                    |
| GET/POST         | `/profile-completion-codes`      | 补全码列表 / 创建                           |
| GET/PATCH/DELETE | `/profile-completion-codes/<id>` | 补全码详情 / 配置修改 / 删除                    |
| GET              | `/profile-completion-fields`     | 补全字段白名单（{name,label,type} 列表，供创建时勾选） |
| GET/POST         | `/wechat-bind-codes`             | 微信绑定码列表 / 创建                         |
| GET/PATCH/DELETE | `/wechat-bind-codes/<id>`        | 微信绑定码详情 / 配置修改 / 删除                  |

**创建/修改邀请码（✅ V\_1.2 扩展）**：

```json
{
  "remark": "可选备注",
  "user_type": "external",
  "allowed_phones": ["13800001111"],
  "max_uses": 10,
  "expires_at": "2026-12-31T23:59:59",
  "fields": [{ "key": "real_name", "required": true }],
  "app_id": null
}
```

| 字段               | 说明                                                                                                           |
| ---------------- | ------------------------------------------------------------------------------------------------------------ |
| `allowed_phones` | 注册手机白名单，为 `null` 不限制；格式错误 400                                                                                |
| `max_uses`       | 防刷必填语义：不传默认 10；范围 1-1000                                                                                     |
| `fields`         | **注册字段覆盖**：`null` 继承租户默认；数组则完全覆盖。元素 `{key, required}`，`key` 必须在字段白名单内；`username/password` 为固定项不可配置（传了返回 400） |
| `app_id`         | 绑定的接入应用 id（须属当前租户且启用）；`null` 使用 UAIS 内置注册页                                                                   |

列表/详情序列化新增：`fields`、`app_id`、`app_name`、`registration_mode`（`builtin` / `app`）。

**补全码创建入参**：

```json
{
  "mode": "single",
  "user_id": 1,
  "fields": ["nickname", "real_name"],
  "allow_repeated": false,
  "max_uses": null,
  "expires_at": "2026-12-31T23:59:59"
}
```

- `mode=single`：必须传 `user_id`（同租户用户）；`allow_repeated=false` 时提交一次后码自动失效。
- `mode=shared`：不能绑定用户；用户先短信验证身份再补全（多人通用）。
- `fields` 必须为 `/profile-completion-fields` 返回白名单的子集。
- 响应含 `code`、`short_code`、`field_labels`、`page_url`、`short_url`。

**绑定码创建/修改入参（微信）**：

```json
{
  "mode": "single",
  "user_id": 1,
  "max_uses": 5,
  "expires_at": "2027-12-31T23:59:59",
  "remark": "研发团队"
}
```

- `mode`：`single`（单人绑定，默认）或 `shared`（多人通用）；创建后不可修改。
- `user_id`：`mode=single` 时必填且必须属于当前租户（不存在/跨租户返回 404 `-10101`）；`mode=shared` 时不允许传。
- `max_uses`：使用次数上限，可选；传入时必须 ≥1；修改时不得低于 `used_count`。
- `expires_at`：有效期至，可选，ISO 时间字符串；修改时传 `null` 表示清除有效期。
- `remark`：备注，最长 255 字符。
- 列表支持 `search`（短码 / 备注 / 用户名）、`status`（`0`/`1`）、`page` / `page_size`（1~100）；响应字段含 `id`、`code`、`short_code`、`short_url`（绑定短链 `/s/<short_code>`，管理端用于生成绑定二维码）、`mode`、`user_id`、`username`、`max_uses`、`used_count`、`expires_at`、`status`、`remark`、`created_by`、`created_at`。
- 审计日志：`admin.wechat_bind_code.create/update/delete`，`resource_type` 为 `wechat_bind_code`。

### 2.8 邀请注册页配置（✅ V\_1.2 新增）

| 方法      | 路径                  | 功能                          |
| ------- | ------------------- | --------------------------- |
| GET/PUT | `/invite-brand`     | 读取/保存当前租户的注册页品牌、默认字段与文案     |
| GET/PUT | `/completion-brand` | 读取/保存资料补全页租户级默认外观（7 项，逐项回退） |
| GET     | `/invite-fields`    | 可配置字段注册表（含手机号），供前端渲染多选项     |

**GET/PUT `/invite-brand`**

```json
{
  "brand_name": "演示企业",
  "welcome": "欢迎加入",
  "theme_color": "#0F766E",
  "logo": "data:image/png;base64,...",
  "fields": [{ "key": "real_name", "required": true }, { "key": "nickname", "required": false }],
  "submit_text": "立即加入",
  "success_text": "",
  "agreement": "我已阅读并同意服务协议"
}
```

| 字段             | 约束                                                                                                      |
| -------------- | ------------------------------------------------------------------------------------------------------- |
| `brand_name`   | ≤128 字；空则注册页回退租户名称                                                                                      |
| `welcome`      | ≤255 字                                                                                                  |
| `theme_color`  | `#RRGGBB` 格式，违规返回 400                                                                                   |
| `logo`         | 图片 URL 或 data URI，长度 ≤ 300000（约 220KB）                                                                  |
| `fields`       | `null` 表示系统默认（昵称 + 手机号）；数组元素 `{key, required}`，`key` 必须在 `/invite-fields` 白名单内；`username/password` 不可配置 |
| `submit_text`  | ≤32 字，空回退「注册账号」                                                                                         |
| `success_text` | ≤255 字，支持 `{username}` 占位                                                                               |
| `agreement`    | ≤255 字，空则不显示协议勾选                                                                                        |

保存会写审计日志 `admin.invite_brand.update`。

**GET/PUT `/completion-brand`**

```json
{
  "appearance": {
    "logo": "", "title": "资料完善", "welcome": "",
    "theme_color": "#FF6600", "background": "",
    "button_text": "提交资料", "footer_text": ""
  },
  "appearance_effective": {
    "logo": "", "title": "资料完善", "welcome": "",
    "theme_color": "#FF6600", "background": "",
    "button_text": "提交资料", "footer_text": ""
  }
}
```

- 语义：资料补全页的**租户级默认外观**。生效优先级为 码级 `appearance` > 本租户 `completion_appearance` > 邀请品牌字段（存量回退）> 系统内置默认，字段级回退
- `PUT` 只存显式配置项；传 `{}` 或 `null` 表示清除租户级覆盖，回到邀请品牌字段与系统默认
- 合法键 7 个：`logo` / `title` / `welcome` / `theme_color` / `background` / `button_text` / `footer_text`，校验规则与码级 `appearance` 完全一致（非法键忽略、空值删除）
- 校验：`theme_color` 必须 `#RRGGBB`；`background` 为 `#RRGGBB` 或 https 图片 / data URI；图片长度 ≤ 300000（约 220KB）；`title` ≤50、`welcome` ≤100、`button_text` ≤20、`footer_text` ≤100 字
- `GET` 额外返回 `appearance_effective`，即当前合并后的最终生效值，供前端回显
- 保存写审计日志 `admin.completion_brand.update`

**GET `/invite-fields`**

```json
{
  "code": 0,
  "data": {
    "items": [
      { "key": "nickname", "label": "昵称", "type": "text" },
      { "key": "gender", "label": "性别", "type": "select",
        "options": [{ "value": "male", "label": "男" }] },
      { "key": "phone", "label": "手机号", "type": "text" }
    ]
  }
}
```

返回 18 项：资料字段白名单 17 项 + 特殊字段 `phone`。

### 2.9 管理端登录（✅ V\_1.5 新增）

| 方法   | 路径                         | 功能                                                                   |
| ---- | -------------------------- | -------------------------------------------------------------------- |
| POST | `/api/v1/admin/login`      | 管理后台登录（超级管理员或租户管理员），**免 Token**                                      |
| POST | `/api/v1/admin/login-test` | 登录测试：管理员用指定账号密码验证同租户用户能否正常登录，成功返回该用户的 access/refresh Token 与标签（仅排障用） |

请求体：

```json
{ "username": "alice", "password": "******", "tenant_id": 1 }
```

`tenant_id` 为可选参数，仅在完成租户选择后传入。处理规则：

1. 先校验超级管理员环境变量凭据，命中则直接返回超管 Token；
2. 普通账号按 `username` 查询（不同租户允许同名），再按密码收窄候选：
   - 恰好一个账号密码匹配 → 直接登录；
   - 多个租户的**管理员**账号密码匹配 → 返回 HTTP 200、`code=-10204`，`data.tenants` 为可选租户列表，前端展示租户选择后带 `tenant_id` 重新提交；
   - 仅匹配到非管理员账号 → `-10201 非管理员无权登录管理后台`；
   - 密码均不匹配 → `-10105 用户名或密码错误`；
   - 指定了 `tenant_id` 但该租户下无此用户名 → `-10101 用户不存在`。

多租户响应示例：

```json
{
  "code": -10204,
  "message": "该用户名在多个租户中存在，请选择租户后登录",
  "data": {
    "tenants": [
      { "tenant_id": 1, "tenant_name": "乾标" },
      { "tenant_id": 2, "tenant_name": "默认企业" }
    ],
    "request_id": "req-..."
  }
}
```

> OAuth2 授权登录页（`/oauth/login`）**按应用所属租户限定**：发起授权时 `app_id` 已写入会话，登录仅在 `app.tenant_id` 范围内匹配用户名，因此同名用户不会产生歧义（无需租户选择）。同时三重拦截跨租户授权：登录页限定租户、`authorize`/`authorize_confirm` 校验已登录用户与应用同租户、`token_exchange` 校验授权码用户与应用同租户（不通过返回 403 `-10201`）。

**强制改密闭环（V\_1.18）**：

1. 管理员重置用户密码后 `must_change_password=true`，`POST /api/v1/admin/login` 响应 `data.must_change_password=true`；
2. 管理后台前端登录成功后不进入工作台，自动调用 `POST /api/v1/admin/me/password/entry`（body `{"return_url": "/admin-panel/dashboard/"}`）获取平台改密页地址并跳转；已有登录态直接访问任意管理页时，前端守卫同样自动跳转；
3. 改密完成前，管理端 API（`/api/v1/admin/*`）除 `/api/v1/admin/me/password/entry` 外一律返回 HTTP 403、业务码 `-10104`「密码已被管理员重置，请先修改密码」；
4. 改密页按强制模式隐藏原密码输入，提交新密码成功后标志清除，原 Token 立即恢复访问并跳回 `return_url`。

### 2.10 用户组管理（✅ V\_1.9 新增）

| 方法               | 路径                          | 功能                                                      |
| ---------------- | --------------------------- | ------------------------------------------------------- |
| GET/POST         | `/user-groups`              | 组列表（`keyword`/`search`、`status`、`page`、`page_size`）/ 创建 |
| GET/PATCH/DELETE | `/user-groups/<id>`         | 组详情 / 编辑 / 删除                                           |
| GET/PUT          | `/user-groups/<id>/members` | 成员列表（`keyword`、`page`、`page_size`）/ 全量替换成员              |

- 创建入参：`name` 必填（同租户内唯一，重复返回 400）、`code`、`description`、`status`（默认 `true`）
- 列表响应：`items`（含 `id`、`uuid`、`name`、`code`、`description`、`status`、`member_count`、`app_count`）、`total`、`page`、`page_size`；`page_size` 上限 100
- `PATCH` 只改传入字段；未传任何可修改字段返回 400 `-10601`
- `DELETE` 删除组时同时解除其成员与应用的绑定关系
- `PUT members` 全量替换：`{ "user_ids": [1,2] }`，空数组即清空；存在非本租户用户时整批拒绝 400；响应 `{ "group_id", "member_count", "added", "removed" }`
- 成员清单另有公开 API `GET /api/v1/open/user-groups/<id|code>/members`（应用级权限 `user_group:read_members`，无需管理员身份，支持组 ID 或组编码），详见 `API_02_OPEN.md` §3.20

### 2.11 标签管理（✅ V\_1.9 新增）

| 方法     | 路径                  | 功能                                                     |
| ------ | ------------------- | ------------------------------------------------------ |
| GET    | `/tags`             | 标签列表（仅 `status=true`，按 `sort_order`）                   |
| POST   | `/tags/create`      | 创建标签：`name` 必填唯一，`color` 默认 `#1890ff`，`description` 可选 |
| PUT    | `/tags/<id>`        | 编辑标签（`name`、`color`、`description`）                     |
| DELETE | `/tags/<id>/delete` | 删除标签                                                   |

> 标签由租户维护（如「VIP」「测试」），通过 §2.2 的 `/users/<id>/tags` 系列接口绑定到用户。

### 2.12 租户短信配置（✅ V\_1.9 新增）

| 方法      | 路径                        | 功能                                |
| ------- | ------------------------- | --------------------------------- |
| GET/PUT | `/tenant-sms-config`      | 读取 / 保存当前租户短信通道配置                 |
| POST    | `/tenant-sms-config/test` | 发送测试短信（body `{ "phone": "..." }`） |

- 字段：`sms_provider`（`""` 空 / `mock` / `aliyun`）、`sms_access_key_id`、`sms_access_key_secret`、`sms_sign_name`、`sms_template_code`
- `GET` 返回的 `sms_access_key_secret` 脱敏为 `***`；`PUT` 传 `***` 表示不修改原密钥，传空值表示清空
- 测试短信复用租户配置发送，失败返回 500 `-10303`，成功返回 `{ "phone", "message" }`

### 2.13 SaaS 配额与新手引导（✅ V\_1.11 新增）

| 方法  | 路径              | 功能                                     |
| --- | --------------- | -------------------------------------- |
| GET | `/tenant-quota` | 查询当前租户免费版配额与今日用量（应用数、用户数、API 调用量、短信量）  |
| GET | `/onboarding`   | 查询新手引导进度（4 项：创建应用、配置回调/CORS、创建角色、创建用户） |

**`GET /api/v1/admin/tenant-quota`**（需管理员 Token，普通用户 403）

```json
{
  "code": 0,
  "message": "success",
  "data": {
    "apps": {"used": 1, "limit": 3},
    "users": {"used": 12, "limit": 100},
    "daily_api_calls": {"used": 0, "limit": 100000},
    "daily_sms": {"used": 0, "limit": 20},
    "quota_overrides": null
  }
}
```

- 配额取值优先级：租户级 `quota_overrides` > `.env` 平台默认（`SAAS_FREE_MAX_APPS=3`、`SAAS_FREE_MAX_USERS=100`、`SAAS_FREE_DAILY_API_CALLS=100000`、`SAAS_FREE_DAILY_SMS=20`）
- 一期仅对**应用数**（`max_apps`）与**用户数**（`max_users`）做超限拦截；日 API 调用量与日短信量仅统计展示，不拦截租户短信发送

**`GET /api/v1/admin/onboarding`**（需管理员 Token）

```json
{
  "code": 0,
  "message": "success",
  "data": {
    "steps": [
      {"key": "create_app", "title": "创建第一个应用", "completed": true, "action_url": "/admin-panel/applications"},
      {"key": "configure_app_urls", "title": "配置回调地址 / CORS 域名", "completed": false, "action_url": "/admin-panel/applications"},
      {"key": "create_role", "title": "创建角色并绑定权限", "completed": false, "action_url": "/admin-panel/roles"},
      {"key": "create_user", "title": "邀请或创建用户", "completed": false, "action_url": "/admin-panel/users"}
    ],
    "completed_count": 1,
    "total": 4,
    "all_completed": false
  }
}
```

- `create_app`：租户已有至少 1 个应用
- `configure_app_urls`：任一应用的 `callback_urls` 或 `cors_origins` 非空
- `create_role`：存在非内置 `admin` 的角色
- `create_user`：租户用户数大于 1（超出注册管理员本人）

**配额拦截规则**

- 超限统一返回 HTTP 403，业务码 `-11101`，`data` 为 `{"quota_key": "max_apps|max_users", "limit": 上限, "current": 当前数量}`
- 触发拦截的入口：管理端 `POST /applications`、`POST /users`、`POST /users/import`（整批预校验，超限整批不入库）、开放 API 创建用户（`POST /api/v1/open/users`）、邀请注册与审核通过建号、短信/社交/企业微信登录自动建号
- 自动建号超限时阻止新建并返回 `-11101`，**已有用户登录不受影响**
- 租户被超管暂停后，管理端登录、业务登录、存量 Token 访问及开放 API 统一返回 403 `-10205`（`/api/v1/open/token/verify` 仍返回 200 且 `valid=false`）

### 2.14 用户社交绑定管理与合并（✅ V\_1.12 新增）

用于多企业微信应用 / 多企微号场景下，由管理员查看、解绑用户的社交绑定，或在确认归属后将来源用户的社交绑定合并到目标用户。仅可操作当前管理员所属租户内的用户与绑定；跨租户或不存在统一返回 404 `-10602`。

| 方法     | 路径                                             | 功能                      |
| ------ | ---------------------------------------------- | ----------------------- |
| GET    | `/users/<user_id>/social-accounts`             | 查看指定用户的社交绑定列表           |
| DELETE | `/users/<user_id>/social-accounts/<social_id>` | 解绑指定社交绑定                |
| POST   | `/users/<user_id>/merge`                       | 将来源用户社交绑定合并到目标用户并禁用来源用户 |

**查看用户社交绑定** `GET /api/v1/admin/users/<user_id>/social-accounts`

- 用户不存在或不属于当前租户返回 404 `-10602`
- 响应头 `Cache-Control: no-store`
- 出参 `data`：

```json
{
  "user_id": 12,
  "count": 1,
  "social_accounts": [
    {
      "id": 7,
      "provider": "wechat_work",
      "provider_display": "企业微信",
      "open_id": "wwxxxxxxxx:zhangsan",
      "union_id": "",
      "identity_type": "internal",
      "corpid": "wwxxxxxxxx",
      "userid": "zhangsan",
      "openid": "",
      "scope": "snsapi_base",
      "created_at": "2026-12-22T10:00:00"
    }
  ]
}
```

**解绑用户社交绑定** `DELETE /api/v1/admin/users/<user_id>/social-accounts/<social_id>`

- 用户或绑定不存在 / 跨租户返回 404 `-10602`「绑定关系不存在」
- 成功响应 `data`：

```json
{
  "unbound": true,
  "user_id": 12,
  "social_account_id": 7
}
```

- 写入审计：`action=admin.wechat_work.unbind`，`resource_type=social_account`，`resource_id=<social_id>`，详情含 `target_user_id`、`social_account_id`、`provider`、`open_id`、`identity_type`
- 管理员解绑不受「最后登录方式」保护限制（用户自助解绑 `DELETE /api/v1/auth/me/social-accounts/<social_id>` 仍受限制）

**合并用户社交绑定** `POST /api/v1/admin/users/<user_id>/merge`

- 路径 `<user_id>` 为目标用户；请求体：

```json
{
  "source_user_id": 15
}
```

- 规则：
  - `source_user_id` 必填且为正整数，缺失 / 非法返回 400 `-10602`
  - 不能将用户合并到自身（`source_user_id == user_id`）→ 400 `-10602`「不能将用户合并到自身」
  - 来源用户不存在或跨租户 → 404 `-10602`
  - 事务内将来源用户的全部 `SocialAccount` 迁移到目标用户，并禁用来源用户（`status=0`）；不自动迁移密码及其他资料
- 成功响应 `data`：

```json
{
  "merged": true,
  "target_user_id": 12,
  "source_user_id": 15,
  "moved_count": 1,
  "moved_social_account_ids": [9],
  "source_disabled": true,
  "social_accounts": []
}
```

- 写入审计：`action=admin.user.merge`，`resource_type=user`，`resource_id=<target_user_id>`，详情含 `target_user_id`、`source_user_id`、`moved_social_account_ids`、`moved_count`

> 安全约束：用户数据合并必须由管理员显式调用，系统不会自动迁移用户资料或密码（企业微信登录时的手机号 / 登录名匹配仅自动建立社交绑定并登录已有用户）；社交绑定唯一键为 `(tenant, provider, open_id)`，同一企微身份不可绑定同租户多个用户；迁移过程中若发生唯一约束冲突，事务整体回滚。

***

## 3. 文档版本与变更记录

| 版本      | 日期         | 变更说明                                                                                                                                                 |
| ------- | ---------- | ---------------------------------------------------------------------------------------------------------------------------------------------------- |
| V\_1.19 | 2026-12-27 | §2.7 重新新增企业微信绑定码管理接口（`/wechat-work-bind-codes`）：绑定企业微信应用（`app_id`）、单人/多人模式、使用次数与过期控制，用户扫码/点击短链完成绑定并累计 `used_count`；新增审计事件 `admin.wechat_work_bind_code.*` 与 `wecom_bind_code.bind`                                              |
| V\_1.0  | 2026-10-17 | 从原 README 概览拆出独立子文档                                                                                                                                  |
| V\_1.1  | 2026-11-25 | reset-password 改为服务端随机密码（仅响应返回一次+强制改密）；用户序列化加 must\_change\_password；新增 §2.7 邀请码/资料补全码管理与字段白名单接口                                                     |
| V\_1.2  | 2026-11-25 | 应用管理新增注册页三个地址；邀请码支持 `fields` 覆盖与 `app_id` 绑定，序列化加 registration\_mode；新增 §2.8 `invite-brand` / `invite-fields`                                        |
| V\_1.3  | 2026-11-26 | 新增 `completion-brand` 接口（资料补全页租户级默认外观）；明确外观回退链：码级 > 补全页租户默认 > 邀请品牌字段 > 系统默认                                                                          |
| V\_1.4  | 2026-11-26 | 回调地址按用途拆分：`callback_urls` 收窄为 OAuth2 redirect\_uri 白名单；新增 `cors_origins` 管 CORS 与注册页/Webhook 同源信任基准（§2.3）；迁移 0010 自动复制存量 origin                      |
| V\_1.5  | 2026-11-26 | 新增 §2.9 管理端登录：跨租户同名用户按密码收窄候选，多租户命中返回 `-10204` 与候选租户列表，可选择后带 `tenant_id` 重试；OAuth2 登录页同步支持租户选择                                                        |
| V\_1.6  | 2026-11-26 | OAuth2 登录改为按应用所属租户限定（同名不再歧义）；`authorize`、`authorize_confirm`、`token_exchange` 增加用户与应用同租户校验，拦截跨租户授权                                                   |
| V\_1.7  | 2026-11-26 | 租户隔离加固：应用角色绑定的 `role_ids` 校验必须属于当前租户（跨租户返回 400）；管理端中间件对非用户 Token 返回 401                                                                              |
| V\_1.8  | 2026-11-27 | 超管未模拟租户时访问 `/api/v1/admin/*` 返回 403 `-10201`（原为空列表/写入 500）；前端超管访问租户页自动跳转平台概览                                                                         |
| V\_1.9  | 2026-12-10 | 与实现对齐：补齐用户组管理（§2.10）、标签管理（§2.11）、租户短信配置（§2.12）；补用户批量操作、用户标签绑定、导入/导出实际方法；补应用准入组绑定与准入诊断、角色复制、登录测试；明确管理端统一走 `is_staff`/`is_superuser` 校验、不走开放 API 权限项体系 |
| V\_1.11 | 2026-12-20 | 新增 §2.13 免费版配额查询（`/tenant-quota`）、新手引导（`/onboarding`）接口与各建号入口的配额拦截规则（403 `-11101`）；补充租户停用统一返回 `-10205` 说明                                            |
| V\_1.10 | 2026-12-17 | 应用管理新增密码修改页配置字段 `password_change_mode` / `password_change_page_url`，补充校验规则与运行期回退说明                                                                   |
| V\_1.12 | 2026-12-22 | 新增 §2.14 用户社交绑定查看、解绑与合并接口（`/users/<id>/social-accounts`、`/users/<id>/social-accounts/<social_id>`、`/users/<id>/merge`）及审计说明；§2.2 用户管理表格补充对应条目        |
| V\_1.16 | 2026-12-23 | 用户社交绑定对象（§2.14）新增 `union_id` 字段（微信 union\_id，无则为空字符串）                                                                                                |
| V\_1.17 | 2026-12-23 | 应用编辑接口 `PUT /applications/<id>` 新增 `wechat_work_auto_group_ids`（企业微信自动落库用户组），落库用户组按渠道分离；仅企业微信登录自动创建新用户时自动加入所选本租户启用用户组；详情返回该字段，保存校验不存在/禁用/跨租户组        |
| V\_1.21 | 2026-12-27 | 按备案限制清理过时/无效说明：删除 §2.7 企业微信绑定码管理接口（`/wechat-work-bind-codes`）及创建/修改入参、状态语义与审计说明（依赖不可用的托管绑定页 `/wework/bind*`、`/wecom-bind/*`）；§2.2 强制绑定白名单移除 `/api/v1/auth/wechat_work/*`，改为公开绑定与统一回调接口；保留微信绑定码与 `wechat_work_force_bind` 说明 |
| V\_1.22 | 2026-12-28 | 应用配置新增 `wechat_work_login_redirect_uri`（扫码登录 redirect\_uri）与 `wechat_work_bind_redirect_uri`（扫码绑定 redirect\_uri）：支持创建/编辑保存、空字符串清空、`null` 不修改；配置后企微登录/绑定流程优先使用配置值，不再依赖 `callback_urls`，请求可省略 `redirect_uri`（传入须一致）；`callback_urls` 说明更新为 OAuth2 专用、企微仅在未配置时回退兼容 |
| V\_1.20 | 2026-12-27 | 按《系统规则清单》§13.4：§2.7 企业微信绑定码单人码默认 `max_uses=1`、默认 24 小时有效、响应新增 `username_masked`、单人码免登录免二验直接绑定、多人通用码改为先登录 UAIS 再扫码绑定、冲突拒绝提示先解绑；应用配置新增 `wechat_work_force_bind`（强制绑定企业微信）并说明生效范围与白名单        |
| V\_1.18 | 2026-12-24 | §2.9 管理端登录补充强制改密闭环：登录响应 `must_change_password=true` 时前端经 `/api/v1/admin/me/password/entry` 跳转改密页；改密前管理端接口（除入口外）返回 403 `-10104`，改密后原 Token 恢复访问；同步更新 `API_01_AUTH.md` §4 |
| V\_1.15 | 2026-12-22 | 移除企业微信绑定码管理接口（`/wechat-work-bind-codes`）、相关入参/审计说明与「企业微信绑定码」描述；§2.7 仅保留微信绑定码                                                                         |
| V\_1.13 | 2026-12-22 | §2.7 新增企业微信绑定码管理接口（`/wechat-work-bind-codes`）与微信绑定码管理接口说明，统一补充绑定码入参、校验、列表与审计日志规则                                                                     |
