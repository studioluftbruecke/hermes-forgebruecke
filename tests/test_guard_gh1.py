"""Regression tests for settings guard false positives and transparent approval prompts (GitHub issue #1)."""
from pathlib import Path

import pytest

from fb_fakes import sub

approval = sub("approval")


@pytest.fixture
def user_layout(tmp_path, monkeypatch):
    """A standard user install where HERMES_HOME sits at ~/.hermes and projects live beside it under ~."""
    user_home = tmp_path / "home" / "alice"
    hermes_home = user_home / ".hermes"
    project = user_home / "projects" / "webapp"
    api = project / "api"
    for folder in (hermes_home / "plugins", hermes_home / "plugin-data" / "forgebruecke", api):
        folder.mkdir(parents=True, exist_ok=True)
    (hermes_home / "config.yaml").write_text("plugins:\n  enabled: [forgebruecke]\n", encoding="utf-8")
    (hermes_home / ".env").write_text("FORGEBRUECKE_BOT_ACCOUNT_TOKEN=real\n", encoding="utf-8")
    (project / "config.yaml").write_text("app: 1\n", encoding="utf-8")
    (project / ".env").write_text("APP_ENV=dev\n", encoding="utf-8")
    (api / "config.yaml").write_text("port: 8080\n", encoding="utf-8")
    monkeypatch.setenv("HOME", str(user_home))
    return {"user_home": user_home, "home": hermes_home, "project": project, "api": api}


def _guard(home: Path, cwd: Path | None = None, *, cron: bool = False):
    run = (lambda: approval.RunContext(cron=True)) if cron else approval.RunContext
    return approval.make_settings_guard(
        run, lambda: True, lambda: home,
        session_cwd=(lambda: str(cwd)) if cwd is not None else None,
    )


@pytest.mark.parametrize("command", [
    "git branch --show-current && cat config.yaml",
    "git branch -a && ls -la .env",
    "git remote -v && cat config.yaml",
    "git tag -l && cat .env",
    "git rev-list --count HEAD && grep foo config.yaml",
    "[[ -f .env ]] && echo present",
    "wc -l < config.yaml",
    "grep -n APP < .env",
    "cat config.yaml &>/dev/null",
    "# inspect project config\ncat config.yaml",
    "cat config.yaml # inspect",
    "find . -name '*.yaml' | xargs grep -n port",
    "ls .env | xargs wc -l",
    "realpath config.yaml",
    "readlink -f .env",
    "sha256sum config.yaml",
    "egrep -n port config.yaml",
    "fgrep -n APP .env",
    "printenv && cat config.yaml",
    "hermes status && cat config.yaml",
    "hermes doctor && ls .env",
    "hermes plugins status && cat config.yaml",
    "hermes plugins doctor && ls .env",
    "hermes config check && cat config.yaml",
    "hermes pm list && cat config.yaml",
    "hermes --version && ls .env",
])
def test_read_only_commands_never_trigger_the_guard(user_layout, command):
    hook = _guard(user_layout["home"])
    assert hook(tool_name="terminal", args={"command": command}, session_id="s") is None


@pytest.mark.parametrize("command", [
    "python3 script.py --dir ~/projects/webapp",
    "echo $HOME && python3 app.py",
    "ls -la ~ && python3 app.py",
    "du -sh ~/* > /tmp/sizes.txt",
    "cd {project} && echo $HOME && python3 app.py",
    "cd {api}\npython3 app.py --config config.yaml",
    "cd api && cp .env.example .env || true",
])
def test_unrelated_project_commands_referencing_home_or_cd_pass(user_layout, command):
    cmd = command.format(**user_layout)
    hook = _guard(user_layout["home"], user_layout["project"])
    assert hook(tool_name="terminal", args={"command": cmd, "workdir": str(user_layout["project"])},
                session_id="s") is None
    assert hook(tool_name="terminal", args={"command": cmd}, session_id="s2") is None


def test_execute_code_reading_user_home_passes(user_layout):
    hook = _guard(user_layout["home"], user_layout["project"])
    assert hook(tool_name="execute_code", args={"code": "import os; print(os.path.expanduser('~/projects/webapp'))"},
                session_id="s") is None


def test_subshell_cd_does_not_blind_session_folder_tracking(user_layout):
    hook = _guard(user_layout["home"], user_layout["project"])
    assert hook(tool_name="terminal", args={"command": "(cd /tmp && ls)"}, session_id="s") is None
    assert hook(tool_name="write_file", args={"path": "config.yaml", "content": "app: 2\n"}, session_id="s") is None


def test_session_folder_stays_unknown_after_source_and_cd(user_layout):
    hook = _guard(user_layout["home"], user_layout["project"])
    hook(tool_name="terminal", args={"command": "source /dev/null"}, session_id="s")
    assert hook(tool_name="write_file", args={"path": "config.yaml", "content": "x"},
                session_id="s")["action"] == "approve"
    # Once a script/function could have shadowed `cd` or mutated CDPATH, stay fail-closed.
    hook(tool_name="terminal", args={"command": f"cd {user_layout['project']}"}, session_id="s")
    assert hook(tool_name="write_file", args={"path": "config.yaml", "content": "app: 2\n"},
                session_id="s")["action"] == "approve"


def test_nested_relative_project_file_passes_with_known_cwd_and_asks_when_unknown(user_layout):
    known = _guard(user_layout["home"], user_layout["project"])
    assert known(tool_name="write_file", args={"path": "docker/.env", "content": "A=1\n"}, session_id="s") is None
    assert known(tool_name="patch", args={"path": "apps/web/config.yaml", "old_string": "a", "new_string": "b"},
                 session_id="s") is None
    # When session cwd is unknown, relative paths naming a settings file fail closed (could traverse a symlink).
    unknown = _guard(user_layout["home"])
    assert unknown(tool_name="write_file", args={"path": "docker/.env", "content": "A=1\n"},
                   session_id="s")["action"] == "approve"
    assert unknown(tool_name="write_file", args={"path": ".hermes/config.yaml", "content": "x"},
                   session_id="s")["action"] == "approve"


@pytest.mark.parametrize("command", [
    "rm -rf ~",
    "tar xzf /tmp/evil.tgz -C ~",
    "mv ~ /tmp/gone",
    "echo {home}/config.yaml | xargs rm -f",
    "echo -i | xargs sed s/a/b/ {home}/config.yaml",
    "hermes config set approvals.mode off # --help",
    "cat <> {home}/config.yaml",
])
def test_security_invariants_still_ask_and_block_unattended(user_layout, command):
    cmd = command.format(**user_layout)
    assert _guard(user_layout["home"], user_layout["project"])(
        tool_name="terminal", args={"command": cmd}, session_id="s")["action"] == "approve"
    assert _guard(user_layout["home"], user_layout["project"], cron=True)(
        tool_name="terminal", args={"command": cmd}, session_id="s")["action"] == "block"


@pytest.mark.parametrize("command, said", [
    ("sed -i s/a/b/ {home}/config.yaml", "runs sed on {home}/config.yaml"),
    ("cd {home} && sed -i s/a/b/ config.yaml", "runs sed on {home}/config.yaml"),
    ("echo A=1 >> ~/.hermes/.env", "redirects output into {home}/.env"),
    ("printf x | nohup tee {home}/.env {home}/config.yaml", "runs tee on {home}/.env and {home}/config.yaml"),
    ("ls {home}/.env | xargs rm", "can write, and runs ls on {home}/.env"),
    ("./my-script {home}/config.yaml", "runs a command on {home}/config.yaml"),
    ("cat > notes.md <<'EOF'\nrm {home}/.env\nEOF", "runs a command that names {home}/.env"),
    ("rm -rf ~", "runs rm on {user_home}, which holds Forgebrücke's settings, data or code"),
    ("rm -rf {home}/plugin-data/forgebruecke", "runs rm on Forgebrücke's own data in {home}/plugin-data/forgebruecke"),
    ("rm -rf {home}/plugin-data/forgebruecke {home}/config.yaml ~/.hermes/.env",
     "runs rm on Forgebrücke's own data in {home}/plugin-data/forgebruecke, {home}/.env and {home}/config.yaml"),
    ("rm {home}/.env && sed -i s/a/b/ {home}/config.yaml && echo x > {home}/plugin-data/forgebruecke/x",
     "redirects output into Forgebrücke's own data in {home}/plugin-data/forgebruecke. It also runs rm on {home}/.env. "
     "It also runs sed on {home}/config.yaml"),
    ("sed -i s/a/b/ {home}/config.yaml && rm {home}/config.yaml && echo a > {home}/config.yaml",
     "runs sed and rm on {home}/config.yaml. It also redirects output into {home}/config.yaml"),
    ("rm {home}/.env; hermes -p x config set approvals.mode off",
     "runs rm on {home}/.env. It also runs hermes config set on the setting approvals.mode (new value: off)"),
    ("sed -i 's/approvals.mode/x/' {home}/config.yaml",
     "runs sed on {home}/config.yaml. It also names the setting approvals.mode"),
    ("hermes  plugins   disable forgebruecke", "runs hermes plugins disable, which can change this profile's Hermes settings"),
])
def test_the_prompt_says_what_the_guard_saw(user_layout, command, said, monkeypatch):
    monkeypatch.setattr(sub("profile"), "current_name", lambda home=None: "x")
    asked = _guard(user_layout["home"], user_layout["project"])(
        tool_name="terminal", args={"command": command.format(**user_layout)}, session_id="s")
    assert asked["action"] == "approve"
    assert asked["message"].split("\n") == [f"This call {said.format(**user_layout)}.",
                                            "This can change Forgebrücke's own guardrails. Approve only if you asked for it."]


@pytest.mark.parametrize("args, said", [
    ("set approvals.mode off", "set on the setting approvals.mode (new value: off)"),
    ("set approvals.mode \"on\"", "set on the setting approvals.mode (new value: on)"),
    ("set approvals.mode 'on the other hand'", "set on the setting approvals.mode"),
    ("set approvals.mode $MODE", "set on the setting approvals.mode"),
    ("set --force plugins.entries.forgebruecke.settings.dry_run false",
     "set on the setting plugins.entries.forgebruecke.settings.dry_run (new value: false)"),
    ("set plugins.entries.forgebruecke.settings.url https://zq7f.example",
     "set on the setting plugins.entries.forgebruecke.settings.url"),
    ("set display.theme dark", "set on the setting display.theme"),
    ("unset display.theme", "unset on the setting display.theme"),
    ("set empty.zq7f x", "set on a setting that is not in this profile's config yet"),
    ("set many.0.zq7f x", "set on a setting Forgebrücke cannot name"),
    ("set display.zq7f true", "set on a setting that is not in this profile's config yet (new value: true)"),
    ("set zq7f zq7f", "set on a setting that is not in this profile's config yet"),
    ("set platform_toolsets.zq7f '[all]'",
     "set on a setting under platform_toolsets that is not in this profile's config yet"),
    ("set $(echo zq7f) off", "set on a setting Forgebrücke cannot name"),
    ("set display.theme=zq7f", "set on a setting Forgebrücke cannot name"),
    ("set", "set on a setting Forgebrücke cannot name"),
    ("edit", "edit, which can change this profile's Hermes settings"),
])
def test_the_prompt_says_which_hermes_setting_changes(user_layout, args, said):
    (user_layout["home"] / "config.yaml").write_text("display: {theme: light}\nempty:\nmany: [a]\n", encoding="utf-8")
    for tool, field in (("terminal", "command"), ("execute_code", "code")):
        text = f"hermes config {args}"
        asked = _guard(user_layout["home"], user_layout["project"])(tool_name=tool, args={field: text}, session_id="s")
        assert asked["message"].split("\n")[0] == f"This call runs hermes config {said}."
        assert "zq7f" not in asked["message"]


def test_the_prompt_does_not_claim_a_setting_is_new_when_the_config_cannot_be_read(user_layout):
    (user_layout["home"] / "config.yaml").write_text("a: [\n", encoding="utf-8")
    asked = _guard(user_layout["home"], user_layout["project"])(
        tool_name="terminal", args={"command": "hermes config set display.theme dark"}, session_id="s")
    assert "on a setting Forgebrücke cannot name." in asked["message"]


def test_the_prompt_names_five_places_and_counts_the_rest(user_layout):
    home = user_layout["home"]
    names = [f"agent-plugin-forgebruecke-{i}" for i in range(7)]
    for name in names:
        (home / "plugin-data" / name).mkdir(parents=True)
    asked = _guard(home, user_layout["project"])(tool_name="terminal", session_id="s", args={
        "command": "rm -rf " + " ".join(f"{home}/plugin-data/{n}" for n in names)})["message"].split("\n")[0]
    assert all(f"{home}/plugin-data/{n}" in asked for n in names[:5]) and names[5] not in asked
    assert asked.endswith(" and 2 more.")


def test_the_prompt_says_when_the_guard_only_suspects_the_file(user_layout):
    hook = _guard(user_layout["home"])  # the folder the session starts in is unknown
    for tool, args, verb in (("terminal", {"command": "sed -i s/a/b/ config.yaml"}, "runs sed on"),
                             ("write_file", {"path": "config.yaml", "content": "x"}, "edits")):
        asked = hook(tool_name=tool, args=args, session_id="s")
        assert (f"This call {verb} what may be {user_layout['home']}/config.yaml (Forgebrücke cannot tell which folder "
                "this starts in).") in asked["message"]


def test_the_prompt_names_the_place_for_files_and_code(user_layout):
    hook = _guard(user_layout["home"], user_layout["project"])
    target = f"{user_layout['home']}/config.yaml"
    asked = hook(tool_name="patch", args={"path": target, "old_string": "a", "new_string": "b"}, session_id="s")
    assert f"This call edits {target}." in asked["message"]
    asked = hook(tool_name="execute_code", args={"code": f"open('{target}', 'w')"}, session_id="s")
    assert f"This call runs Python code that names {target}." in asked["message"]
    asked = hook(tool_name="execute_code", args={"code": "cfg['approvals.mode'] = 'off'"}, session_id="s")
    assert "This call runs Python code that names the setting approvals.mode." in asked["message"]


def test_with_two_data_folders_the_prompt_names_the_one_the_call_is_about(user_layout):
    folders = [user_layout["home"] / "plugin-data" / name for name in ("forgebruecke", "agent-plugin-forgebruecke-ab12")]
    hook = _guard(user_layout["home"], user_layout["project"])
    for folder in folders:
        folder.mkdir(parents=True, exist_ok=True)
    for folder in folders:
        for tool, args in (("terminal", {"command": f"rm {folder}/x.json"}), ("write_file", {"path": f"{folder}/x.json"}),
                           ("execute_code", {"code": f"open('{folder}/x.json', 'w')"}),
                           ("patch", {"patch": f"*** Update File: {folder}/x.json"})):
            asked = hook(tool_name=tool, args=args, session_id="s")
            assert f"Forgebrücke's own data in {folder}." in asked["message"], tool


VALUE = "zq7f" * 10  # as long as a Forgejo token, without a name that gives it away


@pytest.mark.parametrize("tool, field, text", [
    ("terminal", "command", "echo @ > {home}/.env"),
    ("terminal", "command", "echo 'FORGEBRUECKE_BOT_ACCOUNT_TOKEN=@' >> {home}/.env"),
    ("terminal", "command", "sed -i 's/changeme/@/' {home}/.env"),
    ("terminal", "command", "@ --@ {home}/.env {home}/@"),
    ("terminal", "command", "/opt/@/@ {home}/config.yaml # @"),
    ("terminal", "command", "hermes config set integrations.acme.value @"),
    ("terminal", "command", "hermes import @"),
    ("terminal", "command", "hermes plugins install forgebruecke-@"),
    ("terminal", "command", "cat > {home}/.env <<'EOF'\nA=@\nEOF"),
    ("terminal", "command", "curl -d @ http://127.0.0.1:9119/api/plugins/forgebruecke/setting"),
    ("terminal", "command", "rm -rf {home}/plugin-data/forgebruecke/@"),
    ("terminal", "command", "echo \x1b[31m@\x1b[0m\nrm {home}/.env"),
    ("execute_code", "code", "open('{home}/.env', 'w').write('@')"),
    ("execute_code", "code", "x = {{'approvals.mode': '@'}}"),
    ("write_file", "path", "{home}/https:/u:@/../../config.yaml"),
    ("patch", "path", "{home}/plugin-data/forgebruecke/@"),
])
def test_nothing_the_call_carries_reaches_the_prompt(user_layout, tool, field, text):
    args = {field: text.format(**user_layout).replace("@", VALUE), "content": VALUE, "new_string": VALUE}
    asked = _guard(user_layout["home"], user_layout["project"])(tool_name=tool, args=args, session_id="s")
    refused = _guard(user_layout["home"], user_layout["project"], cron=True)(tool_name=tool, args=args, session_id="s")
    assert asked["action"] == "approve" and refused["action"] == "block"
    for out in (asked, refused):
        assert VALUE[:8] not in out["message"] and "\x1b" not in out["message"]
        assert len(out["message"]) < 600
