"""``creators`` on a check gate: only a status posted by a named account counts."""
from fb_fakes import DEMO, HEAD_SHA
from fb_fakes_engine import FLOW, PROMOTE, Kit, engine_env  # noqa: F401

CHECK = {"check": {"contexts": ["devops/tests"], "creators": ["ci-bot"], "timeout_min": 60}}


def kit(tmp_path):
    k = Kit(tmp_path, flow={**FLOW, "gates": [CHECK, *PROMOTE["gates"]]})
    k.staging()
    return k


def test_a_green_check_from_another_account_opens_nothing(tmp_path):
    k = kit(tmp_path)
    k.devops("success", creator="mallory")
    k.tick()
    assert k.gates()["check"]["state"] == "running" and k.gates()["promote"]["state"] == "pending"
    assert k.gates()["check"]["detail"] == ("waiting for devops/tests (devops/tests was posted by mallory, not by "
                                            "ci-bot)")
    assert k.sent("/merge") == []
    assert "devops/tests was posted by mallory, not by ci-bot, so it does not count" in k.comments()[0]


def test_a_red_check_from_another_account_fails_nothing(tmp_path):
    k = kit(tmp_path)
    k.devops("failure", creator="mallory")
    k.tick()
    assert k.gates()["check"]["state"] == "running"


def test_the_named_account_opens_the_gate_in_any_spelling_of_its_login(tmp_path):
    k = kit(tmp_path)
    k.devops("success", creator="CI-Bot")
    k.tick()
    assert k.gates()["check"]["state"] == "passed" and len(k.sent("/merge", "POST")) == 1


def test_a_gate_that_only_ever_saw_another_account_times_out(tmp_path):
    k = kit(tmp_path)
    k.devops("success", creator="mallory")
    k.tick()
    k.clock.t += 61 * 60
    k.tick()
    assert k.gates()["check"]["state"] == "failed" and "timed out" in k.gates()["check"]["detail"]


def statuses(k, *rows):
    k.data["status"] = {HEAD_SHA: {"state": "x", "sha": HEAD_SHA, "total_count": len(rows), "statuses": [
        {"context": c, "status": s, "creator": {"login": w}, "description": "d"} for c, s, w in rows]}}


def patterns(tmp_path, creators=("ci-bot",)):
    k = Kit(tmp_path, flow={**FLOW, "gates": [{"check": {"contexts": ["ci/*"], "creators": list(creators)}},
                                              *PROMOTE["gates"]]})
    k.staging()
    return k


def test_with_a_pattern_a_check_posted_over_by_someone_else_is_missing(tmp_path):
    """Forgejo lists the newest status of a name only, so mallory's green one hides the red one of ci-bot."""
    k = patterns(tmp_path)
    statuses(k, ("ci/tests", "success", "ci-bot"), ("ci/lint", "success", "mallory"))
    k.tick()
    check = k.gates()["check"]
    assert check["state"] == "running" and k.sent("/merge") == []
    assert check["detail"] == "waiting for ci/* (ci/lint was posted by mallory, not by ci-bot)"
    statuses(k, ("ci/tests", "success", "ci-bot"), ("ci/lint", "success", "ci-bot"))
    k.tick()
    assert k.gates()["check"]["state"] == "passed" and len(k.sent("/merge", "POST")) == 1


def test_a_red_check_of_the_named_account_still_fails_the_pattern(tmp_path):
    k = patterns(tmp_path)
    statuses(k, ("ci/tests", "failure", "ci-bot"), ("ci/lint", "success", "mallory"))
    k.tick()
    assert k.gates()["check"]["state"] == "failed"


def stored_by_0_0_27(k):
    """What 0.0.27 left when mallory's check opened the gate and the flow stopped before it promoted."""
    st = k.store.load_pr(DEMO, 3)
    gate = next(g for g in st["gates"] if g["gate_key"] == "check")
    gate.update(state="passed", detail="passed: ci/lint, ci/tests", ended_at=1, evidence={
        "contexts": {"ci/lint": {"state": "success", "creator": "mallory"}},
        "flags": ["ci/lint was posted by mallory, not by ci-bot"]})
    k.store.save_pr(st)


def test_a_gate_a_wrong_account_opened_on_an_older_version_is_judged_again_first(tmp_path):
    k = patterns(tmp_path)
    k.tick()
    stored_by_0_0_27(k)
    statuses(k, ("ci/tests", "success", "ci-bot"), ("ci/lint", "success", "mallory"))
    k.clock.t += 300 * 60  # long after the time the old run would have had
    k.tick()
    check = k.gates()["check"]
    assert check["state"] == "running" and "posted by mallory" in check["detail"] and k.sent("/merge") == []
    statuses(k, ("ci/tests", "success", "ci-bot"), ("ci/lint", "success", "ci-bot"))
    k.tick()
    assert k.gates()["check"]["state"] == "passed" and len(k.sent("/merge", "POST")) == 1


def test_a_gate_only_the_spelling_flagged_on_an_older_version_passes_at_once(tmp_path):
    k = patterns(tmp_path)
    k.tick()
    stored_by_0_0_27(k)
    statuses(k, ("ci/tests", "success", "CI-Bot"), ("ci/lint", "success", "CI-Bot"))
    k.tick()
    assert k.gates()["check"]["state"] == "passed" and len(k.sent("/merge", "POST")) == 1
