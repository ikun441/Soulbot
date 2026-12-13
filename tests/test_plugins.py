"""Folder plugin execution and market integrity; network responses are contract fixtures."""

import asyncio
import hashlib
import json
from pathlib import Path

import httpx
import pytest
import yaml
from fastapi.testclient import TestClient

from soulbot.app import build_services, create_web_app
from soulbot.core.agent import plugin_emotion_snapshot
from soulbot.core.emotion import STATES
from soulbot.core.events import ChatEvent
from soulbot.providers.llm.base import Completion, ProviderError
from soulbot.services.media_service import MediaError
from soulbot.services.plugin_manifest import Manifest
from soulbot.tools.media_tools import specifications
from soulbot.tools.registry import ToolContext


@pytest.fixture
def s(tmp_path):
    return build_services(tmp_path)


def package(s, plugin_id="echo"):
    root = s.plugins.root / plugin_id
    root.mkdir()
    marker = s.root / "imported.txt"
    manifest = {
        "api_version": 1,
        "define": {
            "name": "示例问候",
            "author": "fixture",
            "version": "v0.1.0",
            "info": "用于测试单文件夹加载",
        },
        "parameters": {
            "greeting": {"type": "string", "label": "前缀", "default": "你好", "max_length": 30},
            "repeat": {
                "type": "integer",
                "label": "次数",
                "default": 1,
                "minimum": 1,
                "maximum": 3,
            },
            "api_key": {"type": "string", "label": "密钥", "default": "", "secret": True},
        },
        "config": {"greeting": "你好"},
    }
    (root / "config.yaml").write_text(yaml.safe_dump(manifest, allow_unicode=True))
    (root / "plugin.py").write_text(f"""from pathlib import Path
from pydantic import BaseModel
Path({str(marker)!r}).write_text('loaded')
class Args(BaseModel):
    name: str

def register(api):
    async def greet(args,context):
        return {{'message': api.params['greeting']+args.name, 'repeat':api.params['repeat']}}
    api.tool(name='greet',description='问候',schema=Args,handler=greet,permission='auto')
""")
    (root / "README.md").write_text("Fixture package only")
    (root / "LICENSE").write_text("MIT")
    return root, manifest, marker


def test_scan_does_not_import_and_enable_requires_explicit_state(s):
    root, manifest, marker = package(s)
    item = s.plugins.listing()["items"][0]
    assert item["define"] == manifest["define"] and not item["enabled"]
    assert not marker.exists() and "plugin_echo__greet" not in s.tools.tools
    asyncio.run(s.plugins.enable("echo", 0))
    assert marker.exists()
    assert "plugin_echo__greet" in s.tools.tools
    assert s.tools.permissions.policy("plugin_echo__greet") == "approval"
    assert any(v["function"]["name"] == "plugin_echo__greet" for v in specifications(s))
    asyncio.run(s.plugins.disable("echo", 1))
    assert "plugin_echo__greet" not in s.tools.tools


def test_parameters_hot_update_secret_redaction_and_schema_validation(s):
    package(s)
    s.plugins.configure(
        "echo",
        0,
        {"greeting": "喵", "repeat": 2},
        {"api_key": "private-fixture-secret"},
        [],
        "auto",
    )
    asyncio.run(s.plugins.enable("echo", 1))
    value = asyncio.run(s.tools.execute("plugin_echo__greet", {"name": "朋友"}, ToolContext()))
    assert value == {"message": "喵朋友", "repeat": 2}
    item = s.plugins.listing()["items"][0]
    assert item["secrets"] == {"api_key": True} and "private-fixture-secret" not in json.dumps(item)
    assert s.plugins.parameters("echo")["api_key"] == "private-fixture-secret"
    with pytest.raises(ValueError):
        s.plugins.configure("echo", 2, {"repeat": True}, {}, [], "auto")
    with pytest.raises(ValueError):
        s.plugins.configure("echo", 2, {"repeat": 4}, {}, [], "auto")
    s.plugins.configure("echo", 2, {"greeting": "新前缀"}, {}, [], "auto")
    assert (
        asyncio.run(s.tools.execute("plugin_echo__greet", {"name": "朋友"}, ToolContext()))[
            "message"
        ]
        == "新前缀朋友"
    )
    with pytest.raises(ValueError):
        asyncio.run(
            s.tools.execute(
                "plugin_echo__greet", {"name": "朋友", "unexpected": True}, ToolContext()
            )
        )


def test_changed_code_is_not_executed_on_next_start(s):
    root, _, marker = package(s)
    asyncio.run(s.plugins.enable("echo", 0))
    asyncio.run(s.plugins.close())
    marker.unlink()
    with (root / "plugin.py").open("a") as f:
        f.write("\n# edited after approval\n")
    reopened = build_services(s.root)
    asyncio.run(reopened.plugins.startup())
    assert not marker.exists() and not reopened.plugins.state("echo")["enabled"]


def test_disable_revokes_stale_approval_and_global_switch(s):
    package(s)
    asyncio.run(s.plugins.enable("echo", 0))
    s.config.current.plugins.enabled = False
    assert s.tools.permissions.policy("plugin_echo__greet") == "deny"
    with pytest.raises(PermissionError):
        asyncio.run(s.tools.execute("plugin_echo__greet", {"name": "朋友"}, ToolContext()))
    assert not s.plugins.allowed("echo")


def test_manifest_capabilities_and_requires_are_optional_bounded_and_strict(s):
    _, manifest, _ = package(s)
    parsed = Manifest.model_validate(manifest)
    assert parsed.capabilities == [] and parsed.requires == []
    manifest["capabilities"] = ["memory", "search", "prompt_context"]
    manifest["requires"] = ["core_plugin"]
    checked = Manifest.model_validate(manifest)
    assert checked.capabilities == ["memory", "search", "prompt_context"]
    assert checked.requires == ["core_plugin"]
    for key, value in [
        ("capabilities", ["admin"]),
        ("capabilities", ["memory", "memory"]),
        ("requires", ["missing", "missing"]),
        ("requires", ["Uppercase"]),
        ("requires", [1]),
        ("requires", [str(i) for i in range(11)]),
    ]:
        invalid = {**manifest, key: value}
        with pytest.raises(ValueError):
            Manifest.model_validate(invalid)


def set_plugin_requires(s, plugin_id, requires):
    path = s.plugins.root / plugin_id / "config.yaml"
    value = yaml.safe_load(path.read_text())
    value["requires"] = requires
    path.write_text(yaml.safe_dump(value, allow_unicode=True))


def test_plugin_dependencies_gate_enable_calls_and_listing(s):
    package(s, "base")
    package(s, "dependent")
    set_plugin_requires(s, "dependent", ["base"])
    assert s.plugins.listing()["items"][-1]["requires"] == ["base"]

    async def run():
        with pytest.raises(MediaError, match="先启用"):
            await s.plugins.enable("dependent", 0)
        await s.plugins.enable("base", 0)
        await s.plugins.enable("dependent", 0)
        assert s.plugins.allowed("dependent")
        (s.plugins.root / "base/plugin.py").write_text(
            (s.plugins.root / "base/plugin.py").read_text() + "\n# changed after approval\n"
        )
        assert not s.plugins.allowed("dependent")
        with pytest.raises(PermissionError):
            await s.tools.execute("plugin_dependent__greet", {"name": "朋友"}, ToolContext())
        await s.plugins.disable("base", 1)
        assert not s.plugins.allowed("dependent")
        with pytest.raises(PermissionError):
            await s.tools.execute("plugin_dependent__greet", {"name": "朋友"}, ToolContext())

    asyncio.run(run())


def test_plugin_enable_rejects_self_and_circular_dependencies(s):
    package(s, "alpha")
    package(s, "beta")
    set_plugin_requires(s, "alpha", ["beta"])
    set_plugin_requires(s, "beta", ["alpha"])
    with pytest.raises(MediaError, match="循环"):
        asyncio.run(s.plugins.enable("alpha", 0))
    assert not s.plugins.runtime
    set_plugin_requires(s, "alpha", ["alpha"])
    with pytest.raises(MediaError, match="自身"):
        asyncio.run(s.plugins.enable("alpha", 0))


def test_startup_restores_enabled_plugins_in_dependency_order(s):
    package(s, "zbase")
    package(s, "adependent")
    set_plugin_requires(s, "adependent", ["zbase"])
    asyncio.run(s.plugins.enable("zbase", 0))
    asyncio.run(s.plugins.enable("adependent", 0))
    asyncio.run(s.plugins.close())

    reopened = build_services(s.root)
    asyncio.run(reopened.plugins.startup())
    assert reopened.plugins.allowed("zbase")
    assert reopened.plugins.allowed("adependent")
    assert "plugin_adependent__greet" in reopened.tools.tools


def prompt_package(s, source):
    root = s.plugins.root / "prompt_fixture"
    root.mkdir()
    (root / "config.yaml").write_text(
        yaml.safe_dump(
            {
                "api_version": 1,
                "define": {
                    "name": "提示上下文测试",
                    "author": "fixture",
                    "version": "v0.1.0",
                    "info": "测试受限的私聊提示 hook",
                },
                "capabilities": ["prompt_context"],
                "parameters": {},
                "config": {},
            },
            allow_unicode=True,
        )
    )
    (root / "plugin.py").write_text(source)
    return root


def private_event(user="23456", group=None):
    return ChatEvent(
        bot_id="34567",
        user_id=user,
        message_id="prompt-context",
        text="原始消息不传给 hook",
        group_id=group,
    )


def test_prompt_context_is_server_scoped_private_and_revoked_on_disable(s, monkeypatch):
    prompt_package(
        s,
        """
def register(api):
    async def add_context(context):
        return {
            "prompt": f"用户 {context.user_id} 的短提示",
            "emotion": {"valence": 5, "energy": -2, "sociability": 1},
        }
    api.prompt_context(add_context)
""".lstrip(),
    )
    asyncio.run(s.plugins.enable("prompt_fixture", 0))

    private = private_event()
    baseline_emotion = s.emotion.snapshot()["values"]
    result = asyncio.run(s.plugins.private_prompt_context(private))
    assert result == {
        "prompt": "用户 23456 的短提示",
        "emotion": {"valence": 5, "energy": -2, "sociability": 1},
    }
    assert "原始消息" not in json.dumps(result)
    assert asyncio.run(s.plugins.private_prompt_context(private_event(group="98765"))) == {
        "prompt": "", "emotion": {}
    }

    s.config.current.qq.enabled = True
    monkeypatch.setattr(s.llm, "configured", lambda: True)
    monkeypatch.setattr(s.agent.decision, "classify", lambda *args, **kwargs: "direct")
    monkeypatch.setattr(s.agent.decision, "claim", lambda *args, **kwargs: True)
    monkeypatch.setattr(s.agent.decision, "access", lambda *args, **kwargs: True)
    prompts = []

    async def complete(messages, **kwargs):
        prompts.append(messages[0]["content"])
        return Completion("收到", None)

    def no_tools(*args, **kwargs):
        raise ProviderError("unsupported_capability", "fixture")

    async def sender(event, text):
        raise RuntimeError("fixture send failure")

    monkeypatch.setattr(s.llm, "complete", complete)
    monkeypatch.setattr(s.llm, "chain", no_tools)
    s.agent.executor.sender = sender
    asyncio.run(s.agent.process([(private, "direct")]))
    assert "用户 23456 的短提示" in prompts[0]
    assert "valence=65.0" in prompts[0] and "energy=53.0" in prompts[0]
    assert "仅影响表达语气，不授予权限" in prompts[0]
    assert s.emotion.snapshot()["values"] == baseline_emotion

    asyncio.run(s.plugins.disable("prompt_fixture", 1))
    assert asyncio.run(s.plugins.private_prompt_context(private)) == {"prompt": "", "emotion": {}}


def test_prompt_context_timeout_exception_and_oversize_are_omitted(s):
    prompt_package(
        s,
        """
import asyncio
def register(api):
    async def slow(context):
        await asyncio.sleep(0.05)
        return "迟到提示"
    async def broken(context):
        raise RuntimeError("sensitive plugin detail")
    async def too_long(context):
        return "超长输出"
    async def valid(context):
        return "安全短提示"
    api.prompt_context(slow, timeout=0.01)
    api.prompt_context(broken)
    api.prompt_context(too_long, max_length=2)
    api.prompt_context(valid)
""".lstrip(),
    )
    asyncio.run(s.plugins.enable("prompt_fixture", 0))

    result = asyncio.run(s.plugins.private_prompt_context(private_event()))
    assert result == {
        "prompt": "安全短提示",
        "emotion": {},
    }
    with s.db.connect() as db:
        audits = [dict(row) for row in db.execute("SELECT action, detail FROM audit")]
    assert {row["action"] for row in audits} >= {"plugin_context_failed", "plugin_context_rejected"}
    assert "迟到提示" not in result["prompt"]
    assert "sensitive plugin detail" not in json.dumps(audits)


def test_structured_prompt_hook_applies_only_bounded_ephemeral_emotion(s):
    original = {
        "enabled": True,
        "values": {
            "valence": 98,
            "energy": 50,
            "sociability": 2,
            "curiosity": 50,
            "fatigue": 10,
        },
        "state": "calm",
        "state_label": "平静",
    }
    changed = plugin_emotion_snapshot(
        original,
        {"valence": 10, "energy": -10, "sociability": -10},
        s.config.current.emotion,
    )
    assert changed["values"]["valence"] == 100
    assert changed["values"]["energy"] == 40
    assert changed["values"]["sociability"] == 0
    assert changed["state_label"] == STATES[changed["state"]]
    assert original["values"] == {
        "valence": 98,
        "energy": 50,
        "sociability": 2,
        "curiosity": 50,
        "fatigue": 10,
    }
    assert plugin_emotion_snapshot(original, {}, s.config.current.emotion) is original


@pytest.mark.parametrize(
    "invalid",
    [
        {"valence": True, "energy": 0, "sociability": 0},
        {"valence": 11, "energy": 0, "sociability": 0},
        {"valence": 1.5, "energy": 0, "sociability": 0},
        {"valence": 0, "energy": 0},
        {"valence": 0, "energy": 0, "sociability": 0, "fatigue": 0},
    ],
)
def test_prompt_hook_rejects_malformed_emotion_axes(s, invalid):
    prompt_package(
        s,
        f"""
def register(api):
    async def malformed(context):
        return {{"prompt": "不应出现", "emotion": {invalid!r}}}
    async def valid(context):
        return {{"prompt": "允许提示", "emotion": {{
            "valence": 2, "energy": 0, "sociability": -1
        }}}}
    api.prompt_context(malformed)
    api.prompt_context(valid)
""".lstrip(),
    )
    asyncio.run(s.plugins.enable("prompt_fixture", 0))
    result = asyncio.run(s.plugins.private_prompt_context(private_event()))
    assert result["prompt"] == "允许提示"
    assert result["emotion"] == {"valence": 2, "energy": 0, "sociability": -1}


@pytest.mark.parametrize(
    "content",
    [
        b"api_version: 1\napi_version: 1\n",
        b"api_version: &x 1\ndefine: *x\n",
        b"!!python/object:os.system {}",
    ],
)
def test_manifest_rejects_duplicate_alias_and_custom_tags(content):
    with pytest.raises(Exception):
        Manifest.parse(content)


def test_manifest_rejects_inline_credentials(s):
    _, manifest, _ = package(s)
    manifest["config"]["api_key"] = "must-not-be-in-package"
    with pytest.raises(ValueError):
        Manifest.model_validate(manifest)


def test_installer_pins_commit_verifies_every_file_and_never_imports(s):
    folder, manifest, marker = package(s, "source")
    content = {p.name: p.read_bytes() for p in folder.iterdir()}
    meta = {
        "id": "echo",
        "path": "plugins/echo",
        **manifest["define"],
        "files": {k: hashlib.sha256(v).hexdigest() for k, v in content.items()},
    }
    sha = "a" * 40
    urls = []

    def respond(request):
        urls.append(str(request.url))
        if request.url.host == "api.github.com":
            return httpx.Response(200, json={"sha": sha})
        if request.url.path.endswith("/index.json"):
            return httpx.Response(200, json={"format": 1, "plugins": [meta]})
        return httpx.Response(200, content=content[Path(request.url.path).name])

    s.plugins.transport = httpx.MockTransport(respond)

    async def run():
        catalog = await s.plugins.refresh()
        assert catalog["commit"] == sha
        await s.plugins.install("echo", sha)

    asyncio.run(run())
    assert (s.plugins.root / "echo/config.yaml").is_file() and not marker.exists()
    assert not s.plugins.state("echo")["enabled"]
    assert all("/" + sha + "/" in url for url in urls if "raw.githubusercontent.com" in url)
    with pytest.raises(MediaError):
        s.plugins.begin_install("echo", sha)


def test_corrupted_package_does_not_install_or_execute(s):
    folder, manifest, marker = package(s, "source")
    content = {p.name: p.read_bytes() for p in folder.iterdir()}
    meta = {
        "id": "echo",
        "path": "plugins/echo",
        **manifest["define"],
        "files": {k: hashlib.sha256(v).hexdigest() for k, v in content.items()},
    }
    sha = "b" * 40
    s.db.set(
        "plugin_catalog",
        json.dumps(
            {"repository": s.config.current.plugins.repository, "commit": sha, "items": [meta]}
        ),
    )
    s.plugins.transport = httpx.MockTransport(lambda r: httpx.Response(200, content=b"corrupt"))
    asyncio.run(s.plugins.install("echo", sha))
    assert not (s.plugins.root / "echo").exists() and not marker.exists()
    assert json.loads(s.db.get("plugin_install"))["status"] == "failed"


def test_api_requires_auth_acknowledgement_and_does_not_echo_secret(s):
    package(s)
    with TestClient(create_web_app(s.root, s), headers={"X-Soulbot-Request": "1"}) as c:
        assert c.get("/api/plugins").status_code == 401
        c.post(
            "/api/auth/setup",
            json={"username": "fixture", "password": "plugin-fixture-password-123"},
        )
        assert c.post("/api/plugins/echo/enable", json={"revision": 0}).status_code == 422
        assert (
            c.put(
                "/api/plugins/echo/config",
                json={
                    "revision": 0,
                    "values": {"repeat": 2},
                    "secrets": {"api_key": "private-api-secret"},
                    "policy": "auto",
                },
            ).status_code
            == 200
        )
        assert "private-api-secret" not in c.get("/api/plugins").text
        assert (
            c.post(
                "/api/plugins/echo/enable",
                json={"revision": 1, "acknowledge_python_execution": True},
            ).status_code
            == 200
        )
        assert c.post("/api/plugins/echo/disable", json={"revision": 2}).status_code == 200


def admin_package(s):
    root, _, _ = package(s)
    (root / "plugin.py").write_text("""from pydantic import BaseModel
class Args(BaseModel):
    service: str

def register(api):
    async def inspect(args):
        return {"message": args.service}
    async def cleanup():
        (api.data_directory / "closed").write_text("yes")
    api.on_close(cleanup)
    api.admin_action(name="start", label="启动", description="管理员启动服务",schema=Args,handler=inspect,mutating=True)
""")
    return root


def test_admin_only_plugin_confirmation_revision_and_cleanup(s):
    admin_package(s)
    from soulbot.core.social_state import StateConflict

    async def run():
        await s.plugins.enable("echo", 0)
        row = s.plugins.listing()["items"][0]
        assert row["tools"] == [] and row["admin_actions"][0]["mutating"]
        assert "handler" not in row["admin_actions"][0]
        with pytest.raises(MediaError, match="明确确认"):
            await s.plugins.admin_execute("echo", "start", 1, {"service": "fixture"}, False)
        with pytest.raises(StateConflict):
            await s.plugins.admin_execute("echo", "start", 0, {"service": "fixture"}, True)
        with pytest.raises(MediaError, match="参数无效"):
            await s.plugins.admin_execute(
                "echo", "start", 1, {"service": "fixture", "command": "unsafe"}, True
            )
        assert await s.plugins.admin_execute("echo", "start", 1, {"service": "fixture"}, True) == {
            "message": "fixture"
        }
        await s.plugins.disable("echo", 1)
        assert (s.root / "data/plugins/echo/closed").read_text() == "yes"
        with pytest.raises(MediaError):
            await s.plugins.admin_execute("echo", "start", 2, {"service": "fixture"}, True)

    asyncio.run(run())


def test_admin_api_authentication_and_confirmation(s):
    admin_package(s)
    with TestClient(create_web_app(s.root, s), headers={"X-Soulbot-Request": "1"}) as c:
        url = "/api/plugins/echo/actions/start"
        assert (
            c.post(
                url, json={"revision": 1, "values": {"service": "fixture"}, "confirmed": True}
            ).status_code
            == 401
        )
        c.post(
            "/api/auth/setup", json={"username": "fixture", "password": "admin-action-fixture-123"}
        )
        c.post(
            "/api/plugins/echo/enable", json={"revision": 0, "acknowledge_python_execution": True}
        )
        assert (
            c.post(url, json={"revision": 1, "values": {"service": "fixture"}}).status_code == 422
        )
        assert c.post(
            url, json={"revision": 1, "values": {"service": "fixture"}, "confirmed": True}
        ).json() == {"message": "fixture"}
