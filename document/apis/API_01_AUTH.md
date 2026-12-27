> **文档创建时间**: 2026-10-17 14:10:00
> **最后修改时间**: 2026-12-24 16:40:00
> **当前版本**: V\_1.12
> **适用对象**: 对接本服务的 AI Agent、外部应用开发者、C 端 App / H5 开发者
> **核心目标**: 提供 `/api/v1/auth/*` 全部客户端认证接口的完整定义
> **文档简略描述**: V\_1.12 §4 强制改密策略更新：管理端（`/api/v1/admin/*`）同样执行强制改密拦截，登录后由管理后台前端自动经 `/api/v1/admin/me/password/entry` 跳转改密页，改密完成前除入口外接口返回 `403 / -10104`；V\_1.11 §4 强制改密策略补充开发方建议：UAIS 不做浏览器自动跳转，接入方应在登录流程中判断 `must_change_password=true` 后调用 `POST /api/v1/auth/me/password/entry` 拉取改密地址与参数并跳转（详见《密码修改页接入手册》§3.3）；V\_1.10 强制改密免原密码；V\_1.9 企业微信首次落库用户默认强制改密；V\_1.8 企业微信托管登录回调新增 `must_change_password` 返回参数

***

# 认证 API 子文档 `/api/v1/auth/`

> AI 对接前请先读本文件，不要仅凭主路由概览作答。

## 大纲

- [1. 认证方式](#1-认证方式)
- [2. 接口清单](#2-接口清单)
- [3. 通用错误码](#3-通用错误码)
- [4. 强制改密策略](#4-强制改密策略)
- [5. 文档版本与变更记录](#5-文档版本与变更记录)

***

## 1. 认证方式

| 场景                      | 请求方式                                                                   |
| ----------------------- | ---------------------------------------------------------------------- |
| 匿名接口（登录 / 发短信 / 验证码校验等） | URL 参数 `?access_token=<应用级Token>`                                      |
| 需登录的接口                  | URL 参数 `?access_token=<应用级Token>` + `Authorization: Bearer <用户 token>` |
| 刷新 Token                | Body 中传 `refresh_token`（唯一免应用 `access_token` 的端点）                      |

Token 时效：用户 `access_token` 2 小时；`refresh_token` 30 天；应用 `access_token` 2 小时。

> **应用级 Token 说明**：`/api/v1/auth/*` 全部路径（除 `/api/v1/auth/token/refresh`）要求在 URL 查询参数中携带**应用级** `access_token`（由 `POST /api/v1/open/token` 用 AppKey+Secret 换取，`token_type=app`）。缺失返回 401 `-10501`，无效/过期返回 401 `-10002` / `-10001`。
>
> 用户 Token 通过 Header `Authorization: Bearer <token>` 传递；匿名接口不带该 Header。

***

## 2. 接口清单

### 2.1 密码登录 `POST /api/v1/auth/login`

**入参**（JSON Body）:

```json
{
  "username": "13800001111",
  "password": "your_password"
}
```

- `username` 字段实际同时匹配**用户名或手机号**（仅限当前应用所属租户内）
- 未传应用 `access_token` 直接 401 `-10501`

**出参** `data`:

```json
{
  "token": "eyJ...",
  "refresh_token": "eyJ...",
  "user_id": 1,
  "username": "13800001111",
  "nickname": "用户1111",
  "user_type": "external",
  "is_superuser": false,
  "is_staff": false,
  "must_change_password": false,
  "tags": ["VIP"]
}
```

> 注意：登录响应字段为 `token`（不是 `access_token`），且不返回 `expires_in`；有效期固定 2 小时。
>
> 使用**超级管理员环境变量凭据**登录时（仅限环境变量配置的超管账号），返回 `token`、`refresh_token`、`username`、`is_superadmin: true`、`is_superuser: true`、`is_staff: true`，不返回 `user_id` 等字段。

> `must_change_password` 为 `true` 时（管理员重置密码后首次登录，或企业微信首次自动落库创建的新用户），须立即引导用户改密，详见 §4；企业微信首次落库用户为随机密码，默认强制改密。

**错误码**:

| HTTP | code     | 场景                         |
| ---- | -------- | -------------------------- |
| 404  | `-10101` | 用户不存在（当前租户内无此用户名/手机号）      |
| 403  | `-10102` | 用户被禁用                      |
| 400  | `-10602` | 密码错误（message「密码错误」）或参数格式错误 |

***

### 2.2 发送短信验证码 `POST /api/v1/auth/sms/send`

**入参**:

```json
{ "phone": "13800001111", "app_key": "可选，用于使用该应用的短信/微信配置" }
```

- 同一手机号 60 秒内重复发送返回 429 `-10401`；同 IP 有频率限制
- 验证码缓存于 `sms:{phone}`，有效期 5 分钟

**出参**: `{ "phone": "13800001111" }`

***

### 2.3 校验短信验证码 `POST /api/v1/auth/sms/verify`

**入参**:

```json
{ "phone": "13800001111", "code": "123456" }
```

**出参**: 校验通过返回 `{ "verified": true }`（仅校验，不登录、不签发任何 Token）

**错误码**: `-10301` 验证码错误；`-10302` 验证码已过期

***

### 2.4 短信验证码登录 `POST /api/v1/auth/sms/login`

**入参**:

```json
{ "phone": "13800001111", "code": "123456" }
```

- 手机号不存在时**自动创建外部用户**（`user_type=external`，用户名即手机号，昵称「用户+后4位」）
- 出参同 §2.1，并额外返回 `"is_new": true|false` 标识是否本次新注册

**错误码**: `-10301` / `-10302` 验证码错误或过期；`-10102` 用户被禁用；`-10203` 租户不存在

***

### 2.5 发送改密验证码 `POST /api/v1/auth/sms/send/pwd`

- 需用户登录（Bearer 用户 Token）
- **入参: 无**；手机号取自当前用户绑定的 `phone`，不接受请求方指定
- 验证码缓存于 `sms:pwd:{phone}`，与登录验证码隔离
- 当前用户未绑定手机号返回 400 `-10602`（message「当前用户未绑定手机号，无法发送改密验证码」）

**出参**: `{ "phone": "..." }`

***

### 2.6 社交登录 `POST /api/v1/auth/social/login`

**入参**:

```json
{ "provider": "wechat_mp", "code": "oauth_code", "app_key": "可选" }
```

- `provider` 枚举：`wechat_mp`、`wechat_web`、`dingtalk`、`feishu`；当前完整实现仅 `wechat_mp` / `wechat_web`
- `app_key` 为空且未开启 `MOCK_ENABLED` 时，微信类 provider 返回 400 `-10801`
- 同一微信用户通过 `union_id` 归一到同一账号；全新用户自动创建外部用户后登录

**出参**: 同 §2.1（含 `must_change_password`）

***

### 2.7 微信小程序登录 `POST /api/v1/auth/wechat/login`

**入参**:

```json
{
  "app_key": "接入应用的 app_key（可选）",
  "code": "wx.getPhoneNumber 返回的 code"
}
```

- 服务端用应用配置的 `wechat_mp_app_id` / `wechat_mp_app_secret` 换取 `access_token`，再调用微信 `getuserphonenumber` 接口取手机号
- 未传 `app_key` 且未开启 `MOCK_ENABLED` → 400/401 `-10501`（message「缺少 app\_key」）
- 应用未配置微信参数 → 400 `-10801`；微信接口失败 → 502 `-10802`
- 拿到手机号后按 §2.4 相同逻辑登录或自动创建用户，返回 `is_new`

> 若返回 `-10801 微信应用未配置`：说明请求未带 `app_key`，或该应用的 `wechat_mp_app_id` / `wechat_mp_app_secret` 未在管理后台保存成功。

**出参**: 同 §2.1（含 `is_new`、`must_change_password`）

***

### 2.8 刷新 Token `POST /api/v1/auth/token/refresh`

**入参**:

```json
{ "refresh_token": "eyJ..." }
```

**出参**:

```json
{ "token": "eyJ...", "refresh_token": "eyJ..." }
```

- 返回**一对新的** Token（refresh 为自包含 JWT，不落库、不轮换黑名单）
- 超管 refresh Token 刷新后仍保留 `is_superadmin` 声明
- 该端点**不需要**应用 `access_token`

**错误码**: `-10002` Token 无效；`-10001` Token 已过期（HTTP 401）

***

### 2.9 登出 `POST /api/v1/auth/logout`

- 需用户登录（Bearer 用户 Token）
- 入参: 无
- 行为: 服务端直接返回成功，**未实现 Token 黑名单**；JWT 在 `exp` 前仍然有效，登出需客户端自行丢弃本地 Token

***

### 2.10 获取当前用户 `GET /api/v1/auth/me` / `PUT /api/v1/auth/me`

- 需用户登录（Bearer 用户 Token）

**GET 出参**（`data` 字段）：

```json
{
  "id": 1, "uuid": "...", "user_type": "external",
  "username": "13800001111", "email": null, "phone": "13800001111",
  "nickname": "用户1111", "avatar": null, "department": null,
  "status": 1, "tenant_id": 1,
  "last_login_at": "2026-12-10T10:00:00+08:00",
  "created_at": "2026-12-10T09:00:00+08:00",
  "tags": ["VIP"],
  "company": null,
  "wechat_open_id": "wx_open_1",
  "wechat_union_id": "wx_union_1",
  "wechat_work_userid": "zhangsan",
  "wechat_work_openid": null,
  "wechat_work_corpid": "wwxxxxxxxx",
  "social_accounts": [
    {
      "id": 7, "provider": "wechat_work", "provider_display": "企业微信",
      "open_id": "wwxxxxxxxx:zhangsan", "union_id": "",
      "identity_type": "internal", "corpid": "wwxxxxxxxx",
      "userid": "zhangsan", "openid": "", "scope": "snsapi_base",
      "created_at": "2026-12-22T10:00:00"
    }
  ]
}
```

- 新增字段含义同 `API_02_OPEN.md` §3.3：`wechat_open_id`、`wechat_union_id`、`wechat_work_userid`、`wechat_work_openid`、`wechat_work_corpid` 未绑定时为 `null`；`social_accounts` 为当前用户全部社交绑定，无绑定为 `[]`

**PUT 入参**（仅传需修改项）：

```json
{ "nickname": "新昵称", "phone": "13900002222", "company": "某某公司" }
```

- 可修改字段：`nickname`、`email`、`phone`、`avatar`、`company`（`company` 写入用户资料表，其余写用户表）
- `phone` 与其他用户重复时返回 400 `-10602`（message「手机号已被占用」）

**PUT 出参**: `{ "user_id": 1 }`

***

### 2.11 修改密码 `PATCH /api/v1/auth/me/password`

**入参**:

```json
{ "old_password": "普通改密必填；强制改密时可省略", "new_password": "至少8位" }
```

- `old_password`：普通改密必填；`must_change_password=true` 时可省略（免原密码），若提供了仍会校验
- 原密码错误（含非强制改密时未提供原密码）返回 400 `-10602`（message「原密码错误」）；`new_password` 少于 8 位返回 400 `-10602`

> 改密成功后自动清除 `must_change_password` 标志；已签发的用户 Token 无需更换，强制改密拦截立即解除（中间件实时读取用户标志）。

***

### 2.12 短信重置密码 `POST /api/v1/auth/me/password/reset`

- 需用户登录（Bearer 用户 Token）
- 验证码通过 §2.5 发送，手机号取自当前用户资料

**入参**:

```json
{ "code": "123456", "new_password": "至少8位" }
```

- 手机号不从请求体读取；当前用户未绑定手机号返回 400 `-10602`
- 验证码错误 `-10301`、过期 `-10302`

> 改密成功后自动清除 `must_change_password` 标志。

***

### 2.13 用户资料 `GET/PUT /api/v1/auth/me/profile`

- 需用户登录（Bearer 用户 Token）
- 未创建资料时 GET 自动创建空资料

**GET 返回字段**：`id`、`avatar`、`real_name`、`gender`、`birthday`、`id_card`、`nationality`、`address`、`zip_code`、`emergency_contact`、`emergency_phone`、`job_title`、`company`、`employee_id`、`hire_date`、`work_email`、`work_phone`、`wechat`、`qq`、`weibo`、`bio`、`interests`、`tags`、`extra_data`、`created_at`、`updated_at`

**PUT 入参**：上述可编辑字段的部分键值（`gender` 枚举 `male`/`female`/`other`；`birthday` 为 `YYYY-MM-DD`）

**PUT 出参**: `{ "profile_id": 1 }`

***

### 2.14 获取改密入口 `POST /api/v1/auth/me/password/entry`

- 需用户登录（Bearer 用户 Token）且携带应用级 `access_token` URL 参数
- 用于业务应用为当前登录用户发起「修改密码」：服务端签发一次性改密票据，并按应用后台「密码修改页」配置返回跳转地址

**出参** `data`:

```json
{
  "mode": "builtin",
  "url": "https://uais.example.com/password-change?ticket=...",
  "expires_in": 300
}
```

- `mode=builtin`：应用配置为平台自带（或自定义地址校验不通过自动回退），`url` 指向 `/password-change?ticket=...`
- `mode=custom`：应用配置为「应用自定义」，`url` 为 `{password_change_page_url}?ticket=...&ts=...&sign=...`
  - `sign = HMAC_SHA256(app_secret, "{ticket}.{ts}")` 取前 32 位十六进制，接入方页面应校验 5 分钟时效
- 用户与应用须同租户且用户通过应用准入校验，否则返回 403（`-10101` / `-10103`）
- 票据一次性且 5 分钟有效，不携带用户 Token，避免 Token 出现在 URL/日志中
- 强制改密（`must_change_password=True`）状态下该路径在白名单内，可正常调用；跳转后的改密页按 exchange 返回的 `must_change_password` 隐藏原密码输入（免原密码），详见 [API\_05\_PUBLIC.md](./API_05_PUBLIC.md) §3A

***

### 2.15 企业微信托管登录 `GET /api/v1/auth/wechat_work/authorize` / `GET /api/v1/auth/wechat_work/callback`

UAIS 托管模式：由 UAIS 域名完成企业微信授权并回调业务 `redirect_uri`。租户自托管二维码登录（`/api/v1/wework/*`，服务端签名）见 [API\_06\_WEWORK.md](./API_06_WEWORK.md)；完整编码步骤见 [企业微信登录编码指引\_v1.0.md](../企业微信登录编码指引_v1.0.md)。

#### 发起授权 `GET /api/v1/auth/wechat_work/authorize`

无需应用级 URL `access_token`（该路径在应用认证白名单内）。

| 参数             | 必填 | 说明                                                        |
| -------------- | -- | --------------------------------------------------------- |
| `app_key`      | 是  | 应用 AppKey                                                 |
| `redirect_uri` | 是  | 业务回跳地址，须在应用「回调地址」白名单中精确匹配                                 |
| `mode`         | 否  | `oauth`（默认，企业微信内网页授权）或 `qr`（PC 扫码登录）                      |
| `scope`        | 否  | 仅 `mode=oauth` 生效：`snsapi_base`（默认）或 `snsapi_privateinfo` |
| `state`        | 否  | 业务自定义状态，≤256 字符，原样回传                                      |

**出参 `data`**：

```json
{
  "mode": "qr",
  "authorize_url": "https://login.work.weixin.qq.com/wwlogin/sso/login?...",
  "expires_in": 600
}
```

`authorize_url` 供前端整页跳转（`oauth` 指向 `https://open.weixin.qq.com/connect/oauth2/authorize?...`，`qr` 指向 `https://login.work.weixin.qq.com/wwlogin/sso/login?...`）；`state` 在 UAIS 侧有效期 600 秒且一次性使用。

**错误响应**：缺少参数 400 `-10601`；应用不存在 401 `-10501`；应用禁用 403 `-10502`；租户停用 403 `-10205`；企业微信未配置 400 `-10801`；`redirect_uri` 不在白名单或 `mode`/`scope` 非法、策略要求外部用户 400 `-10602`；Secret 解密失败 500 `-10901`。

#### 授权回调 `GET /api/v1/auth/wechat_work/callback`

企业微信授权完成后跳转至此，UAIS 消费 `state`（仅接受托管 `oauth`/`qr` 模式）后处理：

- **成功**：302 到 `redirect_uri`，附带 `access_token`、`refresh_token`、`persisted=true|false`、`created_new_user=true|false`、`must_change_password=true|false`；未新建用户且存在差异时附带一个或多个 `mismatched_fields=<字段名>` 查询参数（字段无差异或新建用户时不附带）；发起时传了 `state` 则原样附带 `state`；
- **失败**：302 到 `redirect_uri`，附带 `error_code`、`error_message`（URL 编码），回传 `state`；失败原因含企业微信 API 失败（`-10802`）、授权码失效（`-10803`）、企业微信身份绑定冲突（`-10804`）、企业微信未配置（`-10801`）等；企业微信接口报错时额外附带 `wechat_errcode`（企业微信原始 `errcode`）与 `wechat_errmsg`（企业微信原始 `errmsg`，已脱敏）便于排查；
- **用户匹配与落库**：未命中已有社交绑定时，先按企业微信手机号匹配同租户正常用户，再按企业微信账号与 UAIS 登录名（大小写不敏感）匹配同租户正常用户，命中则自动建立社交绑定并登录已有用户；均未命中则创建新用户，字段映射为 `userid` / `openid` → `username`、`name` → `nickname`、`avatar` → `avatar`、`department_name` → `department`、`email` → `email`、`mobile` → `phone`、身份类型 → `user_type`，并按当前密码策略生成随机密码哈希落库；登录响应同时返回 `created_new_user`（本次是否新建用户）与 `mismatched_fields`（命中已有用户时，企业微信映射字段与已有用户字段不一致的字段名列表，空值与 `null` 视为一致，仅诊断不影响登录结果）；
- **`state` 无效/已过期/已使用/模式不匹配**：不跳转，直接返回 400 JSON `{"code": -10602, "message": "state 无效或已过期"}`。

回跳响应头包含 `Cache-Control: no-store`、`Referrer-Policy: no-referrer`。`persisted=false`（应用配置为「登录放行不落库」）时返回的是临时身份 Token（`access_token` 与 `refresh_token`，无用户记录），仅可访问 `GET /api/v1/auth/me`、`GET/PUT /api/v1/auth/me/profile`、`POST /api/v1/auth/token/refresh`、`POST /api/v1/auth/logout`，此时 `must_change_password` 恒为 `false`。`must_change_password=true`（该用户被管理员重置过密码）时客户端应引导其修改密码，否则后续业务接口会被强制改密拦截（403 `-10104`）。

***

### 2.16 社交账号查看与解绑 `GET /api/v1/auth/me/social-accounts` / `DELETE /api/v1/auth/me/social-accounts/<social_id>`（✅ V\_1.5 新增）

用于已登录用户查看并自助解绑绑定在当前 UAIS 账号下的社交账号（如企业微信）。仅操作当前用户在当前租户内的绑定，响应头包含 `Cache-Control: no-store`。

**鉴权**：URL 参数 `?access_token=<应用级Token>` + Header `Authorization: Bearer <用户 access_token>`；未携带/用户 Token 无效返回 401 `-10002`。

#### 查看我的社交绑定 `GET /api/v1/auth/me/social-accounts`

**出参 `data`**：

```json
{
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

- 仅返回当前用户、当前租户的 `SocialAccount` 记录；同一用户可绑定多个企业微信身份
- `identity_type`：`internal`（企业成员 userid）/ `external`（外部联系人 openid）
- `openid` 仅外部联系人身份存在，内部成员为空字符串

#### 解绑社交账号 `DELETE /api/v1/auth/me/social-accounts/<social_id>`

- 只能解绑属于当前用户且属于当前租户的绑定；不存在 / 非本人 / 跨租户统一返回 404 `-10602`「绑定关系不存在」
- **最后登录方式保护**：若当前用户无可用密码，且该绑定是其唯一的第三方绑定，返回 400 `-10602`「至少保留一种登录方式，暂不能解绑最后一个第三方绑定」
- 成功响应 `data`：

```json
{
  "unbound": true,
  "social_account_id": 7
}
```

- 成功写入审计日志，`action=wechat_work.unbind`，`resource_type=social_account`，详情包含 `target_user_id`、`social_account_id`、`provider`、`open_id`、`identity_type`

***

## 3. 通用错误码

| code   | HTTP | 含义                           |
| ------ | ---- | ---------------------------- |
| 0      | 200  | 成功                           |
| -10001 | 401  | Token 已过期                    |
| -10002 | 401  | Token 无效                     |
| -10101 | 404  | 用户不存在                        |
| -10102 | 403  | 用户已被禁用                       |
| -10103 | 403  | 无权访问此系统（应用准入组拦截）             |
| -10104 | 403  | 需先修改密码（强制改密拦截）               |
| -10105 | 400  | 用户名或密码错误（管理端登录）              |
| -10203 | 400  | 租户不存在                        |
| -10301 | 400  | 验证码错误                        |
| -10302 | 400  | 验证码已过期                       |
| -10303 | 500  | 短信发送失败                       |
| -10401 | 429  | 请求过于频繁                       |
| -10501 | 401  | 缺少/无效应用 access\_token        |
| -10602 | 400  | 参数格式错误（含密码错误、手机号占用等 message） |
| -10706 | 401  | 改密会话无效或已过期（需重新发起改密）          |
| -10801 | 400  | 微信 / 企业微信应用未配置               |
| -10802 | 502  | 微信 / 企业微信 API 调用失败           |
| -10803 | 400  | 企业微信授权码无效或已过期                |
| -10804 | 409  | 企业微信身份绑定冲突                   |
| -10901 | 500  | 服务内部错误（含 Secret 解密失败等）       |

***

## 4. 强制改密策略 ✅ V\_1.1 新增

管理员在管理后台执行「重置密码」后：服务端生成随机密码（仅响应返回一次），并将该用户置为 `must_change_password=True`。

- 该用户**所有登录端点**响应携带 `must_change_password: true`；
- 登录后除以下白名单路径外，全部请求被 `TokenAuthenticationMiddleware` 拦截返回 `403 / -10104`：
  - `GET/PUT /api/v1/auth/me`
  - `PATCH /api/v1/auth/me/password`
  - `POST /api/v1/auth/me/password/entry`
  - `POST /api/v1/auth/logout`
  - `POST /api/v1/auth/token/refresh`
- 通过 `PATCH /me/password` 改密成功后，标志自动清除，访问恢复（无需重新登录或更换 Token）
- **免原密码**：`must_change_password=True` 时，`PATCH /me/password` 可不传 `old_password`（若提供仍校验）；平台自带改密页与自定义改密页按 exchange 返回的 `must_change_password` 隐藏原密码输入；短信重置密码始终不要求原密码
- `/api/v1/auth/me/profile`、`/api/v1/auth/me/password/reset` **不在白名单内**，强制改密状态下同样被拦截

> **开发方建议（登录流程处理）**：UAIS 登录接口仅返回 `must_change_password` 标志，不会自动执行浏览器跳转。建议接入方在自身登录流程中：登录成功后若 `must_change_password=true`，立即调用 `POST /api/v1/auth/me/password/entry?access_token={应用access_token}`（Header `Authorization: Bearer {用户access_token}`）获取 `{mode, url, expires_in}`，并将浏览器跳转到 `data.url`（`builtin` 为平台改密页，`custom` 为应用自定义改密页，URL 已带 `ticket`/`ts`/`sign`）；若未处理，后续调用白名单外业务接口会返回 `403 / -10104`，可据此兜底触发上述流程。详见《[密码修改页接入手册](../接入手册_密码修改页_v1.0.md)》§3.3。

> 管理端（`/api/v1/admin/*`）同样执行强制改密拦截：登录响应携带 `must_change_password=true` 时，管理后台前端自动调用 `POST /api/v1/admin/me/password/entry`（`return_url` 为原管理页）跳转平台改密页；改密完成前除该入口外管理端接口返回 `403 / -10104`，改密成功后原 Token 立即恢复访问并返回原页面。

***

## 5. 文档版本与变更记录

| 版本      | 日期         | 变更说明                                                                                                                                                                                                                   |
| ------- | ---------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| V\_1.0  | 2026-10-17 | 首版从主路由拆出独立子文档                                                                                                                                                                                                          |
| V\_1.1  | 2026-11-25 | 新增应用 access\_token URL 参数认证说明、登录响应 must\_change\_password 标志、§4 强制改密策略与 -10104 错误码、改密清除标志说明                                                                                                                            |
| V\_1.2  | 2026-12-10 | 按真实实现重写：登录响应改为 `token` 结构且支持手机号登录；短信接口移除 `scene` 参数（verify 返回 `verified`）；社交/微信登录入参修正；登出说明改为无状态且无黑名单；`me` / `me/password` / `me/profile` 补齐字段；错误码表改为真实 `-10xxx` 编码                                                     |
| V\_1.3  | 2026-12-17 | 新增 §2.14 改密入口 `POST /api/v1/auth/me/password/entry`，按应用配置路由到平台自带或应用自定义密码修改页；新增错误码 `-10706`；强制改密白名单加入该入口                                                                                                                |
| V\_1.4  | 2026-12-19 | 新增 §2.15 企业微信托管登录（`authorize` / `callback`）说明；错误码表补充 `-10803`、`-10804` 并明确 `-10801`/`-10802` 覆盖企业微信；自托管二维码登录接口指向 `API_06_WEWORK.md`                                                                                    |
| V\_1.5  | 2026-12-22 | 新增 §2.16 社交账号查看与自助解绑（`GET /api/v1/auth/me/social-accounts`、`DELETE /api/v1/auth/me/social-accounts/<social_id>`），支持多企业微信应用 / 多企微号场景下的用户自助管理；补充最后登录方式保护与 `wechat_work.unbind` 审计说明                                      |
| V\_1.6  | 2026-12-22 | 调整企业微信登录匹配与落库规则说明：手机号或企业微信账号（登录名大小写不敏感）命中同租户已有用户时自动建立社交绑定并登录；均未命中时按企业微信字段映射创建新用户并生成符合密码策略的随机密码；更新 `-10804` 错误说明；托管回调成功新增 `created_new_user=true\|false` 与 `mismatched_fields=<字段名>` 诊断返回字段（空值与 `null` 视为一致，仅诊断不影响登录结果） |
| V\_1.7  | 2026-12-23 | `GET /api/v1/auth/me` 用户对象新增 `wechat_open_id`、`wechat_union_id`、`wechat_work_userid`、`wechat_work_openid`、`wechat_work_corpid`、`social_accounts` 字段；§2.16 社交绑定对象新增 `union_id`                                          |
| V\_1.8  | 2026-12-23 | 企业微信托管登录回调成功参数新增 `must_change_password=true\|false`（临时身份恒为 `false`），客户端据此引导强制改密，否则后续业务接口返回 403 `-10104`；同步自托管接口见 `API_06_WEWORK.md` V1.6                                                                               |
| V\_1.9  | 2026-12-23 | 企业微信首次自动落库创建的新用户默认 `must_change_password=true`（随机密码首次落库须强制改密），托管回调与自托管换 Token 均返回 `true`；改密后清除标志恢复业务访问                                                                                                                 |
| V\_1.10 | 2026-12-23 | 强制改密（`must_change_password=true`）免原密码：`PATCH /api/v1/auth/me/password` 可省略 `old_password`（提供则仍校验），非强制改密仍必填；§2.14 改密页隐藏原密码输入；明确改密后原 Token 无需更换、拦截立即解除；公开改密页同步见 `API_05_PUBLIC.md` V1.4                                  |
| V\_1.11 | 2026-12-24 | §4 强制改密策略补充开发方建议：UAIS 不做浏览器自动跳转，接入方应在自身登录流程中判断 `must_change_password=true` 后调用 `POST /api/v1/auth/me/password/entry` 拉取改密地址与参数并跳转，未处理时以 `403 / -10104` 兜底；同步更新《密码修改页接入手册》至 V\_1.1                                      |
| V\_1.12 | 2026-12-24 | §4 更新管理端强制改密策略：管理端 API（`/api/v1/admin/*`）改为同样执行拦截（除 `/api/v1/admin/me/password/entry` 外返回 `403 / -10104`），管理后台前端登录后自动发起改密入口跳转平台改密页，改密成功后原 Token 恢复访问；替代原「管理端不做拦截」说明                                                    |
