"""开发模式（DEBUG）跨域预检必须支持携带 credentials 的请求。

H5 一键登录调用 /api/v1/wework/public/login_sessions 时需要携带 Cookie（credentials: include），
若预检响应为 Access-Control-Allow-Origin: * 且缺少 Access-Control-Allow-Credentials: true，
浏览器会直接拦截请求，表现为 uni-app 的 request:fail。
"""

from django.conf import settings
from django.test import Client, override_settings


@override_settings(DEBUG=True)
def test_debug_preflight_allows_credentials():
    assert settings.CORS_ALLOW_CREDENTIALS is True

    client = Client()
    origin = "https://h5.example.com"
    resp = client.options(
        "/api/v1/wework/public/login_sessions",
        HTTP_ORIGIN=origin,
        HTTP_ACCESS_CONTROL_REQUEST_METHOD="POST",
        HTTP_ACCESS_CONTROL_REQUEST_HEADERS="content-type",
    )
    assert resp.status_code == 200
    assert resp["Access-Control-Allow-Origin"] == origin
    assert resp["Access-Control-Allow-Credentials"] == "true"
