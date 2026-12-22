> **文档创建时间**: 2026-12-19 10:00:00
> **最后修改时间**: 2026-12-22 10:00:00
> **当前版本**: V\_1.1
> **适用对象**: 接入租户自托管企业微信登录（二维码 / 网页授权）的租户后端开发者、AI Agent
> **核心目标**: 提供 `/api/v1/wework/*` 自托管企业微信登录接口的完整签名规范、按场景下发物料、入参出参与错误码定义
> **文档简略描述**: V1.1：统一自托管登录会话与换取接口，通过 `scene` 按需下发二维码或网页授权物料，新增网页授权场景 `self_hosted_oauth`；托管登录接口见 API\_01\_AUTH §2.15

***

# 企业微信自托管登录 API 子文档 `/api/v1/wework/`

> AI 对接前请先读本文件，不要仅凭主路由概览作答。接入步骤与完整示例见 [企业微信登录编码指引\_v1.0.md](../企业微信登录编码指引_v1.0.md)。

## 大纲

- [1. 通用约定与签名鉴权](#1-通用约定与签名鉴权)
- [2. 接口清单](#2-接口清单)
- [3. 通用错误码](#3-通用错误码)
- [4. 限流与审计](#4-限流与审计)
- [5. 文档版本与变更记录](#5-文档版本与变更记录)

***

## 1. 通用约定与签名鉴权

本命名空间仅允许**租户后端**调用，不使用 `/api/v1/auth/*` 的应用级 URL `access_token`，也不使用用户 Bearer Token；`TokenAuthenticationMiddleware` 对本前缀跳过鉴权，接口内部使用应用服务端签名鉴权。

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

| 字段             | 类型     | 必填 | 说明                                                                    |
| -------------- | ------ | -- | --------------------------------------------------------------------- |
| `redirect_uri` | string | 是  | 租户自己的 HTTPS 回调页地址，须在应用回调白名单中精确匹配；须为 `https://`、有主机名、无 `#`、无空白、≤512 字符 |
| `scene`        | string | 否  | 登录场景：`qr`（二维码，默认）或 `oauth`（企业微信网页授权直接登录）；其他值返回 400 `-10602` «参数格式错误: scene» |
| `scope`        | string | 否  | 仅 `scene=oauth` 生效，`snsapi_base`（默认）或 `snsapi_privateinfo`；其他非法值返回 400 `-10602` «参数格式错误: scope»；`scene=qr` 时不生效 |

```json
{ "redirect_uri": "https://app.example.com/wework/callback", "scene": "qr" }
```

```json
{ "redirect_uri": "https://app.example.com/wework/callback", "scene": "oauth", "scope": "snsapi_base" }
```

**处理顺序**：请求体解析 → `redirect_uri` 格式 → `scene` / `scope` 校验 → 应用企业微信配置完整性（`-10801`）→ JS SDK 地址配置（仅 `scene=qr` 校验，非法 `-10901`）→ 回调白名单（`-10602`）→ 未落库策略（`-10602`）→ 创建 `state`（`scene=qr` 为 `self_hosted_qr`，`scene=oauth` 为 `self_hosted_oauth`；TTL 600 秒）。

**成功响应 `data` 公共字段：**

| 字段             | 类型     | 说明                                  |
| -------------- | ------ | ----------------------------------- |
| `scene`        | string | 本次下发的登录场景：`qr` 或 `oauth`           |
| `appid`        | string | 企业微信 CorpID                        |
| `agentid`      | string | 企业微信应用 AgentId                      |
| `redirect_uri` | string | 原样返回的回调地址                           |
| `state`        | string | 一次性登录状态，租户后端须绑定当前浏览器 HttpOnly 会话   |
| `expires_in`   | int    | `state` 有效期，固定 `600` 秒              |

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

| 字段             | 类型     | 说明                                                              |
| -------------- | ------ | --------------------------------------------------------------- |
| `scope`        | string | 本次网页授权 scope：`snsapi_base` 或 `snsapi_privateinfo`              |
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
| 400  | -10602 | 参数格式错误: scene          |
| 400  | -10602 | 参数格式错误: scope          |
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
5. 按应用未落库策略完成用户匹配/创建并签发 Token；`scope` 与 `login_mode`（`self_hosted_qr` / `self_hosted_oauth`）写入 Token 与审计，新用户社交账号 `extra_data.scope` 记录授权 scope；
6. 成功/失败均写审计。

**成功响应 `data`：**

| 字段              | 类型             | 说明                     |
| --------------- | -------------- | ---------------------- |
| `access_token`  | string         | 用户 Access Token        |
| `refresh_token` | string         | 用户 Refresh Token（单次轮换） |
| `token_type`    | string         | 固定 `Bearer`            |
| `expires_in`    | int            | Access Token 有效期（秒）    |
| `persisted`     | bool           | 是否为落库用户；`false` 表示临时身份 |
| `user`          | object \| null | 落库用户信息，临时身份为 `null`    |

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
    "user": {
      "id": 12,
      "tenant_id": 1,
      "username": "wechat_work_wwxxx_zhangsan",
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
    "user": null
  }
}
```

临时身份 Token 仅可访问 `GET /api/v1/auth/me`、`GET/PUT /api/v1/auth/me/profile`、`POST /api/v1/auth/token/refresh`、`POST /api/v1/auth/logout`；其 refresh token 有效期由 `WECHAT_WORK_TRANSIENT_REFRESH_TOKEN_EXPIRE_SECONDS` 控制（默认 7200 秒）。

> 兼容说明：旧接口 `POST /api/v1/wework/self_hosted_qr/token_exchanges` 保留并以同一逻辑处理，同时接受 `self_hosted_qr` 与 `self_hosted_oauth` 两种 `state`。

**失败示例：**

| HTTP | code   | message                         | 说明                          |
| ---- | ------ | ------------------------------- | --------------------------- |
| 400  | -10601 | 缺少必要参数: code                    | 缺少 code/state/redirect\_uri |
| 400  | -10602 | 参数格式错误: state                   | 空串或非字符串                     |
| 400  | -10602 | state 无效或已过期                    | state 未命中或已使用/过期/绑定不匹配      |
| 400  | -10602 | 回调地址不在白名单内                      | redirect\_uri 与白名单不一致       |
| 400  | -10801 | 企业微信应用未配置，请联系管理员                | 应用未配置 CorpID/AgentId/Secret |
| 400  | -10803 | 企业微信授权码无效或已过期                   | 企业微信侧 errcode 40029/42007   |
| 409  | -10804 | 该手机号已存在 UAIS 账号，请先登录原账号后再绑定企业微信 | 禁止按手机号自动合并                  |
| 409  | -10804 | 企业微信身份绑定冲突，请联系管理员               | 同一 open\_id 已绑定其他内部/外部身份类型  |
| 502  | -10802 | 企业微信API调用失败                     | 企业微信接口异常或身份为空               |
| 500  | -10901 | 服务内部错误                          | Secret 解密失败/未预期异常           |
| 503  | -10901 | 服务暂时不可用，请稍后再试                   | 安全缓存不可用                     |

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
| -10602 | 400       | 参数格式错误 / 场景或 scope 非法 / 状态无效 / 仅支持 POST（405）    |
| -10801 | 400       | 企业微信应用未配置                                           |
| -10802 | 502       | 企业微信 API 调用失败                                       |
| -10803 | 400       | 企业微信授权码无效或已过期                                       |
| -10804 | 409       | 手机号已存在 UAIS 账号或企业微信身份绑定冲突                           |
| -10901 | 500 / 503 | 服务内部错误 / 安全缓存不可用                                    |

***

## 4. 限流与审计

### 4.1 限流

| 接口                | 环境变量                                    | 默认值        |
| ----------------- | --------------------------------------- | ---------- |
| `login_sessions`  | `WECHAT_WORK_LOGIN_SESSION_RATE_LIMIT`  | 60 次/分钟/应用 |
| `token_exchanges` | `WECHAT_WORK_TOKEN_EXCHANGE_RATE_LIMIT` | 30 次/分钟/应用 |

新接口 `/api/v1/wework/self_hosted/*` 与旧接口 `/api/v1/wework/self_hosted_qr/*` 共用上述限流配额。窗口由 `WECHAT_WORK_RATE_LIMIT_WINDOW_SECONDS` 控制，默认 60 秒；超限返回 429 `-10401`。

### 4.2 审计

`token_exchanges` 成功/失败均写入 `AuditLog`：

- `action`: `wechat_work.login`
- `detail`: `{"result": "success" | "failure", "reason": "", "login_mode": "self_hosted_qr" | "self_hosted_oauth", "app_id": ..., "app_key": ...}` 等；在消费 `state` 之前即失败的记录 `login_mode` 为 `self_hosted`
- `reason` 取值：`""`（成功）、`state_invalid`、`binding_required`、`wechat_auth_expired`、`wechat_api_error`、`wechat_not_configured`、`internal_error`

审计内容脱敏，不记录 `code`、Token 与 Secret。

***

## 5. 文档版本与变更记录

| 版本     | 日期         | 变更说明                                                                                   |
| ------ | ---------- | -------------------------------------------------------------------------------------- |
| V\_1.0 | 2026-12-19 | 首版：新增 `/api/v1/wework/*` 自托管二维码登录接口文档（签名鉴权、login\_sessions、token\_exchanges、错误码、限流与审计） |
| V\_1.1 | 2026-12-22 | 统一 `self_hosted` 接口；`login_sessions` 新增 `scene`（`qr`/`oauth`）与 `scope` 按场景下发物料；新增网页授权 `self_hosted_oauth` 换取流程；旧 `self_hosted_qr/*` 路径兼容保留 |
