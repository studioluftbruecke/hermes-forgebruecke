"""A write Forgejo took is never reported as not done because reading it back failed: the user would send it twice."""
import json

import pytest

import test_desk_comment as comments
import test_repos as repo_kit
from fb_fakes import DEMO, HEAD_SHA, sub
from fb_fakes_engine import Faulty

desk = sub("desk")


@pytest.fixture(autouse=True)
def quick(monkeypatch):
    monkeypatch.setattr(sub("client"), "BACKOFF", (0.0, 0.0, 0.0))
    desk.clear_cache()
    yield
    desk.clear_cache()


def last_action(tmp_path):
    return json.loads((tmp_path / "desk-actions.jsonl").read_text(encoding="utf-8").splitlines()[-1])


def test_a_comment_that_cannot_be_read_back_is_posted(tmp_path):
    f, gs, sec = comments.kit()
    t = Faulty(f)
    t.fail(lambda m, p: m == "GET" and "/issues/comments/" in p, status=502)
    status, out = desk.api_comment(gs, sec, {"repo": DEMO, "number": 3, "body": "Looks good."}, data_dir=tmp_path,
                                   transport=t, now=lambda: 77)
    assert status == 200 and out["ok"] is True and out["read_back"] is False and out["id"]
    assert out["message"] == "Forgejo took your comment, but it could not be read back. Check it in Forgejo."
    assert last_action(tmp_path)["read_back"] is False and last_action(tmp_path)["id"] == out["id"]


def test_a_merge_that_cannot_be_read_back_is_logged_and_not_called_failed(tmp_path):
    f, gs, sec = comments.kit()
    t = Faulty(f)
    merged = []

    def merge(inner, *request):
        merged.append(1)
        return inner(*request)
    t.on(lambda m, p: m == "POST" and p.endswith("/merge"), merge)
    t.fail(lambda m, p: bool(merged) and m == "GET" and p.endswith("/pulls/3"), status=502)
    status, out = desk.api_merge(gs, sec, {"repo": DEMO, "number": 3, "head_sha": HEAD_SHA}, data_dir=tmp_path,
                                 transport=t, now=lambda: 77)
    assert merged == [1] and status == 200 and out["ok"] is True and out["merged"] is None
    assert out["message"] == (f"Forgejo took the merge of {DEMO}#3, but it could not be read back. Check it in "
                              "Forgejo.")
    assert last_action(tmp_path)["action"] == "merge" and last_action(tmp_path)["merged"] is None


def test_a_merge_forgejo_refuses_is_still_an_error(tmp_path):
    f, gs, sec = comments.kit()
    t = Faulty(f)
    t.fail(lambda m, p: m == "POST" and p.endswith("/merge"), status=405, message="not allowed")
    status, out = desk.api_merge(gs, sec, {"repo": DEMO, "number": 3, "head_sha": HEAD_SHA}, data_dir=tmp_path,
                                 transport=t)
    assert status == 502 and out["ok"] is False and not (tmp_path / "desk-actions.jsonl").exists()


def test_a_comment_whose_answer_was_lost_is_marked_unsure(tmp_path):
    f, gs, sec = comments.kit()
    t = Faulty(f)
    t.fail(lambda m, p: m == "POST" and p.endswith("/comments"), status=502)
    status, out = desk.api_comment(gs, sec, {"repo": DEMO, "number": 3, "body": "Looks good."}, data_dir=tmp_path,
                                   transport=t)
    assert status == 502 and out["unsure"] is True and "may have landed" in out["message"]


def test_a_mirror_that_cannot_be_read_back_is_set(tmp_path):
    f = repo_kit.forge(admin_on=(DEMO,))
    t = Faulty(f)
    t.fail(lambda m, p: m == "GET" and p.endswith("/push_mirrors"), status=502)
    t.data = f.data
    _, out = repo_kit.approved_run(t, {"action": "mirror", "repo": DEMO, "target": repo_kit.OWN})
    assert out["ok"] is True and out["sent"] is True and "could not be read back" in out["message"]
