"""HTTP 鉴权：未登录 / 未授权访客访问 `/webui/bootstrap` 等代理路径一律 403。

回归背景（2027-01-02）：`/webui/bootstrap` 会签发 `nbwt_` token，旧版把它写在
CAG hf_staging 的 `public_paths` 里（匿名可过 middleware）。CAG 侧已收紧
（cloud-agent-gateway `feat/webui-bootstrap-auth`），这里在 gatekeeper 侧锁住
第二道防线：catch-all 代理对没有授权映射的请求直接 403，绝不落到下游 agent。

前置：`_resolve_user_context` → `_get_agent_for_user`（白名单守卫，见 test_ws_auth）。
"""

import asyncio
import os
import sys
import types

# 测试容器里可能装的是旧版 cloud_agent_gateway（0.1.5，缺 package_source），
# 且平台检测会 bare-import /app 下的 squad_config_loader —— 这里做最小兜底。
if os.path.isdir("/app") and "/app" not in sys.path:
    sys.path.insert(0, "/app")
try:  # pragma: no cover - 仅旧版 CAG 环境触发
    import cloud_agent_gateway.package_source  # noqa: F401
except Exception:  # pragma: no cover
    _m = types.ModuleType("cloud_agent_gateway.package_source")
    _m.get_package_source = lambda *a, **k: None
    _m.build_source_link = lambda *a, **k: ""
    sys.modules["cloud_agent_gateway.package_source"] = _m

from nanobot_legion import gatekeeper as gk_mod
from nanobot_legion import gatekeeper_handlers as handlers
from nanobot_legion.gatekeeper import Gatekeeper


class _FakePlatform:
    proxy_header_blacklist: list[str] = []

    def get_agent_for_user(self, username):
        # 模拟 CAG <= 0.1.5：未知用户 fallback 到 neo —— gatekeeper 必须自己挡
        return "neo"


class _FakeApp:
    def __init__(self, gk):
        self.state = type("S", (), {"gatekeeper": gk})()


class _FakeResponse:
    def __init__(self, body: bytes, status_code: int = 200,
                 content_type: str = "application/json"):
        self._body = body
        self.status_code = status_code
        self.headers = {"content-type": content_type}

    async def aread(self):
        return self._body

    async def aiter_raw(self):
        yield self._body


class _FakeHTTPClient:
    """记录下游请求；响应由 `reply` 决定。"""

    def __init__(self, reply: bytes = b'{"token": "nbwt_x", "ws_path": "/ws"}'):
        self.reply = reply
        self.requests = []

    def build_request(self, method, url, headers=None, content=b""):
        req = types.SimpleNamespace(method=method, url=url,
                                    headers=headers or {}, content=content)
        self.requests.append(req)
        return req

    async def send(self, req, stream=True):
        return _FakeResponse(self.reply)


class _FakeRequest:
    """最小请求桩：只需要 session / app / method / headers / url / body()。"""

    def __init__(self, gk, session_user=None, with_session=True,
                 query: str = ""):
        self.app = _FakeApp(gk)
        self.method = "GET"
        self.headers = {}
        self.url = types.SimpleNamespace(query=query)
        self.query_params = {}
        if with_session:
            self.session = {"user": session_user}

    async def body(self):
        return b""


class _FakeGK:
    _platform = _FakePlatform()
    squad_roster = {"neo": {"id": "neo", "gateway_port": 18790, "ws_port": 18791}}
    webui_agent = "neo"

    _get_agent_for_user = Gatekeeper._get_agent_for_user
    _resolve_user_context = Gatekeeper._resolve_user_context

    def __init__(self):
        self.logs = []
        self.neo_client = _FakeHTTPClient()
        self._http_clients = {"neo": self.neo_client}

    def _log(self, msg):
        self.logs.append(msg)


def _patch_cfg(monkeypatch, whitelist=("DreamShepherd2006",), user_map=None):
    monkeypatch.setattr(gk_mod, "get_commander_whitelist", lambda: list(whitelist))
    monkeypatch.setattr(gk_mod, "get_user_agent_map", lambda: dict(user_map or {}))


def test_anonymous_bootstrap_blocked_before_proxy(monkeypatch):
    """匿名访客拿不到 nbwt_ token —— 403 且下游一次都没被调用。"""
    _patch_cfg(monkeypatch)
    gk = _FakeGK()
    resp = asyncio.run(handlers.handle_catch_all(
        _FakeRequest(gk, with_session=False), "webui/bootstrap"))
    assert resp.status_code == 403
    assert b"nbwt" not in resp.body
    assert gk.neo_client.requests == []


def test_guest_session_bootstrap_blocked(monkeypatch):
    """session 里是 Guest（未登录态被中间件补的占位）同样拒绝。"""
    _patch_cfg(monkeypatch)
    gk = _FakeGK()
    resp = asyncio.run(handlers.handle_catch_all(
        _FakeRequest(gk, session_user={"username": "Guest"}), "webui/bootstrap"))
    assert resp.status_code == 403
    assert gk.neo_client.requests == []


def test_unlisted_user_bootstrap_blocked(monkeypatch):
    _patch_cfg(monkeypatch)
    gk = _FakeGK()
    resp = asyncio.run(handlers.handle_catch_all(
        _FakeRequest(gk, session_user={"username": "intruder"}), "webui/bootstrap"))
    assert resp.status_code == 403
    assert gk.neo_client.requests == []


def test_commander_bootstrap_proxies_and_rewrites_ws_url(monkeypatch):
    """已授权用户正常透传，且 ws_url 被改写为 ws_path（Host header fix）。"""
    _patch_cfg(monkeypatch)
    gk = _FakeGK()
    resp = asyncio.run(handlers.handle_catch_all(
        _FakeRequest(gk, session_user={"username": "DreamShepherd2006"}),
        "webui/bootstrap"))
    assert resp.status_code == 200
    assert b'"ws_url": "/ws"' in resp.body
    assert len(gk.neo_client.requests) == 1
    assert gk.neo_client.requests[0].url.path == "/webui/bootstrap"


def test_anonymous_sessions_proxy_blocked(monkeypatch):
    _patch_cfg(monkeypatch)
    gk = _FakeGK()
    resp = asyncio.run(handlers.handle_sessions(_FakeRequest(gk, with_session=False)))
    assert resp.status_code == 403
