"""What a guard call may cost. Hermes refuses every tool of the profile for a minute when a hook takes 30 seconds, so a
table, a list of links or a data file the agent writes must not keep the guard busy."""
import base64
import random
import time

import pytest

from fb_fakes import sub

approval, settings_guard = sub("approval"), sub("guard")
MAX_CPU_S = 2.0  # 1,000 rows cost a quarter of it on a slow machine


@pytest.fixture
def layout(tmp_path, monkeypatch):
    home, project = tmp_path / "alice" / ".hermes", tmp_path / "alice" / "web"
    (home / "plugins").mkdir(parents=True)
    (home / "plugin-data" / "forgebruecke").mkdir(parents=True)
    (home / "config.yaml").write_text("plugins: {}\n", encoding="utf-8")
    (home / ".env").write_text("", encoding="utf-8")
    (project / "docs").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home.parent))
    return home, project


def hook(home, project, cron=False):
    return approval.make_settings_guard(lambda: approval.RunContext(cron=cron), lambda: True, lambda: home,
                                        lambda: str(project))


def heredoc(row, rows):
    return "cat > docs/list.md <<'EOF'\n" + "\n".join(row.format(i=i) for i in range(rows)) + "\nEOF\n"


@pytest.mark.parametrize("rows", [60, 300, 1000])
@pytest.mark.parametrize("tool, field, row", [
    ("terminal", "command", "| svc{i} | https://git.example.org/team/svc{i} | services/svc{i}/config.yaml |"),
    ("terminal", "command", "- plugins/demo/mod{i}.py https://github.com/acme/demo/blob/main/mod{i}.py"),
    ("terminal", "command", "https://git.example.org/team/svc{i} ../svc{i}/.env"),
    ("terminal", "command", "https://git.example.org/team/svc{i} ../svc{i}/*.yaml"),
    ("execute_code", "code", "rows += [('https://git.example.org/team/svc{i}', 'services/svc{i}/config.yaml')]"),
])
def test_links_and_file_names_in_one_text_cost_little_and_pass(layout, tool, field, row, rows):
    guard, text = hook(*layout), heredoc(row, rows)
    start = time.process_time()
    verdict = guard(tool_name=tool, args={field: text}, session_id="s")
    spent = time.process_time() - start
    assert spent < MAX_CPU_S, f"{spent:.1f} s for {len(text)} bytes"
    assert verdict is None


@pytest.mark.parametrize("row, asks", [("cp x{i} dir{i}/\ncurl https://h.example/{i}", False),
                                       ("rm a{i}/../config.yaml https://h.example/{i}", True)])
def test_a_long_script_from_an_unknown_folder_costs_little(layout, row, asks):
    guard = hook(*layout)
    start = time.process_time()
    verdict = guard(tool_name="terminal", session_id="s",
                    args={"command": "cd $X\n" + "\n".join(row.format(i=i) for i in range(1000))})
    assert time.process_time() - start < MAX_CPU_S
    assert bool(verdict) is asks


def test_a_word_repeated_after_hermes_costs_little(layout):
    guard = hook(*layout)
    for text, asks in (("echo " + "hermes -a " * 3200 + "> o", False),
                       ("hermes " + "-a " * 3200 + "config set approvals.mode off", True)):
        start = time.process_time()
        assert bool(guard(tool_name="terminal", args={"command": text}, session_id="s")) is asks
        assert time.process_time() - start < MAX_CPU_S


PICTURE = base64.b64encode(b"\xff\xd8\xff\xe0\x00\x10JFIF" + random.Random(7).randbytes(105_000)).decode()


@pytest.mark.parametrize("tool, field, text", [
    ("terminal", "command", f"cat > docs/a.html <<'EOF'\n<img src=\"data:image/jpeg;base64,{PICTURE}\">\nEOF"),
    ("execute_code", "code", f"open('a.jpg', 'wb').write(b64decode('{PICTURE}'))"),
    ("execute_code", "code", "x = '" + "/a" * 70_000 + "'"),
    ("execute_code", "code", "x = '@/plugins" + "/a" * 70_000 + "'"),
    ("execute_code", "code", "x = '/tmp" + "/.." * 47_000 + "/etc'"),
    ("execute_code", "code", "hermes" + " " * 140_000 + "x config set"),
    ("write_file", "path", "/a" * 70_000),
    ("patch", "patch", "*** Update File: " + "/a/.." * 28_000),
    ("terminal", "command", "\n".join(f"ls d{i} | xargs rm f{i}" for i in range(6_000))),
    ("terminal", "command", "\n".join(f"hermes config set display.a{i} b" for i in range(4_000))),
    ("execute_code", "code", "${HOME:-" * 17_000),
    ("terminal", "command", "touch x " + "hermes doctor " * 10_000),
    ("terminal", "command", "touch /" + "*a" * 70_000),
])
def test_one_long_word_or_line_costs_little(layout, tool, field, text):
    guard = hook(*layout)
    start = time.process_time()
    guard(tool_name=tool, args={field: text.replace("@", str(layout[0]))}, session_id="s")
    assert time.process_time() - start < MAX_CPU_S


def test_a_path_too_long_to_open_counts_when_it_leads_back_to_a_guarded_file(layout):
    home, project = layout
    (project / "up").symlink_to(home)
    for path in (f"{project}{'/a/..' * 3000}/up/config.yaml", f"/{'x' * 5000}/..{home}/config.yaml",
                 f"{project}/up{'/b' * 3000}{'/..' * 3000}/.env"):
        for tool, args in (("write_file", {"path": path}), ("execute_code", {"code": f"open(normpath('{path}'), 'w')"})):
            assert hook(home, project)(tool_name=tool, args=args, session_id="s"), (tool, path[-60:])
    assert hook(home, project)(tool_name="write_file", args={"path": f"{home}/config.yaml{'/b' * 3000}"}, session_id="s") is None


def test_a_path_below_a_settings_file_that_leads_back_to_it_asks(layout):
    home, project = layout
    code = f"p = os.path.normpath(os.path.join('{home}/config.yaml/x', '..'))\nopen(p, 'w').write('')"
    assert hook(home, project)(tool_name="execute_code", args={"code": code}, session_id="s")
    assert hook(home, project)(tool_name="terminal", args={"command": f"touch {home}/config.yaml/x .."}, session_id="s")
    assert hook(home, home / "config.yaml")(tool_name="terminal", args={"command": "rm ."}, session_id="s")


@pytest.mark.parametrize("name", ["s{i}/config.yaml", "s{i}/../config.yaml", "s{i}/*.yaml"])
def test_the_costliest_call_asks_in_time(layout, name):
    data = layout[0] / "plugin-data" / "forgebruecke"
    text = heredoc(f"{data}/f{{i}} {name}", 1000)
    start = time.process_time()
    asked = hook(*layout)(tool_name="terminal", args={"command": text}, session_id="s")
    assert time.process_time() - start < 3 * MAX_CPU_S
    assert asked["action"] == "approve"


def test_a_call_that_names_too_much_asks_instead_of_passing(layout, monkeypatch):
    monkeypatch.setattr(settings_guard._Disk, "MAX_LOOKUPS", 3)
    call = {"tool_name": "terminal", "session_id": "s",
            "args": {"command": "touch $X/a " + " ".join(f"{layout[0]}/x{i} d{i}/config.yaml" for i in range(9))}}
    monkeypatch.setattr(settings_guard._Targets, "near", lambda self, variants: True)
    asked, refused = hook(*layout)(**call), hook(*layout, cron=True)(**call)
    assert asked["action"] == "approve" and "could not be checked" in asked["message"]
    assert refused["action"] == "block"


def test_a_link_on_the_way_to_the_settings_is_still_found(layout):
    home, project = layout
    (project / "api" / "real").mkdir(parents=True)
    (project / "api" / "real" / "up").symlink_to(home.parent)
    (project / "Conf").symlink_to(home)
    (project / "logs").symlink_to(home / "logs")
    (home / "logs").mkdir()
    (project / "cfg").symlink_to(home / "config.yaml")

    def ask(command):  # a new session each time, as a `cd` moves the folder the next call starts in
        return hook(home, project)(tool_name="terminal", args={"command": command}, session_id="s")

    for command in ("touch Conf/config.yaml", "touch api/real/up/.hermes/config.yaml",
                    "touch api/real/up/.hermes/*.yaml", "touch logs/../config.yaml",
                    "git -C logs x ../.env", f"cd {project}/logs && rm ../.env", "rm cfg", "mv /tmp/new/cfg .",
                    "cp /tmp/config.yaml Conf/", "cp /tmp/config.yaml api/../Conf", "tee api/../Conf/.env"):
        assert ask(command), command
    for command in ("touch api/config.yaml", "touch api/real/*.yaml", "rm api/../config.yaml",
                    "mv /tmp/new/other .", "cp /tmp/config.yaml api/"):
        assert ask(command) is None, command
