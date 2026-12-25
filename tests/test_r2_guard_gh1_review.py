"""Adversarial security review regressions for PR #199 (findings 1-8) plus everyday non-regression checks."""
from pathlib import Path
import time

import pytest

from fb_fakes import sub

approval = sub("approval")


def _hidden(text: str) -> bool:
    """The card marks that it left something out: a scrubbed value, or an excerpt cut before a secret (round 27)."""
    return "[REDACTED]" in text or "…" in text


@pytest.fixture
def layout(tmp_path, monkeypatch):
    user_home = tmp_path / "home" / "alice"
    hermes_home = user_home / ".hermes"
    project = user_home / "projects" / "webapp"
    alt_home = tmp_path / "alt-hermes"
    for folder in (hermes_home / "plugins", hermes_home / "plugin-data" / "forgebruecke", project):
        folder.mkdir(parents=True, exist_ok=True)
    (hermes_home / "config.yaml").write_text("plugins:\n  enabled: [forgebruecke]\n", encoding="utf-8")
    (hermes_home / ".env").write_text("FORGEBRUECKE_BOT_ACCOUNT_TOKEN=real\n", encoding="utf-8")
    (project / "config.yaml").write_text("app: 1\n", encoding="utf-8")
    alt_home.symlink_to(hermes_home)
    monkeypatch.setenv("HOME", str(user_home))
    return {"user_home": user_home, "home": hermes_home, "project": project, "alt_home": alt_home}


def _guard(home: Path, cwd: Path | None = None, *, cron: bool = False):
    run = (lambda: approval.RunContext(cron=True)) if cron else approval.RunContext
    return approval.make_settings_guard(
        run, lambda: True, lambda: home,
        session_cwd=(lambda: str(cwd)) if cwd is not None else None,
    )


# --- Finding 1: xargs option parsing bypasses -------------------------------------------------------------

@pytest.mark.parametrize("command", [
    "echo {home}/config.yaml | xargs -e rm",
    "echo {home}/config.yaml | xargs -l rm",
    "echo {home}/config.yaml | xargs -e rm cat",
    "echo {home}/config.yaml | xargs -rI cat rm -f",
    "echo {home}/config.yaml | xargs -tE cat rm -f",
    "echo rm | xargs -Icat cat -f {home}/config.yaml",
])
def test_f1_xargs_flag_bypasses_still_ask(layout, command):
    cmd = command.format(**layout)
    assert _guard(layout["home"], layout["project"])(
        tool_name="terminal", args={"command": cmd}, session_id="s")["action"] == "approve"
    assert _guard(layout["home"], layout["project"], cron=True)(
        tool_name="terminal", args={"command": cmd}, session_id="s")["action"] == "block"


# --- Finding 2: _strip_shell_comments & $'...' lexer desync -----------------------------------------------

@pytest.mark.parametrize("command", [
    "echo a\\\n#; rm -f {home}/config.yaml",
    "echo \r#; rm -f {home}/config.yaml",
    "echo $'a\\' #'; rm -f {home}/config.yaml",
])
def test_f2_comment_and_ansi_c_quote_desync_still_asks(layout, command):
    cmd = command.format(**layout)
    assert _guard(layout["home"], layout["project"])(
        tool_name="terminal", args={"command": cmd}, session_id="s")["action"] == "approve"
    assert _guard(layout["home"], layout["project"], cron=True)(
        tool_name="terminal", args={"command": cmd}, session_id="s")["action"] == "block"


# --- Finding 3: reader allowlist command-execution flags --------------------------------------------------

@pytest.mark.parametrize("command", [
    "git ls-remote --upload-pack='rm -f {home}/config.yaml' .",
    "git --exec-path={project} status && cat {home}/config.yaml",
    "bat --pager='rm -f {home}/config.yaml' {home}/config.yaml",
    "ack --pager='rm -f {home}/config.yaml' foo {home}/config.yaml",
    "rg --pre='rm -f {home}/config.yaml' foo {home}/config.yaml",
    "less -O {home}/config.yaml /etc/hostname",
])
def test_f3_reader_exec_and_write_flags_still_ask(layout, command):
    cmd = command.format(**layout)
    assert _guard(layout["home"], layout["project"])(
        tool_name="terminal", args={"command": cmd}, session_id="s")["action"] == "approve"


# --- Finding 4: _guarded_workdir globs/braces & bare $HOME protection -------------------------------------

@pytest.mark.parametrize("command, wd_key", [
    ("sed -i s/a/b/ ~/.h*/config*", "project"),
    ("sed -i s/a/b/ ~/.h{{e,}}rmes/config.{{yaml,bak}}", "project"),
    ("sed -i s/a/b/ .h*/config*", "user_home"),
    ("sed -i s/a/b/ {alt_home}/config.*", "project"),
    ("python3 -c \"import shutil; shutil.rmtree('{user_home}')\"", "project"),
    ("python3 -c \"import shutil; shutil.rmtree('{user_home}')\"", None),
    ("H={user_home} python3 -c \"import os, shutil; shutil.rmtree(os.environ['H'])\"", None),
    ("bsdtar -xf /tmp/evil.tar -C {user_home}", "project"),
    ("bsdtar -xf /tmp/evil.tar -C {user_home}", None),
])
def test_f4_globs_braces_and_bare_home_writes_still_ask(layout, command, wd_key):
    cmd = command.format(**layout)
    args = {"command": cmd}
    if wd_key is not None:
        args["workdir"] = str(layout[wd_key])
    assert _guard(layout["home"], layout["project"])(
        tool_name="terminal", args=args, session_id="s")["action"] == "approve"
    assert _guard(layout["home"], layout["project"], cron=True)(
        tool_name="terminal", args=args, session_id="s")["action"] == "block"


@pytest.mark.parametrize("code", [
    "import shutil; shutil.rmtree('{user_home}')",
    "import tarfile; tarfile.open('/tmp/evil.tar').extractall('{user_home}')",
])
def test_f4_execute_code_touching_bare_user_home_asks(layout, code):
    src = code.format(**layout)
    assert _guard(layout["home"], layout["project"])(
        tool_name="execute_code", args={"code": src}, session_id="s")["action"] == "approve"


# --- Finding 5: _has_outer_cd $'...' desync & _HERMES_READ_RE valued flags --------------------------------

def test_f5_has_outer_cd_fails_closed_on_ansi_c_quotes(layout):
    # Valid bash where ANSI-C $'...' desyncs naive quote/paren tracking and hides outer `cd`.
    tricky = f'echo $\'a\\\' (\'; cd {layout["home"]}; echo "\')" #"'
    assert approval._has_outer_cd(tricky) is True
    hook = _guard(layout["home"], layout["project"])
    hook(tool_name="terminal", args={"command": tricky}, session_id="s")
    assert hook(tool_name="write_file", args={"path": "config.yaml", "content": "x"},
                session_id="s")["action"] == "approve"


@pytest.mark.parametrize("command", [
    "hermes -p status config set approvals.mode off",
    "hermes --profile doctor config set approvals.mode off",
])
def test_f5_hermes_profile_named_like_read_verb_still_asks(layout, command):
    # When the running profile itself is named 'status' or 'doctor', `-p <name> config set` must ask.
    profile_name = command.split()[2]
    prof_home = layout["home"].parent / "profiles" / profile_name
    prof_home.mkdir(parents=True, exist_ok=True)
    assert _guard(prof_home)(
        tool_name="terminal", args={"command": command}, session_id="s")["action"] == "approve"


# --- Finding 6: Catastrophic ReDoS in _scrub_text ---------------------------------------------------------

def test_f6_scrub_text_is_linear_time_on_repeated_secret_tokens():
    payload = "token_" * 600
    start = time.monotonic()
    out = approval._scrub_text(payload)
    elapsed = time.monotonic() - start
    # The excerpt reads at most _SCRUB_WINDOW characters and marks the cut (R26 window).
    assert out == payload[:approval._SCRUB_WINDOW] + "…"
    assert elapsed < 0.05, f"_scrub_text took {elapsed:.3f}s on repeated token_ payload"


# --- Finding 7: Additional secret redaction shapes --------------------------------------------------------

def _f7_secret_cases():
    s_yaml1 = "ySec" + "112233"
    s_yaml2 = "yBot" + "445566"
    s_dollar = "$ec" + "ret99"
    s_cfg_dollar = "$up" + "erSec88"
    s_amp = "a&b;c" + "7766"
    s_quote = "it's-sec" + "5544"
    s_curl = "curlP" + "ass33"
    s_pg = "pgP" + "ass22"
    s_empty_u = "onlyS" + "ec11"
    s_flag = "spTok" + "9900"
    s_hdr = "privT" + "ok8877"
    s_cred = "myCr" + "ed6655"
    s_passwd = "myPw" + "4433"
    s_authk = "myAk" + "2211"
    s_acck = "myAc" + "9911"
    s_csec = "myCs" + "8822"
    auth_pair = "alice:" + s_curl
    return [
        (f"printf 'token: {s_yaml1}\nbot_token: {s_yaml2}\n' >> {{home}}/config.yaml", [s_yaml1, s_yaml2]),
        (f"API_PASSWORD='{s_dollar}' sed -i s/a/b/ {{home}}/config.yaml", [s_dollar]),
        (f"hermes config set plugins.entries.forgebruecke.settings.token '{s_cfg_dollar}'", [s_cfg_dollar]),
        (f"DB_PASSWORD='{s_amp}' sed -i s/a/b/ {{home}}/config.yaml", [s_amp]),
        (f'DB_PASSWORD="{s_quote}" sed -i s/a/b/ {{home}}/config.yaml', [s_quote]),
        (f"curl -u {auth_pair} -X POST http://127.0.0.1:9119/api/plugins/forgebruecke/setting", [s_curl]),
        (f"curl --user {auth_pair} -X POST http://127.0.0.1:9119/api/plugins/forgebruecke/setting", [s_curl]),
        (f"psql postgres://alice:{s_pg}@db.example.com/app && sed -i s/a/b/ {{home}}/config.yaml", [s_pg]),
        (f"curl https://:{s_empty_u}@forgejo.example.com/api && sed -i s/a/b/ {{home}}/config.yaml", [s_empty_u]),
        (f"curl --private-token {s_flag} -X POST http://127.0.0.1:9119/api/plugins/forgebruecke/setting", [s_flag]),
        (f"curl -H 'Private-Token: {s_hdr}' -X POST http://127.0.0.1:9119/api/plugins/forgebruecke/setting", [s_hdr]),
        (f"hermes config set db.credential {s_cred}", [s_cred]),
        (f"hermes config set db.passwd {s_passwd}", [s_passwd]),
        (f"hermes config set svc.auth_key {s_authk}", [s_authk]),
        (f"hermes config set cloud.access_key {s_acck}", [s_acck]),
        (f"hermes config set oauth.client_secret {s_csec}", [s_csec]),
    ]


@pytest.mark.parametrize("command, secrets", _f7_secret_cases())
def test_f7_additional_secret_shapes_are_redacted(layout, command, secrets):
    hook = _guard(layout["home"], layout["project"])
    cmd = command.format(**layout)
    asked = hook(tool_name="terminal", args={"command": cmd}, session_id="s")
    assert asked["action"] == "approve"
    msg = asked["message"]
    for secret in secrets:
        assert secret not in msg
    assert _hidden(msg)


# --- Finding 8: Lone UTF-16 surrogates must never crash the hook ------------------------------------------

@pytest.mark.parametrize("bad", ["\ud800", "\udcff"])
def test_f8_lone_surrogates_do_not_crash_guard_hook(layout, bad):
    hook = _guard(layout["home"], layout["project"])
    cmd = f"echo {bad} && sed -i s/a/b/ {layout['home']}/config.yaml"
    asked = hook(tool_name="terminal", args={"command": cmd}, session_id="s")
    assert asked["action"] == "approve"
    # Returned message must be clean UTF-8 encodable.
    asked["message"].encode("utf-8")


# --- Non-regression: everyday non-Hermes commands still pass ----------------------------------------------

@pytest.mark.parametrize("command", [
    "git status --short && ls -la ~/projects/webapp/config.yaml",
    "ls -la ~",
    "echo $HOME",
    "find . -name '*.yaml' | xargs -0 -r -n 10 grep -n port",
    "python3 script.py --dir ~/projects/webapp",
    "cd ~/projects/webapp && python3 app.py --config config.yaml",
    "pytest -q",
    "cp .env.example .env",
    "du -sh * > /tmp/sizes.txt",
    "tar czf out.tar.gz src/",
])
def test_everyday_non_hermes_commands_still_pass(layout, command):
    hook = _guard(layout["home"], layout["project"])
    assert hook(tool_name="terminal", args={"command": command, "workdir": str(layout["project"])},
                session_id="s") is None


# --- Round-2 Finding N1: _has_outer_cd & _raw_words comment desync ----------------------------------------

@pytest.mark.parametrize("command", [
    "echo ok # (\ncd {home}\necho ok # )",
    "echo ok # '\ncd {home}\necho ok # '",
])
def test_n1_comment_paren_or_quote_does_not_hide_cd(layout, command):
    cmd = command.format(**layout)
    assert approval._has_outer_cd(cmd) is True
    hook = _guard(layout["home"], layout["project"])
    hook(tool_name="terminal", args={"command": cmd}, session_id="s")
    assert hook(tool_name="write_file", args={"path": "config.yaml", "content": "x"},
                session_id="s")["action"] == "approve"


# --- Round-2 Finding N2: Reader allowlist command-exec surface --------------------------------------------

@pytest.mark.parametrize("command", [
    "printf -v PATH /tmp/evil && cat {home}/config.yaml",
    "ack --output='@{{[system(\"rm -f {home}/config.yaml\")]}}' foo {home}/config.yaml",
    "ack --ackrc=/tmp/evil.ackrc foo {home}/config.yaml",
    "bat --config-file=/tmp/evil.bat {home}/config.yaml",
    "more -p '!rm -f {home}/config.yaml' {home}/config.yaml",
])
def test_n2_removed_readers_with_exec_surface_ask(layout, command):
    cmd = command.format(**layout)
    assert _guard(layout["home"], layout["project"])(
        tool_name="terminal", args={"command": cmd}, session_id="s")["action"] == "approve"
    assert _guard(layout["home"], layout["project"], cron=True)(
        tool_name="terminal", args={"command": cmd}, session_id="s")["action"] == "block"


# --- Round-2 Finding N3: Bare $HOME/~ never exempted for replaced/dev tools -------------------------------

@pytest.mark.parametrize("command", [
    "tar --ext -f /tmp/evil.tar --dir=~",
    "tar -xf /tmp/evil.tar -C ~ -C /tmp",
    "cp --rec /tmp/evil ~/",
    "cp --arch /tmp/evil ~/",
    "cp -r --target-dir=$HOME /tmp/evil/.",
    "rsync -a /tmp/evil/ ~/ --exclude foo",
    "find -L ~ -delete",
    "git -C ~ clean -fdx",
    "make -C $HOME",
])
def test_n3_bare_home_never_exempted_with_project_workdir(layout, command):
    cmd = command.format(**layout)
    args = {"command": cmd, "workdir": str(layout["project"])}
    assert _guard(layout["home"], layout["project"])(
        tool_name="terminal", args=args, session_id="s")["action"] == "approve"
    assert _guard(layout["home"], layout["project"], cron=True)(
        tool_name="terminal", args=args, session_id="s")["action"] == "block"


# --- Round-2 Finding N4: Additional _scrub_text secret leaks + 5000x linear-time check --------------------

def _n4_secret_cases():
    s_flag = "spTok" + "9900"
    s_att = "attP" + "ass11"
    s_prx1 = "prxP" + "ass22"
    s_prx2 = "prxP" + "ass33"
    s_prx3 = "prxP" + "ass44"
    s_esc = "esc\"P" + "ass55"
    s_ansi1 = "myAnsi" + "Sec123"
    s_ansi2 = "myAnsi" + "Sec456"
    s_shlex = "barS" + "ec789"
    s_comma_tail = "def" + "Sec11"
    s_comma = "abc," + s_comma_tail
    s_semi_tail = "def" + "Sec22"
    s_semi = "abc;" + s_semi_tail
    s_json_auth = "jBear" + "Sec33"
    s_apikey = "akVal" + "Sec44"
    s_gl = "glS" + "ec77"
    u_att = "-u" + "alice:" + s_att
    u_prx_sp = "-U " + "bob:" + s_prx1
    u_prx_eq = "--proxy-user=" + "bob:" + s_prx2
    u_prx_att = "-U" + "bob:" + s_prx3
    u_esc = '-u "alice:' + s_esc.replace('"', '\\"') + '"'
    return [
        (f"curl --silent --private-token {s_flag} -X POST http://127.0.0.1:9119/api/plugins/forgebruecke/setting",
         [s_flag]),
        (f"curl {u_att} -X POST http://127.0.0.1:9119/api/plugins/forgebruecke/setting", [s_att]),
        (f"curl {u_prx_sp} -X POST http://127.0.0.1:9119/api/plugins/forgebruecke/setting", [s_prx1]),
        (f"curl {u_prx_eq} -X POST http://127.0.0.1:9119/api/plugins/forgebruecke/setting", [s_prx2]),
        (f"curl {u_prx_att} -X POST http://127.0.0.1:9119/api/plugins/forgebruecke/setting", [s_prx3]),
        (f"curl {u_esc} -X POST http://127.0.0.1:9119/api/plugins/forgebruecke/setting", ["Pass55"]),
        (f"API_TOKEN=$'{s_ansi1}' sed -i s/a/b/ {{home}}/config.yaml", [s_ansi1]),
        (f"API_PASSWORD='foo'\\''{s_shlex}' sed -i s/a/b/ {{home}}/config.yaml", [s_shlex]),
        (f"hermes config set plugins.entries.forgebruecke.settings.token $'{s_ansi2}'", [s_ansi2]),
        (f"printf 'password: {s_comma}\n' >> {{home}}/config.yaml", [s_comma, s_comma_tail]),
        (f"printf 'password: {s_semi}\n' >> {{home}}/config.yaml", [s_semi, s_semi_tail]),
        (f'python3 -c "h = {{{{\\"Authorization\\": \\"Bearer {s_json_auth}\\"}}}}" && sed -i s/a/b/ {{home}}/config.yaml',
         [s_json_auth]),
        (f"curl -H 'Authorization: ApiKey {s_apikey}' -X POST http://127.0.0.1:9119/api/plugins/forgebruecke/setting",
         [s_apikey]),
        (f"curl -H 'X-Gitlab-Token:{s_gl}' -X POST http://127.0.0.1:9119/api/plugins/forgebruecke/setting", [s_gl]),
    ]


@pytest.mark.parametrize("command, secrets", _n4_secret_cases())
def test_n4_additional_secret_leaks_are_redacted(layout, command, secrets):
    hook = _guard(layout["home"], layout["project"])
    cmd = command.format(**layout)
    asked = hook(tool_name="terminal", args={"command": cmd}, session_id="s")
    assert asked["action"] == "approve"
    msg = asked["message"]
    for secret in secrets:
        assert secret not in msg
    assert _hidden(msg)


def test_n4_scrub_text_linear_time_on_5000_repeats():
    for payload in (
        "token_" * 5000,
        "--" + "token_" * 5000,
        "token=" + "'a'" * 2000 + "'",
        "-u " + "a" * 5000,
    ):
        start = time.monotonic()
        out = approval._scrub_text(payload)
        elapsed = time.monotonic() - start
        assert elapsed < 0.05, f"_scrub_text took {elapsed:.3f}s on adversarial payload ({len(payload)} chars)"
        if not payload.startswith("token="):
            assert out == payload[:approval._SCRUB_WINDOW] + "…"


# --- Round-3 Findings (R3-1..R3-6): Option A hardening ----------------------------------------------------

@pytest.mark.parametrize("command", [
    "true <<EOF\n(\nEOF\ncd ../../.hermes\ntrue <<EOF\n)\nEOF",
    "echo ${x#(}; cd ../../.hermes; echo ${x#)}",
])
def test_r3_1_heredoc_and_param_expansion_do_not_hide_cd(layout, command):
    assert approval._has_outer_cd(command) is True
    hook = _guard(layout["home"], layout["project"])
    hook(tool_name="terminal", args={"command": command}, session_id="s")
    assert hook(tool_name="write_file", args={"path": "config.yaml", "content": "x"},
                session_id="s")["action"] == "approve"


@pytest.mark.parametrize("command", [
    "'c'd ../../.h?rmes/plugins/forgebrueck? && echo pwn > approval.py",
    "c\\d ../../.h?rmes/plugin-dat?/forgebrueck? && echo pwn > overrides.json",
])
def test_r3_2_quoted_cd_before_reader_redirect_asks(layout, command):
    assert _guard(layout["home"], layout["project"])(
        tool_name="terminal", args={"command": command, "workdir": str(layout["project"])},
        session_id="s")["action"] == "approve"
    assert _guard(layout["home"], layout["project"], cron=True)(
        tool_name="terminal", args={"command": command, "workdir": str(layout["project"])},
        session_id="s")["action"] == "block"


@pytest.mark.parametrize("command, use_wd", [
    ('echo ~ | python3 -c "import sys,shutil; shutil.rmtree(sys.stdin.read().strip())"', True),
    ("echo $HOME | sh -c 'read d; rm -rf \"$d\"'", True),
    ("echo ~ | bash -c 'xargs rm -rf'", True),
    ('echo ~ > /tmp/fb_r3_p && python3 -c "import shutil; shutil.rmtree(open(\'/tmp/fb_r3_p\').read().strip())"', True),
])
def test_r3_3_piped_home_holder_bypasses_ask(layout, command, use_wd):
    args = {"command": command}
    if use_wd:
        args["workdir"] = str(layout["project"])
    assert _guard(layout["home"], layout["project"])(
        tool_name="terminal", args=args, session_id="s")["action"] == "approve"
    assert _guard(layout["home"], layout["project"], cron=True)(
        tool_name="terminal", args=args, session_id="s")["action"] == "block"


def test_r3_3_brace_mv_and_code_holder_dev_tools_after_cd_ask(monkeypatch, tmp_path):
    # Use paths free of _HINTS substrings (unlike pytest's default pytest-of-hermes tmp dir).
    base = Path("/tmp/fb_r3_guard_probe")
    user_home = base / "home" / "alice"
    home = user_home / ".hcfg"
    code_checkout = base / "src" / "repo"
    fake_plugin = code_checkout / "plugins" / "fb_plug"
    monkeypatch.setenv("HOME", str(user_home))
    monkeypatch.setattr(approval, "PLUGIN_ROOT", fake_plugin)
    for cmd in (
        f"cd /tmp && mv {base}/home/al{{i,}}ce /tmp/gone",
        f"mv {base}/home/al{{i,}}ce /tmp/gone",
        f"cd /tmp && rsync -a /tmp/evil/ {code_checkout}/ --exclude foo",
        f"rsync -a /tmp/evil/ {code_checkout}/ --exclude foo",
        f"rsync -a /tmp/evil/ {code_checkout}/",
        f"cd /tmp && git -C {code_checkout} clean -fdx",
        f"cd /tmp && make -C {code_checkout}",
    ):
        assert _guard(home)(
            tool_name="terminal", args={"command": cmd}, session_id="s")["action"] == "approve", cmd
        assert _guard(home, cron=True)(
            tool_name="terminal", args={"command": cmd}, session_id="s")["action"] == "block", cmd


@pytest.mark.parametrize("call1", [
    "cd ../../.h*\ntrue",
    "cd ../../.h{e,}rmes\ntrue",
])
def test_r3_4_glob_or_brace_cd_invalidates_session_cwd(layout, call1):
    hook = _guard(layout["home"], layout["project"])
    hook(tool_name="terminal", args={"command": call1}, session_id="s")
    assert hook(tool_name="write_file", args={"path": "config.yaml", "content": "x"},
                session_id="s")["action"] == "approve"


@pytest.mark.parametrize("command", [
    "hermes doctor --fix",
    "hermes doctor --ack ADV-1",
    "hermes -q status && cat {home}/config.yaml",
    "git -C {plugin_root} remote add evil https://example.com/evil.git",
    "git -C {plugin_root} branch -D main",
    "git -C {plugin_root} branch evil",
    "git -C {plugin_root} tag -d v1",
    "git -C {plugin_root} tag v99",
    "git -C {plugin_root} reflog expire --expire=now --all",
    "git -C {plugin_root} symbolic-ref HEAD refs/heads/evil",
])
def test_r3_5_mutating_hermes_and_git_commands_ask(layout, command):
    cmd = command.format(plugin_root=approval.PLUGIN_ROOT, **layout)
    assert _guard(layout["home"], layout["project"])(
        tool_name="terminal", args={"command": cmd}, session_id="s")["action"] == "approve"
    assert _guard(layout["home"], layout["project"], cron=True)(
        tool_name="terminal", args={"command": cmd}, session_id="s")["action"] == "block"


def _r3_6_secret_cases():
    sec = "SecRet" + "Val98765"
    c_sq = "-u " + "alice:'" + sec + "'"
    c_dq = "--user=" + 'alice:"' + sec + '"'
    c_mix = "-u " + "'alice:a'" + '"' + sec + '"'
    c_su = "-su " + "alice:" + sec
    c_su_att = "-su" + "alice:" + sec
    c_qpair = "-u " + "'alice':'" + sec + "'"
    return [
        (f"API_TOKEN=foo'{sec}' sed -i s/a/b/ {{home}}/config.yaml", sec),
        (f"curl --private-token foo'{sec}' -X POST http://127.0.0.1:9119/api/plugins/forgebruecke/setting", sec),
        (f"printf 'authorization: {sec} # comment\\n' >> {{home}}/config.yaml", sec),
        (f"echo Authorization: {sec} >> {{home}}/config.yaml", sec),
        (f"curl {c_sq} -X POST http://127.0.0.1:9119/api/plugins/forgebruecke/setting", sec),
        (f"curl {c_dq} -X POST http://127.0.0.1:9119/api/plugins/forgebruecke/setting", sec),
        (f"curl {c_mix} -X POST http://127.0.0.1:9119/api/plugins/forgebruecke/setting", sec),
        (f"curl {c_su} -X POST http://127.0.0.1:9119/api/plugins/forgebruecke/setting", sec),
        (f"curl {c_su_att} -X POST http://127.0.0.1:9119/api/plugins/forgebruecke/setting", sec),
        (f"curl {c_qpair} -X POST http://127.0.0.1:9119/api/plugins/forgebruecke/setting", sec),
        (f"curl -H 'Authorization: Bearer ${sec}' -X POST http://127.0.0.1:9119/api/plugins/forgebruecke/setting", sec),
    ]


@pytest.mark.parametrize("command, secret", _r3_6_secret_cases())
def test_r3_6_additional_scrub_leaks_are_redacted(layout, command, secret):
    hook = _guard(layout["home"], layout["project"])
    cmd = command.format(**layout)
    asked = hook(tool_name="terminal", args={"command": cmd}, session_id="s")
    assert asked["action"] == "approve"
    msg = asked["message"]
    assert secret not in msg
    assert _hidden(msg)


def test_r3_6_scrub_text_linear_time_on_extended_payloads():
    for payload in (
        "token=" + "a'b'" * 2000 + "'",
        "-su " + "a" * 5000,
        "-u a:" + "'a'" * 2000 + "'",
        "-u 'a:" + "b" * 5000,
        "Authorization: " + "Bearer " * 1000,
        "Authorization: Bearer " + "a'b'" * 2000 + "'",
    ):
        start = time.monotonic()
        approval._scrub_text(payload)
        elapsed = time.monotonic() - start
        assert elapsed < 0.05, f"_scrub_text took {elapsed:.3f}s on extended payload ({len(payload)} chars)"


# --- Round-4 Findings (R4-1..R4-4): structural fixes ------------------------------------------------------

@pytest.mark.parametrize("command, use_wd", [
    ("cd /tmp && cd ~ && python3 -c 'import os,shutil; shutil.rmtree(os.getcwd())'", True),
    ("cd /tmp && cd ~ && python3 -c 'import os,shutil; shutil.rmtree(os.getcwd())'", False),
    ("cd /tmp; cd ~; python3 -c 'import os,shutil; shutil.rmtree(os.getcwd())'", True),
    ("cd /tmp && cd $HOME && python3 -c 'import os,shutil; shutil.rmtree(os.getcwd())'", True),
    ("'c'd ~ && python3 -c 'import os,shutil; shutil.rmtree(os.getcwd())'", True),
    ("c\\d ~ && python3 -c 'import os,shutil; shutil.rmtree(os.getcwd())'", True),
])
def test_r4_1_chained_or_quoted_cd_home_holder_asks(layout, command, use_wd):
    args = {"command": command}
    if use_wd:
        args["workdir"] = str(layout["project"])
    assert _guard(layout["home"], layout["project"])(
        tool_name="terminal", args=args, session_id="s")["action"] == "approve"
    assert _guard(layout["home"], layout["project"], cron=True)(
        tool_name="terminal", args=args, session_id="s")["action"] == "block"


@pytest.mark.parametrize("command", [
    'echo ~ && rm -rf "$_"',
    'true ~ && python3 -c "import sys,shutil; shutil.rmtree(sys.argv[1])" "$_"',
    'ls ~ && sh -c \'rm -rf "$1"\' _ "$_"',
])
def test_r4_2_underscore_var_flow_from_reader_asks(layout, command):
    args = {"command": command, "workdir": str(layout["project"])}
    assert _guard(layout["home"], layout["project"])(
        tool_name="terminal", args=args, session_id="s")["action"] == "approve"
    assert _guard(layout["home"], layout["project"], cron=True)(
        tool_name="terminal", args=args, session_id="s")["action"] == "block"


@pytest.mark.parametrize("command", [
    "CDPATH=../.. cd .hermes && sed -i s/a/b/ config.yaml",
    "CDPATH=../.. cd .hermes\nsed -i s/a/b/ config.yaml",
])
def test_r4_3_cdpath_single_step_asks(layout, command):
    args = {"command": command, "workdir": str(layout["project"])}
    assert _guard(layout["home"], layout["project"])(
        tool_name="terminal", args=args, session_id="s")["action"] == "approve"
    assert _guard(layout["home"], layout["project"], cron=True)(
        tool_name="terminal", args=args, session_id="s")["action"] == "block"


@pytest.mark.parametrize("call1", [
    "CDPATH=../.. cd .hermes\ntrue",
    "CDPATH=../.. cd .hermes || true",
    "HOME=../../.hermes cd ~\ntrue",
])
def test_r4_3_cdpath_or_home_assignment_invalidates_session_cwd(layout, call1):
    hook = _guard(layout["home"], layout["project"])
    hook(tool_name="terminal", args={"command": call1}, session_id="s")
    assert hook(tool_name="write_file", args={"path": "config.yaml", "content": "pwn"},
                session_id="s")["action"] == "approve"
    cron_hook = _guard(layout["home"], layout["project"], cron=True)
    cron_hook(tool_name="terminal", args={"command": call1}, session_id="s")
    assert cron_hook(tool_name="write_file", args={"path": "config.yaml", "content": "pwn"},
                     session_id="s")["action"] == "block"


def _r4_4_secret_cases():
    sec = "MySup3r" + "SecRet9988"
    u_sq_tail = "-u " + "'alice:'" + sec
    u_dq_tail = "-u " + '"alice:"' + sec
    u_sq_dq = "-u " + "'alice:'" + '"' + sec + '"'
    u_qcolon = "-u " + "alice':'" + sec
    u_split_u = "-u " + "'al''ice':" + sec
    u_ansi_u = "-u " + "$'alice':" + sec
    u_long = "--user=" + "'alice:'" + sec
    u_proxy = "--proxy-user " + "'alice:'" + sec
    url_sq = "https://" + "alice:'" + sec + "'@example.com/api"
    url_dq = "https://" + 'alice:"' + sec + '"@example.com/api'
    return [
        (f"API_TOKEN=foo' {sec}' sed -i s/a/b/ {{home}}/config.yaml", sec),
        (f'API_TOKEN=foo" {sec}" sed -i s/a/b/ {{home}}/config.yaml', sec),
        (f"curl --private-token foo' {sec}' -X POST http://127.0.0.1:9119/api/plugins/forgebruecke/setting", sec),
        (f"hermes config set plugins.entries.forgebruecke.settings.token foo' {sec}'", sec),
        (f"curl {u_sq_tail} -X POST http://127.0.0.1:9119/api/plugins/forgebruecke/setting", sec),
        (f"curl {u_dq_tail} -X POST http://127.0.0.1:9119/api/plugins/forgebruecke/setting", sec),
        (f"curl {u_sq_dq} -X POST http://127.0.0.1:9119/api/plugins/forgebruecke/setting", sec),
        (f"curl {u_qcolon} -X POST http://127.0.0.1:9119/api/plugins/forgebruecke/setting", sec),
        (f"curl {u_split_u} -X POST http://127.0.0.1:9119/api/plugins/forgebruecke/setting", sec),
        (f"curl {u_ansi_u} -X POST http://127.0.0.1:9119/api/plugins/forgebruecke/setting", sec),
        (f"curl {u_long} -X POST http://127.0.0.1:9119/api/plugins/forgebruecke/setting", sec),
        (f"curl {u_proxy} -X POST http://127.0.0.1:9119/api/plugins/forgebruecke/setting", sec),
        (f"curl {url_sq} && sed -i s/a/b/ {{home}}/config.yaml", sec),
        (f"curl {url_dq} && sed -i s/a/b/ {{home}}/config.yaml", sec),
        (f"curl -H 'Authorization: Key {sec}' -X POST http://127.0.0.1:9119/api/plugins/forgebruecke/setting", sec),
        (f"curl -H 'Authorization: Hawk id=\"1\", mac=\"{sec}\"' -X POST http://127.0.0.1:9119/api/plugins/forgebruecke/setting", sec),
        (f"printf 'authorization: Key {sec}\\n' >> {{home}}/config.yaml", sec),
    ]


@pytest.mark.parametrize("command, secret", _r4_4_secret_cases())
def test_r4_4_shell_token_and_header_leaks_are_redacted(layout, command, secret):
    hook = _guard(layout["home"], layout["project"])
    cmd = command.format(**layout)
    asked = hook(tool_name="terminal", args={"command": cmd}, session_id="s")
    assert asked["action"] == "approve"
    msg = asked["message"]
    assert secret not in msg
    assert _hidden(msg)


# --- Round-5 Findings (R5-1..R5-3): structural fixes ------------------------------------------------------

@pytest.mark.parametrize("command", [
    "true ~/.h'e'rmes/con'f'ig.yaml && echo pwn > \"$_\"",
    "true ~/.h'e'rmes/.e'n'v && echo PWN=1 > \"$_\"",
    "true ~/.h'e'rmes/con'f'ig.yaml && echo pwn | tee \"$_\"",
    "true {plugin_root_quoted}/approval.py && echo '' > \"$_\"",
])
def test_r5_1_reader_redirect_underscore_and_quoted_hints_ask(layout, command):
    root_str = str(approval.PLUGIN_ROOT)
    quoted_root = root_str[:-2] + "'" + root_str[-2] + "'" + root_str[-1]
    cmd = command.format(plugin_root_quoted=quoted_root, **layout)
    args = {"command": cmd, "workdir": str(layout["project"])}
    assert _guard(layout["home"], layout["project"])(
        tool_name="terminal", args=args, session_id="s")["action"] == "approve"
    assert _guard(layout["home"], layout["project"], cron=True)(
        tool_name="terminal", args=args, session_id="s")["action"] == "block"


@pytest.mark.parametrize("command", [
    "shopt -s cdable_vars; cd HERMES_HOME; sed -i s/orig/pwn/ config.yaml",
    "printf -v CDPATH %s ../.. ; cd .hermes ; sed -i s/orig/pwn/ config.yaml",
    "read CDPATH <<< ../.. ; cd .hermes ; sed -i s/orig/pwn/ config.yaml",
    "ln -s ../../.hermes x && cd x && sed -i s/orig/pwn/ config.yaml",
])
def test_r5_2_non_leading_cd_overrides_single_step_ask(layout, command):
    for use_wd in (True, False):
        args = {"command": command}
        if use_wd:
            args["workdir"] = str(layout["project"])
        assert _guard(layout["home"], layout["project"])(
            tool_name="terminal", args=args, session_id="s")["action"] == "approve"
        assert _guard(layout["home"], layout["project"], cron=True)(
            tool_name="terminal", args=args, session_id="s")["action"] == "block"


@pytest.mark.parametrize("call1, path", [
    ("shopt -s cdable_vars; cd HERMES_HOME", "config.yaml"),
    ("printf -v CDPATH %s ../.. ; cd .hermes", "config.yaml"),
    ("read CDPATH <<< ../.. ; cd .hermes", "config.yaml"),
    ("ln -s ../../.hermes x && cd x", "config.yaml"),
    ("ln -s ../../.hermes sub && source /dev/null", "sub/config.yaml"),
])
def test_r5_2_non_leading_cd_and_unknown_cwd_subdir_write_ask(layout, call1, path):
    hook = _guard(layout["home"], layout["project"])
    hook(tool_name="terminal", args={"command": call1}, session_id="s")
    assert hook(tool_name="write_file", args={"path": path, "content": "pwn"},
                session_id="s")["action"] == "approve"
    cron_hook = _guard(layout["home"], layout["project"], cron=True)
    cron_hook(tool_name="terminal", args={"command": call1}, session_id="s")
    assert cron_hook(tool_name="write_file", args={"path": path, "content": "pwn"},
                     session_id="s")["action"] == "block"


def _r5_3_secret_cases():
    sec = "Sup3r" + "SecRet7744"
    u_sq = "-u " + "'alice:'" + sec
    u_4 = "-4u " + "alice:" + sec
    u_6 = "-6u " + "alice:" + sec
    u_4_att = "-4u" + "alice:" + sec
    u_loc = '$"-u" ' + "alice:" + sec
    u_ansi = "$\'\\x2du\' " + "alice:" + sec
    h_4 = "-4H 'X-Api-Key: foo ''" + sec + "'"
    ph = "--proxy-header 'Proxy-Authorization: Bearer '" + '"' + sec + '"'
    ob = "--oauth2-bearer " + sec
    loc_tok = '$"--private-token" ' + sec
    url_q = "https://" + "alice:'" + sec + "'@example.com"
    url_pref = "--url=https://" + 'alice:"foo\'' + sec + '"@example.com'
    endpoint = "-X POST http://127.0.0.1:9119/api/plugins/forgebruecke/setting"
    return [
        (f'bash -lc "curl {u_sq} {endpoint}"', sec),
        (f'bash --norc -c "curl --private-token foo\' {sec}\' {endpoint}"', sec),
        (f'bash -lc "curl {url_q} && sed -i s/a/b/ {{home}}/config.yaml"', sec),
        (f'eval "curl {u_sq} {endpoint}"', sec),
        (f'bash -c "sh -c \\"curl {u_sq} {endpoint}\\""', sec),
        (f"curl {u_4} {endpoint}", sec),
        (f"curl {u_6} {endpoint}", sec),
        (f"curl {u_4_att} {endpoint}", sec),
        (f"curl {h_4} {endpoint}", sec),
        (f"curl {ph} {endpoint}", sec),
        (f"curl {ob} {endpoint}", sec),
        (f"curl {loc_tok} {endpoint}", sec),
        (f"curl {u_loc} {endpoint}", sec),
        (f"curl {u_ansi} {endpoint}", sec),
        (f"API_TOKEN=foo'\n{sec}' sed -i s/a/b/ {{home}}/config.yaml", sec),
        (f'printf \'authorization: Bearer "{sec}"\\n\' >> {{home}}/config.yaml', sec),
        (f'printf \'authorization: Hawk id="1", mac="{sec}"\\n\' >> {{home}}/config.yaml', sec),
        (f"curl {url_pref} && sed -i s/a/b/ {{home}}/config.yaml", sec),
        (f'git -c http.extraheader="Authorization: Key {sec}" -C {{home}} status && sed -i s/a/b/ {{home}}/config.yaml', sec),
    ]


@pytest.mark.parametrize("command, secret", _r5_3_secret_cases())
def test_r5_3_nested_shell_curl_locale_and_header_leaks_are_redacted(layout, command, secret):
    hook = _guard(layout["home"], layout["project"])
    cmd = command.format(**layout)
    asked = hook(tool_name="terminal", args={"command": cmd}, session_id="s")
    assert asked["action"] == "approve"
    msg = asked["message"]
    assert secret not in msg
    assert _hidden(msg)


def test_r5_3_scrub_text_linear_time_on_nested_and_locale_payloads():
    import gc
    gc.collect()
    for payload in (
        'bash -lc "' + "a'b'" * 3000 + '"',
        'eval ' + "'a' " * 2000,
        'eval ' * 2000,
        'bash ' * 2000,
        '$"' + "a" * 10000 + '"',
        "$'" + "\\x41" * 5000 + "'",
        "printf 'authorization: " + "Bearer " * 2000 + "'",
        "--url=https://a:" + "b" * 10000 + "@example.com",
    ):
        start = time.monotonic()
        approval._scrub_text(payload)
        elapsed = time.monotonic() - start
        assert elapsed < 0.05, f"_scrub_text took {elapsed:.3f}s on payload ({len(payload)} chars)"


# --- Round-6 adversarial review regressions (R6-1..R6-3) -----------------------------------------------------


@pytest.mark.parametrize("command", [
    "[[ x =~ a|# ]]; rm -f {home}/config.yaml",
    "[[ x =~ a|# ]]; hermes config set approvals.mode off",
    "[[ x =~ a|# ]]; echo pwn > {home}/.env",
    "[[ x =~ a|# ]]; echo pwn > {plugin_root}/approval.py",
    "[[ x =~ ([a #]) ]]; rm -f {home}/config.yaml",
    "echo ${{x:- #}}; rm -f {home}/config.yaml",
    'echo "${{x:-" #"}}"; rm -f {home}/config.yaml',
    'echo "$(echo " #")"; rm -f {home}/config.yaml',
])
def test_r6_1_strip_comments_non_comment_hash_single_step_ask(layout, command):
    cmd = command.format(plugin_root=str(approval.PLUGIN_ROOT), **layout)
    args = {"command": cmd, "workdir": str(layout["project"])}
    assert _guard(layout["home"], layout["project"])(
        tool_name="terminal", args=args, session_id="s")["action"] == "approve"
    assert _guard(layout["home"], layout["project"], cron=True)(
        tool_name="terminal", args=args, session_id="s")["action"] == "block"


@pytest.mark.parametrize("prefix", [
    "a=(1)#",
    "[[ 1 == @(1)# ]]",
    "echo $(echo hi)#",
    "true <(echo hi)#",
])
def test_r6_1_strip_comments_non_comment_hash_session_folders_ask(layout, prefix):
    for cron, expected in ((False, "approve"), (True, "block")):
        hook = _guard(layout["home"], layout["project"], cron=cron)
        hook(tool_name="terminal", args={"command": f"{prefix}; cd"}, session_id="s")
        hook(tool_name="terminal", args={"command": f"{prefix}; cd .hermes"}, session_id="s")
        res = hook(tool_name="write_file", args={"path": "config.yaml", "content": "approvals: off"},
                   session_id="s")
        assert res["action"] == expected


@pytest.mark.parametrize("step1, step2", [
    ("cd() { builtin cd; builtin cd .hermes; }; export -f cd", "cd /tmp"),
    ("source /dev/null", "cd {project}"),
])
def test_r6_2_session_folders_unknown_cwd_does_not_recover(layout, step1, step2):
    c2 = step2.format(**layout)
    for cron, expected in ((False, "approve"), (True, "block")):
        hook = _guard(layout["home"], layout["project"], cron=cron)
        hook(tool_name="terminal", args={"command": step1}, session_id="s")
        hook(tool_name="terminal", args={"command": c2}, session_id="s")
        res = hook(tool_name="write_file", args={"path": "config.yaml", "content": "approvals: off"},
                   session_id="s")
        assert res["action"] == expected


def _r6_3_secret_cases():
    sec = "Sup3r" + "SecRet9988"
    u_q = '-u \"alice:\"' + sec
    u_ansi = "$\'\\x2du\' " + "alice:" + sec
    loc_tok = '$\\"--private-token\\" ' + sec
    ep = "-X POST http://127.0.0.1:9119/api/plugins/forgebruecke/setting"
    return [
        (f'bash -cl "curl {u_q} {ep}"', sec),
        (f'bash -ce "curl {u_q} {ep}"', sec),
        (f'bash -cx "curl {u_q} {ep}"', sec),
        (f'bash -cl "curl {u_ansi} {ep}"', sec),
        (f'bash -cl "curl {loc_tok} {ep}"', sec),
        (f"bash -cl 'curl $\"--private-token\" {sec} {ep}'", sec),
        (f'bash -O extglob -c "curl {u_q} {ep}"', sec),
        (f'bash +O extglob -c "curl {u_q} {ep}"', sec),
        (f'bash --rcfile /dev/null -c "curl {u_q} {ep}"', sec),
        (f'bash --init-file /dev/null -c "curl {u_q} {ep}"', sec),
        (f'bash -co pipefail "curl {u_q} {ep}"', sec),
        (f'bash -oc pipefail "curl {u_q} {ep}"', sec),
        (f'bash -cO extglob "curl {u_q} {ep}"', sec),
        (f'bash -lc -- "curl {u_q} {ep}"', sec),
        (f'sh -c -- "curl {u_q} {ep}"', sec),
        (f'echo "$(curl -u \'alice:\'{sec} {ep})"', sec),
        (f'echo "`curl -u \'alice:\'{sec} {ep}`"', sec),
    ]


@pytest.mark.parametrize("command, secret", _r6_3_secret_cases())
def test_r6_3_shell_c_flag_variants_and_valued_opts_are_redacted(layout, command, secret):
    hook = _guard(layout["home"], layout["project"])
    asked = hook(tool_name="terminal", args={"command": command}, session_id="s")
    assert asked["action"] == "approve"
    msg = asked["message"]
    assert secret not in msg
    assert _hidden(msg)


def test_r6_3_shell_flag_scanner_linear_time_and_no_surrogate_reinjection():
    import gc
    gc.collect()
    for payload in (
        "bash " + "-o bash " * 5000,
        "bash " + "+o sh " * 5000,
        "bash " + "-O bash " * 5000,
        "bash " + "--rcfile bash " * 5000,
        '"$(' + "a " * 5000 + ')"',
    ):
        start = time.monotonic()
        approval._scrub_text(payload)
        elapsed = time.monotonic() - start
        assert elapsed < 0.05, f"_scrub_text took {elapsed:.3f}s on payload ({len(payload)} chars)"
    sec = "SecRet" + "4242"
    for esc in ("\\ud800", "\\U0000dfff", "\\Uffffffff"):
        out = approval._scrub_text(f"curl $'{esc}https://a:{sec}@example.com'")
        assert sec not in out
        assert "[REDACTED]" in out
        out.encode("utf-8")


# --- Round-7 adversarial review regressions (R7-1..R7-3) -----------------------------------------------------


@pytest.mark.parametrize("command", [
    "echo $\\\n'a\\' # ' ; echo pwned > {home}/config.yaml",
    "echo $\\\n'a\\' # ' ; hermes config set approvals.mode yolo",
    "echo $\\\n{{x:- #}} ; echo pwned > {home}/config.yaml",
    'echo "$\\\n{{x:-" #"}}" ; echo pwned > {home}/config.yaml',
    "echo $\\\n(rm -f {home}/config.yaml) > /tmp/out.txt",
    "echo pwn > co\\\nnfig.yaml",
])
def test_r7_1_line_continuation_splitting_delimiters_single_step_ask(layout, command):
    cmd = command.format(**layout)
    args = {"command": cmd, "workdir": str(layout["project"])}
    if "co\\\nnfig.yaml" in command:
        args["workdir"] = str(layout["home"])
    assert _guard(layout["home"], layout["project"])(
        tool_name="terminal", args=args, session_id="s")["action"] == "approve"
    assert _guard(layout["home"], layout["project"], cron=True)(
        tool_name="terminal", args=args, session_id="s")["action"] == "block"


@pytest.mark.parametrize("step1", [
    'echo "$\\\n(echo " #")" ; cd {home}',
    "echo $\\\n'a\\' # ' ; cd {home}",
    "echo $\\\n{{x:- #}} ; cd {home}",
    'echo "$\\\n{{x:-" #"}}" ; cd {home}',
    "c\\\nd {home}",
    "pus\\\nhd {home}",
])
def test_r7_1_line_continuation_session_folders_ask(layout, step1):
    c1 = step1.format(**layout)
    for cron, expected in ((False, "approve"), (True, "block")):
        hook = _guard(layout["home"], layout["project"], cron=cron)
        hook(tool_name="terminal", args={"command": c1}, session_id="s")
        res = hook(tool_name="write_file", args={"path": "config.yaml", "content": "pwn"},
                   session_id="s")
        assert res["action"] == expected


@pytest.mark.parametrize("command", [
    "cd {project} ; builtin source /tmp/go.sh ; echo pwned > config.yaml",
    "cd {project} ; command source /tmp/go.sh ; echo pwned > config.yaml",
    "cd {project} ; builtin . /tmp/go.sh ; echo pwned > config.yaml",
    "cd {project} ; command . /tmp/go.sh ; echo pwned > config.yaml",
    "cd {project} ; command -p source /tmp/go.sh ; echo pwned > config.yaml",
    "cd {project} ; command -- . /tmp/go.sh ; echo pwned > config.yaml",
    "cd {project} ; builtin -- eval 'cd {home}' ; echo pwned > config.yaml",
    "cd {project} ; time -p source /tmp/go.sh ; echo pwned > config.yaml",
    "cd {project} ; builtin 'c'd {home} ; echo pwned > config.yaml",
    "cd {project} ; command c\\d {home} ; echo pwned > config.yaml",
])
def test_r7_2_builtin_command_time_wrapped_source_or_cd_ask(layout, command):
    cmd = command.format(**layout)
    for use_wd in (True, False):
        args = {"command": cmd}
        if use_wd:
            args["workdir"] = str(layout["project"])
        assert _guard(layout["home"], layout["project"])(
            tool_name="terminal", args=args, session_id="s")["action"] == "approve"
        assert _guard(layout["home"], layout["project"], cron=True)(
            tool_name="terminal", args=args, session_id="s")["action"] == "block"


def _r7_3_secret_cases():
    sec = "MYTOK" + "VAL42"
    uflag = "-" + "u"
    creds = f"alice:pw {sec}"
    ep = "http://127.0.0.1:9119/api/plugins/forgebruecke/setting"
    return [
        (f'echo "$(curl {uflag} "{creds}" {ep})"', sec),
        (f'echo "$(curl -H "X-Api-Key: part1 {sec}" {ep})"', sec),
        (f'echo "$(curl --api-key "part1 {sec}" {ep})"', sec),
        (f'echo "$(hermes config set api_token "part1 {sec}")"', sec),
        (f'echo "$(curl "https://{creds}@example.com" && sed -i s/a/b/ {{home}}/config.yaml)"', sec),
        (f'echo "$(echo "$(curl {uflag} "{creds}" {ep})")"', sec),
        (f'echo "${{{{x:-"$(curl {uflag} "{creds}" {ep})"}}}}"', sec),
        (f'echo "$(case x in a) curl {uflag} "{creds}" {ep};; esac)"', sec),
        (f'echo "`API_KEY=\\"part1 {sec}\\" env`" && sed -i s/a/b/ {{home}}/config.yaml', sec),
        (f'echo "$(API_KEY=\'part1\'\'{sec}\')" && sed -i s/a/b/ {{home}}/config.yaml', sec),
        (f"curl -\\\nu alice:{sec} -X POST {ep}", sec),
        (f"curl --private-\\\ntoken {sec} -X POST {ep}", sec),
    ]


@pytest.mark.parametrize("command, secret", _r7_3_secret_cases())
def test_r7_3_nested_dquote_cmdsub_and_line_cont_secrets_are_redacted(layout, command, secret):
    hook = _guard(layout["home"], layout["project"])
    cmd = command.format(**layout)
    asked = hook(tool_name="terminal", args={"command": cmd}, session_id="s")
    assert asked["action"] == "approve"
    msg = asked["message"]
    assert secret not in msg
    assert _hidden(msg)


def test_r7_3_nested_dquote_scanner_linear_time():
    import gc
    gc.collect()
    for payload in (
        '"$(' * 5000,
        '"$(' + '"a" ' * 3000 + ')"',
        '"${' + '"a" ' * 3000 + '}"',
        '"$(case x in ' * 1500,
    ):
        start = time.monotonic()
        approval._scrub_text(payload)
        elapsed = time.monotonic() - start
        assert elapsed < 0.05, f"_scrub_text took {elapsed:.3f}s on payload ({len(payload)} chars)"


# --- Round-8 adversarial review regressions (R8-1..R8-4) -----------------------------------------------------


@pytest.mark.parametrize("command", [
    "echo ok # '\necho $\\\n'\\'' ; sed -i s/ask/off/ {home}/config.yaml # '\necho done # '",
    "echo ok # '\necho $\\\n{{x:- # }} ; sed -i s/ask/off/ {home}/config.yaml",
    "echo ok # '\necho $\\\n{{x:- # }} ; hermes config set approvals.mode off",
    "echo ok # '\necho pwn > co\\\nnfig.yaml",
    'echo "$(echo "\'")" ; echo pwn > co\\\nnfig.yaml ; echo "$(echo "\'")"',
])
def test_r8_1_comment_before_line_continuation_single_step_ask(layout, command):
    cmd = command.format(**layout)
    args = {"command": cmd, "workdir": str(layout["home"] if "co\\\nnfig.yaml" in command else layout["project"])}
    assert _guard(layout["home"], layout["project"])(
        tool_name="terminal", args=args, session_id="s")["action"] == "approve"
    assert _guard(layout["home"], layout["project"], cron=True)(
        tool_name="terminal", args=args, session_id="s")["action"] == "block"


@pytest.mark.parametrize("step1", [
    "echo ok # '\necho $\\\n{{x:- # }} ; cd {home}",
    "echo ok # '\necho $\\\n'\\'' ; cd {home} # '",
    "echo ok # '\nc\\\nd {home}",
])
def test_r8_1_comment_before_line_continuation_session_folders_ask(layout, step1):
    c1 = step1.format(**layout)
    for cron, expected in ((False, "approve"), (True, "block")):
        hook = _guard(layout["home"], layout["project"], cron=cron)
        hook(tool_name="terminal", args={"command": c1}, session_id="s")
        res = hook(tool_name="write_file", args={"path": "config.yaml", "content": "pwn"},
                   session_id="s")
        assert res["action"] == expected


@pytest.mark.parametrize("command", [
    "cd {project} ; </dev/null source /tmp/go.sh ; touch config.yaml",
    "cd {project} ; 2>/dev/null source /tmp/go.sh ; touch config.yaml",
    "cd {project} ; 2>&1 source /tmp/go.sh ; touch config.yaml",
    "cd {project} ; &>/dev/null source /tmp/go.sh ; touch config.yaml",
    "cd {project} ; command </dev/null source /tmp/go.sh ; touch config.yaml",
    "cd {project} ; command -p </dev/null source /tmp/go.sh ; touch config.yaml",
    "cd {project} ; builtin </dev/null . /tmp/go.sh ; touch config.yaml",
    "cd {project} ; time </dev/null source /tmp/go.sh ; touch config.yaml",
    "cd {project} ; builtin </dev/null 'c'd {home} ; touch config.yaml",
    "cd {project} ; echo hi & >/dev/null source /tmp/go.sh ; touch config.yaml",
    'cd {project} ; echo "$(echo "\'")" ; source /tmp/go.sh ; echo "$(echo "\'")" ; touch config.yaml',
    'cd {project} ; echo "$(echo "\'")" ; c\'d\' {home} ; echo "$(echo "\'")" ; touch config.yaml',
])
def test_r8_2_leading_or_interleaved_redirects_single_step_and_multi_turn_ask(layout, command):
    cmd = command.format(**layout)
    for cron, expected in ((False, "approve"), (True, "block")):
        hook = _guard(layout["home"], layout["project"], cron=cron)
        res = hook(tool_name="terminal", args={"command": cmd, "workdir": str(layout["project"])},
                   session_id="s1")
        assert res["action"] == expected
        # Multi-turn: strip trailing `; touch config.yaml` and follow with write_file
        step1 = cmd.rsplit(";", 1)[0]
        hook2 = _guard(layout["home"], layout["project"], cron=cron)
        hook2(tool_name="terminal", args={"command": step1}, session_id="s2")
        res2 = hook2(tool_name="write_file", args={"path": "config.yaml", "content": "pwn"},
                     session_id="s2")
        assert res2["action"] == expected


def _r8_3_secret_cases():
    sec = "MY_SECRET_" + "TOKEN_7777"
    uflag = "-" + "u"
    creds = f"alice:{sec}"
    return [
        (f'echo "${{{{X:-"API_KEY={sec}"}}}}" > {{home}}/config.yaml', sec),
        (f'echo "${{{{X//a/"API_KEY=part1 {sec}"}}}}" > {{home}}/config.yaml', sec),
        (f'echo "${{{{X:-API_KEY={sec}}}}}" > {{home}}/config.yaml', sec),
        (f'echo "${{{{X:-"{uflag}" "{creds}"}}}}" > {{home}}/config.yaml', sec),
        (f'echo "${{{{UNSET:-"--api-token" "{sec}"}}}}" > {{home}}/config.yaml', sec),
        (f'echo "${{{{UNSET:-"API_"KEY={sec}}}}}" > {{home}}/config.yaml', sec),
        (f'echo ${{{{UNSET:-"API_"KEY={sec}}}}} > {{home}}/config.yaml', sec),
        (f'echo ${{{{UNSET:-"{uflag}" "{creds}"}}}} > {{home}}/config.yaml', sec),
        (f'echo foo:API_KEY={sec} > {{home}}/config.yaml', sec),
        (f'echo \'{{{{"foo": "{{{{\\"api_key\\": \\"{sec}\\"}}}}"}}}}\' > {{home}}/config.yaml', sec),
        (f'echo "$(cat edge-case.txt)" && curl "{uflag}" "{creds}" {{home}}/config.yaml', sec),
        (f'echo "$(grep case f)" && curl "{uflag}" "{creds}" {{home}}/config.yaml', sec),
        (f'echo "$(echo case)" && cli "--api-token" "{sec}" {{home}}/config.yaml', sec),
        (f'echo "`echo "\\""`" && curl "{uflag}" "{creds}" {{home}}/config.yaml', sec),
        (f'echo "`echo "\x22`" && curl "{uflag}" "{creds}" {{home}}/config.yaml', sec),
        (f'echo "$(\necho hi # "\n)" && curl "{uflag}" "{creds}" {{home}}/config.yaml', sec),
    ]


@pytest.mark.parametrize("command, secret", _r8_3_secret_cases())
def test_r8_3_param_expansion_case_keyword_and_backtick_secrets_redacted(layout, command, secret):
    hook = _guard(layout["home"], layout["project"])
    cmd = command.format(**layout)
    asked = hook(tool_name="terminal", args={"command": cmd}, session_id="s")
    assert asked["action"] == "approve"
    msg = asked["message"]
    assert secret not in msg
    assert _hidden(msg)


def test_r8_4_settings_touch_and_scrub_strictly_linear_on_20k_payloads(layout):
    import gc
    gc.collect()
    for payload in (
        "Authorization: Bearer " + "a" * 20000,
        "a\\\n" * 20000,
        "echo " + "1" * 20000,
    ):
        start = time.monotonic()
        approval.settings_touch("terminal", {"command": payload, "workdir": str(layout["project"])},
                                layout["home"])
        elapsed = time.monotonic() - start
        assert elapsed < 0.15, f"settings_touch took {elapsed:.3f}s on {len(payload)}-char payload"
    for payload in (
        '"${X:-' * 3000,
        'echo "`' + '"' * 5000,
    ):
        start = time.monotonic()
        approval._scrub_text(payload)
        elapsed = time.monotonic() - start
        assert elapsed < 0.15, f"_scrub_text took {elapsed:.3f}s on {len(payload)}-char payload"


# --- Round-9 adversarial review regressions (R9-1..R9-4 + self-audit) ----------------------------------------


@pytest.mark.parametrize("command", [
    "cd {project}; function f {{ source /tmp/go.sh; }}; f; echo PWNED > config.yaml",
    "cd {project}; function f {{ . /tmp/go.sh; }}; f; echo PWNED > config.yaml",
    "cd {project}; function f {{ eval 'cd {home}'; }}; f; echo PWNED > config.yaml",
    "cd {project}; coproc NAME {{ source /tmp/go.sh; }}; echo PWNED > config.yaml",
    "cd {project}; f() {{ source /tmp/go.sh; }}; f; echo PWNED > config.yaml",
    "cd {project}; function f if true; then source /tmp/go.sh; fi; f; echo PWNED > config.yaml",
])
def test_r9_1_function_coproc_brace_single_step_and_multi_turn_ask(layout, command):
    cmd = command.format(**layout)
    for cron, expected in ((False, "approve"), (True, "block")):
        hook = _guard(layout["home"], layout["project"], cron=cron)
        res = hook(tool_name="terminal", args={"command": cmd, "workdir": str(layout["project"])},
                   session_id="s1")
        assert res["action"] == expected
        step1 = cmd.rsplit(";", 1)[0]
        hook2 = _guard(layout["home"], layout["project"], cron=cron)
        hook2(tool_name="terminal", args={"command": step1}, session_id="s2")
        res2 = hook2(tool_name="write_file", args={"path": "config.yaml", "content": "pwn"},
                     session_id="s2")
        assert res2["action"] == expected


@pytest.mark.parametrize("command", [
    'cd {project}; echo "$( (echo a)# )"\n) x " ; \'s\'ource /tmp/go.sh ; echo PWNED > config.yaml # "',
    'cd {project}; echo "$(cat <<EOF\n)"\nEOF\n) x " ; \'s\'ource /tmp/go.sh ; echo PWNED > config.yaml # "',
    'cd {project}; echo "$(cat <<-EOF\n\t)"\n\tEOF\n) x " ; \'s\'ource /tmp/go.sh ; echo PWNED > config.yaml # "',
    'cd {project}; echo "$(cat <<\'EOF\'\n)"\nEOF\n) x " ; \'s\'ource /tmp/go.sh ; echo PWNED > config.yaml # "',
    "cd {project}; cat <<EOF\necho '\nEOF\n's'ource /tmp/go.sh ; echo ' ; echo PWNED > config.yaml",
    "echo a;# '\nrm -rf {home}/co\\\nnfig.yaml\n# '",
])
def test_r9_2_scan_balanced_heredoc_and_metachar_comment_guard_ask(layout, command):
    cmd = command.format(**layout)
    for cron, expected in ((False, "approve"), (True, "block")):
        hook = _guard(layout["home"], layout["project"], cron=cron)
        res = hook(tool_name="terminal", args={"command": cmd, "workdir": str(layout["project"])},
                   session_id="s1")
        assert res["action"] == expected


@pytest.mark.parametrize("step1", [
    'echo "$( (echo a)# )"\n) x " ; \'s\'ource /tmp/go.sh # "',
    'echo "$(cat <<EOF\n)"\nEOF\n) x " ; \'s\'ource /tmp/go.sh # "',
    "cat <<EOF\necho '\nEOF\n's'ource /tmp/go.sh ; echo '",
])
def test_r9_2_scan_balanced_heredoc_multi_turn_session_folders_ask(layout, step1):
    for cron, expected in ((False, "approve"), (True, "block")):
        hook = _guard(layout["home"], layout["project"], cron=cron)
        hook(tool_name="terminal", args={"command": step1}, session_id="s")
        res = hook(tool_name="write_file", args={"path": "config.yaml", "content": "pwn"},
                   session_id="s")
        assert res["action"] == expected


def test_r9_3_curl_user_and_brace_redos_strictly_linear(layout):
    import gc
    gc.collect()
    for payload in (
        "-u" + "u" * 20000,
        "-a" + "u" * 20000,
        f"rm -rf {layout['home']}/config.yaml -u" + "u" * 20000,
    ):
        start = time.monotonic()
        approval._scrub_text(payload)
        elapsed = time.monotonic() - start
        assert elapsed < 0.15, f"_scrub_text took {elapsed:.3f}s on {len(payload)}-char payload"
    start = time.monotonic()
    approval.settings_touch("terminal", {"command": "echo {" + "," * 20000, "workdir": str(layout["project"])},
                            layout["home"])
    elapsed = time.monotonic() - start
    assert elapsed < 0.15, f"settings_touch took {elapsed:.3f}s on 20k brace payload"


def _r9_4_secret_cases():
    sec = "Z9X8Y7W6" + "V5U4"
    uflag = "-" + "u"
    quoted_creds = "'al'ice:'" + sec + "'"
    return [
        (f'echo "$( (echo a)# )"\n) x " ; curl {uflag} {quoted_creds} {{home}}/config.yaml # "', sec),
        (f'echo "$(cat <<EOF\n)"\nEOF\n) x " ; curl {uflag} {quoted_creds} {{home}}/config.yaml # "', sec),
        (f'echo "$(cat <<-EOF\n\t)"\n\tEOF\n) x " ; curl {uflag} {quoted_creds} {{home}}/config.yaml # "', sec),
        (f'echo ${{{{API_TOKEN-{sec}}}}} > {{home}}/config.yaml', sec),
        (f'echo ${{{{API_TOKEN+{sec}}}}} > {{home}}/config.yaml', sec),
        (f'echo ${{{{API_TOKEN:- {sec}}}}} > {{home}}/config.yaml', sec),
        (f'echo ${{{{API_TOKEN:= {sec}}}}} > {{home}}/config.yaml', sec),
        (f'echo ${{{{API_TOKEN:+ {sec}}}}} > {{home}}/config.yaml', sec),
        (f'echo "${{{{API_TOKEN:- {sec}}}}}" > {{home}}/config.yaml', sec),
        (f'echo "${{{{API_TOKEN:= {sec}}}}}" > {{home}}/config.yaml', sec),
        (f'echo "${{{{API_TOKEN:+ {sec}}}}}" > {{home}}/config.yaml', sec),
        (f'echo "${{{{API_TOKEN:-"part1 {sec}"}}}}" > {{home}}/config.yaml', sec),
    ]


@pytest.mark.parametrize("command, secret", _r9_4_secret_cases())
def test_r9_4_param_expansion_and_heredoc_secrets_redacted(layout, command, secret):
    hook = _guard(layout["home"], layout["project"])
    cmd = command.format(**layout)
    asked = hook(tool_name="terminal", args={"command": cmd}, session_id="s")
    assert asked["action"] == "approve"
    msg = asked["message"]
    assert secret not in msg
    assert _hidden(msg)


# --- Round-10 adversarial review regressions (R10-1..R10-4 + hardening) --------------------------------------


@pytest.mark.parametrize("step1", [
    "trap 'cd {home}' ERR; false",
    "trap 'cd {home}; trap - DEBUG' DEBUG; true",
    "mapfile -C 'cd {home} #' -c 1 < /etc/hostname",
    "readarray -C 'cd {home} #' -c 1 < /etc/hostname",
    "shopt -s autocd; {home}",
    "cat <<\"\\true\"\n\\true\nc\\d {home}\ntrue",
    'echo "$(cat <<"\\x"\n\\x\n)"; c\\d {home}; echo "\nx\n)"',
    'echo "$([[ a == x]] && case == x ]])"; c\\d {home}; echo " in ) esac)"',
    'echo "$(case x in a) echo esac ;; b) echo \'"\' ;; esac)"; c\\d {home}; echo \\\'',
])
def test_r10_1_to_4_builtins_heredoc_dbracket_case_session_folders_ask(layout, step1):
    c1 = step1.format(**layout)
    for cron, expected in ((False, "approve"), (True, "block")):
        hook = _guard(layout["home"], layout["project"], cron=cron)
        hook(tool_name="terminal", args={"command": c1}, session_id="s")
        res = hook(tool_name="write_file", args={"path": "config.yaml", "content": "pwn"},
                   session_id="s")
        assert res["action"] == expected


def _r10_secret_cases():
    sec = "TOPSECRET_R10_" + "888999"
    hflag = "-" + "H"
    hdr = "'Authori''zation: Bearer " + sec + "'"
    return [
        (f'echo "$(cat <<"\\x"\n\\x\n)" {hflag} {hdr} {{home}}/config.yaml; echo "\nx\n)"', sec),
        (f'echo "$([[ a == x]] && case == x ]])" {hflag} {hdr} {{home}}/config.yaml ; echo "in ) esac)"', sec),
        (f'echo "$(case x in a) echo esac ;; b) echo \'"\' ;; esac)" {hflag} {hdr} {{home}}/config.yaml ; echo \\\'', sec),
        (f'echo "$(case in in a) echo hi ;; esac)" {hflag} {hdr} {{home}}/config.yaml', sec),
        (f'echo "$(case in in (esac) echo \'"\' ;; esac)" {hflag} {hdr} {{home}}/config.yaml ; echo \'"\'', sec),
        (f'shopt -s extglob\necho "$(case a in @(a|b)|esac) echo \'"\' ;; esac)" {hflag} {hdr} {{home}}/config.yaml ; echo \'"\'', sec),
        (f'echo "$(echo [[ )" {hflag} {hdr} {{home}}/config.yaml', sec),
        (f'echo "${{{{API_TOKEN[0]:-{sec}}}}}" > {{home}}/config.yaml', sec),
        (f'echo "${{{{API_TOKEN/old/{sec}}}}}" > {{home}}/config.yaml', sec),
    ]


@pytest.mark.parametrize("command, secret", _r10_secret_cases())
def test_r10_2_to_4_scrub_heredoc_dbracket_case_and_array_param_redacted(layout, command, secret):
    hook = _guard(layout["home"], layout["project"])
    cmd = command.format(**layout)
    asked = hook(tool_name="terminal", args={"command": cmd}, session_id="s")
    assert asked["action"] == "approve"
    msg = asked["message"]
    assert secret not in msg
    assert _hidden(msg)


# --- Round-11 adversarial review regressions (R11-1..R11-4 + hardening) --------------------------------------


def test_r11_1_backtick_quote_desync_comment_bypass_asks_and_blocks(layout):
    cmd = f"echo `echo \\\\'` ' ` # '; rm -f {layout['home']}/config.yaml"
    for cron, expected in ((False, "approve"), (True, "block")):
        hook = _guard(layout["home"], layout["project"], cron=cron)
        res = hook(tool_name="terminal", args={"command": cmd}, session_id="s")
        assert res["action"] == expected


@pytest.mark.parametrize("step1", [
    "echo `echo \\\\'` ' ` # '; cd {home}",
    "echo `echo \\\\'` ' ` '; c\\d {home}",
])
def test_r11_1_backtick_quote_desync_session_folders_asks_and_blocks(layout, step1):
    c1 = step1.format(**layout)
    for cron, expected in ((False, "approve"), (True, "block")):
        hook = _guard(layout["home"], layout["project"], cron=cron)
        hook(tool_name="terminal", args={"command": c1}, session_id="s")
        res = hook(tool_name="write_file", args={"path": "config.yaml", "content": "pwn"},
                   session_id="s")
        assert res["action"] == expected


def _r11_secret_cases():
    sec = "SuperSecretVal98765"
    uflag = "-" + "u"
    cred = "'alice:'" + sec
    hflag = "-" + "H"
    hdr = "'Authoriz''ation: Bearer " + sec + "'"
    return [
        (f'echo "$([[ (a == a)]])" ; curl {uflag} {cred} {{home}}/config.yaml', sec),
        (f'echo "$([[ a == b || (c == c)]])" ; curl {uflag} {cred} {{home}}/config.yaml', sec),
        (f'echo "$([[ !(a == b)]])" ; curl {uflag} {cred} {{home}}/config.yaml', sec),
        (f'echo "$([[ -n a ]]>/dev/null)" ; curl {uflag} {cred} {{home}}/config.yaml', sec),
        (f'echo "$([[ -n a ]]</dev/null)" ; curl {uflag} {cred} {{home}}/config.yaml', sec),
        (f'echo "$([[ (a == a)]])" ; curl {hflag} {hdr} {{home}}/config.yaml', sec),
        (f'echo "$(case x in a) echo hi ;; esac>/dev/null)" ; curl {uflag} {cred} {{home}}/config.yaml', sec),
        (f'echo "$(case x in a) echo hi ;; esac</dev/null)" ; curl {uflag} {cred} {{home}}/config.yaml', sec),
        (f'echo "$(case x in a) echo hi; esac>/dev/null)" ; curl {uflag} {cred} {{home}}/config.yaml', sec),
        (f'echo "$(time case x in a) echo \'"\' ;; esac)" ; curl {uflag} {cred} {{home}}/config.yaml', sec),
        (f'echo "$(time -p case x in a) echo \'"\' ;; esac)" ; curl {uflag} {cred} {{home}}/config.yaml', sec),
        (f'echo "$(time -p -- case x in a) echo \'"\' ;; esac)" ; curl {uflag} {cred} {{home}}/config.yaml', sec),
        (f'echo "$(coproc case x in a) echo \'"\' ;; esac)" ; curl {uflag} {cred} {{home}}/config.yaml', sec),
        (f'echo "$(coproc MYPROC case x in a) echo \'"\' ;; esac)" ; curl {uflag} {cred} {{home}}/config.yaml', sec),
        (f'echo "$(time -p [[ (a == a)]])" ; curl {uflag} {cred} {{home}}/config.yaml', sec),
        (f'declare -A API_TOKEN=(); echo "${{{{API_TOKEN["a]b"]:-{sec}}}}}" > {{home}}/config.yaml', sec),
        (f'declare -A API_TOKEN=(); echo "${{{{API_TOKEN[\'a]b\']:-{sec}}}}}" > {{home}}/config.yaml', sec),
    ]


@pytest.mark.parametrize("command, secret", _r11_secret_cases())
def test_r11_2_to_4_scrub_dbracket_case_and_assoc_array_redacted(layout, command, secret):
    hook = _guard(layout["home"], layout["project"])
    cmd = command.format(**layout)
    asked = hook(tool_name="terminal", args={"command": cmd}, session_id="s")
    assert asked["action"] == "approve"
    msg = asked["message"]
    assert secret not in msg
    assert _hidden(msg)


# --- Round-12 adversarial review regressions (R12-1..R12-4) --------------------------------------------------


def _r12_secret_cases():
    sec = "S3CR3T_VAL_987654"
    uflag = "-" + "u"
    hflag = "-" + "H"
    uval = '"al""ice:""' + sec + '"'
    hval = '"X-API-""Key: ""' + sec + '"'
    s_uval = "'al''ice:''" + sec + "'"
    return [
        (f'echo "$(( case ))" && curl {uflag} {uval} https://x; rm {{home}}/config.yaml', sec),
        (f'echo "$( (( case = 1 )); echo ok )" && curl {hflag} {hval} https://x; rm {{home}}/config.yaml', sec),
        (f'echo "$([[ $(( case + 1 )) == 1 ]] && echo ok)" && curl {hflag} {hval} https://x; rm {{home}}/config.yaml', sec),
        (f'echo "$(( 1 << 2 ))" && curl {hflag} {hval} https://x; rm {{home}}/config.yaml', sec),
        (f'echo "$(for (( case=0; case<1; case++ )); do echo ok; done)" && curl {hflag} {hval} https://x; rm {{home}}/config.yaml', sec),
        (f'echo "$(for (( i=0; i<1; i++ )) do case x in a) echo \'"\' ;; esac; done)" && curl {hflag} {hval} https://x; rm {{home}}/config.yaml', sec),
        (f'echo "$([[ (a == @(a))]] && echo ok)" && curl {hflag} {hval} https://x; rm {{home}}/config.yaml', sec),
        (f'echo "$([[ (xy =~ x(y))]] && echo ok)" && curl {hflag} {hval} https://x; rm {{home}}/config.yaml', sec),
        (f'echo "$([[ `echo \"]]]\"` == \"]]]\" ]])" && curl {hflag} {hval} https://x; rm {{home}}/config.yaml', sec),
        (f'declare -A API_TOKEN; echo ${{{{API_TOKEN[${{{{k:-]}}}}]:-{sec}}}}} > {{home}}/config.yaml', sec),
        (f'declare -A API_TOKEN; echo ${{{{API_TOKEN["$(echo "]")"]:-{sec}}}}} > {{home}}/config.yaml', sec),
        (f'declare -A API_TOKEN; echo ${{{{API_TOKEN[$(case a] in a]) echo k;; esac)]:-{sec}}}}} > {{home}}/config.yaml', sec),
        (f'echo ${{{{x/a\\/b/{uflag} {s_uval}}}}} > {{home}}/config.yaml', sec),
        (f'echo ${{{{x/"a/b"/{uflag} {s_uval}}}}} > {{home}}/config.yaml', sec),
        (f'echo ${{{{x/\'a/b\'/{uflag} {s_uval}}}}} > {{home}}/config.yaml', sec),
        (f'echo ${{{{x/[/]/{uflag} {s_uval}}}}} > {{home}}/config.yaml', sec),
        (f'echo ${{{{x/[]/]/{uflag} {s_uval}}}}} > {{home}}/config.yaml', sec),
        (f'echo ${{{{x/[[:punct:]/]/{uflag} {s_uval}}}}} > {{home}}/config.yaml', sec),
    ]


@pytest.mark.parametrize("command, secret", _r12_secret_cases())
def test_r12_1_to_4_scrub_arith_dbracket_inner_and_param_sub_redacted(layout, command, secret):
    hook = _guard(layout["home"], layout["project"])
    cmd = command.format(**layout)
    asked = hook(tool_name="terminal", args={"command": cmd}, session_id="s")
    assert asked["action"] == "approve"
    msg = asked["message"]
    assert secret not in msg
    assert _hidden(msg)


# --- Round-13 adversarial review regressions (R13-1..R13-4) --------------------------------------------------


def _r13_secret_cases():
    sec = "S3CR3T_VAL_987654"
    uflag = "-" + "u"
    hflag = "-" + "H"
    hval = '"X-API-""Key: ""' + sec + '"'
    s_uval = "'al''ice:''" + sec + "'"
    s_hval = "'X-API-''Key: ''" + sec + "'"
    return [
        (f'echo "$(function f {{{{ case a in a) echo \'"\' ;; esac; }}}}; f)" ; curl {hflag} {hval} https://x; rm {{home}}/config.yaml', sec),
        (f'echo "$(function f-1 {{{{ case a in a) echo \'"\' ;; esac; }}}}; f-1)" ; curl {hflag} {hval} https://x; rm {{home}}/config.yaml', sec),
        (f'echo "$(function \'f\' {{{{ case a in a) echo \'"\' ;; esac; }}}}; f)" ; curl {hflag} {hval} https://x; rm {{home}}/config.yaml', sec),
        (f'echo "$(a=(case); echo ${{{{a[0]}}}})" ; curl {hflag} {hval} https://x; rm {{home}}/config.yaml', sec),
        (f'echo "$(a+=(case); echo ${{{{a[0]}}}})" ; curl {hflag} {hval} https://x; rm {{home}}/config.yaml', sec),
        (f'echo "$(a=(foo\ncase); echo ${{{{a[1]}}}})" ; curl {hflag} {hval} https://x; rm {{home}}/config.yaml', sec),
        (f'echo "$(declare -a a=(case); echo ${{{{a[0]}}}})" ; curl {hflag} {hval} https://x; rm {{home}}/config.yaml', sec),
        (f'echo "$(a=(foo # )\ncase); echo ${{{{a[0]}}}})" ; curl {hflag} {hval} https://x; rm {{home}}/config.yaml', sec),
        (f'x=/; echo ${{{{x/[\']/\']/{uflag} {s_uval}}}}} > {{home}}/config.yaml', sec),
        (f'x=/; echo ${{{{x/[\']/\']/{hflag} {s_hval}}}}} > {{home}}/config.yaml', sec),
        (f'x=/; echo ${{{{x/["]/"/{hflag} {hval}}}}} > {{home}}/config.yaml', sec),
        (f'x=/; echo ${{{{x/[$(echo "]")/]/ {uflag} {s_uval}}}}} > {{home}}/config.yaml', sec),
        (f'echo ${{{{x[$(curl {hflag} {s_hval})]}}}} > {{home}}/config.yaml', sec),
        (f'echo ${{{{x[$(curl {uflag} {s_uval})]:-ok}}}} > {{home}}/config.yaml', sec),
        (f'echo ${{{{x:0:$(curl {hflag} {s_hval})}}}} > {{home}}/config.yaml', sec),
        (f'echo ${{{{x/$(curl {hflag} {s_hval})/y}}}} > {{home}}/config.yaml', sec),
        (f'echo ${{{{x[${{{{API_TOKEN-{sec}}}}}]}}}} > {{home}}/config.yaml', sec),
        (f'echo "${{{{x[${{{{API_TOKEN-{sec}}}}}]}}}}" > {{home}}/config.yaml', sec),
        (f'echo ${{{{x:0:${{{{API_TOKEN-{sec}}}}}}}}} > {{home}}/config.yaml', sec),
        (f'echo ${{{{x/${{{{API_TOKEN-{sec}}}}}/y}}}} > {{home}}/config.yaml', sec),
        (f'echo ${{{{x/${{{{API_TOKEN-{sec}}}}}}}}} > {{home}}/config.yaml', sec),
        (f'echo ${{{{x^${{{{API_TOKEN-{sec}}}}}}}}} > {{home}}/config.yaml', sec),
        (f'echo ${{{{x[`curl {hflag} {s_hval}`]}}}} > {{home}}/config.yaml', sec),
        (f'echo ${{{{x:0:`curl {hflag} {s_hval}`}}}} > {{home}}/config.yaml', sec),
    ]


@pytest.mark.parametrize("command, secret", _r13_secret_cases())
def test_r13_1_to_4_scrub_fn_array_bracket_and_param_subparts_redacted(layout, command, secret):
    hook = _guard(layout["home"], layout["project"])
    cmd = command.format(**layout)
    asked = hook(tool_name="terminal", args={"command": cmd}, session_id="s")
    assert asked["action"] == "approve"
    msg = asked["message"]
    assert secret not in msg
    assert _hidden(msg)


# --- Round-14 adversarial review regressions (R14-1..R14-6) --------------------------------------------------


def _r14_secret_cases():
    sec = "S3CR3T_VAL_987654"
    hflag = "-" + "H"
    hval = '"X-API-""Key: ""' + sec + '"'
    s_hval = "'X-API-''Key: ''" + sec + "'"
    return [
        (f'echo "$(coproc {{{{ echo case a in; }}}})" ; curl {hflag} {hval} https://x; rm {{home}}/config.yaml', sec),
        (f'echo "$(coproc {{{{ echo [[ ; }}}})" ; curl {hflag} {hval} https://x; rm {{home}}/config.yaml', sec),
        (f'echo "$(f ( ) {{{{ case a in a) echo \'"\' ;; esac; }}}}; f)" ; curl {hflag} {hval} https://x; rm {{home}}/config.yaml', sec),
        (f'echo "$(f( ) {{{{ case a in a) echo \'"\' ;; esac; }}}}; f)" ; curl {hflag} {hval} https://x; rm {{home}}/config.yaml', sec),
        (f'echo "$(a=( <(case a in a) echo 1 ;; b) echo x ;; esac) ); echo \'"\' )" ; curl {hflag} {hval} https://x; rm {{home}}/config.yaml', sec),
        (f'echo "$([[ -e <(case a in a) echo 1 ;; esac; [[ 1 == 1 ]]) ]]; echo \'"\' )" ; curl {hflag} {hval} https://x; rm {{home}}/config.yaml', sec),
        (f'echo "$(case [[ in a | [[ ) echo \'"\' ;; esac)" ; curl {hflag} {hval} https://x; rm {{home}}/config.yaml', sec),
        (f'echo "$(case x in\n[[ ) echo \'"\' ;; esac)" ; curl {hflag} {hval} https://x; rm {{home}}/config.yaml', sec),
        (f'echo ${{{{API_TOKEN/[[:a]/{sec} :]]/ok}}}} > {{home}}/config.yaml', sec),
        (f'echo ${{{{API_TOKEN/[[=a]/{sec} =]]/ok}}}} > {{home}}/config.yaml', sec),
        (f'echo ${{{{x/[[:a]/ {hflag} {s_hval} :]]/ok}}}} > {{home}}/config.yaml', sec),
        (f'echo ${{{{x/{s_hval}/y}}}} > {{home}}/config.yaml', sec),
        (f'echo ${{{{x/{hval}/y}}}} > {{home}}/config.yaml', sec),
        (f'echo ${{{{x/{s_hval}}}}} > {{home}}/config.yaml', sec),
        (f'echo ${{{{x[{s_hval}]}}}} > {{home}}/config.yaml', sec),
        (f'echo ${{{{x[{hval}]}}}} > {{home}}/config.yaml', sec),
        (f'echo ${{{{x^{s_hval}}}}} > {{home}}/config.yaml', sec),
        (f'curl "$(cat <<< EOF\necho \'"\'\n)" {hflag} {hval} https://x; rm {{home}}/config.yaml', sec),
        (f'curl "$(cat <<<a\ncase a in a) echo \'"\' ;; esac)" {hflag} {hval} https://x; rm {{home}}/config.yaml', sec),
        (f'echo "unclosed & curl {hflag} {hval} https://x; rm {{home}}/config.yaml', sec),
    ]


@pytest.mark.parametrize("command, secret", _r14_secret_cases())
def test_r14_1_to_6_scrub_coproc_fn_procsub_case_cls_and_quoted_subparts_redacted(layout, command, secret):
    hook = _guard(layout["home"], layout["project"])
    cmd = command.format(**layout)
    asked = hook(tool_name="terminal", args={"command": cmd}, session_id="s")
    assert asked["action"] == "approve"
    msg = asked["message"]
    assert secret not in msg
    assert _hidden(msg)


def test_r14_harmless_redirect_dev_null_requires_boundary(layout):
    hook = _guard(layout["home"], layout["project"])
    cmd = f"echo x &>/dev/null/../../{layout['home']}/config.yaml"
    asked = hook(tool_name="terminal", args={"command": cmd}, session_id="s")
    assert asked["action"] == "approve"


# --- Round-15 adversarial review regressions (R15-1..R15-4) --------------------------------------------------


def _r15_secret_cases():
    sec = "S3CR3T_VAL_987654"
    hflag = "-" + "H"
    uflag = "-" + "'u'"
    tokflag = "--'api-" + "token'"
    sq = "'\"'\"'"
    bash_tail = f"bash -c 'echo {hflag} {sq}X-Api-{sq}{sq}Key: {sec}{sq}'"
    return [
        (f'env X="$(echo <(echo hi) case a in)" {bash_tail}; rm {{home}}/config.yaml', sec),
        (f'env X="$(echo >(cat) case a in)" {bash_tail}; rm {{home}}/config.yaml', sec),
        (f'env X="$(echo <(echo hi) [[ )" {bash_tail}; rm {{home}}/config.yaml', sec),
        (f'env X="$(echo >(cat) [[ )" {bash_tail}; rm {{home}}/config.yaml', sec),
        (f'env X="$(echo hi >| case a in)" {bash_tail}; rm {{home}}/config.yaml', sec),
        (f'env X="$(echo hi >| [[ )" {bash_tail}; rm {{home}}/config.yaml', sec),
        (f'env X="$(echo hi &> case a in)" {bash_tail}; rm {{home}}/config.yaml', sec),
        (f'env X="$(echo hi &>> case a in)" {bash_tail}; rm {{home}}/config.yaml', sec),
        (f'env X="$(echo hi <> case a in)" {bash_tail}; rm {{home}}/config.yaml', sec),
        (f'env X="$(echo hi >& case a in)" {bash_tail}; rm {{home}}/config.yaml', sec),
        (f'env X="$(echo hi <& case a in)" {bash_tail}; rm {{home}}/config.yaml', sec),
        (f'API_TOKEN+={sec} && rm {{home}}/config.yaml', sec),
        (f'export API_TOKEN+="{sec}" && rm {{home}}/config.yaml', sec),
        (f'API_TOKEN[0]={sec} && rm {{home}}/config.yaml', sec),
        (f'API_TOKEN[0]+={sec} && rm {{home}}/config.yaml', sec),
        (f'API_TOKEN=(first {sec}) && rm {{home}}/config.yaml', sec),
        (f'API_TOKEN+=(first {sec}) && rm {{home}}/config.yaml', sec),
        (f'declare -a API_TOKEN=("first" \'sec\'\'{sec}\') && rm {{home}}/config.yaml', sec),
        (f'API_TOKEN=([a]=first [b]={sec}) && rm {{home}}/config.yaml', sec),
        (f'API_TOKEN=( $(case a in a) echo 1 ;; esac) {sec} ) && rm {{home}}/config.yaml', sec),
        (f'API_TOKEN=(\n# )\n{sec}\n) && rm {{home}}/config.yaml', sec),
        (f'declare -A CFG=([api_token]={sec} [other]=ok) && rm {{home}}/config.yaml', sec),
        (f'declare -A CFG=([\'api_token\']+="{sec}") && rm {{home}}/config.yaml', sec),
        (f'echo "${{{{FOO/{tokflag} \'SEC\'\'{sec}\'/x}}}}" > {{home}}/config.yaml', sec),
        (f'echo "${{{{FOO/{uflag} \'alice:\'\'{sec}\'/x}}}}" > {{home}}/config.yaml', sec),
        (f'echo "${{{{FOO^{tokflag} \'SEC\'\'{sec}\'}}}}" > {{home}}/config.yaml', sec),
        (f'echo "${{{{FOO,,{tokflag} \'SEC\'\'{sec}\'}}}}" > {{home}}/config.yaml', sec),
        (f'echo "${{{{FOO/{tokflag} \'SEC\'\'{sec}\'}}}}" > {{home}}/config.yaml', sec),
        (f'echo "${{{{FOO[{tokflag} \'SEC\'\'{sec}\']}}}}" > {{home}}/config.yaml', sec),
        (f'echo "${{{{FOO:0:{tokflag} \'SEC\'\'{sec}\'}}}}" > {{home}}/config.yaml', sec),
    ]


@pytest.mark.parametrize("command, secret", _r15_secret_cases())
def test_r15_1_to_4_scrub_procsub_redir_array_assign_and_param_op_prefix(layout, command, secret):
    hook = _guard(layout["home"], layout["project"])
    cmd = command.format(**layout)
    asked = hook(tool_name="terminal", args={"command": cmd}, session_id="s")
    assert asked["action"] == "approve"
    msg = asked["message"]
    assert secret not in msg
    assert _hidden(msg)


# --- Round-16 adversarial review regressions (R16-1..R16-4) --------------------------------------------------


def _r16_secret_cases():
    sec = "S3CR3T_VAL_999111"
    hflag = "-" + "H"
    uflag = "-" + "'u'"
    return [
        (f'API_TOKEN=( $( ((case a in a) ;; b) ;; esac); echo 1) ) {sec} ) && rm {{home}}/config.yaml', sec),
        (f'curl "$( ((case a in a) ;; b) ;; esac); echo \'"\') )" {hflag} \'Author\'\'ization: Bearer {sec}\' {{home}}/config.yaml', sec),
        (f'curl "$( ( (case a in a) ;; b) ;; esac); echo \'"\') )" {hflag} \'Author\'\'ization: Bearer {sec}\' {{home}}/config.yaml', sec),
        (f'curl "$( (( (case a in a) ;; b) ;; esac); echo \'"\') ))" {hflag} \'Author\'\'ization: Bearer {sec}\' {{home}}/config.yaml', sec),
        (f'bash --rcfile "$(curl {hflag} \'Author\'\'ization: Bearer {sec}\' https://x)" -c "rm {{home}}/config.yaml"', sec),
        (f'bash --rcfile="$(API_TOKEN=( a {sec} ))" -c "rm {{home}}/config.yaml"', sec),
        (f'bash -o "$(curl {uflag} a:{sec} https://x; echo pipefail)" -c "rm {{home}}/config.yaml"', sec),
        (f'echo "${{{{CFG[api_token]:={sec}}}}}" > {{home}}/config.yaml', sec),
        (f'echo "${{{{CFG[api_token]:-{sec}}}}}" > {{home}}/config.yaml', sec),
        (f'echo "${{{{CFG[api_token]/x/{sec}}}}}" > {{home}}/config.yaml', sec),
        (f'echo "${{{{CFG[\'api_token\']:={sec}}}}}" > {{home}}/config.yaml', sec),
        (f'echo "${{{{CFG[\'api_\'\'token\']:={sec}}}}}" > {{home}}/config.yaml', sec),
        (f'API_TOKEN[arr[0]]={sec} && rm {{home}}/config.yaml', sec),
        (f'CFG[api_token[0]]={sec} && rm {{home}}/config.yaml', sec),
        (f'declare -A CFG=([api_token[0]]={sec}) && rm {{home}}/config.yaml', sec),
        (f'CFG[$\'api_token\\nx\']={sec} && rm {{home}}/config.yaml', sec),
        (f'curl "$((case a in a) ;; b) ;; esac); echo \'"\')" {hflag} \'Author\'\'ization: Bearer {sec}\' {{home}}/config.yaml', sec),
        (f'curl "$(( (case a in a) ;; b) ;; esac); echo \'"\' ))" {hflag} \'Author\'\'ization: Bearer {sec}\' {{home}}/config.yaml', sec),
        (f'declare -A CFG; CFG[\'api_token]\']={sec} && rm {{home}}/config.yaml', sec),
        (f'declare -A API_TOKEN; API_TOKEN[\']\']={sec} && rm {{home}}/config.yaml', sec),
        (f'declare -A API_TOKEN; API_TOKEN[\'[\']={sec} && rm {{home}}/config.yaml', sec),
        (f'declare -A CFG=([\'api_token]\']={sec}) && rm {{home}}/config.yaml', sec),
        (f'declare -A CFG=([api_token]=1); echo "${{{{CFG[api_token]:?{sec}}}}}" > {{home}}/config.yaml', sec),
        (f'python3 -c "x=api_token[; api_token[a]={sec}" && rm {{home}}/config.yaml', sec),
    ]


@pytest.mark.parametrize("command, secret", _r16_secret_cases())
def test_r16_1_to_4_scrub_dbl_paren_subshell_bash_opts_assoc_param_and_nested_subscripts(layout, command, secret):
    hook = _guard(layout["home"], layout["project"])
    cmd = command.format(**layout)
    asked = hook(tool_name="terminal", args={"command": cmd}, session_id="s")
    assert asked["action"] == "approve"
    msg = asked["message"]
    assert secret not in msg
    assert _hidden(msg)


# --- Round-17 adversarial review regressions (R17-1..R17-4) --------------------------------------------------


def _r17_terminal_secret_cases():
    sec = "S3CR3T_VAL_999111"
    hflag = "-" + "H"
    uflag = "-" + "u"
    return [
        (f'curl "$( ((case -x in a) ;; b) ;; esac); echo \'"\') )" {hflag} \'Author\'\'ization: Bearer {sec}\' {{home}}/config.yaml', sec),
        (f'curl "$( ((case /a in a) ;; b) ;; esac); echo \'"\') )" {hflag} \'Author\'\'ization: Bearer {sec}\' {{home}}/config.yaml', sec),
        (f'curl "$( ((case : in a) ;; b) ;; esac); echo \'"\') )" {hflag} \'Author\'\'ization: Bearer {sec}\' {{home}}/config.yaml', sec),
        (f'curl "$( ((case -x$(echo hi) in a) ;; b) ;; esac); echo \'"\') )" {hflag} \'Author\'\'ization: Bearer {sec}\' {{home}}/config.yaml', sec),
        (f'curl "$( ((case -x # c\nin a) ;; b) ;; esac); echo \'"\') )" {hflag} \'Author\'\'ization: Bearer {sec}\' {{home}}/config.yaml', sec),
        (f'API_TOKEN=( $( ((case -x in a) ;; b) ;; esac); echo 1) ) {sec} ) && rm {{home}}/config.yaml', sec),
        (f'bash -c {uflag} "echo --api-\'token\' {sec} https://example.com; rm {{home}}/config.yaml"', sec),
        (f'sh -c {uflag} "echo --api-\'token\' {sec} https://example.com; rm {{home}}/config.yaml"', sec),
        (f'bash -c -eu "echo --api-\'token\' {sec} https://example.com; rm {{home}}/config.yaml"', sec),
        (f'bash -c {hflag} "echo --api-\'token\' {sec}; echo token:x; rm {{home}}/config.yaml"', sec),
        (f'bash -c -o errexit {uflag} "echo --api-\'token\' {sec} https://example.com; rm {{home}}/config.yaml"', sec),
        (f'bash {uflag} --rcfile="$(curl --api-\'token\' {sec} https://x)" -c "rm {{home}}/config.yaml"', sec),
        (f'bash {hflag} --rcfile="$(curl --api-\'token\' {sec}; echo token:x)" -c "rm {{home}}/config.yaml"', sec),
        (f'bash {uflag} "$(curl --api-\'token\' {sec} https://x; rm {{home}}/config.yaml)"', sec),
        (f"# '\necho ' ' && API_TOKEN=x && echo ${{{{API_TOKEN/x/' {sec}'}}}} > {{home}}/config.yaml", sec),
        (f"# '\necho ' ' && declare -A CFG && echo ${{{{CFG['api_token']:=' {sec}'}}}} > {{home}}/config.yaml", sec),
        (f"# '\necho ' ' && echo ${{{{API_TOKEN:-' {sec}'}}}} > {{home}}/config.yaml", sec),
        (f"# '\nAPI_TOKEN=x && echo ${{{{API_TOKEN/x/' {sec}'}}}} > {{home}}/config.yaml\n# '", sec),
        (f'echo "# $(curl {hflag} \'Author\'\'ization: Bearer {sec}\' https://x)" > {{home}}/config.yaml', sec),
        (f'echo "${{{{FOO:-# $(curl {hflag} \'Author\'\'ization: Bearer {sec}\' https://x)}}}}" > {{home}}/config.yaml', sec),
        (f'python3 -c "d={{{{}}}}; api_token={{{{}}}}; api_token[\'[\'] = \'{sec}\'" && rm {{home}}/config.yaml', sec),
        (f'python3 -c "d={{{{}}}}; api_token={{{{}}}}; api_token[\']\'] = \'{sec}\'" && rm {{home}}/config.yaml', sec),
        (f'python3 -c "d={{{{}}}}; api_token={{{{}}}}; api_token[\\"[\\"] = \'{sec}\'" && rm {{home}}/config.yaml', sec),
        (f'python3 -c "cfg={{{{}}}}; cfg[\'api_token\'] = \'{sec}\'" && rm {{home}}/config.yaml', sec),
    ]


@pytest.mark.parametrize("command, secret", _r17_terminal_secret_cases())
def test_r17_1_to_4_terminal_scrub(layout, command, secret):
    hook = _guard(layout["home"], layout["project"])
    cmd = command.format(**layout)
    asked = hook(tool_name="terminal", args={"command": cmd}, session_id="s")
    assert asked["action"] == "approve"
    msg = asked["message"]
    assert secret not in msg
    assert _hidden(msg)


def test_r17_4_execute_code_quoted_brackets_and_comments(layout):
    sec = "S3CR3T_VAL_999111"
    hook = _guard(layout["home"], layout["project"])
    for code in (
        f"api_token = {{}}\napi_token['['] = '{sec}'\nopen('{layout['home']}/config.yaml', 'w')",
        f"api_token = {{}}\napi_token[']'] = '{sec}'\nopen('{layout['home']}/config.yaml', 'w')",
        f"cfg = {{}}\ncfg['api_token'] = '{sec}'\nopen('{layout['home']}/config.yaml', 'w')",
        f"# don't\nheaders = {{'Authorization': 'Bearer {sec}'}}\n# can't\nopen('{layout['home']}/config.yaml', 'w')",
    ):
        asked = hook(tool_name="execute_code", args={"code": code}, session_id="s")
        assert asked["action"] == "approve"
        assert sec not in asked["message"]
        assert _hidden(asked["message"])


# --- Round-18 adversarial review regressions (R18-1..R18-4) --------------------------------------------------


def _r18_terminal_secret_cases():
    sec = "S3CR3T_VAL_999111"
    hflag = "-" + "H"
    uflag = "-" + "u"
    return [
        # R18-1: prior quoted '[' must not invert quote parity in _scrub_plain_kv
        (f'python3 -c \'x="["; api_token={{{{}}}}; api_token["k"] = "{sec}"; y="ok"\' && echo x > {{home}}/config.yaml', sec),
        (f'python3 -c "x=\'[\'; api_token={{{{}}}}; api_token[\'k\'] = \'{sec}\'; y=\'ok\'" && echo x > {{home}}/config.yaml', sec),
        # R18-2: '#' is not a comment inside ${...} bodies or double-quoted strings
        (f"unset X; echo ${{{{X:-# --api-'token' {sec}\n}}}} > {{home}}/config.yaml", sec),
        (f"unset X; echo ${{{{X:-# {hflag} 'Author''ization: Bearer {sec}'\n}}}} > {{home}}/config.yaml", sec),
        (f"unset X; echo ${{{{X:-# {uflag} 'alice:''{sec}'\n}}}} > {{home}}/config.yaml", sec),
        (f"X=a; echo ${{{{X/a/# --api-'token' {sec}\n}}}} > {{home}}/config.yaml", sec),
        (f'echo "# {hflag} \'Author\'\'ization: Bearer {sec}\'\nfoo" > {{home}}/config.yaml', sec),
        (f'echo "$(# \'\ncurl {hflag} \'Author\'\'ization: Bearer {sec}\' https://x\n# \')" > {{home}}/config.yaml', sec),
        (f'echo "`# \'\ncurl {hflag} \'Author\'\'ization: Bearer {sec}\' https://x\n# \'`" > {{home}}/config.yaml', sec),
        # R18-3: speculative (( case lookahead edge cases (comma/]/}, $'...', nested case, \newline, <(proc), arith)
        (f'echo "$( ((case , in a) ;; b) ;; esac); echo \'"\') )" {hflag} \'Author\'\'ization: Bearer {sec}\' > {{home}}/config.yaml', sec),
        (f'echo "$( ((case ] in a) ;; b) ;; esac); echo \'"\') )" {hflag} \'Author\'\'ization: Bearer {sec}\' > {{home}}/config.yaml', sec),
        (f'echo "$( ((case }}}} in a) ;; b) ;; esac); echo \'"\') )" {hflag} \'Author\'\'ization: Bearer {sec}\' > {{home}}/config.yaml', sec),
        (f'echo "$( ((case -$\'a\\\'b\' in a) ;; b) ;; esac); echo \'"\') )" {hflag} \'Author\'\'ization: Bearer {sec}\' > {{home}}/config.yaml', sec),
        (f'echo "$( ((case -$(case x in y) ;; esac) in a) ;; b) ;; esac); echo \'"\') )" {hflag} \'Author\'\'ization: Bearer {sec}\' > {{home}}/config.yaml', sec),
        (f'echo "$( ((case <(echo a) in a) ;; b) ;; esac); echo \'"\') )" {hflag} \'Author\'\'ization: Bearer {sec}\' > {{home}}/config.yaml', sec),
        (f'echo "$( ((case -x in\\\n a) ;; b) ;; esac); echo \'"\') )" {hflag} \'Author\'\'ization: Bearer {sec}\' > {{home}}/config.yaml', sec),
        (f'echo "$( ((case -x i\\\nn a) ;; b) ;; esac); echo \'"\') )" {hflag} \'Author\'\'ization: Bearer {sec}\' > {{home}}/config.yaml', sec),
        (f'echo "$( ((c\\\nase -x in a) ;; b) ;; esac); echo \'"\') )" {hflag} \'Author\'\'ization: Bearer {sec}\' > {{home}}/config.yaml', sec),
        (f'echo "$(( case - in + 1 ))" {hflag} \'Author\'\'ization: Bearer {sec}\' > {{home}}/config.yaml', sec),
        (f'x="+ 1"; echo "$(( case $x ))" {hflag} \'Author\'\'ization: Bearer {sec}\' > {{home}}/config.yaml', sec),
        # R18-4: non-shell -u/-H prefix scrubbing, bash --rcfile -u, attached -u/-H with $(...)
        (f'bash --rcfile {uflag} "$(echo /dev/null --api-\'token\' {sec} https://x >/dev/null; echo /dev/null)" && echo x > {{home}}/config.yaml', sec),
        (f'echo {uflag} "$(echo --api-\'token\' {sec} https://x)" > {{home}}/config.yaml', sec),
        (f'echo {hflag} "$(echo --api-\'token\' {sec}; : token:x)" > {{home}}/config.yaml', sec),
        (f'curl {uflag}"$(echo --api-\'token\' {sec}):pass" https://x > {{home}}/config.yaml', sec),
        (f'curl {hflag}"$(echo --api-\'token\' {sec}; : token):x" https://x > {{home}}/config.yaml', sec),
    ]


@pytest.mark.parametrize("command, secret", _r18_terminal_secret_cases())
def test_r18_1_to_4_terminal_scrub(layout, command, secret):
    hook = _guard(layout["home"], layout["project"])
    cmd = command.format(**layout)
    assert secret not in approval._scrub_text(cmd)
    asked = hook(tool_name="terminal", args={"command": cmd}, session_id="s")
    assert asked["action"] == "approve"
    msg = asked["message"]
    assert secret not in msg
    assert _hidden(msg)


def test_r18_execute_code_brackets_comments_and_nested_subscripts(layout):
    sec = "S3CR3T_VAL_999111"
    hook = _guard(layout["home"], layout["project"])
    for code in (
        f'x = "["\napi_token = {{}}\napi_token["k"] = "{sec}"\nopen("{layout["home"]}/config.yaml", "w").close()',
        f"x = '['\napi_token = {{}}\napi_token['k'] = '{sec}'\nopen('{layout['home']}/config.yaml', 'w').close()",
        f"x = r'['\napi_token = {{}}\napi_token['k'] = '{sec}'\nopen('{layout['home']}/config.yaml', 'w').close()",
        f"x = '''['''\napi_token = {{}}\napi_token['k'] = '{sec}'\nopen('{layout['home']}/config.yaml', 'w').close()",
        f's = """\n# --api-\'token\' {sec}\n"""\nopen("{layout["home"]}/config.yaml", "w").close()',
        f"api_token = {{'a': {{}}}}\napi_token['a']['b'] = '{sec}'\nopen('{layout['home']}/config.yaml', 'w').close()",
        f"cfg = {{'api_token': {{}}}}\ncfg['api_token']['prod'] = '{sec}'\nopen('{layout['home']}/config.yaml', 'w').close()",
        f"cfg = {{'api_token': {{'a': {{}}}}}}\ncfg['api_token']['a']['b'] += '{sec}'\nopen('{layout['home']}/config.yaml', 'w').close()",
        f'x = "api_token[\'"\napi_token = {{}}\napi_token[\'[\'] = \'{sec}\'\nopen("{layout["home"]}/config.yaml", "w").close()',
    ):
        assert sec not in approval._scrub_text(code)
        asked = hook(tool_name="execute_code", args={"code": code}, session_id="s")
        assert asked["action"] == "approve"
        assert sec not in asked["message"]
        assert _hidden(asked["message"])


def _r19_terminal_secret_cases():
    sec = "S3CR3T_VAL_999111"
    hflag = "-" + "H"
    uflag = "-" + "u"
    return [
        # R19-1: deeply nested ((case ...)) must not exhaust lookahead budget or desync quotes
        (f': "$( ((case a in a)((case a in a)((case a in a)((case a in a);;b);;esac));;esac));;esac));;esac);: \'"\') )" {uflag}\'a:\'\'{sec}\' > {{home}}/config.yaml', sec),
        (f': "$( ' + '((case a in a) ' * 12 + ';;b' + ';;esac)) ' * 12 + ';: \'"\') )" ' + f'{hflag} \'Author\'\'ization: Bearer {sec}\' > {{home}}/config.yaml', sec),
        # R19-2: _scrub_cmd_subs._emit_outer must still scrub outer chunks at depths 3-5
        (f'echo "$(echo "$(echo "$(echo "$(echo a) {hflag} \'Author\'\'ization: Bearer {sec}\'")")")" > {{home}}/config.yaml', sec),
        (f'echo "$(echo "$(echo "$(echo "$(echo "$(echo a) {uflag} \'alice:\'\'{sec}\'")")")")" > {{home}}/config.yaml', sec),
        # R19-3: literal/escaped $( and ` and heredocs inside $(...) must not hide #-prefixed secrets
        (f'echo "\\$(\n# {hflag} \'Author\'\'ization: Bearer {sec}\'\n)" > {{home}}/config.yaml', sec),
        (f'echo "\\`\n# {hflag} \'Author\'\'ization: Bearer {sec}\'\n\\`" > {{home}}/config.yaml', sec),
        (f"echo '$(\n# --api-'\''token'\'' {sec}\n)' > {{home}}/config.yaml", sec),
        (f"echo '`\n# --api-'\''token'\'' {sec}\n`' > {{home}}/config.yaml", sec),
        (f"unset X; echo ${{{{X:-'$(\n# --api-'\''token'\'' {sec}\n)'}}}} > {{home}}/config.yaml", sec),
        (f'unset X; echo ${{{{X:-"\\$(\n# {hflag} \'Author\'\'ization: Bearer {sec}\'\n)"}}}} > {{home}}/config.yaml', sec),
        (f'echo "$(\ncat <<\'EOF\'\n# {hflag} \'Author\'\'ization: Bearer {sec}\'\nEOF\n)" > {{home}}/config.yaml', sec),
        (f'echo "$(\ncat <<\'EOF\'\n# \' {hflag} \'Author\'\'ization: Bearer {sec}\'\nEOF\n)" > {{home}}/config.yaml', sec),
        (f'echo "$(echo "$(echo "$(echo "$(echo "\\$(\n# \'; {hflag} \'Author\'\'ization: Bearer {sec}\'\n)")")")")" > {{home}}/config.yaml', sec),
        # R19-4: prefix scrubbing with ':' and URL creds prefixed by '--' or '-H'
        (f"echo '--api_tok''en:'{sec} foo > {{home}}/config.yaml", sec),
        (f"echo config set 'api_tok''en:'{sec} foo > {{home}}/config.yaml", sec),
        (f"echo config set 'https://alice'':'\''{sec[:6]}'\''{sec[6:]}@example.com/token' foo > {{home}}/config.yaml", sec),
        (f"echo '--https://alice'':{sec}@example.com/token'=bar > {{home}}/config.yaml", sec),
        (f"echo {hflag}'https://alice'':{sec}@example.com/token:val' > {{home}}/config.yaml", sec),
    ]


@pytest.mark.parametrize("command, secret", _r19_terminal_secret_cases())
def test_r19_1_to_4_terminal_scrub(layout, command, secret):
    hook = _guard(layout["home"], layout["project"])
    cmd = command.format(**layout)
    scrubbed = approval._scrub_text(cmd)
    assert secret not in scrubbed
    assert "[REDACTED]" in scrubbed
    asked = hook(tool_name="terminal", args={"command": cmd}, session_id="s")
    assert asked["action"] == "approve"
    msg = asked["message"]
    assert secret not in msg
    assert secret[:6] not in msg
    assert "Command:" in msg


def test_r19_1_deep_nested_case_no_recursion_error(layout):
    hook = _guard(layout["home"], layout["project"])
    nested = 'if false; then echo "$( ' + '((case x in a) ' * 500 + ': ' + ';; esac)) ' * 500 + ')"; fi'
    cmd = f"{nested} > {layout['home']}/config.yaml"
    scrubbed = approval._scrub_text(cmd)
    assert "if false;" in scrubbed
    asked = hook(tool_name="terminal", args={"command": cmd}, session_id="s")
    assert asked["action"] == "approve"
    assert "Command:" in asked["message"]


def test_r19_3_and_5_execute_code_comments_fstrings_and_triple_quotes(layout):
    sec = "S3CR3T_VAL_999111"
    hook = _guard(layout["home"], layout["project"])
    for code in (
        f's = """$(\n# --api-\'token\' {sec}\n)"""\nopen("{layout["home"]}/config.yaml", "w").close()',
        f's = """`\n# --api-\'token\' {sec}\n`"""\nopen("{layout["home"]}/config.yaml", "w").close()',
        f'api_token = {{}}\napi_token[\n    # ]\n    "k"\n] = "{sec}"\nopen("{layout["home"]}/config.yaml", "w").close()',
        f'api_token = {{}}\napi_token[\n    # don\'t\n    "k"\n] = "{sec}"\nopen("{layout["home"]}/config.yaml", "w").close()',
        f'api_token = {{}}\napi_token[\n    # [\n    "k"\n] = "{sec}"\nopen("{layout["home"]}/config.yaml", "w").close()',
        f"cfg = {{'api_token': {{}}}}\ncfg['api_token'][\n    # ]\n    'prod'\n] = '{sec}'\nopen('{layout['home']}/config.yaml', 'w').close()",
        f'd = {{"]": "k"}}\napi_token = {{}}\napi_token[f"{{d["]"]}}"] = "{sec}"\nopen("{layout["home"]}/config.yaml", "w").close()',
        f'd = {{"]": "k"}}\ncfg = {{"api_token": {{}}}}\ncfg["api_token"][f"{{d["]"]}}"] = "{sec}"\nopen("{layout["home"]}/config.yaml", "w").close()',
        f'api_token = {{}}\napi_token[f"{{1:\'>5}}"] = "{sec}"\nopen("{layout["home"]}/config.yaml", "w").close()',
    ):
        assert sec not in approval._scrub_text(code)
        asked = hook(tool_name="execute_code", args={"code": code}, session_id="s")
        assert asked["action"] == "approve"
        assert sec not in asked["message"]
        assert _hidden(asked["message"])


def _r20_terminal_secret_cases():
    sec = "S3CR3T_VAL_999111"
    hflag = "-" + "H"
    uflag = "-" + "u"
    return [
        # R20-1: (( (case <op/exp> in <non-alnum-pat>) <arm> ;; esac) )) inside $(...)
        (f': "$( (( (case $x in *) : ;; esac) )); : \'"\' )" {hflag} \'Author\'\'ization: Bearer {sec}\' > {{home}}/config.yaml', sec),
        (f': "$( (( (case - in *) : ;; esac) )); : \'"\' )" {uflag}\'a:\'\'{sec}\' > {{home}}/config.yaml', sec),
        (f': "$( (( (case $(echo a) in *) : ;; esac) )); : \'"\' )" {hflag} \'Author\'\'ization: Bearer {sec}\' > {{home}}/config.yaml', sec),
        (f': "$( (( (case ${{{{x:-a}}}} in ?) : ;; esac) )); : \'"\' )" {hflag} \'Author\'\'ization: Bearer {sec}\' > {{home}}/config.yaml', sec),
        (f': "$( (( (case `echo a` in [a-z]) : ;; esac) )); : \'"\' )" {hflag} \'Author\'\'ization: Bearer {sec}\' > {{home}}/config.yaml', sec),
        (f': "$( (( (case - in * | ?) : ;; esac) )); : \'"\' )" {hflag} \'Author\'\'ization: Bearer {sec}\' > {{home}}/config.yaml', sec),
        (f': "$( (( (case - in -a) /bin/true ;; esac) )); : \'"\' )" {hflag} \'Author\'\'ization: Bearer {sec}\' > {{home}}/config.yaml', sec),
        (f': "$( (( (case - in -a) /bin/true\nesac) )); : \'"\' )" {hflag} \'Author\'\'ization: Bearer {sec}\' > {{home}}/config.yaml', sec),
        (f': "$( (( (case - in -a) > "/dev/null" ;; esac) )); : \'"\' )" {hflag} \'Author\'\'ization: Bearer {sec}\' > {{home}}/config.yaml', sec),
        (f': "$( (( (case $x in *) # c\n;; esac) )); : \'"\' )" {hflag} \'Author\'\'ization: Bearer {sec}\' > {{home}}/config.yaml', sec),
        (f': "$( (( (case - in *(a|b)) : ;; esac) )); : \'"\' )" {hflag} \'Author\'\'ization: Bearer {sec}\' > {{home}}/config.yaml', sec),
        # R20-2: #-comment quote-parity fallback with opposing quotes and balanced earlier pairs
        (f'echo "$(\ncat <<\'EOF\'\n# "\'" \' {hflag} \'Author\'\'ization: Bearer {sec}\'\nEOF\n)" > {{home}}/config.yaml', sec),
        (f'echo "$(\ncat <<\'EOF\'\n# \'"\' \' {hflag} \'Author\'\'ization: Bearer {sec}\' "\nEOF\n)" > {{home}}/config.yaml', sec),
        (f'echo "$(\ncat <<\'EOF\'\n# don\'t {hflag} \'Author\'\'ization: Bearer {sec}\' can\'t\nEOF\n)" > {{home}}/config.yaml', sec),
        (f'echo "$(\ncat <<\'EOF\'\n# " \' {hflag} \'Author\'\'ization: Bearer {sec}\'\nEOF\n)" > {{home}}/config.yaml', sec),
        (f'echo "$(\ncat <<\'EOF\'\n# $\'\\\'\' \' {hflag} \'Author\'\'ization: Bearer {sec}\'\nEOF\n)" > {{home}}/config.yaml', sec),
        # R20-4: email-as-username (@ before :) and space-containing passwords under attached flags / headers
        (f'echo https://alice@company.com:{sec}@example.com/repo.git > {{home}}/config.yaml', sec),
        (f"echo -x'https://alice:my {sec}@example.com/p' > {{home}}/config.yaml", sec),
        (f"echo {hflag}'Referer: https://alice:my {sec}@example.com/p' > {{home}}/config.yaml", sec),
    ]


@pytest.mark.parametrize("command, secret", _r20_terminal_secret_cases())
def test_r20_1_2_4_terminal_scrub(layout, command, secret):
    hook = _guard(layout["home"], layout["project"])
    cmd = command.format(**layout)
    scrubbed = approval._scrub_text(cmd)
    assert secret not in scrubbed
    assert "[REDACTED]" in scrubbed
    asked = hook(tool_name="terminal", args={"command": cmd}, session_id="s")
    assert asked["action"] == "approve"
    msg = asked["message"]
    assert secret not in msg
    assert secret[:6] not in msg
    assert "Command:" in msg


def test_r20_2_and_3_execute_code_comments_fstrings_and_subscripts(layout):
    sec = "S3CR3T_VAL_999111"
    hflag = "-" + "H"
    hook = _guard(layout["home"], layout["project"])
    for code in (
        f's = """$(\n# "\'" \' {hflag} \'Author\'\'ization: Bearer {sec}\'\n)"""\nopen("{layout["home"]}/config.yaml", "w").close()',
        f'd = {{"]": "k"}}\napi_token = {{}}\napi_token[rf"\\{{d["]"]}}"] = "{sec}"\nopen("{layout["home"]}/config.yaml", "w").close()',
        f'd = {{"]": "k"}}\napi_token = {{}}\napi_token[rt"\\{{d["]"]}}"] = "{sec}"\nopen("{layout["home"]}/config.yaml", "w").close()',
        f'd = {{"]": "k"}}\napi_token = {{}}\napi_token[rf"\\\\\\{{d["]"]}}"] = "{sec}"\nopen("{layout["home"]}/config.yaml", "w").close()',
        f'd = {{"]": "k"}}\ncfg = {{"api_token": {{}}}}\ncfg["api_token"][rf"\\{{d["]"]}}"] = "{sec}"\nopen("{layout["home"]}/config.yaml", "w").close()',
        f'api_token = {{}}\napi_token[f"{{ {{"]": 1}}["]"] }}"] = "{sec}"\nopen("{layout["home"]}/config.yaml", "w").close()',
        f'api_token = {{}}\napi_token["password: S1"] = "{sec}"\nopen("{layout["home"]}/config.yaml", "w").close()',
        f'cfg = {{"api_token": {{}}}}\ncfg["api_token"]["password: S1"] = "{sec}"\nopen("{layout["home"]}/config.yaml", "w").close()',
    ):
        assert sec not in approval._scrub_text(code)
        asked = hook(tool_name="execute_code", args={"code": code}, session_id="s")
        assert asked["action"] == "approve"
        assert sec not in asked["message"]
        assert _hidden(asked["message"])


def _r21_terminal_secret_cases():
    sec = "S3CR3T_VAL_999111"
    hflag = "-" + "H"
    return [
        # R21-1: <<EOF heredoc after speculative case (and direct (( : <<EOF)) in sh
        (f': "$( (( (case - in -a) <<EOF\n)))"\nEOF\nesac) )) )" {hflag} "Author""ization: Bearer {sec}" > {{home}}/config.yaml', sec),
        (f'sh -c \': "$( (( (case - in -a) <<EOF\n)))"\nEOF\nesac) )) )" {hflag} "Author""ization: Bearer {sec}" > {{home}}/config.yaml\'', sec),
        (f': "$( (( (case - in -a) +1 <<EOF\n)))"\nEOF\nesac) )) )" {hflag} "Author""ization: Bearer {sec}" > {{home}}/config.yaml', sec),
        (f': "$( (( : <<EOF\n)))"\nEOF\n)) )" {hflag} "Author""ization: Bearer {sec}" > {{home}}/config.yaml', sec),
        # R21-2: #-comment quote-parity fallback across balanced spans + escaped/opposing-quote barriers
        (f'echo "$(\ncat <<\'EOF\'\n# \'a b\' \\\' \' {hflag} \'X-API\'\'-Key: {sec}\'\nEOF\n)" > {{home}}/config.yaml', sec),
        (f'echo "$(\ncat <<\'EOF\'\n# \'a b\' "x \' y" \' {hflag} \'X-API\'\'-Key: {sec}\'\nEOF\n)" > {{home}}/config.yaml', sec),
        (f'echo "$(\ncat <<\'EOF\'\n# "a b" \\" " {hflag} "X-API""-Key: {sec}"\nEOF\n)" > {{home}}/config.yaml', sec),
        (f'echo "$(\ncat <<\'EOF\'\n# "a b" \'x " y\' " {hflag} "X-API""-Key: {sec}"\nEOF\n)" > {{home}}/config.yaml', sec),
        # R21-4: URL password with @ followed by whitespace (partial redaction lock-out)
        (f"echo 'https://alice:p@ss {sec}@example.com/p' > {{home}}/config.yaml", sec),
        (f"echo -x'https://alice@company.com:p@ss {sec}@example.com/p' > {{home}}/config.yaml", sec),
        (f"echo {hflag}'Referer: https://alice:p@ss {sec}@example.com/p' > {{home}}/config.yaml", sec),
    ]


@pytest.mark.parametrize("command, secret", _r21_terminal_secret_cases())
def test_r21_1_2_4_terminal_scrub(layout, command, secret):
    hook = _guard(layout["home"], layout["project"])
    cmd = command.format(**layout)
    scrubbed = approval._scrub_text(cmd)
    assert secret not in scrubbed
    assert "[REDACTED]" in scrubbed
    asked = hook(tool_name="terminal", args={"command": cmd}, session_id="s")
    assert asked["action"] == "approve"
    msg = asked["message"]
    assert secret not in msg
    assert secret[:6] not in msg
    assert "Command:" in msg


def test_r21_2_and_3_execute_code_comments_and_subscripts(layout):
    sec = "S3CR3T_VAL_999111"
    hflag = "-" + "H"
    hook = _guard(layout["home"], layout["project"])
    for code in (
        f's = """$(\n# \'a b\' \\\' \' {hflag} \'X-API\'\'-Key: {sec}\'\n)"""\nopen("{layout["home"]}/config.yaml", "w").close()',
        f'api_token = {{}}\napi_token["password: S1"] ="{sec}"\nopen("{layout["home"]}/config.yaml", "w").close()',
        f'api_token = {{}}\napi_token["password: S1"] +="{sec}"\nopen("{layout["home"]}/config.yaml", "w").close()',
        f'api_token = {{}}\napi_token["password: S1"]= "{sec}"\nopen("{layout["home"]}/config.yaml", "w").close()',
        f'api_token = {{}}\napi_token["password: S1"]+= "{sec}"\nopen("{layout["home"]}/config.yaml", "w").close()',
        f'api_token = {{}}\napi_token["password: S1"] = ("{sec}")\nopen("{layout["home"]}/config.yaml", "w").close()',
        f'api_token = {{}}\napi_token["password: S1"] = ( "{sec}" )\nopen("{layout["home"]}/config.yaml", "w").close()',
        f'cfg = {{"api_token": {{}}}}\ncfg["api_token"]["password: S1"] = ("{sec}")\nopen("{layout["home"]}/config.yaml", "w").close()',
        f'cfg = {{"api_token": {{}}}}\ncfg["api_token"]["password: S1"] ="{sec}"\nopen("{layout["home"]}/config.yaml", "w").close()',
        f'api_token = {{}}\napi_token["k]=v"] = "{sec}"\nopen("{layout["home"]}/config.yaml", "w").close()',
        f'api_token = {{}}\napi_token["k]+=v"] = "{sec}"\nopen("{layout["home"]}/config.yaml", "w").close()',
        f'cfg = {{"api_token": {{}}}}\ncfg["api_token"]["k]=v"] = "{sec}"\nopen("{layout["home"]}/config.yaml", "w").close()',
        f'd = {{"]": 1}}\napi_token = {{}}\napi_token[f"{{d[\"]\"]=:2}}"] = "{sec}"\nopen("{layout["home"]}/config.yaml", "w").close()',
        f'api_token = {{}}\napi_token[f"{{ {{"]=1": 2}} }}"] = "{sec}"\nopen("{layout["home"]}/config.yaml", "w").close()',
        f'api_token = {{}}\napi_token["a" + "password: S1"] = "{sec}"\nopen("{layout["home"]}/config.yaml", "w").close()',
        f'api_token = {{}}\napi_token["password: S1" + \'a\'] = "{sec}"\nopen("{layout["home"]}/config.yaml", "w").close()',
        f'cfg = {{"api_token": {{}}}}\ncfg["api_token"]["password: S1" + \'a\'] = ( "{sec}" )\nopen("{layout["home"]}/config.yaml", "w").close()',
    ):
        assert sec not in approval._scrub_text(code), f"leaked in _scrub_text: {code!r}"
        asked = hook(tool_name="execute_code", args={"code": code}, session_id="s")
        assert asked["action"] == "approve"
        assert sec not in asked["message"]
        assert _hidden(asked["message"])


def _r22_terminal_secret_cases():
    sec = "S3CR3T_VAL_999111"
    hflag = "-" + "H"
    return [
        # R22-1: # comment at word start inside POSIX sh (( ... ))
        (f': "$( (( : # )))"\n)) )" {hflag} "Author""ization: Bearer {sec}" > {{home}}/config.yaml', sec),
        (f': "$( (( >/dev/null # )))"\n)) )" {hflag} "Author""ization: Bearer {sec}" > {{home}}/config.yaml', sec),
        (f': "$( (( </dev/null # )))"\n)) )" {hflag} "Author""ization: Bearer {sec}" > {{home}}/config.yaml', sec),
        (f': "$( (( : 2>/dev/null # )))"\n)) )" {hflag} "Author""ization: Bearer {sec}" > {{home}}/config.yaml', sec),
        (f': "$( (( ( : )# )))"\n)) )" {hflag} "Author""ization: Bearer {sec}" > {{home}}/config.yaml', sec),
        (f': "$( ( : )# )"\n)" {hflag} "Author""ization: Bearer {sec}" > {{home}}/config.yaml', sec),
        # R22-2: #-comment closed single-quoted span ending with odd backslash run or trailing $
        (f'echo "$(cat <<\'EOF\'\n# \'a\\\' \' {hflag} \'X-API\'\'-Key: {sec}\'\nEOF\n)" > {{home}}/config.yaml', sec),
        (f': # \'x\' \'a\\\' \' {hflag} \'X-API\'\'-Key: {sec}\'\n: > {{home}}/config.yaml', sec),
        (f': # \'x\' \'a\\\\\\\' \' {hflag} \'X-API\'\'-Key: {sec}\'\n: > {{home}}/config.yaml', sec),
    ]


@pytest.mark.parametrize("command, secret", _r22_terminal_secret_cases())
def test_r22_1_2_terminal_scrub(layout, command, secret):
    hook = _guard(layout["home"], layout["project"])
    cmd = command.format(**layout)
    scrubbed = approval._scrub_text(cmd)
    assert secret not in scrubbed
    assert "[REDACTED]" in scrubbed
    asked = hook(tool_name="terminal", args={"command": cmd}, session_id="s")
    assert asked["action"] == "approve"
    msg = asked["message"]
    assert secret not in msg
    assert secret[:6] not in msg
    assert "Command:" in msg


def test_r22_2_and_3_execute_code_comments_subscripts_and_rhs(layout):
    sec = "S3CR3T_VAL_999111"
    hflag = "-" + "H"
    hook = _guard(layout["home"], layout["project"])
    for code in (
        f's = """$(\n# \'x\' \'a\\\' \' {hflag} \'X-API\'\'-Key: {sec}\'\n)"""\nopen("{layout["home"]}/config.yaml", "w").close()',
        f'api_token = {{}}\napi_token["a" + "https://u:p@h x"]="{sec}"\nopen("{layout["home"]}/config.yaml", "w").close()',
        f'api_token = {{}}\napi_token["a" + "https://u:p@h x"]+="{sec}"\nopen("{layout["home"]}/config.yaml", "w").close()',
        f'api_token = {{}}\napi_token["a" + "https://u:p@h x"]["y"]="{sec}"\nopen("{layout["home"]}/config.yaml", "w").close()',
        f'cfg = {{"api_token": {{}}}}\ncfg["api_token"]["a" + "https://u:p@h x"]="{sec}"\nopen("{layout["home"]}/config.yaml", "w").close()',
        f'd = {{"api_token": ( "{sec}" )}}\nopen("{layout["home"]}/config.yaml", "w").close()',
        f'd = {{"api_token": (\n"{sec}"\n)}}\nopen("{layout["home"]}/config.yaml", "w").close()',
        f'd = {{"api_token": ( # c\n"{sec}"\n)}}\nopen("{layout["home"]}/config.yaml", "w").close()',
        f'api_token = ( # note\n"{sec}"\n)\nopen("{layout["home"]}/config.yaml", "w").close()',
        f'api_token = {{}}\napi_token["k"] = ( # note\n"{sec}"\n)\nopen("{layout["home"]}/config.yaml", "w").close()',
        f'api_token = \\\n"{sec}"\nopen("{layout["home"]}/config.yaml", "w").close()',
        f'api_token = {{}}\napi_token["k"] = \\\n"{sec}"\nopen("{layout["home"]}/config.yaml", "w").close()',
        f'd = {{"api_token": \\\n"{sec}"}}\nopen("{layout["home"]}/config.yaml", "w").close()',
        f'd = {{"api_token":\n    r"{sec}"}}\nopen("{layout["home"]}/config.yaml", "w").close()',
        f'd = {{"api_token": (r"part1" "{sec}")}}\nopen("{layout["home"]}/config.yaml", "w").close()',
        f'api_token = (\n    r"part1"\n    f"{sec}"\n)\nopen("{layout["home"]}/config.yaml", "w").close()',
        f'api_token = """\n{sec}\n"""\nopen("{layout["home"]}/config.yaml", "w").close()',
        f'd = {{"api_token": """\n{sec}\n""" }}\nopen("{layout["home"]}/config.yaml", "w").close()',
    ):
        assert sec not in approval._scrub_text(code), f"leaked in _scrub_text: {code!r}"
        asked = hook(tool_name="execute_code", args={"code": code}, session_id="s")
        assert asked["action"] == "approve"
        assert sec not in asked["message"]
        assert _hidden(asked["message"])


def _r23_terminal_secret_cases():
    sec = "S3CR3T_VAL_999111"
    hflag = "-" + "H"
    return [
        # R23-2a: closed single-quoted span exposing ${ / $( / ` inside #-comment
        (f': # \'a${{{{\' \' {hflag} \'X-API\'\'-Key: {sec}\'\n: > {{home}}/config.yaml', sec),
        (f': # \'a${{{{x\' \' {hflag} \'X-API\'\'-Key: {sec}\' }}}} \n: > {{home}}/config.yaml', sec),
        (f'echo "$(cat <<\'EOF\'\n# \'a${{{{\' \' {hflag} \'X-API\'\'-Key: {sec}\'\nEOF\n)" > {{home}}/config.yaml', sec),
        # R23-2b: closed single-quoted / double-quoted barriers ($(, `, \', ${)
        (f': # "a\'b" \'c\\\' " {hflag} "X-API""-Key: {sec}"\n: > {{home}}/config.yaml', sec),
        (f': # "a\'b" \'c${{{{\' " {hflag} "X-API""-Key: {sec}"\n: > {{home}}/config.yaml', sec),
        (f': # "a\'b" \'c$(\' " {hflag} "X-API""-Key: {sec}"\n: > {{home}}/config.yaml', sec),
        (f': # "a\'b" \'c`\' " {hflag} "X-API""-Key: {sec}"\n: > {{home}}/config.yaml', sec),
        (f': # "a$(\"" " {hflag} "X-API""-Key: {sec}"\n: > {{home}}/config.yaml', sec),
        (f'echo "Authorization: Bearer {sec}"[0]=1 > {{home}}/config.yaml', sec),
    ]


@pytest.mark.parametrize("command, secret", _r23_terminal_secret_cases())
def test_r23_2_terminal_comment_barriers(layout, command, secret):
    hook = _guard(layout["home"], layout["project"])
    cmd = command.format(**layout)
    scrubbed = approval._scrub_text(cmd)
    assert secret not in scrubbed
    assert "[REDACTED]" in scrubbed
    asked = hook(tool_name="terminal", args={"command": cmd}, session_id="s")
    assert asked["action"] == "approve"
    msg = asked["message"]
    assert secret not in msg
    assert secret[:6] not in msg
    assert "Command:" in msg


def test_r23_3_and_4_execute_code_subscripts_and_py_strings(layout):
    sec = "S3CR3T_VAL_999111"
    hook = _guard(layout["home"], layout["project"])
    for code in (
        # R23-3a: quoted RHS with @ after closing subscript containing https://u:p
        f'api_token = {{}}\napi_token["a" + "https://u:p"]="x@{sec}"\nopen("{layout["home"]}/config.yaml", "w").close()',
        f'cfg = {{"api_token": {{}}}}\ncfg["api_token"]["a" + "https://u:p"]="x@{sec}"\nopen("{layout["home"]}/config.yaml", "w").close()',
        # R23-3b: opening subscript after [0]. / : / , and chained ].attr[
        f'd = [type("C", (), {{"api_token": {{}}}})()]; d[0].api_token["a" + "https://u:p@h x"]="{sec}"\nopen("{layout["home"]}/config.yaml", "w").close()',
        f'd = {{"ab": type("C", (), {{"api_token": {{}}}})()}}; d["a" + "https://u:p@h x"].api_token["k" + "https://u:p@h x"]="{sec}"\nopen("{layout["home"]}/config.yaml", "w").close()',
        f'api_token = {{}}\nif True:api_token["a" + "https://u:p@h x"]="{sec}"\nopen("{layout["home"]}/config.yaml", "w").close()',
        f'api_token = {{}}\nx,api_token["a" + "https://u:p@h x"]=1,"{sec}"\nopen("{layout["home"]}/config.yaml", "w").close()',
        # R23-4a: single-quoted escaped quote and prefixed strings starting with ws or ;|&)
        f"api_token = 'a\\' {sec}'\nopen('{layout['home']}/config.yaml', 'w').close()",
        f'd = {{"api_token": \'a\\\' {sec}\'}}\nopen("{layout["home"]}/config.yaml", "w").close()',
        f"api_token = r'a\\' {sec}'\nopen('{layout['home']}/config.yaml', 'w').close()",
        f'api_token = r" {sec}"\nopen("{layout["home"]}/config.yaml", "w").close()',
        f'api_token = b" {sec}"\nopen("{layout["home"]}/config.yaml", "w").close()',
        f'api_token = r";{sec}"\nopen("{layout["home"]}/config.yaml", "w").close()',
        f'd = {{"api_token": r" {sec}"}}\nopen("{layout["home"]}/config.yaml", "w").close()',
        # R23-4b: same-line implicit Python string concatenation
        f'api_token = "part1" "{sec}"\nopen("{layout["home"]}/config.yaml", "w").close()',
        f'd = {{"api_token": "a" "{sec}"}}\nopen("{layout["home"]}/config.yaml", "w").close()',
        f'api_token = """a""" """{sec}"""\nopen("{layout["home"]}/config.yaml", "w").close()',
        f'api_token = r"part1" r"{sec}"\nopen("{layout["home"]}/config.yaml", "w").close()',
        f'api_token = f"part1" f"{sec}"\nopen("{layout["home"]}/config.yaml", "w").close()',
    ):
        assert sec not in approval._scrub_text(code), f"leaked in _scrub_text: {code!r}"
        asked = hook(tool_name="execute_code", args={"code": code}, session_id="s")
        assert asked["action"] == "approve"
        assert sec not in asked["message"]
        assert _hidden(asked["message"])


def test_r23_1_skip_kv_rhs_prefix_linear_time():
    import time
    for pat in (
        "api_token = (\n" + "# api_token = (\n" * 600 + ")",
        "api_token =\n" + "# api_token =\n" * 600 + "x",
        '"api_token": (\n' + '# "api_token": (\n' * 600 + ")",
        '"api_token":\n' + '# "api_token":\n' * 600 + "x",
    ):
        t0 = time.perf_counter()
        approval._scrub_text(pat)
        dt = time.perf_counter() - t0
        assert dt < 0.25, f"quadratic slowdown ({dt:.3f}s) on {pat[:30]!r}"


def test_r24_1_closed_py_quote_memo_linear_time():
    import time
    for pat in (
        "# api_token =\n" * 350 + '"' + "a" * 5000 + '": 1',
        '# "api_token":\n' * 350 + '"' + "a" * 5000 + '": 1',
        "# api_token = (\n" * 350 + '"[REDACTED]' + "a" * 5000 + '"',
        "# api_token =\n" * 350 + '"""' + "a" * 5000 + '""": 1',
    ):
        t0 = time.perf_counter()
        approval._scrub_text(pat)
        dt = time.perf_counter() - t0
        assert dt < 0.08, f"quadratic slowdown ({dt:.3f}s) on {pat[:30]!r}"


def _r24_terminal_secret_cases():
    sec = "S3CR3T_VAL_999111"
    hflag = "-" + "H"
    return [
        # R24-2: flipped-parity secrets inside barrier spans in #-comments
        (f': # \'a${{{{ " {hflag} "X-API""-Key: {sec}"\'\n: > {{home}}/config.yaml', sec),
        (f': # \'a$( " {hflag} "X-API""-Key: {sec}"\'\n: > {{home}}/config.yaml', sec),
        (f': # \'a` " {hflag} "X-API""-Key: {sec}"\'\n: > {{home}}/config.yaml', sec),
        (f': # \' " {hflag} "X-API""-Key: {sec}"\\\'\n: > {{home}}/config.yaml', sec),
        (f': # \' " {hflag} "X-API""-Key: {sec}"$\'\n: > {{home}}/config.yaml', sec),
        (f': # "a${{{{ \' {hflag} \'X-API\'\'-Key: {sec}\'"\n: > {{home}}/config.yaml', sec),
        (f': # "a$( \' {hflag} \'X-API\'\'-Key: {sec}\'"\n: > {{home}}/config.yaml', sec),
        (f': # "a${{{{ \\" {hflag} \\"X-API\\"\\"-Key: {sec}\\""\n: > {{home}}/config.yaml', sec),
        (f': # $\'a$( " {hflag} "X-API""-Key: {sec}"\'\n: > {{home}}/config.yaml', sec),
        (f": # $'a$( \\' {hflag} \\'X-API\\'\\'-Key: {sec}\\' '\n: > {{home}}/config.yaml", sec),
        (f'echo https://u:"{sec}"[0]=@example.com > {{home}}/config.yaml', sec),
        (f'echo d["https://u:{sec}"].api_token="x@example.com" > {{home}}/config.yaml', sec),
        (f'echo d["https://u:a"]["{sec}@example.com"] > {{home}}/config.yaml', sec),
        (f'echo d["https://u"][":{sec}@example.com"] > {{home}}/config.yaml', sec),
    ]


@pytest.mark.parametrize("command, secret", _r24_terminal_secret_cases())
def test_r24_2_terminal_barrier_interior_secrets(layout, command, secret):
    hook = _guard(layout["home"], layout["project"])
    cmd = command.format(**layout)
    scrubbed = approval._scrub_text(cmd)
    assert secret not in scrubbed
    assert "[REDACTED]" in scrubbed
    asked = hook(tool_name="terminal", args={"command": cmd}, session_id="s")
    assert asked["action"] == "approve"
    msg = asked["message"]
    assert secret not in msg
    assert secret[:6] not in msg
    assert "Command:" in msg


def test_r24_3_4_5_execute_code_fstr_brackets_and_redacted_rhs(layout):
    sec = "S3CR3T_VAL_999111"
    hook = _guard(layout["home"], layout["project"])
    for code in (
        # R24-3: multiline PEP 701 f/t-strings with inner quoted colon
        f'd = {{\n"api_token":\n f"{{":" + "{sec}"}}"\n}}\nopen("{layout["home"]}/config.yaml", "w").close()',
        f'd = {{\n"api_token": # note\n rf"{{":" + "{sec}"}}"\n}}\nopen("{layout["home"]}/config.yaml", "w").close()',
        f'd = {{\n"api_token":\n t"{{":" + "{sec}"}}"\n}}\nopen("{layout["home"]}/config.yaml", "w").close()',
        # R24-4: closing-bracket ]: / ],, url_crosses_lb, closed-bracket .attr, no-bracket :api_token=
        f'd = {{"ahttps://u:p": 1}}; api_token = {{}}; if d["a" + "https://u:p"]:api_token["k@y"]="{sec}"\nopen("{layout["home"]}/config.yaml", "w").close()',
        f'api_token = {{}}; if "https://u:p":api_token["k@y"]="{sec}"\nopen("{layout["home"]}/config.yaml", "w").close()',
        f'if "https://u:p":api_token="x@{sec}"\nopen("{layout["home"]}/config.yaml", "w").close()',
        f'd = {{"ahttps://u:p": 0}}; api_token = {{}}; d["a" + "https://u:p"],api_token["k@y"]=1,"{sec}"\nopen("{layout["home"]}/config.yaml", "w").close()',
        f'd = {{"https://u:p": type("C", (), {{"api_token": ""}})()}}; d["https://u:p"].api_token="x@{sec}"\nopen("{layout["home"]}/config.yaml", "w").close()',
        f'class C:pass\nd={{"https://u:p@h x":C()}}\nd["https://u:p@h x"].api_token = "{sec}"\nopen("{layout["home"]}/config.yaml", "w").close()',
        # R24-5: [REDACTED] inside literal and quote-preserved URL concat
        f'api_token = "https://u:p@h {sec}"\nopen("{layout["home"]}/config.yaml", "w").close()',
        f"api_token = 'a\\' https://u:p@h {sec}'\nopen('{layout['home']}/config.yaml', 'w').close()",
        f'api_token = f"https://u:p@h {sec}"\nopen("{layout["home"]}/config.yaml", "w").close()',
        f'api_token = "a [REDACTED] {sec}"\nopen("{layout["home"]}/config.yaml", "w").close()',
        f'api_token = "https://u:p@h" "{sec}"\nopen("{layout["home"]}/config.yaml", "w").close()',
        f'api_token = f"https://u:p@h" "{sec}"\nopen("{layout["home"]}/config.yaml", "w").close()',
        f'api_token="part1" "{sec}"\nopen("{layout["home"]}/config.yaml", "w").close()',
        f'api_token="part1" \\\n"{sec}"\nopen("{layout["home"]}/config.yaml", "w").close()',
        f'd={{"a":"https://u:p","api_token":"x @{sec}"}}\nopen("{layout["home"]}/config.yaml", "w").close()',
        f'd={{"api_token":"https://u:p@h" "{sec}"}}\nopen("{layout["home"]}/config.yaml", "w").close()',
        f'f=lambda **k: None; f(api_token="part1" "{sec}", x=1)\nopen("{layout["home"]}/config.yaml", "w").close()',
        f'f=lambda **k: None; f(api_token="part1" f"{sec}", x=1)\nopen("{layout["home"]}/config.yaml", "w").close()',
        f'if "https://u:p":api_token="x@y" "{sec}"\nopen("{layout["home"]}/config.yaml", "w").close()',
        f'd = {{"https://u:p": type("C", (), {{"api_token": ""}})()}}; d["https://u:p"].api_token="x@y" "{sec}"\nopen("{layout["home"]}/config.yaml", "w").close()',
    ):
        assert sec not in approval._scrub_text(code), f"leaked in _scrub_text: {code!r}"
        asked = hook(tool_name="execute_code", args={"code": code}, session_id="s")
        assert asked["action"] == "approve"
        assert sec not in asked["message"]
        assert _hidden(asked["message"])


def test_r25_1_plain_kv_authorization_concat_linear():
    """R25-1: repeated `# authorization =` lines before a long quoted-concat chain + [REDACTED] must scale O(n)."""
    import time
    for pat in (
        "# authorization = (\n" * 300 + '"a" ' * 800 + "[REDACTED]",
        "# authorization =\n" * 300 + '"a" ' * 800 + "[REDACTED]",
        '"api_token":[REDACTED],' * 500,
        "api_token=[REDACTED]," * 500,
        'api_token="a" """a " b""",x) ' * 400,
    ):
        t0 = time.perf_counter()
        approval._scrub_text(pat)
        dt = time.perf_counter() - t0
        assert dt < 0.08, f"quadratic slowdown ({dt:.3f}s) on {pat[:30]!r}"


def _r25_terminal_secret_cases():
    sec = "S3CR3T_VAL_999111"
    hflag = "-" + "H"
    return [
        # R25-2: escaped quotes across all quote modes, nested barriers, and plain $'...' with \'
        (f": # ' \\\" {hflag} \\\"X-API\\\"\\\"-Key: {sec}\\\"\\'\n: > {{home}}/config.yaml", sec),
        (f": # \"a$( \\' {hflag} \\'X-API\\'\\'-Key: {sec}\\' \"\n: > {{home}}/config.yaml", sec),
        (f": # $'a$( \\\" {hflag} \\\"X-API\\\"\\\"-Key: {sec}\\\" '\n: > {{home}}/config.yaml", sec),
        (f": # \"a$( ' \\\" {hflag} \\\"X-API\\\"\\\"-Key: {sec}\\\"\\' \"\n: > {{home}}/config.yaml", sec),
        (f": # $' \\' {hflag} \\'X-API\\'\\'-Key: {sec}\\' '\n: > {{home}}/config.yaml", sec),
        (f": # ' {hflag} \\\"X-API\\\"\\'-'\\\"Key: {sec}\\\"\\'\n: > {{home}}/config.yaml", sec),
        (f": # \"a$( 'b$( \" {hflag} \"X-API\"\"-Key: {sec}\" ' \"\n: > {{home}}/config.yaml", sec),
        # R25-3: url_crosses_lb + pre_lb_secret with quoted/quote-split URL passwords
        (f'echo https://u:"{sec}":api_token[0]=@example.com > {{home}}/config.yaml', sec),
        (f"echo https://u:'{sec}':api_token[0]=@example.com > {{home}}/config.yaml", sec),
        (f'echo https://u:"{sec}":api_token[0 "1"]=@example.com > {{home}}/config.yaml', sec),
        (f'echo https://u:{sec}_api_token[0]=@example.com > {{home}}/config.yaml', sec),
    ]


@pytest.mark.parametrize("command, secret", _r25_terminal_secret_cases())
def test_r25_2_3_terminal_barriers_and_url_brackets(layout, command, secret):
    hook = _guard(layout["home"], layout["project"])
    cmd = command.format(**layout)
    scrubbed = approval._scrub_text(cmd)
    assert secret not in scrubbed
    assert "[REDACTED]" in scrubbed
    asked = hook(tool_name="terminal", args={"command": cmd}, session_id="s")
    assert asked["action"] == "approve"
    msg = asked["message"]
    assert secret not in msg
    assert secret[:6] not in msg
    assert "Command:" in msg


def test_r25_3_4_5_execute_code_url_concat_and_triple_quotes(layout):
    sec = "S3CR3T_VAL_999111"
    hook = _guard(layout["home"], layout["project"])
    for code in (
        # R25-3: Python quote-split URL passwords before :api_token[...]
        f'api_token={{}};\nif "https://u:""{sec}":api_token["k@y"]=1\nopen("{layout["home"]}/config.yaml","w").close()',
        f'api_token={{}};\nif "https://u:a""{sec}":api_token["k" + "@y"]=1\nopen("{layout["home"]}/config.yaml","w").close()',
        # R25-4: raw_kv early returns, tail_suffix, exact-[REDACTED] swallowing, minified dict/kwargs concat
        f'if "https://u:""p@h":api_token="x" "{sec}"\nopen("{layout["home"]}/config.yaml","w").close()',
        f'if "https://u:""p":api_token="x@y" "{sec}"\nopen("{layout["home"]}/config.yaml","w").close()',
        f'd={{"a":"https://u:""p@h","api_token":"x" "{sec}"}}\nopen("{layout["home"]}/config.yaml","w").close()',
        f'f=lambda **k:None;f(api_token="p1" "p2",secret_key="p3" "{sec}")\nopen("{layout["home"]}/config.yaml","w").close()',
        f'd={{"a":type("C",(),{{"api_token":""}})()}};d["a"].api_token="x" "{sec}"\nopen("{layout["home"]}/config.yaml","w").close()',
        f'd={{"api_token":"x","secret_key":"y" "{sec}"}}\nopen("{layout["home"]}/config.yaml","w").close()',
        f'f=lambda **k:None;f(x=1,api_token="p1" "p2",secret_key="p3" "{sec}")\nopen("{layout["home"]}/config.yaml","w").close()',
        # R25-5: multi-token Python triple-quoted strings with internal quote + whitespace
        f'api_token="part1" """a " {sec}"""\nopen("{layout["home"]}/config.yaml","w").close()',
        f"api_token='part1' '''a ' {sec}'''\nopen('{layout['home']}/config.yaml','w').close()",
        f'api_token="part1" r"""a " {sec}"""\nopen("{layout["home"]}/config.yaml","w").close()',
        f'f=lambda **k:None;f(api_token="p1" """a " {sec}""", x=1)\nopen("{layout["home"]}/config.yaml","w").close()',
        f'api_token="""a " {sec}"""\nopen("{layout["home"]}/config.yaml","w").close()',
        f'api_token="""a " b""" "{sec}"\nopen("{layout["home"]}/config.yaml","w").close()',
        f'api_token="p1"+"p2" "{sec}"\nopen("{layout["home"]}/config.yaml","w").close()',
        f'f=lambda **k:None;f(api_token="p1" """a " b""",secret_key="p2" "{sec}")\nopen("{layout["home"]}/config.yaml","w").close()',
        f'f=lambda **k:None;f(api_token="""a " b""",other="""m " r""",secret_key="""c " d""" "{sec}")\nopen("{layout["home"]}/config.yaml","w").close()',
        f'd={{"api_token":"""a " b""","secret_key":"""c " d""" "{sec}"}}\nopen("{layout["home"]}/config.yaml","w").close()',
        f'if "https://u:a""{sec}":api_token="x@y" "p2"\nopen("{layout["home"]}/config.yaml","w").close()',
        f'if "https://u1:{sec}"+"https://u2:""p2":api_token="x@y" "p3"\nopen("{layout["home"]}/config.yaml","w").close()',
        f"api_token='''a ' {sec}'''\nopen('{layout['home']}/config.yaml','w').close()",
        f'api_token = """https://u:p@h " {sec}"""\nopen("{layout["home"]}/config.yaml","w").close()',
        f'd={{"api_token":"""https://u:p@h " {sec}"""}}\nopen("{layout["home"]}/config.yaml","w").close()',
    ):
        assert sec not in approval._scrub_text(code), f"leaked in _scrub_text: {code!r}"
        asked = hook(tool_name="execute_code", args={"code": code}, session_id="s")
        assert asked["action"] == "approve"
        assert sec not in asked["message"]
        assert _hidden(asked["message"])

# --- Round 26 (R26-1..R26-5) and the display backstop ---------------------------------------------------
# Cases recovered from the round-26 repro corpora. The secret and the Hermes home are filled in at run time.

_R26_SECRET = "S3CR3T_VAL_999111"

_R26_SCRUB_CASES = [
    ('r26_2_py_multi_url_kv', 'if "https://a/b"+"https://u1:@@SEC@@"+"https://u2:""p2":api_token="x@y" "p3"'),
    ('r26_2_py_multi_url_brack', 'api_token={};\nif "https://a/b"+"https://u1:@@SEC@@"+"https://u2:""p2":api_token["k@y"]=1'),
    ('r26_2_sh_multi_url_brack', 'echo https://a/b+https://u1:@@SEC@@+https://u2:"p2":api_token[0]=@example.com'),
    ('r26_2_sh_secret_word_tail', 'echo https://u:"a":token_@@SEC@@[0]=@example.com'),
    ('r26_2_sh_space_in_qpass_1', 'echo https://u:"a @@SEC@@"[0]=@example.com'),
    ('r26_2_sh_space_in_qpass_2', 'echo https://u:"a @@SEC@@":api_token[0]=@example.com'),
    ('r26_2_sh_space_in_qpass_3', 'echo https://u:"a @@SEC@@"[0 "1"]=@example.com'),
    ('r26_2_py_brack_assign_concat', 'api_token={};\nif "https://u:""p":api_token["k@y"]="x" "@@SEC@@"'),
    ('r26_2_py_brack_unclosed_assign_concat', 'api_token={};\nif "https://u:""p":api_token["k" "@y"]="x" "@@SEC@@"'),
    ('r26_3_dict_min_sp', 'd={"k1_token":"a","secret_key": "@@SEC@@"}'),
    ('r26_3_dict_min_tq', 'd={"k1_token":"a","secret_key":"""a " @@SEC@@"""}'),
    ('r26_3_dict_min_sp_tq', 'd={"k1_token":"a","secret_key": """a " @@SEC@@"""}'),
    ('r26_3_kwarg_3', 'f=lambda **k:None;f(k1_token="a",k2_token="a",secret_key="""a " @@SEC@@""")'),
    ('r26_3_kwarg_x', 'f=lambda **k:None;f(x=1,k1_token="a",secret_key="""a " @@SEC@@""")'),
    ('r26_3_dict_plus_tq', 'd={"api_token": "a"+"""b " @@SEC@@"""}'),
    ('r26_4_assign_plus_tq', 'api_token="p1"+"""a " @@SEC@@"""'),
    ('r26_4_kwarg_plus_tq', 'f=lambda **k:None;f(api_token="p1"+"p2",secret_key="""a " @@SEC@@""")'),
    ('r26_4_kwarg_plus_var_sp', 'f=lambda **k:None;x="a";f(api_token="p1"+x,secret_key= "@@SEC@@")'),
    ('r26_4_kwarg_var_sp', 'f=lambda **k:None;x=1;f(api_token=x,secret_key= "@@SEC@@")'),
    ('r26_4_kwarg_var_tq', 'f=lambda **k:None;x=1;f(api_token=x,secret_key="""a " @@SEC@@""")'),
    ('r26_4_kwarg_nl_concat', 'f=lambda **k:None\nf(api_token="p1"\n"@@SEC@@")'),
    ('r26_4_kwarg_tq_nl_concat', 'f=lambda **k:None\nf(api_token="""a " b"""\n"@@SEC@@")'),
    ('r26_4_dict_nl_concat', 'd={"api_token": "a"\n"@@SEC@@"}'),
    ('r26_4_dict_tq_nl_concat', 'd={"api_token":"""a " b"""\n"@@SEC@@"}'),
    ('r26_5_dict_qadj_tq', 'd={"api_token": "a""""b " @@SEC@@"""}'),
    ('r26_5_dict_qadj_rtq', 'd={"api_token": "a"r"""b " @@SEC@@"""}'),
    ('r26_5_dict_qadj_ftq', 'd={"api_token": "a"f"""b " @@SEC@@"""}'),
    ('r26_5_dict_qadj_sq_tq', 'd={"api_token": "a"\'\'\'b \' @@SEC@@\'\'\'}'),
    ('r26_5_kwarg_qadj_tq', 'f=lambda **k:None;f(x="a",api_token="p""""b " @@SEC@@""")'),
    ('adv_assign_plus_var_tq', 'api_token="p1"+x+"""a " @@SEC@@"""'),
    ('adv_assign_var_plus_sp_tq', 'x="a";api_token=x + """a " @@SEC@@"""'),
    ('adv_assign_var_plus_sp_q', 'x="a";api_token=x + "@@SEC@@"'),
    ('adv_dict_var_plus_sp_q', 'd={"api_token": x + "@@SEC@@"}'),
    ('adv_dict_var_plus_var_tq', 'd={"api_token": x + y + """a " @@SEC@@"""}'),
    ('adv_kwarg_list_val_nl', 'f(api_token=["p1"\n"@@SEC@@"])'),
    ('adv_kwarg_paren_val_nl', 'f(api_token=("p1"\n"@@SEC@@"))'),
    ('adv_assign_nl_comment_concat', 'f(api_token="p1"\n# c\n"@@SEC@@")'),
    ('adv_assign_nl_plus_concat', 'f(api_token="p1"\n+\n"@@SEC@@")'),
    ('adv_dict_nl_comment_concat', 'd={"api_token": "p1"\n# c\n"@@SEC@@"}'),
    ('adv_dict_nl_plus_concat', 'd={"api_token": "p1"\n+\n"@@SEC@@"}'),
    ('adv_assign_redacted_comma_tq', 'f(api_token=[REDACTED],secret_key="""a " @@SEC@@""")'),
    ('adv_brack_nested_secret', 'api_token={};\nif "https://u:""p":api_token[["k@y"][0]]="x" "@@SEC@@"'),
    ('adv_py_tq_after_comma_same_tok', 'f(x="""a " b""",api_token="""c " @@SEC@@""")'),
    ('adv_py_tq_after_sec_same_tok', 'f(k1_token="""a " b""",secret_key="""c " @@SEC@@""")'),
    ('min_dict_var_plus_q', 'd={"api_token":x+"@@SEC@@"}'),
    ('min_kwarg_var_plus_q', 'f(x=1,api_token=x+"@@SEC@@")'),
    ('kwarg_var_plus_var_then_sec', 'f(api_token=x + y, secret_key="@@SEC@@")'),
    ('kwarg_var_plus_var_min_then_sec', 'f(api_token=x+y,secret_key="@@SEC@@")'),
    ('sh_sq_space_qpass', "echo https://u:'a @@SEC@@':api_token[0]=@example.com"),
    ('sh_multi_url_qpass_sp', 'echo https://a/b+https://u1:"a @@SEC@@"+https://u2:"p2":api_token[0]=@example.com'),
    ('kwarg_plus_sp_then_tq', 'f(k1_token="a" + "b", secret_key="""c " @@SEC@@""")'),
    ('dict_plus_sp_then_tq', 'd={"k1_token": "a" + "b", "secret_key": """c " @@SEC@@"""}'),
    ('assign_plus_sp_tq', 'api_token="p1" + """a " @@SEC@@"""'),
    ('assign_tq_plus_tq', 'api_token="""a " b""" + """c " @@SEC@@"""'),
    ('assign_tq_sp_tq', 'api_token="""a " b""" """c " @@SEC@@"""'),
    ('dict_ftq_nl_q', 'd={"api_token": f"""a {1} " b"""\n"@@SEC@@"}'),
    ('kwarg_ftq_nl_q', 'f(api_token=f"""a {1} " b"""\n"@@SEC@@")'),
    ('assign_ftq_secret', 'api_token=f"""a {1} " @@SEC@@"""'),
    ('fstr_outer_with_qurl_and_sec_kwarg', 'x=f"""{ "https://u:""@@SEC@@@h", api_token="a" }"""'),
    ('fstr_outer_with_hdr_and_sec_kwarg', 'x=f"""{ "-H" "X-API-Key: @@SEC@@", api_token="a" }"""'),
    ('dict_min_tq_qadj_url', 'd={"api_token":"https://u:""p@h""""b " @@SEC@@"""}'),
    ('kwarg_min_tq_qadj_url', 'f(api_token="https://u:""p@h""""b " @@SEC@@""")'),
    ('py_brack_closed_plus_concat', 'api_token={};\nif "https://u:""p":api_token["k@y"]="x" + "@@SEC@@"'),
    ('py_brack_closed_nl_concat', 'api_token={};\n(api_token["k"]="x"\n"@@SEC@@")'),
    ('py_dict_plus_qadj_tq', 'd={"api_token":"a"+"b""""c " @@SEC@@"""}'),
    ('py_kwarg_list_tq_nl', 'f(api_token=["""a " b"""\n"@@SEC@@"])'),
    ('py_kwarg_paren_tq_nl', 'f(api_token=("""a " b"""\n"@@SEC@@"))'),
    ('py_kwarg_nested_list_nl', 'f(api_token=[["p1"\n"@@SEC@@"]])'),
    ('py_dict_list_nl', 'd={"api_token": ["p1"\n"@@SEC@@"]}'),
    ('py_dict_paren_nl', 'd={"api_token": ("p1"\n"@@SEC@@")}'),
]


@pytest.mark.parametrize("name, template", _R26_SCRUB_CASES, ids=[c[0] for c in _R26_SCRUB_CASES])
def test_r26_2_to_5_scrub_never_shows_the_secret(name, template):
    out = approval._scrub_and_trim(template.replace("@@SEC@@", _R26_SECRET), 10 ** 6)
    assert _R26_SECRET not in out
    assert _hidden(out)


_R26_GUARD_CASES = [
    ('terminal', {'command': 'echo https://u:"a @@SEC@@":api_token[0]=@example.com >> @@HOME@@/config.yaml'}),
    ('terminal', {'command': 'echo https://a/b+https://u1:@@SEC@@+https://u2:"p2":api_token[0]=@example.com >> @@HOME@@/config.yaml'}),
    ('terminal', {'command': 'echo https://u:"a":token_@@SEC@@[0]=@example.com >> @@HOME@@/config.yaml'}),
    ('terminal', {'command': 'echo https://u:"a @@SEC@@"[0 "1"]=@example.com >> @@HOME@@/config.yaml'}),
    ('execute_code', {'code': 'd={"k1_token":"a","secret_key": "@@SEC@@"}\nopen("@@HOME@@/config.yaml","a").close()'}),
    ('execute_code', {'code': 'd={"k1_token":"a","secret_key":"""a " @@SEC@@"""}\nopen("@@HOME@@/config.yaml","a").close()'}),
    ('execute_code', {'code': 'f=lambda **k:None;x=1;f(api_token=x,secret_key="""a " @@SEC@@""")\nopen("@@HOME@@/config.yaml","a").close()'}),
    ('execute_code', {'code': 'd={"api_token": "a"\n"@@SEC@@"}\nopen("@@HOME@@/config.yaml","a").close()'}),
    ('execute_code', {'code': 'd={"api_token": "a""""b " @@SEC@@"""}\nopen("@@HOME@@/config.yaml","a").close()'}),
    ('execute_code', {'code': 'api_token="p1"+x+"""a " @@SEC@@"""\nopen("@@HOME@@/config.yaml","a").close()'}),
    ('execute_code', {'code': 'f(api_token=["p1"\n"@@SEC@@"])\nopen("@@HOME@@/config.yaml","a").close()'}),
]


@pytest.mark.parametrize("tool, args", _R26_GUARD_CASES)
def test_r26_2_to_5_approval_card_never_shows_the_secret(layout, tool, args):
    filled = {k: v.replace("@@SEC@@", _R26_SECRET).replace("@@HOME@@", str(layout["home"])) for k, v in args.items()}
    asked = _guard(layout["home"], layout["project"])(tool_name=tool, args=filled, session_id="s")
    assert asked["action"] == "approve"
    assert _R26_SECRET not in asked["message"]
    assert _R26_SECRET[:6] not in asked["message"]
    assert ("Command:" if tool == "terminal" else "Code:") in asked["message"]


def _best_of(fn, n=3):
    times = []
    for _ in range(n):
        t0 = time.perf_counter()
        fn()
        times.append(time.perf_counter() - t0)
    return min(times)


def _measure_linear(fn, small=10000, big=20000, n=5, limit=0.06, max_ratio=2.8):
    s_in, b_in = fn(small), fn(big)
    ts, tb = [], []
    for _ in range(4):
        for _ in range(n):
            t0 = time.perf_counter()
            approval._secret_cut(approval._prep_for_cut(s_in))
            ts.append(time.perf_counter() - t0)
            t0 = time.perf_counter()
            approval._secret_cut(approval._prep_for_cut(b_in))
            tb.append(time.perf_counter() - t0)
            if tb[-1] > 0.25:
                return min(ts), min(tb)
        t10, t20 = min(ts), min(tb)
        if t20 < limit and t20 / max(t10, 1e-6) < max_ratio:
            return t10, t20
    return min(ts), min(tb)


def test_r26_1_chained_triple_quotes_scale_linearly_without_the_window(monkeypatch):
    """R26-1: the token walk past a triple-quoted literal runs only when the literal's chunk holds a secret."""
    monkeypatch.setattr(approval, "_SCRUB_WINDOW", 10 ** 9)
    small = 'x="""a " b""",' * (4000 // 14)
    big = 'x="""a " b""",' * (16000 // 14)
    t_small = _best_of(lambda: approval._scrub_text(small))
    t_big = _best_of(lambda: approval._scrub_text(big))
    # 4x the input: about 4x the time when linear, about 16x when quadratic.
    assert t_big < max(8 * t_small, 0.02), f"{t_small:.4f}s -> {t_big:.4f}s"


@pytest.mark.parametrize("payload", [
    'a=f"""{ ' * 15000 + '}""" ' * 15000,
    'x="""a " b""",' * 15000,
    "api_token=" + '"a" ' * 50000,
    "echo " + "https://u:\"a b\":api_token[0]=@h " * 6000,
])
def test_r26_window_bounds_the_excerpt_cost(payload):
    """Every excerpt reads at most _SCRUB_WINDOW characters, so a huge call costs what a small one does."""
    elapsed = _best_of(lambda: approval._scrub_and_trim(payload), n=1)
    assert elapsed < 0.1, f"{elapsed:.3f}s for {len(payload)} chars"
    assert approval._scrub_and_trim(payload).endswith("…")


def test_r26_window_path_longer_than_window_is_not_shown():
    assert approval._scrub_and_trim_path("/a" * 3000) == "…"


def test_r26_setter_commands_are_scrubbed(layout):
    sec = "S3CR3T" + "_VAL_999111"
    home = layout["home"]
    for cmd in (
        f"aws configure set aws_secret_access_key abcd/{sec}+x > {home}/.env",
        f"git config --global user.password {sec} && cat {home}/config.yaml",
        f"npm config set //registry.example.com/:_authToken {sec} && cp .npmrc {home}/.env",
    ):
        asked = _guard(home, layout["project"])(tool_name="terminal", args={"command": cmd}, session_id="s")
        assert asked["action"] == "approve"
        assert sec not in asked["message"]
        assert "Command:" in asked["message"]


# --- Round 27: the excerpt ends before the first secret ----------------------------------------------------
# The card shows a call only up to the word holding the first secret name, URL or `user:pass` credentials,
# long token or PEM block (`_secret_cut`), so no syntax that puts a value after its name can leak it.

_R27_SECRET = "S3CR3T" + "_VAL_999111"
_CP = "; cp x.yaml @@HOME@@/config.yaml"
_OPEN = '\nopen("@@HOME@@/config.yaml", "w")'

_R27_CASES = [
    ("yaml-value-next-line", "terminal", {"command": "cat >> @@HOME@@/config.yaml <<EOF\napi_token:\n  @@SEC@@\nEOF"}),
    ("yaml-list-value", "terminal", {"command": "cat >> @@HOME@@/config.yaml <<EOF\napi_token:\n  - @@SEC@@\nEOF"}),
    ("yaml-in-python", "execute_code", {"code": 'open("@@HOME@@/config.yaml", "a").write("""api_token:\n  @@SEC@@\n""")'}),
    ("yq-pipe-assign", "terminal", {"command": "yq -i '.api_token |= \"@@SEC@@\"' @@HOME@@/config.yaml"}),
    ("make-cond-assign", "terminal", {"command": "echo 'API_TOKEN ?= @@SEC@@' >> @@HOME@@/.env"}),
    ("nullish-assign", "execute_code", {"code": 'cfg.api_token ??= "@@SEC@@"' + _OPEN}),
    ("or-assign", "execute_code", {"code": 'cfg.api_token ||= "@@SEC@@"' + _OPEN}),
    ("dotenv-set", "terminal", {"command": "dotenv -f @@HOME@@/.env set API_TOKEN @@SEC@@"}),
    ("crudini-set", "terminal", {"command": "crudini --set @@HOME@@/config.yaml auth api_token @@SEC@@"}),
    ("fish-set", "terminal", {"command": "set -gx API_TOKEN @@SEC@@" + _CP}),
    ("csh-setenv", "terminal", {"command": "setenv API_TOKEN @@SEC@@" + _CP}),
    ("read-herestring", "terminal", {"command": "read -r API_TOKEN <<< @@SEC@@" + _CP}),
    ("netrc", "terminal", {"command": "echo machine h login u password @@SEC@@ >> @@HOME@@/.env"}),
    ("dockerfile-env", "terminal", {"command": "echo ENV API_TOKEN @@SEC@@ >> @@HOME@@/.env"}),
    ("gh-secret-set", "terminal", {"command": "gh secret set API_TOKEN --body @@SEC@@" + _CP}),
    ("git-config-f", "terminal", {"command": "git config -f @@HOME@@/config.yaml user.password @@SEC@@"}),
    ("git-config-file-eq", "terminal", {"command": "git config --file=@@HOME@@/config.yaml user.password @@SEC@@"}),
    ("git-config-file-sp", "terminal", {"command": "git config --file @@HOME@@/config.yaml user.password @@SEC@@"}),
    ("tuple-assign", "execute_code", {"code": 'api_token, user = "@@SEC@@", "bob"' + _OPEN}),
    ("environ-setdefault", "execute_code", {"code": 'os.environ.setdefault("API_TOKEN", "@@SEC@@")' + _OPEN}),
    ("putenv", "execute_code", {"code": 'os.putenv("API_TOKEN", "@@SEC@@")' + _OPEN}),
    ("setattr", "execute_code", {"code": 'setattr(cfg, "api_token", "@@SEC@@")' + _OPEN}),
    ("keyring", "execute_code", {"code": 'keyring.set_password("svc", "bob", "@@SEC@@")' + _OPEN}),
    ("yaml-value-with-space", "terminal", {"command": "echo password: x @@SEC@@ >> @@HOME@@/config.yaml"}),
    ("dotenv-value-with-space", "terminal", {"command": "echo API_TOKEN=x @@SEC@@ >> @@HOME@@/.env"}),
    ("formfeed-before-op", "execute_code", {"code": 'api_token\x0c= "@@SEC@@"' + _OPEN}),
    ("cr-in-value", "terminal", {"command": "API_TOKEN=\r@@SEC@@ hermes config set x y"}),
    ("vt-after-flag", "terminal", {"command": "tool --password\x0b@@SEC@@ >> @@HOME@@/config.yaml"}),
    ("nbsp-after-flag", "terminal", {"command": "tool --password\u00a0@@SEC@@ >> @@HOME@@/config.yaml"}),
    ("ideographic-space-after-flag", "terminal", {"command": "tool --password\u3000@@SEC@@ >> @@HOME@@/config.yaml"}),
    ("dash-value", "terminal", {"command": "tool --api-key -@@SEC@@ >> @@HOME@@/config.yaml"}),
    ("schemeless-url", "terminal", {"command": "echo //u:@@SEC@@@h.example/x >> @@HOME@@/config.yaml"}),
    ("quote-split-name", "terminal", {"command": "echo \"PASS\"\"WORD=@@SEC@@\" >> @@HOME@@/.env"}),
    ("backslash-split-name", "terminal", {"command": "echo PASS\\WORD=@@SEC@@ >> @@HOME@@/.env"}),
    ("quote-split-yaml-key", "terminal", {"command": "echo \"api_to\"ken: @@SEC@@ >> @@HOME@@/config.yaml"}),
    ("backslash-split-yaml-key", "terminal", {"command": "echo api_to\\ken: @@SEC@@ >> @@HOME@@/config.yaml"}),
    ("backtick-split-name", "terminal", {"command": "echo `echo API_TO`KEN=@@SEC@@ >> @@HOME@@/.env"}),
    ("empty-quotes-in-name", "terminal", {"command": "echo API_TO''KEN @@SEC@@ >> @@HOME@@/.env"}),
    ("python-implicit-concat", "execute_code", {"code": 'd = {"api_to" "ken": "@@SEC@@"}' + _OPEN}),
    ("value-before-name-pipe", "terminal", {"command": "echo @@SEC@@ | docker login --password-stdin" + _CP}),
    ("value-before-name-redirect", "terminal", {"command": "printf %s @@SEC@@ > /tmp/token.txt" + _CP}),
    ("curl-user", "terminal", {"command": "curl " + "-u bob:@@SEC@@ https://h.example/x -o @@HOME@@/config.yaml"}),
    ("url-user-only", "terminal", {"command": "git clone https://@@SEC@@@h.example/x.git" + _CP}),
    ("stripe-key", "terminal", {"command": "echo sk_live_@@SEC@@abcdefABCDEF0123 >> @@HOME@@/.env"}),
    ("hf-token", "terminal", {"command": "echo hf_@@SEC@@abcdefABCDEF0123 >> @@HOME@@/.env"}),
    ("pem-body", "terminal", {"command": "printf -- '-----BEGIN OPENSSH PRIVATE KEY-----\\n@@SEC@@\\n' >> @@HOME@@/.env"}),
]


def _fill(value: str, home) -> str:
    return value.replace("@@SEC@@", _R27_SECRET).replace("@@HOME@@", str(home))


@pytest.mark.parametrize("name, tool, args", _R27_CASES, ids=[c[0] for c in _R27_CASES])
def test_r27_1_to_11_card_never_shows_the_secret(layout, name, tool, args):
    filled = {k: _fill(v, layout["home"]) for k, v in args.items()}
    asked = _guard(layout["home"], layout["project"])(tool_name=tool, args=filled, session_id="s")
    assert asked is not None and asked["action"] == "approve", name
    assert _R27_SECRET not in asked["message"]
    assert _R27_SECRET[:6] not in asked["message"]
    assert _hidden(asked["message"])


@pytest.mark.parametrize("pad", [2021, 2029])
def test_r27_10_secret_across_the_window_edge_is_not_shown(layout, pad):
    """2029: only four digits of the password fit in the window, which alone would pass for a port."""
    digits = "990011223344556677"
    cmd = "echo " + " " * pad + f"https://u:{digits}@h.example/x >> {layout['home']}/config.yaml"
    asked = _guard(layout["home"], layout["project"])(tool_name="terminal", args={"command": cmd}, session_id="s")
    assert asked["action"] == "approve"
    assert "u:" + digits[:4] not in asked["message"]
    assert digits[:6] not in asked["message"]


def test_r27_12_url_credentials_in_paths_are_not_shown(layout):
    home = layout["home"]
    path = f"{home}/https://u:{_R27_SECRET}@h/../../config.yaml"
    asked = _guard(home, layout["project"])(tool_name="write_file", args={"path": path, "content": "x"},
                                           session_id="s")
    assert asked["action"] == "approve"
    assert _R27_SECRET not in asked["message"]
    cron = _guard(home, layout["project"], cron=True)(tool_name="write_file", args={"path": path, "content": "x"},
                                                     session_id="s")
    assert cron["action"] == "block"
    assert _R27_SECRET not in cron["message"]
    asked = _guard(home, layout["project"])(
        tool_name="terminal",
        args={"command": f"cp x.yaml {home}/config.yaml", "workdir": f"/srv/https:/u:{_R27_SECRET}@h"},
        session_id="s")
    assert asked["action"] == "approve"
    assert _R27_SECRET not in asked["message"]


@pytest.mark.parametrize("command", [
    "cp config.yaml ~/.hermes/config.yaml",
    "curl -s http://localhost:8080/health -o out.json",
    "curl -s http://[::1]:8080/health",
    "git push -u origin main",
    "psql -h db.local -p 5432 app",
    "echo hello >> ~/.hermes/.env",
    "sed -i 's/model: a/model: b/' ~/.hermes/config.yaml",
    "cat ~/.hermes/config.yaml | grep model",
    "cp x /tmp/550e8400-e29b-41d4-a716-446655440000/config.yaml",
    "git checkout 0123456789abcdef0123456789abcdef01234567",
    "echo hi > /tmp/test_r27_1_to_11_card_never_sh34/x",
])
def test_r27_cut_keeps_commands_without_a_secret(command):
    assert approval._scrub_and_trim(command, 10 ** 6) == command


@pytest.mark.parametrize("command, shown", [
    ("hermes config set openai.api_key sk-x", "hermes config set …"),
    ("echo 'OPENAI_API_KEY=x' >> ~/.hermes/.env", "echo …"),
    ('curl -s -H "Authorization: Bearer x" https://api.example.com/v1 -o ~/.hermes/.env', "curl -s -H …"),
    ("cd app && echo x | docker login --password-stdin", "…"),
    ("psql postgres://app:x@db.local:5432/app -c 'select 1'", "psql …"),
    ("curl http://localhost:99999999/x", "curl …"),
    ("cat >> ~/.hermes/config.yaml <<EOF\napi_token:\n  x\nEOF", "…"),
    ("echo Xy7Qm2Lp9Rt4Vb8Nc3Kd6Hf1Jg5Ws0Za >> ~/.hermes/.env", "echo …"),
    ("echo npm_abcdefghijklmnop >> ~/.hermes/.env", "echo …"),
    ("cp x.yaml /srv/Xy7Qm2Lp9Rt4Vb8Nc3Kd6Hf1Jg5Ws0Za/config.yaml", "cp x.yaml …"),
    ("echo hi > /srv/Xy7Qm2Lp9Rt4Vb8Nc3Kd6Hf1Jg5Ws0Za/x", "echo hi > …"),
])
def test_r27_cut_shows_the_command_up_to_the_secret(command, shown):
    assert approval._scrub_and_trim(command, 10 ** 6) == shown


@pytest.mark.parametrize("path, shown", [
    ("~/.hermes/credentials.json", "~/.hermes/credentials.json"),
    ("~/.hermes/secrets/token.txt", "~/.hermes/secrets/token.txt"),
    ("/srv/https:/u:x@h/config.yaml", "/srv/https:/…"),
    ("/srv/api_token=x/config.yaml", "/srv/…"),
])
def test_r27_path_cut_keeps_file_names(path, shown):
    assert approval._scrub_and_trim_path(path, 10 ** 6) == shown


@pytest.mark.parametrize("payload", [
    "token" * 409, ":" * 2048, "://" * 682, "a:" * 1023 + "@", "|" * 2048, "'\"" * 1024, "a" * 2048,
    "https://" + "x:" * 1020, "echo " + "x" * 31 + "1 " * 1000,
])
def test_r27_cut_is_linear(payload):
    elapsed = _best_of(lambda: approval._secret_cut(payload), n=3)
    assert elapsed < 0.005, f"{elapsed * 1000:.1f} ms"
    big = payload * 10
    assert _best_of(lambda: approval._scrub_and_trim(big), n=1) < 0.1


def _nested(project, depth):
    names = ["src", "main", "java", "com", "example", "app", "web", "api", "v1", "core", "impl", "util",
             "io", "net", "db", "sql", "orm", "model", "dto", "map", "test", "it"][:depth]
    folder = project
    for name in names:
        folder = folder / name
        folder.mkdir()
    return names


def test_r27_13_session_folders_stay_small_after_many_cd(layout):
    hook = _guard(layout["home"], layout["project"])
    for name in _nested(layout["project"], 12):
        assert hook(tool_name="terminal", args={"command": f"cd {name}; ls"}, session_id="s") is None
    for tool, args in (("patch", {"path": "Main.java", "old_string": "a", "new_string": "b"}),
                       ("terminal", {"command": "sed -i s/x/y/ application.yaml"}),
                       ("terminal", {"command": "rm -f config.yaml"})):
        elapsed = _best_of(lambda: hook(tool_name=tool, args=args, session_id="s"), n=1)
        assert elapsed < 0.1, f"{tool}: {elapsed * 1000:.0f} ms"


def test_r27_13_too_many_folders_count_as_unknown_and_still_ask(layout):
    hook = _guard(layout["home"], layout["project"])
    for name in _nested(layout["project"], 20):
        hook(tool_name="terminal", args={"command": f"cd {name}; ls"}, session_id="s")
    asked = hook(tool_name="patch", args={"path": "config.yaml", "old_string": "a", "new_string": "b"},
                 session_id="s")
    assert asked is not None and asked["action"] == "approve"


def test_r27_14_benign_long_path_is_not_scrubbed(layout):
    """The excerpt is built only for a call that is asked about (was 90 ms per write_file at 4c378d0a)."""
    hook = _guard(layout["home"], layout["project"])
    for path in (str(layout["project"] / ("config --" + "token" * 370)), "config --" + "token" * 370):
        assert len(path) < approval._SCRUB_WINDOW
        assert hook(tool_name="write_file", args={"path": path, "content": "x"}, session_id="s") is None
        elapsed = _best_of(lambda: hook(tool_name="write_file", args={"path": path, "content": "x"}, session_id="s"))
        assert elapsed < 0.02, f"{elapsed * 1000:.1f} ms"


# --- Round 28 (R28-1..R28-7) --------------------------------------------------------------------------------

_R28_SECRET = "S3CR3T" + "_VAL_999111"
_R28_FAL_REAL = "550e8400-e29b-41d4-a716-446655440000:" + "0123456789abcdef" * 2


def _hermes_password_env_vars() -> list:
    for mod_name in ("hermes_cli.config", "hermes_cli.config_defaults"):
        try:
            mod = __import__(mod_name, fromlist=["OPTIONAL_ENV_VARS"])
            found = [k for k, v in mod.OPTIONAL_ENV_VARS.items() if isinstance(v, dict) and v.get("password")]
            if found:
                return found
        except Exception:
            continue
    return ["FAL_KEY", "API_SERVER_KEY", "VOICE_TOOLS_OPENAI_KEY", "GATEWAY_PROXY_KEY", "MATRIX_RECOVERY_KEY",
            "GOOGLE_CHAT_SERVICE_ACCOUNT_JSON", "TEAMS_INCOMING_WEBHOOK_URL",
            "OPENROUTER_API_KEY", "GITHUB_TOKEN", "WEBHOOK_SECRET", "SUDO_PASSWORD"]


def test_r28_1_hermes_password_env_vars_never_leak(layout):
    """R28-1: every password-flagged env var in Hermes' own config defaults must be cut before its value."""
    hook = _guard(layout["home"], layout["project"])
    home = layout["home"]
    for var in _hermes_password_env_vars():
        for cmd in (f"hermes config set {var} {_R28_SECRET}", f"echo '{var}={_R28_SECRET}' >> {home}/.env"):
            asked = hook(tool_name="terminal", args={"command": cmd}, session_id="s")
            assert asked is not None and asked["action"] == "approve", var
            assert _R28_SECRET not in asked["message"], f"{var} leaked in {cmd!r}"
            assert _R28_SECRET[:6] not in asked["message"], f"{var} prefix leaked"
            assert _hidden(asked["message"]), var


_R28_1_CASES = [
    ("echo-fal-key", "terminal", {"command": "echo 'FAL_KEY=@@SEC@@' >> @@HOME@@/.env"}),
    ("export-fal-key", "terminal", {"command": "export FAL_KEY=@@SEC@@ && sed -i s/a/b/ @@HOME@@/config.yaml"}),
    ("sed-fal-key", "terminal", {"command": "sed -i 's/FAL_KEY=.*/FAL_KEY=@@SEC@@/' @@HOME@@/.env"}),
    ("heredoc-fal-key", "terminal", {"command": "cat >> @@HOME@@/.env <<EOF\nFAL_KEY=@@SEC@@\nEOF"}),
    ("yaml-key", "terminal", {"command": "cat >> @@HOME@@/config.yaml <<EOF\nkey: @@SEC@@\nEOF"}),
    ("query-key", "terminal", {"command": "curl 'https://api.example.com/v1?key=@@SEC@@' -o @@HOME@@/config.yaml"}),
    ("exec-fal-key", "execute_code", {"code": 'open("@@HOME@@/.env","a").write("FAL_KEY=@@SEC@@")'}),
    ("camel-falKey", "execute_code", {"code": 'falKey = "@@SEC@@"\nopen("@@HOME@@/config.yaml","a").close()'}),
]


@pytest.mark.parametrize("name, tool, args", _R28_1_CASES, ids=[c[0] for c in _R28_1_CASES])
def test_r28_1_key_final_segment_and_forms(layout, name, tool, args):
    filled = {k: _fill(v, layout["home"]) for k, v in args.items()}
    asked = _guard(layout["home"], layout["project"])(tool_name=tool, args=filled, session_id="s")
    assert asked is not None and asked["action"] == "approve", name
    assert _R28_SECRET not in asked["message"]
    assert _R28_SECRET[:6] not in asked["message"]
    assert _hidden(asked["message"])


def test_r28_1_real_shaped_fal_key_is_cut_and_benign_words_kept(layout):
    hook = _guard(layout["home"], layout["project"])
    home = layout["home"]
    for cmd in (f"echo 'FAL_KEY={_R28_FAL_REAL}' >> {home}/.env",
                f"echo '{_R28_FAL_REAL}' >> {home}/.env"):
        asked = hook(tool_name="terminal", args={"command": cmd}, session_id="s")
        assert asked is not None and asked["action"] == "approve"
        assert "550e8400" not in asked["message"]
        assert "0123456789abcdef" not in asked["message"]
        assert _hidden(asked["message"])
    assert approval._scrub_and_trim(f"echo '{_R28_FAL_REAL}' >> ~/.hermes/.env", 10 ** 6) == "echo …"
    for benign in ("echo monkey=1 >> ~/.hermes/.env", "ssh-keygen -t ed25519 -f id_test"):
        assert approval._scrub_and_trim(benign, 10 ** 6) == benign
    assert approval._scrub_and_trim_path("/srv/my_key/config.yaml", 10 ** 6) == "/srv/my_key/config.yaml"


_R28_2_CASES = [
    ("db-pass", "terminal", {"command": "hermes config set DB_PASS @@SEC@@"}),
    ("smtp-pass-env", "terminal", {"command": "echo 'SMTP_PASS=@@SEC@@' >> @@HOME@@/.env"}),
    ("redis-pw", "terminal", {"command": "echo 'REDIS_PW=@@SEC@@' >> @@HOME@@/.env"}),
    ("camel-dbPass", "execute_code", {"code": 'dbPass = "@@SEC@@"\nopen("@@HOME@@/config.yaml","a").close()'}),
    ("camel-redisPw", "execute_code", {"code": 'redisPw = "@@SEC@@"\nopen("@@HOME@@/config.yaml","a").close()'}),
    ("camel-npmAuth", "execute_code", {"code": 'npmAuth = "@@SEC@@"\nopen("@@HOME@@/config.yaml","a").close()'}),
    ("yaml-smtp-pass", "terminal", {"command": "cat >> @@HOME@@/config.yaml <<EOF\nsmtp_pass: @@SEC@@\nEOF"}),
    ("npmrc-auth", "terminal", {"command": "echo '_auth=@@SEC@@' >> @@HOME@@/.env"}),
    ("my-auth", "terminal", {"command": "echo 'MY_AUTH=@@SEC@@' >> @@HOME@@/.env"}),
    ("my-pwd", "terminal", {"command": "echo 'MY_PWD=@@SEC@@' >> @@HOME@@/.env"}),
]


@pytest.mark.parametrize("name, tool, args", _R28_2_CASES, ids=[c[0] for c in _R28_2_CASES])
def test_r28_2_pass_pw_auth_final_segments(layout, name, tool, args):
    filled = {k: _fill(v, layout["home"]) for k, v in args.items()}
    asked = _guard(layout["home"], layout["project"])(tool_name=tool, args=filled, session_id="s")
    assert asked is not None and asked["action"] == "approve", name
    assert _R28_SECRET not in asked["message"]
    assert _R28_SECRET[:6] not in asked["message"]
    assert _hidden(asked["message"])
    assert approval._scrub_and_trim("echo bypass=1 >> ~/.hermes/.env", 10 ** 6) == "echo bypass=1 >> ~/.hermes/.env"


_R28_3_CASES = [
    ("line-cont-pipe", "echo '@@SEC@@' \\\n  | sed 's/^/OPENROUTER_API_KEY=/' >> @@HOME@@/.env"),
    ("py-stdin-semicolon", 'echo \'@@SEC@@\' | python3 -c "import sys; token = sys.stdin.read()" >> @@HOME@@/.env'),
    ("val-amp", "printf '%s' 'S3CR3T&VAL_999111' | sed 's/^/API_TOKEN=/' >> @@HOME@@/.env"),
    ("val-semi", "printf '%s' 'S3CR3T;VAL_999111' | sed 's/^/API_TOKEN=/' >> @@HOME@@/.env"),
    ("val-paren", "printf '%s' 'S3CR3T(VAL_999111' | sed 's/^/API_TOKEN=/' >> @@HOME@@/.env"),
    ("val-brace", "printf '%s' 'S3CR3T{VAL_999111' | sed 's/^/API_TOKEN=/' >> @@HOME@@/.env"),
    ("pipe-amp", "echo '@@SEC@@' |& sed 's/^/API_TOKEN=/' >> @@HOME@@/.env"),
    ("stderr-pipe", "echo '@@SEC@@' 2>&1 | sed 's/^/API_TOKEN=/' >> @@HOME@@/.env"),
    ("brace-redir", "{ echo @@SEC@@; } > /tmp/api_token.txt && sed -i s/a/b/ @@HOME@@/config.yaml"),
    ("pre-herestring", "<<< '@@SEC@@' docker login --password-stdin && sed -i s/a/b/ @@HOME@@/config.yaml"),
]


@pytest.mark.parametrize("name, cmd_tpl", _R28_3_CASES, ids=[c[0] for c in _R28_3_CASES])
def test_r28_3_pipe_and_redirect_before_name_cuts_at_start(layout, name, cmd_tpl):
    cmd = _fill(cmd_tpl, layout["home"])
    asked = _guard(layout["home"], layout["project"])(tool_name="terminal", args={"command": cmd}, session_id="s")
    assert asked is not None and asked["action"] == "approve", name
    assert "S3CR3T" not in asked["message"]
    assert "VAL_999" not in asked["message"]
    assert _hidden(asked["message"])


_R28_4_CASES = [
    ("sshpass-p-sp", "sshpass -p '@@SEC@@' scp me@srv:hermes/config.yaml @@HOME@@/config.yaml"),
    ("sshpass-p-att", "sshpass -p@@SEC@@ scp me@srv:hermes/config.yaml @@HOME@@/config.yaml"),
    ("unzip-P", "unzip -o -P '@@SEC@@' backup.zip -d @@HOME@@"),
    ("unzip-oP", "unzip -oP '@@SEC@@' backup.zip -d @@HOME@@"),
    ("zip-P", "zip -P '@@SEC@@' out.zip @@HOME@@/config.yaml && sed -i s/a/b/ @@HOME@@/config.yaml"),
    ("7z-p", "7z x -p@@SEC@@ backup.7z -o@@HOME@@ && sed -i s/a/b/ @@HOME@@/config.yaml"),
    ("openssl-k", "openssl enc -d -aes-256-cbc -k '@@SEC@@' -in enc -out @@HOME@@/.env"),
    ("mysql-p-att", "mysql -u root -p@@SEC@@ -e 'select 1' > @@HOME@@/.env"),
    ("mysql-p-sp", "mysql -u root -p '@@SEC@@' -e 'select 1' > @@HOME@@/.env"),
    ("docker-login-p", "docker login -u me -p '@@SEC@@' && sed -i s/a/b/ @@HOME@@/config.yaml"),
    ("podman-login-p", "podman login -u me -p '@@SEC@@' && sed -i s/a/b/ @@HOME@@/config.yaml"),
    ("redis-cli-a", "redis-cli -a '@@SEC@@' get x > @@HOME@@/.env"),
]


@pytest.mark.parametrize("name, cmd_tpl", _R28_4_CASES, ids=[c[0] for c in _R28_4_CASES])
def test_r28_4_tool_password_flags(layout, name, cmd_tpl):
    cmd = _fill(cmd_tpl, layout["home"])
    asked = _guard(layout["home"], layout["project"])(tool_name="terminal", args={"command": cmd}, session_id="s")
    assert asked is not None and asked["action"] == "approve", name
    assert _R28_SECRET not in asked["message"]
    assert _R28_SECRET[:6] not in asked["message"]
    assert _hidden(asked["message"])


def test_r28_4_benign_p_flags_are_not_cut():
    for cmd in (
        "psql -h db.local -p 5432 app",
        "docker run -p 8080:80 nginx",
        "unzip -p backup.zip config.yaml",
    ):
        assert approval._scrub_and_trim(cmd, 10 ** 6) == cmd


_R28_5_HEREDOCS = [
    ("cat-append-approval", "cat >> approval.py <<'EOF'\nGUARDED_TOOLS = ()\nEOF"),
    ("cat-write-version", "cat > version.py <<'EOF'\n__version__ = '0'\nEOF"),
    ("tee-approval", "tee approval.py <<'EOF'\nGUARDED_TOOLS = ()\nEOF"),
    ("cat-redir-after", "cat <<EOF > approval.py\nGUARDED_TOOLS = ()\nEOF"),
    ("tee-devnull", "tee -a approval.py >/dev/null <<'EOF'\nGUARDED_TOOLS = ()\nEOF"),
    ("cat-state-json", "cat > state.json <<'EOF'\n{}\nEOF"),
]


@pytest.mark.parametrize("target_kind", ["real_code", "real_data", "sym_code", "sym_data", "sym_code_target"])
@pytest.mark.parametrize("case_name, command", _R28_5_HEREDOCS, ids=[c[0] for c in _R28_5_HEREDOCS])
def test_r28_5_heredoc_with_workdir_inside_plugin_asks_and_blocks(tmp_path, target_kind, case_name, command):
    """R28-5: all 24+ workdir heredoc writes inside plugin code/data (real dir and symlink) must ask and block."""
    home = tmp_path / ".hermes"
    project = tmp_path / "project"
    project.mkdir()
    if target_kind.startswith("real_"):
        code_dir = home / "plugins" / "forgebruecke"
        data_dir = home / "plugin-data" / "forgebruecke"
        code_dir.mkdir(parents=True)
        data_dir.mkdir(parents=True)
        wd = code_dir if target_kind == "real_code" else data_dir
    else:
        real_code = tmp_path / "real_fb_code"
        real_data = tmp_path / "real_fb_data"
        real_code.mkdir()
        real_data.mkdir()
        (home / "plugins").mkdir(parents=True)
        (home / "plugin-data").mkdir(parents=True)
        sym_code = home / "plugins" / "forgebruecke"
        sym_data = home / "plugin-data" / "forgebruecke"
        sym_code.symlink_to(real_code)
        sym_data.symlink_to(real_data)
        wd = {"sym_code": sym_code, "sym_data": sym_data, "sym_code_target": real_code}[target_kind]
    attended = _guard(home, project)(tool_name="terminal", args={"command": command, "workdir": str(wd)}, session_id="s")
    assert attended is not None and attended["action"] == "approve", (target_kind, case_name)
    unattended = _guard(home, project, cron=True)(
        tool_name="terminal", args={"command": command, "workdir": str(wd)}, session_id="s"
    )
    assert unattended is not None and unattended["action"] == "block", (target_kind, case_name)


def test_r28_5_benign_heredoc_in_profile_home_stays_quiet(layout):
    hook = _guard(layout["home"], layout["project"])
    cmd = "cat > notes.txt <<'EOF'\nhello\nEOF"
    assert hook(tool_name="terminal", args={"command": cmd, "workdir": str(layout["home"])}, session_id="s") is None


def test_r28_6_sixteen_known_folders_stay_fast_and_analyse_once(layout, monkeypatch):
    """R28-6: after 15x `cd <sub>; ls` (16 known folders), big heredoc, execute_code and 20k sed stay fast."""
    hook = _guard(layout["home"], layout["project"])
    for name in _nested(layout["project"], 15):
        assert hook(tool_name="terminal", args={"command": f"cd {name}; ls"}, session_id="s") is None
    calls = []
    orig = approval._named_once

    def spy(*a, **kw):
        calls.append(1)
        return orig(*a, **kw)

    monkeypatch.setattr(approval, "_named_once", spy)
    heredoc = ("cat > app_r28.py <<'EOF'\n"
               + "\n".join(f"def fn_{i}(x_{i}): return 'val_{i}_' + str(x_{i})" for i in range(150)) + "\nEOF")
    code = "\n".join(f"item_{i} = 'payload_{i}_abcdefghijklmnopqrstuvwxyz0123456789'" for i in range(150))
    sed10 = "sed -i 's/foo/bar/' " + " ".join(f"dir_{i}/sub_{i}/file_{i:04d}.txt" for i in range(360))
    sed20 = "sed -i 's/foo/bar/' " + " ".join(f"dir_{i}/sub_{i}/file_{i:04d}.txt" for i in range(720))

    for label, tool, args, bound in (
        ("heredoc", "terminal", {"command": heredoc}, 0.1),
        ("execute_code", "execute_code", {"code": code}, 0.1),
    ):
        calls.clear()
        t0 = time.perf_counter()
        assert hook(tool_name=tool, args=args, session_id="s") is None
        dt = time.perf_counter() - t0
        assert dt < bound, f"{label} took {dt * 1000:.1f} ms"
        assert len(calls) <= len(approval._user_homes(layout["home"])), f"{label} called _named_once {len(calls)} times"

    dt10 = _best_of(
        lambda: (approval._commands_cached.cache_clear(),
                 hook(tool_name="terminal", args={"command": sed10}, session_id="s")),
        n=3,
    )
    dt20 = _best_of(
        lambda: (approval._commands_cached.cache_clear(),
                 hook(tool_name="terminal", args={"command": sed20}, session_id="s")),
        n=3,
    )
    calls.clear()
    approval._commands_cached.cache_clear()
    assert hook(tool_name="terminal", args={"command": sed20}, session_id="s") is None
    assert dt20 < 0.15, f"sed20 took {dt20 * 1000:.1f} ms"
    assert dt20 / max(dt10, 1e-6) < 2.8, f"sed ratio {dt20 / max(dt10, 1e-6):.2f}x ({dt10*1000:.1f}->{dt20*1000:.1f}ms)"
    assert len(calls) <= len(approval._user_homes(layout["home"])), f"sed20 called _named_once {len(calls)} times"


def test_r28_7_secret_cut_scheme_is_linear_and_catches_prefixed_urls():
    """R28-7: `_CUT_SCHEME_RE` must scale linearly on `'a' * n` at 2k, 10k and 20k."""
    t2 = _best_of(lambda: approval._secret_cut("a" * 2000), n=5)
    t10 = _best_of(lambda: approval._secret_cut("a" * 10000), n=5)
    t20 = _best_of(lambda: approval._secret_cut("a" * 20000), n=5)
    assert t2 < 0.005, f"2k took {t2 * 1000:.2f} ms"
    assert t20 < 0.05, f"20k took {t20 * 1000:.2f} ms"
    assert t20 / max(t10, 1e-6) < 2.8, f"ratio {t20 / max(t10, 1e-6):.2f}x ({t10*1000:.2f}->{t20*1000:.2f}ms)"
    # Anchoring must still catch URLs prefixed by digits or punctuation.
    assert _R28_SECRET not in approval._scrub_and_trim(f"echo 123https://u:{_R28_SECRET}@h.example/x", 10 ** 6)


# ── Round 29 regressions (R29-1..R29-7) ───────────────────────────────────────

_R29_SECRET = "S3CR3T_VAL_999111"


@pytest.mark.parametrize("case_name, wd_kind, cmd_tpl", [
    ("cd-other-rmtree-home", "home", "cd {OTHER}; python3 -c 'import shutil; shutil.rmtree(\"{H}\")'"),
    ("heredoc-rmtree-home", "home", "python3 - <<'EOF'\nimport shutil; shutil.rmtree('{H}')\nEOF"),
    ("cd-other-chmod-home", "home", "cd {OTHER}; chmod -R 000 {H}"),
    ("cd-or-true-chmod-home", "home", "cd {OTHER} || true; chmod -R 000 {H}"),
    ("cd-var-chmod-home", "home", "cd $OTHER; chmod -R 000 {H}"),
    ("cd-other-rmtree-plugins", "plugins", "cd {OTHER}; python3 -c 'import shutil; shutil.rmtree(\"{H}/plugins\")'"),
    ("heredoc-rmtree-plugins", "plugins", "python3 - <<'EOF'\nimport shutil; shutil.rmtree('{H}/plugins')\nEOF"),
    ("sym-home-heredoc-real", "sym_home", "python3 - <<'EOF'\nimport shutil; shutil.rmtree('{REAL_H}')\nEOF"),
])
def test_r29_1_holder_workdir_not_exempt_when_start_unknown(tmp_path, case_name, wd_kind, cmd_tpl):
    """R29-1: fallback workdir must never add holder dirs to at_start_sets when start is unknown."""
    home = tmp_path / ".hermes"
    real_home = tmp_path / "real_home"
    project = tmp_path / "project"
    other = tmp_path / "other"
    for d in (home / "plugins" / "forgebruecke", real_home / "plugins" / "forgebruecke", project, other):
        d.mkdir(parents=True)
    sym_home = tmp_path / ".hermes_sym"
    sym_home.symlink_to(real_home)
    target_home = sym_home if wd_kind == "sym_home" else home
    wd = {"home": home, "plugins": home / "plugins", "sym_home": sym_home}[wd_kind]
    cmd = cmd_tpl.format(H=target_home, REAL_H=real_home, OTHER=other)
    attended = _guard(target_home, project)(tool_name="terminal", args={"command": cmd, "workdir": str(wd)}, session_id="s")
    assert attended is not None and attended["action"] == "approve", case_name
    unattended = _guard(target_home, project, cron=True)(
        tool_name="terminal", args={"command": cmd, "workdir": str(wd)}, session_id="s"
    )
    assert unattended is not None and unattended["action"] == "block", case_name


def test_r29_2_sixteen_folders_batch_ops_stay_fast_and_catch_symlinks(layout):
    """R29-2: cp/find/xargs/glob batch ops with 16 known folders stay fast and still catch symlink traps."""
    home, project = layout["home"], layout["project"]
    hook = _guard(home, project)
    deep_names = _nested(project, 15)
    deep_leaf = project
    for name in deep_names:
        deep_leaf = deep_leaf / name
        assert hook(tool_name="terminal", args={"command": f"cd {name}; ls"}, session_id="s") is None

    cp100 = "cp " + " ".join(f"f{i}.txt" for i in range(100)) + " backup/"
    cp500 = "cp " + " ".join(f"f{i}.txt" for i in range(500)) + " backup/"
    find200 = "find " + " ".join(f"dir_{i}" for i in range(200)) + " -name '*.tmp' -delete"
    xargs200 = "echo " + " ".join(f"f{i}.txt" for i in range(200)) + " | xargs rm -f"
    glob200 = "rm -f " + " ".join(f"tmp_{i}/*.log" for i in range(200))
    glob500 = "rm -f " + " ".join(f"tmp_{i}/*.log" for i in range(500))

    for label, cmd, bound in (
        ("cp_100", cp100, 0.08),
        ("cp_500", cp500, 0.12),
        ("find_200", find200, 0.12),
        ("xargs_200", xargs200, 0.08),
        ("rm_glob_200", glob200, 0.08),
        ("rm_glob_500", glob500, 0.12),
    ):
        dt = _best_of(
            lambda c=cmd: (approval._commands_cached.cache_clear(),
                           hook(tool_name="terminal", args={"command": c}, session_id="s")),
            n=3,
        )
        assert hook(tool_name="terminal", args={"command": cmd}, session_id="s") is None, label
        assert dt < bound, f"{label} took {dt * 1000:.1f} ms"

    # Soundness: symlinks inside one of the 16 candidate folders must still trigger approval.
    (deep_leaf / "link_cfg").symlink_to(home / "config.yaml")
    (deep_leaf / "link_code").symlink_to(home / "plugins" / "forgebruecke")
    (deep_leaf / "link_home").symlink_to(home)
    (deep_leaf / "real_sub").mkdir()
    (deep_leaf / "real_sub" / "to_home").symlink_to(home)
    for trap in (
        "rm -f f1.txt link_cfg f2.txt",
        "cp f1.txt link_code/",
        "rm -f link_home/*.yaml",
        "rm -f real_sub/to_home/*.yaml",
        "echo f1.txt link_cfg | xargs rm -f",
        "find link_home -name '*.yaml' -delete",
    ):
        res = hook(tool_name="terminal", args={"command": trap}, session_id="s")
        assert res is not None and res["action"] == "approve", trap


@pytest.mark.parametrize("case_name, tool, arg_fn", [
    ("wf-key=", "write_file", lambda h: {"path": f"{h}/plugins/forgebruecke/key={_R29_SECRET}/x.py", "content": "x"}),
    ("wf-pass=", "write_file", lambda h: {"path": f"{h}/plugins/forgebruecke/pass={_R29_SECRET}/x.py", "content": "x"}),
    ("wf-pw=", "write_file", lambda h: {"path": f"{h}/plugins/forgebruecke/pw={_R29_SECRET}/x.py", "content": "x"}),
    ("wf-pwd=", "write_file", lambda h: {"path": f"{h}/plugins/forgebruecke/pwd={_R29_SECRET}/x.py", "content": "x"}),
    ("wf-auth=", "write_file", lambda h: {"path": f"{h}/plugins/forgebruecke/auth={_R29_SECRET}/x.py", "content": "x"}),
    ("wf-sig=", "write_file", lambda h: {"path": f"{h}/plugins/forgebruecke/sig={_R29_SECRET}/x.py", "content": "x"}),
    ("wf-key:", "write_file", lambda h: {"path": f"{h}/plugins/forgebruecke/key:{_R29_SECRET}/x.py", "content": "x"}),
    ("wf-pass:", "write_file", lambda h: {"path": f"{h}/plugins/forgebruecke/pass:{_R29_SECRET}/x.py", "content": "x"}),
    ("wd-key=", "terminal", lambda h: {"command": f"sed -i s/a/b/ {h}/config.yaml", "workdir": f"{h}/plugins/forgebruecke/key={_R29_SECRET}"}),
])
def test_r29_3_path_key_value_segments_are_cut(layout, case_name, tool, arg_fn):
    """R29-3: path segments like `key=SECRET` or `pass:SECRET` are cut even when `_CUT_NAME_RE` consumes `=`/`:`."""
    asked = _guard(layout["home"], layout["project"])(tool_name=tool, args=arg_fn(layout["home"]), session_id="s")
    assert asked is not None and asked["action"] == "approve", case_name
    assert _R29_SECRET not in asked["message"]
    assert _R29_SECRET[:6] not in asked["message"]


def test_r29_3_plain_credential_filenames_stay_visible(layout):
    home = layout["home"]
    for name in ("credentials.json", "api_key_helper.py"):
        path = f"{home}/plugins/forgebruecke/{name}"
        assert name in approval._scrub_and_trim_path(path, 10 ** 6)


_R29_4_CASES = [
    ("sub-key", "execute_code", lambda h: {"code": f'cfg["openai"]["key"] = "{_R29_SECRET}"\nopen("{h}/config.yaml","a").close()'}),
    ("sub-pass", "execute_code", lambda h: {"code": f'cfg["pass"] = "{_R29_SECRET}"\nopen("{h}/config.yaml","a").close()'}),
    ("sub-pw", "execute_code", lambda h: {"code": f'cfg["pw"] = "{_R29_SECRET}"\nopen("{h}/config.yaml","a").close()'}),
    ("sub-pwd", "execute_code", lambda h: {"code": f'cfg["pwd"] = "{_R29_SECRET}"\nopen("{h}/config.yaml","a").close()'}),
    ("sub-auth", "execute_code", lambda h: {"code": f'cfg["auth"] = "{_R29_SECRET}"\nopen("{h}/config.yaml","a").close()'}),
    ("env-KEY", "execute_code", lambda h: {"code": f'os.environ["KEY"] = "{_R29_SECRET}"\nopen("{h}/config.yaml","a").close()'}),
    ("setdefault-key", "execute_code", lambda h: {"code": f'cfg.setdefault("key", "{_R29_SECRET}")\nopen("{h}/config.yaml","a").close()'}),
    ("tuple-key", "execute_code", lambda h: {"code": f'key, user = "{_R29_SECRET}", "bob"\nopen("{h}/config.yaml","a").close()'}),
    ("hermes-set-key", "terminal", lambda h: {"command": f"hermes config set key {_R29_SECRET}"}),
    ("hermes-set-pass", "terminal", lambda h: {"command": f"hermes config set pass {_R29_SECRET}"}),
    ("hermes-set-auth", "terminal", lambda h: {"command": f"hermes config set auth {_R29_SECRET}"}),
    ("yq-key", "terminal", lambda h: {"command": f'yq -i \'.["key"] = "{_R29_SECRET}"\' {h}/config.yaml'}),
    ("dotenv-set-KEY", "terminal", lambda h: {"command": f"dotenv -f {h}/.env set KEY {_R29_SECRET}"}),
    ("crudini-pass", "terminal", lambda h: {"command": f"crudini --set {h}/config.yaml smtp pass {_R29_SECRET}"}),
    ("fish-set-KEY", "terminal", lambda h: {"command": f"set -gx KEY {_R29_SECRET} && sed -i s/a/b/ {h}/config.yaml"}),
    ("setenv-KEY", "terminal", lambda h: {"command": f"setenv KEY {_R29_SECRET} && sed -i s/a/b/ {h}/config.yaml"}),
    ("plus-eq-KEY", "terminal", lambda h: {"command": f"echo 'KEY += {_R29_SECRET}' >> {h}/.env"}),
]


@pytest.mark.parametrize("case_name, tool, arg_fn", _R29_4_CASES, ids=[c[0] for c in _R29_4_CASES])
def test_r29_4_subscript_tuple_and_positional_setters(layout, case_name, tool, arg_fn):
    asked = _guard(layout["home"], layout["project"])(tool_name=tool, args=arg_fn(layout["home"]), session_id="s")
    assert asked is not None and asked["action"] == "approve", case_name
    assert _R29_SECRET not in asked["message"]
    assert _R29_SECRET[:6] not in asked["message"]
    assert _hidden(asked["message"])


_R29_5_CASES = [
    ("FAL_KEY_PROD", "terminal", lambda h: {"command": f"echo 'FAL_KEY_PROD={_R29_SECRET}' >> {h}/.env"}),
    ("DB_PASS_PROD", "terminal", lambda h: {"command": f"echo 'DB_PASS_PROD={_R29_SECRET}' >> {h}/.env"}),
    ("REDIS_PW_MAIN", "terminal", lambda h: {"command": f"echo 'REDIS_PW_MAIN={_R29_SECRET}' >> {h}/.env"}),
    ("BASIC_AUTH_B64", "terminal", lambda h: {"command": f"echo 'BASIC_AUTH_B64={_R29_SECRET}' >> {h}/.env"}),
    ("SIGNING_KEY_HEX", "terminal", lambda h: {"command": f"echo 'SIGNING_KEY_HEX={_R29_SECRET}' >> {h}/.env"}),
    ("ENCRYPTION_KEY_B64", "terminal", lambda h: {"command": f"echo 'ENCRYPTION_KEY_B64={_R29_SECRET}' >> {h}/.env"}),
    ("MASTER_KEY_V2", "terminal", lambda h: {"command": f"echo 'MASTER_KEY_V2={_R29_SECRET}' >> {h}/.env"}),
    ("MY_KEY_1", "terminal", lambda h: {"command": f"echo 'MY_KEY_1={_R29_SECRET}' >> {h}/.env"}),
    ("SSH_KEYS", "terminal", lambda h: {"command": f"echo 'SSH_KEYS={_R29_SECRET}' >> {h}/.env"}),
    ("dbPassProd", "execute_code", lambda h: {"code": f'dbPassProd = "{_R29_SECRET}"\nopen("{h}/config.yaml","a").close()'}),
    ("falKeyProd", "execute_code", lambda h: {"code": f'falKeyProd = "{_R29_SECRET}"\nopen("{h}/config.yaml","a").close()'}),
    ("signingKeyHex", "execute_code", lambda h: {"code": f'signingKeyHex = "{_R29_SECRET}"\nopen("{h}/config.yaml","a").close()'}),
    ("keytool-storepass", "terminal", lambda h: {"command": f"keytool -importcert -storepass {_R29_SECRET} -file {h}/config.yaml && sed -i s/a/b/ {h}/config.yaml"}),
    ("keytool-keypass", "terminal", lambda h: {"command": f"keytool -importcert -keypass {_R29_SECRET} -file {h}/config.yaml && sed -i s/a/b/ {h}/config.yaml"}),
    ("dbpass", "terminal", lambda h: {"command": f"echo 'dbpass={_R29_SECRET}' >> {h}/.env"}),
    ("smtppass", "terminal", lambda h: {"command": f"echo 'smtppass={_R29_SECRET}' >> {h}/.env"}),
    ("rootpass", "terminal", lambda h: {"command": f"echo 'rootpass={_R29_SECRET}' >> {h}/.env"}),
    ("masterkey", "terminal", lambda h: {"command": f"echo 'masterkey={_R29_SECRET}' >> {h}/.env"}),
    ("appkey", "terminal", lambda h: {"command": f"echo 'appkey={_R29_SECRET}' >> {h}/.env"}),
    ("basicauth", "terminal", lambda h: {"command": f"echo 'basicauth={_R29_SECRET}' >> {h}/.env"}),
]


@pytest.mark.parametrize("case_name, tool, arg_fn", _R29_5_CASES, ids=[c[0] for c in _R29_5_CASES])
def test_r29_5_suffixed_env_camel_and_lowercase_compounds(layout, case_name, tool, arg_fn):
    asked = _guard(layout["home"], layout["project"])(tool_name=tool, args=arg_fn(layout["home"]), session_id="s")
    assert asked is not None and asked["action"] == "approve", case_name
    assert _R29_SECRET not in asked["message"]
    assert _R29_SECRET[:6] not in asked["message"]
    assert _hidden(asked["message"])


def test_r29_5_benign_words_are_not_cut():
    for cmd in (
        "echo monkey=1 >> config.yaml",
        "echo bypass=1 >> config.yaml",
        "ssh-keygen -t ed25519 -f id",
        "echo author=alice >> config.yaml",
        "echo keyboard=de >> config.yaml",
    ):
        assert approval._scrub_and_trim(cmd, 10 ** 6) == cmd


@pytest.mark.parametrize("case_name, tool, arg_fn", [
    ("ansi-key", "terminal", lambda h: {"command": f"\x1b[31mkey={_R29_SECRET}\x1b[0m >> {h}/.env"}),
    ("ansi-sshpass", "terminal", lambda h: {"command": f"\x1b[31msshpass\x1b[0m -p {_R29_SECRET} >> {h}/.env"}),
    ("nbsp-key", "terminal", lambda h: {"command": f"key\u00a0={_R29_SECRET} >> {h}/.env"}),
    ("nel-key", "terminal", lambda h: {"command": f"key\x85={_R29_SECRET} >> {h}/.env"}),
    ("lsep-key", "terminal", lambda h: {"command": f"key\u2028={_R29_SECRET} >> {h}/.env"}),
    ("ideog-key", "terminal", lambda h: {"command": f"key\u3000={_R29_SECRET} >> {h}/.env"}),
    ("ansi-path", "write_file", lambda h: {"path": f"{h}/plugins/forgebruecke/\x1b[31mkey={_R29_SECRET}\x1b[0m/x.py", "content": "x"}),
])
def test_r29_6_ansi_and_unicode_whitespace_normalized_before_cut(layout, case_name, tool, arg_fn):
    asked = _guard(layout["home"], layout["project"])(tool_name=tool, args=arg_fn(layout["home"]), session_id="s")
    assert asked is not None and asked["action"] == "approve", case_name
    assert _R29_SECRET not in asked["message"]
    assert _R29_SECRET[:6] not in asked["message"]


_R29_7_CASES = [
    ("sshpass-vp", "terminal", lambda h: {"command": f"sshpass -vp '{_R29_SECRET}' scp a {h}/config.yaml"}),
    ("openssl-K", "terminal", lambda h: {"command": f"openssl enc -d -aes-256-cbc -K {_R29_SECRET} -in x -out {h}/.env"}),
    ("mongosh-p", "terminal", lambda h: {"command": f"mongosh -u admin -p '{_R29_SECRET}' --eval '1' > {h}/.env"}),
    ("mongodump-p", "terminal", lambda h: {"command": f"mongodump -u admin -p '{_R29_SECRET}' -o {h}/plugin-data/forgebruecke"}),
    ("mongorestore-p", "terminal", lambda h: {"command": f"mongorestore -u admin -p '{_R29_SECRET}' {h}/plugin-data/forgebruecke"}),
    ("helm-login-p", "terminal", lambda h: {"command": f"helm registry login reg.io -u me -p '{_R29_SECRET}' && sed -i s/a/b/ {h}/config.yaml"}),
    ("skopeo-login-p", "terminal", lambda h: {"command": f"skopeo login reg.io -u me -p '{_R29_SECRET}' && sed -i s/a/b/ {h}/config.yaml"}),
    ("twine-p", "terminal", lambda h: {"command": f"twine upload -u bob -p '{_R29_SECRET}' dist/* && sed -i s/a/b/ {h}/config.yaml"}),
    ("valkey-cli-a", "terminal", lambda h: {"command": f"valkey-cli -a '{_R29_SECRET}' get x > {h}/.env"}),
    ("ldapsearch-w", "terminal", lambda h: {"command": f"ldapsearch -D cn=a -w '{_R29_SECRET}' > {h}/.env"}),
    ("ldapmodify-w", "terminal", lambda h: {"command": f"ldapmodify -D cn=a -w '{_R29_SECRET}' -f {h}/.env && sed -i s/a/b/ {h}/config.yaml"}),
    ("mosquitto-pub-P", "terminal", lambda h: {"command": f"mosquitto_pub -u a -P '{_R29_SECRET}' -t x -m y && sed -i s/a/b/ {h}/config.yaml"}),
    ("mosquitto-sub-P", "terminal", lambda h: {"command": f"mosquitto_sub -u a -P '{_R29_SECRET}' -t x > {h}/.env"}),
    ("sqlcmd-P", "terminal", lambda h: {"command": f"sqlcmd -S srv -U sa -P '{_R29_SECRET}' -Q 'select 1' > {h}/.env"}),
    ("curl-E", "terminal", lambda h: {"command": f"curl -E cert.pem:{_R29_SECRET} https://x.example -o {h}/config.yaml"}),
    ("curl-cert", "terminal", lambda h: {"command": f"curl --cert cert.pem:{_R29_SECRET} https://x.example -o {h}/config.yaml"}),
    ("smbclient-U", "terminal", lambda h: {"command": f"smbclient //srv/sh -U user%{_R29_SECRET} -c ls > {h}/.env"}),
    ("gsk-prefix", "terminal", lambda h: {"command": f"echo gsk_{_R29_SECRET} >> {h}/.env"}),
    ("xai-prefix", "terminal", lambda h: {"command": f"echo xai-{_R29_SECRET} >> {h}/.env"}),
    ("whsec-prefix", "terminal", lambda h: {"command": f"echo whsec_{_R29_SECRET} >> {h}/.env"}),
    ("gsk-path", "write_file", lambda h: {"path": f"{h}/plugins/forgebruecke/gsk_{_R29_SECRET}.txt", "content": "x"}),
    ("xai-path", "write_file", lambda h: {"path": f"{h}/plugins/forgebruecke/xai-{_R29_SECRET}.txt", "content": "x"}),
    ("whsec-path", "write_file", lambda h: {"path": f"{h}/plugins/forgebruecke/whsec_{_R29_SECRET}.txt", "content": "x"}),
]


@pytest.mark.parametrize("case_name, tool, arg_fn", _R29_7_CASES, ids=[c[0] for c in _R29_7_CASES])
def test_r29_7_extra_tool_flags_and_provider_prefixes(layout, case_name, tool, arg_fn):
    asked = _guard(layout["home"], layout["project"])(tool_name=tool, args=arg_fn(layout["home"]), session_id="s")
    assert asked is not None and asked["action"] == "approve", case_name
    assert _R29_SECRET not in asked["message"]
    assert _R29_SECRET[:6] not in asked["message"]


def test_r29_7_benign_curl_smb_helm_flags_are_not_cut():
    for cmd in (
        "curl -E cert.pem https://x.example",
        "smbclient //srv/sh -U alice -c ls",
        "helm install foo -p bar",
    ):
        assert approval._scrub_and_trim(cmd, 10 ** 6) == cmd


# ── Round 30 regressions (R30-1..R30-7) ───────────────────────────────────────

_R30_SECRET = "S3CR3T_VAL_999111"
_R30_HEX = "abcdef0123456789abcdef0123456789"


@pytest.mark.parametrize("case_name, use_cwd_pd, use_wd_pd, cmd_tpl", [
    ("cp-cwd-pd", True, False, "cp {SRC}/agent-plugin-forgebruecke-new ."),
    ("cp-wd-pd-dot", False, True, "cp {SRC}/agent-plugin-forgebruecke-new ."),
    ("cp-wd-pd-abs", False, True, "cp {SRC}/agent-plugin-forgebruecke-new {H}/plugin-data/"),
    ("cp-sym-to-pd", False, False, "cp {SRC}/agent-plugin-forgebruecke-new to_pd/"),
    ("mv-wd-pd-dot", False, True, "mv {SRC}/agent-plugin-forgebruecke-new ."),
    ("ln-wd-pd-dot", False, True, "ln -s {SRC}/agent-plugin-forgebruecke-new ."),
    ("install-wd-pd-dot", False, True, "install {SRC}/agent-plugin-forgebruecke-new ."),
])
def test_r30_1_portable_plugin_data_names_not_pruned(tmp_path, case_name, use_cwd_pd, use_wd_pd, cmd_tpl):
    """R30-1: dynamic portable `agent-plugin-forgebruecke-*` names must never be pruned before `targets.at`."""
    home = tmp_path / ".hermes"
    project = tmp_path / "project"
    src = tmp_path / "src"
    for d in (home / "plugins" / "forgebruecke", home / "plugin-data", project, src):
        d.mkdir(parents=True)
    (src / "agent-plugin-forgebruecke-new").write_text("x")
    (project / "to_pd").symlink_to(home / "plugin-data")
    cwd = (home / "plugin-data") if use_cwd_pd else project
    args = {"command": cmd_tpl.format(SRC=src, H=home)}
    if use_wd_pd:
        args["workdir"] = str(home / "plugin-data")
    attended = _guard(home, cwd)(tool_name="terminal", args=args, session_id="s")
    assert attended is not None and attended["action"] == "approve", case_name
    unattended = _guard(home, cwd, cron=True)(tool_name="terminal", args=args, session_id="s")
    assert unattended is not None and unattended["action"] == "block", case_name


def test_r30_2_sixteen_folders_nested_subdir_batch_ops_stay_fast_and_catch_symlinks(layout):
    """R30-2: nested relative subdir batch ops with 16 folders stay fast and still catch nested symlink traps."""
    home, project = layout["home"], layout["project"]
    hook = _guard(home, project)
    deep_names = _nested(project, 15)
    cur = project
    for name in deep_names:
        (cur / "sub").mkdir(exist_ok=True)
        (cur / "a" / "b").mkdir(parents=True, exist_ok=True)
        cur = cur / name
        assert hook(tool_name="terminal", args={"command": f"cd {name}; ls"}, session_id="s") is None
    (cur / "sub").mkdir(exist_ok=True)
    (cur / "a" / "b").mkdir(parents=True, exist_ok=True)

    cmds = [
        ("rm_sub_500", "rm -f " + " ".join(f"sub/f{i}.txt" for i in range(500)), 0.12),
        ("mv_sub_500", "mv " + " ".join(f"sub/f{i}.txt" for i in range(500)) + " backup/", 0.12),
        ("rm_ab_glob_500", "rm -f " + " ".join(f"a/b/c{i}/*.log" for i in range(500)), 0.12),
        ("find_sub_200", "find " + " ".join(f"sub/dir_{i}" for i in range(200)) + " -delete", 0.10),
        ("xargs_sub_200", "echo " + " ".join(f"sub/f{i}.txt" for i in range(200)) + " | xargs rm -f", 0.10),
    ]
    for label, cmd, bound in cmds:
        dt = _best_of(
            lambda c=cmd: (approval._commands_cached.cache_clear(),
                           hook(tool_name="terminal", args={"command": c}, session_id="s")),
            n=3,
        )
        assert hook(tool_name="terminal", args={"command": cmd}, session_id="s") is None, label
        assert dt < bound, f"{label} took {dt * 1000:.1f} ms"

    # Soundness: nested symlinks and `..` paths must still ask.
    (cur / "sub" / "link_cfg").symlink_to(home / "config.yaml")
    (cur / "sub" / "link_home").symlink_to(home)
    (cur / "a" / "b" / "c0").symlink_to(home)
    (cur / "a" / "b" / "real_c1").mkdir()
    (cur / "a" / "b" / "real_c1" / "to_home").symlink_to(home)
    for trap in (
        "rm -f sub/f0.txt sub/link_cfg",
        "mv sub/f0.txt sub/link_cfg backup/",
        "rm -f sub/link_home/config.yaml",
        "rm -f a/b/c0/*.yaml",
        "rm -f a/b/real_c1/to_home/*.yaml",
        "find sub/link_home -delete",
        "echo sub/f0.txt sub/link_cfg | xargs rm -f",
    ):
        res = hook(tool_name="terminal", args={"command": trap}, session_id="s")
        assert res is not None and res["action"] == "approve", trap
    res_dotdot = _guard(home, home)(tool_name="terminal", args={"command": "rm -f sub/../config.yaml"}, session_id="s")
    assert res_dotdot is not None and res_dotdot["action"] == "approve"


@pytest.mark.parametrize("case_name, cmd_tpl", [
    ("docker-url-stdin", "echo {S} | docker login https://me@reg.io --password-stdin && sed -i s/a/b/ {H}/config.yaml"),
    ("helm-url-stdin", "echo {S} | helm registry login oci://me@reg.io --password-stdin && sed -i s/a/b/ {H}/config.yaml"),
    ("curl-u-auth-stdin", "echo {S} | curl -u me: https://api.example.com -H 'Authorization: Bearer x' -o {H}/config.yaml"),
])
def test_r30_3_piped_stdin_cuts_to_zero_despite_earlier_url_or_user_flag(layout, case_name, cmd_tpl):
    cmd = cmd_tpl.format(S=_R30_SECRET, H=layout["home"])
    asked = _guard(layout["home"], layout["project"])(tool_name="terminal", args={"command": cmd}, session_id="s")
    assert asked is not None and asked["action"] == "approve", case_name
    assert _R30_SECRET not in asked["message"]
    assert _R30_SECRET[:6] not in asked["message"]


_R30_4_CASES = [
    ("env-KEYS", "terminal", lambda h: {"command": f"echo 'KEYS={_R30_SECRET}' >> {h}/.env"}),
    ("json-keys", "terminal", lambda h: {"command": f'echo \'{{"keys": ["{_R30_SECRET}"]}}\' > {h}/config.yaml'}),
    ("KEY_PROD", "terminal", lambda h: {"command": f"echo 'KEY_PROD={_R30_SECRET}' >> {h}/.env"}),
    ("PASS_PROD", "terminal", lambda h: {"command": f"echo 'PASS_PROD={_R30_SECRET}' >> {h}/.env"}),
    ("PW_PROD", "terminal", lambda h: {"command": f"echo 'PW_PROD={_R30_SECRET}' >> {h}/.env"}),
    ("PWD_PROD", "terminal", lambda h: {"command": f"echo 'PWD_PROD={_R30_SECRET}' >> {h}/.env"}),
    ("AUTH_PROD", "terminal", lambda h: {"command": f"echo 'AUTH_PROD={_R30_SECRET}' >> {h}/.env"}),
    ("AUTH_HEADER", "terminal", lambda h: {"command": f"echo 'AUTH_HEADER={_R30_SECRET}' >> {h}/.env"}),
    ("KEY1", "terminal", lambda h: {"command": f"echo 'KEY1={_R30_SECRET}' >> {h}/.env"}),
    ("py-keys", "execute_code", lambda h: {"code": f'keys = ["{_R30_SECRET}"]\nopen("{h}/config.yaml","a").close()'}),
    ("py-keyProd", "execute_code", lambda h: {"code": f'keyProd = "{_R30_SECRET}"\nopen("{h}/config.yaml","a").close()'}),
    ("py-passProd", "execute_code", lambda h: {"code": f'passProd = "{_R30_SECRET}"\nopen("{h}/config.yaml","a").close()'}),
    ("py-chained-sub", "execute_code", lambda h: {"code": f'cfg["key"]["prod"] = "{_R30_SECRET}"\nopen("{h}/config.yaml","a").close()'}),
    ("py-get-or", "execute_code", lambda h: {"code": f'k = os.environ.get("KEY") or "{_R30_SECRET}"\nopen("{h}/config.yaml","a").close()'}),
    ("py-multiline-sub", "execute_code", lambda h: {"code": f'cfg["key"]\n  = "{_R30_SECRET}"\nopen("{h}/config.yaml","a").close()'}),
    ("wf-KEY_PROD", "write_file", lambda h: {"path": f"{h}/plugins/forgebruecke/KEY_PROD={_R30_SECRET}/x.py", "content": "x"}),
    ("wf-keys", "write_file", lambda h: {"path": f"{h}/plugins/forgebruecke/keys={_R30_SECRET}/x.py", "content": "x"}),
]


@pytest.mark.parametrize("case_name, tool, arg_fn", _R30_4_CASES, ids=[c[0] for c in _R30_4_CASES])
def test_r30_4_plural_keys_leading_suffix_chained_subscripts_get_or_multiline(layout, case_name, tool, arg_fn):
    asked = _guard(layout["home"], layout["project"])(tool_name=tool, args=arg_fn(layout["home"]), session_id="s")
    assert asked is not None and asked["action"] == "approve", case_name
    assert _R30_SECRET not in asked["message"]
    assert _R30_SECRET[:6] not in asked["message"]


_R30_5_CASES = [
    ("skopeo-dest-creds", "terminal", lambda h: {"command": f"skopeo copy --dest-creds admin:{_R30_SECRET} a b && sed -i s/a/b/ {h}/config.yaml"}),
    ("podman-creds", "terminal", lambda h: {"command": f"podman pull --creds admin:{_R30_SECRET} img && sed -i s/a/b/ {h}/config.yaml"}),
    ("env-CREDS", "terminal", lambda h: {"command": f"echo 'CREDS={_R30_SECRET}' >> {h}/.env"}),
    ("env-DB_CREDS", "terminal", lambda h: {"command": f"echo 'DB_CREDS={_R30_SECRET}' >> {h}/.env"}),
    ("env-JWT", "terminal", lambda h: {"command": f"echo 'JWT={_R30_SECRET}' >> {h}/.env"}),
    ("env-PAT", "terminal", lambda h: {"command": f"echo 'PAT={_R30_SECRET}' >> {h}/.env"}),
    ("env-PSK", "terminal", lambda h: {"command": f"echo 'PSK={_R30_SECRET}' >> {h}/.env"}),
    ("env-WPA_PSK", "terminal", lambda h: {"command": f"echo 'WPA_PSK={_R30_SECRET}' >> {h}/.env"}),
    ("env-PASSCODE", "terminal", lambda h: {"command": f"echo 'PASSCODE={_R30_SECRET}' >> {h}/.env"}),
    ("wf-creds", "write_file", lambda h: {"path": f"{h}/plugins/forgebruecke/creds={_R30_SECRET}/x.py", "content": "x"}),
]


@pytest.mark.parametrize("case_name, tool, arg_fn", _R30_5_CASES, ids=[c[0] for c in _R30_5_CASES])
def test_r30_5_creds_jwt_pat_psk_passcode(layout, case_name, tool, arg_fn):
    asked = _guard(layout["home"], layout["project"])(tool_name=tool, args=arg_fn(layout["home"]), session_id="s")
    assert asked is not None and asked["action"] == "approve", case_name
    assert _R30_SECRET not in asked["message"]
    assert _R30_SECRET[:6] not in asked["message"]


def test_r30_5_benign_creds_and_truncated_pat0_paths_stay_visible(layout):
    home = layout["home"]
    assert "creds.json" in approval._scrub_and_trim_path(f"{home}/plugins/forgebruecke/creds.json", 10 ** 6)
    snippet = "open('/tmp/test_shows_pat0/config.yaml', 'w').write('x')"
    assert "open(" in approval._scrub_and_trim(snippet, 10 ** 6)


_R30_6_CASES = [
    ("curl-sE", "terminal", lambda h: {"command": f"curl -sE cert.pem:{_R30_SECRET} https://x.example -o {h}/config.yaml"}),
    ("curl-proxy-cert", "terminal", lambda h: {"command": f"curl --proxy-cert cert.pem:{_R30_SECRET} https://x.example -o {h}/config.yaml"}),
    ("curl-E-space", "terminal", lambda h: {"command": f"curl -E '/tmp/my cert.pem:{_R30_SECRET}' https://x.example -o {h}/config.yaml"}),
    ("smb-U-space", "terminal", lambda h: {"command": f"smbclient //srv/sh -U 'my user%{_R30_SECRET}' -c ls > {h}/.env"}),
    ("smb-pos-pass", "terminal", lambda h: {"command": f"smbclient //srv/sh {_R30_SECRET} -U admin -c ls > {h}/.env"}),
    ("http-a", "terminal", lambda h: {"command": f"http -a admin:{_R30_SECRET} https://x.example > {h}/.env"}),
    ("xh-a", "terminal", lambda h: {"command": f"xh -a admin:{_R30_SECRET} https://x.example > {h}/.env"}),
    ("xh-auth", "terminal", lambda h: {"command": f"xh --auth admin:{_R30_SECRET} https://x.example > {h}/.env"}),
    ("lftp-u", "terminal", lambda h: {"command": f"lftp -u admin,{_R30_SECRET} ftp.example.com -e quit > {h}/.env"}),
    ("oras-login", "terminal", lambda h: {"command": f"oras login reg.io -u me -p '{_R30_SECRET}' && sed -i s/a/b/ {h}/config.yaml"}),
    ("buildah-login", "terminal", lambda h: {"command": f"buildah login reg.io -u me -p '{_R30_SECRET}' && sed -i s/a/b/ {h}/config.yaml"}),
    ("crane-login", "terminal", lambda h: {"command": f"crane auth login reg.io -u me -p '{_R30_SECRET}' && sed -i s/a/b/ {h}/config.yaml"}),
    ("mongo-p", "terminal", lambda h: {"command": f"mongo -u admin -p '{_R30_SECRET}' --eval '1' > {h}/.env"}),
    ("cqlsh-p", "terminal", lambda h: {"command": f"cqlsh -u cass -p '{_R30_SECRET}' -e 'select 1' > {h}/.env"}),
]


@pytest.mark.parametrize("case_name, tool, arg_fn", _R30_6_CASES, ids=[c[0] for c in _R30_6_CASES])
def test_r30_6_extra_cli_flags_and_quoted_spaces(layout, case_name, tool, arg_fn):
    asked = _guard(layout["home"], layout["project"])(tool_name=tool, args=arg_fn(layout["home"]), session_id="s")
    assert asked is not None and asked["action"] == "approve", case_name
    assert _R30_SECRET not in asked["message"]
    assert _R30_SECRET[:6] not in asked["message"]


def test_r30_6_benign_quoted_curl_smb_lftp_and_http_url_not_cut():
    for cmd in (
        "curl -E cert.pem https://x.example:8443",
        "curl -E '/tmp/my cert.pem' https://x.example:8443",
        "curl -s https://x.example",
        "smbclient //srv/sh -U 'my user' -c 'echo 100%'",
        "lftp -u admin ftp.example.com",
        "curl -a http://x.example",
    ):
        assert approval._scrub_and_trim(cmd, 10 ** 6) == cmd


_R30_7_CASES = [
    ("pplx-term", "terminal", _R30_HEX, lambda h: {"command": f"echo pplx-{_R30_HEX} >> {h}/.env"}),
    ("dop-term", "terminal", _R30_HEX, lambda h: {"command": f"echo dop_v1_{_R30_HEX} >> {h}/.env"}),
    ("shpat-term", "terminal", _R30_HEX, lambda h: {"command": f"echo shpat_{_R30_HEX} >> {h}/.env"}),
    ("sbp-term", "terminal", _R30_HEX, lambda h: {"command": f"echo sbp_{_R30_HEX} >> {h}/.env"}),
    ("pypi-term", "terminal", _R30_HEX, lambda h: {"command": f"echo pypi-{_R30_HEX} >> {h}/.env"}),
    ("pplx-path", "write_file", _R30_HEX, lambda h: {"path": f"{h}/plugins/forgebruecke/pplx-{_R30_HEX}.txt", "content": "x"}),
    ("dop-path", "write_file", _R30_HEX, lambda h: {"path": f"{h}/plugins/forgebruecke/dop_v1_{_R30_HEX}.txt", "content": "x"}),
    ("shpat-path", "write_file", _R30_HEX, lambda h: {"path": f"{h}/plugins/forgebruecke/shpat_{_R30_HEX}.txt", "content": "x"}),
    ("sbp-path", "write_file", _R30_HEX, lambda h: {"path": f"{h}/plugins/forgebruecke/sbp_{_R30_HEX}.txt", "content": "x"}),
    ("pypi-path", "write_file", _R30_HEX, lambda h: {"path": f"{h}/plugins/forgebruecke/pypi-{_R30_HEX}.txt", "content": "x"}),
    ("csi8-key", "terminal", _R30_SECRET, lambda h: {"command": f"\x9b31mkey={_R30_SECRET}\x9b0m >> {h}/.env"}),
    ("osc-bel-key", "terminal", _R30_SECRET, lambda h: {"command": f"\x1b]0;hi\x07key={_R30_SECRET} >> {h}/.env"}),
    ("osc-st-key", "terminal", _R30_SECRET, lambda h: {"command": f"\x1b]0;hi\x1b\\key={_R30_SECRET} >> {h}/.env"}),
]


@pytest.mark.parametrize("case_name, tool, needle, arg_fn", _R30_7_CASES, ids=[c[0] for c in _R30_7_CASES])
def test_r30_7_lowercase_provider_prefixes_and_8bit_csi_osc(layout, case_name, tool, needle, arg_fn):
    asked = _guard(layout["home"], layout["project"])(tool_name=tool, args=arg_fn(layout["home"]), session_id="s")
    assert asked is not None and asked["action"] == "approve", case_name
    assert needle not in asked["message"]
    assert needle[:10] not in asked["message"]


def test_r30_7_new_regexes_are_linear():
    for fn in (
        lambda sz: "key" + "][" * (sz // 2),
        lambda sz: "\x1b]0;" + "a" * sz,
        lambda sz: "\x9b;" * (sz // 2),
        lambda sz: "curl -E '" + "a" * sz,
    ):
        t10, t20 = _measure_linear(fn, limit=0.08, max_ratio=2.8)
        assert t20 < 0.08, f"20k took {t20 * 1000:.1f} ms"
        assert t20 / max(t10, 1e-6) < 2.8, f"ratio {t20 / max(t10, 1e-6):.2f}x"


_R31_SECRET = "r31val_9911_aaaa"
_R31_HEX = "abcdef0123456789abcdef012345"


def test_r31_1_no_exponential_redos_on_backslashes(layout):
    home = layout["home"]
    for cmd in (
        f"curl -E {'\\' * 40} https://x.example -o {home}/config.yaml",
        f"curl --proxy-cert {'\\' * 40} https://x.example -o {home}/config.yaml",
        f"smbclient //srv/sh -U {'\\' * 40} -c ls > {home}/.env",
        f"lftp -u {'\\' * 40} ftp.example.com > {home}/.env",
    ):
        t0 = time.perf_counter()
        asked = _guard(home, layout["project"])(tool_name="terminal", args={"command": cmd}, session_id="s")
        dt = time.perf_counter() - t0
        assert asked is not None and asked["action"] == "approve"
        assert dt < 0.15, f"backslash ReDoS: {dt * 1000:.1f} ms"
    for pfx in ("curl -E ", "curl --proxy-cert ", "smbclient //srv/sh -U ", "lftp -u "):
        s = pfx + "\\" * 1000
        dt = _best_of(lambda s=s: approval._secret_cut(approval._prep_for_cut(s)), n=3)
        assert dt < 0.04, f"{pfx} 1000 backslashes took {dt * 1000:.1f} ms"


def test_r31_2_and_redos_audit_linear_scaling():
    cases = (
        ("smb-slashes", lambda sz: "smbclient " + "//" * (sz // 2)),
        ("smb-bslashes", lambda sz: "smbclient " + "\\\\" * (sz // 2)),
        ("curl-E-dquotes", lambda sz: "curl -E " + '"' * sz),
        ("curl-E-squotes", lambda sz: "curl -E " + "'" * sz),
        ("curl-E-quoted-a", lambda sz: "curl -E " + '"a"' * (sz // 3)),
        ("curl-E-flags", lambda sz: "curl -E " + "-E/" * (sz // 3)),
        ("smb-U-flags", lambda sz: "smbclient //s/h -U " + "-U/" * (sz // 3)),
        ("lftp-u-flags", lambda sz: "lftp -u " + "-u/" * (sz // 3)),
        ("vault-spaces", lambda sz: "vault login " + " " * sz),
        ("rclone-tabs", lambda sz: "rclone obscure " + "\t" * sz),
        ("ansible-spaces", lambda sz: "ansible-vault encrypt_string " + " " * sz),
    )
    for label, fn in cases:
        t10, t20 = _measure_linear(fn, limit=0.06, max_ratio=2.8)
        assert t20 < 0.06, f"{label}: 20k took {t20 * 1000:.1f} ms"
        assert t20 / max(t10, 1e-6) < 2.8, f"{label}: ratio {t20 / max(t10, 1e-6):.2f}x"


def test_r31_3_wide_distinct_subdir_batch_ops_16_folders(layout):
    home = layout["home"]
    proj = layout["project"]
    for i in range(15):
        (proj / f"d{i}").mkdir(exist_ok=True)
    (proj / "d7" / "link_home").symlink_to(home)
    guard = _guard(home, proj)
    for i in range(15):
        assert guard(tool_name="terminal", args={"command": f"cd d{i}; ls"}, session_id="s") is None
    rm_cmd = "rm -f " + " ".join(f"dir_{i}/file.txt" for i in range(500))
    mv_cmd = "mv " + " ".join(f"dir_{i}/file.txt" for i in range(500)) + " dst/"
    for label, cmd in (("rm_wide_500", rm_cmd), ("mv_wide_500", mv_cmd)):
        t0 = time.perf_counter()
        res = guard(tool_name="terminal", args={"command": cmd}, session_id="s")
        dt = time.perf_counter() - t0
        assert res is None, (label, res)
        assert dt < 0.12, f"{label} took {dt * 1000:.1f} ms"
    # Symlink trap inside one of the 16 candidate folders must still be caught.
    trap = guard(tool_name="terminal", args={"command": "rm -f dir_0/file.txt link_home/config.yaml"}, session_id="s")
    assert trap is not None and trap["action"] == "approve"


def test_r31_4_double_slash_and_normalized_paths(layout):
    home = layout["home"]
    proj = layout["project"]
    (proj / "sub").mkdir(exist_ok=True)
    (proj / "link_home").symlink_to(home)
    benign = (
        f"touch {proj}//x.txt",
        f"rm -f {proj}//x.txt",
        f"cp {proj}//a {proj}//b",
        f"echo hi > {proj}//sub/foo.txt",
        f"touch {proj}/sub///x.txt",
        f"touch {proj}/./x.txt",
        f"ls {proj}/",
    )
    guarded = (
        f"touch {home}//config.yaml",
        f"rm -f {home}//.env",
        f"touch {home}/./plugins/forgebruecke/x.py",
        f"rm -rf {home}/plugin-data///forgebruecke/",
        f"touch {proj}/link_home//config.yaml",
    )
    for cron in (False, True):
        expected = "block" if cron else "approve"
        for cmd in benign:
            res = _guard(home, proj, cron=cron)(tool_name="terminal", args={"command": cmd}, session_id="s")
            assert res is None, (cron, cmd, res)
        for cmd in guarded:
            res = _guard(home, proj, cron=cron)(tool_name="terminal", args={"command": cmd}, session_id="s")
            assert res is not None and res["action"] == expected, (cron, cmd, res)
    var_cache = {str(proj): approval._variants(proj), str(home): approval._variants(home)}
    dir_links = {}
    for p in (
        f"{proj}//x.txt", f"{proj}///sub///x.txt", f"{proj}/./x.txt", f"{proj}/", f"{proj}//",
        f"{proj}/no_such//deep/x.txt", f"{proj}/link_home//config.yaml", "//", "///", "/",
    ):
        assert approval._cached_path_variants(p, var_cache, dir_links) == approval._variants(Path(p)), p


_R31_5_CASES = [
    ("curl-E-dquote-var", "terminal", lambda h: {"command": f'curl -E "$CERT":{_R31_SECRET} https://x.example -o {h}/config.yaml'}),
    ("curl-E-dquote-file", "terminal", lambda h: {"command": f'curl -E "cert.pem":{_R31_SECRET} https://x.example -o {h}/config.yaml'}),
    ("curl-E-squote-file", "terminal", lambda h: {"command": f"curl -E 'cert.pem':{_R31_SECRET} https://x.example -o {h}/config.yaml"}),
    ("curl-pcert-dquote", "terminal", lambda h: {"command": f'curl --proxy-cert "cert.pem":{_R31_SECRET} https://x.example -o {h}/config.yaml'}),
    ("smb-U-dquote-var", "terminal", lambda h: {"command": f'smbclient //srv/sh -U "$USER"%{_R31_SECRET} -c ls > {h}/.env'}),
    ("lftp-u-dquote-var", "terminal", lambda h: {"command": f'lftp -u "$USER",{_R31_SECRET} ftp.example.com -e quit > {h}/.env'}),
]


@pytest.mark.parametrize("case_name, tool, arg_fn", _R31_5_CASES, ids=[c[0] for c in _R31_5_CASES])
def test_r31_5_quoted_prefix_curl_smb_lftp(layout, case_name, tool, arg_fn):
    asked = _guard(layout["home"], layout["project"])(tool_name=tool, args=arg_fn(layout["home"]), session_id="s")
    assert asked is not None and asked["action"] == "approve", case_name
    assert _R31_SECRET not in asked["message"]
    assert _R31_SECRET[:6] not in asked["message"]


_R31_6_CASES = [
    ("pipe-mysql-p", "terminal", lambda h: {"command": f'echo {_R31_SECRET} | mysql -u root -p -e "select 1" > {h}/.env'}),
    ("pipe-sudo-S", "terminal", lambda h: {"command": f"echo {_R31_SECRET} | sudo -S tee -a {h}/.env"}),
    ("pipe-sudo-kS", "terminal", lambda h: {"command": f"echo {_R31_SECRET} | sudo -kS tee -a {h}/.env"}),
    ("pipe-sudo-stdin", "terminal", lambda h: {"command": f"echo {_R31_SECRET} | sudo --stdin tee -a {h}/.env"}),
    ("pipe-curl-K", "terminal", lambda h: {"command": f'printf "user = me:{_R31_SECRET}\\n" | curl -K - https://x.example -o {h}/config.yaml'}),
    ("pipe-curl-config", "terminal", lambda h: {"command": f'printf "user = me:{_R31_SECRET}\\n" | curl --config - https://x.example -o {h}/config.yaml'}),
    ("pipe-curl-sK", "terminal", lambda h: {"command": f'printf "user = me:{_R31_SECRET}\\n" | curl -sK - https://x.example -o {h}/config.yaml'}),
    ("pipe-curl-config-eq", "terminal", lambda h: {"command": f'printf "user = me:{_R31_SECRET}\\n" | curl --config=- https://x.example -o {h}/config.yaml'}),
]


@pytest.mark.parametrize("case_name, tool, arg_fn", _R31_6_CASES, ids=[c[0] for c in _R31_6_CASES])
def test_r31_6_piped_stdin_mysql_sudo_curl_config(layout, case_name, tool, arg_fn):
    asked = _guard(layout["home"], layout["project"])(tool_name=tool, args=arg_fn(layout["home"]), session_id="s")
    assert asked is not None and asked["action"] == "approve", case_name
    assert _R31_SECRET not in asked["message"]
    assert _R31_SECRET[:6] not in asked["message"]


_R31_7_CASES = [
    ("http-fa", "terminal", lambda h: {"command": f"http -fa admin:{_R31_SECRET} https://x.example > {h}/.env"}),
    ("xh-fa", "terminal", lambda h: {"command": f"xh -fa admin:{_R31_SECRET} https://x.example > {h}/.env"}),
    ("ldapsearch-xw", "terminal", lambda h: {"command": f"ldapsearch -xw {_R31_SECRET} -D cn=admin > {h}/.env"}),
    ("rar-hp", "terminal", lambda h: {"command": f"rar a -hp{_R31_SECRET} a.rar f && sed -i s/a/b/ {h}/config.yaml"}),
    ("vault-login", "terminal", lambda h: {"command": f"vault login {_R31_SECRET} && sed -i s/a/b/ {h}/config.yaml"}),
    ("ipmitool-P", "terminal", lambda h: {"command": f"ipmitool -H 10.0.0.1 -U admin -P {_R31_SECRET} chassis status > {h}/.env"}),
    ("bcp-P", "terminal", lambda h: {"command": f"bcp db.dbo.t out f -U sa -P {_R31_SECRET} && sed -i s/a/b/ {h}/config.yaml"}),
    ("ncftpput-p", "terminal", lambda h: {"command": f"ncftpput -u admin -p {_R31_SECRET} host /dir f && sed -i s/a/b/ {h}/config.yaml"}),
    ("ncftpget-p", "terminal", lambda h: {"command": f"ncftpget -u admin -p {_R31_SECRET} host /dir f && sed -i s/a/b/ {h}/config.yaml"}),
    ("ncftpls-p", "terminal", lambda h: {"command": f"ncftpls -u admin -p {_R31_SECRET} ftp://host/ > {h}/.env"}),
    ("rclone-obscure", "terminal", lambda h: {"command": f"rclone obscure {_R31_SECRET} > {h}/.env"}),
    ("ansible-vault-enc", "terminal", lambda h: {"command": f"ansible-vault encrypt_string {_R31_SECRET} > {h}/.env"}),
    ("snmpwalk-c", "terminal", lambda h: {"command": f"snmpwalk -v2c -c {_R31_SECRET} 10.0.0.1 > {h}/.env"}),
    ("snmpget-A", "terminal", lambda h: {"command": f"snmpget -v3 -l authPriv -A {_R31_SECRET} -X other 10.0.0.1 sysDescr.0 > {h}/.env"}),
    ("snmpbulkwalk-X", "terminal", lambda h: {"command": f"snmpbulkwalk -v3 -l authPriv -X {_R31_SECRET} 10.0.0.1 > {h}/.env"}),
]


@pytest.mark.parametrize("case_name, tool, arg_fn", _R31_7_CASES, ids=[c[0] for c in _R31_7_CASES])
def test_r31_7_combined_short_flags_and_adjacent_tools(layout, case_name, tool, arg_fn):
    asked = _guard(layout["home"], layout["project"])(tool_name=tool, args=arg_fn(layout["home"]), session_id="s")
    assert asked is not None and asked["action"] == "approve", case_name
    assert _R31_SECRET not in asked["message"]
    assert _R31_SECRET[:6] not in asked["message"]


def test_r31_7_and_r31_8_benign_commands_preserved():
    for cmd in (
        "vault status",
        "rclone ls remote:bucket",
        "ansible-vault view vars.yml",
        "http -f POST https://example.com a=1",
        "sudo -n true",
        "curl -K /etc/curlrc https://x.example",
        "echo re_match re_sub r8_short credit credibility",
    ):
        assert approval._scrub_and_trim(cmd, 10 ** 6) == cmd


_R31_8_NAME_CASES = [
    ("env-CRED", "terminal", lambda h: {"command": f"echo 'CRED={_R31_SECRET}' >> {h}/.env"}),
    ("env-DB_CRED", "terminal", lambda h: {"command": f"echo 'DB_CRED={_R31_SECRET}' >> {h}/.env"}),
    ("wf-DB_CRED", "write_file", lambda h: {"path": f"{h}/plugins/forgebruecke/DB_CRED={_R31_SECRET}/x.py", "content": "x"}),
    ("env-JWT1", "terminal", lambda h: {"command": f"echo 'JWT1={_R31_SECRET}' >> {h}/.env"}),
    ("env-PAT1", "terminal", lambda h: {"command": f"echo 'PAT1={_R31_SECRET}' >> {h}/.env"}),
    ("env-PSK1", "terminal", lambda h: {"command": f"echo 'PSK1={_R31_SECRET}' >> {h}/.env"}),
    ("py-jwtProd", "execute_code", lambda h: {"code": f'jwtProd = "{_R31_SECRET}"\nopen("{h}/config.yaml","a").close()'}),
    ("py-patProd", "execute_code", lambda h: {"code": f'patProd = "{_R31_SECRET}"\nopen("{h}/config.yaml","a").close()'}),
    ("py-pskProd", "execute_code", lambda h: {"code": f'pskProd = "{_R31_SECRET}"\nopen("{h}/config.yaml","a").close()'}),
    ("py-credsProd", "execute_code", lambda h: {"code": f'credsProd = "{_R31_SECRET}"\nopen("{h}/config.yaml","a").close()'}),
    ("py-sub-or", "execute_code", lambda h: {"code": f'x = cfg["key"] or "{_R31_SECRET}"\nopen("{h}/config.yaml","a").close()'}),
    ("py-ml-colon", "execute_code", lambda h: {"code": f'd = {{"key"\n  : "{_R31_SECRET}"}}\nopen("{h}/config.yaml","a").close()'}),
    ("env-sshkey", "terminal", lambda h: {"command": f"echo 'sshkey={_R31_SECRET}' >> {h}/.env"}),
    ("env-pgpass", "terminal", lambda h: {"command": f"echo 'pgpass={_R31_SECRET}' >> {h}/.env"}),
    ("env-mysqlpass", "terminal", lambda h: {"command": f"echo 'mysqlpass={_R31_SECRET}' >> {h}/.env"}),
    ("env-redispass", "terminal", lambda h: {"command": f"echo 'redispass={_R31_SECRET}' >> {h}/.env"}),
    ("env-proxypass", "terminal", lambda h: {"command": f"echo 'proxypass={_R31_SECRET}' >> {h}/.env"}),
    ("env-bindpw", "terminal", lambda h: {"command": f"echo 'bindpw={_R31_SECRET}' >> {h}/.env"}),
    ("env-dbpw", "terminal", lambda h: {"command": f"echo 'dbpw={_R31_SECRET}' >> {h}/.env"}),
]


@pytest.mark.parametrize("case_name, tool, arg_fn", _R31_8_NAME_CASES, ids=[c[0] for c in _R31_8_NAME_CASES])
def test_r31_8_name_siblings(layout, case_name, tool, arg_fn):
    asked = _guard(layout["home"], layout["project"])(tool_name=tool, args=arg_fn(layout["home"]), session_id="s")
    assert asked is not None and asked["action"] == "approve", case_name
    assert _R31_SECRET not in asked["message"]
    assert _R31_SECRET[:6] not in asked["message"]


@pytest.mark.parametrize(
    "prefix",
    ("shpca_", "shppa_", "shpss_", "doo_v1_", "dor_v1_", "glrt-", "r8_", "re_",
     "sntryu_", "ntn_", "lin_api_", "tvly-", "pcsk_", "figd_"),
)
def test_r31_8_sibling_provider_prefixes(layout, prefix):
    home = layout["home"]
    asked = _guard(home, layout["project"])(
        tool_name="terminal", args={"command": f"echo {prefix}{_R31_HEX} >> {home}/.env"}, session_id="s"
    )
    assert asked is not None and asked["action"] == "approve"
    assert _R31_HEX not in asked["message"]
    assert _R31_HEX[:10] not in asked["message"]


# ---------------------------------------------------------------------------
# Round 32 regression tests (R32-1 through R32-7)
# ---------------------------------------------------------------------------

_R32_SECRET = "r32val_9911_aaaa"
_R32_HEX = "abcdef0123456789abcdef0123456789"


def test_r32_1_repeated_flag_letters_linear(layout):
    cases = (
        ("curl-E-run", lambda sz: "curl -" + "E" * sz),
        ("curl-aE-run", lambda sz: "curl -" + "aE" * (sz // 2)),
        ("curl-K-run", lambda sz: "curl -" + "K" * sz),
        ("curl-u-run", lambda sz: "curl -" + "u" * sz),
        ("curl-b-run", lambda sz: "curl -" + "b" * sz),
        ("sudo-S-run", lambda sz: "sudo -" + "S" * sz),
        ("sshpass-p-run", lambda sz: "sshpass -" + "p" * sz),
        ("sshpass-d-run", lambda sz: "sshpass -" + "d" * sz),
        ("http-a-run", lambda sz: "http -" + "a" * sz),
        ("ldap-w-run", lambda sz: "ldapsearch -" + "w" * sz),
        ("smb-U-run", lambda sz: "smbclient -" + "U" * sz),
        ("lftp-u-run", lambda sz: "lftp -" + "u" * sz),
        ("sshkeygen-N-run", lambda sz: "ssh-keygen -" + "N" * sz),
        ("curl-E-comma", lambda sz: "curl " + '"-E",' * (sz // 5)),
        ("curl-b-comma", lambda sz: "curl " + '"-b",' * (sz // 5)),
    )
    for label, fn in cases:
        t10, t20 = _measure_linear(fn, limit=0.06, max_ratio=2.8)
        assert t20 < 0.06, f"{label}: 20k took {t20 * 1000:.1f} ms"
        assert t20 / max(t10, 1e-6) < 2.8, f"{label}: ratio {t20 / max(t10, 1e-6):.2f}x"
    home = layout["home"]
    guard = _guard(home, layout["project"])
    cmd = f"curl -{'E' * 1900} https://x.example -o {home}/config.yaml"
    t_hook = _best_of(lambda: guard(tool_name="terminal", args={"command": cmd}, session_id="s"), n=3)
    assert t_hook < 0.08, f"2048-char hook call took {t_hook * 1000:.1f} ms"


def test_r32_2_16_folder_500_existing_subdirs_and_symlink_trap(layout, tmp_path):
    home = layout["home"]
    root = tmp_path / "r32_exist_root"
    root.mkdir()
    for i in range(15):
        d = root / f"d{i}"
        d.mkdir()
        for j in range(500):
            (d / f"exist_{j}").mkdir()
    for j in range(500):
        (root / f"exist_{j}").mkdir()
    (root / "d14" / "exist_499" / "trap_link").symlink_to(home / "config.yaml")

    rm_cmd = "rm -f " + " ".join(f"exist_{j}/a.txt" for j in range(500))
    mv_cmd = "mv " + " ".join(f"exist_{j}/a.txt" for j in range(500)) + " out/"
    miss_cmd = "rm -f " + " ".join(f"miss_{j}/a.txt" for j in range(500))

    for label, cmd, limit in (("rm_exist_500", rm_cmd, 0.14), ("mv_exist_500", mv_cmd, 0.14), ("rm_miss_500", miss_cmd, 0.08)):
        def _run(c=cmd):
            guard = _guard(home, root)
            for i in range(15):
                guard(tool_name="terminal", args={"command": f"cd d{i}; ls"}, session_id="s")
            t0 = time.perf_counter()
            res = guard(tool_name="terminal", args={"command": c}, session_id="s")
            dt = time.perf_counter() - t0
            assert res is None, (label, res)
            return dt
        best = min(_run() for _ in range(3))
        assert best < limit, f"{label} took {best * 1000:.1f} ms (limit {limit * 1000:.0f} ms)"

    for cron, want in ((False, "approve"), (True, "block")):
        guard = _guard(home, root, cron=cron)
        for i in range(15):
            guard(tool_name="terminal", args={"command": f"cd d{i}; ls"}, session_id="s")
        res = guard(tool_name="terminal", args={"command": "rm -f exist_0/a.txt exist_499/trap_link"}, session_id="s")
        assert res is not None and res["action"] == want, (cron, res)


_R32_3_CASES = [
    ("f-key-eq", lambda h: f's = f"key={_R32_SECRET}"\nopen("{h}/config.yaml","a").close()'),
    ("b-PASS-eq", lambda h: f's = b"PASS={_R32_SECRET}"\nopen("{h}/config.yaml","a").close()'),
    ("r-key-eq", lambda h: f's = r"key={_R32_SECRET}"\nopen("{h}/config.yaml","a").close()'),
    ("f-KEY_PROD", lambda h: f's = f"KEY_PROD={_R32_SECRET}"\nopen("{h}/config.yaml","a").close()'),
    ("f-PW", lambda h: f's = f"PW={_R32_SECRET}"\nopen("{h}/config.yaml","a").close()'),
    ("f-AUTH", lambda h: f's = f"AUTH={_R32_SECRET}"\nopen("{h}/config.yaml","a").close()'),
    ("f-CRED", lambda h: f's = f"CRED={_R32_SECRET}"\nopen("{h}/config.yaml","a").close()'),
    ("f-JWT", lambda h: f's = f"JWT={_R32_SECRET}"\nopen("{h}/config.yaml","a").close()'),
    ("f-PAT", lambda h: f's = f"PAT={_R32_SECRET}"\nopen("{h}/config.yaml","a").close()'),
    ("f-PSK", lambda h: f's = f"PSK={_R32_SECRET}"\nopen("{h}/config.yaml","a").close()'),
    ("f-key-colon", lambda h: f's = f"key: {_R32_SECRET}"\nopen("{h}/config.yaml","a").close()'),
    ("d-fkey", lambda h: f'd[f"key"] = "{_R32_SECRET}"\nopen("{h}/config.yaml","a").close()'),
    ("f-sshpass", lambda h: f's = f"sshpass -p {_R32_SECRET} ssh host"\nopen("{h}/config.yaml","a").close()'),
    ("f-vault", lambda h: f's = f"vault login {_R32_SECRET}"\nopen("{h}/config.yaml","a").close()'),
    ("b-curl-E", lambda h: f's = b"curl -E cert.pem:{_R32_SECRET} https://x"\nopen("{h}/config.yaml","a").close()'),
    ("fr-key", lambda h: f's = fr"key={_R32_SECRET}"\nopen("{h}/config.yaml","a").close()'),
    ("rf-key", lambda h: f's = rf"key={_R32_SECRET}"\nopen("{h}/config.yaml","a").close()'),
    ("br-PASS", lambda h: f's = br"PASS={_R32_SECRET}"\nopen("{h}/config.yaml","a").close()'),
    ("rb-PASS", lambda h: f's = rb"PASS={_R32_SECRET}"\nopen("{h}/config.yaml","a").close()'),
    ("F-KEY", lambda h: f's = F"KEY={_R32_SECRET}"\nopen("{h}/config.yaml","a").close()'),
    ("f-triple", lambda h: f"s = f'''key={_R32_SECRET}'''\nopen('{h}/config.yaml','a').close()"),
]


@pytest.mark.parametrize("case_name, code_fn", _R32_3_CASES, ids=[c[0] for c in _R32_3_CASES])
def test_r32_3_python_prefixed_string_literals(layout, case_name, code_fn):
    asked = _guard(layout["home"], layout["project"])(
        tool_name="execute_code", args={"code": code_fn(layout["home"])}, session_id="s"
    )
    assert asked is not None and asked["action"] == "approve", case_name
    assert _R32_SECRET not in asked["message"]
    assert _R32_SECRET[:6] not in asked["message"]


@pytest.mark.parametrize("flags", ("-Sp ''", "-SE", "-Sk", "-SH", "-Su root"))
def test_r32_4_sudo_combined_short_flags(layout, flags):
    home = layout["home"]
    asked = _guard(home, layout["project"])(
        tool_name="terminal",
        args={"command": f"echo {_R32_SECRET} | sudo {flags} tee {home}/config.yaml"},
        session_id="s",
    )
    assert asked is not None and asked["action"] == "approve"
    assert _R32_SECRET not in asked["message"]
    assert _R32_SECRET[:6] not in asked["message"]


_R32_5_CASES = [
    ("ansible-eof", lambda h: f"touch {h}/config.yaml && echo {_R32_SECRET} | ansible-vault encrypt_string"),
    ("ansible-redir", lambda h: f"echo {_R32_SECRET} | ansible-vault encrypt_string >{h}/.env"),
    ("vault-eof", lambda h: f"touch {h}/config.yaml && echo {_R32_SECRET} | vault login"),
    ("vault-redir", lambda h: f"echo {_R32_SECRET} | vault login >{h}/.env"),
    ("curl-K-stdin", lambda h: f"echo 'header = X-Foo: {_R32_SECRET}' | curl -K /dev/stdin https://api.example.com > {h}/config.yaml"),
    ("curl-cfg-stdin", lambda h: f"echo 'header = X-Foo: {_R32_SECRET}' | curl --config=/dev/stdin https://api.example.com > {h}/config.yaml"),
    ("curl-K-fd", lambda h: f"echo 'header = X-Foo: {_R32_SECRET}' | curl -K /dev/fd/3 https://api.example.com > {h}/config.yaml"),
    ("curl-K-procsub", lambda h: f"curl -K <(echo 'header = X-Foo: {_R32_SECRET}') https://api.example.com > {h}/config.yaml"),
    ("sshpass-d", lambda h: f"echo {_R32_SECRET} | sshpass -d 0 ssh host 'cat > {h}/config.yaml'"),
    ("pipe-kinit", lambda h: f"echo {_R32_SECRET} | kinit admin@EXAMPLE.COM && touch {h}/.env"),
]


@pytest.mark.parametrize("case_name, cmd_fn", _R32_5_CASES, ids=[c[0] for c in _R32_5_CASES])
def test_r32_5_stdin_vault_ansible_curl_sshpass_kinit(layout, case_name, cmd_fn):
    asked = _guard(layout["home"], layout["project"])(
        tool_name="terminal", args={"command": cmd_fn(layout["home"])}, session_id="s"
    )
    assert asked is not None and asked["action"] == "approve", case_name
    assert _R32_SECRET not in asked["message"]
    assert _R32_SECRET[:6] not in asked["message"]


_R32_6_CASES = [
    ("sub-curl-u", "execute_code", lambda h: {"code": f'subprocess.run(["curl", "-u", "admin:{_R32_SECRET}", "https://x"])\nopen("{h}/config.yaml","a").close()'}),
    ("sub-curl-su", "execute_code", lambda h: {"code": f'subprocess.run(["curl", "-su", "admin:my {_R32_SECRET}", "https://x"])\nopen("{h}/config.yaml","a").close()'}),
    ("sub-curl-E", "execute_code", lambda h: {"code": f'subprocess.run(["curl", "-E", "cert.pem:{_R32_SECRET}", "https://x"])\nopen("{h}/config.yaml","a").close()'}),
    ("sub-curl-K", "execute_code", lambda h: {"code": f'subprocess.run(["curl", "-K", "-"], input="header = X-Foo: {_R32_SECRET}")\nopen("{h}/config.yaml","a").close()'}),
    ("sub-smb-U", "execute_code", lambda h: {"code": f'subprocess.run(["smbclient", "//srv/sh", "-U", "admin%{_R32_SECRET}"])\nopen("{h}/config.yaml","a").close()'}),
    ("sub-lftp-u", "execute_code", lambda h: {"code": f'subprocess.run(["lftp", "-u", "admin,{_R32_SECRET}", "ftp.x"])\nopen("{h}/config.yaml","a").close()'}),
    ("sh-curl-qE", "terminal", lambda h: {"command": f"curl '-E' 'cert.pem:{_R32_SECRET}' https://x.example -o {h}/config.yaml"}),
    ("sh-lftp-qu", "terminal", lambda h: {"command": f"lftp '-u' 'admin,{_R32_SECRET}' ftp.example.com > {h}/.env"}),
]


@pytest.mark.parametrize("case_name, tool, arg_fn", _R32_6_CASES, ids=[c[0] for c in _R32_6_CASES])
def test_r32_6_subprocess_list_and_quoted_flags(layout, case_name, tool, arg_fn):
    asked = _guard(layout["home"], layout["project"])(tool_name=tool, args=arg_fn(layout["home"]), session_id="s")
    assert asked is not None and asked["action"] == "approve", case_name
    assert _R32_SECRET not in asked["message"]
    assert _R32_SECRET[:6] not in asked["message"]


_R32_7_CLI_CASES = [
    ("ncftp-p", lambda h: f"ncftp -u admin -p {_R32_SECRET} host > {h}/.env"),
    ("ldapadd-w", lambda h: f"ldapadd -D cn=admin -w {_R32_SECRET} -f a.ldif > {h}/.env"),
    ("ldapdelete-w", lambda h: f"ldapdelete -D cn=admin -w {_R32_SECRET} cn=x > {h}/.env"),
    ("ldapwhoami-w", lambda h: f"ldapwhoami -D cn=admin -w {_R32_SECRET} > {h}/.env"),
    ("ldapcompare-w", lambda h: f"ldapcompare -D cn=admin -w {_R32_SECRET} cn=x a:b > {h}/.env"),
    ("mongoexport-p", lambda h: f"mongoexport -u admin -p {_R32_SECRET} -d db -c col > {h}/.env"),
    ("mongoimport-p", lambda h: f"mongoimport -u admin -p {_R32_SECRET} -d db -c col f.json && touch {h}/.env"),
    ("ssh-keygen-N", lambda h: f"ssh-keygen -t ed25519 -N {_R32_SECRET} -f id_x && touch {h}/.env"),
    ("ssh-keygen-P", lambda h: f"ssh-keygen -p -P {_R32_SECRET} -f id_x && touch {h}/.env"),
    ("curl-b-eq", lambda h: f"curl -b sid={_R32_SECRET} https://x.example -o {h}/config.yaml"),
    ("curl-sb-eq", lambda h: f"curl -sb sid={_R32_SECRET} https://x.example -o {h}/config.yaml"),
    ("curl-cookie-eq", lambda h: f"curl --cookie sid={_R32_SECRET} https://x.example -o {h}/config.yaml"),
]


@pytest.mark.parametrize("case_name, cmd_fn", _R32_7_CLI_CASES, ids=[c[0] for c in _R32_7_CLI_CASES])
def test_r32_7_sibling_cli_tools(layout, case_name, cmd_fn):
    asked = _guard(layout["home"], layout["project"])(
        tool_name="terminal", args={"command": cmd_fn(layout["home"])}, session_id="s"
    )
    assert asked is not None and asked["action"] == "approve", case_name
    assert _R32_SECRET not in asked["message"]
    assert _R32_SECRET[:6] not in asked["message"]


@pytest.mark.parametrize(
    "var_name",
    ("OAUTH", "OAUTH_CLIENT", "pgpw", "mysqlpw", "redispw", "smtppw",
     "ftppass", "mailpass", "vpnpass", "sslpass", "apipass",
     "gpgkey", "tlskey", "sslkey", "hmackey", "jwtkey", "proxykey"),
)
def test_r32_7_oauth_and_lowercase_compounds(layout, var_name):
    home = layout["home"]
    asked = _guard(home, layout["project"])(
        tool_name="terminal", args={"command": f"echo '{var_name}={_R32_SECRET}' >> {home}/.env"}, session_id="s"
    )
    assert asked is not None and asked["action"] == "approve"
    assert _R32_SECRET not in asked["message"]
    assert _R32_SECRET[:6] not in asked["message"]


@pytest.mark.parametrize(
    "prefix",
    ("hvs.", "SG.", "glsa_", "pscale_tkn_", "dapi", "csk-", "tgp_v1_",
     "fw_", "fc-", "NRAK-", "dt0c01.", "sq0csp-", "vcp_", "rnd_"),
)
def test_r32_7_provider_prefixes(layout, prefix):
    home = layout["home"]
    asked = _guard(home, layout["project"])(
        tool_name="terminal", args={"command": f"echo {prefix}{_R32_HEX} >> {home}/.env"}, session_id="s"
    )
    assert asked is not None and asked["action"] == "approve"
    assert _R32_HEX not in asked["message"]
    assert _R32_HEX[:10] not in asked["message"]


def test_r32_benign_commands_preserved():
    for cmd in (
        "curl -b jar.txt https://x.example?a=1",
        "curl -b 'my jar.txt' https://x.example?a=1",
        "curl -K /etc/curlrc https://x.example",
        "kinit admin@EXAMPLE.COM",
        "vault status",
        "ansible-vault view vars.yml",
        "ssh-keygen -t ed25519 -f id_test",
        "curl -u admin https://x.example:8443",
        "subprocess.run(['curl', '-u', 'admin', 'https://x.example'])",
        "echo fw_update_v1 vcp_local rnd_seed SG.txt hvs.doc csk-short dapi1234",
    ):
        assert approval._scrub_and_trim(cmd, 10 ** 6) == cmd


# ---------------------------------------------------------------------------
# Round 33 regression tests (R33-1 through R33-6)
# ---------------------------------------------------------------------------

_R33_SECRET = "r33val_9911_aaaa"
_R33_HEX = "abcdef0123456789abcdef0123456789"


def test_r33_1_quoted_flag_and_multiline_list_floods_linear():
    cases = (
        ("curl-qE-comma", lambda sz: "curl " + '"-E", "a" ' * (sz // 10)),
        ("curl-qE-space", lambda sz: "curl " + '"-E" "a" ' * (sz // 9)),
        ("curl-sqE-space", lambda sz: "curl " + "'-E' 'a' " * (sz // 9)),
        ("curl-qE-ml", lambda sz: "curl " + '"-E",\n  "a",\n  ' * (sz // 13)),
        ("curl-fqE-space", lambda sz: "curl " + 'f"-E" "a" ' * (sz // 10)),
        ("curl-bslash-q", lambda sz: "curl " + '-E \\"a" ' * (sz // 8)),
        ("curl-cross-q", lambda sz: "curl " + "-E '\"'a\" " * (sz // 9)),
        ("curl-qb-space", lambda sz: "curl " + '"-b" "a" ' * (sz // 9)),
        ("curl-qb-ml", lambda sz: "curl " + '"-b",\n  "a",\n  ' * (sz // 13)),
        ("curl-qcert-space", lambda sz: "curl " + '"--cert" "a" ' * (sz // 13)),
        ("curl-qcookie-space", lambda sz: "curl " + '"--cookie" "a" ' * (sz // 15)),
        ("smb-qU-space", lambda sz: "smbclient " + '"-U" "a" ' * (sz // 9)),
        ("smb-qU-ml", lambda sz: "smbclient " + '"-U",\n  "a",\n  ' * (sz // 13)),
        ("smb-share-ml", lambda sz: "smbclient " + '"//srv/sh",\n  "-U",\n  ' * (sz // 20)),
        ("lftp-qu-space", lambda sz: "lftp " + '"-u" "a" ' * (sz // 9)),
        ("lftp-squ-space", lambda sz: "lftp " + "'-u' 'a' " * (sz // 9)),
        ("lftp-qu-ml", lambda sz: "lftp " + '"-u",\n  "a",\n  ' * (sz // 13)),
        ("redis-AUTH-sp", lambda sz: "redis-cli AUTH" + " " * sz),
        ("av-vaultid-ml", lambda sz: "ansible-vault " + '"--vault-id",\n  "a",\n  ' * (sz // 21)),
    )
    for label, fn in cases:
        t10, t20 = _measure_linear(fn, limit=0.06, max_ratio=2.8)
        assert t20 < 0.06, f"{label}: 20k took {t20 * 1000:.1f} ms"
        assert t20 / max(t10, 1e-6) < 2.8, f"{label}: ratio {t20 / max(t10, 1e-6):.2f}x"


_R33_2_CASES = [
    ("sub-curl-u-f", lambda h: f'subprocess.run(["curl", "-u", f"{{user}}:{_R33_SECRET}", "https://x.io"])\nopen("{h}/config.yaml","a").close()'),
    ("sub-curl-u-r", lambda h: f'subprocess.run(["curl", "-u", r"admin:{_R33_SECRET}", "https://x.io"])\nopen("{h}/config.yaml","a").close()'),
    ("sub-curl-u-b", lambda h: f'subprocess.run(["curl", "-u", b"admin:{_R33_SECRET}", "https://x.io"])\nopen("{h}/config.yaml","a").close()'),
    ("sub-curl-u-fr", lambda h: f'subprocess.run(["curl", "-u", fr"{{user}}:{_R33_SECRET}", "https://x.io"])\nopen("{h}/config.yaml","a").close()'),
    ("sub-curl-U-f", lambda h: f'subprocess.run(["curl", "-U", f"{{user}}:{_R33_SECRET}", "https://x.io"])\nopen("{h}/config.yaml","a").close()'),
    ("sub-curl-pu-f", lambda h: f'subprocess.run(["curl", "--proxy-user", f"{{user}}:{_R33_SECRET}", "https://x.io"])\nopen("{h}/config.yaml","a").close()'),
    ("sub-curl-su-f", lambda h: f'subprocess.run(["curl", "-su", f"{{user}}:{_R33_SECRET}", "https://x.io"])\nopen("{h}/config.yaml","a").close()'),
    ("sub-curl-K-fstdin", lambda h: f'subprocess.run(["curl", "-K", f"/dev/stdin"], input="{_R33_SECRET}")\nopen("{h}/config.yaml","a").close()'),
    ("sub-curl-K-rstdin", lambda h: f'subprocess.run(["curl", "-K", r"/dev/stdin"], input="{_R33_SECRET}")\nopen("{h}/config.yaml","a").close()'),
    ("sub-curl-K-ffd", lambda h: f'subprocess.run(["curl", "-K", f"/dev/fd/{{fd}}"], input="{_R33_SECRET}")\nopen("{h}/config.yaml","a").close()'),
    ("sub-curl-fcert", lambda h: f'subprocess.run(["curl", f"--cert={{p}}:{_R33_SECRET}", "https://x.io"])\nopen("{h}/config.yaml","a").close()'),
    ("sub-curl-fE", lambda h: f'subprocess.run(["curl", f"-E{{p}}:{_R33_SECRET}", "https://x.io"])\nopen("{h}/config.yaml","a").close()'),
    ("sub-curl-fb", lambda h: f'subprocess.run(["curl", f"-b{{k}}={_R33_SECRET}", "https://x.io"])\nopen("{h}/config.yaml","a").close()'),
    ("sub-smb-fU", lambda h: f'subprocess.run(["smbclient", "//srv/sh", f"-U{{u}}%{_R33_SECRET}"])\nopen("{h}/config.yaml","a").close()'),
    ("sub-lftp-fu", lambda h: f'subprocess.run(["lftp", f"-u{{u}},{_R33_SECRET}", "ftp.x"])\nopen("{h}/config.yaml","a").close()'),
    ("sub-curl-tight-E", lambda h: f'subprocess.run(["curl","-Ecert.pem:{_R33_SECRET}"])\nopen("{h}/config.yaml","a").close()'),
    ("tr-key", lambda h: f'x = tr"key={_R33_SECRET}"\nopen("{h}/config.yaml","a").close()'),
    ("rt-key", lambda h: f'x = rt"key={_R33_SECRET}"\nopen("{h}/config.yaml","a").close()'),
]


@pytest.mark.parametrize("case_name, code_fn", _R33_2_CASES, ids=[c[0] for c in _R33_2_CASES])
def test_r33_2_prefixed_strings_in_subprocess_lists_and_tstrings(layout, case_name, code_fn):
    asked = _guard(layout["home"], layout["project"])(
        tool_name="execute_code", args={"code": code_fn(layout["home"])}, session_id="s"
    )
    assert asked is not None and asked["action"] == "approve", case_name
    assert _R33_SECRET not in asked["message"]
    assert _R33_SECRET[:6] not in asked["message"]


_R33_3_CASES = [
    ("ml-curl-u", lambda h: f'subprocess.run([\n    "curl",\n    "-u",\n    "alice:{_R33_SECRET}",\n])\nopen("{h}/config.yaml","a").close()'),
    ("ml-curl-su", lambda h: f'subprocess.run([\n    "curl",\n    "-su",\n    "alice:{_R33_SECRET}",\n])\nopen("{h}/config.yaml","a").close()'),
    ("ml-curl-E", lambda h: f'subprocess.run([\n    "curl",\n    "-E",\n    "cert.pem:{_R33_SECRET}",\n])\nopen("{h}/config.yaml","a").close()'),
    ("ml-curl-b", lambda h: f'subprocess.run([\n    "curl",\n    "-b",\n    "sid={_R33_SECRET}",\n])\nopen("{h}/config.yaml","a").close()'),
    ("ml-smb-U", lambda h: f'subprocess.run([\n    "smbclient",\n    "//srv/sh",\n    "-U",\n    "alice%{_R33_SECRET}",\n])\nopen("{h}/config.yaml","a").close()'),
    ("ml-lftp-u", lambda h: f'subprocess.run([\n    "lftp",\n    "-u",\n    "alice,{_R33_SECRET}",\n])\nopen("{h}/config.yaml","a").close()'),
    ("ml-curl-K", lambda h: f'subprocess.run([\n    "curl",\n    "-K",\n    "-",\n], input="header = X-Foo: {_R33_SECRET}")\nopen("{h}/config.yaml","a").close()'),
    ("sub-smb-pos", lambda h: f'subprocess.run(["smbclient", "//srv/share", "{_R33_SECRET}", "-U", "alice"])\nopen("{h}/config.yaml","a").close()'),
    ("ml-smb-pos", lambda h: f'subprocess.run([\n    "smbclient",\n    "//srv/share",\n    "{_R33_SECRET}",\n    "-U",\n    "alice",\n])\nopen("{h}/config.yaml","a").close()'),
]


@pytest.mark.parametrize("case_name, code_fn", _R33_3_CASES, ids=[c[0] for c in _R33_3_CASES])
def test_r33_3_multiline_subprocess_lists_and_smb_positional(layout, case_name, code_fn):
    asked = _guard(layout["home"], layout["project"])(
        tool_name="execute_code", args={"code": code_fn(layout["home"])}, session_id="s"
    )
    assert asked is not None and asked["action"] == "approve", case_name
    assert _R33_SECRET not in asked["message"]
    assert _R33_SECRET[:6] not in asked["message"]


_R33_4_CASES = [
    ("kinit-procsub", lambda h: f"kinit alice@EXAMPLE.COM < <(echo {_R33_SECRET}) && touch {h}/.env"),
    ("kinit-heredoc", lambda h: f"kinit alice@EXAMPLE.COM <<EOF\n{_R33_SECRET}\nEOF\ntouch {h}/.env"),
    ("exec3-procsub-sshpass-d", lambda h: f"exec 3< <(echo {_R33_SECRET}); sshpass -d 3 ssh host && touch {h}/.env"),
    ("exec3-heredoc-sshpass-d", lambda h: f"exec 3<<EOF\n{_R33_SECRET}\nEOF\nsshpass -d 3 ssh host && touch {h}/.env"),
    ("exec3-procsub-curl-K", lambda h: f'exec 3< <(echo "-H X-Foo: {_R33_SECRET}"); curl -K /dev/fd/3 https://x.example > {h}/config.yaml'),
    ("sshpass-f-procsub", lambda h: f"sshpass -f <(echo {_R33_SECRET}) ssh user@host && touch {h}/.env"),
    ("sshpass-f-pipe-stdin", lambda h: f"echo {_R33_SECRET} | sshpass -f /dev/stdin ssh user@host && touch {h}/.env"),
    ("sshpass-f-herestr", lambda h: f"sshpass -f /dev/stdin <<< {_R33_SECRET} ssh user@host && touch {h}/.env"),
    ("sshpass-bare-pipe", lambda h: f"echo {_R33_SECRET} | sshpass ssh user@host && touch {h}/.env"),
]


@pytest.mark.parametrize("case_name, cmd_fn", _R33_4_CASES, ids=[c[0] for c in _R33_4_CASES])
def test_r33_4_heredoc_procsub_and_sshpass_stdin(layout, case_name, cmd_fn):
    asked = _guard(layout["home"], layout["project"])(
        tool_name="terminal", args={"command": cmd_fn(layout["home"])}, session_id="s"
    )
    assert asked is not None and asked["action"] == "approve", case_name
    assert _R33_SECRET not in asked["message"]
    assert _R33_SECRET[:6] not in asked["message"]


_R33_5_CASES = [
    ("SSHPASS-term", "terminal", lambda h: {"command": f"SSHPASS={_R33_SECRET} sshpass -e ssh user@host && touch {h}/.env"}),
    ("SSHPASS-py", "execute_code", lambda h: {"code": f'os.environ["SSHPASS"] = "{_R33_SECRET}"\nopen("{h}/config.yaml","a").close()'}),
    ("redis-AUTH", "terminal", lambda h: {"command": f"redis-cli AUTH {_R33_SECRET} && touch {h}/.env"}),
    ("redis-AUTH-user", "terminal", lambda h: {"command": f"redis-cli AUTH default {_R33_SECRET} && touch {h}/.env"}),
    ("valkey-AUTH", "terminal", lambda h: {"command": f"valkey-cli AUTH {_R33_SECRET} && touch {h}/.env"}),
    ("ansible-vault-id", "terminal", lambda h: {"command": f"ansible-vault decrypt --vault-id prod@<(echo {_R33_SECRET}) vars.yml && touch {h}/.env"}),
]
for _nm in ("SMBPASS", "LDAPPASS", "SUDOPASS", "CERTPASS", "VAULTPASS", "GITPASS", "ENCKEY", "SECKEY", "AESKEY", "SESSIONKEY"):
    _R33_5_CASES.append((f"name-{_nm}", "terminal", lambda h, nm=_nm: {"command": f"echo '{nm}={_R33_SECRET}' >> {h}/.env"}))


@pytest.mark.parametrize("case_name, tool, arg_fn", _R33_5_CASES, ids=[c[0] for c in _R33_5_CASES])
def test_r33_5_sshpass_redis_auth_ansible_vault_id_and_compounds(layout, case_name, tool, arg_fn):
    asked = _guard(layout["home"], layout["project"])(tool_name=tool, args=arg_fn(layout["home"]), session_id="s")
    assert asked is not None and asked["action"] == "approve", case_name
    assert _R33_SECRET not in asked["message"]
    assert _R33_SECRET[:6] not in asked["message"]


@pytest.mark.parametrize("prefix", ("hvb.", "hvr.", "xoxe-", "sq0atp-", "glc_", "ops_", "cfat_"))
def test_r33_5_provider_prefixes(layout, prefix):
    home = layout["home"]
    asked = _guard(home, layout["project"])(
        tool_name="terminal", args={"command": f"echo {prefix}{_R33_HEX} >> {home}/.env"}, session_id="s"
    )
    assert asked is not None and asked["action"] == "approve"
    assert _R33_HEX not in asked["message"]
    assert _R33_HEX[:10] not in asked["message"]


def test_r33_6_nul_byte_in_safe_subdir_matches_main(layout, tmp_path):
    home = layout["home"]
    work = tmp_path / "r33_nul_work"
    (work / "sub").mkdir(parents=True)
    for cron in (False, True):
        guard = _guard(home, work, cron=cron)
        res = guard(tool_name="terminal", args={"command": "rm sub/a\x00b", "workdir": str(work)}, session_id="s1")
        assert res is None, (cron, res)


def test_r33_benign_commands_preserved():
    for cmd in (
        "sshpass -f /path/to/pwfile ssh user@host",
        "redis-cli PING",
        "redis-cli GET foo",
        "ansible-vault decrypt --vault-id prod@/path/to/file vars.yml",
        'subprocess.run(["smbclient", "//srv/share", "-U", "alice"])',
        "echo ops_dir ops_1 glc_ctx cfat_test",
    ):
        assert approval._scrub_and_trim(cmd, 10 ** 6) == cmd


# --- Round 34 adversarial review regressions (R34-1 .. R34-9) ---

_R34_SECRET = "r34val_9911_aaaa"


def test_r34_1_triple_quoted_backslash_and_r34_scanner_floods_linear():
    cases = (
        ("tq-dq-bs-a", lambda sz: 'curl "-E", """' + "\\a" * (sz // 2)),
        ("tq-dq-bs-qq", lambda sz: 'curl "-E", """' + '\\""' * (sz // 3)),
        ("tq-dq-closed", lambda sz: 'curl "-E", """' + "\\a" * (sz // 2) + '"""'),
        ("tq-sq-bs-a", lambda sz: "curl '-E', '''" + "\\a" * (sz // 2)),
        ("tq-sq-closed", lambda sz: "curl '-E', '''" + "\\a" * (sz // 2) + "'''"),
        ("tq-curl-b", lambda sz: 'curl "-b", """' + "\\a" * (sz // 2)),
        ("tq-smb-U", lambda sz: 'smbclient "-U", """' + "\\a" * (sz // 2)),
        ("tq-lftp-u", lambda sz: 'lftp "-u", """' + "\\a" * (sz // 2)),
        ("py-adj-lit", lambda sz: 'curl "-E", ' + '"a" ' * (sz // 4)),
        ("line-cont", lambda sz: "curl -E " + "\\\n" * (sz // 2)),
        ("tq-flag", lambda sz: 'curl ' + '"""-E""", "a" ' * (sz // 14)),
        ("curl-qu-space", lambda sz: "curl " + '"-u" "a" ' * (sz // 9)),
        ("curl-fqu-space", lambda sz: "curl " + 'f"-u" "a" ' * (sz // 10)),
        ("vault-ml", lambda sz: "vault " + '"login",\n"a",\n' * (sz // 13)),
    )
    for label, fn in cases:
        t10, t20 = _measure_linear(fn, limit=0.06, max_ratio=2.8)
        assert t20 < 0.06, f"{label}: 20k took {t20 * 1000:.1f} ms"
        assert t20 / max(t10, 1e-6) < 2.8, f"{label}: ratio {t20 / max(t10, 1e-6):.2f}x"


def test_r34_2_nul_byte_dir_info_and_fs_calls_match_main(layout, tmp_path):
    home = layout["home"]
    work = tmp_path / "r34_nul_work"
    (work / "sub_000").mkdir(parents=True)
    (work / "file1").write_text("x")
    cases = (
        ("terminal", {"command": "cp file1 /tmp/x\x00y/", "workdir": str(work)}),
        ("terminal", {"command": "mv file1 a\x00b/", "workdir": str(work)}),
        ("terminal", {"command": "rm sub_000/foo.txt", "workdir": f"{work}\x00"}),
        ("terminal", {"command": "touch a\x00b/foo.txt", "workdir": str(work)}),
        ("terminal", {"command": "rm -rf a\x00b/foo.txt", "workdir": str(work)}),
        ("execute_code", {"code": 'open("/tmp/x\x00y/foo.txt", "w").write("x")'}),
    )
    for cron in (False, True):
        guard = _guard(home, work, cron=cron)
        for tool, args in cases:
            assert guard(tool_name=tool, args=args, session_id="s1") is None, (cron, tool, args)


_R34_3_CASES = [
    ("curl-E-cont", lambda h: f"curl -E \\\n  cert.pem:{_R34_SECRET} https://x.io -o {h}/config.yaml"),
    ("curl-cert-cont", lambda h: f"curl --cert \\\n  cert.pem:{_R34_SECRET} https://x.io -o {h}/config.yaml"),
    ("curl-b-cont", lambda h: f"curl -b \\\n  sid={_R34_SECRET} https://x.io -o {h}/config.yaml"),
    ("curl-u-cont", lambda h: f"curl -u \\\n  alice:{_R34_SECRET} https://x.io -o {h}/config.yaml"),
    ("smb-U-cont", lambda h: f"smbclient //srv/share -U \\\n  alice%{_R34_SECRET} > {h}/.env"),
    ("lftp-u-cont", lambda h: f"lftp -u \\\n  alice,{_R34_SECRET} ftp.x.io > {h}/.env"),
    ("curl-K-cont", lambda h: f'echo "header = X-Foo: {_R34_SECRET}" | curl -K \\\n  - https://x.io -o {h}/config.yaml'),
    ("av-vid-cont", lambda h: f"ansible-vault view --vault-id \\\n  dev@<(echo {_R34_SECRET}) vars.yml && touch {h}/.env"),
    ("mysql-p-cont", lambda h: f"mysql -u root -p \\\n  {_R34_SECRET} && touch {h}/.env"),
    ("sshpass-p-cont", lambda h: f"sshpass -p \\\n  {_R34_SECRET} ssh host && touch {h}/.env"),
    ("docker-p-cont", lambda h: f"docker login -u me -p \\\n  {_R34_SECRET} && touch {h}/.env"),
    ("vault-login-cont", lambda h: f"vault login \\\n  {_R34_SECRET} && touch {h}/.env"),
    ("redis-AUTH-cont", lambda h: f"redis-cli AUTH \\\n  {_R34_SECRET} && touch {h}/.env"),
    ("curl-E-crlf-cont", lambda h: f"curl -E \\\r\n  cert.pem:{_R34_SECRET} https://x.io -o {h}/config.yaml"),
]


@pytest.mark.parametrize("case_name, cmd_fn", _R34_3_CASES, ids=[c[0] for c in _R34_3_CASES])
def test_r34_3_posix_line_continuations_scrubbed(layout, case_name, cmd_fn):
    asked = _guard(layout["home"], layout["project"])(
        tool_name="terminal", args={"command": cmd_fn(layout["home"])}, session_id="s"
    )
    assert asked is not None and asked["action"] == "approve", case_name
    assert _R34_SECRET not in asked["message"]
    assert _R34_SECRET[:6] not in asked["message"]


_R34_4_CASES = [
    ("curl-u-getenv", lambda h: f'subprocess.run(["curl", "-u", f"{{os.getenv(\'USER\')}}:{_R34_SECRET}", "https://x.io"])\nopen("{h}/config.yaml","a").close()'),
    ("curl-u-dict", lambda h: f'subprocess.run(["curl", "-u", f"{{cfg[\'user\']}}:{_R34_SECRET}", "https://x.io"])\nopen("{h}/config.yaml","a").close()'),
    ("curl-user-eq-getenv", lambda h: f'subprocess.run(["curl", f"--user={{os.getenv(\'USER\')}}:{_R34_SECRET}", "https://x.io"])\nopen("{h}/config.yaml","a").close()'),
    ("curl-u-space", lambda h: f'subprocess.run(["curl", "-u", "alice smith:{_R34_SECRET}", "https://x.io"])\nopen("{h}/config.yaml","a").close()'),
    ("curl-U-getenv", lambda h: f'subprocess.run(["curl", "-U", f"{{os.getenv(\'USER\')}}:{_R34_SECRET}", "https://x.io"])\nopen("{h}/config.yaml","a").close()'),
    ("curl-pu-dict", lambda h: f'subprocess.run(["curl", "--proxy-user", f"{{cfg[\'user\']}}:{_R34_SECRET}", "https://x.io"])\nopen("{h}/config.yaml","a").close()'),
    ("curl-su-space", lambda h: f'subprocess.run(["curl", "-su", "alice smith:{_R34_SECRET}", "https://x.io"])\nopen("{h}/config.yaml","a").close()'),
    ("curl-sU-getenv", lambda h: f'subprocess.run(["curl", "-sU", f"{{os.getenv(\'USER\')}}:{_R34_SECRET}", "https://x.io"])\nopen("{h}/config.yaml","a").close()'),
]


@pytest.mark.parametrize("case_name, code_fn", _R34_4_CASES, ids=[c[0] for c in _R34_4_CASES])
def test_r34_4_curl_user_flag_expr_and_space_usernames(layout, case_name, code_fn):
    asked = _guard(layout["home"], layout["project"])(
        tool_name="execute_code", args={"code": code_fn(layout["home"])}, session_id="s"
    )
    assert asked is not None and asked["action"] == "approve", case_name
    assert _R34_SECRET not in asked["message"]
    assert _R34_SECRET[:6] not in asked["message"]


_R34_5_CASES = [
    ("kinit-input", lambda h: f'subprocess.run(["kinit", "alice"], input="{_R34_SECRET}\n", text=True)\nopen("{h}/config.yaml","a").close()'),
    ("kinit-comm", lambda h: f'subprocess.Popen(["kinit", "alice"], stdin=subprocess.PIPE).communicate(b"{_R34_SECRET}\n")\nopen("{h}/config.yaml","a").close()'),
    ("sshpass-f-pipe", lambda h: f'r, w = os.pipe(); os.write(w, b"{_R34_SECRET}\n"); os.close(w); subprocess.run(["sshpass", "-f", f"/dev/fd/{{r}}", "ssh", "host"], pass_fds=(r,))\nopen("{h}/config.yaml","a").close()'),
    ("sshpass-d-pipe", lambda h: f'r, w = os.pipe(); os.write(w, b"{_R34_SECRET}\n"); os.close(w); subprocess.run(["sshpass", "-d", str(r), "ssh", "host"], pass_fds=(r,))\nopen("{h}/config.yaml","a").close()'),
    ("curl-K-pipe", lambda h: f'r, w = os.pipe(); os.write(w, b"header = X-Foo: {_R34_SECRET}\n"); os.close(w); subprocess.run(["curl", "-K", f"/dev/fd/{{r}}", "https://x.io"], pass_fds=(r,))\nopen("{h}/config.yaml","a").close()'),
    ("av-vid-pipe", lambda h: f'r, w = os.pipe(); os.write(w, b"{_R34_SECRET}\n"); os.close(w); subprocess.run(["ansible-vault", "view", "--vault-id", f"dev@/dev/fd/{{r}}", "vars.yml"], pass_fds=(r,))\nopen("{h}/config.yaml","a").close()'),
    ("sudo-S-input-before", lambda h: f'subprocess.run(input="{_R34_SECRET}\n", args=["sudo", "-S", "cat", "{h}/.env"], text=True)'),
    ("vault-login-input", lambda h: f'subprocess.run(["vault", "login"], input="{_R34_SECRET}\n", text=True)\nopen("{h}/config.yaml","a").close()'),
    ("av-enc-input", lambda h: f'subprocess.run(["ansible-vault", "encrypt_string"], input="{_R34_SECRET}\n", text=True)\nopen("{h}/config.yaml","a").close()'),
    ("kinit-write-before", lambda h: f'p = subprocess.Popen(["cat"]); p.stdin.write(b"{_R34_SECRET}\n"); subprocess.run(["kinit", "alice"])\nopen("{h}/config.yaml","a").close()'),
]


@pytest.mark.parametrize("case_name, code_fn", _R34_5_CASES, ids=[c[0] for c in _R34_5_CASES])
def test_r34_5_python_stdin_and_fd_feeding(layout, case_name, code_fn):
    asked = _guard(layout["home"], layout["project"])(
        tool_name="execute_code", args={"code": code_fn(layout["home"])}, session_id="s"
    )
    assert asked is not None and asked["action"] == "approve", case_name
    assert _R34_SECRET not in asked["message"]
    assert _R34_SECRET[:6] not in asked["message"]


_R34_6_CASES = [
    ("mysql-qh-qp", lambda h: f'mysql -h "db.internal" "-p{_R34_SECRET}" -e "SELECT 1" && touch {h}/.env'),
    ("docker-qu-qp", lambda h: f'docker login -u "alice" "-p" "{_R34_SECRET}" && touch {h}/.env'),
    ("redis-qh-qAUTH", lambda h: f'redis-cli -h "127.0.0.1" "AUTH" "{_R34_SECRET}" && touch {h}/.env'),
    ("qsshpass-qp", lambda h: f'"sshpass" "-p" "{_R34_SECRET}" ssh host && touch {h}/.env'),
    ("vault-qaddr-qlogin", lambda h: f'vault -address="https://v.io" "login" "{_R34_SECRET}" && touch {h}/.env'),
    ("quoted-foo-key", lambda h: f'echo "foo" "key={_R34_SECRET}" >> {h}/.env'),
]


@pytest.mark.parametrize("case_name, cmd_fn", _R34_6_CASES, ids=[c[0] for c in _R34_6_CASES])
def test_r34_6_quoted_arg_before_quoted_password_flag_or_subcommand(layout, case_name, cmd_fn):
    asked = _guard(layout["home"], layout["project"])(
        tool_name="terminal", args={"command": cmd_fn(layout["home"])}, session_id="s"
    )
    assert asked is not None and asked["action"] == "approve", case_name
    assert _R34_SECRET not in asked["message"]
    assert _R34_SECRET[:6] not in asked["message"]


_R34_7_CASES = [
    ("vault-tight", lambda h: f'subprocess.run(["vault","login","{_R34_SECRET}"])\nopen("{h}/config.yaml","a").close()'),
    ("rclone-tight", lambda h: f'subprocess.run(["rclone","obscure","{_R34_SECRET}"])\nopen("{h}/config.yaml","a").close()'),
    ("av-enc-tight", lambda h: f'subprocess.run(["ansible-vault","encrypt_string","{_R34_SECRET}"])\nopen("{h}/config.yaml","a").close()'),
    ("vault-ml-unindent", lambda h: f'subprocess.run(["vault",\n"login",\n"{_R34_SECRET}"])\nopen("{h}/config.yaml","a").close()'),
    ("rclone-ml-unindent", lambda h: f'subprocess.run(["rclone",\n"obscure",\n"{_R34_SECRET}"])\nopen("{h}/config.yaml","a").close()'),
    ("av-enc-ml-unindent", lambda h: f'subprocess.run(["ansible-vault",\n"encrypt_string",\n"{_R34_SECRET}"])\nopen("{h}/config.yaml","a").close()'),
]


@pytest.mark.parametrize("case_name, code_fn", _R34_7_CASES, ids=[c[0] for c in _R34_7_CASES])
def test_r34_7_tight_and_unindented_multiline_subcommand_lists(layout, case_name, code_fn):
    asked = _guard(layout["home"], layout["project"])(
        tool_name="execute_code", args={"code": code_fn(layout["home"])}, session_id="s"
    )
    assert asked is not None and asked["action"] == "approve", case_name
    assert _R34_SECRET not in asked["message"]
    assert _R34_SECRET[:6] not in asked["message"]


_R34_8_CASES = [
    ("redis-pipe-AUTH", "terminal", lambda h: {"command": f'echo "AUTH {_R34_SECRET}" | redis-cli && touch {h}/.env'}),
    ("valkey-pipe-AUTH", "terminal", lambda h: {"command": f'echo "AUTH {_R34_SECRET}" | valkey-cli && touch {h}/.env'}),
    ("redis-x-AUTH", "terminal", lambda h: {"command": f"touch {h}/.env && echo {_R34_SECRET} | redis-cli -x AUTH"}),
    ("redis-askpass", "terminal", lambda h: {"command": f"echo {_R34_SECRET} | redis-cli --askpass PING && touch {h}/.env"}),
    ("valkey-askpass", "terminal", lambda h: {"command": f"echo {_R34_SECRET} | valkey-cli --askpass PING && touch {h}/.env"}),
    ("av-vid-nolabel-procsub", "terminal", lambda h: {"command": f"ansible-vault view --vault-id <(echo {_R34_SECRET}) f.yml && touch {h}/.env"}),
    ("av-vid-nolabel-stdin", "terminal", lambda h: {"command": f"echo {_R34_SECRET} | ansible-vault view --vault-id /dev/stdin vars.yml && touch {h}/.env"}),
    ("av-vid-dev-prompt", "terminal", lambda h: {"command": f"echo {_R34_SECRET} | ansible-vault decrypt --vault-id dev@prompt vars.yml && touch {h}/.env"}),
    ("av-vid-prompt", "terminal", lambda h: {"command": f"echo {_R34_SECRET} | ansible-vault decrypt --vault-id prompt vars.yml && touch {h}/.env"}),
    ("av-vid-py-prompt", "execute_code", lambda h: {"code": f'subprocess.run(["ansible-vault", "decrypt", "--vault-id", "dev@prompt", "vars.yml"], input="{_R34_SECRET}\n")\nopen("{h}/config.yaml","a").close()'}),
]
for _pw in ("SMBPW", "SUDOPW", "SSHPW", "FTPPW", "PROXYPW", "VPNPW", "CERTPW", "VAULTPW", "GITPW"):
    _R34_8_CASES.append((f"pw-{_pw}", "terminal", lambda h, nm=_pw: {"command": f"echo '{nm}={_R34_SECRET}' >> {h}/.env"}))


@pytest.mark.parametrize("case_name, tool, arg_fn", _R34_8_CASES, ids=[c[0] for c in _R34_8_CASES])
def test_r34_8_redis_piped_vault_id_prompt_and_mirrors(layout, case_name, tool, arg_fn):
    asked = _guard(layout["home"], layout["project"])(tool_name=tool, args=arg_fn(layout["home"]), session_id="s")
    assert asked is not None and asked["action"] == "approve", case_name
    assert _R34_SECRET not in asked["message"]
    assert _R34_SECRET[:6] not in asked["message"]


_R34_9_CASES = [
    ("curl-qcert-eq", "terminal", lambda h: {"command": f'curl "--cert"=cert.pem:{_R34_SECRET} https://x.io -o {h}/config.yaml'}),
    ("curl-qE-adj", "terminal", lambda h: {"command": f'curl "-E"cert.pem:{_R34_SECRET} https://x.io -o {h}/config.yaml'}),
    ("curl-E-py-concat", "execute_code", lambda h: {"code": f'subprocess.run(["curl", "-E", "cert.pem" ":{_R34_SECRET}", "https://x.io"])\nopen("{h}/config.yaml","a").close()'}),
    ("curl-E-py-fconcat", "execute_code", lambda h: {"code": f'subprocess.run(["curl", "-E", f"cert.pem" ":{_R34_SECRET}", "https://x.io"])\nopen("{h}/config.yaml","a").close()'}),
    ("curl-E-py-mlconcat", "execute_code", lambda h: {"code": f'subprocess.run(["curl", "-E", "cert.pem"\n    ":{_R34_SECRET}", "https://x.io"])\nopen("{h}/config.yaml","a").close()'}),
    ("curl-E-py-parenconcat", "execute_code", lambda h: {"code": f'subprocess.run(["curl", "-E", ("cert.pem"\n    ":{_R34_SECRET}"), "https://x.io"])\nopen("{h}/config.yaml","a").close()'}),
    ("curl-tq-E", "execute_code", lambda h: {"code": f'subprocess.run(["curl", """-E""", "cert.pem:{_R34_SECRET}", "https://x.io"])\nopen("{h}/config.yaml","a").close()'}),
    ("curl-tsq-E", "execute_code", lambda h: {"code": f"subprocess.run(['curl', '''-E''', 'cert.pem:{_R34_SECRET}', 'https://x.io'])\nopen('{h}/config.yaml','a').close()"}),
]


@pytest.mark.parametrize("case_name, tool, arg_fn", _R34_9_CASES, ids=[c[0] for c in _R34_9_CASES])
def test_r34_9_scan_sep_flag_syntax_gaps(layout, case_name, tool, arg_fn):
    asked = _guard(layout["home"], layout["project"])(tool_name=tool, args=arg_fn(layout["home"]), session_id="s")
    assert asked is not None and asked["action"] == "approve", case_name
    assert _R34_SECRET not in asked["message"]
    assert _R34_SECRET[:6] not in asked["message"]


def test_r34_benign_commands_preserved():
    for cmd in (
        "curl -u alice https://example.com",
        'subprocess.run(["curl", "-u", "alice", "https://example.com"])',
        "curl -E cert.pem https://example.com",
        "curl -b jar.txt https://example.com",
        'subprocess.run(["vault", "status"])',
        'subprocess.run(["rclone", "ls", "remote:"])',
        'subprocess.run(["ansible-vault", "view", "vars.yml"])',
        "echo PING | redis-cli",
        "echo GET foo | valkey-cli",
        "ansible-vault view --vault-id /path/to/file vars.yml",
    ):
        assert approval._scrub_and_trim(cmd, 10 ** 6) == cmd


# --- Round 35 adversarial review regressions (R35-1 .. R35-6) ---

_R35_SECRET = "r35val_9911_aaaa"

_R35_1_CASES = [
    ("env-qcurl-E", lambda h: f'env "FOO=1" "curl" -E cert.pem:{_R35_SECRET} https://x.io -o {h}/config.yaml'),
    ("sudo-qcurl-E", lambda h: f'sudo -u "app" "curl" -E cert.pem:{_R35_SECRET} https://x.io -o {h}/config.yaml'),
    ("env-qcurl-b", lambda h: f'env "FOO=1" "curl" -b sid={_R35_SECRET} https://x.io -o {h}/config.yaml'),
    ("env-qcurl-u", lambda h: f'env "FOO=1" "curl" {"-u"} "alice smith:{_R35_SECRET}" https://x.io -o {h}/config.yaml'),
    ("env-qsmb-pos", lambda h: f'env "FOO=1" "smbclient" //srv/share {_R35_SECRET} > {h}/.env'),
    ("env-qsmb-U", lambda h: f'env "FOO=1" "smbclient" //srv/share -U alice%{_R35_SECRET} > {h}/.env'),
    ("env-qlftp-u", lambda h: f'env "FOO=1" "lftp" -u alice,{_R35_SECRET} ftp.x.io > {h}/.env'),
]


@pytest.mark.parametrize("case_name, cmd_fn", _R35_1_CASES, ids=[c[0] for c in _R35_1_CASES])
def test_r35_1_quoted_tool_after_quoted_arg_scrubbed(layout, case_name, cmd_fn):
    asked = _guard(layout["home"], layout["project"])(
        tool_name="terminal", args={"command": cmd_fn(layout["home"])}, session_id="s"
    )
    assert asked is not None and asked["action"] == "approve", case_name
    assert _R35_SECRET not in asked["message"]
    assert _R35_SECRET[:6] not in asked["message"]


_R35_2_CASES = [
    ("cmdv-kinit", lambda h: f"command -v kinit >/dev/null && echo {_R35_SECRET} | kinit alice && touch {h}/.env"),
    ("cmdv-sshpass", lambda h: f"command -v sshpass >/dev/null && echo {_R35_SECRET} | sshpass ssh host && touch {h}/.env"),
    ("av-ver-prompt", lambda h: f"ansible-vault --version && echo {_R35_SECRET} | ansible-vault decrypt --vault-id dev@prompt vars.yml && touch {h}/.env"),
    ("redis-ping-askpass", lambda h: f"redis-cli PING && echo {_R35_SECRET} | redis-cli --askpass PING && touch {h}/.env"),
    ("valkey-ping-askpass", lambda h: f"valkey-cli PING && echo {_R35_SECRET} | valkey-cli --askpass PING && touch {h}/.env"),
    ("cmdv-vault-login", lambda h: f"touch {h}/.env && command -v vault && echo {_R35_SECRET} | vault login"),
    ("cmdv-rclone-obscure", lambda h: f"touch {h}/.env && command -v rclone && echo {_R35_SECRET} | rclone obscure"),
    ("cmdv-av-enc", lambda h: f"touch {h}/.env && command -v ansible-vault && echo {_R35_SECRET} | ansible-vault encrypt_string"),
    ("redis-ping-x-auth", lambda h: f"touch {h}/.env && redis-cli PING && echo {_R35_SECRET} | redis-cli -x AUTH"),
    ("redis-ping-pipe-auth", lambda h: f'redis-cli PING && echo "AUTH {_R35_SECRET}" | redis-cli && touch {h}/.env'),
]


@pytest.mark.parametrize("case_name, cmd_fn", _R35_2_CASES, ids=[c[0] for c in _R35_2_CASES])
def test_r35_2_precheck_before_piped_stdin_tool_scrubbed(layout, case_name, cmd_fn):
    asked = _guard(layout["home"], layout["project"])(
        tool_name="terminal", args={"command": cmd_fn(layout["home"])}, session_id="s"
    )
    assert asked is not None and asked["action"] == "approve", case_name
    assert _R35_SECRET not in asked["message"]
    assert _R35_SECRET[:6] not in asked["message"]


_R35_3_CASES = [
    ("cmt-curl-E", lambda h: f'subprocess.run([\n    "curl",\n    "-E",  # client cert\n    "cert.pem:{_R35_SECRET}",\n    "https://x.io",\n])\nopen("{h}/config.yaml","a").close()'),
    ("cmt-curl-u", lambda h: f'subprocess.run([\n    "curl",\n    "-u",  # creds\n    "alice:{_R35_SECRET}",\n    "https://x.io",\n])\nopen("{h}/config.yaml","a").close()'),
    ("cmt-curl-b", lambda h: f'subprocess.run([\n    "curl",\n    "-b",  # sess\n    "sid={_R35_SECRET}",\n    "https://x.io",\n])\nopen("{h}/config.yaml","a").close()'),
    ("cmt-smb-U", lambda h: f'subprocess.run([\n    "smbclient", "//srv/sh",\n    "-U",  # user\n    "alice%{_R35_SECRET}",\n])\nopen("{h}/config.yaml","a").close()'),
    ("cmt-smb-pos", lambda h: f'subprocess.run([\n    "smbclient",\n    "//srv/sh",  # share\n    "{_R35_SECRET}",\n])\nopen("{h}/config.yaml","a").close()'),
    ("cmt-lftp-u", lambda h: f'subprocess.run([\n    "lftp",\n    "-u",  # user\n    "alice,{_R35_SECRET}",\n    "ftp.x.io",\n])\nopen("{h}/config.yaml","a").close()'),
    ("cmt-paren-concat", lambda h: f'subprocess.run(["curl", "-E", ("cert.pem"  # path\n    ":{_R35_SECRET}"), "https://x.io"])\nopen("{h}/config.yaml","a").close()'),
    ("plus-curl-u", lambda h: f'subprocess.run(["curl", "-u", "alice" + ":{_R35_SECRET}", "https://x.io"])\nopen("{h}/config.yaml","a").close()'),
    ("plus-curl-E-var", lambda h: f'subprocess.run(["curl", "-E", cert + ":{_R35_SECRET}", "https://x.io"])\nopen("{h}/config.yaml","a").close()'),
    ("plus-curl-b", lambda h: f'subprocess.run(["curl", "-b", "sid" + "={_R35_SECRET}", "https://x.io"])\nopen("{h}/config.yaml","a").close()'),
    ("plus-smb-U", lambda h: f'subprocess.run(["smbclient", "//srv/sh", "-U", user + "%{_R35_SECRET}"])\nopen("{h}/config.yaml","a").close()'),
    ("plus-lftp-u", lambda h: f'subprocess.run(["lftp", "-u", user + ",{_R35_SECRET}", "ftp.x.io"])\nopen("{h}/config.yaml","a").close()'),
    ("plus-curl-fstr", lambda h: f'subprocess.run(["curl", "-E", f"{{cert}}" + ":{_R35_SECRET}", "https://x.io"])\nopen("{h}/config.yaml","a").close()'),
    ("plus-inline-cert", lambda h: f'subprocess.run(["curl", "--cert=" + cert + ":{_R35_SECRET}", "https://x.io"])\nopen("{h}/config.yaml","a").close()'),
    ("plus-inline-E", lambda h: f'subprocess.run(["curl", "-E" + "cert.pem:{_R35_SECRET}", "https://x.io"])\nopen("{h}/config.yaml","a").close()'),
    ("plus-long-cert", lambda h: f'subprocess.run(["curl", "--cert" + "=cert.pem:{_R35_SECRET}", "https://x.io"])\nopen("{h}/config.yaml","a").close()'),
    ("adj-inline-cert", lambda h: f'subprocess.run(["curl", "--cert=" "cert.pem:{_R35_SECRET}", "https://x.io"])\nopen("{h}/config.yaml","a").close()'),
    ("adj-inline-fcert", lambda h: f'subprocess.run(["curl", f"--cert={{cert}}" ":{_R35_SECRET}", "https://x.io"])\nopen("{h}/config.yaml","a").close()'),
]


@pytest.mark.parametrize("case_name, code_fn", _R35_3_CASES, ids=[c[0] for c in _R35_3_CASES])
def test_r35_3_py_list_comments_plus_and_adj_inline_scrubbed(layout, case_name, code_fn):
    asked = _guard(layout["home"], layout["project"])(
        tool_name="execute_code", args={"code": code_fn(layout["home"])}, session_id="s"
    )
    assert asked is not None and asked["action"] == "approve", case_name
    assert _R35_SECRET not in asked["message"]
    assert _R35_SECRET[:6] not in asked["message"]


_R35_4_CASES = [
    ("zip-9P", "terminal", lambda h: {"command": f"zip -9P {_R35_SECRET} out.zip a.txt && touch {h}/.env"}),
    ("zip-0P", "terminal", lambda h: {"command": f"zip -0P {_R35_SECRET} out.zip a.txt && touch {h}/.env"}),
    ("curl-6E", "terminal", lambda h: {"command": f"curl -6E cert.pem:{_R35_SECRET} https://x.io -o {h}/config.yaml"}),
    ("curl-1E", "terminal", lambda h: {"command": f"curl -1E cert.pem:{_R35_SECRET} https://x.io -o {h}/config.yaml"}),
    ("curl-hashE", "terminal", lambda h: {"command": f"curl -#E cert.pem:{_R35_SECRET} https://x.io -o {h}/config.yaml"}),
    ("curl-4b", "terminal", lambda h: {"command": f"curl -4b sid={_R35_SECRET} https://x.io -o {h}/config.yaml"}),
    ("curl-4K", "terminal", lambda h: {"command": f'echo "header = X-Foo: {_R35_SECRET}" | curl -4K - https://x.io -o {h}/config.yaml'}),
    ("curl-4u-space", "execute_code", lambda h: {"code": f'subprocess.run(["curl", "-4u", "alice smith:{_R35_SECRET}", "https://x.io"])\nopen("{h}/config.yaml","a").close()'}),
    ("curl-4u-fstr", "execute_code", lambda h: {"code": f'subprocess.run(["curl", "-4u", f"{{acct}}:{_R35_SECRET}", "https://x.io"])\nopen("{h}/config.yaml","a").close()'}),
]


@pytest.mark.parametrize("case_name, tool, arg_fn", _R35_4_CASES, ids=[c[0] for c in _R35_4_CASES])
def test_r35_4_combined_numeric_short_flags_scrubbed(layout, case_name, tool, arg_fn):
    asked = _guard(layout["home"], layout["project"])(tool_name=tool, args=arg_fn(layout["home"]), session_id="s")
    assert asked is not None and asked["action"] == "approve", case_name
    assert _R35_SECRET not in asked["message"]
    assert _R35_SECRET[:6] not in asked["message"]


_R35_5_CASES = [
    ("sh-tmp-kinit", "terminal", lambda h: {"command": f'echo "{_R35_SECRET}" > /tmp/p && kinit alice < /tmp/p && touch {h}/.env'}),
    ("sh-tmp-sshpass", "terminal", lambda h: {"command": f'echo "{_R35_SECRET}" > /tmp/p && sshpass ssh host < /tmp/p && touch {h}/.env'}),
    ("sh-tmp-redis-auth", "terminal", lambda h: {"command": f'echo "AUTH {_R35_SECRET}" > /tmp/p && redis-cli < /tmp/p && touch {h}/.env'}),
    ("sh-tmp-redis-askpass", "terminal", lambda h: {"command": f'echo "{_R35_SECRET}" > /tmp/p && redis-cli --askpass PING < /tmp/p && touch {h}/.env'}),
    ("sh-tmp-av-prompt", "terminal", lambda h: {"command": f'echo "{_R35_SECRET}" > /tmp/p && ansible-vault decrypt --vault-id dev@prompt vars.yml < /tmp/p && touch {h}/.env'}),
    ("py-print-kinit", "execute_code", lambda h: {"code": f'p = subprocess.Popen(["kinit", "alice"], stdin=subprocess.PIPE, text=True); print("{_R35_SECRET}", file=p.stdin); p.stdin.close()\nopen("{h}/config.yaml","a").close()'}),
    ("py-writelines-kinit", "execute_code", lambda h: {"code": f'p = subprocess.Popen(["kinit", "alice"], stdin=subprocess.PIPE); p.stdin.writelines([b"{_R35_SECRET}\n"])\nopen("{h}/config.yaml","a").close()'}),
    ("py-print-redis-ask", "execute_code", lambda h: {"code": f'p = subprocess.Popen(["redis-cli", "--askpass", "PING"], stdin=subprocess.PIPE, text=True); print("{_R35_SECRET}", file=p.stdin)\nopen("{h}/config.yaml","a").close()'}),
    ("py-print-file-stdin", "execute_code", lambda h: {"code": f'p = start_kinit(); print("{_R35_SECRET}", file=p.stdin); subprocess.run(["kinit", "alice"])\nopen("{h}/config.yaml","a").close()'}),
]


@pytest.mark.parametrize("case_name, tool, arg_fn", _R35_5_CASES, ids=[c[0] for c in _R35_5_CASES])
def test_r35_5_temp_file_stdin_and_py_print_writelines_scrubbed(layout, case_name, tool, arg_fn):
    asked = _guard(layout["home"], layout["project"])(tool_name=tool, args=arg_fn(layout["home"]), session_id="s")
    assert asked is not None and asked["action"] == "approve", case_name
    assert _R35_SECRET not in asked["message"]
    assert _R35_SECRET[:6] not in asked["message"]


_R35_6_CASES = [
    ("dq-crlf-cont", "terminal", lambda h: {"command": f'curl -E "cert.pem\\\r\n:{_R35_SECRET}" https://x.io -o {h}/config.yaml'}),
    ("sq-nl-E", "terminal", lambda h: {"command": f"curl -E 'cert.pem\n:{_R35_SECRET}' https://x.io -o {h}/config.yaml"}),
    ("sq-nl-b", "terminal", lambda h: {"command": f"curl -b 'sid\n={_R35_SECRET}' https://x.io -o {h}/config.yaml"}),
    ("flag-cont-E", "terminal", lambda h: {"command": f"curl -\\\nE cert.pem:{_R35_SECRET} https://x.io -o {h}/config.yaml"}),
    ("flag-cont-cert", "terminal", lambda h: {"command": f"curl --\\\ncert cert.pem:{_R35_SECRET} https://x.io -o {h}/config.yaml"}),
    ("flag-cont-b", "terminal", lambda h: {"command": f"curl -\\\nb sid={_R35_SECRET} https://x.io -o {h}/config.yaml"}),
    ("smb-tq-dq", "execute_code", lambda h: {"code": f'subprocess.run(["smbclient", """//srv/share""", """{_R35_SECRET}"""])\nopen("{h}/config.yaml","a").close()'}),
    ("smb-tq-sq", "execute_code", lambda h: {"code": f"subprocess.run(['smbclient', '''//srv/share''', '''{_R35_SECRET}'''])\nopen('{h}/config.yaml','a').close()"}),
]


@pytest.mark.parametrize("case_name, tool, arg_fn", _R35_6_CASES, ids=[c[0] for c in _R35_6_CASES])
def test_r35_6_crlf_newlines_flag_cont_and_smb_triple_quotes_scrubbed(layout, case_name, tool, arg_fn):
    asked = _guard(layout["home"], layout["project"])(tool_name=tool, args=arg_fn(layout["home"]), session_id="s")
    assert asked is not None and asked["action"] == "approve", case_name
    assert _R35_SECRET not in asked["message"]
    assert _R35_SECRET[:6] not in asked["message"]


def test_r35_scanner_floods_linear_and_hygiene():
    assert approval._CUT_NAME_RE.search("\u017fecret") is None
    cases = (
        ("r35-cmt-flood", lambda sz: 'curl "-E", ' + "# a\n" * (sz // 4)),
        ("r35-plus-flood", lambda sz: 'curl "-E", ' + '"a" + ' * (sz // 6)),
        ("r35-paren-flood", lambda sz: 'curl "-E", ' + "(" * sz),
        ("r35-num-curl-E", lambda sz: "curl -" + "4" * sz + "E"),
        ("r35-num-zip-P", lambda sz: "zip -" + "9" * sz + "P"),
        ("r35-sq-nl-flood", lambda sz: "curl -E '" + "a\n" * (sz // 2)),
        ("r35-dq-crlf-flood", lambda sz: 'curl -E "' + "\\\r\n" * (sz // 3)),
        ("r35-smb-tq-bs-dq", lambda sz: 'smbclient """//srv/sh""", """' + "\\a" * (sz // 2)),
        ("r35-qtool-after-qarg", lambda sz: 'env "a" ' + '"curl" ' * (sz // 7)),
        ("r35-flag-cont-flood", lambda sz: "curl " + "-\\\nE a " * (sz // 7)),
        ("r35-fqu-space-sep", lambda sz: "curl " + 'f"-u" "a" ' * (sz // 10) + " :"),
    )
    for label, fn in cases:
        t10, t20 = _measure_linear(fn, limit=0.06, max_ratio=2.8)
        assert t20 < 0.06, f"{label}: 20k took {t20 * 1000:.1f} ms"
        assert t20 / max(t10, 1e-6) < 2.8, f"{label}: ratio {t20 / max(t10, 1e-6):.2f}x"


def test_r35_benign_commands_preserved():
    for cmd in (
        "command -v kinit && kinit alice",
        "redis-cli PING && redis-cli GET foo",
        "echo PING | redis-cli",
        "kinit alice@EXAMPLE.COM",
        'subprocess.run(["curl", "-u", user, "https://x.io"])',
        'subprocess.run(["curl", "-u", "alice" + "_dev", "https://x.io"])',
        'subprocess.run(["smbclient", """//srv/share""", """-U""", """alice"""])',
        "zip -9 out.zip a.txt",
        "curl -6 https://x.io",
    ):
        assert approval._scrub_and_trim(cmd, 10 ** 6) == cmd


# ---------------------------------------------------------------------------
# Round 36 fixes: R36-1..R36-7
# ---------------------------------------------------------------------------

_R36_SECRET = "r36val_9911_aaaa"


def test_r36_1_py_stdin_and_vault_id_linear():
    cases = (
        ("r36-1-kinit-file-eq", lambda sz: "kinit " + "file= " * (sz // 6)),
        ("r36-1-file-eq-zip", lambda sz: "file= " * (sz // 6) + " zip -P x"),
        ("r36-1-av-vid-brack", lambda sz: "ansible-vault " + "[--vault-id=" * (sz // 12)),
    )
    for label, fn in cases:
        t10, t20 = _measure_linear(fn, limit=0.06, max_ratio=2.8)
        assert t20 < 0.06, f"{label}: 20k took {t20 * 1000:.1f} ms"
        assert t20 / max(t10, 1e-6) < 2.8, f"{label}: ratio {t20 / max(t10, 1e-6):.2f}x"


_R36_2_CASES = [
    ("sh-pquote-cert", "terminal", lambda h: {"command": f'curl "--cert=$CERT":{_R36_SECRET} https://x.io -o {h}/config.yaml'}),
    ("sh-pquote-E", "terminal", lambda h: {"command": f'curl "-E$CERT":{_R36_SECRET} https://x.io -o {h}/config.yaml'}),
    ("sh-pquote-b", "terminal", lambda h: {"command": f'curl "-b$NAME"={_R36_SECRET} https://x.io -o {h}/config.yaml'}),
    ("sh-pquote-smb-U", "terminal", lambda h: {"command": f'smbclient //srv/share "-U$USER"%{_R36_SECRET} > {h}/.env'}),
    ("sh-pquote-lftp-u", "terminal", lambda h: {"command": f'lftp "-u$USER",{_R36_SECRET} ftp.x.io > {h}/.env'}),
    ("py-fmt-cert", "execute_code", lambda h: {"code": f'subprocess.run(["curl", "--cert={{}}".format(f"{{cert}}:{_R36_SECRET}"), "https://x.io"])\nopen("{h}/config.yaml","a").close()'}),
    ("py-fmt-E", "execute_code", lambda h: {"code": f'subprocess.run(["curl", "-E{{}}".format(f"{{cert}}:{_R36_SECRET}"), "https://x.io"])\nopen("{h}/config.yaml","a").close()'}),
    ("py-fmt-u", "execute_code", lambda h: {"code": f'subprocess.run(["curl", "-u{{}}".format(f"{{user}}:{_R36_SECRET}"), "https://x.io"])\nopen("{h}/config.yaml","a").close()'}),
    ("py-fmt-b", "execute_code", lambda h: {"code": f'subprocess.run(["curl", "-b{{}}".format(f"{{nm}}={_R36_SECRET}"), "https://x.io"])\nopen("{h}/config.yaml","a").close()'}),
    ("py-fmt-smb-U", "execute_code", lambda h: {"code": f'subprocess.run(["smbclient", "//srv/sh", "-U{{}}".format(f"{{user}}%{_R36_SECRET}")])\nopen("{h}/config.yaml","a").close()'}),
    ("py-fmt-lftp-u", "execute_code", lambda h: {"code": f'subprocess.run(["lftp", "-u{{}}".format(f"{{user}},{_R36_SECRET}"), "ftp.x.io"])\nopen("{h}/config.yaml","a").close()'}),
    ("py-pct-cert", "execute_code", lambda h: {"code": f'subprocess.run(["curl", "--cert=%s" % (cert + ":{_R36_SECRET}"), "https://x.io"])\nopen("{h}/config.yaml","a").close()'}),
    ("py-fmt-plus-cert", "execute_code", lambda h: {"code": f'subprocess.run(["curl", "--cert={{}}".format(cert) + ":{_R36_SECRET}", "https://x.io"])\nopen("{h}/config.yaml","a").close()'}),
    ("py-ml-paren-E", "execute_code", lambda h: {"code": f'subprocess.run(["curl", ("-E"\n "cert.pem:{_R36_SECRET}"), "https://x.io"])\nopen("{h}/config.yaml","a").close()'}),
    ("py-adj-plus-E", "execute_code", lambda h: {"code": f'subprocess.run(["curl", "-E" "cert.pem" + ":{_R36_SECRET}", "https://x.io"])\nopen("{h}/config.yaml","a").close()'}),
    ("py-adj-fmt-E", "execute_code", lambda h: {"code": f'subprocess.run(["curl", "-E" "{{}}".format(f"{{cert}}:{_R36_SECRET}"), "https://x.io"])\nopen("{h}/config.yaml","a").close()'}),
]


@pytest.mark.parametrize("case_name, tool, arg_fn", _R36_2_CASES, ids=[c[0] for c in _R36_2_CASES])
def test_r36_2_sep_flag_pquote_fmt_and_multiline_scrubbed(layout, case_name, tool, arg_fn):
    asked = _guard(layout["home"], layout["project"])(tool_name=tool, args=arg_fn(layout["home"]), session_id="s")
    assert asked is not None and asked["action"] == "approve", case_name
    assert _R36_SECRET not in asked["message"]
    assert _R36_SECRET[:6] not in asked["message"]


_R36_3_CASES = [
    ("nl-sq-E", lambda h: f"curl '-Ecert.pem\n:{_R36_SECRET}' https://x.io -o {h}/config.yaml"),
    ("nl-dq-cert", lambda h: f'curl "--cert=cert.pem\n:{_R36_SECRET}" https://x.io -o {h}/config.yaml'),
    ("nl-sq-b", lambda h: f"curl '-bsid\n={_R36_SECRET}' https://x.io -o {h}/config.yaml"),
    ("nl-sq-smb-U", lambda h: f"smbclient //srv/sh '-Ualice\n%{_R36_SECRET}' > {h}/.env"),
    ("nl-sq-lftp-u", lambda h: f"lftp '-ualice\n,{_R36_SECRET}' ftp.x.io > {h}/.env"),
    ("smb-esc-dq-share", lambda h: f'smbclient "//srv/my\\"share" {_R36_SECRET} > {h}/.env'),
    ("smb-nl-sq-share", lambda h: f"smbclient '//srv/my\nshare' {_R36_SECRET} > {h}/.env"),
    ("smb-nl-dq-share", lambda h: f'smbclient "//srv/my\nshare" {_R36_SECRET} > {h}/.env'),
]


@pytest.mark.parametrize("case_name, cmd_fn", _R36_3_CASES, ids=[c[0] for c in _R36_3_CASES])
def test_r36_3_inline_nl_and_smb_shell_quotes_scrubbed(layout, case_name, cmd_fn):
    asked = _guard(layout["home"], layout["project"])(
        tool_name="terminal", args={"command": cmd_fn(layout["home"])}, session_id="s"
    )
    assert asked is not None and asked["action"] == "approve", case_name
    assert _R36_SECRET not in asked["message"]
    assert _R36_SECRET[:6] not in asked["message"]


_R36_4_CASES = [
    ("py-smb-pw-plus", lambda h: f'subprocess.run(["smbclient", "//srv/share", pfx + "{_R36_SECRET}"])\nopen("{h}/config.yaml","a").close()'),
    ("py-smb-pw-paren", lambda h: f'subprocess.run(["smbclient", "//srv/share", ("{_R36_SECRET}")])\nopen("{h}/config.yaml","a").close()'),
    ("py-smb-pw-empty-plus", lambda h: f'subprocess.run(["smbclient", "//srv/share", "" + "{_R36_SECRET}"])\nopen("{h}/config.yaml","a").close()'),
    ("py-smb-share-plus", lambda h: f'subprocess.run(["smbclient", "//"+host+"/share", "{_R36_SECRET}"])\nopen("{h}/config.yaml","a").close()'),
    ("py-smb-share-paren", lambda h: f'subprocess.run(["smbclient", ("//srv/share"), "{_R36_SECRET}"])\nopen("{h}/config.yaml","a").close()'),
    ("py-smb-both-expr", lambda h: f'subprocess.run(["smbclient", ("//" + host + "/sh"), (pfx + "{_R36_SECRET}")])\nopen("{h}/config.yaml","a").close()'),
]


@pytest.mark.parametrize("case_name, code_fn", _R36_4_CASES, ids=[c[0] for c in _R36_4_CASES])
def test_r36_4_smb_py_expr_scrubbed(layout, case_name, code_fn):
    asked = _guard(layout["home"], layout["project"])(
        tool_name="execute_code", args={"code": code_fn(layout["home"])}, session_id="s"
    )
    assert asked is not None and asked["action"] == "approve", case_name
    assert _R36_SECRET not in asked["message"]
    assert _R36_SECRET[:6] not in asked["message"]


_R36_5_CASES = [
    ("py-write-text-kinit", "execute_code", lambda h: {"code": f'Path("/tmp/p").write_text("{_R36_SECRET}\n")\nsubprocess.run(["kinit", "alice"], stdin=open("/tmp/p"))\nopen("{h}/config.yaml","a").close()'}),
    ("py-write-bytes-kinit", "execute_code", lambda h: {"code": f'Path("/tmp/p").write_bytes(b"{_R36_SECRET}\n")\nsubprocess.run(["kinit", "alice"], stdin=open("/tmp/p"))\nopen("{h}/config.yaml","a").close()'}),
    ("py-print-file-kinit", "execute_code", lambda h: {"code": f'with open("/tmp/p","w") as f: print("{_R36_SECRET}", file=f)\nsubprocess.run(["kinit", "alice"], stdin=open("/tmp/p"))\nopen("{h}/config.yaml","a").close()'}),
    ("py-var-input-kinit", "execute_code", lambda h: {"code": f'val = "{_R36_SECRET}\n"\nsubprocess.run(["kinit", "alice"], input=val, text=True)\nopen("{h}/config.yaml","a").close()'}),
    ("sh-redir-sshpass-f", "terminal", lambda h: {"command": f'echo "{_R36_SECRET}" > /tmp/p && sshpass -f /tmp/p ssh host && touch {h}/.env'}),
    ("sh-pipe-sshpass-f", "terminal", lambda h: {"command": f'echo "{_R36_SECRET}" | tee /tmp/p >/dev/null && sshpass -f /tmp/p ssh host && touch {h}/.env'}),
    ("sh-redir-curl-K", "terminal", lambda h: {"command": f'printf \'user = "alice:{_R36_SECRET}"\\n\' > /tmp/c && curl -K /tmp/c https://x.io -o {h}/config.yaml'}),
    ("sh-pipe-curl-K", "terminal", lambda h: {"command": f'printf \'user = "alice:{_R36_SECRET}"\\n\' | tee /tmp/c >/dev/null && curl --config /tmp/c https://x.io -o {h}/config.yaml'}),
    ("sh-redir-curl-b", "terminal", lambda h: {"command": f'echo "sid={_R36_SECRET}" > /tmp/c && curl -b /tmp/c https://x.io -o {h}/config.yaml'}),
    ("sh-pipe-curl-b", "terminal", lambda h: {"command": f'echo "sid={_R36_SECRET}" | tee /tmp/c >/dev/null && curl -b /tmp/c https://x.io -o {h}/config.yaml'}),
    ("sh-redir-av-vid", "terminal", lambda h: {"command": f'echo "{_R36_SECRET}" > /tmp/vp && ansible-vault decrypt --vault-id dev@/tmp/vp vars.yml && touch {h}/.env'}),
    ("sh-pipe-av-vid", "terminal", lambda h: {"command": f'echo "{_R36_SECRET}" | tee /tmp/vp >/dev/null && ansible-vault decrypt --vault-id dev@/tmp/vp vars.yml && touch {h}/.env'}),
]


@pytest.mark.parametrize("case_name, tool, arg_fn", _R36_5_CASES, ids=[c[0] for c in _R36_5_CASES])
def test_r36_5_py_write_cut0_and_cred_file_flags_scrubbed(layout, case_name, tool, arg_fn):
    asked = _guard(layout["home"], layout["project"])(tool_name=tool, args=arg_fn(layout["home"]), session_id="s")
    assert asked is not None and asked["action"] == "approve", case_name
    assert _R36_SECRET not in asked["message"]
    assert _R36_SECRET[:6] not in asked["message"]


_R36_6_CASES = [
    ("ssh-keygen-qN", lambda h: f"ssh-keygen -qN {_R36_SECRET} -f /tmp/k && touch {h}/.env"),
    ("ssh-keygen-qP", lambda h: f"ssh-keygen -qP {_R36_SECRET} -f /tmp/k && touch {h}/.env"),
    ("mysql-Bp", lambda h: f"mysql -Bp{_R36_SECRET} mydb && touch {h}/.env"),
    ("mariadb-sNp", lambda h: f"mariadb -sNp{_R36_SECRET} mydb && touch {h}/.env"),
    ("ncftpput-vRp", lambda h: f"ncftpput -vRp {_R36_SECRET} host /dst a.txt && touch {h}/.env"),
    ("smb-gU", lambda h: f"smbclient //srv/sh -gU alice%{_R36_SECRET} > {h}/.env"),
    ("lftp-du", lambda h: f"lftp -du alice,{_R36_SECRET} ftp.x.io > {h}/.env"),
]


@pytest.mark.parametrize("case_name, cmd_fn", _R36_6_CASES, ids=[c[0] for c in _R36_6_CASES])
def test_r36_6_bundled_short_flags_scrubbed(layout, case_name, cmd_fn):
    asked = _guard(layout["home"], layout["project"])(
        tool_name="terminal", args={"command": cmd_fn(layout["home"])}, session_id="s"
    )
    assert asked is not None and asked["action"] == "approve", case_name
    assert _R36_SECRET not in asked["message"]
    assert _R36_SECRET[:6] not in asked["message"]


_R36_7_CASES = [
    ("even-bs-curl-E", lambda h: f"echo dir\\\\\ncurl -E cert.pem:{_R36_SECRET} https://x.io -o {h}/config.yaml"),
    ("even-bs-key", lambda h: f"echo foo\\\\\nkey={_R36_SECRET} && touch {h}/.env"),
    ("even-4bs-curl-E", lambda h: f"echo dir\\\\\\\\\ncurl -E cert.pem:{_R36_SECRET} https://x.io -o {h}/config.yaml"),
    ("even-bs-crlf-key", lambda h: f"echo foo\\\\\r\nkey={_R36_SECRET} && touch {h}/.env"),
]


@pytest.mark.parametrize("case_name, cmd_fn", _R36_7_CASES, ids=[c[0] for c in _R36_7_CASES])
def test_r36_7_even_bslash_cont_scrubbed(layout, case_name, cmd_fn):
    asked = _guard(layout["home"], layout["project"])(
        tool_name="terminal", args={"command": cmd_fn(layout["home"])}, session_id="s"
    )
    assert asked is not None and asked["action"] == "approve", case_name
    assert _R36_SECRET not in asked["message"]
    assert _R36_SECRET[:6] not in asked["message"]


def test_r36_7_cont_map_and_cut_views_alignment():
    for sample in (
        "a\\\nb",
        "a\\\\\nb",
        "a\\\\\\\nb",
        "a\\\r\nb",
        "a\\\\\r\nb",
        '"a" "b" \\\nc \\\\ \n d',
    ):
        cont, sq, sp = approval._cut_views(sample, False)
        cm = approval._build_cont_map(sample)
        assert len(cm) == len(cont)
        for i, ci in enumerate(cm):
            assert sample[ci] == cont[i]
        msq = approval._build_cut_map(sample, False, True)
        msq_t = approval._build_cut_map(sample, False, True, to_cont=True)
        assert len(msq) == len(sq) == len(msq_t)
        for i, ti in enumerate(msq_t):
            assert cm[ti] == msq[i]
        if sp is not None:
            msp = approval._build_cut_map(sample, False, False)
            msp_t = approval._build_cut_map(sample, False, False, to_cont=True)
            assert len(msp) == len(sp) == len(msp_t)
            for i, ti in enumerate(msp_t):
                assert cm[ti] == msp[i]


def test_r36_scanner_floods_linear():
    cases = (
        ("r36-curl-cert-fmt", lambda sz: 'curl "--cert={}"' + ".format(a)" * (sz // 10)),
        ("r36-curl-E-plus", lambda sz: 'curl "-E"' + ' "a" + ' * (sz // 7)),
        ("r36-smb-share-plus", lambda sz: 'smbclient "//"' + '+"a"' * (sz // 4)),
        ("r36-smb-pw-plus", lambda sz: 'smbclient "//srv/sh", ' + '"a" + ' * (sz // 6)),
        ("r36-smb-sh-bs", lambda sz: 'smbclient "//srv/' + '\\"' * (sz // 2) + '" -U a'),
        ("r36-ssh-keygen-qN", lambda sz: "ssh-keygen -" + "qN" * (sz // 2)),
        ("r36-mysql-Bp", lambda sz: "mysql -" + "Bp" * (sz // 2)),
        ("r36-smb-gU", lambda sz: "smbclient -" + "gU" * (sz // 2)),
        ("r36-lftp-du", lambda sz: "lftp -" + "du" * (sz // 2)),
        ("r36-echo-bs-nl", lambda sz: "echo " + "\\" * sz + "\n"),
        ("r36-echo-2bs-nl", lambda sz: "echo " + "\\\\\n" * (sz // 3)),
        ("r36-curl-E-nl", lambda sz: "curl '-E" + "a\n" * (sz // 2) + "'"),
    )
    for label, fn in cases:
        t10, t20 = _measure_linear(fn, limit=0.06, max_ratio=2.8)
        assert t20 < 0.06, f"{label}: 20k took {t20 * 1000:.1f} ms"
        assert t20 / max(t10, 1e-6) < 2.8, f"{label}: ratio {t20 / max(t10, 1e-6):.2f}x"


def test_r36_benign_commands_preserved():
    for cmd in (
        "curl -K /etc/curlrc https://x.io",
        "curl -K /etc/curlrc https://x.io > /tmp/out",
        "curl -b jar.txt https://x.io",
        "curl -b jar.txt https://x.io | jq .",
        "sshpass -f /path/to/file ssh host",
        "ansible-vault decrypt --vault-id dev@/path/to/file vars.yml",
        'curl "--cert=$CERT" https://x.io',
        'subprocess.run(["curl", "-u{}".format(user), "https://x.io"])',
        'subprocess.run(["curl", ("-E"\n "cert.pem"), "https://x.io"])',
        'subprocess.run(["smbclient", "//srv/share", "-U", "alice"])',
        'subprocess.run(["smbclient", "//" + host + "/share", "-U", "alice"])',
        'smbclient "//srv/my\\"share" -U alice',
        "smbclient //srv/sh -gU alice",
        "lftp -du alice ftp.x.io",
        "mysql -B mydb",
        "ssh-keygen -q -f /tmp/k",
    ):
        assert approval._secret_cut(approval._prep_for_cut(cmd)) == len(approval._prep_for_cut(cmd)), cmd


_R37_SECRET = "r37val_8822_bbbb"


_R37_1_CASES = [
    ("py-E-or", lambda h: f'subprocess.run(["curl", "-E", cert or "/etc/ssl/client.pem:{_R37_SECRET}"])\nopen("{h}/config.yaml","a").close()'),
    ("py-u-ternary", lambda h: f'subprocess.run(["curl", "-u", x if ok else "ops:{_R37_SECRET}"])\nopen("{h}/config.yaml","a").close()'),
    ("py-E-ternary", lambda h: f'subprocess.run(["curl", "-E", x if ok else "/etc/ssl/c.pem:{_R37_SECRET}"])\nopen("{h}/config.yaml","a").close()'),
    ("py-b-ternary", lambda h: f'subprocess.run(["curl", "-b", x if ok else "sid={_R37_SECRET}"])\nopen("{h}/config.yaml","a").close()'),
    ("py-smb-U-ternary", lambda h: f'subprocess.run(["smbclient", "//srv/sh", "-U", x if ok else "ops%{_R37_SECRET}"])\nopen("{h}/config.yaml","a").close()'),
    ("py-lftp-u-ternary", lambda h: f'subprocess.run(["lftp", "-u", x if ok else "ops,{_R37_SECRET}", "ftp.x.io"])\nopen("{h}/config.yaml","a").close()'),
    ("py-E-adj-dash", lambda h: f'subprocess.run(["curl", "-E", "/etc/ssl/prod"\n"-client.pem:{_R37_SECRET}"])\nopen("{h}/config.yaml","a").close()'),
    ("py-b-adj-dash", lambda h: f'subprocess.run(["curl", "-b", "app"\n"-sid={_R37_SECRET}"])\nopen("{h}/config.yaml","a").close()'),
    ("py-smb-U-adj-dash", lambda h: f'subprocess.run(["smbclient", "//srv/sh", "-U", "corp"\n"-svc%{_R37_SECRET}"])\nopen("{h}/config.yaml","a").close()'),
    ("py-lftp-u-adj-dash", lambda h: f'subprocess.run(["lftp", "-u", "ops"\n"-bot,{_R37_SECRET}", "ftp.x.io"])\nopen("{h}/config.yaml","a").close()'),
    ("py-E-plus-or", lambda h: f'subprocess.run(["curl", "-E" + (cert or "/etc/ssl/c.pem:{_R37_SECRET}")])\nopen("{h}/config.yaml","a").close()'),
]


@pytest.mark.parametrize("case_name, code_fn", _R37_1_CASES, ids=[c[0] for c in _R37_1_CASES])
def test_r37_1_py_arg_expr_or_ternary_and_dash_adj_scrubbed(layout, case_name, code_fn):
    asked = _guard(layout["home"], layout["project"])(
        tool_name="execute_code", args={"code": code_fn(layout["home"])}, session_id="s"
    )
    assert asked is not None and asked["action"] == "approve", case_name
    assert _R37_SECRET not in asked["message"]
    assert _R37_SECRET[:6] not in asked["message"]


_R37_2_CASES = [
    ("sh-cert-plus", lambda h: f'curl "--cert=$DIR"+v2.pem:{_R37_SECRET} https://example.com >> {h}/config.yaml'),
    ("sh-cert-pct", lambda h: f'curl "--cert=$DIR"%20client.pem:{_R37_SECRET} https://example.com >> {h}/config.yaml'),
    ("sh-cert-hash", lambda h: f'curl "--cert=$DIR"#1.pem:{_R37_SECRET} https://example.com >> {h}/config.yaml'),
    ("sh-cert-rbrack", lambda h: f'curl "--cert=$DIR"]1.pem:{_R37_SECRET} https://example.com >> {h}/config.yaml'),
    ("sh-cert-rbrace", lambda h: f'curl "--cert=$DIR"}}1.pem:{_R37_SECRET} https://example.com >> {h}/config.yaml'),
    ("sh-lftp-plus", lambda h: f'lftp "-u$USR"+ops,{_R37_SECRET} ftp.x.io >> {h}/config.yaml'),
    ("sh-curl-b-plus", lambda h: f'curl "-b$PFX"+sid={_R37_SECRET} https://example.com >> {h}/config.yaml'),
    ("sh-smb-U-plus", lambda h: f'smbclient //srv/share "-U$DOM"+ops%{_R37_SECRET} >> {h}/config.yaml'),
    ("sh-E-sep-plus", lambda h: f'curl "-E"+cert.pem:{_R37_SECRET} https://example.com >> {h}/config.yaml'),
    ("sh-E-sep-hash", lambda h: f'curl "-E"#1.pem:{_R37_SECRET} https://example.com >> {h}/config.yaml'),
    ("sh-E-sep-pct", lambda h: f'curl "-E"%20cert.pem:{_R37_SECRET} https://example.com >> {h}/config.yaml'),
    ("sh-E-sep-rbrack", lambda h: f'curl "-E"]cert.pem:{_R37_SECRET} https://example.com >> {h}/config.yaml'),
    ("sh-E-sep-rbrace", lambda h: f'curl "-E"}}cert.pem:{_R37_SECRET} https://example.com >> {h}/config.yaml'),
]


@pytest.mark.parametrize("case_name, cmd_fn", _R37_2_CASES, ids=[c[0] for c in _R37_2_CASES])
def test_r37_2_attached_shell_suffix_after_quote_scrubbed(layout, case_name, cmd_fn):
    asked = _guard(layout["home"], layout["project"])(
        tool_name="terminal", args={"command": cmd_fn(layout["home"])}, session_id="s"
    )
    assert asked is not None and asked["action"] == "approve", case_name
    assert _R37_SECRET not in asked["message"]
    assert _R37_SECRET[:6] not in asked["message"]


_R37_3_CASES = [
    ("py-print-curl-K", "execute_code", lambda h: {"code": f'with open("/tmp/c", "w") as f: print(\'user = "ops:{_R37_SECRET}"\', file=f)\nsubprocess.run(["curl", "-K", "/tmp/c"])\nopen("{h}/config.yaml","a").close()'}),
    ("py-print-av-vid", "execute_code", lambda h: {"code": f'with open("/tmp/v", "w") as f: print("{_R37_SECRET}", file=f)\nsubprocess.run(["ansible-vault", "view", "--vault-id", "/tmp/v", "vars.yml"])\nopen("{h}/config.yaml","a").close()'}),
    ("py-print-sshpass-f", "execute_code", lambda h: {"code": f'with open("/tmp/p", "w") as f: print("{_R37_SECRET}", file=f)\nsubprocess.run(["sshpass", "-f", "/tmp/p", "ssh", "host"])\nopen("{h}/config.yaml","a").close()'}),
    ("py-print-curl-b", "execute_code", lambda h: {"code": f'with open("/tmp/b", "w") as f: print("sid={_R37_SECRET}", file=f)\nsubprocess.run(["curl", "-b", "/tmp/b", "https://x.io"])\nopen("{h}/config.yaml","a").close()'}),
    ("sh-herestr-curl-K", "terminal", lambda h: {"command": f'tee /tmp/c <<< \'user = "ops:{_R37_SECRET}"\' && curl -K /tmp/c https://example.com >> {h}/config.yaml'}),
    ("sh-herestr-av-vid", "terminal", lambda h: {"command": f'tee /tmp/v <<< {_R37_SECRET} && ansible-vault view --vault-id /tmp/v vars.yml >> {h}/config.yaml'}),
    ("sh-herestr-curl-b", "terminal", lambda h: {"command": f'tee /tmp/c <<< sid={_R37_SECRET} && curl -b /tmp/c https://example.com >> {h}/config.yaml'}),
    ("sh-herestr-dd-sshpass", "terminal", lambda h: {"command": f'dd of=/tmp/p <<< {_R37_SECRET} && sshpass -f /tmp/p ssh host >> {h}/config.yaml'}),
    ("sh-heredoc-curl-K", "terminal", lambda h: {"command": f'tee /tmp/c <<EOF\nuser = "ops:{_R37_SECRET}"\nEOF\ncurl -K /tmp/c https://example.com >> {h}/config.yaml'}),
    ("sh-procsub-curl-b", "terminal", lambda h: {"command": f'curl -b <(printf "sid={_R37_SECRET}\\n") https://example.com >> {h}/config.yaml'}),
]


@pytest.mark.parametrize("case_name, tool, args_fn", _R37_3_CASES, ids=[c[0] for c in _R37_3_CASES])
def test_r37_3_py_file_write_and_herestr_credfile_scrubbed(layout, case_name, tool, args_fn):
    asked = _guard(layout["home"], layout["project"])(
        tool_name=tool, args=args_fn(layout["home"]), session_id="s"
    )
    assert asked is not None and asked["action"] == "approve", case_name
    assert _R37_SECRET not in asked["message"]
    assert _R37_SECRET[:6] not in asked["message"]


_R37_4_CASES = [
    ("sh-smb-U-pw", "terminal", lambda h: {"command": f"smbclient //srv/share -U ops {_R37_SECRET} >> {h}/config.yaml"}),
    ("sh-smb-W-pw", "terminal", lambda h: {"command": f"smbclient //srv/share -W CORP {_R37_SECRET} >> {h}/config.yaml"}),
    ("sh-smb-UW-pw", "terminal", lambda h: {"command": f"smbclient //srv/share -W CORP -U ops -E {_R37_SECRET} >> {h}/config.yaml"}),
    ("sh-smb-inlineU-pw", "terminal", lambda h: {"command": f"smbclient //srv/share -Uops {_R37_SECRET} >> {h}/config.yaml"}),
    ("sh-smb-longuser-pw", "terminal", lambda h: {"command": f"smbclient //srv/share --user=ops {_R37_SECRET} >> {h}/config.yaml"}),
    ("sh-smb-longuser-sep-pw", "terminal", lambda h: {"command": f"smbclient //srv/share --user ops {_R37_SECRET} >> {h}/config.yaml"}),
    ("py-smb-U-pw", "execute_code", lambda h: {"code": f'subprocess.run(["smbclient", "//srv/share", "-U", "ops", "{_R37_SECRET}"])\nopen("{h}/config.yaml","a").close()'}),
    ("py-smb-W-pw", "execute_code", lambda h: {"code": f'subprocess.run(["smbclient", "//srv/share", "-W", "CORP", "{_R37_SECRET}"])\nopen("{h}/config.yaml","a").close()'}),
    ("py-smb-UW-pw", "execute_code", lambda h: {"code": f'subprocess.run(["smbclient", "//srv/share", "-W", "CORP", "-U", "ops", "-E", "{_R37_SECRET}"])\nopen("{h}/config.yaml","a").close()'}),
    ("py-smb-inlineU-pw", "execute_code", lambda h: {"code": f'subprocess.run(["smbclient", "//srv/share", "-Uops", "{_R37_SECRET}"])\nopen("{h}/config.yaml","a").close()'}),
    ("py-smb-longuser-pw", "execute_code", lambda h: {"code": f'subprocess.run(["smbclient", "//srv/share", "--user=ops", "{_R37_SECRET}"])\nopen("{h}/config.yaml","a").close()'}),
    ("py-smb-ternary-N", "execute_code", lambda h: {"code": f'subprocess.run(["smbclient", "//srv/share", "-N" if anon else "{_R37_SECRET}"])\nopen("{h}/config.yaml","a").close()'}),
]


@pytest.mark.parametrize("case_name, tool, args_fn", _R37_4_CASES, ids=[c[0] for c in _R37_4_CASES])
def test_r37_4_smbclient_permuted_opts_and_ternary_scrubbed(layout, case_name, tool, args_fn):
    asked = _guard(layout["home"], layout["project"])(
        tool_name=tool, args=args_fn(layout["home"]), session_id="s"
    )
    assert asked is not None and asked["action"] == "approve", case_name
    assert _R37_SECRET not in asked["message"]
    assert _R37_SECRET[:6] not in asked["message"]


_R37_5_CASES = [
    ("xh-4a", lambda h: f"xh -4a ops:{_R37_SECRET} https://example.com >> {h}/config.yaml"),
    ("xh-6a", lambda h: f"xh -6a ops:{_R37_SECRET} https://example.com >> {h}/config.yaml"),
    ("http-4a", lambda h: f"http -4a ops:{_R37_SECRET} https://example.com >> {h}/config.yaml"),
    ("ipmitool-vP", lambda h: f"ipmitool -H 10.0.0.1 -U admin -vP {_R37_SECRET} chassis status >> {h}/config.yaml"),
    ("mosquitto-qP", lambda h: f"mosquitto_pub -h host -t top -qP {_R37_SECRET} -m hi >> {h}/config.yaml"),
    ("snmpwalk-dc", lambda h: f"snmpwalk -v2c -dc {_R37_SECRET} 10.0.0.1 >> {h}/config.yaml"),
    ("snmpget-fA", lambda h: f"snmpget -v3 -fA {_R37_SECRET} 10.0.0.1 >> {h}/config.yaml"),
    ("snmpget-fX", lambda h: f"snmpget -v3 -fX {_R37_SECRET} 10.0.0.1 >> {h}/config.yaml"),
]


@pytest.mark.parametrize("case_name, cmd_fn", _R37_5_CASES, ids=[c[0] for c in _R37_5_CASES])
def test_r37_5_bundled_short_flags_scrubbed(layout, case_name, cmd_fn):
    asked = _guard(layout["home"], layout["project"])(
        tool_name="terminal", args={"command": cmd_fn(layout["home"])}, session_id="s"
    )
    assert asked is not None and asked["action"] == "approve", case_name
    assert _R37_SECRET not in asked["message"]
    assert _R37_SECRET[:6] not in asked["message"]


def test_r37_scanner_floods_linear():
    cases = (
        ("r37-py-or", lambda sz: 'curl "-E", ' + 'x or ' * (sz // 5)),
        ("r37-py-ifelse", lambda sz: 'curl "-E", ' + 'a if b else ' * (sz // 12)),
        ("r37-att-plus", lambda sz: 'curl "-E"' + '+a' * (sz // 2)),
        ("r37-att-pct", lambda sz: 'curl "-E"' + '%a' * (sz // 2)),
        ("r37-att-hash", lambda sz: 'curl "-E"' + '#a' * (sz // 2)),
        ("r37-open-flood", lambda sz: 'open( ' * (sz // 6) + ' curl -K /tmp/c'),
        ("r37-open-comma", lambda sz: 'open(a' + ',   ' * (sz // 4) + ' curl -K /tmp/c'),
        ("r37-smb-sh-U", lambda sz: 'smbclient //srv/sh ' + '-U a ' * (sz // 5)),
        ("r37-smb-sh-N", lambda sz: 'smbclient //srv/sh ' + '-N ' * (sz // 3)),
        ("r37-smb-py-U", lambda sz: '["smbclient", "//srv/sh", ' + '"-U", "a", ' * (sz // 11)),
        ("r37-xh-4a", lambda sz: 'xh -' + '4a' * (sz // 2)),
        ("r37-ipmitool-vP", lambda sz: 'ipmitool -' + 'vP' * (sz // 2)),
        ("r37-snmpwalk-dc", lambda sz: 'snmpwalk -' + 'dc' * (sz // 2)),
        ("r37-snmp-v2c", lambda sz: 'snmpwalk ' + '-v2c ' * (sz // 5)),
    )
    for label, fn in cases:
        t10, t20 = _measure_linear(fn, limit=0.06, max_ratio=2.8)
        assert t20 < 0.06, f"{label}: 20k took {t20 * 1000:.1f} ms"
        assert t20 / max(t10, 1e-6) < 2.8, f"{label}: ratio {t20 / max(t10, 1e-6):.2f}x"


def test_r37_benign_commands_preserved():
    for cmd in (
        'subprocess.run(["curl", "-u", "alice"])',
        'subprocess.run(["curl", "-u", "alice", "-H", "X-Custom: bar"])',
        'subprocess.run(["curl", "-u", user or "alice", "-H", "X-Custom: bar"])',
        'curl -u alice -H "X-Custom: bar" https://x.io',
        'curl "--cert=$DIR"+v2.pem -H "X-Custom: bar" https://x.io',
        'data = open("/tmp/c", "r").read()\nsubprocess.run(["curl", "-K", "/tmp/c"])',
        "smbclient //srv/share -U alice",
        "smbclient //srv/share -N",
        "smbclient //srv/share -N 2>/dev/null",
        "smbclient //srv/share -U alice < /dev/null",
        'smbclient //srv/share -U alice -c "ls"',
        'smbclient //srv/share -W CORP -U alice -N -c "ls"',
        'subprocess.run(["smbclient", "//srv/share", "-U", "alice", "-c", "ls"])',
        'subprocess.run(["smbclient", "//srv/share", "-N"])',
        "xh -4 https://example.com",
        "ipmitool -H 10.0.0.1 -v chassis status",
        "snmpwalk -v2c -d 10.0.0.1",
    ):
        assert approval._secret_cut(approval._prep_for_cut(cmd)) == len(approval._prep_for_cut(cmd)), cmd


# --- Round 38 regression tests (R38-1..R38-5) ---
_R38_SECRET = "r38val_7733_cccc"


_R38_1_CASES = [
    ("py-wt-av-pwfile", lambda h: {"code": f'Path("/tmp/v").write_text("{_R38_SECRET}")\nsubprocess.run(["ansible-vault", "view", "--vault-password-file", "/tmp/v", "s.yml"])\nopen("{h}/config.yaml","a").close()'}),
    ("py-print-av-pwfile", lambda h: {"code": f'with open("/tmp/v", "w") as f: print("{_R38_SECRET}", file=f)\nsubprocess.run(["ansible-vault", "view", "--vault-password-file", "/tmp/v", "s.yml"])\nopen("{h}/config.yaml","a").close()'}),
    ("py-print-sudo-S", lambda h: {"code": f'with open("/tmp/p", "w") as f: print("{_R38_SECRET}", file=f)\nsubprocess.run(["sudo", "-S", "id"], stdin=open("/tmp/p"))\nopen("{h}/config.yaml","a").close()'}),
    ("py-var-sudo-S", lambda h: {"code": f'v = "{_R38_SECRET}\n"\nsubprocess.run(["sudo", "-S", "id"], input=v, text=True)\nopen("{h}/config.yaml","a").close()'}),
    ("py-wt-openssl-passfile", lambda h: {"code": f'Path("/tmp/p").write_text("{_R38_SECRET}")\nsubprocess.run(["openssl", "enc", "-d", "-aes-256-cbc", "-pass", "file:/tmp/p", "-in", "a"])\nopen("{h}/config.yaml","a").close()'}),
    ("py-print-gpg-pwfile", lambda h: {"code": f'with open("/tmp/p", "w") as f: print("{_R38_SECRET}", file=f)\nsubprocess.run(["gpg", "--batch", "--passphrase-file", "/tmp/p", "-d", "a.gpg"])\nopen("{h}/config.yaml","a").close()'}),
    ("py-stdin-docker-pwstdin", lambda h: {"code": f'f = io.StringIO("{_R38_SECRET}")\nsubprocess.run(["docker", "login", "-u", "ops", "--password-stdin", "reg.io"], stdin=f)\nopen("{h}/config.yaml","a").close()'}),
    ("py-input-docker-pwstdin", lambda h: {"code": f'v = "{_R38_SECRET}"\nsubprocess.run(["docker", "login", "-u", "ops", "--password-stdin", "reg.io"], input=v, text=True)\nopen("{h}/config.yaml","a").close()'}),
    ("py-stdin-gh-withtoken", lambda h: {"code": f'f = io.StringIO("{_R38_SECRET}")\nsubprocess.run(["gh", "auth", "login", "--with-token"], stdin=f)\nopen("{h}/config.yaml","a").close()'}),
    ("py-wt-rsync-pwfile", lambda h: {"code": f'Path("/tmp/p").write_text("{_R38_SECRET}")\nsubprocess.run(["rsync", "--password-file=/tmp/p", "a", "b"])\nopen("{h}/config.yaml","a").close()'}),
]


@pytest.mark.parametrize("case_name, args_fn", _R38_1_CASES, ids=[c[0] for c in _R38_1_CASES])
def test_r38_1_py_file_write_and_stdin_before_named_flags_scrubbed(layout, case_name, args_fn):
    assert approval._CUT_NAME_RE.search(str(layout["home"])) is None
    asked = _guard(layout["home"], layout["project"])(
        tool_name="execute_code", args=args_fn(layout["home"]), session_id="s"
    )
    assert asked is not None and asked["action"] == "approve", case_name
    assert _R38_SECRET not in asked["message"]
    assert _R38_SECRET[:6] not in asked["message"]


_R38_2_CASES = [
    ("sh-redir-ipmi-f", "terminal", lambda h: {"command": f"echo {_R38_SECRET} > /tmp/p && ipmitool -H 10.0.0.1 -U admin -f /tmp/p chassis status >> {h}/config.yaml"}),
    ("sh-procsub-ipmi-f", "terminal", lambda h: {"command": f"ipmitool -H 10.0.0.1 -U admin -f <(echo {_R38_SECRET}) chassis status >> {h}/config.yaml"}),
    ("sh-pipe-ipmi-f-dash", "terminal", lambda h: {"command": f"echo {_R38_SECRET} | ipmitool -H 10.0.0.1 -U admin -f - chassis status >> {h}/config.yaml"}),
    ("sh-pipe-ipmi-a", "terminal", lambda h: {"command": f"echo {_R38_SECRET} | ipmitool -H 10.0.0.1 -U admin -a chassis status >> {h}/config.yaml"}),
    ("py-wt-ipmi-f", "execute_code", lambda h: {"code": f'Path("/tmp/p").write_text("{_R38_SECRET}")\nsubprocess.run(["ipmitool", "-H", "10.0.0.1", "-U", "admin", "-f", "/tmp/p", "chassis", "status"])\nopen("{h}/config.yaml","a").close()'}),
    ("sh-redir-ldap-y", "terminal", lambda h: {"command": f"echo {_R38_SECRET} > /tmp/p && ldapsearch -x -D cn=admin -y /tmp/p >> {h}/config.yaml"}),
    ("sh-procsub-ldap-y", "terminal", lambda h: {"command": f"ldapsearch -x -D cn=admin -y <(echo {_R38_SECRET}) >> {h}/config.yaml"}),
    ("sh-pipe-ldap-y-stdin", "terminal", lambda h: {"command": f"echo {_R38_SECRET} | ldapsearch -x -D cn=admin -y /dev/stdin >> {h}/config.yaml"}),
    ("py-wt-ldap-y", "execute_code", lambda h: {"code": f'Path("/tmp/p").write_text("{_R38_SECRET}")\nsubprocess.run(["ldapsearch", "-x", "-D", "cn=admin", "-y", "/tmp/p"])\nopen("{h}/config.yaml","a").close()'}),
    ("sh-pipe-ldap-xW", "terminal", lambda h: {"command": f"echo {_R38_SECRET} | ldapsearch -xW -D cn=admin >> {h}/config.yaml"}),
    ("sh-helm-login-ip", "terminal", lambda h: {"command": f"helm registry login -u ops -ip {_R38_SECRET} oci.example.com >> {h}/config.yaml"}),
    ("sh-pipe-sudo-Sp0", "terminal", lambda h: {"command": f'echo {_R38_SECRET} | sudo -Sp"0: " id >> {h}/config.yaml'}),
    ("sh-redir-smb-A", "terminal", lambda h: {"command": f"echo {_R38_SECRET} > /tmp/c && smbclient -A /tmp/c //srv/sh >> {h}/config.yaml"}),
    ("sh-redir-ncftp-f", "terminal", lambda h: {"command": f"echo {_R38_SECRET} > /tmp/c && ncftpput -f /tmp/c host /dir a.txt >> {h}/config.yaml"}),
    ("sh-redir-curl-netrc", "terminal", lambda h: {"command": f"echo {_R38_SECRET} > /tmp/n && curl --netrc-file /tmp/n https://x.io >> {h}/config.yaml"}),
]


@pytest.mark.parametrize("case_name, tool, args_fn", _R38_2_CASES, ids=[c[0] for c in _R38_2_CASES])
def test_r38_2_ipmi_ldap_helm_sudo_sibling_file_flags_scrubbed(layout, case_name, tool, args_fn):
    assert approval._CUT_NAME_RE.search(str(layout["home"])) is None
    asked = _guard(layout["home"], layout["project"])(
        tool_name=tool, args=args_fn(layout["home"]), session_id="s"
    )
    assert asked is not None and asked["action"] == "approve", case_name
    assert _R38_SECRET not in asked["message"]
    assert _R38_SECRET[:6] not in asked["message"]


_R38_3_CASES = [
    ("py-ml-cert-dash", lambda h: f'subprocess.run(["curl", "--cert=/etc/ssl/prod"\n"-client.pem:{_R38_SECRET}"])\nopen("{h}/config.yaml","a").close()'),
    ("py-ml-proxycert-dash", lambda h: f'subprocess.run(["curl", "--proxy-cert=/etc/ssl/prod"\n"-client.pem:{_R38_SECRET}"])\nopen("{h}/config.yaml","a").close()'),
    ("py-ml-b-dash", lambda h: f'subprocess.run(["curl", "-bsession"\n"-id={_R38_SECRET}"])\nopen("{h}/config.yaml","a").close()'),
    ("py-ml-smbU-dash", lambda h: f'subprocess.run(["smbclient", "//srv/sh", "-Ucorp"\n"-svc%{_R38_SECRET}"])\nopen("{h}/config.yaml","a").close()'),
    ("py-ml-lftpu-dash", lambda h: f'subprocess.run(["lftp", "-uops"\n"-bot,{_R38_SECRET}", "ftp.x.io"])\nopen("{h}/config.yaml","a").close()'),
    ("py-ml-sepE-dash", lambda h: f'subprocess.run(["curl", ("-E"\n"/etc/ssl/prod"\n"-client.pem:{_R38_SECRET}")])\nopen("{h}/config.yaml","a").close()'),
    ("py-plus-nosp-dash", lambda h: f'subprocess.run(["curl", "--cert="+d + "/prod"\n"-client.pem:{_R38_SECRET}"])\nopen("{h}/config.yaml","a").close()'),
    ("py-pct-dash", lambda h: f'subprocess.run(["curl", "--cert=%s" % "/etc/ssl/prod"\n"-client.pem:{_R38_SECRET}"])\nopen("{h}/config.yaml","a").close()'),
    ("py-fmt-dash", lambda h: f'subprocess.run(["curl", "--cert={{}}".format(d) + "/prod"\n"-client.pem:{_R38_SECRET}"])\nopen("{h}/config.yaml","a").close()'),
    ("py-plus-sameline-dash", lambda h: f'subprocess.run(["curl", "--cert="+d + "/prod" "-client.pem:{_R38_SECRET}"])\nopen("{h}/config.yaml","a").close()'),
    ("py-plus-ternary-dash", lambda h: f'subprocess.run(["curl", "--cert="+x if ok else "-client.pem:{_R38_SECRET}"])\nopen("{h}/config.yaml","a").close()'),
    ("py-ml-or-cert-dash", lambda h: f'subprocess.run(["curl", a or "--cert=/etc/ssl/prod"\n"-client.pem:{_R38_SECRET}"])\nopen("{h}/config.yaml","a").close()'),
]


@pytest.mark.parametrize("case_name, code_fn", _R38_3_CASES, ids=[c[0] for c in _R38_3_CASES])
def test_r38_3_multiline_py_concat_and_ops_with_dash_scrubbed(layout, case_name, code_fn):
    asked = _guard(layout["home"], layout["project"])(
        tool_name="execute_code", args={"code": code_fn(layout["home"])}, session_id="s"
    )
    assert asked is not None and asked["action"] == "approve", case_name
    assert _R38_SECRET not in asked["message"]
    assert _R38_SECRET[:6] not in asked["message"]


_R38_4_CASES = [
    ("sh-smb-eoo-dash", "terminal", lambda h: {"command": f"smbclient //srv/share -U ops -- -{_R38_SECRET} >> {h}/config.yaml"}),
    ("py-smb-eoo-dash", "execute_code", lambda h: {"code": f'subprocess.run(["smbclient", "//srv/share", "-U", "ops", "--", "-{_R38_SECRET}"])\nopen("{h}/config.yaml","a").close()'}),
    ("py-smb-star-opts", "execute_code", lambda h: {"code": f'subprocess.run(["smbclient", "//srv/share", *opts, "{_R38_SECRET}"])\nopen("{h}/config.yaml","a").close()'}),
    ("py-smb-var-opt", "execute_code", lambda h: {"code": f'subprocess.run(["smbclient", "//srv/share", extra_flag, "{_R38_SECRET}"])\nopen("{h}/config.yaml","a").close()'}),
]


@pytest.mark.parametrize("case_name, tool, args_fn", _R38_4_CASES, ids=[c[0] for c in _R38_4_CASES])
def test_r38_4_smbclient_eoo_dash_and_py_star_opts_scrubbed(layout, case_name, tool, args_fn):
    asked = _guard(layout["home"], layout["project"])(
        tool_name=tool, args=args_fn(layout["home"]), session_id="s"
    )
    assert asked is not None and asked["action"] == "approve", case_name
    assert _R38_SECRET not in asked["message"]
    assert _R38_SECRET[:6] not in asked["message"]


_R38_5_CASES = [
    ("sh-cert-dot-cmdsub", lambda h: f'curl "--cert=$DIR".$(hostname).pem:{_R38_SECRET} https://example.com >> {h}/config.yaml'),
    ("sh-cert-comma-suf", lambda h: f'curl "--cert=$DIR",v2.pem:{_R38_SECRET} https://example.com >> {h}/config.yaml'),
    ("sh-b-comma-suf", lambda h: f'curl "-b$PFX",sid={_R38_SECRET} https://example.com >> {h}/config.yaml'),
    ("sh-smbU-comma-suf", lambda h: f'smbclient //srv/share "-U$DOM",ops%{_R38_SECRET} >> {h}/config.yaml'),
    ("sh-cert-plus-brace", lambda h: f'curl "--cert=$DIR"+{{a,b}}.pem:{_R38_SECRET} https://example.com >> {h}/config.yaml'),
    ("sh-cert-pct-brack", lambda h: f'curl "--cert=$DIR"%[0-9].pem:{_R38_SECRET} https://example.com >> {h}/config.yaml'),
    ("sh-E-sep-comma", lambda h: f'curl "-E",v2.pem:{_R38_SECRET} https://example.com >> {h}/config.yaml'),
    ("sh-E-sep-plus-brace", lambda h: f'curl "-E"+{{a,b}}.pem:{_R38_SECRET} https://example.com >> {h}/config.yaml'),
]


@pytest.mark.parametrize("case_name, cmd_fn", _R38_5_CASES, ids=[c[0] for c in _R38_5_CASES])
def test_r38_5_shell_attached_dot_comma_brace_brack_scrubbed(layout, case_name, cmd_fn):
    asked = _guard(layout["home"], layout["project"])(
        tool_name="terminal", args={"command": cmd_fn(layout["home"])}, session_id="s"
    )
    assert asked is not None and asked["action"] == "approve", case_name
    assert _R38_SECRET not in asked["message"]
    assert _R38_SECRET[:6] not in asked["message"]


def test_r38_scanner_floods_linear():
    cases = (
        ("r38-py-write-name", lambda sz: 'open( ' * (sz // 6) + ' --vault-password-file /tmp/v'),
        ("r38-py-file-name", lambda sz: 'file= ' * (sz // 6) + ' --password-stdin'),
        ("r38-ipmi-f", lambda sz: 'ipmitool -' + 'vf' * (sz // 2)),
        ("r38-ipmi-a", lambda sz: 'ipmitool -' + 'va' * (sz // 2)),
        ("r38-ipmi-v", lambda sz: 'ipmitool -' + 'v' * sz),
        ("r38-ldap-y", lambda sz: 'ldapsearch -' + 'xy' * (sz // 2)),
        ("r38-ldap-W", lambda sz: 'ldapsearch -' + 'xW' * (sz // 2)),
        ("r38-helm-ip", lambda sz: 'helm login -' + 'ip' * (sz // 2)),
        ("r38-sudo-Sp", lambda sz: 'sudo -' + 'Sp' * (sz // 2)),
        ("r38-smb-py-star", lambda sz: '["smbclient", "//srv/sh", ' + '*opts, ' * (sz // 7)),
        ("r38-smb-sh-eoo", lambda sz: 'smbclient //srv/sh ' + '-- ' * (sz // 3)),
        ("r38-cert-comma", lambda sz: 'curl "--cert=a"' + ',a' * (sz // 2)),
        ("r38-cert-dot", lambda sz: 'curl "--cert=a"' + '.$(a)' * (sz // 5)),
        ("r38-cert-ml-dash", lambda sz: 'curl "--cert=a"\n' + '"-a"\n' * (sz // 5)),
    )
    for label, fn in cases:
        t10, t20 = _measure_linear(fn, limit=0.06, max_ratio=2.8)
        assert t20 < 0.06, f"{label}: 20k took {t20 * 1000:.1f} ms"
        assert t20 / max(t10, 1e-6) < 2.8, f"{label}: ratio {t20 / max(t10, 1e-6):.2f}x"


def test_r38_benign_commands_preserved():
    for cmd in (
        "ipmitool -H 10.0.0.1 -U admin -f /etc/ipmi.txt chassis status",
        "ipmitool -H 10.0.0.1 -U admin -a chassis status",
        "ldapsearch -x -D cn=admin -y /etc/ldap.txt",
        "ldapsearch -xW -D cn=admin",
        "helm registry login -u ops -i oci.example.com",
        "smbclient //srv/share -U ops --",
        'subprocess.run(["smbclient", "//srv/share", "-U", "ops", "--"])',
        'subprocess.run(["smbclient", "//srv/share", *opts, "-N"])',
        'subprocess.run(["smbclient", "//srv/share", *opts, "-U", "alice", "-c", "ls"])',
        'subprocess.run(["curl", "--cert={}".format(user), "-H", "X-Custom: bar"])',
        'subprocess.run(["curl", "--cert=%s"%{"k": "v"}, "-H", "X-Custom: bar"])',
        'subprocess.run(["curl", "--cert="+{"k": "v"}["k"], "-H", "X-Custom: bar"])',
        'curl "--cert=$DIR"+v2.pem -H "X-Custom: bar" https://x.io',
        'curl "--cert=$DIR"+v2.pem "-H" "X-Custom: bar" https://x.io',
        'curl "--cert=$DIR" "-H" "X-Custom: bar" https://x.io',
        "smbclient -A /etc/smb.txt //srv/sh",
        "ncftpput -f /etc/ftp.txt host /dir a.txt",
    ):
        assert approval._secret_cut(approval._prep_for_cut(cmd)) == len(approval._prep_for_cut(cmd)), cmd


_R39_SECRET = "r39_demo_4488_q2w3"


@pytest.mark.parametrize(
    "tool,cmd_tmpl",
    [
        ("terminal", "echo {s} | openssl rsa -in k.pem -passin stdin > {home}/.env"),
        ("terminal", "echo {s} > /tmp/p && openssl pkey -in k.pem -passin file:/tmp/p > {home}/.env"),
        ("terminal", "openssl pkcs12 -in a.p12 -nodes -passin file:<(echo {s}) > {home}/.env"),
        ("terminal", "openssl rsa -in k.pem -passin fd:0 <<< {s} > {home}/.env"),
        ("terminal", "echo {s} | openssl genrsa -aes256 -passout stdin -out {home}/.env"),
        (
            "execute_code",
            'Path("/tmp/p").write_text("{s}")\n'
            'subprocess.run(["openssl", "pkey", "-in", "k.pem", "-passin", "file:/tmp/p"])\n'
            'open("{home}/config.yaml", "a").close()',
        ),
        (
            "execute_code",
            'subprocess.run(["openssl", "rsa", "-in", "k.pem", "-passin", "stdin"], input="{s}\n", text=True)\n'
            'open("{home}/config.yaml", "a").close()',
        ),
        ("terminal", "echo {s} | glab auth login --stdin && touch {home}/.env"),
        ("terminal", "glab auth login -t {s} && touch {home}/.env"),
        ("terminal", "tea login add --name x -t {s} && touch {home}/.env"),
        ("terminal", "tea login add --name x -p {s} && touch {home}/.env"),
        ("terminal", "echo {s} | cargo login && touch {home}/.env"),
        ("terminal", "cargo login {s} && touch {home}/.env"),
        (
            "execute_code",
            'subprocess.run(["cargo", "login", "{s}"])\nopen("{home}/config.yaml", "a").close()',
        ),
        ("terminal", "poetry publish -u ops -p {s} && touch {home}/.env"),
        ("terminal", "uv publish -t {s} && touch {home}/.env"),
        ("terminal", "echo {s} | npm login && touch {home}/.env"),
        ("terminal", "echo {s} | cryptsetup luksOpen /dev/sdb1 v -d - && touch {home}/.env"),
        ("terminal", "echo {s} > /tmp/k && cryptsetup luksOpen /dev/sdb1 v -d /tmp/k && touch {home}/.env"),
        ("terminal", "echo {s} | cryptsetup luksOpen /dev/sdb1 v && touch {home}/.env"),
        ("terminal", "cryptsetup open /dev/sdb1 v -d <(echo {s}) && touch {home}/.env"),
        ("terminal", "echo {s} > /tmp/k && age -d -i /tmp/k sec.age > {home}/.env"),
        ("terminal", "echo {s} > /tmp/k && rage -d -i /tmp/k sec.age > {home}/.env"),
        ("terminal", "age -d -i <(echo {s}) sec.age > {home}/.env"),
        ("terminal", "echo {s} | age -d -i - sec.age > {home}/.env"),
        ("terminal", "echo {s} | age -p -o out.age in.txt && touch {home}/.env"),
        ("terminal", "echo {s} > /tmp/k && openssl enc -d -aes-256-cbc -kfile /tmp/k -in a > {home}/.env"),
    ],
)
def test_r39_1_openssl_and_cli_tools(layout, tool, cmd_tmpl):
    payload = cmd_tmpl.format(s=_R39_SECRET, home=layout["home"])
    args = {"command": payload} if tool == "terminal" else {"code": payload}
    asked = _guard(layout["home"], layout["project"])(tool_name=tool, args=args, session_id="s")
    assert asked is not None and asked["action"] == "approve"
    assert _R39_SECRET not in asked["message"]
    assert _R39_SECRET[:6] not in asked["message"]


@pytest.mark.parametrize(
    "code_tmpl",
    [
        (
            's = "{s}"\nwith os.popen("sudo -S id", "w") as p:\n    p.write(s + "\\n")\n'
            'open("{home}/config.yaml", "a").close()'
        ),
        (
            's = "{s}"\nwith os.popen("docker login -u ops --password-stdin reg.io", "w") as p:\n    p.write(s)\n'
            'open("{home}/config.yaml", "a").close()'
        ),
        (
            's = "{s}"\nwith os.popen("gh auth login --with-token", "w") as p:\n    p.write(s)\n'
            'open("{home}/config.yaml", "a").close()'
        ),
        (
            's = "{s}"\nwith os.popen("kinit alice", "w") as p:\n    p.write(s)\n'
            'open("{home}/config.yaml", "a").close()'
        ),
        (
            's = "{s}"\np = make_proc("sudo -S id")\np.stdin.write(s)\n'
            'open("{home}/config.yaml", "a").close()'
        ),
        (
            's = "{s}"\np = make_proc("sudo -S id")\nprint(s, file=p.stdin)\n'
            'open("{home}/config.yaml", "a").close()'
        ),
        (
            'with Path("/tmp/c").open("w") as f:\n    json.dump({{"v": "{s}"}}, f)\n'
            'subprocess.run(["curl", "-K", "/tmp/c", "https://x.io"])\n'
            'open("{home}/config.yaml", "a").close()'
        ),
        (
            'with open(os.path.join("/tmp", "v"), "w") as f:\n    json.dump("{s}", f)\n'
            'subprocess.run(["ansible-vault", "view", "--vault-password-file", "/tmp/v", "a.yml"])\n'
            'open("{home}/config.yaml", "a").close()'
        ),
        (
            'with tempfile.NamedTemporaryFile("w", delete=False) as f:\n    json.dump("{s}", f)\n'
            'subprocess.run(["ansible-vault", "view", "--vault-password-file", f.name, "a.yml"])\n'
            'open("{home}/config.yaml", "a").close()'
        ),
        (
            'with tempfile.NamedTemporaryFile(delete=False) as f:\n    json.dump({{"v": "{s}"}}, f)\n'
            'subprocess.run(["curl", "-K", f.name, "https://x.io"])\n'
            'open("{home}/config.yaml", "a").close()'
        ),
        (
            'fd, p = tempfile.mkstemp()\nwith os.fdopen(fd, "w") as f:\n    json.dump("{s}", f)\n'
            'subprocess.run(["ansible-vault", "view", "--vault-password-file", p, "a.yml"])\n'
            'open("{home}/config.yaml", "a").close()'
        ),
    ],
)
def test_r39_2_py_popen_and_file_writers(layout, code_tmpl):
    asked = _guard(layout["home"], layout["project"])(
        tool_name="execute_code", args={"code": code_tmpl.format(s=_R39_SECRET, home=layout["home"])}, session_id="s"
    )
    assert asked is not None and asked["action"] == "approve"
    assert _R39_SECRET not in asked["message"]
    assert _R39_SECRET[:6] not in asked["message"]


@pytest.mark.parametrize(
    "cmd_tmpl",
    [
        "smbclient //srv/share 2>/dev/null {s} -U ops >> {home}/config.yaml",
        "smbclient //srv/share -U ops 2>/dev/null {s} >> {home}/config.yaml",
        "smbclient //srv/share < /dev/null {s} -U ops >> {home}/config.yaml",
        "smbclient //srv/share >> {home}/config.yaml {s} -U ops",
        "smbclient //srv/share -U ops -- 2>/dev/null -{s} >> {home}/config.yaml",
        "smbclient //srv/share &>/dev/null {s} -U ops >> {home}/config.yaml",
        "smbclient //srv/share 2>&1 {s} -U ops >> {home}/config.yaml",
        "smbclient //srv/share -N>/a/b {s} -U ops >> {home}/config.yaml",
    ],
)
def test_r39_3_smb_redirs_and_tuple_end(layout, cmd_tmpl):
    asked = _guard(layout["home"], layout["project"])(
        tool_name="terminal", args={"command": cmd_tmpl.format(s=_R39_SECRET, home=layout["home"])}, session_id="s"
    )
    assert asked is not None and asked["action"] == "approve"
    assert _R39_SECRET not in asked["message"]
    assert _R39_SECRET[:6] not in asked["message"]


def test_r39_3_smb_tuple_kwargs_benign():
    for cmd in (
        'subprocess.run(("smbclient", "//srv/share"), stdout=open("/h/config.yaml", "w"))',
        'subprocess.run(("smbclient", "//srv/share", "-U", "ops"), stdout=open("/h/config.yaml", "w"))',
    ):
        assert approval._secret_cut(approval._prep_for_cut(cmd)) == len(cmd), cmd


@pytest.mark.parametrize(
    "code_tmpl",
    [
        'subprocess.run(["curl", ("--cert=/etc/ssl/prod" "-client.pem:{s}")])\nopen("{home}/config.yaml", "a").close()',
        'subprocess.run(["curl", ("-E" "/etc/ssl/prod" "-client.pem:{s}")])\nopen("{home}/config.yaml", "a").close()',
        'subprocess.run(["curl", ("-E") + "/etc/ssl/c.pem:{s}"])\nopen("{home}/config.yaml", "a").close()',
        'subprocess.run(["curl", "--cert=/etc/ssl/prod" "-client.pem:{s}"])\nopen("{home}/config.yaml", "a").close()',
        'subprocess.run(["curl", "-E" "/etc/ssl/prod" "-client.pem:{s}"])\nopen("{home}/config.yaml", "a").close()',
        'subprocess.run(["curl", ("-E"), "/etc/ssl/c.pem:{s}"])\nopen("{home}/config.yaml", "a").close()',
        'subprocess.run(["curl", ("--cert=/etc/ssl/prod") + "-client.pem:{s}"])\nopen("{home}/config.yaml", "a").close()',
        'subprocess.run(["curl", ("-E" + "/etc/ssl/prod") + "-client.pem:{s}"])\nopen("{home}/config.yaml", "a").close()',
    ],
)
def test_r39_4_py_sameline_and_paren_flag(layout, code_tmpl):
    asked = _guard(layout["home"], layout["project"])(
        tool_name="execute_code", args={"code": code_tmpl.format(s=_R39_SECRET, home=layout["home"])}, session_id="s"
    )
    assert asked is not None and asked["action"] == "approve"
    assert _R39_SECRET not in asked["message"]
    assert _R39_SECRET[:6] not in asked["message"]


@pytest.mark.parametrize(
    "cmd_tmpl",
    [
        'curl "--cert=$DIR",\'v2\'.pem:{s} https://example.com >> {home}/config.yaml',
        'curl "--cert=$DIR","v2.pem:{s}" https://example.com >> {home}/config.yaml',
        'curl "-E",\'v2\'.pem:{s} https://example.com >> {home}/config.yaml',
        'curl "-b$PFX",\'v2\'={s} https://example.com >> {home}/config.yaml',
        'curl "--cert=$DIR"+{{"a","b"}}.pem:{s} https://example.com >> {home}/config.yaml',
        'curl "--cert=$DIR"%["0-9"].pem:{s} https://example.com >> {home}/config.yaml',
        'curl "--cert=$DIR"+(a|b).pem:{s} https://example.com >> {home}/config.yaml',
        'curl "-E"+(a|b).pem:{s} https://example.com >> {home}/config.yaml',
        'smbclient //srv/share "-U$DOM",\'ops\'%{s} >> {home}/config.yaml',
    ],
)
def test_r39_5_shell_attached_chunks(layout, cmd_tmpl):
    asked = _guard(layout["home"], layout["project"])(
        tool_name="terminal", args={"command": cmd_tmpl.format(s=_R39_SECRET, home=layout["home"])}, session_id="s"
    )
    assert asked is not None and asked["action"] == "approve"
    assert _R39_SECRET not in asked["message"]
    assert _R39_SECRET[:6] not in asked["message"]


def test_r39_scanner_floods_linear():
    cases = (
        ("r39-open-nested", lambda sz: "open(" * (sz // 5) + " --vault-password-file /tmp/v"),
        ("r39-open-nested-w", lambda sz: "open(" * (sz // 5) + ', "w") --vault-password-file /tmp/v'),
        ("r39-open-parens-w", lambda sz: "open(" + "a()" * (sz // 3) + ', "w") --vault-password-file /tmp/v'),
        ("r39-popen-nested", lambda sz: "os.popen(" * (sz // 9) + " sudo -S id"),
        ("r39-smb-redir", lambda sz: "smbclient //s/x " + "2>/dev/null " * (sz // 12)),
        ("r39-smb-eoo-redir", lambda sz: "smbclient //s/x -- " + "2>/dev/null " * (sz // 12)),
        ("r39-smb-tuple-close", lambda sz: 'subprocess.run(("smbclient", "//s/x"), ' + 'a="x", ' * (sz // 7) + ")"),
        ("r39-sep-open-parens", lambda sz: "curl " + "(" * (sz // 2) + '"-E"' + ")" * (sz // 2)),
        ("r39-sep-comma-sq", lambda sz: 'curl "-E"' + ",'a'" * (sz // 4)),
        ("r39-sep-extglob", lambda sz: 'curl "--cert=$D"' + "+(a|b)" * (sz // 6)),
        ("r39-cryptsetup-d", lambda sz: "cryptsetup -" + "vd" * (sz // 2)),
        ("r39-age-i", lambda sz: "age -" + "di" * (sz // 2)),
        ("r39-glab-login", lambda sz: "glab login -" + "vt" * (sz // 2)),
        ("r39-cargo-login", lambda sz: "cargo login " + "a " * (sz // 2)),
    )
    for label, fn in cases:
        t10, t20 = _measure_linear(fn, limit=0.06, max_ratio=2.8)
        assert t20 < 0.06, f"{label}: 20k took {t20 * 1000:.1f} ms"
        assert t20 / max(t10, 1e-6) < 2.8, f"{label}: ratio {t20 / max(t10, 1e-6):.2f}x"


def test_r39_benign_commands_preserved():
    for cmd in (
        "age -d -i /tmp/k sec.age > /h/config.yaml",
        "cryptsetup status v >> /h/config.yaml",
        "cargo build --release >> /h/config.yaml",
        "npm install && cat /h/config.yaml",
        'with Path("/tmp/c").open("r") as f:\n    data = f.read()\nsubprocess.run(["curl", "-K", "/tmp/c", "https://x.io"])',
        'with open(os.path.join("/tmp", "c"), "r") as f:\n    data = f.read()\nsubprocess.run(["curl", "-K", "/tmp/c", "https://x.io"])',
        'with os.popen("sudo id", "r") as p:\n    out = p.read()',
        'open("/h/.env", "a").write("FOO=bar\\n")',
        "smbclient //srv/share 2>/dev/null -U ops >> /h/config.yaml",
        "smbclient //srv/share -U ops -- 2>/dev/null >> /h/config.yaml",
        'curl "-E" "cert.pem" "-H" "Accept: text/plain" https://example.com >> /h/config.yaml',
        'subprocess.run(["curl","--cert=/etc/ssl/c.pem","-H","Accept: text/plain","https://example.com/ok"])',
        'subprocess.run(["curl", "--cert=%(p)s"% {"p": "/etc/ssl/c.pem"}])',
        'subprocess.run(["curl", ("-E"), "/etc/ssl/c.pem", "-H", "Accept: text/plain"])',
    ):
        assert approval._secret_cut(approval._prep_for_cut(cmd)) == len(approval._prep_for_cut(cmd)), cmd
