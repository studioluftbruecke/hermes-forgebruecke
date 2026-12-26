"""The approval card of a flow names every gate first, as a long file is shown without its middle."""
from fb_fakes import DEMO, sub
from test_write import Kit


def first_sentences(gates, target="local"):
    notes = "".join(f"# note {i}: " + "x" * 80 + "\n" for i in range(60))
    text = f"flow: ship\nversion: 1\n{notes}repos: [\"{DEMO}\"]\ngates:\n{gates}{notes}"
    kit, flows = Kit(), sub("tools.flows")
    kit.gate = sub("approval").make_gate(kit.load, lambda: kit.run, kit.tickets,
                                         extra={flows.TOOL: flows.make_spec(lambda: None)})
    asked = kit.gate(tool_name=flows.TOOL, session_id="s",
                     args={"action": "set", "repo": DEMO, "text": text, "target": target})
    return asked["message"].partition("\n\n")[0]


def test_the_card_names_the_gates_that_merge_and_promote_first():
    for target in ("local", "repo"):
        card = first_sentences("""  - review: {by: reviewer, lens: "bugs"}
  - check: {contexts: [ci/test]}
  - promote: {to: staging}
  - human: {who: owner, action: merge}
""", target)
        assert ("Its gates: promote to staging (gate 3); owner merges (gate 4); review by reviewer (gate 1); "
                "checks ci/test (gate 2).") in card, card


def test_a_long_list_of_checks_is_cut_with_its_count_and_says_who_may_post_them():
    names = ", ".join(f"ci/{'x' * 90}{i:02d}" for i in range(40))
    card = first_sentences(f"""  - check: {{contexts: [{names}], creators: [ci-bot, deploy-bot]}}
  - promote: {{to: staging}}
""")
    assert "Its gates: promote to staging (gate 2); checks ci/" in card and len(card) < 1000
    assert f"{'x' * 90}02 and 37 more, posted by ci-bot, deploy-bot (gate 1)." in card and f"{'x' * 90}03" not in card
