> **文档创建时间**: 2026-12-19 10:00:00
> **最后修改时间**: 2026-12-23 12:30:00
> **当前版本**: V\_1.7
> **适用对象**: 接入租户自托管企业微信登录（二维码 / 网页授权）及多企微账号绑定的租户后端开发者、AI Agent
> **核心目标**: 提供 `/api/v1/wework/*` 自托管企业微信登录与自助绑定接口的完整签名规范、按场景下发物料、入参出参与错误码定义，并说明 UAIS 托管绑定页（整页跳转）接入方式
> **文档简略描述**: V1.7：首次自动落库创建的企业微信新用户默认 `must_change_password=true`（随机密码首次落库须强制改密）；V1.6：登录成功响应新增 `must_change_password`（是否需要强制修改密码，新建落库用户默认 `true`、已有用户取 `user.must_change_password`、临时身份固定 `false`）；V1.5：新增登录诊断返回字段 `created_new_user`（本次是否实际新建用户）与 `mismatched_fields`（未新建用户时企业微信映射字段与已有用户字段不一致的字段名列表，空值与 `null` 视为一致，仅诊断不影响登录结果）；V1.4：调整企业微信登录新用户落库规则（未命中社交绑定时先按手机号、再按企业微信账号与 UAIS 登录名大小写不敏感匹配同租户已有用户，命中则自动建立绑定并登录，未命中则按企业微信字段映射创建新用户并生成符合密码策略的随机密码）；V1.3：新增 `POST /api/v1/wework/self_hosted/bind_tickets` 一次性绑定票据接口与 UAIS 托管绑定页（`/wework/bind*`），支持绑定前强制二次验证（密码 / 短信，无可用方式时降级）与整页跳转授权，回调完成绑定后 302 回跳应用并携带 `wework_bind` 结果；多应用按租户内 `CorpID + AgentId` 唯一；托管登录接口见 API\_01\_AUTH §2.15

***

# 企业微信自托管登录 API 子文档 `/api/v1/wework/`

> AI 对接前请先读本文件，不要仅凭主路由概览作答。接入步骤与完整示例见 [企业微信登录编码指引\_v1.0.md](../企业微信登录编码指引_v1.0.md)。

## 大纲

- [1. 通用约定与签名鉴权](#1-通用约定与签名鉴权)
- [2. 接口清单](#2-接口清单)
- [3. 通用错误码](#3-通用错误码)
- [4. 限流与审计](#4-限流与审计)
- [5. UAIS 托管绑定页（整页跳转）](#5-uais-托管绑定页整页跳转)
- [6. 文档版本与变更记录](#6-文档版本与变更记录)

***

## 1. 通用约定与签名鉴权

本命名空间仅允许**租户后端**调用，不使用 `/api/v1/auth/*` 的应用级 URL `access_token`；`TokenAuthenticationMiddleware` 对本前缀跳过鉴权，接口内部使用应用服务端签名鉴权。登录类接口（`login_sessions`、`token_exchanges`）仅需应用签名；**自助绑定类接口（`bind_sessions`、`bindings`、`bind_tickets`）在应用签名之外还要求携带已登录用户 `Authorization: Bearer <access_token>`**，且 Token 的租户必须与当前应用租户一致，临时身份 Token（`persisted=false`）不可用于绑定。

> `/wework/bind` 及 `/wework/bind/*` 为 UAIS 托管绑定页面路由（非 `/api/v1` 命名空间），由票据 + HttpOnly Cookie 会话鉴权，不依赖用户 Token，详见第 5 节。

### 1.1 请求约束

| 约束           | 说明                                          | 违规响应                       |
| ------------ | ------------------------------------------- | -------------------------- |
| 方法           | 仅 `POST`                                    | 405 `-10602` «仅支持 POST 请求» |
| 路径           | 无尾斜杠，完全匹配；**不允许任何查询参数**                     | 400 `-10602` «接口不接受查询参数»   |
| 请求体          | JSON 对象，≤ 16384 字节                          | 400 `-10602`               |
| Content-Type | 必须为 `application/json`，可带 `; charset=utf-8` | 401 `-10003`               |
| 响应头          | 所有响应带 `Cache-Control: no-store`             | —                          |

### 1.2 签名请求头

| 请求头           | 格式                     | 说明                    |
| ------------- | ---------------------- | --------------------- |
| `X-App-Key`   | `[A-Za-z0-9]{1,64}`    | 应用 AppKey（应用管理后台生成）   |
| `X-Timestamp` | 10 位数字（秒级 Unix 时间戳）    | 与服务端时间偏差不得超过 ±300 秒   |
| `X-Nonce`     | `[A-Za-z0-9_-]{16,64}` | 同一应用 10 分钟内不可重复       |
| `X-Signature` | `[0-9a-f]{64}`         | 小写十六进制 HMAC-SHA256 签名 |

### 1.3 签名算法

```
body_hash = sha256_hex(raw_body)
source    = "POST\n{path}\n{app_key}\n{timestamp}\n{nonce}\n{body_hash}"
X-Signature = hex(HMAC_SHA256(key=app_secret, msg=source))
```

- `path`：请求路径（如 `/api/v1/wework/self_hosted/login_sessions`），不含域名与查询串；
- `raw_body`：实际发送的原始请求体字节，签名与发送必须为同一份字节；
- 校验失败（含请求头缺失/格式错误、时间戳超差、nonce 重复、Content-Type 非法、应用不存在、Secret 不匹配）统一返回 401 `-10003`，不透露具体原因；
- 应用被禁用返回 403 `-10502`；租户被停用返回 403 `-10205`；应用 Secret 解密失败返回 500 `-10901`；
- nonce 依赖共享缓存（生产为 Redis）；缓存不可用时 fail-closed 返回 503 `-10901`«服务暂时不可用，请稍后再试»。

### 1.4 响应包装

统一 JSON 包装：

```json
{ "code": 0, "message": "success", "data": { } }
```

失败时 `code` 为负值错误码、`data` 为 `null`，`message` 为中文说明。

***

## 2. 接口清单

### 2.1 创建登录会话（物料下发）`POST /api/v1/wework/self_hosted/login_sessions`

租户后端调用，按 `scene` 获取对应场景的登录物料与 `state`。**物料按场景最小化下发**：二维码场景只返回二维码所需字段，网页授权场景只返回网页授权所需字段。

**请求体：**

| 字段             | 类型     | 必填 | 说明                                                                                                              |
| -------------- | ------ | -- | --------------------------------------------------------------------------------------------------------------- |
| `redirect_uri` | string | 是  | 租户自己的 HTTPS 回调页地址，须在应用回调白名单中精确匹配；须为 `https://`、有主机名、无 `#`、无空白、≤512 字符                                           |
| `scene`        | string | 否  | 登录场景：`qr`（二维码，默认）或 `oauth`（企业微信网页授权直接登录）；其他值返回 400 `-10602` «参数格式错误: scene»                                     |
| `scope`        | string | 否  | 仅 `scene=oauth` 生效，`snsapi_base`（默认）或 `snsapi_privateinfo`；其他非法值返回 400 `-10602` «参数格式错误: scope»；`scene=qr` 时不生效 |

```json
{ "redirect_uri": "https://app.example.com/wework/callback", "scene": "qr" }
```

```json
{ "redirect_uri": "https://app.example.com/wework/callback", "scene": "oauth", "scope": "snsapi_base" }
```

**处理顺序**：请求体解析 → `redirect_uri` 格式 → `scene` / `scope` 校验 → 应用企业微信配置完整性（`-10801`）→ JS SDK 地址配置（仅 `scene=qr` 校验，非法 `-10901`）→ 回调白名单（`-10602`）→ 未落库策略（`-10602`）→ 创建 `state`（`scene=qr` 为 `self_hosted_qr`，`scene=oauth` 为 `self_hosted_oauth`；TTL 600 秒）。

**成功响应 `data` 公共字段：**

| 字段             | 类型     | 说明                               |
| -------------- | ------ | -------------------------------- |
| `scene`        | string | 本次下发的登录场景：`qr` 或 `oauth`         |
| `appid`        | string | 企业微信 CorpID                      |
| `agentid`      | string | 企业微信应用 AgentId                   |
| `redirect_uri` | string | 原样返回的回调地址                        |
| `state`        | string | 一次性登录状态，租户后端须绑定当前浏览器 HttpOnly 会话 |
| `expires_in`   | int    | `state` 有效期，固定 `600` 秒           |

**`scene=qr` 额外字段：**

| 字段             | 类型     | 说明                                                                     |
| -------------- | ------ | ---------------------------------------------------------------------- |
| `qr_login_url` | string | 企业微信整页扫码登录地址（`https://login.work.weixin.qq.com/wwlogin/sso/login?...`） |
| `js_sdk_url`   | string | 企业微信官方 `WwLogin` JS SDK 地址（来自服务端 `WECHAT_WORK_JS_SDK_URL`）             |

```json
{
  "code": 0,
  "message": "success",
  "data": {
    "scene": "qr",
    "appid": "wwxxxxxxxxxxxxxxxx",
    "agentid": "1000002",
    "redirect_uri": "https://app.example.com/wework/callback",
    "state": "ww_state_0123456789abcdef0123456789abcdef",
    "qr_login_url": "https://login.work.weixin.qq.com/wwlogin/sso/login?login_type=CorpApp&appid=...&agentid=...&redirect_uri=...&state=...",
    "js_sdk_url": "https://wwcdn.weixin.qq.com/node/wework/wwopen/js/wwLogin-1.2.4.js",
    "expires_in": 600
  }
}
```

**`scene=oauth` 额外字段：**

| 字段              | 类型     | 说明                                                                                             |
| --------------- | ------ | ---------------------------------------------------------------------------------------------- |
| `scope`         | string | 本次网页授权 scope：`snsapi_base` 或 `snsapi_privateinfo`                                              |
| `authorize_url` | string | 企业微信网页授权地址（`https://open.weixin.qq.com/connect/oauth2/authorize?...`），仅可在企业微信客户端内置 WebView 中跳转 |

```json
{
  "code": 0,
  "message": "success",
  "data": {
    "scene": "oauth",
    "appid": "wwxxxxxxxxxxxxxxxx",
    "agentid": "1000002",
    "redirect_uri": "https://app.example.com/wework/callback",
    "state": "ww_state_0123456789abcdef0123456789abcdef",
    "scope": "snsapi_base",
    "authorize_url": "https://open.weixin.qq.com/connect/oauth2/authorize?appid=wwxxxxxxxxxxxxxxxx&redirect_uri=https%3A%2F%2Fapp.example.com%2Fwework%2Fcallback&response_type=code&scope=snsapi_base&state=ww_state_...&agentid=1000002#wechat_redirect",
    "expires_in": 600
  }
}
```

> 兼容说明：旧接口 `POST /api/v1/wework/self_hosted_qr/login_sessions` 保留，固定按 `scene=qr` 处理；若在该路径传入 `scene` 且不为 `qr`，返回 400 `-10602` «参数格式错误: scene»。新接入请使用 `/api/v1/wework/self_hosted/login_sessions`。

**失败示例：**

| HTTP | code   | message               |
| ---- | ------ | --------------------- |
| 400  | -10601 | 缺少必要参数: redirect\_uri |
| 400  | -10602 | 回调地址必须是合法的 HTTPS 地址   |
| 400  | -10602 | 参数格式错误: scene         |
| 400  | -10602 | 参数格式错误: scope         |
| 400  | -10602 | 回调地址不在白名单内            |
| 400  | -10602 | 开启登录放行不落库前请先开放外部用户    |
| 400  | -10801 | 企业微信应用未配置，请联系管理员      |
| 500  | -10901 | 服务内部错误                |

### 2.2 授权码换取 Token `POST /api/v1/wework/self_hosted/token_exchanges`

企业微信回调租户回调页后，由租户后端调用，核验企业微信身份并换取 UAIS Token。二维码与网页授权共用本接口，无需传 `scene`：UAIS 会原子消费 `state` 并读取其中记录的场景（`self_hosted_qr` / `self_hosted_oauth`）与 `scope`。

**请求体：**

| 字段             | 类型     | 必填 | 说明                                         |
| -------------- | ------ | -- | ------------------------------------------ |
| `code`         | string | 是  | 企业微信回调带回的授权码                               |
| `state`        | string | 是  | `login_sessions` 返回、且已通过租户浏览器会话校验的 `state` |
| `redirect_uri` | string | 是  | 必须与创建登录会话时的 `redirect_uri` 完全一致            |

```json
{
  "code": "AUTH_CODE_FROM_WEWORK",
  "state": "ww_state_0123456789abcdef0123456789abcdef",
  "redirect_uri": "https://app.example.com/wework/callback"
}
```

**处理顺序**：

1. 字段存在性（缺失 `-10601` «缺少必要参数: {field}»）与类型/非空（`-10602` «参数格式错误: {field}»）；
2. `redirect_uri` 格式 → 应用配置（未配置写失败审计并返回 `-10801`）→ 未落库策略（`-10602`）→ 回调白名单（`-10602`）；
3. 原子消费 `state`（同时匹配 `state`、`app_key`、`redirect_uri`、`mode ∈ {self_hosted_qr, self_hosted_oauth}`、未使用、未过期）；失败写失败审计 `reason=state_invalid` 并返回 400 `-10602` «state 无效或已过期»；
4. 根据 `state` 记录的场景与 `scope` 调企业微信 `gettoken` / `auth/getuserinfo`（40001/42001 清缓存重试一次）；`userid` 存在按内部成员调用 `getuserdetail`（`snsapi_privateinfo` 授权时携带 `user_ticket`），仅 `openid` 按外部联系人处理（不取详情）；身份为空返回 502 `-10802`；`40029`/`42007` 返回 400 `-10803`；
5. 按应用未落库策略完成用户匹配/创建并签发 Token；未命中已有社交绑定时，先按企业微信手机号匹配同租户正常用户，再按企业微信账号（`userid` / `openid`）与 UAIS 登录名（大小写不敏感）匹配同租户正常用户，命中则自动建立社交绑定并登录该已有用户；均未命中则创建新用户（`userid` / `openid` → `username`，`name` → `nickname`，`avatar` → `avatar`，`department_name` → `department`，`email` → `email`，`mobile` → `phone`，身份类型 → `user_type`，并按当前密码策略生成随机密码哈希落库）；命中已有用户（含社交绑定命中与手机号/登录名匹配命中）时，将企业微信映射字段与已有用户字段比对（空值与 `null` 视为一致），返回 `created_new_user=false` 与不一致字段名 `mismatched_fields`（仅诊断信息，不影响登录结果）；新建用户时 `created_new_user=true`、`mismatched_fields=[]`；`scope` 与 `login_mode`（`self_hosted_qr` / `self_hosted_oauth`）写入 Token 与审计，新用户社交账号 `extra_data.scope` 记录授权 scope；
6. 成功/失败均写审计。

**成功响应 `data`：**

| 字段                     | 类型             | 说明                                                                                                                                   |
| ---------------------- | -------------- | ------------------------------------------------------------------------------------------------------------------------------------ |
| `access_token`         | string         | 用户 Access Token                                                                                                                      |
| `refresh_token`        | string         | 用户 Refresh Token（单次轮换）                                                                                                               |
| `token_type`           | string         | 固定 `Bearer`                                                                                                                          |
| `expires_in`           | int            | Access Token 有效期（秒）                                                                                                                  |
| `persisted`            | bool           | 是否为落库用户；`false` 表示临时身份                                                                                                               |
| `created_new_user`     | bool           | 本次登录是否实际新建了用户                                                                                                                        |
| `mismatched_fields`    | string\[]      | 未新建用户时，企业微信映射字段与已有用户字段不一致的字段名列表（`username` / `nickname` / `avatar` / `department` / `email` / `phone`），空值与 `null` 视为一致；新建用户或临时身份为空数组 |
| `must_change_password` | bool           | 是否需要强制修改密码；首次自动落库创建的新用户恒为 `true`（随机密码须强制改密），已有用户取 `user.must_change_password`，临时身份固定 `false`                                         |
| `user`                 | object \| null | 落库用户信息，临时身份为 `null`                                                                                                                  |

`user` 字段：

| 字段          | 类型     | 说明                      |
| ----------- | ------ | ----------------------- |
| `id`        | int    | 用户 ID                   |
| `tenant_id` | int    | 租户 ID                   |
| `username`  | string | 用户名                     |
| `nickname`  | string | 昵称（企业微信姓名或默认值）          |
| `user_type` | string | `internal` 或 `external` |

```json
{
  "code": 0,
  "message": "success",
  "data": {
    "access_token": "eyJ...",
    "refresh_token": "eyJ...",
    "token_type": "Bearer",
    "expires_in": 7200,
    "persisted": true,
    "created_new_user": true,
    "mismatched_fields": [],
    "must_change_password": true,
    "user": {
      "id": 12,
      "tenant_id": 1,
      "username": "zhangsan",
      "nickname": "张三",
      "user_type": "internal"
    }
  }
}
```

临时身份（`persisted=false`）时：

```json
{
  "code": 0,
  "message": "success",
  "data": {
    "access_token": "eyJ...",
    "refresh_token": "eyJ...",
    "token_type": "Bearer",
    "expires_in": 7200,
    "persisted": false,
    "created_new_user": false,
    "mismatched_fields": [],
    "must_change_password": false,
    "user": null
  }
}
```

临时身份 Token 仅可访问 `GET /api/v1/auth/me`、`GET/PUT /api/v1/auth/me/profile`、`POST /api/v1/auth/token/refresh`、`POST /api/v1/auth/logout`；其 refresh token 有效期由 `WECHAT_WORK_TRANSIENT_REFRESH_TOKEN_EXPIRE_SECONDS` 控制（默认 7200 秒）。

> 兼容说明：旧接口 `POST /api/v1/wework/self_hosted_qr/token_exchanges` 保留并以同一逻辑处理，同时接受 `self_hosted_qr` 与 `self_hosted_oauth` 两种 `state`。

**失败示例：**

| HTTP | code   | message           | 说明                               |
| ---- | ------ | ----------------- | -------------------------------- |
| 400  | -10601 | 缺少必要参数: code      | 缺少 code/state/redirect\_uri      |
| 400  | -10602 | 参数格式错误: state     | 空串或非字符串                          |
| 400  | -10602 | state 无效或已过期      | state 未命中或已使用/过期/绑定不匹配           |
| 400  | -10602 | 回调地址不在白名单内        | redirect\_uri 与白名单不一致            |
| 400  | -10801 | 企业微信应用未配置，请联系管理员  | 应用未配置 CorpID/AgentId/Secret      |
| 400  | -10803 | 企业微信授权码无效或已过期     | 企业微信侧 errcode 40029/42007        |
| 409  | -10804 | 企业微信身份绑定冲突，请联系管理员 | 同一 open\_id 已绑定其他内部/外部身份类型或唯一键冲突 |
| 502  | -10802 | 企业微信API调用失败       | 企业微信接口异常或身份为空                    |
| 500  | -10901 | 服务内部错误            | Secret 解密失败/未预期异常                |
| 503  | -10901 | 服务暂时不可用，请稍后再试     | 安全缓存不可用                          |

### 2.3 创建自助绑定会话 `POST /api/v1/wework/self_hosted/bind_sessions`

已登录用户将新的企业微信身份绑定到当前 UAIS 账号时调用，用于获取二维码或网页授权物料。适用于“同一租户配置多个企业微信应用 / 多个企微号，或需主动将新的企业微信身份绑定到当前账号”的场景。

**鉴权**：应用签名请求头 + `Authorization: Bearer <当前用户 access_token>`。Token 必须为有效的 access token、非临时身份（`persisted=true`）、未撤销、用户状态正常，且 Token 租户与当前应用租户一致。

**请求体**：与 `2.1` 完全相同（`redirect_uri` 必填，`scene=qr|oauth`，`scope` 仅 `oauth` 生效）。

**与登录会话的差异**：

- 跳过未落库登录策略校验（绑定场景不受 `unpersisted_user_policy` 限制）；
- 创建的 `state` 模式为 `self_hosted_bind_qr` / `self_hosted_bind_oauth`，并记录 `bind_user_id=当前用户 ID`；
- 响应 `data` 在 `2.1` 的公共字段与场景字段之外，额外返回 `purpose="bind"` 与 `user_id`（当前用户 ID）；
- 绑定 `state` 只能由 `bindings` 接口消费，不能用于登录换 Token。

**失败示例**：在 `2.1` 的校验失败之外，还可能出现

| HTTP | code   | message          | 说明                                   |
| ---- | ------ | ---------------- | ------------------------------------ |
| 401  | -10002 | 缺少 Token         | 未携带 Bearer 用户 Token                  |
| 401  | -10002 | Token 类型无效       | 非 access token 或缺少 `jti`             |
| 401  | -10002 | 临时身份不可绑定         | `transient=true` / `persisted=false` |
| 401  | -10002 | Token 已失效        | Token 被撤销                            |
| 401  | -10002 | 用户不存在或已停用        | `user_id` 缺失、用户不存在或 `status != 1`    |
| 401  | -10001 | 登录已过期            | Token 解析失败或过期                        |
| 403  | -10103 | Token 与当前应用租户不匹配 | 用户 Token 租户与应用租户不一致                  |
| 403  | -10205 | 租户已停用            | 租户状态异常                               |
| 503  | -10901 | 服务暂时不可用，请稍后再试    | 安全缓存不可用（Token 撤销校验 fail-closed）      |

### 2.4 完成自助绑定 `POST /api/v1/wework/self_hosted/bindings`

企业微信回调租户回调页后，由租户后端携带**同一个已登录用户的 Bearer Token** 调用，将本次企业微信身份绑定到当前 UAIS 账号。

**请求体：**

| 字段             | 类型     | 必填 | 说明                                 |
| -------------- | ------ | -- | ---------------------------------- |
| `code`         | string | 是  | 企业微信回调带回的授权码                       |
| `state`        | string | 是  | 通过 `bind_sessions` 获取、且属于当前用户的绑定状态 |
| `redirect_uri` | string | 是  | 必须与创建绑定会话时的 `redirect_uri` 完全一致    |

**处理顺序**：Bearer 鉴权 → 字段校验 → `redirect_uri` 格式 → 应用配置 → 回调白名单 → 原子消费 `state`（同时匹配 `state`、`app_key`、`redirect_uri`、`mode ∈ {self_hosted_bind_qr, self_hosted_bind_oauth}`、`bind_user_id=当前用户`、未使用、未过期）→ 调企业微信 `gettoken` / `auth/getuserinfo`（及内部成员 `getuserdetail`）→ 按租户内 `provider=wechat_work + open_id` 查找并绑定。

**绑定规则**：

- 目标社交账号不存在：创建 `SocialAccount` 并归属当前用户与当前租户；**不创建新 User，不签发 Token**；
- 已存在且属于当前用户：幂等成功，`already_bound=true`；
- 已存在但属于同租户其他用户：返回 409 `-10804`「该企业微信身份已绑定其他账号，请联系管理员」，不自动转移；
- 社交绑定唯一键为租户内 `(tenant, provider, open_id)`，同一用户可以绑定多个不同企微身份，同一身份不能在同租户重复绑定到多人。

**成功响应 `data`：**

| 字段               | 类型     | 说明                          |
| ---------------- | ------ | --------------------------- |
| `bound`          | bool   | 固定 `true`                   |
| `already_bound`  | bool   | 之前是否已绑定到当前用户（幂等标记）          |
| `social_account` | object | 绑定后的社交账号信息                  |
| `user`           | object | 当前用户简要信息（`id`、`username` 等） |

`social_account` 字段：`id`、`provider`、`provider_display`、`open_id`（`{corpid}:{身份值}`）、`identity_type`（`internal` / `external`）、`corpid`、`userid`、`openid`、`scope`、`created_at`。

```json
{
  "code": 0,
  "message": "success",
  "data": {
    "bound": true,
    "already_bound": false,
    "social_account": {
      "id": 7,
      "provider": "wechat_work",
      "provider_display": "企业微信",
      "open_id": "wwxxxxxxxxxxxxxxxx:zhangsan",
      "identity_type": "internal",
      "corpid": "wwxxxxxxxxxxxxxxxx",
      "userid": "zhangsan",
      "openid": null,
      "scope": "",
      "created_at": "2026-12-22 14:00:00"
    },
    "user": { "id": 12, "username": "alice", "nickname": "张三" }
  }
}
```

**失败示例：**

| HTTP | code            | message                     | 说明                                    |
| ---- | --------------- | --------------------------- | ------------------------------------- |
| 401  | -10002 / -10001 | 缺少 Token / Token 无效 / 登录已过期 | Bearer 用户 Token 缺失、失效、临时身份或已撤销（同 2.3） |
| 403  | -10103 / -10205 | Token 与当前应用租户不匹配 / 租户已停用    | 用户 Token 租户与应用租户不一致或租户停用              |
| 400  | -10601          | 缺少必要参数: state               | 缺少 code/state/redirect\_uri           |
| 400  | -10602          | state 无效或已过期                | state 非绑定模式 / 与他人或应用不匹配 / 已使用 / 已过期   |
| 400  | -10801          | 企业微信应用未配置，请联系管理员            | 应用未配置 CorpID/AgentId/Secret           |
| 400  | -10803          | 企业微信授权码无效或已过期               | 企业微信侧 errcode 40029/42007             |
| 409  | -10804          | 该企业微信身份已绑定其他账号，请联系管理员       | 同租户内该企微身份已属于其他用户                      |
| 502  | -10802          | 企业微信API调用失败                 | 企业微信接口异常或身份为空                         |
| 500  | -10901          | 服务内部错误                      | Secret 解密失败 / 未预期异常                   |
| 503  | -10901          | 服务暂时不可用，请稍后再试               | 安全缓存不可用                               |

> 绑定成功后写审计 `wechat_work.bind`（`detail` 含 `result`、`already_bound`、`login_mode`、`app_id`、`app_key`、`open_id`、`identity_type` 等，不含 `code` 与 Secret）。用户后续再通过该企微身份登录时即匹配到当前账号。

### 2.5 创建托管绑定票据 `POST /api/v1/wework/self_hosted/bind_tickets`

已登录用户需要将企业微信身份绑定到当前 UAIS 账号时调用。适用场景：应用不希望自行渲染企业微信二维码 / 自行处理绑定回调，而是由 UAIS 托管绑定页面完成**二次验证 + 企业微信授权 + 回调绑定 + 结果回跳**，首版采用整页跳转。租户后端拿到 `bind_url` 后，让浏览器整页跳转即可（`window.location.href = data.bind_url` 或服务端 302）。

**鉴权**：与 `2.3` 相同（应用签名请求头 + `Authorization: Bearer <当前用户 access_token>`，非临时身份，Token 租户与当前应用租户一致，用户状态正常）。

**请求体（JSON）：**

| 字段             | 类型     | 必填 | 说明                                                        |
| -------------- | ------ | -- | --------------------------------------------------------- |
| `redirect_uri` | string | 是  | 绑定结束后回跳的应用地址；必须为 HTTPS 绝对地址且已登记在该应用的 `callback_urls` 白名单中 |
| `scene`        | string | 否  | `qr`（默认，企业微信扫码授权）或 `oauth`（企业微信客户端内网页授权）                  |
| `scope`        | string | 否  | 仅 `oauth` 生效：`snsapi_base`（默认）或 `snsapi_privateinfo`      |
| `state`        | string | 否  | 应用自定义状态值，长度 ≤ 256；回调回跳时会原样附加到 `redirect_uri` 的 `state` 参数 |

**响应 `data`：**

| 字段           | 类型     | 说明                                                        |
| ------------ | ------ | --------------------------------------------------------- |
| `bind_url`   | string | UAIS 托管绑定页一次性入口地址：`{当前域名}/wework/bind?ticket=ww_bind_xxx` |
| `scene`      | string | 本次绑定的授权场景：`qr` / `oauth`                                  |
| `expires_in` | int    | 票据有效期（秒），固定 `900`（15 分钟），一次性使用                            |

```json
{
  "code": 0,
  "message": "success",
  "data": {
    "bind_url": "https://uais.example.com/wework/bind?ticket=ww_bind_xxxxxxxxxxxxxxxx",
    "scene": "qr",
    "expires_in": 900
  }
}
```

**处理顺序**：签名鉴权 → Bearer 用户鉴权 → 字段校验 → `scene` / `scope` 校验 → 应用状态与配置（`CorpID` / `AgentId` / `Secret` 齐全）→ `redirect_uri` 格式与回调白名单 → 签发票据（库中仅保存票据 SHA-256 哈希，原始票据只在 `bind_url` 中返回一次）。

**失败示例：** 除 `2.3` 的鉴权类错误（401 `-10002` / `-10001`、403 `-10103` / `-10205`、503 `-10901`）外：

| HTTP | code   | message                                               | 说明                                                     |
| ---- | ------ | ----------------------------------------------------- | ------------------------------------------------------ |
| 400  | -10601 | 缺少必要参数: redirect\_uri                                 | 缺少 `redirect_uri`                                      |
| 400  | -10602 | redirect\_uri 必须为 HTTPS 绝对地址 / redirect\_uri 不在回调白名单中 | 地址格式非法或未登记到应用回调白名单                                     |
| 400  | -10602 | 不支持的绑定场景 / 非法 scope                                   | `scene` 非 `qr` / `oauth`，或 `scope` 非法                  |
| 400  | -10602 | state 长度不能超过 256                                      | 应用自定义 `state` 过长                                       |
| 400  | -10801 | 企业微信应用未配置，请联系管理员                                      | 应用缺少 CorpID / AgentId / Secret                         |
| 429  | -10401 | 请求过于频繁                                                | 超出 `WECHAT_WORK_BIND_TICKET_RATE_LIMIT`（默认 30 次/分钟/应用） |

***

## 3. 通用错误码

| code   | HTTP      | 含义                                                  |
| ------ | --------- | --------------------------------------------------- |
| 0      | 200       | 成功                                                  |
| -10003 | 401       | 签名无效 / 请求头格式错误 / 时间戳超差 / nonce 重放 / Content-Type 非法 |
| -10205 | 403       | 租户已停用                                               |
| -10401 | 429       | 请求过于频繁（触发限流）                                        |
| -10502 | 403       | 应用已被禁用                                              |
| -10601 | 400       | 缺少必要参数                                              |
| -10602 | 400       | 参数格式错误 / 场景或 scope 非法 / 状态无效 / 仅支持 POST（405）        |
| -10801 | 400       | 企业微信应用未配置                                           |
| -10802 | 502       | 企业微信 API 调用失败                                       |
| -10803 | 400       | 企业微信授权码无效或已过期                                       |
| -10804 | 409       | 企业微信身份绑定冲突                                          |
| -10901 | 500 / 503 | 服务内部错误 / 安全缓存不可用                                    |

> 企业微信 API 调用失败（`-10802`）时，响应 `data` 会附带企业微信侧诊断字段：`wechat_errcode`（企业微信原始 `errcode`，如 `40013` 无效 CorpID、`40001` 无效 Secret、`60020` IP 不在可信 IP 列表）与 `wechat_errmsg`（企业微信原始 `errmsg`，已脱敏）；网络异常等无 `errcode` 场景仅返回 `wechat_errmsg`（如 `请求企业微信接口异常: ConnectionError`）。登录/绑定回调回跳 URL 中同样会附带 `wechat_errcode`、`wechat_errmsg` 查询参数（仅企业微信接口报错时出现），便于排查；日志仍记录同样的错误码与说明。

***

## 4. 限流与审计

### 4.1 限流

| 接口                                 | 环境变量                                    | 默认值        |
| ---------------------------------- | --------------------------------------- | ---------- |
| `login_sessions` / `bind_sessions` | `WECHAT_WORK_LOGIN_SESSION_RATE_LIMIT`  | 60 次/分钟/应用 |
| `token_exchanges` / `bindings`     | `WECHAT_WORK_TOKEN_EXCHANGE_RATE_LIMIT` | 30 次/分钟/应用 |
| `bind_tickets`                     | `WECHAT_WORK_BIND_TICKET_RATE_LIMIT`    | 30 次/分钟/应用 |

新接口 `/api/v1/wework/self_hosted/*` 与旧接口 `/api/v1/wework/self_hosted_qr/*` 共用上述限流配额。窗口由 `WECHAT_WORK_RATE_LIMIT_WINDOW_SECONDS` 控制，默认 60 秒；超限返回 429 `-10401`。

### 4.2 审计

`token_exchanges` 成功/失败均写入 `AuditLog`：

- `action`: `wechat_work.login`
- `detail`: `{"result": "success" | "failure", "reason": "", "login_mode": "self_hosted_qr" | "self_hosted_oauth", "app_id": ..., "app_key": ...}` 等；在消费 `state` 之前即失败的记录 `login_mode` 为 `self_hosted`
- `reason` 取值：`""`（成功）、`state_invalid`、`binding_required`、`wechat_auth_expired`、`wechat_api_error`、`wechat_not_configured`、`internal_error`

`bindings` 成功写入 `wechat_work.bind`；用户自助解绑写入 `wechat_work.unbind`；管理员解绑与合并分别写 `admin.wechat_work.unbind`、`admin.user.merge`。

审计内容脱敏，不记录 `code`、Token 与 Secret。

***

## 5. UAIS 托管绑定页（整页跳转）

租户后端调用 `2.5 bind_tickets` 拿到 `bind_url` 后，将浏览器**整页跳转**到该地址。绑定页由 UAIS 托管，用户在其中完成二次验证、企业微信授权，最终由 UAIS 完成绑定并 302 回跳应用的 `redirect_uri`。首版仅支持整页跳转，不提供弹窗 / iframe 嵌入（页面响应带 `frame-ancestors 'none'`）。

### 5.1 页面路由

| 方法与路径                                 | 说明                                                                                                                                                               |
| ------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `GET /wework/bind?ticket=ww_bind_xxx` | 票据入口：校验票据未使用、未过期、主体状态正常后，原子换取绑定会话（设置 Cookie `uais_wework_bind`），并 302 到 `/wework/bind` 以清洗地址栏中的票据。重复打开同一票据仅在 Cookie 已匹配该会话时重定向到绑定页，否则返回 400「绑定链接已使用」。            |
| `GET /wework/bind`                    | 绑定页：无票据参数，仅凭 Cookie 会话渲染。未完成二次验证时展示密码 / 短信验证表单（按可用方式展示）；已完成验证或降级时展示确认页与「前往企业微信授权绑定」按钮。                                                                           |
| `POST /wework/bind/verify/password`   | 表单字段 `password`，校验当前账号密码。成功写 `verification_method=password` 并 302 回 `/wework/bind`；失败返回 400 并提示剩余次数。                                                             |
| `POST /wework/bind/sms/send`          | 页面 fetch 调用（需带 `X-CSRFToken`），向当前账号已绑定手机号发送 6 位验证码（缓存 300 秒、60 秒冷却、日限与 IP 限频沿用短信通道策略），返回 JSON `{"code":0,"data":{"expires_in":300}}`。未配置短信或未绑定手机号返回 400。         |
| `POST /wework/bind/verify/sms`        | 表单字段 `code`，校验短信验证码。成功写 `verification_method=sms` 并 302 回 `/wework/bind`；错误返回 400；连续错误达上限清除验证码。                                                                  |
| `POST /wework/bind/start`             | 需已完成二次验证（或降级），签发 `self_hosted_bind_qr` / `self_hosted_bind_oauth` 专用 `state`（记录 `bind_user_id=当前用户`），并 302 整页跳转到企业微信授权地址。未验证时仅 302 回 `/wework/bind`，不签发 `state`。 |
| `GET /wework/bind/callback`           | 企业微信授权回调地址（`WECHAT_WORK_BIND_CALLBACK_URL`）。校验 `state` 与票据归属、主体状态、应用配置后消费 `state`，调用企业微信接口获取身份并执行绑定，最后 302 回跳应用 `redirect_uri`。                                  |

### 5.2 二次验证与降级规则

| 条件                               | 行为                                                                                          |
| -------------------------------- | ------------------------------------------------------------------------------------------- |
| 账号有可用密码（`has_usable_password()`） | 展示密码验证；需通过验证后方可发起授权                                                                         |
| 账号已绑定手机号且当前租户（或平台级）已配置短信通道       | 展示短信验证；需通过验证后方可发起授权                                                                         |
| 密码与短信均可用                         | 两种方式任选其一完成即可                                                                                |
| 密码不可用、短信可用                       | 仅展示短信验证                                                                                     |
| 密码可用、短信未配置或未绑定手机号                | **仅密码验证**（不展示短信；无短信配置不算降级）                                                                  |
| 密码不可用且短信不可用                      | **降级**：`verification_method=degraded`，免二次验证直接进入确认页，并明确提示「当前账号未设置可用密码且未配置短信服务，本次绑定已降级为免二次验证」 |
| 密码 / 短信验证码错误累计达 5 次              | 返回 429「验证失败次数过多，请返回应用重新发起绑定」；需重新获取票据                                                        |

短信通道可用性判定：租户级 `sms_provider=aliyun` 且 `sms_access_key_id` / `sms_access_key_secret` / `sms_sign_name` / `sms_template_code` 齐全；租户未单独配置时回退平台级短信配置（`SMS_PROVIDER=aliyun` 且四项齐全）。测试 / 开发环境的 `mock` 短信不算真实可用通道，不能阻止降级。

### 5.3 回调结果与回跳参数

绑定完成后 UAIS 302 回跳票据签发时的 `redirect_uri`（应用需自行从 `redirect_uri` 读取结果并展示；UAIS **不会**在回跳中携带任何 Token）：

| 参数                    | 说明                                                                                                                                                     |
| --------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `wework_bind`         | `success` 或 `error`                                                                                                                                    |
| `already_bound`       | 仅成功时出现：`true` 表示该企微身份此前已绑定到当前用户（幂等），`false` 表示本次新建绑定                                                                                                   |
| `wework_bind_code`    | 仅失败时出现：错误码，如 `-10804`（已绑定其他账号）、`-10801`（应用未配置）、`-10802`（企业微信接口失败）、`-10803`（授权码无效）、`-10901`（内部错误）、`-10103`（主体状态异常）、`-10602`（用户取消授权 / `state` 无效 / 票据过期） |
| `wework_bind_message` | 仅失败时出现：可直接展示给用户的中文提示（如「该企业微信身份已绑定其他账号，请联系管理员处理」「用户取消授权或授权失败」）                                                                                          |
| `wechat_errcode`      | 仅企业微信接口报错（`-10802` 等）时出现：企业微信原始 `errcode`，便于排查                                                                                                            |
| `wechat_errmsg`       | 仅企业微信接口报错时出现：企业微信原始 `errmsg`（已脱敏）；网络异常时为异常类型说明                                                                                                        |
| `state`               | 仅签发票据时传入了应用自定义 `state` 才出现，原样回传                                                                                                                        |

行为约束：

- 绑定成功只创建 / 复用 `SocialAccount`（`provider=wechat_work`，`open_id={corpid}:{身份值}`），**不创建 User、不签发 Token、不按手机号自动合并**，并写审计 `wechat_work.bind`；
- 同一企微身份已绑定同租户其他用户：回跳 `wework_bind=error&wework_bind_code=-10804`，不转移绑定；
- `state` 一次性：重复回调同一 `state` 返回 400 错误页；票据缺失 / 过期 / `state` 与票据不匹配返回 400 错误页；
- 回调结束（含失败、取消）后清除绑定会话 Cookie，并标记票据完成，不可重复使用。

### 5.4 安全防护

- 绑定票据格式 `ww_bind_<随机串>`，有效期 900 秒、一次性；数据库仅保存票据 SHA-256 哈希；
- 票据换会话采用条件更新（防并发重放），成功后 302 清洗地址栏；绑定会话 Cookie `uais_wework_bind` 为 `HttpOnly`、`SameSite=Lax`、HTTPS 下 `Secure`、`Path=/wework`，数据库仅保存会话 SHA-256 哈希；
- 服务端渲染表单全程受 Django CSRF 保护；页面响应带 `Cache-Control: no-store`、`Pragma: no-cache`、`Referrer-Policy: no-referrer`、`X-Content-Type-Options: nosniff` 与 CSP（`form-action 'self'`、`frame-ancestors 'none'`）；
- 企业微信绑定 `state` 绑定当前票据的用户（`bind_user_id`）、`app_key`、`redirect_uri` 与绑定专用模式，只能用于本流程；回调只按 `auth_state` 关联票据，不信任 URL 中其他身份参数；
- 页面仅展示脱敏手机号（如 `138****8000`）；日志与审计不记录票据原文、短信验证码、授权码与 Secret；
- 未完成二次验证无法触发企业微信授权；主体（应用 / 租户 / 用户）停用或跨租户时拒绝进入与回调。

### 5.5 环境变量与部署

| 变量                                   | 默认值  | 说明                                                                                                                                                                                                   |
| ------------------------------------ | ---- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `WECHAT_WORK_BIND_CALLBACK_URL`      | 空    | UAIS 托管绑定回调地址（完整 URL，如 `https://uais.example.com/wework/bind/callback`）。留空时若配置了 `WECHAT_WORK_CALLBACK_URL`，取其同域 `/wework/bind/callback`；否则取当前请求域名 `/wework/bind/callback`。需在企业微信后台可信域名 / 网页授权回调域范围内。 |
| `WECHAT_WORK_BIND_TICKET_RATE_LIMIT` | `30` | `bind_tickets` 接口限流（次/分钟/应用）                                                                                                                                                                         |

***

## 6. 文档版本与变更记录

| 版本     | 日期         | 变更说明                                                                                                                                                                                                                          |
| ------ | ---------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| V\_1.0 | 2026-12-19 | 首版：新增 `/api/v1/wework/*` 自托管二维码登录接口文档（签名鉴权、login\_sessions、token\_exchanges、错误码、限流与审计）                                                                                                                                        |
| V\_1.1 | 2026-12-22 | 统一 `self_hosted` 接口；`login_sessions` 新增 `scene`（`qr`/`oauth`）与 `scope` 按场景下发物料；新增网页授权 `self_hosted_oauth` 换取流程；旧 `self_hosted_qr/*` 路径兼容保留                                                                                    |
| V\_1.2 | 2026-12-22 | 新增 `self_hosted/bind_sessions` 与 `self_hosted/bindings` 自助绑定接口（应用签名 + 用户 Bearer 双鉴权）；支持同租户多企微应用 / 多企微号绑定与 `wechat_work.bind` 审计；补充绑定 `state` 模式隔离与错误码                                                                         |
| V\_1.3 | 2026-12-22 | 新增 `self_hosted/bind_tickets` 一次性绑定票据接口与 UAIS 托管绑定页（`/wework/bind*`）：绑定前强制二次验证（密码 / 短信，无可用方式时降级）、整页跳转授权、回调完成绑定并 302 回跳应用携带 `wework_bind` 结果；补充回调地址环境变量与限流配置                                                                   |
| V\_1.4 | 2026-12-22 | 调整企业微信登录新用户落库规则：未命中社交绑定时先按手机号、再按企业微信账号与 UAIS 登录名（大小写不敏感）匹配同租户已有用户并自动建立绑定；均未命中时按企业微信字段映射创建新用户（`username` 取 `userid` / `openid`）                                                                                                |
| V\_1.5 | 2026-12-22 | 登录成功响应新增 `created_new_user`（本次是否实际新建用户）与 `mismatched_fields`（未新建用户时，映射字段 `username` / `nickname` / `avatar` / `department` / `email` / `phone` 与已有用户不一致的字段名列表；空值与 `null` 视为一致；新建用户与临时身份为 `[]`）；明确二者仅作诊断、不影响登录结果；同步成功响应示例与字段说明 |
| V\_1.6 | 2026-12-23 | 登录成功响应新增 `must_change_password`（是否需要强制修改密码；落库用户取 `user.must_change_password`，临时身份固定 `false`），同步字段说明与成功响应示例                                                                                                                    |
| V\_1.7 | 2026-12-23 | 首次自动落库创建的企业微信新用户默认 `must_change_password=true`（随机密码须强制改密），登录成功响应与示例返回 `true`；已有用户按自身标志返回                                                                                                                                      |
| V\_1.8 | 2026-12-26 | 企业微信接口失败（`-10802`）时返回企业微信侧诊断信息：API 响应 `data` 增加 `wechat_errcode`、`wechat_errmsg`，托管登录 / 托管绑定回跳 URL 增加同名查询参数，便于接入方排查                                                                                                                                      |
