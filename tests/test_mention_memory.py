"""A mention turn's prompt holds the profile's memory, and its answer is a comment other people read. Mentions pause
while there is memory to carry, unless the user allows it. Everything else the channel does goes on."""
import json

import pytest

from fb_fakes import sub
from test_adapter import Channel, adapter_mod  # noqa: F401

profile, settings_mod, caps = sub("profile"), sub("settings"), sub("capabilities")
SWITCH = "Let mention answers use my memory"


def config(memory=None, **settings):
    return {"plugins": {"enabled": ["forgebruecke"], "entries": {"forgebruecke": {"settings": settings}}},
            "platforms": {"forgebruecke": {"enabled": True}}, "platform_toolsets": {"forgebruecke": ["forgebruecke"]},
            **({"memory": memory} if memory is not None else {})}


@pytest.fixture
def home(tmp_path):
    (tmp_path / "memories").mkdir()
    return tmp_path


def remember(home, name="MEMORY.md", text="The client pays in March.\n"):
    (home / "memories" / name).write_text(text, encoding="utf-8")


def held(home, cfg):
    assert profile.channel_blockers(cfg, "coding") == []
    holds = profile.mention_holds(cfg, "coding", home)
    assert len(holds) <= 1
    return holds[0] if holds else None


@pytest.mark.parametrize("name", ["MEMORY.md", "USER.md"])
def test_memory_with_content_pauses_mentions_and_the_reason_names_every_way_out(home, name):
    remember(home, name)
    reason = held(home, config())
    assert name in reason and SWITCH in reason and "another profile" in reason
    assert "hermes -p coding config set memory.memory_enabled false" in reason
    assert "hermes -p coding config set memory.user_profile_enabled false" in reason
    assert "restart" not in reason.lower() and "March" not in reason


def test_no_memory_or_empty_files_hold_nothing(home, tmp_path):
    assert held(tmp_path / "none", config()) is None
    remember(home, text=" \n")
    assert held(home, config()) is None


@pytest.mark.parametrize("memory, name, holds", [
    ({"memory_enabled": False}, "MEMORY.md", False), ({"memory_enabled": False}, "USER.md", True),
    ({"user_profile_enabled": "off"}, "USER.md", False), ({"user_profile_enabled": False}, "MEMORY.md", True),
    ("broken", "MEMORY.md", True)])
def test_a_store_hermes_does_not_load_holds_nothing(home, memory, name, holds):
    remember(home, name)
    assert bool(held(home, config(memory))) is holds


def test_a_memory_service_holds_mentions_too(home):
    assert "honcho" in held(home, config({"provider": "honcho"}))
    assert held(home, config({"provider": "builtin"})) is None


@pytest.mark.parametrize("value, holds", [(True, False), ("true", False), (False, True), ("maybe", True)])
def test_only_the_users_own_switch_allows_it(home, value, holds):
    remember(home)
    assert bool(held(home, config(mention_memory=value))) is holds


def test_the_switch_is_off_by_default_and_on_the_settings_page():
    assert settings_mod.load_settings(lambda k, d=None: d).mention_memory is False
    assert "mention_memory" in sub("desk").SWITCHES


def test_the_settings_page_and_the_doctor_say_paused_and_that_flows_go_on(home):
    remember(home)
    channel = {"blockers": [], "holds": profile.mention_holds(config(), "coding", home)}
    row = next(f for f in caps.resolve({"notifications": "bot", "write:agent": "bot"},
                                       settings_mod.load_settings(lambda k, d=None: d), channel=channel)
               if f["id"] == "mentions")
    assert row["status"] == "off" and SWITCH in row["reason"]
    assert row["reason"].startswith("Paused. Flows and review requests go on.")
    assert "answered when the pause ends" in row["reason"]


# --- the running channel ------------------------------------------------------------------------------------


class Rounds:
    """The real poll loop, one entry per round: the mentions handed over so far and the flows ticks so far."""

    def __init__(self, adapter_mod, tmp_path, monkeypatch, cfg):  # noqa: F811
        self.channel = Channel(adapter_mod, tmp_path)
        self.adapter, self.cfg, self.seen, self.sources = self.channel.adapter, cfg, [], []
        self.adapter._config = lambda: self.cfg
        (self.adapter.home / "memories").mkdir(parents=True)
        self.ticks, self.asyncio = 0, adapter_mod.asyncio
        self.monkeypatch = monkeypatch

        async def tick(settings):
            self.ticks += 1
        self.adapter._flows_tick = tick
        deliver = self.adapter.handle_message

        async def handle(event):
            self.sources.append(event.source)
            await deliver(event)
        self.adapter.handle_message = handle

    def run(self, *steps):
        """One round, then a step, and so on; one round after the last step."""
        import asyncio
        todo = list(steps)

        async def sleep(_seconds):
            self.seen.append((list(self.channel.delivered), self.ticks))
            self.channel.now += 60
            if todo:
                todo.pop(0)()
            else:
                self.adapter._alive = False
        self.monkeypatch.setattr(self.asyncio, "sleep", sleep)
        self.adapter._take_lease()
        self.adapter._alive = True
        asyncio.run(self.adapter._loop())
        return self.seen

    def events(self, name):
        lines = self.adapter.events_path.read_text(encoding="utf-8").splitlines()
        return [e for e in map(json.loads, lines) if e["event"] == name]

    def allow(self):
        self.cfg["plugins"]["entries"]["forgebruecke"]["settings"]["mention_memory"] = True

    def erase(self):
        remember(self.adapter.home, text="")


@pytest.fixture
def rounds(adapter_mod, tmp_path, monkeypatch):  # noqa: F811
    return lambda cfg: Rounds(adapter_mod, tmp_path, monkeypatch, cfg)


@pytest.mark.parametrize("way_out", ["allow", "erase"])
def test_flows_tick_while_memory_pauses_mentions_and_the_waiting_ones_are_answered_after(rounds, way_out):
    r = rounds(config())
    remember(r.adapter.home)
    seen = r.run(lambda: None, getattr(r, way_out))
    assert seen == [([], 1), ([], 2), (["900", "901"], 3)]
    paused, = r.events("mentions_paused")
    assert SWITCH in paused["reason"] and len(r.events("mentions_resumed")) == 1
    assert r.events("dormant") == []


@pytest.mark.parametrize("names", [["all"], ["*"], ["hermes"]])
def test_a_list_that_0_0_27_let_through_pauses_only_mentions(rounds, names):
    cfg = config()
    cfg["platform_toolsets"]["forgebruecke"] = names
    r = rounds(cfg)
    assert profile.channel_blockers(cfg) == []
    assert r.run() == [([], 1)]
    assert f"holds {names[0]}," in r.events("mentions_paused")[0]["reason"]


def test_a_list_that_gets_the_shell_while_the_channel_runs_pauses_only_mentions(rounds):
    r = rounds(config())
    assert r.run(lambda: r.cfg["platform_toolsets"].update(forgebruecke=["terminal"])) == [
        (["900", "901"], 1), (["900", "901"], 2)]
    assert "holds terminal," in r.events("mentions_paused")[0]["reason"]


def test_flows_tick_when_the_profile_cannot_be_checked(rounds, monkeypatch):
    r = rounds(config())
    monkeypatch.setattr(profile, "mention_holds", lambda *a: 1 / 0)
    assert r.run() == [([], 1)] and "ZeroDivisionError" in r.events("mentions_paused")[0]["reason"]


def test_mentions_are_answered_after_hermes_loaded_the_plugin_again(rounds, monkeypatch):
    """A running gateway loads the plugin's modules again when another plugin is enabled, under the running channel. The
    account here is no admin of the repo, so the poll relies on catching a 403 of Forgejo."""
    import importlib
    import sys
    r = rounds(config())
    remember(r.adapter.home)
    package = r.adapter.__class__.__module__.removesuffix(".channel.adapter")

    def load_again_and_allow():
        for name in [n for n in sys.modules if n.startswith(package + ".")]:
            monkeypatch.delitem(sys.modules, name)
        monkeypatch.setattr(importlib.import_module(package + ".client"), "default_transport", r.channel.transport)
        r.allow()
    assert r.run(load_again_and_allow) == [([], 1), (["900", "901"], 2)]
    assert r.events("poll_error") == []


def test_a_disabled_plugin_still_stops_everything(rounds):
    r = rounds(config())
    r.cfg["plugins"]["enabled"] = []
    assert r.run() == [([], 0)] and r.events("dormant")


def test_the_channel_connects_with_memory(adapter_mod, tmp_path, monkeypatch):  # noqa: F811
    import asyncio
    channel = Channel(adapter_mod, tmp_path)
    monkeypatch.setattr(sub("client"), "default_transport", channel.transport)
    channel.adapter._config = lambda: config()
    (channel.adapter.home / "memories").mkdir(parents=True)
    remember(channel.adapter.home)

    async def go():
        ok = await channel.adapter.connect()
        await channel.adapter.disconnect()
        return ok
    assert asyncio.run(go()) is True


# --- a thread whose stored prompt holds erased memory -------------------------------------------------------


def session(rounds_):
    return {source["thread_id"] for source in rounds_.sources}


def later(r, cid, at):
    from fb_fakes import DEMO
    from test_adapter import comment
    r.channel.forge.data[DEMO]["comments"][1].append(comment(cid, "@forgebruecke-bot more", at))
    r.channel.forge.notifications[0]["updated_at"] = at


def test_a_thread_starts_fresh_after_its_memory_is_gone_and_only_then(rounds):
    r = rounds(config(mention_memory=True))
    remember(r.adapter.home)
    r.run()
    with_memory = session(r)
    assert len(with_memory) == 1 and None not in with_memory

    r.sources.clear()
    later(r, 902, "2026-11-08T14:10:00Z")
    r.channel.now += 4000
    r.run()
    assert session(r) == with_memory  # the memory is still there: the thread goes on

    r.erase()
    r.sources.clear()
    later(r, 903, "2026-11-08T15:30:00Z")
    r.channel.now += 4000
    r.run()
    fresh = session(r)
    assert len(fresh) == 1 and not fresh & with_memory

    r.sources.clear()
    later(r, 904, "2026-11-08T16:50:00Z")
    r.channel.now += 4000
    r.run()
    assert session(r) == fresh


def test_a_ledger_of_an_older_version_starts_its_threads_fresh_once(rounds):
    """0.0.27 took memory along and noted nothing, so its stored prompts are not used again."""
    r = rounds(config())
    assert "session" not in json.loads(r.adapter.ledger_path.read_text()) or not json.loads(
        r.adapter.ledger_path.read_text())["session"]
    r.run()
    first = session(r)
    assert len(first) == 1 and None not in first
    assert json.loads(r.adapter.ledger_path.read_text())["session"] in first


def test_memory_that_came_and_went_while_paused_starts_threads_fresh(rounds):
    """It can have come during a turn, before the round that paused mentions."""
    r = rounds(config())
    r.run()
    before = session(r)
    r.sources.clear()
    later(r, 902, "2026-11-08T14:10:00Z")
    r.channel.now += 4000
    remember(r.adapter.home)
    r.run(r.erase)
    assert session(r) and not session(r) & before
