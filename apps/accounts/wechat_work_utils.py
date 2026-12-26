import logging
import secrets
from datetime import timedelta
from urllib.parse import urlencode, quote

import requests
from django.core.cache import cache
from django.http import HttpResponseRedirect
from django.utils import timezone

from common.errors import ErrorCode, ERROR_MESSAGES
from common.redaction import redact_text
from .models import WeChatWorkAuthState

logger = logging.getLogger(__name__)

WECHAT_API_BASE = "https://qyapi.weixin.qq.com"
TOKEN_CACHE_TTL = 7000
STATE_TTL_SECONDS = 600
SELF_HOSTED_QR_MODE = "self_hosted_qr"
SELF_HOSTED_OAUTH_MODE = "self_hosted_oauth"
SELF_HOSTED_MODES = (SELF_HOSTED_QR_MODE, SELF_HOSTED_OAUTH_MODE)
SELF_HOSTED_BIND_QR_MODE = "self_hosted_bind_qr"
SELF_HOSTED_BIND_OAUTH_MODE = "self_hosted_bind_oauth"
SELF_HOSTED_BIND_MODES = (SELF_HOSTED_BIND_QR_MODE, SELF_HOSTED_BIND_OAUTH_MODE)
HOSTED_MODES = ("oauth", "qr")


class WeChatWorkAPIException(Exception):
    """企业微信接口异常（携带业务错误码与原始 errcode/errmsg）"""

    def __init__(self, code, message=None, http_status=400, errcode=None, errmsg=None):
        self.code = code
        self.message = message or ERROR_MESSAGES.get(code, "企业微信API调用失败")
        self.http_status = http_status
        self.errcode = errcode
        self.errmsg = redact_text(errmsg) if errmsg else ""
        super().__init__(self.message)

    def detail_data(self):
        """返回企业微信侧错误明细，便于接入方排查"""
        data = {}
        if self.errcode is not None:
            data["wechat_errcode"] = self.errcode
        if self.errmsg:
            data["wechat_errmsg"] = self.errmsg
        return data


def _http_get_json(url, params):
    resp = requests.get(url, params=params, timeout=10)
    return resp.json()


def _http_post_json(url, params, body):
    resp = requests.post(url, params=params, json=body, timeout=10)
    return resp.json()


def _pick_ci(data, *names):
    """大小写兼容读取字段（企业微信响应字段大小写存在差异）"""
    if not isinstance(data, dict):
        return None
    lower_map = {str(k).lower(): v for k, v in data.items()}
    for name in names:
        value = lower_map.get(name.lower())
        if value not in (None, ""):
            return value
    return None


def get_wechat_work_token(app_id, corpid, secret):
    cache_key = f"wechat_work:access_token:{app_id}"
    cached = cache.get(cache_key)
    if cached:
        return cached

    try:
        data = _http_get_json(
            f"{WECHAT_API_BASE}/cgi-bin/gettoken",
            {"corpid": corpid, "corpsecret": secret},
        )
    except Exception as exc:
        logger.error(
            "企业微信获取 access_token 调用失败: exception=%s",
            type(exc).__name__,
        )
        raise WeChatWorkAPIException(
            ErrorCode.WECHAT_API_ERROR, "企业微信API调用失败", http_status=502,
            errmsg=f"请求企业微信接口异常: {type(exc).__name__}",
        )

    errcode = data.get("errcode", 0)
    token = data.get("access_token")
    if errcode != 0 or not token:
        logger.error(
            "企业微信获取 access_token 失败: errcode=%s, errmsg=%s",
            errcode, redact_text(data.get("errmsg") or ""),
        )
        raise WeChatWorkAPIException(
            ErrorCode.WECHAT_API_ERROR, "企业微信API调用失败",
            http_status=502, errcode=errcode, errmsg=data.get("errmsg") or "",
        )

    cache.set(cache_key, token, TOKEN_CACHE_TTL)
    return token


def get_user_identity(access_token, code):
    """调用 auth/getuserinfo，返回 {userid, openid, user_ticket}"""
    try:
        data = _http_get_json(
            f"{WECHAT_API_BASE}/cgi-bin/auth/getuserinfo",
            {"access_token": access_token, "code": code},
        )
    except Exception as exc:
        logger.error(
            "企业微信获取用户身份调用失败: exception=%s",
            type(exc).__name__,
        )
        raise WeChatWorkAPIException(
            ErrorCode.WECHAT_API_ERROR, "企业微信API调用失败", http_status=502,
            errmsg=f"请求企业微信接口异常: {type(exc).__name__}",
        )

    errcode = data.get("errcode", 0)
    if errcode in (40029, 42007):
        raise WeChatWorkAPIException(
            ErrorCode.WECHAT_WORK_AUTH_EXPIRED, http_status=400,
            errcode=errcode, errmsg=data.get("errmsg") or "",
        )
    if errcode != 0:
        logger.error(
            "企业微信获取用户身份失败: errcode=%s, errmsg=%s",
            errcode, redact_text(data.get("errmsg") or ""),
        )
        raise WeChatWorkAPIException(
            ErrorCode.WECHAT_API_ERROR, "企业微信API调用失败",
            http_status=502, errcode=errcode, errmsg=data.get("errmsg") or "",
        )

    return {
        "userid": _pick_ci(data, "userid", "UserId"),
        "openid": _pick_ci(data, "openid", "OpenId"),
        "user_ticket": _pick_ci(data, "user_ticket", "UserTicket"),
    }


def get_user_detail(access_token, userid, user_ticket=None):
    """获取成员详情；失败（含无权限）降级返回空 dict，不阻断登录"""
    try:
        if user_ticket:
            data = _http_post_json(
                f"{WECHAT_API_BASE}/cgi-bin/auth/getuserdetail",
                {"access_token": access_token},
                {"user_ticket": user_ticket},
            )
        else:
            data = _http_get_json(
                f"{WECHAT_API_BASE}/cgi-bin/user/get",
                {"access_token": access_token, "userid": userid},
            )
    except Exception as exc:
        logger.warning(
            "企业微信获取成员详情调用失败，降级为空详情: exception=%s",
            type(exc).__name__,
        )
        return {}

    errcode = data.get("errcode", 0)
    if errcode != 0:
        logger.warning(
            "企业微信获取成员详情失败，降级为空详情: errcode=%s, errmsg=%s",
            errcode, redact_text(data.get("errmsg") or ""),
        )
        return {}

    department = data.get("department")
    if isinstance(department, list):
        department_name = ",".join(str(d) for d in department) if department else None
    else:
        department_name = data.get("department_name") or department

    return {
        "userid": _pick_ci(data, "userid", "UserId") or userid,
        "name": _pick_ci(data, "name", "Name"),
        "avatar": _pick_ci(data, "avatar", "Avatar"),
        "mobile": _pick_ci(data, "mobile", "Mobile"),
        "email": _pick_ci(data, "email", "Email", "biz_mail", "BizMail"),
        "department_name": department_name,
    }


def build_authorize_url(mode, corpid, agentid, callback_url, scope, state):
    encoded_callback = quote(callback_url, safe="")
    if mode == "qr":
        query = urlencode({
            "login_type": "CorpApp",
            "appid": corpid,
            "agentid": agentid,
            "redirect_uri": callback_url,
            "state": state,
        })
        return f"https://login.work.weixin.qq.com/wwlogin/sso/login?{query}"
    query = (
        f"appid={corpid}"
        f"&redirect_uri={encoded_callback}"
        f"&response_type=code"
        f"&scope={scope}"
        f"&state={state}"
        f"&agentid={agentid}"
    )
    return f"https://open.weixin.qq.com/connect/oauth2/authorize?{query}#wechat_redirect"


def issue_state(app_key, redirect_uri, scope, mode, client_state=None, bind_user_id=None):
    now = timezone.now()
    state = "ww_state_" + secrets.token_hex(16)
    return WeChatWorkAuthState.objects.create(
        state=state,
        app_key=app_key,
        redirect_uri=redirect_uri,
        scope=scope or "",
        mode=mode,
        client_state=client_state or None,
        bind_user_id=bind_user_id,
        expires_at=now + timedelta(seconds=STATE_TTL_SECONDS),
    )


def consume_state(state):
    """托管回调消费 state，仅接受 oauth/qr 模式"""
    if not state:
        return None
    now = timezone.now()
    updated = WeChatWorkAuthState.objects.filter(
        state=state,
        mode__in=HOSTED_MODES,
        used_at__isnull=True,
        expires_at__gt=now,
    ).update(used_at=now)
    if updated == 0:
        return None
    return WeChatWorkAuthState.objects.filter(state=state).first()


def consume_state_bound(
    state, app_key, redirect_uri=None, mode=SELF_HOSTED_QR_MODE, modes=None,
    bind_user_id=None,
):
    """自托管模式原子消费 state：成功返回 state 记录，失败返回 None"""
    if not state or not app_key:
        return None
    now = timezone.now()
    filters = {
        "state": state,
        "app_key": app_key,
        "used_at__isnull": True,
        "expires_at__gt": now,
    }
    if modes is not None:
        filters["mode__in"] = tuple(modes)
    else:
        filters["mode"] = mode
    if redirect_uri is not None:
        filters["redirect_uri"] = redirect_uri
    if bind_user_id is not None:
        filters["bind_user_id"] = bind_user_id
    updated = WeChatWorkAuthState.objects.filter(**filters).update(used_at=now)
    if updated != 1:
        return None
    return WeChatWorkAuthState.objects.filter(state=state).first()


def _append_query(redirect_uri, params):
    separator = "&" if "?" in redirect_uri else "?"
    return f"{redirect_uri}{separator}{urlencode(params, doseq=True)}"


def _redirect(url):
    response = HttpResponseRedirect(url)
    response["Cache-Control"] = "no-store"
    response["Referrer-Policy"] = "no-referrer"
    return response


def redirect_with_tokens(
    state_record, access_token, refresh_token, persisted,
    created_new_user=False, mismatched_fields=None, must_change_password=False,
):
    params = {
        "access_token": access_token,
        "refresh_token": refresh_token,
        "persisted": "true" if persisted else "false",
        "created_new_user": "true" if created_new_user else "false",
        "must_change_password": "true" if must_change_password else "false",
    }
    if mismatched_fields:
        params["mismatched_fields"] = list(mismatched_fields)
    if state_record.client_state:
        params["state"] = state_record.client_state
    return _redirect(_append_query(state_record.redirect_uri, params))


def redirect_with_error(state_record, error_code, error_message, detail=None):
    params = {
        "error_code": error_code,
        "error_message": error_message,
    }
    for key, value in (detail or {}).items():
        if value not in (None, ""):
            params[key] = value
    if state_record.client_state:
        params["state"] = state_record.client_state
    return _redirect(_append_query(state_record.redirect_uri, params))
