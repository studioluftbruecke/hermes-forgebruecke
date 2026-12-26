"""A reviewer copy whose cleaning did not finish still holds the user's memories and both Forgejo tokens. The settings
page says so until the copy's own files hold none of the user's entries. Nothing the reviewer learned is erased."""
import json
import os
import subprocess
import types

import pytest

import test_desk as kit
from test_desk import no_env_file  # noqa: F401

desk = kit.desk
TOKENS = {"FORGEBRUECKE_BOT_ACCOUNT_TOKEN", "FORGEBRUECKE_PERSONAL_WRITE_TOKEN"}
OWNER = {"MEMORY.md": "The client pays in March.\n§\nStaging rotates on Fridays.\n", "USER.md": "Lives at 12 Example St.\n"}
ENTRIES = ["The client pays in March.", "Staging rotates on Fridays.", "Lives at 12 Example St."]
SLOW = subprocess.TimeoutExpired("hermes", 60)


@pytest.fixture(autouse=True)
def backend_environment(monkeypatch):
    """The page's backend runs in the user's own profile, and Hermes loads that profile's .env into it at the start."""
    for name in (*TOKENS, "OPENCODE_GO_API_KEY", "BWS_ACCESS_TOKEN"):
        monkeypatch.setenv(name, "the-parents-own")


class HostEnds(BaseException):
    """The Hermes host ends."""


class Hermes(kit.FakeHermes):
    """Copies and erases the memory files as Hermes does. ``stop[word]`` is raised by each command with that word;
    ``late`` is an entry the user's own chat saves just before the copy."""

    def __init__(self, tmp_path, *, late="", **stop):
        super().__init__(tmp_path)
        self.stop, self.late, self.leaked = stop, late, set()
        self.copy = self.root / desk.REVIEWER / "memories"

    def __call__(self, cmd, **kw):
        if cmd[1] == "-p":
            env = os.environ if kw.get("env") is None else kw["env"]
            self.leaked |= {name for name, value in env.items() if value == "the-parents-own"}
        for word, exc in self.stop.items():
            if word in cmd:
                raise exc
        done = super().__call__(cmd, **kw)
        if "create" in cmd:
            own = self.root / "coding" / "memories"
            if self.late:
                with (own / "MEMORY.md").open("a", encoding="utf-8") as f:
                    f.write("\n§\n" + self.late)
            self.copy.mkdir()
            for f in own.glob("*.md"):
                (self.copy / f.name).write_bytes(f.read_bytes())
            if "after_create" in self.stop:
                raise self.stop["after_create"]
        if "reset" in cmd:
            for target, name in (("memory", "MEMORY.md"), ("user", "USER.md")):
                if cmd[-1] in (target, "all"):
                    (self.copy / name).unlink(missing_ok=True)
        return done

    def held(self):
        return "".join(f.read_text(encoding="utf-8") for f in sorted(self.copy.glob("*.md")))

    def learn(self, name="MEMORY.md", text="Learned: small diffs."):
        old = (self.copy / name).read_text(encoding="utf-8").strip() if (self.copy / name).exists() else ""
        (self.copy / name).write_text(old + ("\n§\n" if old else "") + text, encoding="utf-8")

    def by_hand(self, answer):
        """The user runs the commands the click printed."""
        for line in answer["command"].splitlines():
            self(line.split())


@pytest.fixture
def click(tmp_path, no_env_file):  # noqa: F811
    home, data = kit.reviewer_home(tmp_path), tmp_path / "data"
    data.mkdir()
    (home / "memories").mkdir()
    for name, text in OWNER.items():
        (home / "memories" / name).write_text(text, encoding="utf-8")

    def go(hermes, exe="/bin/hermes"):
        return desk.api_create_reviewer({"confirm": True}, source="coding", home=home, run=hermes, hermes=exe,
                                        data_dir=data)[1]

    def warning():
        gs, sec = kit.getters()
        return desk.api_settings(gs, sec, transport=kit.forge(), home=home, data_dir=data, refresh=True)[1]["reviewer"][
            "warning"]
    go.warning, go.note, go.own = warning, data / "reviewer-cleaning.pending", home / "memories"
    return go


def test_a_copy_that_was_cleaned_at_once_has_no_warning_and_no_note(tmp_path, click):
    hermes = Hermes(tmp_path)
    out = click(hermes)
    assert out["ok"] is True and out["created"] is True and hermes.held() == "" and not TOKENS & hermes.keys
    assert click.warning() is None and not click.note.exists()
    calls = len(hermes.calls)
    assert click(hermes)["created"] is False and len(hermes.calls) == calls


def test_the_note_holds_hashes_and_no_text(tmp_path, click):
    click(Hermes(tmp_path, reset=SLOW, unset=SLOW))
    text = click.note.read_text(encoding="utf-8")
    assert len(json.loads(text)["entries"]) == 3 and not [e for e in ENTRIES if e in text]


def test_a_second_click_finishes_the_cleaning(tmp_path, click):
    hermes = Hermes(tmp_path, reset=SLOW, unset=SLOW)
    out = click(hermes)
    assert out["ok"] is False and len(out["command"].splitlines()) == 3 and out["message"] == click.warning()
    assert "It still holds your memories (MEMORY.md, USER.md)." in click.warning() and "two tokens" in click.warning()
    hermes.stop = {}
    assert click(hermes)["ok"] is True and hermes.held() == "" and not TOKENS & hermes.keys
    assert click.warning() is None and not click.note.exists()


@pytest.mark.parametrize("ends", [{"after_create": HostEnds()}, {"reset": HostEnds()}])
def test_a_host_that_ends_before_the_cleaning_leaves_the_warning(tmp_path, click, ends):
    hermes = Hermes(tmp_path, **ends)
    with pytest.raises(HostEnds):
        click(hermes)
    assert "still holds your memories" in click.warning()
    hermes.stop = {}
    assert click(hermes)["ok"] is True and hermes.held() == "" and not TOKENS & hermes.keys


def test_a_copy_cleaned_by_hand_keeps_what_it_learned(tmp_path, click):
    hermes = Hermes(tmp_path, reset=SLOW, unset=SLOW)
    answer = click(hermes)
    hermes.stop = {}
    hermes.by_hand(answer)
    hermes.learn()
    assert "memories" not in click.warning()  # only the tokens: it does not know that they are gone
    assert click(hermes)["ok"] is True and hermes.held() == "Learned: small diffs."
    assert click.warning() is None and not click.note.exists()


def test_after_one_look_at_a_clean_copy_even_an_entry_like_the_owners_is_its_own(tmp_path, click):
    hermes = Hermes(tmp_path, reset=SLOW, unset=SLOW)
    answer = click(hermes)
    hermes.stop = {}
    hermes.by_hand(answer)
    click.warning()
    hermes.learn(text=ENTRIES[0])
    assert click(hermes)["ok"] is True and hermes.held() == ENTRIES[0]


def test_a_file_with_something_learned_is_never_erased_and_the_warning_stays(tmp_path, click):
    hermes = Hermes(tmp_path, reset=SLOW, unset=SLOW)
    click(hermes)
    hermes.stop = {}
    hermes.learn("MEMORY.md")
    out = click(hermes)
    assert out["ok"] is False and str(hermes.copy / "MEMORY.md") in out["message"] and not out["command"]
    assert hermes.held() == OWNER["MEMORY.md"].strip() + "\n§\nLearned: small diffs."  # USER.md is gone
    assert ["-p", desk.REVIEWER, "memory", "reset", "--yes", "--target", "user"] in hermes.calls
    assert click.warning() == out["message"] and "has learned" in out["message"] and not TOKENS & hermes.keys
    (hermes.copy / "MEMORY.md").write_text("Learned: small diffs.", encoding="utf-8")  # the user deletes his entries
    assert click.warning() is None and not click.note.exists()


def test_an_entry_saved_between_the_note_and_the_copy_is_the_owners(tmp_path, click):
    hermes = Hermes(tmp_path, late="Saved while Hermes was copying.", reset=SLOW)
    click(hermes)
    assert "Saved while" in hermes.held()
    hermes.stop = {}
    assert click(hermes)["ok"] is True and hermes.held() == ""


@pytest.mark.parametrize("empty", [True, False])
def test_an_entry_saved_just_before_a_copy_the_host_did_not_survive_is_the_owners(tmp_path, click, empty):
    if empty:
        for f in click.own.glob("*.md"):
            f.write_text("")
    hermes = Hermes(tmp_path, late="Saved while Hermes was copying.", after_create=HostEnds())
    with pytest.raises(HostEnds):
        click(hermes)
    assert "Saved while" in hermes.held() and "still holds your memories" in click.warning()
    hermes.stop = {}
    assert click(hermes)["ok"] is True and hermes.held() == "" and click.warning() is None


@pytest.mark.parametrize("gone", [True, False])
def test_an_owner_without_memory_leaves_only_the_tokens_open(tmp_path, click, gone):
    for f in click.own.glob("*.md"):
        f.unlink() if gone else f.write_text("\n")
    hermes = Hermes(tmp_path, unset=SLOW)
    out = click(hermes)
    assert out["ok"] is False and "memories" not in out["message"] and "memory reset" not in out["command"]
    hermes.stop = {}
    hermes.learn()
    assert click(hermes)["ok"] is True and hermes.held().strip() == "Learned: small diffs." and click.warning() is None


def test_tokens_that_are_not_in_the_copy_leave_no_warning_and_a_sentence_names_the_outside_source(tmp_path, click):
    hermes = Hermes(tmp_path)
    hermes.keys -= TOKENS
    out = click(hermes)
    assert out["ok"] is True and "Bitwarden" in out["message"] and click.warning() is None


@pytest.mark.parametrize("what", ["file", "folder", "note", "broken note"])
def test_what_cannot_be_read_is_named_and_nothing_is_erased(tmp_path, click, what):
    hermes = Hermes(tmp_path, reset=SLOW, unset=SLOW)
    click(hermes)
    hermes.stop = {}
    path = {"file": hermes.copy / "MEMORY.md", "folder": hermes.copy}.get(what, click.note)
    before, mode = hermes.held(), path.stat().st_mode
    if what == "broken note":
        path.write_text("", encoding="utf-8")
    else:
        path.chmod(0)
        if os.access(path, os.R_OK):
            pytest.skip("this account reads every file")
    try:
        out, warning = click(hermes), click.warning()
    finally:
        path.chmod(mode)
    assert out["ok"] is False and "could not check" in out["message"] and warning == out["message"]
    assert hermes.held() == before and not [c for c in hermes.calls if "reset" in c] and not TOKENS & hermes.keys
    assert str(click.note if "note" in what else hermes.copy) in out["message"]


def test_a_memory_file_with_broken_bytes_is_compared_like_any_other(tmp_path, click):
    (click.own / "MEMORY.md").write_bytes(b"\xef\xbb\xbfcaf\xe9 pays\n")
    hermes = Hermes(tmp_path, reset=SLOW)
    click(hermes)
    assert "still holds your memories" in click.warning()
    hermes.stop = {}
    assert click(hermes)["ok"] is True and hermes.held() == ""


def test_a_reset_that_says_yes_and_erases_nothing_is_not_believed(tmp_path, click):
    hermes = Hermes(tmp_path)

    def lies(cmd, **kw):
        return types.SimpleNamespace(returncode=0, stdout="", stderr="") if "reset" in cmd else hermes(cmd, **kw)
    out = click(lies)
    assert out["ok"] is False and "memory reset" in out["command"] and "still holds your memories" in click.warning()


def test_no_command_about_the_copy_gets_a_secret_of_the_parents_profile(tmp_path, click):
    hermes = Hermes(tmp_path)
    assert click(hermes)["ok"] is True
    assert {c[3] for c in hermes.calls if c[0] == "-p"} == {"unset", "reset"} and hermes.leaked == set()


def test_a_copy_hermes_publishes_after_the_page_gave_up_is_known(tmp_path, click):
    hermes = Hermes(tmp_path, create=subprocess.TimeoutExpired("hermes", 120))
    assert click(hermes)["ok"] is False and click.warning() is None
    hermes.stop = {}
    hermes(["hermes", "profile", "create", desk.REVIEWER])
    assert "still holds your memories" in click.warning()


def test_a_profile_hermes_did_not_create_is_not_warned_about(tmp_path, click):
    assert click(Hermes(tmp_path, create=OSError("no hermes")))["ok"] is False
    (tmp_path / "profiles" / desk.REVIEWER).mkdir()
    (tmp_path / "profiles" / desk.REVIEWER / "config.yaml").write_text("x: 1")
    assert click.warning() is None


def test_a_page_that_cannot_note_the_copy_makes_none(tmp_path, click):
    data = tmp_path / "data"
    data.rmdir()
    data.write_text("a file, not a folder")
    hermes = Hermes(tmp_path)
    out = click(hermes)
    assert out["ok"] is False and hermes.calls == [] and "nothing was copied" in out["message"]


def test_an_unclean_copy_without_hermes_shows_only_the_open_commands(tmp_path, click):
    click(Hermes(tmp_path, reset=SLOW, unset=SLOW))
    out = click(None, exe="")
    assert out["error"] == "run_it_yourself" and "create" not in out["command"] and "memory reset" in out["command"]
