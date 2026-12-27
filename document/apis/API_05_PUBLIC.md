> **文档创建时间**: 2026-11-25 17:50:00
> **最后修改时间**: 2026-12-27 10:00:00
> **当前版本**: V\_1.5
> **适用对象**: 对接本服务的 AI Agent、H5 注册页开发者、接入方前端开发
> **核心目标**: 提供 `/api/v1/public/*` 公开接口（邀请码自助注册、资料补全码、企业微信绑定码、密码修改页、平台开放注册）的完整定义
> **文档简略描述**: V\_1.5 新增 §3C 企业微信绑定码接口（`sms` / `start`）与 `/wecom-bind/<code>`、`/wecom-bind/result` 页面说明，短链扩展企业微信绑定码；V\_1.4 密码修改页在强制改密时免原密码

***

# 公开 API 子文档 `/api/v1/public/`

> AI 对接前请先读本文件。

## 大纲

- [1. 认证与安全](#1-认证与安全)
- [2. 邀请码接口](#2-邀请码接口)
- [3. 资料补全码接口](#3-资料补全码接口)
- [3A. 密码修改页接口](#3a-密码修改页接口)
- [3B. 平台开放注册接口（SaaS）](#3b-平台开放注册接口saas)
- [3C. 企业微信绑定码接口](#3c-企业微信绑定码接口)
- [4. 页面与短链](#4-页面与短链)
- [5. 错误码](#5-错误码)
- [6. 文档版本与变更记录](#6-文档版本与变更记录)

***

## 1. 认证与安全

- 全部接口**无需登录**；凭证为 32 位随机码本身（不可预测），受 IP 限流保护。
- 码校验三重控制：`status`（启用/停用）、`expires_at`（有效期）、`max_uses/used_count`（次数上限）。
- 多人通用补全会话凭证 `session_token` 仅存服务端缓存（10 分钟 TTL），非 JWT。
- 管理端创建码时即返回 `page_url` / `short_url`（域名取创建请求）。
- **跨域（V\_1.1）**：接入方自建注册页可在浏览器直连本组接口。放行 origin 来自启用应用的「回调地址白名单 + 注册页地址 + 成功页地址」，进程内缓存 60 秒；未配置的 origin 预检返回 403。
- **密码修改页（V\_1.2）**：改密票据 `ticket` 为一次性随机串（5 分钟 TTL，服务端缓存），由 `POST /api/v1/auth/me/password/entry` 签发；换取到的 `session_token` 仅存服务端缓存（5 分钟 TTL，非 JWT）。接口响应均带 `Cache-Control: no-store`。

***

## 2. 邀请码接口

### 2.1 邀请码信息 `GET /api/v1/public/invite/<code>`

**出参** `data`:

```json
{
  "require_phone": true,
  "user_type": "external",
  "expires_at": "2026-12-31T23:59:59",
  "remaining_uses": 9,
  "brand": {
    "name": "演示企业",
    "welcome": "欢迎加入演示企业",
    "theme_color": "#0F766E",
    "logo": ""
  },
  "fields": [
    { "key": "username", "label": "用户名", "type": "text", "required": true, "fixed": true },
    { "key": "password", "label": "密码", "type": "password", "required": true, "fixed": true },
    { "key": "real_name", "label": "真实姓名", "type": "text", "required": true },
    { "key": "gender", "label": "性别", "type": "select", "required": false,
      "options": [{ "value": "male", "label": "男" }, { "value": "female", "label": "女" }] }
  ],
  "texts": { "submit": "立即加入", "success": "", "agreement": "我已阅读并同意服务协议" },
  "app": { "name": "某某业务系统" }
}
```

说明：

| 字段                | 说明                                                                                                      |
| ----------------- | ------------------------------------------------------------------------------------------------------- |
| `require_phone`   | 该码配置了手机白名单，注册手机号必须命中                                                                                    |
| `brand`           | 租户级品牌；`name` 未配置时回退租户名称                                                                                 |
| `fields`          | **有效注册字段**（邀请码覆盖 > 租户默认 > 系统默认）：`username/password` 恒在前且 `fixed=true`；启用白名单时 `phone` 强制 `required=true` |
| `fields[].type`   | `text` / `password` / `textarea` / `select`（含 `options`）/ `date`                                        |
| `texts.submit`    | 注册按钮文案，空值回退「注册账号」                                                                                       |
| `texts.success`   | 成功提示，空值使用默认文案，支持 `{username}` 占位                                                                        |
| `texts.agreement` | 协议勾选文案，空则不显示勾选                                                                                          |
| `app`             | 绑定接入应用时返回应用名；内置页模式不返回                                                                                   |

### 2.2 邀请注册 `POST /api/v1/public/invite/<code>/register`

**入参**：按 2.1 返回的 `fields` 提交，键名与 `fields[].key` 一致：

```json
{
  "username": "zhangsan",
  "password": "******",
  "real_name": "张三",
  "gender": "male"
}
```

规则：

- `username`/`password` 必填，密码 ≥ 6 位。
- **字段白名单（V\_1.1）**：提交未配置的字段返回 400 / -10602，`message` 形如「不允许提交的字段: email」。
- **必填校验（V\_1.1）**：缺少必填项返回 400 / -10602，`message` 形如「缺少必填项: 真实姓名」。
- `select` 取值必须在 `options[].value` 内；`date` 格式为 `YYYY-MM-DD`，否则 400。
- 配置白名单时 `phone` 必须命中，否则 403 / -10704。
- 用户名、手机号、邮箱在租户内唯一，冲突返回 400。
- 采集到的字段按归属分流：`User` 字段（昵称/邮箱/头像/手机号）写用户，资料字段（真实姓名/工号/生日等）写 `UserProfile`。
- 成功后 `used_count+1`，达 `max_uses` 自动停用。
- **防刷频控**：
  - 单 IP 每分钟最多 3 次注册**尝试**（含失败，先于码校验计数），超出返回 429 / -10401；
  - 单个邀请码每日最多 20 次**成功**注册（按码隔离），超出返回 429 / -10401；
  - 均可通过环境变量调整：`INVITE_REGISTER_IP_LIMIT_PER_MINUTE`（默认 3）、`INVITE_REGISTER_CODE_DAILY_LIMIT`（默认 20）。

**出参** `data`:

```json
{
  "user_id": 1,
  "username": "zhangsan",
  "redirect_url": "https://biz.example.com/registered?user_id=1&username=zhangsan&ts=1765000000&sign=..."
}
```

- `redirect_url`：仅当邀请码绑定应用且应用配置了「注册成功跳转地址」时返回（同源校验通过才拼接），否则为 `null`。
- 绑定应用且配置了 Webhook 时，服务端会异步投递 `invite.registered` 事件（见接入手册）。

***

## 3. 资料补全码接口

### 3.1 补全码信息 `GET /api/v1/public/profile-completion/<code>`

**出参** `data`（单人模式 single）:

```json
{
  "mode": "single",
  "username": "zhangsan",
  "allow_repeated": false,
  "fields": [ { "name": "real_name", "label": "真实姓名", "type": "text" } ],
  "prefill": { "real_name": null },
  "expires_at": "2026-12-31T23:59:59"
}
```

**出参** `data`（多人通用模式 shared）: 不返回 `prefill`/`allow_repeated`/`username`（须先验证身份）。

- `fields[].type`: `text` / `date` / `select`（含 `options`）/ `textarea`。

### 3.2 发送身份验证码 `POST /api/v1/public/profile-completion/<code>/verify`（仅 shared）

**入参**: `{ "phone": "13800001111" }`

- 必须是本租户内已绑定该手机号的启用用户，否则 404。
- 复用租户短信渠道发送，频控与普通短信一致。

### 3.3 验证码校验签发会话 `POST /api/v1/public/profile-completion/<code>/login`（仅 shared）

**入参**: `{ "phone": "13800001111", "sms_code": "123456" }`

**出参** `data`:

```json
{
  "session_token": "urlsafe-random-token",
  "expires_in": 600,
  "fields": [ ... ],
  "prefill": { ... }
}
```

### 3.4 提交资料补全 `PUT /api/v1/public/profile-completion/<code>/submit`

- **single**：码本身即凭证，直接提交。
- **shared**：必须携带请求头 `X-Completion-Token: <session_token>`，缺失/无效返回 401 / -10705。

**入参**: 仅允许 `fields` 白名单内的字段，例如：

```json
{ "real_name": "张三", "birthday": "1995-01-01", "bio": "..." }
```

- 含未知字段时 400 / -10602。
- single 且 `allow_repeated=false`：提交一次后码自动停用。
- shared：每次提交 `used_count+1`，达 `max_uses` 自动停用，并销毁本次会话。

**出参** `data`: `{ "user_id": 1 }`

***

## 3A. 密码修改页接口

### 3A.1 换取改密会话 `POST /api/v1/public/password-change/exchange`

**入参**:

```json
{ "ticket": "一次性改密票据" }
```

**出参** `data`:

```json
{
  "session_token": "urlsafe-random-token",
  "expires_in": 300,
  "username": "zhangsan",
  "nickname": "张三",
  "app_name": "示例应用",
  "must_change_password": false
}
```

- `ticket` 一次性消费（无论后续校验是否成功均作废），5 分钟有效；无效/过期返回 400 `-10602`
- 不返回任何用户 Token、手机号、密码等敏感信息
- 平台自带页在页面加载后自动调用；应用自定义页应在校验 `ts/sign` 后调用
- `must_change_password=true` 表示强制改密（管理员重置密码后，或企业微信首次自动落库的新用户）：平台自带页会隐藏原密码输入框，用户只需设置新密码；自定义页应据此决定是否要求输入原密码

### 3A.2 提交新密码 `POST /api/v1/public/password-change/submit`

**入参**:

```json
{ "session_token": "...", "old_password": "可选，强制改密时可省略", "new_password": "至少8位" }
```

- `old_password`：普通改密必填；该用户 `must_change_password=true` 时可省略（免原密码），一旦提供仍会校验
- `session_token` 无效/过期/已使用返回 401 `-10706`（改密会话无效或已过期，请重新发起）
- 原密码错误（含非强制改密时未提供原密码）返回 400 `-10602`（message「原密码错误」）；同一会话原密码错误累计 5 次后会话作废并返回 429 `-10401`
- 新密码少于 8 位返回 400 `-10602`
- 成功返回 `{ "code": 0, "message": "success", "data": null }`，同时清除 `must_change_password` 并销毁会话；已签发的用户 Token 无需更换，强制改密拦截立即解除
- 改密成功记录审计日志（`action=auth.password.change`，`detail` 含来源页与 `app_id`）

**平台自带页流程**：

1. 应用调用 `POST /api/v1/auth/me/password/entry` 获取 `url` 并让浏览器跳转；
2. `/password-change?ticket=...` 页面加载后调用 exchange 换取 `session_token`（并 `history.replaceState` 清除地址栏中的 ticket）；`must_change_password=true` 时隐藏原密码输入框；
3. 表单提交调用 submit，成功后提示密码已修改；用户原 Token 保持有效，可直接返回原页面继续业务。

**应用自定义页流程**：

1. 应用后台将「密码修改页模式」设为「应用自定义」并填写地址（需与 `cors_origins` 同源）；
2. 浏览器被跳转至 `{password_change_page_url}?ticket=...&ts=...&sign=...`，接入方服务端校验 `ts` 时效（建议 5 分钟）与 `sign = HMAC_SHA256(app_secret, "{ticket}.{ts}")` 前 32 位；
3. 页面调用 exchange 换取 `session_token`（仅在内存保存，不放 URL/不写日志），再调用 submit 完成改密。

***

## 3B. 平台开放注册接口（SaaS）

面向租户自助注册（公开注册页 `/signup`），与邀请注册（`/invite/<code>`）**并存互不影响**。私有部署默认 `SAAS_SIGNUP_ENABLED=False`，关闭时所有注册写接口返回 403 `-11001`。

### 3B.1 获取注册配置

`GET /api/v1/public/platform/signup-config`（无需登录，响应带 `Cache-Control: no-store`）

```json
{
  "code": 0,
  "message": "success",
  "data": {
    "enabled": true,
    "channels": ["email", "sms"],
    "email_required": true,
    "phone_verification_required": true,
    "terms_version": "v1.0",
    "terms_url": "/terms",
    "privacy_url": "/privacy",
    "password_policy": {"min_length": 8, "require_digit": false, "require_upper": false},
    "slug_pattern": "^[a-z0-9][a-z0-9-]{1,30}[a-z0-9]$",
    "captcha_enabled": false,
    "code_ttl": 600,
    "code_cooldown": 60
  }
}
```

- `enabled`：`SAAS_SIGNUP_ENABLED=True` 且 `SAAS_SIGNUP_CHANNELS` 含 `email` 且平台邮件服务可用时为 `true`
- `phone_verification_required`：`SAAS_SIGNUP_CHANNELS` 含 `sms`（平台短信可用）时为 `true`，此时注册页要求手机号验证码；否则仍必填手机号，但只做 11 位中国大陆手机号格式校验、不发短信、不校验归属与唯一性
- `channels` 由 `.env` 的 `SAAS_SIGNUP_CHANNELS` 决定（默认 `email`），未就绪的通道自动剔除
- 一期 `captcha_enabled` 恒为 `false`（`SAAS_SIGNUP_CAPTCHA_ENABLED=False`）

### 3B.2 检查租户标识（slug）是否可用

`GET /api/v1/public/platform/signup/check-slug?slug=<slug>`

```json
{"code": 0, "message": "success", "data": {"available": true, "reason": ""}}
```

- slug 规则：3\~32 位小写字母、数字或连字符，不能以连字符开头或结尾，不能为系统保留字，不能与已有租户重复
- 不可用时 `available=false`，`reason` 为具体原因

### 3B.3 发送注册验证码

`POST /api/v1/public/platform/signup/code`

| 字段             | 类型     | 必填 | 说明                                                             |
| -------------- | ------ | -- | -------------------------------------------------------------- |
| channel        | string | 是  | `email` 或 `sms`；`sms` 需平台短信已配置且 `SAAS_SIGNUP_CHANNELS` 含 `sms` |
| target         | string | 是  | 邮箱地址或 11 位中国大陆手机号                                              |
| captcha\_token | string | 否  | 人机验证令牌（一期 `SAAS_SIGNUP_CAPTCHA_ENABLED=False` 时忽略）             |

成功响应：

```json
{"code": 0, "message": "success", "data": {"expires_in": 600, "cooldown": 60, "channel": "email"}}
```

限制（全部 `.env` 可配）：

- 同目标冷却 `SAAS_SIGNUP_CODE_COOLDOWN_SECONDS`（默认 60 秒）
- 同目标每日上限 `SAAS_SIGNUP_CODE_DAILY_LIMIT`（默认 10 次，邮箱/短信分别计数）
- 同 IP 每小时上限 `SAAS_SIGNUP_CODE_IP_HOURLY_LIMIT`（默认 10 次，每通道分别计数）
- 平台注册短信日总量闸门 `SAAS_SIGNUP_DAILY_SMS_TOTAL`（默认 1000 条，仅 `channel=sms`）
- 验证码 6 位数字，有效期 `SAAS_SIGNUP_CODE_TTL_SECONDS`（默认 600 秒），同目标同通道仅最新一条有效；连续错误 5 次作废；发送与应用错误分别返回 `-11004` / `-10401`（429）

### 3B.4 提交注册（自助开通租户）

`POST /api/v1/public/platform/signup`（成功返回 201，响应带 `Cache-Control: no-store` 且自动登录）

| 字段            | 类型      | 必填   | 说明                                                                  |
| ------------- | ------- | ---- | ------------------------------------------------------------------- |
| tenant\_name  | string  | 是    | 企业/团队名称，2\~64 字符，不能含 HTML 标签                                        |
| slug          | string  | 是    | 租户标识，可填写（前端默认由租户名生成、可修改、实时检查）                                       |
| username      | string  | 是    | 管理员用户名，3\~32 位字母、数字或下划线，平台内唯一（不能与已有 staff/superuser 重名）             |
| email         | string  | 是    | 联系邮箱，必填；每个邮箱只能自助注册 1 个租户                                            |
| email\_code   | string  | 是    | 邮箱验证码（恒必填）                                                          |
| phone         | string  | 是    | 联系手机号，恒必填（11 位中国大陆手机号）；写入租户联系手机号与管理员手机号                             |
| phone\_code   | string  | 条件必填 | 仅 `phone_verification_required=true` 时必填；平台短信不可用时可传空                |
| password      | string  | 是    | 管理员密码，遵循 `password_policy`                                          |
| agreed\_terms | boolean | 是    | 必须为 `true`（同意用户协议与隐私政策，协议版本由 `PLATFORM_TERMS_VERSION` 决定，默认 `v1.0`） |

成功响应（自动登录，可直接用于管理端）：

```json
{
  "code": 0,
  "message": "success",
  "data": {
    "access_token": "...",
    "refresh_token": "...",
    "tenant": {"id": 1, "uuid": "...", "name": "示例团队", "slug": "demo-team"},
    "admin": {"user_id": 10, "username": "owner"},
    "is_staff": true,
    "is_superuser": false,
    "is_superadmin": false,
    "tenant_id": 1,
    "tenant_name": "示例团队",
    "username": "owner",
    "nickname": "owner",
    "user_type": "internal"
  }
}
```

业务规则：

- 新租户 `source="self_service"`，默认无应用、无业务套餐限制；免费版配额由 `.env` 配置（`SAAS_FREE_MAX_APPS=3`、`SAAS_FREE_MAX_USERS=100`、`SAAS_FREE_DAILY_API_CALLS=100000`、`SAAS_FREE_DAILY_SMS=20`），一期仅拦截应用数与用户数超限（403 `-11101`，`data` 含 `quota_key`、`limit`、`current`）
- 邮箱唯一性：同邮箱已有 `self_service` 租户 → `-11006`；手机号唯一性仅在短信验证可用时校验
- 管理员用户名占用 → `-11007`；slug 保留字/已占用 → `-11005`
- 同 IP 每日成功注册上限 `SAAS_SIGNUP_IP_DAILY_LIMIT`（默认 5）→ 429 `-10401`
- 注册成功后自动签发管理端登录 token，前端直接进入 `/admin-panel/dashboard/`；不自动创建默认应用
- 租户停用后其全部登录入口、存量 token、开放 API（除 `/api/v1/open/token/verify` 返回 `valid=false`）统一返回 403 `-10205`

***

## 3C. 企业微信绑定码接口

管理员在管理后台「凭证码中心」生成企业微信绑定码后，用户扫码或点击短链 `/s/<short_code>` → 302 到 `/wecom-bind/<code>`：

- `mode=single`（单人绑定）：打开 `/wecom-bind/<code>` 即校验码并签发绑定票据，302 跳 `/wework/bind?ticket=...`，沿用既有密码/短信二次验证流程后完成企业微信授权绑定。
- `mode=shared`（多人通用）：打开 `/wecom-bind/<code>` 渲染手机号身份验证页，经短信验证身份后签发「已预验证」绑定票据并跳转 `/wework/bind?ticket=...` 确认授权。
- 授权回调由既有企业微信托管绑定通道 `/wework/bind/callback` 处理，绑定成功后 302 到 `/wecom-bind/result?wework_bind=success...` 结果页。
- 绑定票据场景按 `User-Agent` 自动选择：含 `wxwork`（企业微信客户端内打开）用 `oauth`，否则用 `qr`（电脑浏览器扫码）。

### 3C.1 发送身份验证短信 `POST /api/v1/public/wecom-bind/<code>/sms`

仅 `mode=shared` 可用；`mode=single` 返回 400 `-10602`「单人绑定码无需身份验证」。

请求体：

```json
{ "phone": "13800001111" }
```

- 校验绑定码有效（无效/停用 `-10701`、过期 `-10702`、次数用尽 `-10703`）、应用企业微信配置可用（否则 400 `-10801` / `-10805`）。
- 手机号格式错误返回 400 `-10602`；手机号在本租户启用用户中不存在返回 404 `-10101`「该手机号未匹配到本企业用户」。
- 短信缓存键 `sms:wb:{code}:{phone}`，沿用短信发送的冷却与 IP 限流规则（见规则清单 §9.1）。
- 成功响应 `data: { "phone": "13800001111" }`。

### 3C.2 验证身份并获取绑定入口 `POST /api/v1/public/wecom-bind/<code>/start`

仅 `mode=shared` 可用。

请求体：

```json
{ "phone": "13800001111", "sms_code": "123456" }
```

- 验证码错误 `-10301`、已过期 `-10302`；验证通过后一次性消费验证码。
- 成功后按绑定码关联的企业微信应用签发绑定票据（`verification_method=sms`、已标记完成短信验证），返回：

```json
{
  "bind_url": "https://uais.example.com/wework/bind?ticket=ww_bind_xxxxxxxx",
  "expires_in": 900,
  "scene": "oauth"
}
```

- 前端直接跳转 `bind_url`；票据 15 分钟内一次性有效，完成或过期后需重新验证。

***

## 4. 页面与短链

| 路径                            | 说明                                                                                                                                  |
| ----------------------------- | ----------------------------------------------------------------------------------------------------------------------------------- |
| `/invite/<code>`              | 邀请注册页：邀请码**未绑定应用**时渲染 UAIS 内置页；**绑定应用**时 302 跳转到接入方注册页                                                                              |
| `/profile-completion/<code>`  | 资料补全页（single 直填；shared 手机号 → 3.2 → 3.3 → 3.4）                                                                                       |
| `/password-change?ticket=...` | 平台自带密码修改页；带 `Cache-Control: no-store`、`Referrer-Policy: no-referrer`                                                                |
| `/signup`                     | 租户公开注册页（独立页面，与 `/invite/<code>` 邀请注册页并存互不影响）；按 `signup-config` 渲染，关闭时显示不可注册提示                                                       |
| `/terms`、`/privacy`           | 用户协议 / 隐私政策占位模板页，显示当前协议版本（`PLATFORM_TERMS_VERSION`）                                                                                 |
| `/s/<short_code>`             | 短链：命中邀请码且绑定应用 → 302 到接入方注册页；未绑定 → 302 到 `/invite/<code>`；命中补全码 → 302 到补全页；命中企业微信绑定码 → 302 到 `/wecom-bind/<code>`；无效返回 404           |
| `/wecom-bind/<code>`          | 企业微信绑定入口：单人码校验后直接 302 到 `/wework/bind?ticket=...`；多人通用码渲染手机号短信身份验证页；码无效/过期/用尽渲染失败结果页                                                |
| `/wecom-bind/result`          | 企业微信绑定结果页：读取 `wework_bind`、`already_bound`、`wework_bind_message` 展示成功/失败；带 `Cache-Control: no-store`、`Referrer-Policy: no-referrer` |

**接入方注册页跳转参数（V\_1.1）**：

```
302 → {registration_page_url}?code={code}&ts={unix_ts}&sign={hmac}
```

- `sign = HMAC_SHA256(app_secret, "{code}.{ts}")` 取前 32 位十六进制，建议接入方校验 5 分钟时效。
- 签名仅用于来源风控，邀请码本身才是唯一凭证。
- 应用未配置注册页地址或地址校验不通过（非同源/内网）时，自动回退渲染内置页。

***

## 5. 错误码

| code   | 含义                           | HTTP |
| ------ | ---------------------------- | ---- |
| -10701 | 码无效或已停用                      | 400  |
| -10702 | 码已过期                         | 400  |
| -10703 | 使用次数已达上限                     | 400  |
| -10704 | 手机号不在邀请码白名单内                 | 403  |
| -10705 | 补全会话无效或已过期                   | 401  |
| -10706 | 改密会话无效或已过期                   | 401  |
| -10401 | 请求过于频繁（注册防刷限流 / 改密原密码错误次数超限） | 429  |
| -10602 | 参数不合法 / 未配置字段 / 缺少必填项        | 400  |
| -10601 | 缺少必填参数                       | 400  |
| -10101 | 用户不存在（手机号未匹配本企业用户）           | 404  |
| -11001 | 平台开放注册未开启                    | 403  |
| -11002 | 验证码错误                        | 400  |
| -11003 | 验证码已过期，请重新获取                 | 400  |
| -11004 | 验证码发送失败，请稍后重试                | 400  |
| -11005 | 租户标识不可用（保留字或已占用）             | 400  |
| -11006 | 该邮箱或手机号已注册过租户                | 400  |
| -11007 | 管理员用户名已被占用                   | 400  |
| -10205 | 租户已停用，请联系管理员                 | 403  |
| -11101 | 已达免费版配额上限                    | 403  |

***

## 6. 文档版本与变更记录

| 版本     | 日期         | 变更说明                                                                                                                                    |
| ------ | ---------- | --------------------------------------------------------------------------------------------------------------------------------------- |
| V\_1.5 | 2026-12-27 | 新增 §3C 企业微信绑定码接口（`POST /api/v1/public/wecom-bind/<code>/sms`、`/start`）与 `/wecom-bind/<code>`、`/wecom-bind/result` 页面说明；短链支持企业微信绑定码      |
| V\_1.4 | 2026-12-23 | 密码修改页支持强制改密免原密码：`must_change_password=true` 时 `submit` 的 `old_password` 可省略（提供则仍校验）、平台自带页隐藏原密码输入；改密后原用户 Token 直接恢复使用；更正自带页流程说明          |
| V\_1.3 | 2026-12-20 | 新增 §3B 平台开放注册接口（signup-config / check-slug / code / signup）与 `/signup`、`/terms`、`/privacy` 页面说明；补充错误码 `-11001~-11007`、`-10205`、`-11101` |
| V\_1.2 | 2026-12-17 | 新增 §3A 密码修改页接口（exchange / submit）与 `/password-change` 页面说明；新增错误码 `-10706`                                                               |
| V\_1.1 | 2026-11-25 | 邀请信息新增 `brand / fields / texts / app`；注册接口按配置校验字段并返回 `redirect_url`；短链支持 302 到接入方注册页（含 `code/ts/sign`）；补充跨域放行规则                         |
| V\_1.0 | 2026-11-25 | 首版：邀请码自助注册、资料补全码（单人/多人通用、allow\_repeated 可重复配置）、短链与页面路由                                                                                 |
