# 企业微信接入 API 子文档 `/api/v1/wework/`

> **最后修改时间**: 2026-12-29 16:00:00
> **当前版本**: V\_1.26
> **适用对象**: 接入租户企业微信登录（二维码 / 网页授权）与自助绑定的接入端前端、后端开发者、AI Agent
> **核心目标**: 描述备案限制下**唯一有效**的企业微信接入路径：公开物料接口 + 统一回调（GET 302 转发默认 / POST JSON 服务端转发可选）+ 一次性登录交换码换取 Token + 自助绑定身份确认，含入参出参、错误码、限流与审计
> **文档简略描述**: V1.26 绑定成功先提示后跳转与绑定码已绑定拦截：托管绑定页绑定成功不再直接 302 裸跳回应用，而是返回 UAIS 成功提示页（「绑定成功」+ 已绑定无需重复/已导入手机号说明 + 约 2 秒倒计时自动跳转 +「继续前往」按钮，目标地址仍为票据 `redirect_uri` 并带结果参数）；自助绑定确认页同样先展示成功提示约 2 秒后再跳转。绑定码场景下目标账号若已在当前应用 CorpID 下绑定企业微信，单人码入口/多人码已登录入口直接结果页 400 提示「该账号已绑定该应用的企业微信，无需重复绑定；如需更换绑定，请联系管理员解绑。」且不签发绑定票据；多人通用码 `/api/v1/public/wecom-bind/<code>/start` 返回 409 `-10804` 同文案且不签发绑定票据；绑定其他 CorpID 仍允许绑定；回调阶段并发命中 `already_bound` 时按绑定失败页提示而非成功。V1.25 企业微信绑定导入手机号：绑定成功时若目标账号未填写手机号且允许导入（默认导入），将企业微信手机号导入为账号手机号；自助绑定确认页提供「导入企业微信手机号」勾选项（默认勾选，仅目标账号未填手机号且已获取企微手机号时展示），确认接口新增可选 `import_phone`（bool，默认 `true`，传 `false` 不导入）；托管绑定页 `/wework/bind` 确认态提供同一勾选项（默认勾选）；账号已有手机号不覆盖，同租户手机号冲突时跳过导入且不阻断绑定；绑定结果响应与 `wechat_work.bind` 审计新增 `phone_imported`。V1.24 明确一键登录接入硬性要求：在 §1.4 接入流程指引、§2.1 公开登录物料、§2.2 公开绑定物料中醒目标注「接入端前端必须直接顶层跳转接口返回的 `authorize_url`（不要自行拼接企微授权地址），一键登录才能拿到第一方 Cookie」，并说明自行拼接 `https://open.weixin.qq.com/...` 会跳过 UAIS 浏览器绑定入口、导致一键登录后账号选择页校验失败（403「请在发起企业微信登录的同一浏览器中完成操作，或重新使用企业微信登录」）。V1.23 修复企业微信一键登录（网页授权）后账号选择页误报「请在发起企业微信登录的同一浏览器中完成操作，或重新使用企业微信登录」：① `scene=oauth` 的 `authorize_url` 改为返回 UAIS 浏览器绑定入口 `GET /api/v1/wework/public/login_sessions/<state>/authorize`（绑定为 `/api/v1/wework/public/bind_sessions/<state>/authorize`），顶层导航写入第一方 HttpOnly Cookie 后再 302 到企业微信授权页，并刷新 `state.browser_token_hash`，不再依赖跨站 XHR 下发的 Cookie；② 登录态浏览器 Cookie 改为按 state 派生名称 `uais_wework_login_state_<state 后 12 位>`（兼容读取旧固定名 `uais_wework_login_state`），多次发起登录互不覆盖；③ 账号选择页 pending 解析遍历 `uais_wecom_pending` 与全部 `uais_wework_login_state*` Cookie，任一匹配即通过，避免残留 `uais_wecom_pending` 遮蔽有效登录 Cookie；同步 §1.3、§1.4、§2.1、§2.2、§2.3.1、§2.3.2。V1.22 用户端表现修正：绑定冲突文案去掉 `CorpID` 等技术术语并统一提示「请联系管理员解绑」；待绑定企业微信身份增加 `corp_name`（企业微信所属公司名称）用于页面展示，登录选择页不展示应用/租户与 CorpID，只保留精简说明；自助绑定确认页展示所属企业名称；服务端 POST 绑定回调失败时 `data.redirect_url` 改为 UAIS 错误提示页 `/wecom-bind/error?token=...`（不再跳回接入端携带 `wework_bind=error` 参数）；托管绑定错误页/确认页解绑文案调整为联系管理员；同步 §1.4、§2.3、§2.5。V1.21 多企业微信绑定规则调整：同一 UAIS 用户可绑定多个企业微信身份（按 CorpID 区分，每个 CorpID 下最多绑定一个身份；不同 CorpID 可分别绑定），同一企微身份仍只能绑定同租户一个 UAIS 账号；同一 CorpID 下其他身份冲突提示为「该账号在当前企业（CorpID 相同）下已绑定其他企业微信身份，请先解绑后再绑定」，跨 CorpID 不冲突；社交账号列表/解绑/管理端解绑审计补充 `corpid` 字段；管理端合并用户新增同 CorpID 多绑定冲突守卫（409）；同步 §2.3.1、§2.3.2、§2.5。V1.20 查漏补缺：① POST JSON 绑定回调补齐与 GET 一致的冲突预校验（身份已绑其他账号/目标账号已绑其他企业微信含 CorpID 不匹配），进入确认页前即返回 409 与带 `wework_bind=error` 的 `redirect_url`；② 确认页与确认接口对确认阶段记录失效给出具体原因（应用已禁用/企业微信登录已关闭/租户已停用/绑定账号不存在/不属于当前应用租户/账号已被禁用），不再笼统提示；③ 托管绑定页入口与二次验证（密码/短信）路径对账号/租户/应用状态异常改为展示具体提示；④ 绑定码入口补充所属租户停用、单绑账号不属于绑定码租户、企业微信应用与绑定码租户不匹配校验。V1.19 补齐绑定冲突与账号校验提示：统一回调绑定前置校验补充目标账号不存在/不属于当前应用租户/已禁用、待绑定企业微信身份已绑定其他 UAIS 账号、目标账号已绑定其他企业微信身份（含 CorpID 不匹配单独提示需先解绑）；托管绑定页（`/wework/bind*`）回调失败同样留在 UAIS 以「绑定未完成」页面提示，不再 302 携带 `wework_bind=error` 回跳接入端；版本记录同步。V1.18 自助绑定错误提示留在 UAIS：浏览器绑定流程中，统一回调进入确认页前的绑定失败、确认页取消/绑定冲突/账号禁用/企微接口失败/内部错误等会中断绑定的场景，均在 UAIS 页面直接提示（`GET` 绑定回调返回 UAIS 提示页，确认页显示错误并停留在本页），不再携带 `wework_bind=error` 等错误参数跳回接入端；只有绑定成功才携带 `wework_bind=success` 回跳；确认接口取消/失败响应不再返回 `redirect_url`，仅成功返回。POST JSON 服务端转发模式的响应契约保持不变。V1.17 企业微信设置新增「扫码登录 redirect_uri」「扫码绑定 redirect_uri」两个应用级配置项（管理后台「微信配置 → 企业微信」或管理端 API `wechat_work_login_redirect_uri` / `wechat_work_bind_redirect_uri`）：配置后登录/绑定流程统一使用配置值作为企业微信 OAuth `redirect_uri`，请求可省略 `redirect_uri`（传则必须与配置一致，不一致 400 `-10602`），不再依赖基础配置 `callback_urls`（授权回调地址）白名单；未配置时保留原有兼容方式（请求必传且须为 HTTPS 并命中 `callback_urls`）。V1.15 安全审计整改：① 公开登录/绑定物料下发随机 HttpOnly Cookie（`uais_wework_login_state` / `uais_wework_bind_state`），服务端仅存哈希，统一回调 GET 校验发起浏览器，绑定 Cookie 不再使用 `sha256(state)`；② 所有登录回跳 URL 改为一次性短效交换码参数 `exchange_code`（60 秒，避免与企微授权码 `code` 冲突），新增 `POST /api/v1/wework/public/token_exchanges`（请求体 `code`）换取 Token，URL 不再携带 Token；③ 自助绑定统一回调改为创建 300 秒待确认记录并跳转 `/wecom-bind/confirm`，须经确认页/确认接口显式确认后才落库；POST JSON 绑定返回 `status=need_confirmation` + `confirm_token` + `confirm_url`；④ 历史不符合「单次使用且带有效期」的单人绑定码由迁移停用，校验层与后台修改接口强制约束。V1.14：按备案限制清理过时端点；V1.13：统一回调新增 POST JSON 变体；V1.12：新增公开物料与统一回调；V1.11：已绑定用户被禁用（`status≠1`）返回 403 `-10102` 并写失败审计（`reason=user_disabled`）；V1.10：账号选择安全加固（`uais_wecom_pending` Cookie 绑定发起浏览器）；V1.9：未绑定身份改为 `status=need_account_choice` + `pending_token` + `choice_url`（600 秒），经 `/wecom-login/choice` 选择「我有账号 / 我没有账号」后回跳 `redirect_url` 带交换码；V1.8：企微接口失败返回 `wechat_errcode`/`wechat_errmsg`；V1.6/V1.7：登录响应含 `must_change_password`；V1.5：新增 `created_new_user`、`mismatched_fields`

***

## 大纲

- [1. 通用约定](#1-通用约定)
  - [1.1 请求约束](#11-请求约束)
  - [1.2 响应包装](#12-响应包装)
  - [1.3 state 与模式](#13-state-与模式)
  - [1.4 接入流程指引（接入方必读）](#14-接入流程指引接入方必读)
  - [1.5 redirect_uri 配置规则（V1.17）](#15-redirect_uri-配置规则v117)
- [2. 接口清单](#2-接口清单)
  - [2.1 公开登录物料 `POST /api/v1/wework/public/login_sessions`](#21-公开登录物料-post-apiv1weworkpubliclogin_sessions)
  - [2.2 公开绑定物料 `POST /api/v1/wework/public/bind_sessions`](#22-公开绑定物料-post-apiv1weworkpublicbind_sessions)
  - [2.3 统一回调 `GET / POST /api/v1/wework/self_hosted/callback`](#23-统一回调-get--post-apiv1weworkself_hostedcallback)
  - [2.4 登录交换码换取 Token `POST /api/v1/wework/public/token_exchanges`](#24-登录交换码换取-token-post-apiv1weworkpublictoken_exchanges)
  - [2.5 自助绑定身份确认 `GET /wecom-bind/confirm` 与 `POST /api/v1/public/wecom-bind/confirm`](#25-自助绑定身份确认-get-wecom-bindconfirm-与-post-apiv1publicwecom-bindconfirm)
- [3. 通用错误码](#3-通用错误码)
- [4. 限流与审计](#4-限流与审计)
- [5. 文档版本与变更记录](#5-文档版本与变更记录)

***

## 1. 通用约定

**固定前提（备案限制）**：企业微信后台的「网页授权及 JS-SDK 可信域名 / 扫码登录回调域」只能填写接入端自有已备案域名，无法指向 UAIS 域名。因此本命名空间现行有效接口如下，接入端只需开发一个 `redirect_uri` 回调端点，并在收到登录交换码后调用 UAIS 交换接口：

| 接口 | 调用方 | 鉴权 |
| --- | --- | --- |
| `POST /api/v1/wework/public/login_sessions` | 接入端前端（浏览器） | 无签名，凭 `app_key`；下发 `uais_wework_login_state` Cookie |
| `POST /api/v1/wework/public/bind_sessions` | 接入端前端（浏览器） | 用户 `Authorization: Bearer <access_token>`；下发 `uais_wework_bind_state` Cookie |
| `GET/POST /api/v1/wework/self_hosted/callback` | 接入端回调端点（浏览器 302 或服务端 POST） | 无签名；GET 校验发起浏览器 Cookie；POST 绑定模式需用户 Bearer |
| `POST /api/v1/wework/public/token_exchanges` | 接入端后端或前端 | 无签名，凭 `app_key` + 一次性交换码 `code` |
| `GET /wecom-bind/confirm`、`POST /api/v1/public/wecom-bind/confirm` | 用户浏览器（绑定确认页） | 无签名，凭一次性确认凭证 `token` |

> 接入流程概览见下方 §1.4；登录后是否引导绑定及判断字段见 [API\_01\_AUTH.md](./API_01_AUTH.md) §2.1。**接入方统一以 `document/apis/` 下文档为准。** 本命名空间**不使用 AppSecret 签名**；`TokenAuthenticationMiddleware` 对本前缀跳过全局 JWT 鉴权，绑定接口内部按需校验用户 Bearer。

### 1.1 请求约束

| 约束 | 说明 | 违规响应 |
| --- | --- | --- |
| 方法 | `public/*` 仅 `POST`；统一回调支持 `GET` / `POST` | 405 `-10602` |
| 路径 | 无尾斜杠，完全匹配 | — |
| 请求体 | JSON 对象，≤ 16384 字节；`Content-Type: application/json`（可带 `; charset=utf-8`） | 400 `-10602` |
| 响应头 | 所有响应带 `Cache-Control: no-store`；回调 302 额外带 `Referrer-Policy: no-referrer` | — |
| 跨域 | 公开物料接口由动态 CORS 按应用 `cors_origins` 放行，允许 `Authorization` 头与 credentials | — |

### 1.2 响应包装

统一 JSON 包装：

```json
{ "code": 0, "message": "success", "data": { } }
```

失败时 `code` 为负值错误码、`message` 为中文说明，`data` 视场景为 `null` 或携带诊断字段（如 `redirect_url`、`wechat_errcode`/`wechat_errmsg`）。

### 1.3 state 与模式

- `state` 有效期固定 600 秒、一次性，原子消费（`consume_state_bound`），记录 `app_key`、`redirect_uri`、`scope`、`mode`、`bind_user_id`（仅绑定）、`client_state`（业务 `state`，≤256 字符）、`browser_token_hash`（发起浏览器绑定哈希）；
- 登录模式：`self_hosted_qr`（二维码）、`self_hosted_oauth`（企微客户端内网页授权）；绑定模式：`self_hosted_bind_qr`、`self_hosted_bind_oauth`；
- 绑定 `state` 只能完成绑定，不能用于登录换 Token；登录 `state` 不能用于绑定；
- 浏览器绑定：`POST /api/v1/wework/public/login_sessions` / `bind_sessions` 生成高熵随机令牌写入 HttpOnly Cookie（登录为 `uais_wework_login_state_<state 后 12 位>`，兼容读取旧固定名 `uais_wework_login_state`；绑定为 `uais_wework_bind_state`；`SameSite=Lax`、`Secure` 随协议、`Path=/`、600 秒），数据库仅保存 `hash_browser_token(令牌)`；`scene=oauth` 响应返回的 `authorize_url` 为 UAIS 浏览器绑定入口（`GET /api/v1/wework/public/login_sessions/<state>/authorize` / `bind_sessions/<state>/authorize`），前端顶层跳转该地址后，UAIS 重新生成随机令牌写入第一方 Cookie、刷新 `state.browser_token_hash` 并 302 到企业微信授权地址（避免跨站 XHR 下发的 `SameSite=Lax` Cookie 被浏览器拦截导致一键登录后校验失败）；GET 统一回调仅当 `state.browser_token_hash` 非空时校验对应 Cookie（登录按 state 派生名或旧固定名任一匹配），缺失或不匹配返回 403 且**不消费 state**；历史/签名签发的无哈希 `state` 跳过该校验以保持兼容；
- 应用/租户校验口径：应用不存在 401 `-10501`；应用停用 403 `-10502`；租户停用 403 `-10205`；未开启企微登录 403 `-10805`；`redirect_uri` 校验规则见 §1.5（优先使用企业微信设置中的配置值，未配置时回退 `callback_urls` 白名单，不匹配/不在白名单 400 `-10602`）。

### 1.4 接入流程指引（接入方必读）

接入方只需提供一个已备案域名的 `redirect_uri` 回调端点，推荐使用「GET 302 转发」；服务端场景可选用「POST JSON 转发」。接入前请先在管理后台「应用 → 微信配置 → 企业微信」填写「扫码登录 redirect_uri」与「扫码绑定 redirect_uri」（见 §1.5）；配置后请求可省略 `redirect_uri`，也无需再配置授权回调地址白名单。

> **⚠️ 一键登录（`scene=oauth`）硬性要求**：接入端前端必须直接顶层跳转接口返回的 `authorize_url`（不要自行拼接企微授权地址），一键登录才能拿到第一方 Cookie。若前端自行拼接 `https://open.weixin.qq.com/connect/oauth2/authorize?...` 会跳过 UAIS 浏览器绑定入口，浏览器无法写入第一方绑定 Cookie，一键登录后进入账号选择页会返回 403「请在发起企业微信登录的同一浏览器中完成操作，或重新使用企业微信登录」。绑定流程（`scene=oauth`）同理。

**（1）登录流程**

1. 接入方前端（同一浏览器）调用 `POST /api/v1/wework/public/login_sessions`（`app_key`、`scene`、`scope`、`state`，已配置「扫码登录 redirect_uri」时 `redirect_uri` 可省略，否则必传），跨域请求需带 `credentials`；响应下发 HttpOnly Cookie（登录态名为 `uais_wework_login_state_<state 后 12 位>`，兼容旧固定名 `uais_wework_login_state`）并返回二维码/网页授权物料。
2. 前端渲染二维码（`qr_login_url` / `js_sdk_url`）或在企微客户端内**顶层跳转** `authorize_url`（`scene=oauth` 时为 UAIS 浏览器绑定入口 `/api/v1/wework/public/login_sessions/<state>/authorize`，UAIS 写入第一方 Cookie 后 302 到 `https://open.weixin.qq.com/connect/oauth2/authorize?...`）。**接入端前端必须直接顶层跳转接口返回的 `authorize_url`（不要自行拼接企微授权地址），一键登录才能拿到第一方 Cookie**；自行拼接企微授权地址会跳过 UAIS 浏览器绑定入口，导致一键登录后账号选择页校验失败（403「请在发起企业微信登录的同一浏览器中完成操作，或重新使用企业微信登录」）。
3. 企业微信回调接入方 `redirect_uri?code=<企微授权码>&state=<UAIS state>`；接入方回调端点将其**原样 302** 到 UAIS `GET /api/v1/wework/self_hosted/callback?code=...&state=...`。
4. UAIS 处理并 302：
   - 已绑定：回跳 `redirect_uri?exchange_code=<一次性交换码>&state=<业务 state>`（URL 不含 Token）；
   - 未绑定：跳 UAIS `/wecom-login/choice?token=<pending_token>` 并下发 `uais_wecom_pending`，用户选择「我有账号 / 我没有账号」完成后回跳 `redirect_uri` 带 `exchange_code`；
   - 失败：回跳 `redirect_uri` 带 `error_code`、`error_message`（及可选 `state`）。
5. 接入方回调端点**区分两次到达**：第一次带企微 `code` + `state`（无结果参数）；第二次登录成功带 `exchange_code`（不是 `code`，避免与企微授权码冲突），调用 `POST /api/v1/wework/public/token_exchanges`（body `{app_key, code: exchange_code}`）换取 `access_token`/`refresh_token` 等登录结果，清理地址栏后进入业务。

接入方回调端点参考判断顺序（GET 转发模式）：

```python
params = request.GET
result_keys = {"exchange_code", "wework_bind", "error_code"}
if params.get("code") and params.get("state") and not (result_keys & set(params.keys())):
    return redirect("https://uais.example.com/api/v1/wework/self_hosted/callback?" + urlencode(
        {"code": params["code"], "state": params["state"]}))
if "error_code" in params:
    return handle_login_error(params)          # error_code / error_message
if "wework_bind" in params:
    return handle_bind_result(params)          # wework_bind / already_bound / wework_bind_code / wework_bind_message
if "exchange_code" in params:
    body = post_json("https://uais.example.com/api/v1/wework/public/token_exchanges",
                     {"app_key": APP_KEY, "code": params["exchange_code"]})
    if body["code"] == 0:
        return login_success(body["data"])     # access_token / refresh_token / must_change_password 等
```

**（2）绑定流程（已登录用户主动绑定）**

1. 接入方带当前用户 `Authorization: Bearer <access_token>` 调用 `POST /api/v1/wework/public/bind_sessions`（`app_key`、`scene`、`scope`，已配置「扫码绑定 redirect_uri」时 `redirect_uri` 可省略，否则必传），同一浏览器下发 HttpOnly Cookie `uais_wework_bind_state`，返回二维码/授权物料；`scene=oauth` 时 `authorize_url` 同样为 UAIS 浏览器绑定入口 `/api/v1/wework/public/bind_sessions/<state>/authorize`，顶层跳转后写入第一方 Cookie 并 302 到企业微信授权页。**接入端前端必须直接顶层跳转接口返回的 `authorize_url`（不要自行拼接企微授权地址），一键登录才能拿到第一方 Cookie。**
2. 用户扫码/授权后，接入方回调端点按与登录相同的第一次到达规则转发到 UAIS `GET /api/v1/wework/self_hosted/callback`。
3. UAIS 校验发起浏览器 Cookie 后获取企微身份，**不直接落库**，302 到 UAIS 确认页 `/wecom-bind/confirm?token=<确认令牌>`；用户在确认页核对脱敏后的企微身份与目标账号并点击「确认绑定」（页面内部调用 `POST /api/v1/public/wecom-bind/confirm`）后，UAIS 才完成绑定并 302 回接入方 `redirect_uri` 带 `wework_bind=success` / `already_bound=...`（取消或失败带 `wework_bind=error` / `wework_bind_code` / `wework_bind_message`）；详见 §2.5。
4. 接入方收到最终回跳后重新查询绑定状态（如 `GET /api/v1/auth/me` 的 `social_accounts`）确认已命中当前应用 `CorpID`，再进入/放行业务。

**（3）登录后主动引导绑定**

登录接口（账号密码/短信/社交/微信小程序）响应携带 `wechat_work_bound`、`wechat_work_bind_required`、`wechat_work_bind_url`；仅当 `wechat_work_bind_url` 非空（表示应用企微登录就绪且账号未绑定当前应用）时才展示绑定入口，用户点击时按本节（2）调用 `public/bind_sessions` 发起绑定；`wechat_work_bind_required=true` 时未绑定用户访问业务接口会被拦截（403 `-10804`），须强引导绑定。完整四态判断表见 [API\_01\_AUTH.md](./API_01_AUTH.md) §2.1。

**（4）POST JSON 变体（可选，服务端转发）**

企微回调接入方 `redirect_uri` 后，接入方服务端 `POST` JSON 到 `/api/v1/wework/self_hosted/callback`（body `{state, code?, error?, error_description?}`，绑定另带当前用户 Bearer），UAIS 直接返回 JSON：

- 登录成功：`data.status="success"`，同时返回 `access_token`/`refresh_token` 等与 `redirect_url`（只带 `exchange_code`，不含 Token）；未绑定返回 `status="need_account_choice"` + `pending_token`/`choice_url`（入口选择完成后仍回跳 `exchange_code`）；
- 绑定请求：返回 `data.status="need_confirmation"` + `confirm_token` + `confirm_url` + `expires_in:300`，接入方需引导用户打开 `confirm_url` 在 UAIS 确认页显式确认（确认接口返回 `status="bound"` 与 `redirect_url`）；
- 失败：返回对应 HTTP 状态/`code`；登录失败 `data.redirect_url` 带 `error_code`/`error_message`，绑定失败 `data.redirect_url` 改为 UAIS 错误提示页 `/wecom-bind/error?token=<签名令牌>`（600 秒有效），确保用户留在 UAIS 查看具体失败原因，不再跳回接入端携带 `wework_bind=error` 参数。

### 1.5 `redirect_uri` 配置规则（V1.17）

- 管理后台「应用管理 → 编辑应用 → 微信配置 → 企业微信（选填）」提供两个应用级配置项（也可通过 `PUT /api/v1/admin/applications/<id>` 保存）：
  - `wechat_work_login_redirect_uri`：扫码登录 `redirect_uri`；
  - `wechat_work_bind_redirect_uri`：扫码绑定 `redirect_uri`。
- 配置后（非空）：
  - 发起登录/绑定时，企业微信 OAuth 的 `redirect_uri` 直接使用对应配置值，响应 `data.redirect_uri` 与 `state.redirect_uri` 均为该配置值；
  - 请求体/查询参数可不传 `redirect_uri`；若传入则必须与对应配置值完全一致，否则返回 400 `-10602`「redirect_uri 必须与企业微信设置中的扫码登录/扫码绑定 redirect_uri一致」；
  - 不再依赖应用基础配置 `callback_urls`（授权回调地址）白名单，`callback_urls` 可留空；
  - 统一回调/托管回调处理时按对应配置值校验 `state.redirect_uri` 一致，配置已变更导致不一致返回 400 `-10602`「回调地址与企业微信设置中的扫码登录/扫码绑定 redirect_uri不一致」。
- 未配置（为空）时保留兼容逻辑：请求必须传 `redirect_uri`，须为合法 HTTPS 地址（无空白、无 `#`、≤512 字符）且精确命中 `callback_urls` 白名单；托管登录/绑定页的 OAuth `redirect_uri` 回退环境变量/请求域默认值（见《系统规则清单》§13）。

***

## 2. 接口清单

### 2.1 公开登录物料 `POST /api/v1/wework/public/login_sessions`

> 浏览器凭 `app_key` 获取二维码/网页授权物料，**无需签名、无需 AppSecret、无需 Authorization**。物料按场景最小化下发：二维码场景只返回二维码所需字段，网页授权场景只返回网页授权所需字段。

- 请求头：`Content-Type: application/json`（跨域由动态 CORS 按应用 `cors_origins` 放行）
- 入参：

| 字段 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| `app_key` | string | 是 | 应用 AppKey |
| `redirect_uri` | string | 条件必填 | 接入端已备案回调地址。应用已配置「扫码登录 redirect_uri」时可省略（使用配置值），传入则必须与配置值完全一致；未配置时必填，须为 `https://`、有主机名、无 `#`、无空白、≤512 字符，且精确命中应用 `callback_urls` 白名单（见 §1.5） |
| `scene` | string | 否 | 登录场景：`qr`（二维码，默认）或 `oauth`（企业微信客户端内网页授权）；其他值 400 `-10602` «参数格式错误: scene» |
| `scope` | string | 否 | 仅 `scene=oauth` 生效，`snsapi_base`（默认）或 `snsapi_privateinfo`；其他非法值 400 `-10602` «参数格式错误: scope»；`scene=qr` 不生效 |
| `state` | string | 否 | 业务状态 ≤256 字符，回调时原样回传为 `state` |

```json
{ "app_key": "ak_xxxxxxxx", "redirect_uri": "https://app.example.com/wework/callback", "scene": "qr", "state": "biz_state_123" }
```

```json
{ "app_key": "ak_xxxxxxxx", "redirect_uri": "https://app.example.com/wework/callback", "scene": "oauth", "scope": "snsapi_base" }
```

**处理顺序**：请求体解析 → `app_key` 校验 → `redirect_uri` 解析校验（已配置「扫码登录 redirect_uri」则使用配置值/校验一致性，未配置则校验必填、HTTPS 格式与 `callback_urls` 白名单；`-10601`/`-10602`）→ `scene` / `scope` 校验 → 应用企业微信配置完整性（`-10801`）→ JS SDK 地址配置（仅 `scene=qr` 校验，非法 `-10901`）→ 未落库策略（`-10602`）→ 创建 `state`（`scene=qr` 为 `self_hosted_qr`，`scene=oauth` 为 `self_hosted_oauth`；TTL 600 秒，同时生成随机浏览器令牌并保存其哈希）。

**响应头**：`Set-Cookie: uais_wework_login_state_<state 后 12 位>=<随机令牌>; Max-Age=600; HttpOnly; SameSite=Lax; Path=/`（`Secure` 随当前协议；兼容读取旧固定名 `uais_wework_login_state`），并带 `Cache-Control: no-store`。后续统一回调 GET 必须由同一浏览器携带该 Cookie，否则 403 且不消费 `state`（防止登录 CSRF / 账号选择注入）。`scene=oauth` 顶层跳转 `authorize_url` 时，浏览器绑定入口会重新生成令牌覆盖本会话 Cookie 并同步刷新 `state.browser_token_hash`，不依赖跨站 XHR 下发的 Cookie 是否被浏览器接受。

**成功响应 `data` 公共字段：**

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `scene` | string | 本次下发的登录场景：`qr` 或 `oauth` |
| `appid` | string | 企业微信 CorpID |
| `agentid` | string | 企业微信应用 AgentId |
| `redirect_uri` | string | 实际生效的回调地址（应用已配置时为配置值，否则为请求传入值） |
| `state` | string | 一次性登录状态，有效期 600 秒 |
| `expires_in` | int | `state` 有效期，固定 `600` 秒 |

**`scene=qr` 额外字段：**

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `qr_login_url` | string | 企业微信整页扫码登录地址（`https://login.work.weixin.qq.com/wwlogin/sso/login?...`） |
| `js_sdk_url` | string | 企业微信官方 `WwLogin` JS SDK 地址（来自服务端 `WECHAT_WORK_JS_SDK_URL`） |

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

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `scope` | string | 本次网页授权 scope：`snsapi_base` 或 `snsapi_privateinfo` |
| `authorize_url` | string | 网页授权一键登录入口（依赖请求协议与域名，如 `http://uais.example.com/api/v1/wework/public/login_sessions/ww_state_.../authorize`）：顶层跳转后 UAIS 写入第一方浏览器绑定 Cookie 并 302 到企业微信网页授权地址 `https://open.weixin.qq.com/connect/oauth2/authorize?...`，仅可在企业微信客户端内置 WebView 中跳转。**接入端前端必须直接顶层跳转接口返回的 `authorize_url`（不要自行拼接企微授权地址），一键登录才能拿到第一方 Cookie**；自行拼接企微授权地址将跳过浏览器绑定入口，导致一键登录后账号选择页校验失败（403「请在发起企业微信登录的同一浏览器中完成操作，或重新使用企业微信登录」） |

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
    "authorize_url": "http://uais.example.com/api/v1/wework/public/login_sessions/ww_state_0123456789abcdef0123456789abcdef/authorize",
    "expires_in": 600
  }
}
```

**失败示例：**

| HTTP | code | message | 说明 |
| --- | --- | --- | --- |
| 400 | -10601 | 缺少必要参数: app_key / redirect_uri | 必填字段缺失（`redirect_uri` 仅在应用未配置「扫码登录 redirect_uri」时必填） |
| 400 | -10602 | 参数格式错误: app_key / scene / scope | 字段格式非法 |
| 400 | -10602 | redirect_uri 必须与企业微信设置中的扫码登录 redirect_uri一致 | 应用已配置登录 redirect_uri，但请求传入值不一致 |
| 400 | -10602 | 回调地址必须是合法的 HTTPS 地址 | 未配置登录 redirect_uri 的兼容模式下 `redirect_uri` 格式非法 / 配置值非法 |
| 400 | -10602 | 回调地址不在白名单内 | 未配置登录 redirect_uri 的兼容模式下未在应用 `callback_urls` 中精确匹配 |
| 400 | -10602 | 开启登录放行不落库前请先开放外部用户 | `unpersisted_user_policy` 校验失败 |
| 401 | -10501 | AppKey 无效 | 应用不存在 |
| 403 | -10502 | 应用已被禁用 | 应用停用 |
| 403 | -10205 | 租户已停用 | 租户停用 |
| 403 | -10805 | 企业微信登录已关闭，请联系管理员 | 应用未开启企微登录 |
| 400 | -10801 | 企业微信应用未配置，请联系管理员 | CorpID/AgentId/Secret 缺失 |
| 429 | -10401 | 请求过于频繁，请稍后再试 | 按应用 `WECHAT_WORK_LOGIN_SESSION_RATE_LIMIT` 限流 |
| 500 | -10901 | 服务内部错误 | JS SDK 地址配置非法 / 配置解密失败 / 未预期异常 |
| 503 | -10901 | 服务暂时不可用，请稍后再试 | 安全缓存不可用 |

### 2.2 公开绑定物料 `POST /api/v1/wework/public/bind_sessions`

> 已登录用户将新的企业微信身份绑定到当前 UAIS 账号时调用，获取二维码或网页授权物料。**必须携带当前登录用户的 `Authorization: Bearer <access_token>`**（替代 AppSecret 签名）。成功后 UAIS 下发 HttpOnly Cookie `uais_wework_bind_state`（值为高熵随机令牌，**不再使用 `sha256(state)`**；数据库仅保存其哈希；`SameSite=Lax`、`Secure` 随协议、`Path=/`、600 秒），将绑定 `state` 与发起浏览器绑定，GET 统一回调（§2.3.1）时校验。

- 请求头：`Content-Type: application/json`、`Authorization: Bearer <用户 access_token>`；入参 `app_key`、`redirect_uri`、`scene`、`scope`、`state`（可选）同 §2.1，其中应用已配置「扫码绑定 redirect_uri」时 `redirect_uri` 可省略（传则必须与配置一致），未配置时仍须传且命中 `callback_urls` 白名单（见 §1.5）。
- 鉴权：Token 必须为有效的 access token、非临时身份（`persisted=true`）、未撤销、用户状态正常，且 Token 租户与当前应用租户一致。
- 与登录物料的差异：
  - 跳过未落库登录策略校验（绑定场景不受 `unpersisted_user_policy` 限制）；
  - 创建的 `state` 模式为 `self_hosted_bind_qr` / `self_hosted_bind_oauth`，并记录 `bind_user_id=当前用户 ID`；
  - 响应 `data` 在 §2.1 的公共字段与场景字段之外，额外返回 `purpose="bind"` 与 `user_id`（当前用户 ID）；
  - 绑定 `state` 只能由统一回调绑定流程消费，不能用于登录换 Token。
- 响应头额外 `Set-Cookie: uais_wework_bind_state=<随机令牌>; Max-Age=600; HttpOnly; SameSite=Lax; Path=/`（`Secure` 随当前协议），并带 `Cache-Control: no-store`；`scene=oauth` 时 `authorize_url` 返回 `/api/v1/wework/public/bind_sessions/<state>/authorize` 浏览器绑定入口，顶层跳转时重新生成令牌写入该 Cookie 并刷新 `state.browser_token_hash` 后 302 到企业微信授权页。**接入端前端必须直接顶层跳转接口返回的 `authorize_url`（不要自行拼接企微授权地址），一键登录才能拿到第一方 Cookie。**

**失败示例**（应用/租户/`redirect_uri` 校验/限流错误同 §2.1；请求传入的 `redirect_uri` 与配置值不一致时返回 400 `-10602`「redirect_uri 必须与企业微信设置中的扫码绑定 redirect_uri一致」）：

| HTTP | code | message | 说明 |
| --- | --- | --- | --- |
| 401 | -10002 | 缺少 Token | 未携带 Bearer 用户 Token |
| 401 | -10002 | Token 类型无效 | 非 access token 或缺少 `jti` |
| 401 | -10002 | 临时身份不可绑定 | `transient=true` / `persisted=false` |
| 401 | -10002 | Token 已失效 | Token 被撤销 |
| 401 | -10002 | 用户不存在或已停用 | `user_id` 缺失、用户不存在或 `status != 1` |
| 401 | -10001 | 登录已过期 | Token 解析失败或过期 |
| 403 | -10103 | Token 与当前应用租户不匹配 | 用户 Token 租户与应用租户不一致 |
| 403 | -10205 | 租户已停用 | 租户状态异常 |
| 403 | -10805 | 企业微信登录已关闭，请联系管理员 | 应用未开启企微登录 |
| 503 | -10901 | 服务暂时不可用，请稍后再试 | 安全缓存不可用（Token 撤销校验 fail-closed） |

### 2.3 统一回调 `GET / POST /api/v1/wework/self_hosted/callback`

> 接入端唯一需要开发的后端端点：企业微信回调到接入端 `redirect_uri`（`?code=&state=`）后，**默认**原样 302 到本接口（GET，见 §2.3.1）；若合规要求 Token 不得出现在 URL，也可由接入端服务端 `POST` JSON 调用本接口（见 §2.3.2）。UAIS 按 `state` 模式完成登录或绑定并返回结果。**无需签名**；GET 登录/绑定无需 Authorization，POST 绑定模式需用户 Bearer。

#### 2.3.1 GET 302 转发（默认）

- 入参（Query）：`code`、`state`（企业微信回传 `error`/`error_description` 时按用户拒绝授权处理）。
- 处理顺序：按 `state` 查未使用未过期记录（4 种模式）→ 若 `state.browser_token_hash` 非空，按模式校验发起浏览器 Cookie（登录模式按 state 派生名 `uais_wework_login_state_<state 后 12 位>` 或旧固定名 `uais_wework_login_state` 任一匹配、绑定模式 `uais_wework_bind_state`；缺失或不匹配 403 且**不消费 state**）→ 原子消费 state → 校验应用/租户/登录开关/`redirect_uri`（应用已配置对应「扫码登录/扫码绑定 redirect_uri」时校验 `state.redirect_uri` 与配置值完全一致；未配置时校验仍在 `callback_urls` 白名单）。
- `state` 无效/已过期/已使用：登录模式或无法识别模式的 state 返回 400 JSON `{"code": -10602, "message": "state 无效或已过期"}`（不跳转）；已识别为绑定模式的 state 返回 200 UAIS 提示页（「绑定未完成」+ 失效提示），不跳转接入端。
- 浏览器 Cookie 缺失或不匹配：登录模式返回 403 JSON `{"code": -10602, "message": "请在发起登录的同一浏览器中完成操作，或重新发起"}`；绑定模式返回 200 UAIS 提示页，提示「请在发起绑定的同一浏览器中完成绑定，或重新发起绑定」；两者均不消费 state。
- 登录模式（`self_hosted_qr`/`self_hosted_oauth`）结果（均 302 到 `redirect_uri`，`Cache-Control: no-store`、`Referrer-Policy: no-referrer`）：

| 场景 | 回跳参数 |
| --- | --- |
| 登录成功 | `exchange_code`（一次性登录交换码，60 秒有效，须调用 §2.4 换取 Token；**不命名为 `code`，避免与企微授权码冲突**）、`state`（若发起时传了业务 `state`）；**URL 不再携带 `access_token` / `refresh_token` 等 Token 信息** |
| 未绑定账号 | 302 到 UAIS `/wecom-login/choice?token=<pending_token>`，并下发 HttpOnly Cookie `uais_wecom_pending`（600 秒）；账号选择完成后 UAIS 回跳 `redirect_uri` 带一次性 `exchange_code` |
| 登录失败 | `error_code`、`error_message`（如 `-10102` 禁用、`-10804` 冲突、`-10803` 授权码失效、`-10801` 未配置、`-10602` 参数/策略错误）、`state`（若有）；写失败审计 |

- 绑定模式（`self_hosted_bind_qr`/`self_hosted_bind_oauth`）结果（同时清除 Cookie）：
  - 身份获取成功后**不直接落库**，而是创建 300 秒有效的待确认记录（`WeChatWorkPendingBind`，仅保存确认令牌哈希与脱敏展示所需身份信息；目标账号未填写手机号时会尝试获取内部成员企微手机号并随身份信息保存用于确认页展示导入选项），302 到 UAIS 确认页 `/wecom-bind/confirm?token=<确认令牌>`；用户须在确认页核对企业微信身份（姓名、部门及所属企业公司名称 `corp_name`）、绑定账号并显式点击确认（调用 §2.5），确认页在目标账号未填手机号且已获取企微手机号时展示「导入企业微信手机号」勾选项（默认勾选），确认后才写入 `SocialAccount`（并按勾选结果导入手机号）；确认成功时确认页先切换为「绑定成功」提示态（含手机号导入说明与「即将跳转回应用，请稍候…」），约 2 秒后自动跳转（或点击「继续前往」）回 `redirect_uri` 带 `wework_bind=success` 等结果参数。取消、过期或确认失败均留在 UAIS 确认页提示，不回跳接入端。该机制防止攻击者扫描受害者二维码将自己的企业微信绑定到受害者账号。
  - 身份获取阶段或回调前置校验失败（如用户禁用、应用/租户停用、未配置、企微 API 失败、缺授权码/拒绝授权、回调地址配置异常、state/Cookie 校验失败等）均中断绑定，**留在 UAIS 以 HTML 提示页直接展示失败原因**（「绑定未完成」+ 具体提示 +「如需解绑企业微信，请联系管理员；处理后请返回原页面重新发起绑定」指引），不再 302 携带错误参数跳回接入端；同时清除绑定状态 Cookie。
  - 回调前置校验新增账号与绑定冲突判断，命中时同样返回 UAIS 提示页并中止绑定：目标账号不存在（「绑定账号不存在，请返回应用重新发起绑定」）、目标账号不属于当前应用租户（「绑定账号不属于当前应用租户，无法完成绑定」）、目标账号已禁用（「账号已被禁用」）；待绑定企业微信身份已绑定同租户其他 UAIS 账号（「该企业微信身份已绑定其他账号，请联系管理员解绑后再绑定」）；目标账号在当前应用同一 CorpID 下已绑定其他企业微信身份（同一 CorpID、`open_id` 不同）时提示「该账号在当前企业已绑定其他企业微信身份，请联系管理员解绑后再绑定」（用户文案不出现 CorpID 等技术术语）；目标账号仅绑定了其他 CorpID 的企业微信身份时不冲突，允许继续绑定当前企业身份。
  - 确认阶段（确认页展示或点击确认时）记录失效同样按具体原因提示并留在 UAIS：应用已禁用（「应用已被禁用，无法完成绑定」）、企业微信登录已关闭（「企业微信登录已关闭，无法完成绑定」）、租户已停用（「租户已停用，无法完成绑定」）、绑定账号不存在、绑定账号不属于当前应用租户、账号已被禁用（「账号已被禁用，无法完成绑定」）；GET 确认页返回 403 错误页，POST 确认接口返回 403 对应错误码且不返回 `redirect_url`。
  - 托管绑定页（`/wework/bind*`，绑定码/管理端托管绑定票据）确认态在目标账号未填写手机号时提供「导入企业微信手机号」勾选项（默认勾选，取消勾选则回调完成绑定时不导入），勾选结果随绑定票据保存并在企业微信回调时生效；回调失败（ticket 过期、state 失效、用户取消、账号/租户/应用状态异常、企业微信身份已绑定其他账号、目标账号在当前应用同一 CorpID 下已绑定其他企业微信身份、企业微信 API 失败、内部异常等）同样**留在 UAIS 页面提示**（HTTP 200「绑定未完成」+ 具体原因 + 联系管理员解绑及返回原页面重新发起指引），并清理绑定 Cookie；绑定成功时不再直接 302 裸跳，而是返回 UAIS 成功提示页（HTTP 200「绑定成功」+ 绑定结果说明 +「即将跳转回应用，请稍候…」+「继续前往」按钮，约 2 秒倒计时后自动跳转至票据 `redirect_uri` 并附加 `wework_bind=success`、`already_bound`、`state` 等结果参数）；绑定码票据仍 302 到 UAIS `/wecom-bind/result` 结果页。绑定码场景下目标账号若已在当前应用 CorpID 下绑定企业微信，单人码入口与多人码已登录入口直接展示错误结果页（HTTP 400「该账号已绑定该应用的企业微信，无需重复绑定；如需更换绑定，请联系管理员解绑。」），多人通用码 `POST /api/v1/public/wecom-bind/<code>/start` 返回 409 `-10804` 同文案，均不签发绑定票据；目标账号仅绑定其他 CorpID 时仍允许绑定当前应用；回调阶段并发命中 `already_bound` 时按绑定失败页提示。托管绑定页入口及二次验证（密码/短信）阶段的应用停用、租户停用、账号禁用、应用与账号租户不匹配也直接展示具体原因（如「绑定账号已被禁用，无法继续绑定」），不再返回笼统提示。

| 场景 | UAIS 处理 |
| --- | --- |
| 待确认 | 302 到 `/wecom-bind/confirm?token=<确认令牌>`（确认页最终结果见 §2.5） |
| 绑定失败（进入确认页前） | HTTP 200 UAIS 提示页（`accounts/wecom_bind_confirm.html` 错误态），提示对应失败原因（如账号禁用、应用未配置、用户拒绝授权、缺授权码、企微接口失败、绑定请求失效、绑定回调地址配置异常等）；不跳转接入端，不携带 `wework_bind=error` 参数 |

- 登录模式下应用停用/租户停用/关闭企微登录：403 JSON（`-10502` / `-10205` / `-10805`）；`redirect_uri` 与配置值不一致（已配置）或不在白名单（未配置）：400 JSON `-10602`。绑定模式下上述场景改为返回 UAIS 提示页，不跳转接入端。
- 说明：登录流程中接入端回调端点会收到两次到达——第一次带 `code`/`state`（来自企业微信，直接 302 到本接口），第二次带上述结果参数（来自 UAIS：登录成功带 `exchange_code`，不会与第一次的 `code` 冲突；接入端据此用 `exchange_code` 调 §2.4 换取 Token 并清理地址栏）。绑定流程只有在确认页确认成功时才会第二次到达接入端并携带 `wework_bind=success`；绑定中断均留在 UAIS 提示页，不会再次到达接入端。

#### 2.3.2 POST JSON 变体（服务端 POST 转发，可选）

> 适用于「Token 不得出现在 URL」等合规要求：企业微信回调到接入端 `redirect_uri` 后，由接入端**服务端**以 `POST` + JSON 调用本接口，UAIS 直接返回 JSON（含 `redirect_url` 与结果），由接入端服务端自行下发会话或跳转。与 GET 共用同一路径与 `state` 体系，两者互斥消费同一 state。

- 请求头：`Content-Type: application/json`；**绑定模式必须带 `Authorization: Bearer <发起绑定的用户 access_token>`**（替代 GET 的 `uais_wework_bind_state` Cookie）；登录模式无需 Authorization。
- 请求体：

| 字段 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| `state` | string | 是 | 发起时拿到的 state（4 种模式之一） |
| `code` | string | 是（拒绝授权时除外） | 企业微信回调的授权码；携带 `error` 时可不传 |
| `error` / `error_description` | string | 否 | 企业微信拒绝授权时传入，按用户拒绝授权处理 |

- 处理顺序：校验 JSON 与必填参数 → 按 `state` 查未使用未过期记录 → 校验应用/租户/登录开关/`redirect_uri`（已配置对应 redirect_uri 时校验与配置值一致，未配置时校验 `callback_urls` 白名单）→ 绑定模式校验 Bearer（缺失/失效 401 `-10002`/`-10001`、临时身份 401 `-10002`、Token 用户与 `state.bind_user_id` 不一致 403 `-10103`，以上失败均**不消费 state**）→ 原子消费 state → 按模式处理。登录模式不校验 Cookie（不绑定浏览器，未绑定账号不下发 `uais_wecom_pending`）；若未绑定账号进入账号选择，待确认登录会继承 `state.browser_token_hash`，后续 pending 解析需同一浏览器 Cookie（遍历 `uais_wecom_pending` 与全部 `uais_wework_login_state` / `uais_wework_login_state_*` Cookie，任一哈希匹配即通过；接入方须让浏览器先顶层跳转 `authorize_url` 绑定入口，确保 `scene=oauth` 一键登录时浏览器持有第一方登录 Cookie）。
- 响应统一 `{code, message, data}` 且带 `Cache-Control: no-store`；登录成功/未绑定/失败响应 `data.redirect_url` 与 GET 同口径（登录失败带 `error_code`/`error_message`）；**绑定失败响应 `data.redirect_url` 为 UAIS 错误提示页 `/wecom-bind/error?token=<签名令牌>`**（600 秒有效，不再带 `wework_bind=error` 参数跳回接入端），并附企业微信诊断字段（如有）。
- 登录模式结果：

| 场景 | 响应 |
| --- | --- |
| 登录成功 | HTTP 200 `code=0`；`data` 含 `status:"success"`、`access_token`、`refresh_token`、`persisted`、`created_new_user`、`must_change_password`、`mismatched_fields`（若有）、`redirect_url`（带一次性 `exchange_code` 与可选 `state` 的 `redirect_uri` 地址；**`redirect_url` 不携带 Token**，Token 仅在本 JSON 响应体中返回，接入端按需使用或通过 §2.4 用 `exchange_code` 交换） |
| 未绑定账号 | HTTP 200 `code=0`；`data` 含 `status:"need_account_choice"`、`pending_token`、`choice_url`、`redirect_url`（= `choice_url`）、`expires_in`（600）；由接入端跳转 `choice_url`，用户完成选择后 UAIS 仍回跳 `redirect_uri` 带一次性 `exchange_code` |
| 登录失败 | HTTP 状态与 `code` 同下表（如 403 `-10102` 禁用、409 `-10804` 冲突、400 `-10803` 授权码失效、400 `-10801` 未配置、400 `-10602` 参数/拒绝授权、500/503 `-10901`）；`data.redirect_url` 为带 `error_code`/`error_message` 的回跳地址；写失败审计 |

- 绑定模式结果：

| 场景 | 响应 |
| --- | --- |
| 待确认 | HTTP 200 `code=0`；`data` 含 `status:"need_confirmation"`、`confirm_token`（一次性确认凭证）、`confirm_url`（UAIS 确认页地址 `/wecom-bind/confirm?token=<confirm_token>`）、`expires_in`（300）；此时**尚未落库绑定**，由接入端引导用户打开 `confirm_url` 并在确认页显式确认（§2.5），确认成功后确认接口返回 `status:"bound"` 与 `redirect_url` |
| 绑定失败（进入确认页前） | HTTP 状态与 `code` 同下表（409 `-10804` 冲突、403 `-10102` 用户禁用、400 `-10602` 缺授权码/拒绝授权、502 `-10802` 企微 API 失败并附 `wechat_errcode`/`wechat_errmsg`、500 `-10901`）；`data.redirect_url` 为 UAIS 错误提示页 `/wecom-bind/error?token=<签名令牌>`（GET 模式仍直接返回同款 UAIS 提示页），接入端可将用户引导至该地址留在 UAIS 查看原因，不再回跳接入端显示错误 |

- 待确认 `data` 结构：

```json
{
  "code": 0,
  "message": "success",
  "data": {
    "status": "need_confirmation",
    "confirm_token": "Rt8...随机令牌...",
    "confirm_url": "https://uais.example.com/wecom-bind/confirm?token=Rt8...随机令牌...",
    "expires_in": 300
  }
}
```

- 绑定规则（GET/POST 共用）：
  - 目标社交账号不存在且当前用户未绑定其他企业微信身份：创建 `SocialAccount`（`provider=wechat_work`，`open_id={corpid}:{身份值}`）并归属当前用户与当前租户；**不创建新 User，不签发 Token，不按手机号自动合并**；
  - 已存在且属于当前用户：幂等成功，`already_bound=true`；
  - 已存在但属于同租户其他用户：409 `-10804`「该企业微信身份已绑定其他账号，请联系管理员解绑后再绑定」，不自动转移；
  - 当前用户在当前应用同一 CorpID 下已绑定其他企业微信身份（同一 CorpID、`open_id` 不同）：409 `-10804`「该账号在当前企业已绑定其他企业微信身份，请联系管理员解绑后再绑定」，需联系管理员解绑后再绑定；用户文案不出现 CorpID 等技术术语；
  - 多企业绑定规则：一个 UAIS 用户可绑定多个企业微信身份，按 CorpID 区分，每个 CorpID 下最多绑定一个身份，不同 CorpID 可分别绑定且互不影响；社交绑定唯一键为租户内 `(tenant, provider, open_id)`（`open_id={corpid}:{身份值}`），同一企业微信身份不能在同租户重复绑定到多人。
  - 导入企业微信手机号规则：绑定成功时若目标账号未填写手机号且允许导入（`import_phone` 默认 `true`，确认页/托管绑定页勾选项默认勾选），将企业微信内部成员详情中的手机号导入为账号手机号；目标账号已有手机号不覆盖；同租户其他账号已占用该手机号时跳过导入、绑定仍成功；`already_bound=true` 时同样适用；绑定结果响应与 `wechat_work.bind` 审计 `detail.phone_imported` 标识本次是否实际导入。企微登录选择页「我有账号」绑定未提供勾选项，沿用默认导入。
- 说明：POST 绑定处理完成（创建待确认记录或业务失败）时若请求携带 `uais_wework_bind_state` Cookie 会一并清除；参数缺失（缺 `state`/`code`）返回 400 `-10601`，JSON 非法返回 400 `-10602`；仅支持 GET/POST，其他方法返回 405 JSON `-10602`。

### 2.4 登录交换码换取 Token `POST /api/v1/wework/public/token_exchanges`

> 登录流程（GET 302 / POST JSON 的 `redirect_url`、账号选择完成回跳等）不再把 Token 放在 URL，而是在回跳 URL 中携带一次性短效交换码参数 `exchange_code`（避免与企微授权码 `code` 冲突）。接入端后端或前端凭 `app_key` + 请求体 `code`（值为 URL 中的 `exchange_code`）调用本接口换取登录结果，避免 Token 进入浏览器历史、代理日志或 Referer。

- 请求头：`Content-Type: application/json`（公开接口，按应用 `cors_origins` 动态 CORS 放行）
- 请求体：

| 字段 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| `app_key` | string | 是 | 应用 AppKey（须与签发交换码的应用一致） |
| `code` | string | 是 | 一次性登录交换码（60 秒有效，仅可使用一次） |

```json
{ "app_key": "ak_xxxxxxxx", "code": "ex_一次性交换码" }
```

- 处理顺序：请求方法校验（仅 POST）→ JSON 解析 → `app_key` 应用校验（不存在 401 `-10501`、停用 403 `-10502`、租户停用 403 `-10205`）→ 按应用限流（`WECHAT_WORK_TOKEN_EXCHANGE_RATE_LIMIT`，默认 30 次/分钟/应用）→ `code` 必填校验 → 原子消费交换码（校验未过期、未使用且 `app_id` 匹配，成功后立即标记已用）。
- 成功响应 `data` 即登录结果（与旧版直接回跳参数同口径）：`access_token`、`refresh_token`、`persisted`、`created_new_user`、`must_change_password`、`mismatched_fields`（若有）等；响应带 `Cache-Control: no-store`。
- 失败示例：

| HTTP | code | message | 说明 |
| --- | --- | --- | --- |
| 405 | -10602 | 仅支持 POST 请求 | 方法错误 |
| 400 | -10601 | 缺少必要参数: code | 未传 `code` |
| 400 | -10602 | 交换码无效或已过期，请重新登录 | `code` 不存在、已使用、已过期或应用不匹配 |
| 429 | -10401 | 请求过于频繁，请稍后再试 | 超过限流阈值 |
| 401 | -10501 | AppKey 无效 | 应用不存在 |
| 403 | -10502 | 应用已被禁用 | 应用停用 |
| 403 | -10205 | 租户已停用 | 租户停用 |

### 2.5 自助绑定身份确认 `GET /wecom-bind/confirm` 与 `POST /api/v1/public/wecom-bind/confirm`

> 自助绑定统一回调（GET 302 或 POST JSON）获取到企业微信身份后，不再直接绑定，而是生成 300 秒有效的待确认记录并引导用户到确认页核对身份，防止他人扫描受害者二维码将其自己的企业微信绑定到受害者账号。

- 确认页 `GET /wecom-bind/confirm?token=<确认令牌>`：展示应用名称、所属企业名称（`corp_name`，获取失败时为空）、脱敏后的企业微信身份与脱敏后的目标 UAIS 账号；目标账号未填写手机号且已获取企业微信手机号时，额外展示「导入企业微信手机号（脱敏手机号）」勾选项，默认勾选，取消勾选则确认后不导入；页面不缓存、不带 Referer；令牌无效/过期/已使用、取消或绑定失败时均在确认页显示错误提示（「绑定未完成」+ 具体原因 +「如需解绑企业微信，请联系管理员；处理后请返回原页面重新发起绑定」），不跳转接入端；确认令牌已消费后按钮不可重复提交。
- 确认接口 `POST /api/v1/public/wecom-bind/confirm`（公开 JSON，`Content-Type: application/json`）：

| 字段 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| `token` | string | 是 | 确认页 URL 中的一次性确认令牌 |
| `action` | string | 否 | `confirm`（默认，确认绑定）或 `cancel`（取消绑定）；其他值 400 `-10602` |
| `import_phone` | boolean | 否 | 是否导入企业微信手机号，默认 `true`；传 `false` 不导入；非布尔值 400 `-10602`。仅目标账号未填写手机号时生效，已有手机号不覆盖 |

```json
{ "token": "Rt8...随机令牌...", "action": "confirm", "import_phone": true }
```

- 处理顺序：方法校验（仅 POST）→ JSON 解析 → `token` 必填/`action` 合法性校验 → 原子消费确认令牌（一次性，300 秒有效，无论成功/取消/失败均不可重放）→ `cancel` 直接返回取消结果 → `confirm` 校验账号/应用状态后调用绑定逻辑。
- 响应 `data`：
  - 确认成功：HTTP 200 `code=0`；`status:"bound"`、`wework_bind:"success"`、`bound:true`、`already_bound`、`phone_imported`、`social_account`、`user`、`redirect_url`（带 `wework_bind=success&already_bound=...&state`，供确认页跳回接入端）；写 `wechat_work.bind` 审计（`detail.phone_imported`）。只有确认成功返回 `redirect_url` 并跳转回接入端。
  - 取消：HTTP 200 `code=0`；`status:"cancelled"`、`message:"已取消绑定，请返回应用重新发起绑定"`；**不返回 `redirect_url`**，确认页停留在 UAIS 显示提示，不跳转接入端。
  - 确认失败（如绑定冲突 409 `-10804`、账号或应用状态异常 403 对应错误码 `-10102`/`-10103`/`-10205`/`-10502`/`-10805`（提示分别为账号已被禁用、账号不属于当前应用租户、租户已停用、应用已禁用、企业微信登录已关闭）、企微 API 失败 502 `-10802`、内部错误 500 `-10901`）：返回对应 HTTP 状态、错误码与 `message`；**失败响应不返回 `redirect_url`**，确认页直接显示错误提示（绑定未完成），不跳转接入端；令牌已使用/过期或记录失效返回 400 `-10602` / 403 具体原因并停留在确认页提示。
- 绑定规则（确认成功后执行）：与统一回调绑定规则一致（不存在则创建并归属当前用户、属于当前用户幂等成功 `already_bound=true`、属于同租户其他用户或当前用户在当前 CorpID 下已绑定其他企微身份返回 409 `-10804`、不创建新 User、不签发 Token、不按手机号合并）；同时按 `import_phone` 与账号手机号情况执行导入企业微信手机号规则（见 §2.3.2 绑定规则）。

***

## 3. 通用错误码

| code | HTTP | 含义 |
| --- | --- | --- |
| 0 | 200 | 成功 |
| -10001 | 401 | 登录已过期 / Token 解析失败或过期 |
| -10002 | 401 | Token 缺失、无效、类型错误、已撤销或临时身份不可绑定 |
| -10102 | 403 | 用户已被禁用（`status != 1`） |
| -10103 | 403 | Token 与当前应用租户不匹配 / 绑定发起用户与当前登录用户不一致 |
| -10205 | 403 | 租户已停用 |
| -10401 | 429 | 请求过于频繁（触发限流） |
| -10501 | 401 | AppKey 无效（应用不存在） |
| -10502 | 403 | 应用已被禁用 |
| -10601 | 400 | 缺少必要参数 |
| -10602 | 400 | 参数格式错误 / 场景或 scope 非法 / redirect_uri 与配置值不一致或不在白名单 / state 无效或已过期 / Cookie 不匹配 / 仅支持 GET/POST（405） |
| -10801 | 400 | 企业微信应用未配置 |
| -10802 | 502 | 企业微信 API 调用失败 |
| -10803 | 400 | 企业微信授权码无效或已过期 |
| -10804 | 409 | 企业微信身份绑定冲突（已绑定其他账号） |
| -10805 | 403 | 企业微信登录已关闭 |
| -10901 | 500 / 503 | 服务内部错误 / 安全缓存不可用 |

> 企业微信 API 调用失败（`-10802`）时，响应 `data` 会附带企业微信侧诊断字段：`wechat_errcode`（企业微信原始 `errcode`，如 `40013` 无效 CorpID、`40001` 无效 Secret、`60020` IP 不在可信 IP 列表）与 `wechat_errmsg`（企业微信原始 `errmsg`，已脱敏）；网络异常等无 `errcode` 场景仅返回 `wechat_errmsg`（如 `请求企业微信接口异常: ConnectionError`）。回调回跳 URL 中同样会附带 `wechat_errcode`、`wechat_errmsg` 查询参数（仅企业微信接口报错时出现），便于排查；日志仍记录同样的错误码与说明。

***

## 4. 限流与审计

### 4.1 限流

| 接口 | 环境变量 | 默认值 |
| --- | --- | --- |
| `POST /api/v1/wework/public/login_sessions`、`POST /api/v1/wework/public/bind_sessions` | `WECHAT_WORK_LOGIN_SESSION_RATE_LIMIT` | 60 次/分钟/应用 |
| `POST /api/v1/wework/public/token_exchanges` | `WECHAT_WORK_TOKEN_EXCHANGE_RATE_LIMIT` | 30 次/分钟/应用 |

窗口由 `WECHAT_WORK_RATE_LIMIT_WINDOW_SECONDS` 控制，默认 60 秒；超限返回 429 `-10401`。统一回调不额外限流（`state` 高熵且一次性消费）。

### 4.2 审计

- 统一回调登录（GET/POST）成功/失败均写入 `AuditLog`：`action=wechat_work.login`，`detail` 含 `result`（`success`/`failure`）、`reason`、`login_mode`（`self_hosted_qr`/`self_hosted_oauth`）、`app_id`、`app_key` 等；`reason` 取值：`""`（成功）、`state_invalid`、`binding_required`、`wechat_auth_expired`、`wechat_api_error`、`wechat_not_configured`、`user_disabled`、`internal_error`；
- 统一回调绑定（GET/POST）成功写入 `wechat_work.bind`（`detail` 含 `result`、`already_bound`、`phone_imported`、`login_mode`、`app_id`、`app_key`、`open_id`、`identity_type` 等）；
- 用户自助解绑写入 `wechat_work.unbind`；管理员解绑与合并分别写 `admin.wechat_work.unbind`、`admin.user.merge`；
- 审计内容脱敏，不记录 `code`、Token 与 Secret。

***

## 5. 文档版本与变更记录

| 版本 | 日期 | 变更说明 |
| --- | --- | --- |
| V\_1.0 | 2026-12-19 | 首版：新增 `/api/v1/wework/*` 自托管二维码登录接口文档（签名鉴权、login\_sessions、token\_exchanges、错误码、限流与审计） |
| V\_1.1 | 2026-12-22 | 统一 `self_hosted` 接口；`login_sessions` 新增 `scene`（`qr`/`oauth`）与 `scope` 按场景下发物料；新增网页授权 `self_hosted_oauth` 换取流程；旧 `self_hosted_qr/*` 路径兼容保留 |
| V\_1.2 | 2026-12-22 | 新增 `self_hosted/bind_sessions` 与 `self_hosted/bindings` 自助绑定接口（应用签名 + 用户 Bearer 双鉴权）；支持同租户多企微应用 / 多企微号绑定与 `wechat_work.bind` 审计；补充绑定 `state` 模式隔离与错误码 |
| V\_1.3 | 2026-12-22 | 新增 `self_hosted/bind_tickets` 一次性绑定票据接口与 UAIS 托管绑定页（`/wework/bind*`）：绑定前强制二次验证（密码 / 短信，无可用方式时降级）、整页跳转授权、回调完成绑定并 302 回跳应用携带 `wework_bind` 结果；补充回调地址环境变量与限流配置 |
| V\_1.4 | 2026-12-22 | 调整企业微信登录新用户落库规则：未命中社交绑定时先按手机号、再按企业微信账号与 UAIS 登录名（大小写不敏感）匹配同租户已有用户并自动建立绑定；均未命中时按企业微信字段映射创建新用户（`username` 取 `userid` / `openid`） |
| V\_1.5 | 2026-12-22 | 登录成功响应新增 `created_new_user`（本次是否实际新建用户）与 `mismatched_fields`（未新建用户时，映射字段 `username` / `nickname` / `avatar` / `department` / `email` / `phone` 与已有用户不一致的字段名列表；空值与 `null` 视为一致；新建用户与临时身份为 `[]`）；明确二者仅作诊断、不影响登录结果；同步成功响应示例与字段说明 |
| V\_1.6 | 2026-12-23 | 登录成功响应新增 `must_change_password`（是否需要强制修改密码；落库用户取 `user.must_change_password`，临时身份固定 `false`），同步字段说明与成功响应示例 |
| V\_1.7 | 2026-12-23 | 首次自动落库创建的企业微信新用户默认 `must_change_password=true`（随机密码须强制改密），登录成功响应与示例返回 `true`；已有用户按自身标志返回 |
| V\_1.8 | 2026-12-26 | 企业微信接口失败（`-10802`）时返回企业微信侧诊断信息：API 响应 `data` 增加 `wechat_errcode`、`wechat_errmsg`，托管登录 / 托管绑定回跳 URL 增加同名查询参数，便于接入方排查 |
| V\_1.9 | 2026-12-27 | 按《系统规则清单》§13.4 调整 `token_exchanges`：未绑定身份不再自动匹配/自动建号，改为返回 `status=need_account_choice` + `pending_token` + `choice_url`，由 `/wecom-login/choice` 账号选择流程完成有账号登录绑定或无账号设密新建绑定；绑定冲突拒绝并提示先解绑（409 `-10804`）；应用停用/关闭企微登录后已绑定用户同样不可登录 |
| V\_1.10 | 2026-12-27 | 账号选择安全加固：托管登录回调 302 时下发 HttpOnly Cookie `uais_wecom_pending`（`SameSite=Lax`、`Secure` 随协议、600 秒）绑定发起浏览器，其他浏览器返回 403 `-10602`；自托管 `token_exchanges` 返回的 `pending_token` 不绑定浏览器，改为页面展示待绑定企业微信身份（`wechat_work_identity`）并要求显式确认（`confirm_bind=true`） |
| V\_1.11 | 2026-12-27 | 业务审计整改：`token_exchanges` 命中已绑定用户时校验 `status=1`，被禁用返回 403 `-10102 USER_DISABLED` 并写失败审计 `reason=user_disabled` |
| V\_1.12 | 2026-12-27 | 备案限制（企微回调域无法指向 UAIS）下的新接入方式：新增 §2.6 公开登录物料 `POST /api/v1/wework/public/login_sessions`、§2.7 公开绑定物料 `POST /api/v1/wework/public/bind_sessions`（用户 Bearer + HttpOnly Cookie `uais_wework_bind_state`）、§2.8 统一回调 `GET /api/v1/wework/self_hosted/callback`（按 state 模式完成登录/绑定并 302 回 redirect_uri）；接入端只需开发一个回调端点；原签名接口保持不变 |
| V\_1.13 | 2026-12-27 | §2.8 统一回调新增 `POST /api/v1/wework/self_hosted/callback` JSON 变体（服务端 POST 转发模式）：JSON 入参 `{state, code?, error?}`，登录成功直接返回 Token 与 `redirect_url`（Token 不落地 URL），未绑定返回 `status=need_account_choice` + `choice_url`；绑定模式改用 `Authorization: Bearer` 校验发起用户（缺失/不一致不消费 state）；原 GET 302 转发保留为默认，两者共用同一路径与 state |
| V\_1.14 | 2026-12-27 | 文档清理：删除备案限制下不可用及已过时的端点与说明（托管登录、托管绑定页 `/wework/bind*` 与 `bind_tickets`、绑定码托管页、旧签名自托管 `self_hosted/login_sessions`、`token_exchanges`、`bind_sessions`、`bindings` 及 `self_hosted_qr/*` 兼容说明）；现行文档仅保留公开登录物料（§2.1）、公开绑定物料（§2.2）、统一回调 GET/POST（§2.3）及对应错误码、限流、审计；错误码表补齐 `-10001`/`-10002`/`-10102`/`-10103`/`-10501`/`-10805` 等 |
| V\_1.15 | 2026-12-27 | 安全审计整改：① 公开登录/绑定物料下发随机 HttpOnly Cookie（`uais_wework_login_state`/`uais_wework_bind_state`），数据库仅存哈希，统一回调 GET 校验发起浏览器，绑定 Cookie 不再等于 `sha256(state)`；② 登录回跳改为一次性 60 秒交换码参数 `exchange_code`，新增 §2.4 `POST /api/v1/wework/public/token_exchanges`（请求体 `code`）换取 Token，GET/POST 的 `redirect_url` 均不再携带 Token；③ 自助绑定新增 §2.5 确认页 `/wecom-bind/confirm` 与确认接口 `POST /api/v1/public/wecom-bind/confirm`，统一回调改为创建 300 秒待确认记录（GET 302 确认页、POST JSON 返回 `need_confirmation` + `confirm_token` + `confirm_url`），确认后才落库；④ 未注册手机号短信发送不再提前返回，校验/登录统一返回 `-10301 SMS_CODE_INVALID`；⑤ 历史单人绑定码（`max_uses≠1` 或无有效期）由迁移停用，校验与后台修改接口强制单人码单次使用且必须设置有效期 |
| V\_1.16 | 2026-12-27 | 接入方文档统一收口：移除对独立接入端文档的引用，接入方统一以 `document/apis/` 为准；新增 §1.4「接入流程指引（接入方必读）」，自包含说明登录/绑定流程、回调端点两次到达区分（企微 `code`+`state` 302 转发 vs UAIS 回跳 `exchange_code`/`wework_bind`/`error_code`）、`token_exchanges` 换取 Token、确认页流程及 POST JSON 变体选择；同步大纲章节 |
| V\_1.17 | 2026-12-28 | 企业微信设置新增「扫码登录 redirect_uri」「扫码绑定 redirect_uri」应用级配置项（`wechat_work_login_redirect_uri` / `wechat_work_bind_redirect_uri`）：新增 §1.5 配置规则；登录/绑定会话请求配置后可省略 `redirect_uri`（传则必须与配置一致，否则 400 `-10602`），不再依赖 `callback_urls`（授权回调地址）；统一回调按对应配置值校验 `state.redirect_uri`；未配置时保留 HTTPS + `callback_urls` 白名单兼容逻辑；更新 §1.3、§1.4、§2.1、§2.2、§2.3、§3 错误码说明 |
| V\_1.26 | 2026-12-29 | 绑定成功先提示后跳转与绑定码已绑定拦截：托管绑定页 `/wework/bind*` 绑定成功改为返回 UAIS 成功提示页（「绑定成功」+ 说明 + 约 2 秒倒计时自动跳转 +「继续前往」按钮，目标为票据 `redirect_uri` 带结果参数；绑定码票据仍 302 `/wecom-bind/result`）；自助绑定确认页同样先展示「绑定成功」约 2 秒后再跳转；绑定码场景目标账号在当前应用 CorpID 下已绑定企业微信时，单人码/多人码已登录入口返回 400 结果页错误提示、`/start` 返回 409 `-10804`，均不签发绑定票据；其他 CorpID 绑定仍允许；回调阶段 `already_bound` 按失败提示；同步 §2.3.1、§2.5 |
| V\_1.25 | 2026-12-29 | 企业微信绑定导入手机号：绑定成功时若目标账号未填写手机号且允许导入（默认勾选/默认 `true`），将企业微信手机号导入为账号手机号；自助绑定确认页与托管绑定页 `/wework/bind` 提供「导入企业微信手机号」勾选项（默认勾选，确认页仅目标账号未填手机号且已获取企微手机号时展示），确认接口新增可选 `import_phone`（bool，默认 `true`），自托管签名 `bindings` 同样支持 `import_phone`；账号已有手机号不覆盖，同租户手机号冲突跳过导入不阻断绑定；响应与 `wechat_work.bind` 审计新增 `phone_imported`；同步 §2.3.1、§2.3.2、§2.5、§4 |
| V\_1.24 | 2026-12-29 | 明确一键登录接入硬性要求：在 §1.4 接入流程指引、§2.1 `authorize_url` 字段说明、§2.2 公开绑定物料中醒目标注「接入端前端必须直接顶层跳转接口返回的 `authorize_url`（不要自行拼接企微授权地址），一键登录才能拿到第一方 Cookie」，并说明自行拼接 `https://open.weixin.qq.com/...` 会跳过 UAIS 浏览器绑定入口、导致一键登录后账号选择页校验失败（403「请在发起企业微信登录的同一浏览器中完成操作，或重新使用企业微信登录」） |
| V\_1.23 | 2026-12-29 | 修复企业微信一键登录后账号选择页误报「请在发起企业微信登录的同一浏览器中完成操作，或重新使用企业微信登录」：`scene=oauth` 的 `authorize_url` 改为 UAIS 浏览器绑定入口 `GET /api/v1/wework/public/login_sessions/<state>/authorize`（绑定 `/api/v1/wework/public/bind_sessions/<state>/authorize`），顶层导航写入第一方 Cookie 并刷新 `state.browser_token_hash` 后 302 到企业微信授权页，不再依赖跨站 XHR 下发的 Cookie；登录态 Cookie 改为按 state 派生名 `uais_wework_login_state_<state 后 12 位>`（兼容旧固定名），多次发起登录互不覆盖；pending 解析遍历 `uais_wecom_pending` 与全部 `uais_wework_login_state*` Cookie，任一匹配即通过，避免残留 `uais_wecom_pending` 遮蔽有效登录 Cookie；同步 §1.3、§1.4、§2.1、§2.2、§2.3.1、§2.3.2 |
| V\_1.22 | 2026-12-29 | 用户端表现修正：绑定冲突文案去掉 `CorpID` 等技术术语并提示「请联系管理员解绑」；待绑定企业微信身份新增 `corp_name`（企业微信所属公司名称）用于展示，选择页不再展示应用/租户与 CorpID、只保留精简说明；绑定确认页展示所属企业名称并统一错误页解绑指引；POST JSON 绑定回调失败 `data.redirect_url` 改为 UAIS 错误提示页 `/wecom-bind/error?token=...`（600 秒签名令牌）；同步 §1.4、§2.3、§2.5 |
| V\_1.21 | 2026-12-28 | 多企业微信绑定规则调整：同一 UAIS 用户可按不同 CorpID 绑定多个企业微信身份，每个 CorpID 下最多绑定一个身份；同一 CorpID 下其他身份冲突提示改为「该账号在当前企业（CorpID 相同）下已绑定其他企业微信身份，请先解绑后再绑定」，跨 CorpID 允许新增绑定；社交账号列表/解绑/管理端解绑审计补充 `corpid`；管理端合并用户禁止合并后同一 CorpID 出现多个绑定（409）；同步 §2.3.1、§2.3.2、§2.5 |
| V\_1.20 | 2026-12-28 | 查漏补缺：POST JSON 绑定回调补齐冲突预校验（409 + 带 `wework_bind=error` 的 `redirect_url`，不再先建待确认记录）；确认页/确认接口对记录失效细分具体原因（应用禁用/企微登录关闭/租户停用/账号不存在/租户不匹配/账号禁用）；托管绑定入口与密码/短信二验路径的应用/租户/账号状态异常改用具体提示；绑定码入口新增所属租户停用、单绑账号与绑定码租户不一致、企业微信应用与绑定码租户不一致校验；同步 §2.3.1、§2.5 |
| V\_1.19 | 2026-12-28 | 补齐绑定冲突与账号校验提示：统一回调绑定前置校验新增目标账号不存在/不属于当前应用租户/已禁用、待绑定企业微信身份已绑定其他 UAIS 账号、目标账号已绑定其他企业微信身份（含 CorpID 不匹配单独提示）；确认阶段 `complete_wechat_work_bind` 对目标账号已绑定其他企业微信区分 CorpID 不匹配提示；托管绑定页（`/wework/bind*`）回调所有中断错误改为留在 UAIS 页面提示（「绑定未完成」），不再 302 携带 `wework_bind=error` 回跳，仅成功回跳 `wework_bind=success`；同步 §2.3.1、§2.3.2 绑定规则说明 |
| V\_1.18 | 2026-12-28 | 自助绑定错误提示留在 UAIS：浏览器绑定流程中统一回调进入确认页前的绑定失败（含 state/Cookie 校验、应用/租户/开关状态、回调地址校验、账号禁用、未配置、用户拒绝授权、缺授权码、企微 API 失败、内部异常等）改为返回 UAIS HTML 提示页，不再 302 带 `wework_bind=error` 参数回跳接入端；确认页取消/确认失败也在页内提示，不再跳转；确认接口取消与失败响应移除 `data.redirect_url`（仅确认成功返回 `redirect_url`），确认页错误后不再重复提交；更新 §2.3.1、§2.3.2 绑定说明与 §2.5。POST JSON 服务端转发模式响应契约保持不变 |
