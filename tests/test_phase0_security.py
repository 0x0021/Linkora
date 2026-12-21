"""Phase 0 安全加固（T1-T5）回归测试。

覆盖：
① T1 空密码 + auth_enabled=True 时 WebConfig 构造抛 ValueError（fail-closed）；
   空密码 + auth_enabled=False 不抛。
② T2 is_ssrf_safe 拒 unspecified/reserved/multicast（含 0.0.0.0），公网仍 True。
③ T3 限流账号维度（IP|username）独立计数，且激活 _AUTH_BLOCK_SECONDS
   （窗口刚过但 block_until 未过期仍封锁，避免立即再爆破）。
"""
from __future__ import annotations

import time
from unittest.mock import patch

import pytest

from src.config import AppConfig, WebConfig
from web import api as web_api
from web.security import is_ssrf_safe


# ---------------------------------------------------------------------------
# T1 — 空密码启动强校验（fail-closed）
# ---------------------------------------------------------------------------
def test_webconfig_empty_password_with_auth_enabled_raises():
    # 空字符串与纯空白均视为空密码，应拒绝
    with pytest.raises(ValueError):
        WebConfig(auth_enabled=True, auth_password="")
    with pytest.raises(ValueError):
        WebConfig(auth_enabled=True, auth_password="   \t\n")


def test_webconfig_empty_password_with_auth_disabled_ok():
    # 关闭全局鉴权时空密码允许（信任内网/反代场景）
    cfg = WebConfig(auth_enabled=False, auth_password="")
    assert cfg.auth_enabled is False
    # AppConfig 整体构造也不应受影响
    app = AppConfig(web={"auth_enabled": False, "auth_password": ""})
    assert app.web.auth_enabled is False


def test_webconfig_known_default_password_rejected():
    # 已知默认/弱口令（如 please-change-me，曾被「恢复出厂」写死）等同公开，必须拒绝启动。
    # 见 WebConfig._enforce_non_empty_auth_password。
    for weak in ("please-change-me", "changeme", "admin", "password"):
        with pytest.raises(ValueError):
            WebConfig(auth_enabled=True, auth_password=weak)
    # 空白口令（仅空格/换行）与空口令同等视为未配置
    with pytest.raises(ValueError):
        WebConfig(auth_enabled=True, auth_password="   \t\n")


# ---------------------------------------------------------------------------
# T2 — is_ssrf_safe 扩大拒绝范围
# ---------------------------------------------------------------------------
def _mock_resolve(ip: str):
    # socket.getaddrinfo 返回 [(family, type, proto, canonname, sockaddr), ...]
    return [(None, None, None, None, (ip, 0))]


def test_is_ssrf_safe_rejects_unspecified_zero():
    # 0.0.0.0 / :: 未指定地址（原放行漏洞）
    with patch("src.utils.net.socket.getaddrinfo", return_value=_mock_resolve("0.0.0.0")):
        assert is_ssrf_safe("http://0.0.0.0") is False
    with patch("src.utils.net.socket.getaddrinfo", return_value=_mock_resolve("0.0.0.0")):
        assert is_ssrf_safe("http://0.0.0.0:8080") is False
    with patch("src.utils.net.socket.getaddrinfo", return_value=_mock_resolve("::")):
        assert is_ssrf_safe("http://[::]") is False


def test_is_ssrf_safe_rejects_private_linklocal_reserved_multicast():
    bad = {
        "192.168.1.1": "私网",
        "10.0.0.1": "私网 A",
        "127.0.0.1": "回环",
        "169.254.0.1": "链路本地",
        "240.0.0.1": "保留段",
        "224.0.0.1": "组播",
    }
    for ip, _desc in bad.items():
        with patch("src.utils.net.socket.getaddrinfo", return_value=_mock_resolve(ip)):
            assert is_ssrf_safe(f"http://{ip}") is False


def test_is_ssrf_safe_allows_public():
    # 正常公网域名（解析为公网 IP）仍通过
    with patch("src.utils.net.socket.getaddrinfo", return_value=_mock_resolve("93.184.216.34")):
        assert is_ssrf_safe("http://example.com") is True
    # 非 http(s) 协议仍拒绝
    with patch("src.utils.net.socket.getaddrinfo", return_value=_mock_resolve("93.184.216.34")):
        assert is_ssrf_safe("ftp://example.com") is False


# ---------------------------------------------------------------------------
# T3 — 限流账号维度 + 激活 _AUTH_BLOCK_SECONDS
# ---------------------------------------------------------------------------
def test_rate_limit_account_dimension_independent():
    web_api._AUTH_FAILS.clear()
    ip = "203.0.113.9"
    account_key = f"{ip}|admin"
    try:
        # IP 维度超阈值被封
        for _ in range(web_api._AUTH_MAX_FAILS):
            web_api._auth_record_fail(ip)
        assert web_api._auth_rate_allowed(ip) is False

        # 账号维度独立计数：另一用户名达到阈值也被封
        web_api._AUTH_FAILS.clear()
        for _ in range(web_api._AUTH_MAX_FAILS):
            web_api._auth_record_fail(account_key)
        assert web_api._auth_rate_allowed(account_key) is False
        # IP 维度未受账号维度拖累（独立）
        assert web_api._auth_rate_allowed(ip) is True
    finally:
        web_api._AUTH_FAILS.clear()


def test_block_until_persists_beyond_window():
    """激活 _AUTH_BLOCK_SECONDS：窗口刚过但 block_until 未过期仍封锁。"""
    web_api._AUTH_FAILS.clear()
    ip = "198.51.100.7"
    try:
        for _ in range(web_api._AUTH_MAX_FAILS):
            web_api._auth_record_fail(ip)
        entry = web_api._AUTH_FAILS[ip]
        assert entry["block_until"] > time.time()
        # 立刻再查仍封锁（block_until 生效）
        assert web_api._auth_rate_allowed(ip) is False

        # 模拟「窗口刚过」：把失败时间戳前移到窗口之外，
        # 但 block_until 尚未到期 —— 此时仍应封锁（防立即再爆破）
        entry["fails"] = [time.time() - (web_api._AUTH_FAIL_WINDOW + 10)] * web_api._AUTH_MAX_FAILS
        assert entry["block_until"] > time.time()
        assert web_api._auth_rate_allowed(ip) is False
    finally:
        web_api._AUTH_FAILS.clear()


# ---------------------------------------------------------------------------
# T4 — 过期 JWT 不得吃掉登录失败额度（2026-12-21 登录 429 事故回归）
# ---------------------------------------------------------------------------
def _auth_request(ip: str):
    from starlette.requests import Request

    return Request({
        "type": "http",
        "method": "GET",
        "path": "/api/stats",
        "headers": [(b"authorization", b"Bearer any-token")],
        "client": (ip, 12345),
        "query_string": b"",
        "scheme": "http",
        "server": ("testserver", 80),
    })


def test_expired_jwt_does_not_consume_login_quota():
    """过期令牌是正常会话事件；页面刷新时的并发 401 不得把 IP 锁死。"""
    from types import SimpleNamespace
    from fastapi import HTTPException

    web_api._AUTH_FAILS.clear()
    ip = "203.0.113.55"
    try:
        with patch("web.api._get_cfg") as get_cfg, \
                patch("web.auth_middleware._token_manager.verify_token") as verify:
            get_cfg.return_value = SimpleNamespace(
                web=SimpleNamespace(auth_enabled=True)
            )
            verify.side_effect = HTTPException(status_code=401, detail="Token expired")
            for _ in range(web_api._AUTH_MAX_FAILS + 2):
                resp = web_api._require_basic_auth(_auth_request(ip))
                assert resp.status_code == 401
        assert ip not in web_api._AUTH_FAILS
        assert web_api._auth_rate_allowed(ip) is True
    finally:
        web_api._AUTH_FAILS.clear()


def test_invalid_signature_jwt_still_counts_toward_login_quota():
    """签名非法属于真实可疑失败，仍须计入 IP 额度（不削弱爆破防护）。"""
    from types import SimpleNamespace
    from fastapi import HTTPException

    web_api._AUTH_FAILS.clear()
    ip = "203.0.113.56"
    try:
        with patch("web.api._get_cfg") as get_cfg, \
                patch("web.auth_middleware._token_manager.verify_token") as verify:
            get_cfg.return_value = SimpleNamespace(
                web=SimpleNamespace(auth_enabled=True)
            )
            verify.side_effect = HTTPException(
                status_code=401, detail="Token verification failed"
            )
            for _ in range(web_api._AUTH_MAX_FAILS):
                resp = web_api._require_basic_auth(_auth_request(ip))
                assert resp.status_code == 401
        assert web_api._auth_rate_allowed(ip) is False
    finally:
        web_api._AUTH_FAILS.clear()


def test_successful_login_clears_prior_failures():
    """密码输对后清除残留失败计数，避免下一次输错立即触发 429。"""
    from unittest.mock import MagicMock
    from fastapi.testclient import TestClient

    web_api._AUTH_FAILS.clear()
    # TestClient 的默认连接 IP 即 "testclient"，须与 _client_ip() 取值一致
    ip = "testclient"
    account_key = f"{ip}|admin"
    try:
        web_api._auth_record_fail(ip)
        web_api._auth_record_fail(account_key)
        with patch("web.api._get_cfg") as get_cfg, \
                patch("web.api._auth_check", return_value=True), \
                patch("web.auth_middleware.login") as jwt_login:
            cfg = MagicMock()
            cfg.web.auth_enabled = True
            cfg.web.auth_username = "admin"
            cfg.web.auth_password = "testpass"
            get_cfg.return_value = cfg
            jwt_login.return_value = {
                "access_token": "test-token", "token_type": "bearer", "role": "admin"
            }
            client = TestClient(web_api.app)
            resp = client.post(
                "/api/auth/login",
                json={"username": "admin", "password": "testpass"},
            )
            assert resp.status_code == 200
        assert ip not in web_api._AUTH_FAILS
        assert account_key not in web_api._AUTH_FAILS
    finally:
        web_api._AUTH_FAILS.clear()
