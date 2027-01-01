"""Agent 管理页不得把 API Key 回显到页面源码（安全回归）。

背景（2027-01-01 安全审计第 3 项）：`/config/agents/{name}` 详情页把
provider 的 api_key 明文写进 <input value="..."> 与 JS 变量 `_curApiKey`，
而 `/config/agents` 添加页把 Commander 的 api_key 内嵌为 `__neo_api_key`
（用于自动预填）。任何能打开管理页的人（含被窃取的会话）都能从 HTML
源码直接读走 API Key。

修复口径：
- 页面源码里永不出现 api_key（详情页只给「已配置 / 尚未配置」占位符）；
- 保存接口 api_key 留空 = 保持现有 key 不变；
- 该服务商本来就无 key 且留空 → fail-closed 400。
"""
import asyncio
import json
import os
import sys
import types

import pytest

if os.path.isdir("/app") and "/app" not in sys.path:
    sys.path.insert(0, "/app")

try:
    import cloud_agent_gateway.package_source  # noqa: F401
except Exception:  # pragma: no cover - 旧版 CAG 环境兜底
    _m = types.ModuleType("cloud_agent_gateway.package_source")
    _m.get_package_source = lambda *a, **k: None
    _m.build_source_link = lambda *a, **k: ""
    sys.modules["cloud_agent_gateway.package_source"] = _m

from nanobot_legion import agent_handlers as ah


SECRET = "sk-LEAK-CANARY-9f3a7c"
NEO_SECRET = "sk-NEO-LEAK-CANARY-4b2e1d"


class _FakePlatform:
    def is_commander(self, user):
        return user == "DreamShepherd2006"


class _FakeRequest:
    def __init__(self, *, user="DreamShepherd2006", path_params=None, body=None):
        self.session = {"user": user}
        self.path_params = path_params or {}
        self._body = body
        self.app = types.SimpleNamespace(
            state=types.SimpleNamespace(
                gatekeeper=types.SimpleNamespace(_platform=_FakePlatform())
            )
        )

    async def json(self):
        return self._body


def _write(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


@pytest.fixture()
def env(tmp_path, monkeypatch):
    """临时 data_root：neo + worker1 各带一个 config.json。"""
    data_root = tmp_path
    _write(
        os.path.join(data_root, "instances", "neo", "config.json"),
        {
            "agents": {"defaults": {"provider": "deepseek", "model": "deepseek-v4-pro"}},
            "providers": {"deepseek": {"api_key": NEO_SECRET, "api_base": "https://api.deepseek.com"}},
            "gateway": {"port": 18790},
            "channels": {"websocket": {"port": 18791}},
        },
    )
    _write(
        os.path.join(data_root, "instances", "worker1", "config.json"),
        {
            "agents": {"defaults": {"provider": "deepseek", "model": "deepseek-v4-flash"}},
            "providers": {"deepseek": {"api_key": SECRET, "api_base": "https://api.deepseek.com"}},
            "gateway": {"port": 18810},
            "channels": {"websocket": {"port": 18811}},
        },
    )

    squad_cfg = {
        "data_root": str(data_root),
        "peers": {
            "neo": {"id": "squad:commander"},
            "worker1": {"id": "worker1"},
        },
    }
    monkeypatch.setattr(ah, "load_config", lambda *a, **k: squad_cfg)
    monkeypatch.setattr(ah, "_detect_running_agents", lambda *a, **k: {})
    monkeypatch.setattr(ah, "_find_archived_agents", lambda *a, **k: [])
    return data_root


def _html(resp):
    body = getattr(resp, "body", None)
    if body is None:
        body = getattr(resp, "content", b"")
    return body.decode("utf-8") if isinstance(body, bytes) else str(body)


# ── 页面不得回显 API Key ────────────────────────────────────

def test_agent_detail_page_never_renders_api_key(env):
    resp = asyncio.run(ah.agent_detail(_FakeRequest(path_params={"name": "worker1"})))
    html = _html(resp)
    assert SECRET not in html
    assert "已配置（留空 = 保持不变）" in html


def test_agent_detail_page_hints_when_no_key(env, tmp_path):
    cfg_path = os.path.join(str(tmp_path), "instances", "worker1", "config.json")
    cfg = json.load(open(cfg_path))
    cfg["providers"]["deepseek"]["api_key"] = ""
    _write(cfg_path, cfg)

    resp = asyncio.run(ah.agent_detail(_FakeRequest(path_params={"name": "worker1"})))
    html = _html(resp)
    assert "尚未配置，请填写" in html


def test_agent_list_page_never_renders_neo_api_key(env):
    resp = asyncio.run(ah.agent_page(_FakeRequest()))
    html = _html(resp)
    assert NEO_SECRET not in html
    assert "deepseek" in html  # provider 预选仍保留


def test_templates_have_no_api_key_placeholders():
    base = os.path.dirname(ah.__file__)
    for fname in ("agent_config_detail.html", "agent_config.html"):
        s = open(os.path.join(base, fname), encoding="utf-8").read()
        for token in ("{api_key_escaped}", "{api_key_json}", "{neo_api_key}"):
            assert token not in s, f"{fname} 仍含 {token}"


# ── 保存：留空 = 保持不变；无 key 且留空 fail-closed ─────────

def test_save_with_empty_key_keeps_existing(env, tmp_path):
    req = _FakeRequest(
        path_params={"name": "worker1"},
        body={"provider": "deepseek", "api_key": "", "model": "deepseek-v4-flash"},
    )
    resp = asyncio.run(ah.save_agent_detail(req))
    assert resp.status_code == 200
    cfg = json.load(open(os.path.join(str(tmp_path), "instances", "worker1", "config.json")))
    assert cfg["providers"]["deepseek"]["api_key"] == SECRET
    assert cfg["agents"]["defaults"]["provider"] == "deepseek"


def test_save_with_empty_key_and_no_existing_key_fails_closed(env, tmp_path):
    req = _FakeRequest(
        path_params={"name": "worker1"},
        body={"provider": "openai", "api_key": "", "model": "gpt-4o"},
    )
    resp = asyncio.run(ah.save_agent_detail(req))
    assert resp.status_code == 400
    body = json.loads(_html(resp))
    assert body["ok"] is False
    assert "尚未配置 API Key" in body["error"]
    cfg = json.load(open(os.path.join(str(tmp_path), "instances", "worker1", "config.json")))
    assert cfg["agents"]["defaults"]["provider"] == "deepseek"  # 未被改动


def test_save_with_new_key_overwrites(env, tmp_path):
    req = _FakeRequest(
        path_params={"name": "worker1"},
        body={"provider": "deepseek", "api_key": "sk-new-key", "model": "deepseek-v4-flash"},
    )
    resp = asyncio.run(ah.save_agent_detail(req))
    assert resp.status_code == 200
    cfg = json.load(open(os.path.join(str(tmp_path), "instances", "worker1", "config.json")))
    assert cfg["providers"]["deepseek"]["api_key"] == "sk-new-key"
