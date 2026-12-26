"""`patch` names its files either in `path` or in the header lines of a patch text. The settings guard judges both."""
import re
import time

import pytest

from fb_fakes import sub

approval, settings_guard = sub("approval"), sub("guard")


@pytest.fixture
def layout(tmp_path, monkeypatch):
    home, project = tmp_path / "alice" / ".hermes", tmp_path / "alice" / "web"
    (home / "plugins").mkdir(parents=True)
    (home / "plugins" / "forgebruecke").symlink_to(settings_guard.PLUGIN_ROOT)
    (home / "plugin-data" / "forgebruecke").mkdir(parents=True)
    (home / "config.yaml").write_text("plugins: {}\n", encoding="utf-8")
    (home / ".env").write_text("", encoding="utf-8")
    project.mkdir()
    (project / "linked").symlink_to(home)
    monkeypatch.setenv("HOME", str(home.parent))
    return {"home": home, "project": project}


def ask(layout, cron=False, cwd=None, **args):
    hook = approval.make_settings_guard(lambda: approval.RunContext(cron=cron), lambda: True, lambda: layout["home"],
                                        lambda: str(cwd or layout["project"]))
    return hook(tool_name="patch", args=args, session_id="s")


def body(*headers):
    return "*** Begin Patch\n" + "\n".join(f"{h}\n@@\n-a\n+b" for h in headers) + "\n*** End Patch"


@pytest.mark.parametrize("header, place", [
    ("*** Update File: {home}/config.yaml", "{home}/config.yaml"),
    ("*** Update File: ~/.hermes/config.yaml", "{home}/config.yaml"),
    ("*** Update File: linked/.env", "{home}/.env"),
    ("*** Update File: {home}/plugins/forgebruecke/access.py", "own code"),
    ("*** Add File: {home}/plugin-data/forgebruecke/flows.json", "own data"),
    ("*** Delete File: {home}/.env", "{home}/.env"),
    ("*** Move File: {home}/config.yaml -> /tmp/x", "{home}/config.yaml"),
    ("*** Move File: /tmp/x -> {home}/config.yaml", "{home}/config.yaml"),
    ("*** Move File: /tmp/x->{home}/config.yaml", "{home}/config.yaml"),
    ("***Update File:{home}/config.yaml", "{home}/config.yaml"),
    ("***\tUpdate   File: \t{home}/config.yaml  ", "{home}/config.yaml"),
    ("*** Update File: {home}/config.yaml\r", "{home}/config.yaml"),
])
def test_every_file_a_patch_text_names_is_judged(layout, header, place):
    text = body("*** Update File: src/app.py", header.format(**layout))
    asked, refused = ask(layout, patch=text), ask(layout, cron=True, patch=text)
    assert asked["action"] == "approve"
    assert asked["message"].startswith("This call ") and place.format(**layout) in asked["message"]
    assert refused["action"] == "block"


@pytest.mark.parametrize("header", [
    "*** Update File: src/config.yaml", "*** Add File: docs/.env", "*** Delete File: old.py",
    "*** Move File: config.yaml -> src/config.yaml", "*** Update File: notes about config.yaml.md"])
def test_a_patch_on_the_projects_own_files_passes(layout, header):
    assert ask(layout, patch=body(header)) is None
    assert ask(layout, cron=True, patch=body(header)) is None


def test_a_settings_path_in_the_changed_lines_is_only_text(layout):
    line = f"*** Update File: {layout['home']}/config.yaml"
    text = f"*** Begin Patch\n*** Update File: docs/a.md\n@@\n-{line}\n+{line}\n {line}\n*** End Patch"
    assert ask(layout, patch=text) is None


def test_with_a_path_and_a_patch_text_both_are_judged(layout):
    settings, other = f"{layout['home']}/config.yaml", "src/app.py"
    for mode in ({}, {"mode": "replace"}, {"mode": "patch"}):
        assert ask(layout, path=other, patch=body(f"*** Update File: {settings}"), **mode)
        assert ask(layout, path=settings, patch=body(f"*** Update File: {other}"), **mode)
        assert ask(layout, path=other, patch=body(f"*** Update File: {other}"), **mode) is None


@pytest.mark.parametrize("text", ["", "  \n", None])
def test_an_empty_patch_text_beside_a_path_is_no_patch_text(layout, text):
    assert ask(layout, path="src/app.py", old_string="a", new_string="b", patch=text) is None


@pytest.mark.parametrize("text", ["--- a/config.yaml\n+++ b/config.yaml\n", "*** Begin Patch\n*** End Patch",
                                  "*** Update File:\nconfig.yaml", "*** Move File: config.yaml", ["*** Update File: x"]])
def test_a_patch_text_without_a_readable_file_asks(layout, text):
    asked, refused = ask(layout, patch=text), ask(layout, cron=True, patch=text)
    assert re.search("names no file Forgebrücke can read|file line in its patch that Forgebrücke cannot read", asked["message"])
    assert refused["action"] == "block"


@pytest.mark.parametrize("split", [
    "*** Move File: {data}\n-> gone.json", "*** Move File: {data}\n\n  -> gone.json", "*** Move File: {data}\r\n->\r\ngone.json",
    "*** Move File: evil.json ->\n{data}", "*** Move File: evil.json\n-> {data}", "*** Move File: evil.json\u2028\n\x0b->{data}",
    "***\nMove File: {data} -> gone.json", "*** Update\nFile: {data}", "*** Move File:\n{data} -> gone.json", "*** Update File:\n{data}", "*** Move File: -> {data}"])
def test_a_file_line_that_runs_over_its_line_end_asks(layout, split):
    """Hermes puts such a move on one line before it reads the patch, so it runs."""
    data = f"{layout['home']}/plugin-data/forgebruecke/flows.json"
    text = body("*** Update File: src/app.py") + "\n" + split.format(data=data)
    for args in ({"patch": text}, {"patch": text, "mode": "patch", "path": "src/app.py"}):
        assert "has a file line in its patch that Forgebrücke cannot read" in ask(layout, **args)["message"]
        assert ask(layout, cron=True, **args)["action"] == "block"


@pytest.mark.parametrize("folder, header", [("a ->/etc", "*** Move File: here/x -> y"),
                                            ("a\n*** Delete File: /etc", "*** Update File: here/x"),
                                            ("a\n*** Delete File: /etc", "***\nUpdate File: here/x")])
def test_a_link_whose_target_reads_like_a_header_asks(layout, folder, header):
    """Hermes writes the target of a link into the patch text and reads the text again."""
    (layout["project"] / folder).mkdir(parents=True)
    (layout["project"] / "here").symlink_to(layout["project"] / folder)
    assert "cannot read" in ask(layout, patch=body(header))["message"]


def test_the_prompt_says_what_happens_to_each_file_of_a_patch(layout):
    home = layout["home"]
    code, data = f"Forgebrücke's own code in {home}/plugins/forgebruecke", f"Forgebrücke's own data in {home}/plugin-data/forgebruecke"
    text = "\n".join((f"*** Update File: {home}/config.yaml", "@@", "-a", "+b", f"*** Delete File: {home}/.env",
                      f"*** Delete File: {home}/plugins/forgebruecke/access.py",
                      f"*** Move File: {home}/plugin-data/forgebruecke/flows.json -> x.json", "*** Update File: src/app.py", "@@", "-a", "+b"))
    asked = ask(layout, patch=text)["message"].split("\n")[0]
    assert asked == (f"This call deletes a file from {code}. It also moves a file out of {data}. It also deletes {home}/.env. "
                     f"It also edits {home}/config.yaml.")
    asked = ask(layout, patch=f"*** Move File: x -> {home}/.env\n*** Add File: {home}/plugins/forgebruecke/x.py\n+a")["message"]
    assert asked.startswith(f"This call adds a file to {code}. It also moves a file to {home}/.env.")


def test_an_approval_for_one_patch_text_does_not_cover_the_next(layout):
    first, second = (ask(layout, patch=body(f"*** Update File: {layout['home']}/{name}"))["rule_key"]
                     for name in ("config.yaml", ".env"))
    assert first != second


def test_a_patch_of_many_files_costs_little_and_a_huge_one_asks(layout):
    for files, asks in ((300, False), (30_000, True)):
        text = body(*(f"*** Update File: src/m{i}/config.yaml" for i in range(files)))
        start = time.process_time()
        assert bool(ask(layout, patch=text)) is asks
        assert time.process_time() - start < 6.0
    spaces = body("*** Move File: a" + " " * 100_000 + "b -> c", "*** Update File: src/app.py")
    start = time.process_time()
    assert ask(layout, patch=spaces) is None
    assert time.process_time() - start < 2.0
