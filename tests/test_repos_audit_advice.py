"""The audit's findings: they hold no webhook credential, and following their advice loosens nothing."""
import json
import shlex

import pytest

from fb_fakes import DEMO
from test_repos import OWN, approved_run, forge, handler


def audit(f):
    return json.loads(handler(f, audit=True)({"action": "audit", "repo": DEMO}))["audits"][0]


SECRET = "T0fake/B0fake/sekret"
OLD = "2024-01-01T00:00:00Z"


@pytest.mark.parametrize("url, shown", [
    (f"https://hooks.example/services/{SECRET}", "https://hooks.example (hook 7)"),
    (f"https://user:{SECRET.split('/')[-1]}@chat.example:8443/in?token=sekret", "https://chat.example:8443 (hook 7)"),
    ("https://[sekret/x", "forgejo (hook 7)"),
])
@pytest.mark.parametrize("active", [True, False])
def test_a_webhook_is_named_by_host_and_id_only(url, shown, active):
    f = forge(admin_on=(DEMO,), hooks=[{"id": 7, "type": "forgejo", "active": active, "config": {"url": url},
                                        "updated_at": OLD}])
    text = json.dumps(audit(f))
    assert "sekret" not in text and f"Webhook to {shown}" in text


RULE = {"rule_name": "main", "enable_push": False, "enable_status_check": True,
        "status_check_contexts": ["ci/tests", "ci/lint"], "enable_merge_whitelist": True,
        "merge_whitelist_usernames": ["dana"], "enable_push_whitelist": True, "push_whitelist_usernames": ["dana"],
        "required_approvals": 0}


def advised(finding):
    """The call the finding's fix names, as the agent would make it."""
    words = shlex.split(finding["fix"].split("forgejo_repos ", 1)[1])
    return dict(word.split("=", 1) for word in words)


def test_the_advised_preset_keeps_the_required_checks_and_the_lists():
    f = forge(admin_on=(DEMO,), protections=[{**RULE, "apply_to_admins": True}])
    finding, = [x for x in audit(f)["findings"] if x["rule"] == "approvals_off"]
    verdict, out = approved_run(f, advised(finding))
    assert out["ok"], out
    (method, _, body), = [w for w in f.writes if "branch_protections" in w[1]]
    assert method == "PATCH" and body["required_approvals"] == 1
    assert not {k for k in body if "status_check" in k or "whitelist" in k or k == "apply_to_admins"}
    assert "`main`: keeps required checks ci/tests, ci/lint" in verdict["message"]
    assert "`main`: keeps who may merge: dana" in verdict["message"]


@pytest.mark.parametrize("who", [
    {"merge_whitelist_teams": ["maintainers"], "push_whitelist_teams": ["maintainers"]},
    {"merge_whitelist_teams": ["maintainers"], "push_whitelist_deploy_keys": True},
    {"merge_whitelist_usernames": None, "push_whitelist_usernames": None}, {}])
def test_a_list_that_is_on_stays_on_whatever_it_is_made_of(who):
    f = forge(admin_on=(DEMO,), protections=[{**RULE, "merge_whitelist_usernames": [], "push_whitelist_usernames": [],
                                              "status_check_contexts": [], **who}])
    verdict, _ = approved_run(f, {"action": "preset", "repo": DEMO, "preset": "team-of-two"})
    (_, _, body), = [w for w in f.writes if "branch_protections" in w[1]]
    assert not {k for k in body if "whitelist" in k or "status_check" in k}
    if who.get("merge_whitelist_teams"):
        assert "`main`: keeps who may merge: team maintainers" in verdict["message"]
    else:
        assert "`main`: keeps the merge list" in verdict["message"]
    if who.get("push_whitelist_deploy_keys"):
        assert "`main`: keeps who may push: deploy keys" in verdict["message"]
    assert "`main`: keeps required checks on" in verdict["message"]


def test_checks_named_in_the_call_replace_the_required_ones():
    f = forge(admin_on=(DEMO,), protections=[dict(RULE)])
    approved_run(f, {"action": "preset", "repo": DEMO, "preset": "team-of-two", "checks": ["ci/new"]})
    (_, _, body), = [w for w in f.writes if "branch_protections" in w[1]]
    assert body["status_check_contexts"] == ["ci/new"] and "enable_merge_whitelist" not in body


def test_a_repo_with_a_flow_keeps_its_required_checks_too():
    """Without ``checks`` a repo with a flow used to get ``forgebruecke/*`` in place of its own."""
    f = forge(admin_on=(DEMO,), protections=[dict(RULE)])
    approved_run(f, {"action": "preset", "repo": DEMO, "preset": "solo-with-agents"})
    (_, _, body), = [w for w in f.writes if "branch_protections" in w[1]]
    assert "status_check_contexts" not in body and body["merge_whitelist_usernames"] == ["acme"]


def test_a_branch_without_a_rule_still_gets_the_whole_preset():
    f = forge()
    approved_run(f, {"action": "preset", "repo": OWN, "preset": "team-of-two"})
    (method, _, body), = [w for w in f.writes if "branch_protections" in w[1]]
    assert method == "POST" and body["enable_merge_whitelist"] is False and body["enable_status_check"] is False
