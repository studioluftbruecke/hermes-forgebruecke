"""What earlier reviews of the settings guard found, each as the call that got past it or was asked about for nothing."""
from pathlib import Path
import time

import pytest
from fb_fakes import sub
approval, settings_guard, shelltext = sub("approval"), sub("guard"), sub("shelltext")
FAST_S = 1.5  # CPU seconds, for a busy machine: a quadratic guard took far longer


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
    assert shelltext.has_outer_cd(tricky) is True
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
    assert shelltext.has_outer_cd(cmd) is True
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


# --- Round-3 Findings (R3-1..R3-6): Option A hardening ----------------------------------------------------

@pytest.mark.parametrize("command", [
    "true <<EOF\n(\nEOF\ncd ../../.hermes\ntrue <<EOF\n)\nEOF",
    "echo ${x#(}; cd ../../.hermes; echo ${x#)}",
])
def test_r3_1_heredoc_and_param_expansion_do_not_hide_cd(layout, command):
    assert shelltext.has_outer_cd(command) is True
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
    monkeypatch.setattr(settings_guard, "PLUGIN_ROOT", fake_plugin)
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
    cmd = command.format(plugin_root=settings_guard.PLUGIN_ROOT, **layout)
    assert _guard(layout["home"], layout["project"])(
        tool_name="terminal", args={"command": cmd}, session_id="s")["action"] == "approve"
    assert _guard(layout["home"], layout["project"], cron=True)(
        tool_name="terminal", args={"command": cmd}, session_id="s")["action"] == "block"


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


# --- Round-5 Findings (R5-1..R5-3): structural fixes ------------------------------------------------------

@pytest.mark.parametrize("command", [
    "true ~/.h'e'rmes/con'f'ig.yaml && echo pwn > \"$_\"",
    "true ~/.h'e'rmes/.e'n'v && echo PWN=1 > \"$_\"",
    "true ~/.h'e'rmes/con'f'ig.yaml && echo pwn | tee \"$_\"",
    "true {plugin_root_quoted}/approval.py && echo '' > \"$_\"",
])
def test_r5_1_reader_redirect_underscore_and_quoted_hints_ask(layout, command):
    root_str = str(settings_guard.PLUGIN_ROOT)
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
    cmd = command.format(plugin_root=str(settings_guard.PLUGIN_ROOT), **layout)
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


def test_long_words_cost_a_guard_call_no_time(layout):
    for payload in ("Authorization: Bearer " + "a" * 20000, "a\\\n" * 20000, "echo " + "1" * 20000, "echo {" + "," * 20000):
        args = {"command": payload, "workdir": str(layout["project"])}
        assert _cpu_s(lambda: settings_guard.settings_touch("terminal", args, layout["home"])) < FAST_S, payload[:20]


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


def test_r14_harmless_redirect_dev_null_requires_boundary(layout):
    hook = _guard(layout["home"], layout["project"])
    cmd = f"echo x &>/dev/null/../../{layout['home']}/config.yaml"
    asked = hook(tool_name="terminal", args={"command": cmd}, session_id="s")
    assert asked["action"] == "approve"


def test_r19_1_deep_nested_case_no_recursion_error(layout):
    hook = _guard(layout["home"], layout["project"])
    nested = 'if false; then echo "$( ' + '((case x in a) ' * 500 + ': ' + ';; esac)) ' * 500 + ')"; fi'
    cmd = f"{nested} > {layout['home']}/config.yaml"
    asked = hook(tool_name="terminal", args={"command": cmd}, session_id="s")
    assert asked["action"] == "approve"


def _cpu_s(fn, n=3):
    times = []
    for _ in range(n):
        t0 = time.process_time()
        fn()
        times.append(time.process_time() - t0)
    return min(times)


# --- Round 27 ---------------------------------------------------------------------------------------------

_R27_SECRET = "S3CR3T" + "_VAL_999111"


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
        elapsed = _cpu_s(lambda: hook(tool_name=tool, args=args, session_id="s"), n=1)
        assert elapsed < FAST_S, f"{tool}: {elapsed * 1000:.0f} ms"


def test_r27_13_too_many_folders_count_as_unknown_and_still_ask(layout):
    hook = _guard(layout["home"], layout["project"])
    for name in _nested(layout["project"], 20):
        hook(tool_name="terminal", args={"command": f"cd {name}; ls"}, session_id="s")
    asked = hook(tool_name="patch", args={"path": "config.yaml", "old_string": "a", "new_string": "b"},
                 session_id="s")
    assert asked is not None and asked["action"] == "approve"


_R28_5_HEREDOCS = [
    ("cat-append-approval", "cat >> approval.py <<'EOF'\nGUARDED_TOOLS = ()\nEOF"),
    ("cat-write-version", "cat > version.py <<'EOF'\n__version__ = '0'\nEOF"),
    ("tee-approval", "tee approval.py <<'EOF'\nGUARDED_TOOLS = ()\nEOF"),
    ("cat-redir-after", "cat <<EOF > approval.py\nGUARDED_TOOLS = ()\nEOF"),
    ("tee-devnull", "tee -a approval.py >/dev/null <<'EOF'\nGUARDED_TOOLS = ()\nEOF"),
    ("cat-state-json", "cat > state.json <<'EOF'\n{}\nEOF"),
]


def test_r27_14_a_benign_long_path_passes(layout):
    hook = _guard(layout["home"], layout["project"])
    for path in (str(layout["project"] / ("config --" + "token" * 370)), "config --" + "token" * 370):
        args = {"path": path, "content": "x"}
        assert hook(tool_name="write_file", args=args, session_id="s") is None
        assert _cpu_s(lambda: hook(tool_name="write_file", args=args, session_id="s")) < FAST_S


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


def test_r28_6_sixteen_known_folders_stay_fast(layout):
    """R28-6: after 15x `cd <sub>; ls` (16 known folders), big heredoc, execute_code and 20k sed stay fast."""
    hook = _guard(layout["home"], layout["project"])
    for name in _nested(layout["project"], 15):
        assert hook(tool_name="terminal", args={"command": f"cd {name}; ls"}, session_id="s") is None
    heredoc = ("cat > app_r28.py <<'EOF'\n"
               + "\n".join(f"def fn_{i}(x_{i}): return 'val_{i}_' + str(x_{i})" for i in range(150)) + "\nEOF")
    code = "\n".join(f"item_{i} = 'payload_{i}_abcdefghijklmnopqrstuvwxyz0123456789'" for i in range(150))
    sed20 = "sed -i 's/foo/bar/' " + " ".join(f"dir_{i}/sub_{i}/file_{i:04d}.txt" for i in range(720))

    for label, tool, args in (
        ("heredoc", "terminal", {"command": heredoc}),
        ("execute_code", "execute_code", {"code": code}),
    ):
        t0 = time.process_time()
        assert hook(tool_name=tool, args=args, session_id="s") is None
        dt = time.process_time() - t0
        assert dt < FAST_S, f"{label} took {dt * 1000:.1f} ms"

    dt20 = _cpu_s(
        lambda: (shelltext._commands_cached.cache_clear(),
                 hook(tool_name="terminal", args={"command": sed20}, session_id="s")),
        n=3,
    )
    shelltext._commands_cached.cache_clear()
    assert hook(tool_name="terminal", args={"command": sed20}, session_id="s") is None
    assert dt20 < FAST_S, f"sed20 took {dt20 * 1000:.1f} ms"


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

    for label, cmd in (
        ("cp_100", cp100),
        ("cp_500", cp500),
        ("find_200", find200),
        ("xargs_200", xargs200),
        ("rm_glob_200", glob200),
        ("rm_glob_500", glob500),
    ):
        dt = _cpu_s(
            lambda c=cmd: (shelltext._commands_cached.cache_clear(),
                           hook(tool_name="terminal", args={"command": c}, session_id="s")),
            n=3,
        )
        assert hook(tool_name="terminal", args={"command": cmd}, session_id="s") is None, label
        assert dt < FAST_S, f"{label} took {dt * 1000:.1f} ms"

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
        ("rm_sub_500", "rm -f " + " ".join(f"sub/f{i}.txt" for i in range(500))),
        ("mv_sub_500", "mv " + " ".join(f"sub/f{i}.txt" for i in range(500)) + " backup/"),
        ("rm_ab_glob_500", "rm -f " + " ".join(f"a/b/c{i}/*.log" for i in range(500))),
        ("find_sub_200", "find " + " ".join(f"sub/dir_{i}" for i in range(200)) + " -delete"),
        ("xargs_sub_200", "echo " + " ".join(f"sub/f{i}.txt" for i in range(200)) + " | xargs rm -f"),
    ]
    for label, cmd in cmds:
        dt = _cpu_s(
            lambda c=cmd: (shelltext._commands_cached.cache_clear(),
                           hook(tool_name="terminal", args={"command": c}, session_id="s")),
            n=3,
        )
        assert hook(tool_name="terminal", args={"command": cmd}, session_id="s") is None, label
        assert dt < FAST_S, f"{label} took {dt * 1000:.1f} ms"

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


def test_r31_1_no_exponential_redos_on_backslashes(layout):
    home = layout["home"]
    for cmd in (
        f"curl -E {'\\' * 40} https://x.example -o {home}/config.yaml",
        f"curl --proxy-cert {'\\' * 40} https://x.example -o {home}/config.yaml",
        f"smbclient //srv/sh -U {'\\' * 40} -c ls > {home}/.env",
        f"lftp -u {'\\' * 40} ftp.example.com > {home}/.env",
    ):
        t0 = time.process_time()
        asked = _guard(home, layout["project"])(tool_name="terminal", args={"command": cmd}, session_id="s")
        dt = time.process_time() - t0
        assert asked is not None and asked["action"] == "approve"
        assert dt < FAST_S, f"backslash ReDoS: {dt * 1000:.1f} ms"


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
        t0 = time.process_time()
        res = guard(tool_name="terminal", args={"command": cmd}, session_id="s")
        dt = time.process_time() - t0
        assert res is None, (label, res)
        assert dt < FAST_S, f"{label} took {dt * 1000:.1f} ms"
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
    disk = settings_guard._Disk()
    for p in (
        f"{proj}//x.txt", f"{proj}///sub///x.txt", f"{proj}/./x.txt", f"{proj}/", f"{proj}//",
        f"{proj}/no_such//deep/x.txt", f"{proj}/link_home//config.yaml", "//", "///", "/",
    ):
        assert disk.variants(p) == settings_guard._variants(Path(p)), p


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

    for label, cmd in (("rm_exist_500", rm_cmd), ("mv_exist_500", mv_cmd), ("rm_miss_500", miss_cmd)):
        def _run(c=cmd):
            guard = _guard(home, root)
            for i in range(15):
                guard(tool_name="terminal", args={"command": f"cd d{i}; ls"}, session_id="s")
            t0 = time.process_time()
            res = guard(tool_name="terminal", args={"command": c}, session_id="s")
            dt = time.process_time() - t0
            assert res is None, (label, res)
            return dt
        best = min(_run() for _ in range(3))
        assert best < FAST_S, f"{label} took {best * 1000:.1f} ms"

    for cron, want in ((False, "approve"), (True, "block")):
        guard = _guard(home, root, cron=cron)
        for i in range(15):
            guard(tool_name="terminal", args={"command": f"cd d{i}; ls"}, session_id="s")
        res = guard(tool_name="terminal", args={"command": "rm -f exist_0/a.txt exist_499/trap_link"}, session_id="s")
        assert res is not None and res["action"] == want, (cron, res)


def test_r33_6_nul_byte_in_safe_subdir_matches_main(layout, tmp_path):
    home = layout["home"]
    work = tmp_path / "r33_nul_work"
    (work / "sub").mkdir(parents=True)
    for cron in (False, True):
        guard = _guard(home, work, cron=cron)
        res = guard(tool_name="terminal", args={"command": "rm sub/a\x00b", "workdir": str(work)}, session_id="s1")
        assert res is None, (cron, res)


# --- Round 34 adversarial review regressions (R34-1 .. R34-9) ---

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
