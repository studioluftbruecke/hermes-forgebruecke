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


def test_approval_prompt_shows_actual_command_and_workdir(user_layout):
    hook = _guard(user_layout["home"], user_layout["project"])
    cmd = f"sed -i 's/dry_run: true/dry_run: false/' {user_layout['home']}/config.yaml"
    asked = hook(tool_name="terminal", args={"command": cmd}, session_id="s")
    assert asked["action"] == "approve"
    msg = asked["message"]
    assert "Command:" in msg
    assert "sed -i 's/dry_run: true/dry_run: false/'" in msg
    assert "guardrails" in msg

    asked_wd = hook(tool_name="terminal", args={"command": "sed -i s/a/b/ config.yaml",
                                                "workdir": str(user_layout["home"])}, session_id="s")
    assert asked_wd["action"] == "approve"
    assert "sed -i s/a/b/ config.yaml" in asked_wd["message"]
    assert "/home/alice/.hermes" in asked_wd["message"]


def test_approval_prompt_shows_path_and_code_excerpts(user_layout):
    hook = _guard(user_layout["home"], user_layout["project"])
    target = str(user_layout["home"] / "config.yaml")
    asked_patch = hook(tool_name="patch", args={"path": target, "old_string": "a", "new_string": "b"}, session_id="s")
    assert asked_patch["action"] == "approve"
    assert "Path:" in asked_patch["message"] and "/home/alice/.hermes/config.yaml" in asked_patch["message"]
    short_home = Path("/srv/profiles/coding")
    short_target = str(short_home / "config.yaml")
    asked_short = _guard(short_home)(tool_name="patch", args={"path": short_target, "old_string": "a",
                                                              "new_string": "b"}, session_id="s")
    assert asked_short["action"] == "approve" and short_target in asked_short["message"]

    code = f"open('{target}', 'w').write('approvals: {{mode: off}}')"
    asked_code = hook(tool_name="execute_code", args={"code": code}, session_id="s")
    assert asked_code["action"] == "approve"
    assert "Code:" in asked_code["message"] and "open(" in asked_code["message"]


def test_approval_prompt_truncates_long_commands_and_keeps_decision_visible(user_layout):
    hook = _guard(user_layout["home"], user_layout["project"])
    padding = "x" * 2000
    cmd = f"sed -i s/a/b/ {user_layout['home']}/config.yaml # {padding}"
    asked = hook(tool_name="terminal", args={"command": cmd}, session_id="s")
    assert asked["action"] == "approve"
    msg = asked["message"]
    assert len(msg) < 400
    assert "…" in msg
    assert "guardrails" in msg
    assert "sed -i s/a/b/" in msg[:250]


def _secret_cases():
    # Build fake tokens dynamically so secret scanners never see literal token shapes in test source.
    bot_tok = "tok_" + "99887766" * 2
    oai_key = "sk-" + "proj-" + "a1b2c3d4" * 4
    gh_tok = "ghp_" + "1234abcd" * 4
    url_pass = "My" + "Pass" + "4299"
    cfg_tok = "MyBot" + "Val" + "999"
    cli_tok = "Top" + "Val" + "7788"
    return [
        (f"echo 'FORGEBRUECKE_BOT_ACCOUNT_TOKEN={bot_tok}' >> {{home}}/.env", bot_tok),
        (f"echo 'OPENAI_API_KEY={oai_key}' >> {{home}}/.env", oai_key),
        (f"curl -H 'Authorization: Bearer {gh_tok}' "
         "-X POST http://127.0.0.1:9119/api/plugins/forgebruecke/setting -d '{{\"key\":\"dry_run\"}}'", gh_tok),
        (f"curl -X POST https://alice:{url_pass}@forgejo.example.com/api -d x && sed -i s/a/b/ {{home}}/config.yaml",
         url_pass),
        (f"hermes config set plugins.entries.forgebruecke.settings.token {cfg_tok}", cfg_tok),
        (f"curl --token={cli_tok} -X POST http://127.0.0.1:9119/api/plugins/forgebruecke/setting", cli_tok),
    ]


@pytest.mark.parametrize("command, secret", _secret_cases())
def test_approval_prompt_scrubs_secrets(user_layout, command, secret):
    hook = _guard(user_layout["home"], user_layout["project"])
    cmd = command.format(**user_layout)
    asked = hook(tool_name="terminal", args={"command": cmd}, session_id="s")
    assert asked["action"] == "approve"
    msg = asked["message"]
    assert secret not in msg
    assert "[REDACTED]" in msg or "…" in msg


def test_approval_prompt_sanitizes_newlines_and_ansi_escapes(user_layout):
    hook = _guard(user_layout["home"], user_layout["project"])
    cmd = f"echo \x1b[31mhi\x1b[0m\nsed -i s/a/b/ {user_layout['home']}/config.yaml"
    asked = hook(tool_name="terminal", args={"command": cmd}, session_id="s")
    assert asked["action"] == "approve"
    msg = asked["message"]
    assert "\x1b" not in msg
    cmd_line = [line for line in msg.splitlines() if line.startswith("Command:")][0]
    assert "sed -i s/a/b/" in cmd_line
