"""The starter flows run on a repo nobody prepared: no CI, no accounts or check names of somebody else's setup."""
import json

import pytest

from fb_fakes import DEMO, HEAD_SHA, sub
from fb_fakes_engine import Kit, engine_env  # noqa: F401
from test_flows import tool_kit

templates, models = sub("flows.templates"), sub("models")


def gates(out):
    yaml = pytest.importorskip("yaml")
    return yaml.safe_load(out["yaml"])["gates"]


def test_the_first_template_reaches_the_merge_on_a_repo_without_ci(tmp_path):
    flow = templates.render("solo-with-agents", DEMO, "coding", "")
    k = Kit(tmp_path, flow={**flow, "flow": "demo"})
    k.data["status"] = {}
    k.tick()
    k.verdict("pass")
    k.tick()
    k.clock.t += 121 * 60
    k.tick()
    states = {name: gate["state"] for name, gate in k.gates().items()}
    assert states["human"] == "waiting" and "failed" not in states.values()


def test_named_checks_become_the_check_gate(tmp_path):
    k, call = tool_kit(tmp_path)
    ask = {"action": "template", "template": "solo-with-agents", "repo": DEMO}
    out = call({**ask, "checks": ["ci/tests", "ci/lint"]})[1]
    assert [next(iter(g)) for g in gates(out)] == ["review", "check", "human"]
    assert gates(out)[1]["check"]["contexts"] == ["ci/tests", "ci/lint"]
    bare = call(ask)[1]
    assert [next(iter(g)) for g in gates(bare)] == ["review", "human"] and "checks" in bare["next"]


ACTIONS = ["build.yml / test (pull_request)", "CI: lint & types / job (ubuntu, 3.12) [x64] (push)", "Prüfung / a+b (push)"]


@pytest.mark.parametrize("name", ACTIONS)
def test_the_names_forgejo_actions_posts_are_checks(tmp_path, name):
    k, call = tool_kit(tmp_path)
    out = call({"action": "template", "template": "solo-with-agents", "repo": DEMO, "checks": [name]})[1]
    assert gates(out)[1]["check"]["contexts"] == [name]
    checked = call({"action": "validate", "text": out["yaml"], "repo": DEMO})[1]
    assert checked["ok"] is True, checked


@pytest.mark.parametrize("name", ACTIONS)
def test_such_a_check_opens_its_gate(tmp_path, name):
    k = Kit(tmp_path, flow={"flow": "demo", "repos": [DEMO], "gates": [{"check": {"contexts": [name]}}, {"human": {}}]})
    k.data["status"] = {HEAD_SHA: {"state": "success", "sha": HEAD_SHA, "total_count": 1, "statuses": [
        {"context": name, "status": "success", "creator": {"login": "forgejo-actions"}, "description": "d"}]}}
    k.tick()
    assert k.gates()["check"]["state"] == "passed"


@pytest.mark.parametrize("name", ["", " a", "a ", "a\nb", "a\n", "a`b", "a|b", "a\u202eb", "a\u200bb", "@dana", "x" * 256])
def test_a_name_that_could_mislead_a_reader_is_refused(name):
    flow, errors, _ = models.validate_flow({"flow": "demo", "repos": [DEMO], "gates": [{"check": {"contexts": [name]}}]})
    assert any("contexts" in e for e in errors)


@pytest.mark.parametrize("name, says", [
    ("ci/#4", "'#' is not allowed"), ("ci/it's", '"\'" is not allowed'), ("a|b", "'|' is not allowed"),
    ("@dana", "'@' is not allowed"), ("a → b", "'→' is not allowed"), ("a\u202eb", "U+202E is not allowed"),
    ("a\nb", "U+000A is not allowed"), (".hidden", "cannot start with '.'"), ("a ", "no space at either end"),
    ("", "1 to 255 characters"), ("x" * 256, "1 to 255 characters")])
def test_a_refused_check_name_says_which_character(name, says):
    for gate in ({"check": {"contexts": ["ci/ok", name]}},
                 {"promote": {"to": "staging", "then": "verify_deploy", "contexts": [name]}}):
        _, errors, _ = models.validate_flow({"flow": "demo", "repos": [DEMO], "gates": [gate]})
        reason = next(e for e in errors if ".contexts" in e)
        assert says in reason and "\u202e" not in reason and "\n" not in reason


def test_a_question_mark_stands_for_the_refused_character(tmp_path):
    k = Kit(tmp_path, flow={"flow": "demo", "repos": [DEMO], "gates": [{"check": {"contexts": ["ci/?4"]}}, {"human": {}}]})
    k.data["status"] = {HEAD_SHA: {"state": "success", "sha": HEAD_SHA, "total_count": 1, "statuses": [
        {"context": "ci/#4", "status": "success", "creator": {"login": "ci"}, "description": "d"}]}}
    k.tick()
    assert k.gates()["check"]["state"] == "passed"


def test_named_checks_replace_the_staging_check(tmp_path):
    k, call = tool_kit(tmp_path)
    out = call({"action": "template", "template": "staging-first", "repo": DEMO, "checks": ["pages/deploy"]})[1]
    promote, = [g["promote"] for g in gates(out) if "promote" in g]
    assert promote["contexts"] == ["pages/deploy"]


def test_checks_that_are_not_names_are_refused(tmp_path):
    k, call = tool_kit(tmp_path)
    for name, checks in (("solo-with-agents", "ci/tests"), ("one-review-then-me", ["ci/tests"])):
        with pytest.raises(sub("access").Refusal, match="checks"):
            call({"action": "template", "template": name, "repo": DEMO, "checks": checks})


def test_no_template_names_a_private_setup():
    text = json.dumps(templates.TEMPLATES).lower()
    assert "devops" not in text and "his " not in text
