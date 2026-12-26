"""A review's verdict counts for the commit whose diff the reviewer read. The diff is read by pull request number, so
a push between the tick's list and that read must not be reviewed under the listed commit."""
from fb_fakes import HEAD_SHA
from fb_fakes_engine import NEW_SHA, Kit, engine_env  # noqa: F401


def swap_during_the_diff(k, sha):
    """The head is ``sha`` from the moment the diff is read."""
    def answer(inner, *request):
        k.push(sha)
        return inner(*request)
    k.transport.on(lambda m, p: m == "GET" and p.endswith(".diff"), answer)


def test_a_push_while_the_diff_is_read_starts_no_review(tmp_path):
    k = Kit(tmp_path)
    swap_during_the_diff(k, NEW_SHA)
    k.tick()
    review = k.gates()["review"]
    assert k.runner.started == [] and review["state"] == "pending"
    assert review["detail"] == "the pull request changed while its diff was read; the next tick starts the review"

    k.transport.heal()
    k.push(HEAD_SHA)  # pushed back: the listed commit is the head again
    k.tick()
    (_, prompt), = k.runner.started
    assert HEAD_SHA in prompt.read_text(encoding="utf-8")


def test_a_push_that_stays_is_reviewed_under_its_own_commit(tmp_path):
    k = Kit(tmp_path)
    swap_during_the_diff(k, NEW_SHA)
    k.tick()
    k.transport.heal()
    k.tick()
    (_, prompt), = k.runner.started
    assert NEW_SHA in prompt.read_text(encoding="utf-8") and k.gates()["review"]["head_sha"] == NEW_SHA
