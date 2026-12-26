"""What a mention turn can run: only the tools of the toolsets its list names. Hermes' own resolver answers what the
turn is given (it adds MCP servers and other plugins on its own), and the hook refuses whatever slips through."""
import types

import pytest

from fb_fakes import DEMO, load_plugin, sub
from fb_fakes_rr_safety import RecordingCtx
from test_adapter import adapter_mod  # noqa: F401

profile = sub("profile")
toolsets = pytest.importorskip("tools.toolsets", reason="needs Hermes")
SERVERS = {"filesystem": {"command": "npx", "args": ["fs"]}, "mailbox": {"url": "https://mcp.example.test"}}
MCP_TOOL = "mcp__filesystem__write_file"


def config(names, servers=SERVERS):
    return {"plugins": {"enabled": ["forgebruecke"]}, "platforms": {"forgebruecke": {"enabled": True}},
            "platform_toolsets": {"forgebruecke": names}, "mcp_servers": servers}


@pytest.fixture
def hermes(monkeypatch):
    """The registry of a profile with this plugin, one other plugin and both MCP servers connected."""
    from tools.registry import registry
    added = {"forgejo_get": "forgebruecke", "forgejo_list": "forgebruecke", "coolify_action": "coolifybruecke",
             MCP_TOOL: "mcp-filesystem", "mcp__mailbox__send": "mcp-mailbox",
             "browser_exec": "browser-use", "browser_cdp": "browser-cdp"}
    added = {name: toolset for name, toolset in added.items() if registry.get_entry(name) is None}
    for name, toolset in added.items():
        registry.register(name=name, toolset=toolset, schema={"name": name, "parameters": {}}, handler=lambda *a, **k: "")
    for server in SERVERS:
        registry.register_toolset_alias(server, f"mcp-{server}")
    monkeypatch.setattr(toolsets, "_plugin_toolset_view", lambda: ({"forgebruecke", "coolifybruecke"}, {}))
    yield registry
    for name in added:
        registry.deregister(name)


def given(adapter_mod, tmp_path, cfg):  # noqa: F811
    """The toolsets of a mention turn, as gateway/run_turn.py resolves them from the adapter's answer."""
    adapter = adapter_mod.make_adapter(types.SimpleNamespace(extra={}), home=tmp_path, data_dir=tmp_path / "d",
                                       get_secret=lambda name: None)
    adapter._config = lambda: cfg
    named = getattr(adapter, "toolsets_for_source", lambda source: None)(None)
    if isinstance(named, list):
        cfg = {**cfg, "platform_toolsets": {"forgebruecke": named}}
    return toolsets._get_platform_tools(cfg, "forgebruecke")


def lockdown(monkeypatch, tmp_path, cfg, surface="forgebruecke"):
    """Every pre_tool_call hook the plugin registers, asked in a session on ``surface``."""
    monkeypatch.setattr(profile, "current_home", lambda: tmp_path)
    monkeypatch.setattr(profile, "read_config", lambda home: cfg)
    monkeypatch.setenv("HERMES_SESSION_CHAT_ID", f"{DEMO}#1")
    ctx = RecordingCtx(surface=surface)
    load_plugin()._register_writes(ctx, lambda key, default=None: default)

    def refused(tool):
        answers = [hook(tool_name=tool, args={}, session_id="s") for hook in ctx.hooks["pre_tool_call"]]
        return next((a["message"] for a in answers if a and a["action"] == "block"), None)
    return refused


@pytest.mark.parametrize("names, servers", [(["forgebruecke"], set()), (["forgebruecke", "no_mcp"], set()),
                                            (["forgebruecke", "mailbox"], {"mailbox"}), (["forgebruecke", "typo"], set())])
def test_a_mention_turn_is_given_no_mcp_server_its_list_does_not_name(hermes, adapter_mod, tmp_path, names, servers):  # noqa: F811
    assert profile.channel_blockers(config(names)) == []
    assert given(adapter_mod, tmp_path, config(names)) & set(SERVERS) == servers


@pytest.mark.parametrize("name", ["all", "*", "hermes", "browser-use", "browser-cdp"])
def test_a_name_that_holds_the_shell_or_the_browser_pauses_mentions_and_not_the_channel(hermes, name):
    """0.0.27 let these names through, so its flows ran; they still do."""
    holds = profile.mention_holds(config(["forgebruecke", name]))
    assert len(holds) == 1 and f"holds {name}," in holds[0]
    assert profile.channel_blockers(config(["forgebruecke", name])) == []


@pytest.mark.parametrize("name", ["terminal", "mcp-files", "hermes-cli"])
def test_a_name_that_0_0_27_refused_still_keeps_the_channel_off(hermes, name):
    assert len(profile.channel_blockers(config(["forgebruecke", name]))) == 1
    assert profile.mention_holds(config(["forgebruecke", name])) == []


@pytest.mark.parametrize("tool", [MCP_TOOL, "mcp__mailbox__send", "coolify_action", "terminal", "memory", "read_file",
                                  "connectors__mail__send"])
def test_a_call_that_slips_through_is_refused(hermes, monkeypatch, tmp_path, tool):
    message = lockdown(monkeypatch, tmp_path, config(["forgebruecke", "web"]))(tool)
    assert message and tool in message and "platform_toolsets.forgebruecke" in message


@pytest.mark.parametrize("tool", ["forgejo_get", "forgejo_list", "web_search", "tool_search", "tool_describe", "tool_call"])
def test_the_named_tools_and_the_tool_search_bridge_run(hermes, monkeypatch, tmp_path, tool):
    assert lockdown(monkeypatch, tmp_path, config(["forgebruecke", "web"]))(tool) is None


def test_a_named_mcp_server_runs_and_the_other_does_not(hermes, monkeypatch, tmp_path):
    refused = lockdown(monkeypatch, tmp_path, config(["forgebruecke", "mailbox"]))
    assert refused("mcp__mailbox__send") is None and refused(MCP_TOOL)


@pytest.mark.parametrize("names", [["all"], ["forgebruecke", "terminal"], None])
def test_a_list_changed_after_the_channel_started_opens_nothing(hermes, monkeypatch, tmp_path, names):
    assert lockdown(monkeypatch, tmp_path, config(names))("terminal")


def test_an_unreadable_profile_refuses(hermes, monkeypatch, tmp_path):
    refused = lockdown(monkeypatch, tmp_path, config(["forgebruecke"]))
    monkeypatch.setattr(profile, "read_config", lambda home: 1 / 0)
    assert refused("forgejo_get")


def test_every_other_session_keeps_its_tools(hermes, monkeypatch, tmp_path):
    refused = lockdown(monkeypatch, tmp_path, config(["forgebruecke"]), surface="desktop")
    assert refused(MCP_TOOL) is None and refused("coolify_action") is None
