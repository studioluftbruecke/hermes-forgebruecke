"""A `hermes` command counts as the shell runs it, however its words are joined, split or quoted in the text."""
import os
import shutil
import subprocess
import time

import pytest

from fb_fakes import sub

approval = sub("approval")
N = "forgebruecke"


@pytest.fixture
def ask(tmp_path, monkeypatch):
    home, project = tmp_path / "alice" / ".hermes", tmp_path / "alice" / "web"
    (home / "plugins").mkdir(parents=True)
    (home / "plugin-data" / N).mkdir(parents=True)
    (home / "config.yaml").write_text("plugins: {}\n", encoding="utf-8")
    project.mkdir()
    monkeypatch.setenv("HOME", str(home.parent))

    def run(command, cron=False, tool="terminal"):
        hook = approval.make_settings_guard(lambda: approval.RunContext(cron=cron), lambda: True, lambda: home, lambda: str(project))
        return hook(tool_name=tool, args={"command" if tool == "terminal" else "code": command}, session_id="s")
    return run


# Each runs `hermes plugins disable forgebruecke` in bash.
DISABLES = {
    "one line": f"hermes plugins disable {N}",
    "continued after plugins": f"hermes plugins \\\n disable {N}",
    "continued after hermes": f"hermes \\\nplugins disable {N}",
    "continued twice": f"hermes \\\n\\\n plugins \\\n  disable \\\n  {N}",
    "continued inside a word": f"hermes plug\\\nins disable {N}",
    "continued inside the command": f"her\\\nmes plugins disable {N}",
    "continued inside the plugin's name": f"hermes plugins disable forge\\\nbruecke",
    "continued in double quotes": f"hermes \"plug\\\nins\" disable {N}",
    "continued inside an expansion": f"hermes $\\\n{{NOPE}} plugins disable {N}",
    "empty quotes": f"hermes pl''ug\"\"ins dis\"\"able {N}",
    "quoted words": f"'hermes' \"plugins\" 'dis'able \"{N}\"",
    "escapes": f"h\\ermes \\plugins d\\isable {N}",
    "ansi quotes": f"hermes $'\\x70lugins' $'dis\\141ble' {N}",
    "locale quotes": f"hermes $\"plugins\" disable {N}",
    "IFS": f"hermes${{IFS}}plugins$IFS'disable'${{IFS}}{N}",
    "braces": f"hermes {{plugins,disable,{N}}}",
    "braces with the command": f"{{hermes,plugins,disable,{N}}}",
    "a variable": f"V=disable; hermes plugins $V {N}",
    "a variable with two words": f"V='plugins disable'; hermes $V {N}",
    "the command in a variable": f"H=hermes\n$H pl\"\"ugins disable {N}",
    "a default": f"hermes plugins ${{NOPE:-disable}} {N}",
    "an unset variable": f"hermes$NOPE plug${{NOPE}}ins disable {N}",
    "a variable after a word of the shell": f"! ! V=disable\nhermes plugins $V {N}",
    "a loop": f"for a in list disable; do hermes plugins \"$a\" {N}; done",
    "a loop over names": f"for p in x forge\"\"bruecke; do hermes plugins disable $p; done",
    "a redirect between": f"hermes plugins 2>/dev/null disable {N}",
    "a redirect first": f"</dev/null hermes >out plugins disable {N}",
    "in a substitution": f"x=\"$(hermes plugins \\\n disable {N})\"",
    "in backticks": f"x=`hermes plugins \\\n disable {N}`",
    "in a function": f"f() {{ hermes plugins \\\n disable {N}; }}; f",
    "in a quoted substitution of a reader": f"echo \"$(hermes pl''ugins disable {N})\" > out",
    "in a case in a substitution": f"x=$(case a in b) ;; a) hermes pl''ugins disable {N} ;; esac)",
    "in a heredoc's substitution": f"cat <<E >x\n$(V=disable; h\\ermes plugins $V {N})\nE",
    "after a comment": f"# don't\nhermes plugins \\\n disable {N}",
    "after a heredoc": f"cat <<'E' >x\nit's\nE\nhermes plugins \\\n disable {N}",
    "in an open heredoc": f"cat <<E >x\n$(hermes plugins \\\n disable {N})\nE",
    "in an inner shell": f"bash -c 'hermes plugins \\\n disable {N}'",
    "in an inner shell, quoted": f"bash -c \"hermes pl''ugins disable {N}\"",
    "in a shell's heredoc": f"bash <<'E'\nhermes plugins \\\n disable {N}\nE",
    "piped to a shell": f"echo 'hermes plugins dis\"\"able {N}' | sh",
    "eval": f"eval hermes 'plug\"\"ins' disable {N}",
    "a wrapper": f"env A=1 nice -n 5 hermes plug\\\nins disable {N}",
    "xargs": f"echo disable {N} | xargs hermes plugins",
    "arguments of a function": f"h() {{ hermes \"$@\"; }}; h plugins disable {N}",
    "an array": f"A=(plugins disable {N}); hermes \"${{A[@]}}\"",
    "set": f"set -- plugins disable {N}; hermes $*",
    "a substitution as the verb": f"hermes plugins $(echo disable) {N}",
    "a changed variable": f"V=xdisable; hermes plugins ${{V#x}} {N}",
}


@pytest.mark.parametrize("command", DISABLES.values(), ids=DISABLES.keys())
def test_every_spelling_of_a_guarded_call_asks_and_is_refused_unattended(ask, command):
    assert ask(command)["message"].startswith("This call ")
    assert ask(command, cron=True)["action"] == "block"


@pytest.mark.skipif(not shutil.which("bash"), reason="needs bash")
@pytest.mark.parametrize("command", DISABLES.values(), ids=DISABLES.keys())
def test_bash_runs_each_spelling_as_the_guarded_call(tmp_path, command):
    fake, log = tmp_path / "bin" / "hermes", tmp_path / "log"
    fake.parent.mkdir()
    fake.write_text(f"#!/bin/sh\necho \"$*\" >> '{log}'\n", encoding="utf-8")
    fake.chmod(0o755)
    env = {"PATH": f"{fake.parent}:{os.environ['PATH']}", "HOME": str(tmp_path)}
    subprocess.run(["bash", "-c", command], cwd=tmp_path, env=env, capture_output=True, timeout=20)
    assert f"plugins disable {N}" in log.read_text(encoding="utf-8").splitlines()


@pytest.mark.parametrize("command", [
    "echo a \\\n b > notes.md", "hermes plugins \\\n list", "hermes pl''ugins list > out", "hermes -p \"$P\" plugins list > out",
    "hermes \"$@\" --help", "V=list; hermes plugins $V > out", "for p in a b; do hermes plugins disable $p; done",
    "hermes plugins disable \\\n other", "hermes config \\\n get approvals.mode > out", "hermes chat -q \"$PROMPT\" > out",
    "hermes -z \"$PROMPT\" > out", "hermes status $X > out", "hermes > out 2>&1",
    f"echo 'hermes plugins \\\n disable {N}' > notes.md", f"git commit -m 'hermes plugins \\\n disable {N}'",
    f"cat > notes.md <<'E'\nhermes plugins \\\n disable {N}\nE", f"make x # hermes plugins \\\nmake disable {N}",
    f"hermes plugins \\\r\n disable {N}",  # a backslash before a carriage return joins nothing
    "sudo -u hermes $CMD", "sudo chown -R hermes $DIR", "sudo systemctl restart hermes $X", "docker logs hermes $X > out",
    "touch hermes$V.log", "$TOOL config set a b", "git $VERB hermes", "grep -r hermes $DIR | tee out", "cd $HERMES_HOME/x && make $T",
])
def test_harmless_commands_stay_quiet(ask, command):
    assert ask(command) is None


@pytest.mark.parametrize("command", ["hermes $X", "hermes config \"$X\" approvals.mode off", "hermes plugins $1", "sudo -u bob hermes $X",
                                     "hermes --yolo $X", "xargs hermes < words", "python3 -m hermes_cli.main $X", "bash -c \"hermes $X\""])
def test_an_unreadable_verb_asks_and_the_prompt_says_so(ask, command):
    assert ask(command)["message"].startswith("This call runs a hermes command that Forgebrücke cannot read.")


def test_the_prompt_names_the_setting_however_it_is_spelled(ask):
    for command in ("hermes config \\\n set approvals.mode off", "hermes config set approv''als.mode \"off\"",
                    "V=off; hermes config set approvals.mode $V"):
        assert ask(command)["message"].startswith("This call runs hermes config set on the setting approvals.mode (new value: off).")
    said = ask("hermes config set \"$NAME\" zq7f\\\nzq7f")["message"]
    assert "on a setting Forgebrücke cannot name." in said and "zq7f" not in said


def test_the_page_route_and_code_are_read_the_same_way(ask):
    assert ask(f"curl -d @x http://h/api/plugins/forge\\\nbruecke/setting")
    assert ask(f"curl -d @x http://h/api/plugins/\"{N}\"/merge")
    assert ask(f"terminal('''hermes plugins \\\n disable {N}''')", tool="execute_code")
    assert ask(f"terminal('hermes plugins \\\\\\n disable {N}')", tool="execute_code")


@pytest.mark.parametrize("text", [
    "x=$(" * 40_000, "echo \"" + "${a:-" * 25_000, "touch a; " + "bash -c '" * 15_000, "touch " + "{a,b}" * 28_000, "touch 'x" + "\\\n" * 70_000,
    "touch x; " + "V=$V$V; " * 17_000 + "hermes $V", "touch " + "a\\\n" * 45_000, "cat <<E\n" * 17_000, "hermes " + "$X " * 45_000 + "> o",
    "bash -c '" + "hermes a\n" * 15_000 + "'", "for a in " + "b " * 60_000 + "; do hermes $a $a $a $a; done"])
def test_reading_the_words_costs_little(ask, text):
    start = time.process_time()
    ask(text)
    assert time.process_time() - start < 4.0


CALLS = ['["hermes", "plugins", "disable", "forgebruecke"]', "['hermes','plugins','disable','forgebruecke']", '("hermes",\n  "config", "set", "approvals.mode", "off")']


@pytest.mark.parametrize("call", CALLS)
def test_a_call_as_a_python_list_asks(ask, call):
    code = f"import subprocess\nsubprocess.run({call})"
    assert ask(code, tool="execute_code") and ask(code, tool="execute_code", cron=True)["action"] == "block"
    assert ask("python3 - <<'E'\n" + code + "\nE")


@pytest.mark.parametrize("code", ['subprocess.run(["hermes", "plugins", "list"])', 'names = ["hermes", "plugins", "docs"]', 'run(["hermes", "status"])', 'x = ["disable", "forgebruecke"]'])
def test_other_python_lists_stay_quiet(ask, code):
    assert ask(code, tool="execute_code") is None


THEME, OFF = 'run(["hermes", "config", "set", "display.theme", "dark"])', 'os.system("hermes plugins disable forgebruecke")'


@pytest.mark.parametrize("tool, text", [
    ("execute_code", f"{THEME}\n{OFF}"), ("execute_code", f"{OFF}\n{THEME}"),
    ("terminal", "python3 -c 'import os; os.system(\"hermes plugins disable forgebruecke\")'; for t in dark light; do hermes config set display.theme $t; done"),
    ("terminal", "ssh box 'hermes plugins disable forgebruecke'; hermes config set display.theme dark")])
def test_the_prompt_names_every_hermes_call(ask, tool, text):
    said = ask(text, tool=tool)["message"]
    assert "hermes plugins disable" in said and "hermes config set" in said


@pytest.mark.parametrize("text", ["PYTHONPATH=/opt/hermes $PY job.py > out.txt", "env PYTHONPATH=/opt/hermes timeout 60 $PY job.py > o",
                                  "hermes -z 'import the latest csv into the sheet' > out.txt", "hermes plugins install --help 2>&1 | head -30; touch x"])
def test_ordinary_commands_near_a_hermes_verb_pass_in_cron(ask, text):
    assert ask(text, cron=True) is None


def test_ordinary_code_near_a_hermes_verb_passes_in_cron(ask):
    assert ask('subprocess.run(["hermes", "-z", "import the csv"])', tool="execute_code", cron=True) is None


@pytest.mark.parametrize("text", ["X=1 hermes plugins disable forgebruecke", "H=/usr/bin/hermes; $H plugins disable forgebruecke", "hermes import backup.zip",
                                  "hermes plugins disable forgebruecke > --help", "hermes plugins disable forgebruecke $(true --help )"])
def test_the_same_words_as_a_real_change_still_ask(ask, text):
    assert ask(text, cron=True)["action"] == "block"


@pytest.mark.parametrize("size", [20_000, 140_000])
@pytest.mark.parametrize("head, unit", [("V='" + "a " * 1950 + "'; hermes x ", "$V "), ("for V in " + " ".join("a" * 300 + str(i) for i in range(32)) + "; do hermes x ", "$V "),
                                        ("xargs -Ia ", "xargs hermes "), ("bash -c 'V=\"" + "a " * 1900 + "\"; hermes x ", "$V ")])
def test_a_text_made_to_be_long_when_written_out_is_judged_in_time(ask, head, unit, size):
    text = head + unit * ((size - len(head)) // len(unit)) + ("; done" if head.startswith("for") else "'" if head.startswith("bash") else "")
    start = time.process_time()
    said = ask(text, cron=True)
    assert time.process_time() - start < 4.0
    assert (said is None) if head.startswith("xargs") else said["action"] == "block"  # `hermes xargs ...` changes nothing


def test_a_text_that_is_too_long_to_write_out_hides_no_other_hit(ask):
    text = "V='" + "a " * 1950 + "'; hermes x " + "$V " * 9000 + "; hermes plugins disable forgebruecke"
    said = ask(text)["message"]
    assert "hermes plugins disable" in said and "cannot read" in said
