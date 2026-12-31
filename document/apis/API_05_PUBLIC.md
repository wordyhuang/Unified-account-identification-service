> **文档创建时间**: 2026-11-25 17:50:00
> **最后修改时间**: 2026-12-29 16:00:00
> **当前版本**: V\_1.16
> **适用对象**: 对接本服务的 AI Agent、H5 注册页开发者、接入方前端开发
> **核心目标**: 提供 `/api/v1/public/*` 公开接口（邀请码自助注册、资料补全码、企业微信登录账号选择、企业微信自助绑定身份确认、密码修改页、平台开放注册）的完整定义
> **文档简略描述**: V\_1.16 绑定成功提示后跳转：自助绑定确认页确认成功后先切换为 UAIS 成功提示态（「绑定成功」+ 绑定结果/手机号导入说明 +「即将跳转回应用，请稍候…」+「继续前往」按钮），再在约 2 秒后自动跳转 `redirect_url`，不再收到成功响应即裸跳转。V\_1.15 企业微信绑定导入手机号：绑定成功时若目标账号未填写手机号且允许导入（默认勾选），将企业微信手机号导入为账号手机号；自助绑定确认页在目标账号未填手机号且已获取企微手机号时展示「导入企业微信手机号」勾选项（默认勾选），确认接口新增可选 `import_phone`（bool，默认 `true`，传 `false` 不导入），响应新增 `phone_imported`；账号已有手机号不覆盖，同租户手机号冲突时跳过导入不阻断绑定。V\_1.14 账号选择页体验优化：`wechat_work_identity.name` 改为取企业微信详情姓名，获取不到时返回空字符串（不再回退为身份 ID），页面只在能获取姓名时展示身份信息（姓名 + 企业名称），不展示部门编号/CorpID 等 ID 信息；账号选择页「我有账号 / 我没有账号」两个选项默认均不高亮、不展开任何表单，选择选项后隐藏选项列表并展示带标题和返回按钮的对应表单面板。V\_1.13 用户端文案与展示优化：绑定冲突文案去掉 CorpID 等技术术语，统一提示「请联系管理员解绑」；账号选择页只展示精简说明与待绑定身份，待绑定企业微信资料新增 `corp_name`（企业微信所属公司名称）用于展示，不再展示 CorpID；绑定确认页增加所属企业名称展示；服务端 POST 绑定回调失败时 `redirect_url` 改为 UAIS 错误提示页 `/wecom-bind/error?token=...`。V\_1.12 多企业微信绑定规则调整：同一 UAIS 用户可绑定多个不同 CorpID 的企业微信身份；仅当目标账号在当前应用同一 CorpID 下已绑定其他企业微信身份时返回 409 `-10804`「该账号在当前企业（CorpID 相同）下已绑定其他企业微信身份，请先解绑后再绑定」，跨 CorpID 绑定允许并保留原绑定。V\_1.11 确认页与确认接口对确认阶段记录失效给出具体原因提示（应用已禁用/企业微信登录已关闭/租户已停用/绑定账号不存在或不属于当前应用租户/账号已被禁用），GET 确认页返回 403 错误页、POST 确认接口返回 403 对应错误码且不返回 `redirect_url`；绑定码入口补充所属租户停用、单人绑定码账号不属于绑定码租户、企业微信应用与绑定码租户不匹配的校验提示（UAIS 结果页展示）。V\_1.10 自助绑定确认页取消/失败均留在本页提示，确认接口取消与失败响应不再返回 `redirect_url`（仅确认成功返回 `redirect_url` 回跳接入端）；补充确认页绑定冲突（含 CorpID 不匹配）与账号校验失败提示说明。V\_1.9 安全审计整改：新增 §3D 企业微信自助绑定身份确认页 `/wecom-bind/confirm` 与确认接口 `POST /api/v1/public/wecom-bind/confirm`；3C.2/3C.3 成功回跳 `redirect_url` 改为一次性 `exchange_code`（不再携带 Token，须调用 `POST /api/v1/wework/public/token_exchanges` 换取）；3C.5 未注册手机号与验证码错误统一返回 `-10301`；V\_1.8 按备案限制清理过时/无效说明；§3C 对接统一回调（GET 302 下发 `uais_wecom_pending` Cookie / POST JSON 返回 `choice_url`），3C.1 返回 `wechat_work_identity` 待绑定企微身份，3C.2/3C.3/3C.5 要求 `confirm_bind=true` 显式确认

***

# 公开 API 子文档 `/api/v1/public/`

> AI 对接前请先读本文件。

## 大纲

- [1. 认证与安全](#1-认证与安全)
- [2. 邀请码接口](#2-邀请码接口)
- [3. 资料补全码接口](#3-资料补全码接口)
- [3A. 密码修改页接口](#3a-密码修改页接口)
- [3B. 平台开放注册接口（SaaS）](#3b-平台开放注册接口saas)
- [3C. 企业微信登录账号选择接口](#3c-企业微信登录账号选择接口)
- [3D. 企业微信自助绑定身份确认接口](#3d-企业微信自助绑定身份确认接口)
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

## 3C. 企业微信登录账号选择接口

企业微信扫码 / 企微一键登录时，若该企业微信身份尚未绑定 UAIS 账号，不再自动匹配或自动建号：统一回调 `GET /api/v1/wework/self_hosted/callback` 302 到 `/wecom-login/choice?token=<pending_token>`，`POST` JSON 变体返回 `status=need_account_choice` + `pending_token` + `choice_url`。用户在页面选择「我有账号」或「我没有账号」，通过以下接口完成并回跳（规则见《系统规则清单》§13.4、接口见 [API\_06\_WEWORK.md](./API_06_WEWORK.md) §2.3）。

临时凭证 `pending_token` 一次性有效、默认 600 秒过期；完成或过期后失效。GET 统一回调在 302 到 `/wecom-login/choice` 时同时下发 HttpOnly Cookie `uais_wecom_pending`（`SameSite=Lax`、`Path=/`、`Secure` 随请求协议、600 秒），将凭证绑定到发起企业微信登录的浏览器：其他浏览器打开链接时以下接口统一返回 403 `-10602`「请在发起企业微信登录的同一浏览器中完成操作，或重新使用企业微信登录」。POST JSON 变体（服务端转发）不下发该 Cookie，依赖页面展示待绑定企业微信身份并显式确认。以下接口响应均带 `Cache-Control: no-store`、`Pragma: no-cache`、`Referrer-Policy: no-referrer`。

### 3C.1 查询账号选择信息 `GET /api/v1/public/wecom-login/<token>`

返回 `data`：

```json
{
  "app_name": "示例应用",
  "tenant_name": "示例企业",
  "suggested_username": "zhangsan",
  "wechat_work_identity": {
    "name": "张三",
    "avatar": "https://wx.qlogo.cn/...",
    "department": "研发部",
    "corp_name": "示例科技有限公司",
    "corpid": "ww123456"
  },
  "wechat_work_force_bind": false,
  "expires_in": 582
}
```

- `suggested_username` 为按企业微信 `userid`/`openid` 生成的系统建议用户名（同租户冲突时自动追加后缀，长度不超过 64）。
- `wechat_work_identity` 为待绑定的企业微信身份：`name` 取详情姓名（获取失败时为空字符串，**不再回退为身份 ID**）、`department` 为部门信息（接口兼容保留，用户页面不展示）、`corp_name` 取企业微信所属公司名称（获取失败时为空字符串，不阻断登录）、`corpid` 为应用企业 ID（仅保留给需要区分的调用方，用户页面不展示）；页面展示身份时只显示姓名与所属公司名称（`name` 缺失时隐藏身份信息区，不展示任何 ID/部门编号），并要求用户显式确认后才能绑定。账号选择页「我有账号 / 我没有账号」默认均不选中/不高亮，选择后再隐藏选项列表并展示对应表单面板。
- 凭证无效/过期/应用已停用或已关闭企业微信登录时返回 400 `-10602`；浏览器与待绑定凭证不匹配时返回 403 `-10602`。

### 3C.2 我有账号：账号密码登录并绑定 `POST /api/v1/public/wecom-login/<token>/login`

请求体：

```json
{ "account": "zhangsan 或 13800001111", "password": "your_password", "confirm_bind": true }
```

- 未显式确认绑定（`confirm_bind` 非 `true`）返回 400 `-10602`「请先确认要绑定的企业微信身份」，不消耗凭证。
- 账号或密码错误统一返回 400 `-10602`「账号或密码错误」，不消耗凭证。
- 目标账号在当前应用同一 CorpID 下已绑定其他企业微信身份时返回 409 `-10804`「该账号在当前企业已绑定其他企业微信身份，请联系管理员解绑后再绑定」（用户文案不出现 CorpID 等技术术语），凭证保留可重试；目标账号仅绑定了其他 CorpID 的企业微信身份时可继续新增当前企业绑定。
- 成功响应 `data: { "redirect_url": "https://app.example.com/callback?exchange_code=<一次性交换码>&state=<业务state>", "user": {...} }`（`redirect_url` 只带一次性 `exchange_code`，**不再携带 Token**；接入端凭 `app_key` + 请求体 `code`（值为 `exchange_code`）调用 `POST /api/v1/wework/public/token_exchanges` 换取 `access_token`/`refresh_token` 等结果，见 [API\_06\_WEWORK.md](./API_06_WEWORK.md) §2.4），并清除 `uais_wecom_pending` Cookie。

### 3C.3 我没有账号：设置密码并新建账号绑定 `POST /api/v1/public/wecom-login/<token>/new-account`

请求体：

```json
{ "password": "NewPass1234", "confirm_password": "NewPass1234", "confirm_bind": true }
```

- 未显式确认绑定返回 400 `-10602`「请先确认要绑定的企业微信身份」。
- 两次密码不一致返回 400 `-10602`「两次输入的密码不一致」；密码须符合当前平台密码策略（长度、数字、大写字母要求），否则 400 `-10602`。
- 按现有账号落库规则创建用户并绑定企业微信身份：`username` 取系统生成的建议用户名，`nickname`/`phone`/`email`/`department`/`avatar` 取企业微信映射字段，`user_type` 取企业微信身份类型（`internal`/`external`），并应用应用配置的「企业微信自动落库用户组」。新建用户 `must_change_password=false`。
- 企业微信身份已绑定其他账号时返回 409 `-10804`「该企业微信身份已绑定其他账号，请联系管理员解绑后再绑定」。
- 成功响应同 3C.2（`created_new_user=true`），并写 `wechat_work.bind`、`wechat_work.login` 审计。

### 3C.4 我有账号：发送登录短信 `POST /api/v1/public/wecom-login/<token>/sms/send`

请求体 `{ "phone": "13800001111" }`。手机号未匹配本租户启用用户时不发送但统一返回 `data: { "sent": true }`；短信缓存键 `sms:wl:{pending_id}:{phone}`。

### 3C.5 我有账号：短信验证码登录并绑定 `POST /api/v1/public/wecom-login/<token>/sms/verify`

请求体 `{ "phone": "13800001111", "code": "123456", "confirm_bind": true }`。未显式确认绑定返回 400 `-10602`「请先确认要绑定的企业微信身份」；验证码错误 `-10301`、已过期 `-10302`；未注册手机号与验证码错误统一返回 `-10301`（不泄露手机号是否注册）；成功响应同 3C.2（`created_new_user=false`）。

## 3D. 企业微信自助绑定身份确认接口

自助绑定（`/api/v1/wework/public/bind_sessions` → 统一回调）获取到企业微信身份后不直接落库，而是 302 到确认页或由 POST JSON 返回 `confirm_url`，用户须核对身份并显式确认后才完成绑定（防扫码身份劫持）。

### 3D.1 确认页 `GET /wecom-bind/confirm?token=<确认令牌>`

展示应用名称、企业微信所属企业名称（已获取时显示 `corp_name`）、脱敏后的企业微信身份与脱敏后的目标 UAIS 账号，提供「确认绑定」「取消」操作；目标账号未填写手机号且已获取企业微信手机号时，额外展示「导入企业微信手机号（脱敏手机号）」勾选项，默认勾选，取消勾选则确认绑定后不导入；响应带 `Cache-Control: no-store`、`Referrer-Policy: no-referrer`。确认成功后页面先切换为成功提示态（「绑定成功」+ 绑定结果/手机号导入说明 +「即将跳转回应用，请稍候…」+「继续前往」按钮），约 2 秒后自动跳转 `redirect_url`（点击「继续前往」立即跳转）。令牌无效/已过期/已使用时返回 400 错误页并提示重新发起绑定；令牌有效但待确认记录状态失效（应用已禁用/企业微信登录已关闭/租户已停用/绑定账号不存在或不属于当前应用租户/账号已被禁用）时返回 403 错误页并展示具体原因（「绑定未完成」）。

### 3D.2 确认/取消绑定 `POST /api/v1/public/wecom-bind/confirm`

请求体：`{ "token": "<确认令牌>", "action": "confirm", "import_phone": true }`（`action` 可选，默认 `confirm`，取消传 `"cancel"`；`import_phone` 可选 bool，默认 `true`，传 `false` 不导入企业微信手机号，非布尔值返回 400 `-10602`）。

- 确认令牌一次性、300 秒有效，确认/取消/失败后均不可重放。
- 确认成功返回 `data: { "status": "bound", "wework_bind": "success", "bound": true, "already_bound": false, "phone_imported": true, "social_account": {...}, "user": {...}, "redirect_url": "https://app.example.com/callback?wework_bind=success&already_bound=false&state=..." }`，并写 `wechat_work.bind` 审计（`detail.phone_imported` 标识本次是否导入手机号）。绑定成功时若目标账号未填写手机号且 `import_phone=true`，将企业微信手机号导入为账号手机号；账号已有手机号不覆盖；同租户其他账号已占用该手机号时跳过导入但不阻断绑定（`phone_imported=false`）。确认页收到成功响应后先展示「绑定成功」提示（含已绑定无需重复绑定 / 已同步导入手机号说明）再按 `redirect_url` 跳转。
- 取消返回 `data: { "status": "cancelled", "message": "已取消绑定，请返回应用重新发起绑定" }`；**不返回 `redirect_url`**，确认页停留在 UAIS 显示取消提示，不跳转接入端。
- 确认失败返回对应 HTTP 状态、错误码与 `message`：绑定冲突 409 `-10804`（企业微信身份已绑定其他账号时提示「该企业微信身份已绑定其他账号，请联系管理员解绑后再绑定」/ 目标账号在当前应用同一 CorpID 下已绑定其他企业微信身份时提示「该账号在当前企业已绑定其他企业微信身份，请联系管理员解绑后再绑定」；用户文案不出现技术术语；不同 CorpID 绑定不冲突）、账号或应用状态异常 403（账号已被禁用 `-10102`、绑定账号不属于当前应用租户 `-10103`、租户已停用 `-10205`、应用已禁用 `-10502`、企业微信登录已关闭 `-10805`）、企微 API 失败 502 `-10802`、内部错误 500 `-10901`；**失败响应不返回 `redirect_url`**，确认页直接显示「绑定未完成」与具体原因，不跳转接入端；令牌无效/过期/已使用返回 400 `-10602` 并停留在确认页提示。

***

## 4. 页面与短链

| 路径                            | 说明                                                                                                                                  |
| ----------------------------- | ----------------------------------------------------------------------------------------------------------------------------------- |
| `/invite/<code>`              | 邀请注册页：邀请码**未绑定应用**时渲染 UAIS 内置页；**绑定应用**时 302 跳转到接入方注册页                                                                              |
| `/profile-completion/<code>`  | 资料补全页（single 直填；shared 手机号 → 3.2 → 3.3 → 3.4）                                                                                       |
| `/password-change?ticket=...` | 平台自带密码修改页；带 `Cache-Control: no-store`、`Referrer-Policy: no-referrer`                                                                |
| `/signup`                     | 租户公开注册页（独立页面，与 `/invite/<code>` 邀请注册页并存互不影响）；按 `signup-config` 渲染，关闭时显示不可注册提示                                                       |
| `/terms`、`/privacy`           | 用户协议 / 隐私政策占位模板页，显示当前协议版本（`PLATFORM_TERMS_VERSION`）                                                                                 |
| `/s/<short_code>`             | 短链：命中邀请码且绑定应用 → 302 到接入方注册页；未绑定 → 302 到 `/invite/<code>`；命中补全码 → 302 到补全页；无效返回 404           |
| `/wecom-login/choice`         | 企业微信登录未绑定账号选择页：`?token=<pending_token>`，只展示精简说明、待绑定企业微信身份（姓名/部门/企业公司名称，不展示应用、租户与 CorpID）与显式确认勾选、「我有账号」（账号密码 / 短信验证码登录后绑定）与「我没有账号」（展示系统生成用户名并设置密码新建绑定），完成后跳转 `redirect_url`；带 `Cache-Control: no-store`、`Referrer-Policy: no-referrer` |
| `/wecom-bind/confirm`         | 企业微信自助绑定身份确认页：`?token=<确认令牌>`，展示应用名称、所属企业名称、脱敏后的企业微信身份与目标账号；目标账号未填手机号且已获取企微手机号时提供「导入企业微信手机号」勾选项（默认勾选）；用户显式确认后才完成绑定；确认成功先在页内展示「绑定成功」提示，约 2 秒后自动跳转（或点击「继续前往」）回接入端；取消/过期/失败均在页内提示（「绑定未完成」）；带 `Cache-Control: no-store`、`Referrer-Policy: no-referrer` |
| `/wecom-bind/error`           | 企业微信绑定中断错误提示页：`?token=<签名令牌>`，供服务端 POST 绑定回调失败时作为 UAIS 侧提示页跳转，展示具体失败原因与联系管理员解绑指引；签名 600 秒有效，不跳转接入端 |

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
| -10801 | 企业微信应用未配置                    | 400  |
| -10804 | 企业微信绑定冲突（已绑定其他账号/同企业已绑定其他企业微信，需联系管理员解绑） | 409  |
| -10805 | 企业微信登录已关闭                    | 403  |
| -10301 | 短信验证码错误                      | 400  |
| -10302 | 短信验证码已过期                     | 400  |
| -10002 | 登录凭证无效或已过期                       | 401  |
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
| V\_1.16 | 2026-12-29 | 绑定成功先提示后跳转：自助绑定确认页确认成功后先切换为「绑定成功」提示态（含已绑定无需重复绑定 / 已同步导入手机号说明、即将跳转提示与「继续前往」按钮），约 2 秒后自动跳转 `redirect_url`；同步 §3D.1、§3D.2、§4 |
| V\_1.15 | 2026-12-29 | 企业微信绑定导入手机号：确认页在目标账号未填手机号且已获取企微手机号时展示「导入企业微信手机号」勾选项（默认勾选）；确认接口新增可选 `import_phone`（bool，默认 `true`），确认成功响应与 `wechat_work.bind` 审计新增 `phone_imported`；目标账号已有手机号不覆盖，同租户手机号冲突时跳过导入不阻断绑定；同步 §3D.1、§3D.2、§4 |
| V\_1.14 | 2026-12-29 | 账号选择页体验优化：`wechat_work_identity.name` 改为取详情姓名，获取不到时返回空字符串（不再回退为身份 ID）；页面仅在能获取姓名时展示姓名 + 企业名称，不展示部门编号/CorpID 等 ID；两个选项默认不高亮、不展开表单，选择后隐藏选项并展示带标题/返回的对应表单面板；同步 §3C.1 |
| V\_1.13 | 2026-12-29 | 用户端文案与展示优化：冲突提示去掉 `CorpID` 等技术术语并提示联系管理员解绑；`wechat_work_identity` 新增 `corp_name`（企业微信所属公司名称），选择页不再展示应用/租户信息与 CorpID、仅显示精简说明和身份资料；绑定确认页增加所属企业名称展示；POST JSON 绑定回调失败 `redirect_url` 改为 UAIS 错误提示页 `/wecom-bind/error?token=...`；同步 §3C.1、§3C.2、§3C.3、§3D、§4、§5 |
| V\_1.12 | 2026-12-28 | 多企业微信绑定规则调整：同一 UAIS 用户可绑定多个不同 CorpID 的企业微信身份；目标账号仅在同一 CorpID 下已绑定其他身份时冲突（409 `-10804`「该账号在当前企业（CorpID 相同）下已绑定其他企业微信身份，请先解绑后再绑定」），跨 CorpID 绑定允许并保留原绑定；同步 §3C.2、§3D.2 |
| V\_1.11 | 2026-12-28 | 确认页/确认接口补齐确认阶段记录失效明细：应用已禁用、企业微信登录已关闭、租户已停用、绑定账号不存在或不属于当前应用租户、账号已被禁用分别返回具体原因（GET 403 错误页、POST 403 对应错误码，均不返回 `redirect_url`）；绑定码入口补充所属租户停用、单绑账号不属于绑定码租户、企业微信应用与绑定码租户不匹配校验（结果页直接提示）；同步 §3D.1、§3D.2 |
| V\_1.10 | 2026-12-28 | 自助绑定确认页取消/失败均留在本页提示（「绑定未完成」），确认接口取消与确认失败响应不再返回 `redirect_url`，仅确认成功返回 `redirect_url` 回跳接入端；确认失败提示覆盖绑定冲突（含目标账号已绑定其他企业微信企业、CorpID 不匹配）与账号/应用状态异常等场景；同步 §3D、§4 页面说明 |
| V\_1.9 | 2026-12-27 | 安全审计整改：新增 §3D 企业微信自助绑定身份确认接口（`GET /wecom-bind/confirm`、`POST /api/v1/public/wecom-bind/confirm`，确认令牌一次性 300 秒有效，确认后才落库）；3C.2/3C.3 成功回跳 `redirect_url` 改为一次性交换码 `exchange_code`（不再携带 Token，须调用 `POST /api/v1/wework/public/token_exchanges` 换取）；3C.5 未注册手机号与验证码错误统一返回 `-10301`；页面表新增 `/wecom-bind/confirm` |
| V\_1.8 | 2026-12-27 | 按备案限制清理过时/无效说明：删除 §3C 企业微信绑定码接口（`/api/v1/public/wecom-bind/*`）及 `/wecom-bind/<code>`、`/wecom-bind/result`、短链绑定码说明（依赖不可用的托管绑定页 `/wework/bind*`）；原 §3D 企业微信登录账号选择接口调整为 §3C，并改为对接统一回调（GET 302 下发 `uais_wecom_pending` Cookie；POST JSON 变体返回 `choice_url` 且不下发 Cookie）；错误码 `-10002` 去除绑定码专用说明 |
| V\_1.7 | 2026-12-27 | §3D 账号选择安全加固：托管回调 302 时下发 HttpOnly Cookie `uais_wecom_pending` 将 `pending_token` 绑定到发起登录浏览器（其他浏览器返回 403 `-10602`）；3D.1 返回 `wechat_work_identity`（待绑定企微身份姓名/头像/部门/企业 ID）；3D.2/3D.3/3D.5 请求体新增必填 `confirm_bind=true`（缺失返回 400「请先确认要绑定的企业微信身份」）；成功后清除 `uais_wecom_pending` Cookie |
| V\_1.6 | 2026-12-27 | 按 §13.4 重构企业微信绑定流程：§3C 单人码免登录免二验直接绑定（默认一次性、24 小时有效、页面脱敏目标账号），多人通用码改为先登录 UAIS 再扫码绑定（`/login`、`/sms/send`、`/sms/login`、`/start`）；新增 §3D 企业微信登录未绑定账号选择接口（`/api/v1/public/wecom-login/<token>/*`）与 `/wecom-login/choice` 页面；补充 `-10801/-10804/-10805/-10301/-10302/-10002` 错误码 |
| V\_1.5 | 2026-12-27 | 新增 §3C 企业微信绑定码接口（`POST /api/v1/public/wecom-bind/<code>/sms`、`/start`）与 `/wecom-bind/<code>`、`/wecom-bind/result` 页面说明；短链支持企业微信绑定码      |
| V\_1.4 | 2026-12-23 | 密码修改页支持强制改密免原密码：`must_change_password=true` 时 `submit` 的 `old_password` 可省略（提供则仍校验）、平台自带页隐藏原密码输入；改密后原用户 Token 直接恢复使用；更正自带页流程说明          |
| V\_1.3 | 2026-12-20 | 新增 §3B 平台开放注册接口（signup-config / check-slug / code / signup）与 `/signup`、`/terms`、`/privacy` 页面说明；补充错误码 `-11001~-11007`、`-10205`、`-11101` |
| V\_1.2 | 2026-12-17 | 新增 §3A 密码修改页接口（exchange / submit）与 `/password-change` 页面说明；新增错误码 `-10706`                                                               |
| V\_1.1 | 2026-11-25 | 邀请信息新增 `brand / fields / texts / app`；注册接口按配置校验字段并返回 `redirect_url`；短链支持 302 到接入方注册页（含 `code/ts/sign`）；补充跨域放行规则                         |
| V\_1.0 | 2026-11-25 | 首版：邀请码自助注册、资料补全码（单人/多人通用、allow\_repeated 可重复配置）、短链与页面路由                                                                                 |
