"""Cancel cancels: every confirm on the pages, driven by mouse and by real key events on the focused button.

The real ``desktop/plugin.js`` is mounted on the answers of the real ``/desk`` and ``/settings`` routes. The
stand-in for Desktop's own ConfirmDialog confirms on Enter and Space wherever the focus is, as the real one does."""
import json
import re
import shutil
import subprocess

import pytest

import test_desk_comment as comments
from fb_fakes import DEMO, HEAD_SHA, ROOT, sub

NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(NODE is None, reason="node is not installed")
desk = sub("desk")

MAIN = """
import * as h from './page_harness.mjs'
import plugin from './plugin.mjs'
import fs from 'node:fs'
console.info = () => {}
const answers = JSON.parse(fs.readFileSync('answers.json', 'utf8'))
const posts = [], views = {}
let fail = null
plugin.register({
  register: c => { views[c.area] = views[c.area] || c },
  registerSettingsPage: p => { views.settings = p },
  storage: { get: (k, f) => f, set: () => {} },
  rest: async (path, opts) => {
    if (!opts.method) return answers[path] || { ok: true }
    posts.push([path, opts.body])
    if (fail) throw new Error(fail)
    return { ok: true, message: 'Done.' }
  }
})
const DIALOGS = {
  merge: ['routes', () => h.find(n => n.props['data-test'] === 'merge')[0], 'Merge as me'],
  park: ['routes', () => h.find(n => n.props['data-test'] === 'park')[0], 'Park'],
  reviewer: ['settings', () => h.button('Create a reviewer profile'), 'Copy the profile'],
  write: ['settings', () => h.button('Let Hermes write'), 'Let Hermes write']
}
async function open(name) {
  const [view, opener] = DIALOGS[name]
  await h.mount(views[view].render())
  await h.click(opener())
}
const inside = label => h.button(label, [h.dialog()])
const out = await (async () => {
%s
})()
process.stdout.write(JSON.stringify(out))
"""


@pytest.fixture
def page(tmp_path):
    desk.clear_cache()
    f, gs, sec = comments.kit()
    home = tmp_path / "home"
    home.mkdir()
    shown = desk.api_desk(gs, sec, data_dir=tmp_path, transport=f, now=lambda: 1000)[1]
    for row in shown["rows"]:
        row["can_merge"] = True
    settings = desk.api_settings(gs, sec, transport=f, home=home, now=lambda: 1000)[1]
    settings["reviewer"] = {"name": "forgebruecke-reviewer", "exists": False, "copies": "It copies your keys."}
    for feature in settings["features"]:
        feature["status"] = "available"
    desk.clear_cache()
    source = (ROOT / "desktop" / "plugin.js").read_text(encoding="utf-8")
    source = re.sub(r"from '(@hermes/plugin-sdk|react|react/jsx-runtime)'", "from './page_harness.mjs'", source)
    (tmp_path / "plugin.mjs").write_text(source, encoding="utf-8")
    shutil.copy(ROOT / "tests" / "page_harness.mjs", tmp_path)
    (tmp_path / "answers.json").write_text(json.dumps({"/desk": shown, "/settings": settings}), encoding="utf-8")

    def run(scenario):
        (tmp_path / "main.mjs").write_text(MAIN % scenario, encoding="utf-8")
        done = subprocess.run([NODE, "main.mjs"], capture_output=True, text=True, timeout=60, cwd=tmp_path)
        assert done.returncode == 0, done.stderr
        return json.loads(done.stdout)
    return run


NAMES = ["merge", "reviewer", "write", "park"]


@pytest.mark.parametrize("name", NAMES)
def test_cancel_by_mouse_enter_space_and_escape_sends_nothing(page, name):
    out = page(f"""
  const seen = {{}}
  const ways = {{ mouse: b => h.click(b), Enter: b => h.press(b, 'Enter'), Space: b => h.press(b, ' '), Escape: b => h.press(b, 'Escape') }}
  for (const [way, act] of Object.entries(ways)) {{
    await open('{name}')
    await act(inside('Cancel'))
    seen[way] = [posts.splice(0).map(p => p[0]), h.dialog() === null]
  }}
  return seen""")
    assert out == {way: [[], True] for way in ("mouse", "Enter", "Space", "Escape")}


@pytest.mark.parametrize("name, focus", [("merge", "Cancel"), ("reviewer", "Cancel"), ("write", "Cancel"), ("park", "park-note")])
def test_it_opens_on_cancel_or_on_the_note(page, name, focus):
    assert page(f"await open('{name}'); return h.focusText()") == focus


SENT = {"merge": ["/merge", {"repo": DEMO, "number": 3, "head_sha": HEAD_SHA}],
        "reviewer": ["/reviewer-profile", {"confirm": True}],
        "write": ["/setting", {"key": "dry_run", "value": False}]}


@pytest.mark.parametrize("key", ["Enter", " "])
@pytest.mark.parametrize("name", list(SENT))
def test_the_confirm_button_sends_once_from_the_keyboard_and_closes(page, name, key):
    out = page(f"""
  await open('{name}')
  const confirm = inside(DIALOGS.{name}[2])
  await Promise.all([h.press(confirm, '{key}'), h.press(confirm, '{key}')])
  return [posts, h.dialog() === null]""")
    assert out == [[SENT[name]], True]


def test_a_reviewer_copy_that_is_not_clean_is_named_and_cleaned_in_one_click(page):
    out = page("""
  Object.assign(answers['/settings'].reviewer, { exists: true, warning: 'It still holds your memories.' })
  await h.mount(views.settings.render())
  const line = h.text(h.find(n => n.props['data-test'] === 'reviewer-warning')[0])
  await h.click(h.button('Clean it now'))
  return [line.includes('It still holds your memories.'), posts]""")
    assert out == [True, [["/reviewer-profile", {"confirm": True}]]]


def test_a_failed_merge_keeps_the_dialog_open_with_the_reason(page):
    out = page("""
  await open('merge')
  fail = 'The branch moved.'
  await h.click(inside('Merge as me'))
  const shown = h.text(h.dialog())
  fail = null
  await h.click(inside('Merge as me'))
  return [shown.includes('The branch moved.'), posts.length, h.dialog() === null]""")
    assert out == [True, 2, True]


def test_enter_in_the_note_parks_and_space_types(page):
    out = page("""
  await open('park')
  const note = () => h.find(n => n.props['data-test'] === 'park-note')[0]
  await h.type(note(), 'after staging')
  await h.press(note(), ' ')
  const typed = posts.length
  await h.press(note(), 'Enter')
  return [typed, posts.map(p => p[0]), posts[0][1].note, h.dialog() === null]""")
    assert out == [0, ["/park"], "after staging", True]
