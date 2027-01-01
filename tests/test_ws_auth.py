"""WS 鉴权：未登录 / 未授权访客在 accept 之前就被 4001 拒绝（不再泄露 roster）。

回归背景（2027-01-01）：quant-demo 出现匿名 Guest 通过 catch-all WS 连上
gatekeeper 并被路由到 neo（CAG 0.1.5 的 get_agent_for_user 对未知用户
fallback 到 webui_agent）。旧实现先 accept() 再判定，访客在 4001 之前还
能拿到 roster / legion_status / tasks。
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

from nanobot_legion import gatekeeper_ws_proxy as wsp
from nanobot_legion import gatekeeper as gk_mod
from nanobot_legion.gatekeeper import Gatekeeper


class _FakePlatform:
    """模拟 CAG <= 0.1.5：未知用户 fallback 到 webui_agent（neo）。"""

    def extract_username(self, user):
        if isinstance(user, dict):
            return (user.get("preferred_username") or user.get("username")
                    or user.get("login") or user.get("name") or "Unknown")
        return "Unknown"

    def is_commander(self, user):
        return isinstance(user, dict) and self.extract_username(user) in ("DreamShepherd2006",)

    def get_agent_for_user(self, username):
        # 老版本 fallback：任何未知用户都路由到 neo —— gatekeeper 必须挡下
        return "neo"


class _FakeApp:
    def __init__(self, gk):
        self.state = type("S", (), {"gatekeeper": gk})()


class _FakeWS:
    def __init__(self, session_user=None, with_session=True):
        self.scope = {"session": {"user": session_user}} if with_session else {}
        self.app = None
        self.accepted = False
        self.sent = []
        self.closed = None

    async def accept(self):
        self.accepted = True

    async def send_text(self, text):
        self.sent.append(text)

    async def close(self, code=1000, reason=""):
        self.closed = (code, reason)


class _FakeGK:
    _platform = _FakePlatform()
    squad_roster = {"neo": {"id": "neo", "gateway_port": 18790, "ws_port": 18791}}
    legion_status = {}
    _nanobot_version = "test"
    latest_tasks = []
    webui_agent = "neo"

    _get_agent_for_user = Gatekeeper._get_agent_for_user

    def __init__(self):
        self.logs = []

    def _log(self, msg):
        self.logs.append(msg)


def _patch_cfg(monkeypatch, whitelist=("DreamShepherd2006",), user_map=None):
    monkeypatch.setattr(gk_mod, "get_commander_whitelist", lambda: list(whitelist))
    monkeypatch.setattr(gk_mod, "get_user_agent_map", lambda: dict(user_map or {}))


def _run(gk, ws):
    ws.app = _FakeApp(gk)
    asyncio.run(wsp.handle_ws_proxy("ws", ws))
    return ws


def test_anonymous_ws_rejected_before_accept(monkeypatch):
    _patch_cfg(monkeypatch)
    gk = _FakeGK()
    ws = _run(gk, _FakeWS(with_session=False))
    assert ws.accepted is False
    assert ws.closed == (4001, "unauthorized")
    assert ws.sent == []            # 没有 roster / legion_status 泄露
    assert any("WS 拒绝" in line for line in gk.logs)


def test_unlisted_user_rejected_even_with_platform_fallback(monkeypatch):
    """CAG 0.1.5 fallback（未知用户→neo）不得让未授权用户通过。"""
    _patch_cfg(monkeypatch)
    gk = _FakeGK()
    ws = _run(gk, _FakeWS(session_user={"username": "intruder"}))
    assert ws.accepted is False
    assert ws.closed == (4001, "unauthorized")
    assert ws.sent == []


def test_platform_unknown_username_rejected_before_accept(monkeypatch):
    _patch_cfg(monkeypatch)
    gk = _FakeGK()
    ws = _run(gk, _FakeWS(session_user={"username": "intruder2"}, with_session=True))
    assert ws.accepted is False
    assert ws.closed == (4001, "unauthorized")


def test_commander_passes_auth_then_proxies(monkeypatch):
    _patch_cfg(monkeypatch)
    gk = _FakeGK()

    class _BoomWS:
        @staticmethod
        async def connect(*a, **kw):
            raise RuntimeError("no agent in test")

    monkeypatch.setattr(wsp, "websockets", _BoomWS)
    ws = _run(gk, _FakeWS(session_user={"username": "DreamShepherd2006"}))
    assert ws.accepted is True
    assert ws.closed is not None
    assert ws.sent and '"auth_status"' in ws.sent[0]
    assert '"commander"' in ws.sent[0]


def test_mapped_user_allowed(monkeypatch):
    _patch_cfg(monkeypatch, user_map={"mapped": "quant"})
    gk = _FakeGK()

    class _BoomWS:
        @staticmethod
        async def connect(*a, **kw):
            raise RuntimeError("no agent in test")

    monkeypatch.setattr(wsp, "websockets", _BoomWS)
    ws = _run(gk, _FakeWS(session_user={"username": "mapped"}))
    assert ws.accepted is True


def test_get_agent_for_user_guard(monkeypatch):
    _patch_cfg(monkeypatch)
    gk = _FakeGK()
    assert gk._get_agent_for_user("Guest") == ""
    assert gk._get_agent_for_user("Unknown") == ""
    assert gk._get_agent_for_user("") == ""
    assert gk._get_agent_for_user("intruder") == ""
    assert gk._get_agent_for_user("DreamShepherd2006") == "neo"


def test_wildcard_whitelist_grants_nothing(monkeypatch):
    """No open-platform escape hatch: whitelist == ["*"] gives nobody access."""
    _patch_cfg(monkeypatch, whitelist=("*",))
    gk = _FakeGK()
    assert gk._get_agent_for_user("anyone") == ""
    assert gk._get_agent_for_user("Guest") == ""
