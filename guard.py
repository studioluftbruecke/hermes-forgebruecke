"""The settings guard: which tool calls would change this profile's own guardrails (approval.py asks about them).

It watches this profile's own settings: its config.yaml and .env, the plugin copy it loaded, `hermes` commands that
change this profile or this plugin, and the page's route that saves a setting. The same names elsewhere (another
profile's config, a repo's .env, a checkout of this plugin that is not the loaded one, another plugin) are not its
business, so a profile that develops code, Forgebrücke included, can keep the plugin on.

A shell command is judged in two steps. First: can it write? It cannot when every part of its pipeline is a reader
(shelltext.py) without a writing argument and nothing is redirected into a file. One part that may write makes the
whole command one that may write. Code for execute_code is never a reader. Second, only for a command that may write:
where do the names in it point (_named)? A relative name is read in the folder the call starts in (SessionFolders);
when that folder is unknown, it may be the profile.

A folder above a guarded place (a holder: the profile folder, the gateway's HOME, a checkout the profile loads the
plugin from) counts in two cases. A command replaces it: the folder of `tar -x -C`/`unzip -d`, the target of `cp -r`
and `rsync`, what `rm`, `mv` or `find -delete` remove (shelltext.replaced), or the start folder itself when `tar -x`
names no folder. Or the command is read the strict way, as the released guard read every command with a `workdir`, a
change of folder or one of its words (_HINTS: hermes, forgebruecke, plugin-data, config.yaml, .env, a settings key):
then any holder it names counts. A holder that is only a read source or a tool's working folder (`git -C`, `make -C`,
`npm --prefix`) in a command without those words does not.

The prompt states facts, never the command's text: a program name from a closed list, a path this module resolved to
one of its own guarded places, and the name of a setting that this module or the profile's config knows. Of a value it
shows only true, false, on or off.
"""
from __future__ import annotations

import fnmatch
import itertools
import os
import re
import threading
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, NamedTuple, Optional

from . import profile, settings, shelltext, shellwords


GUARDED_TOOLS = ("write_file", "patch", "terminal", "execute_code")
PLUGIN_DIR = "forgebruecke"
# Hermes names the data folder after the plugin, or `agent-plugin-<name>-<hash>` for a portable plugin.
_DATA_FOLDERS = (f"plugin-data/{PLUGIN_DIR}", f"plugin-data/agent-plugin-{PLUGIN_DIR}-")
_SETTINGS_FILES = ("config.yaml", ".env")
_SETTINGS_KEYS = ("plugins.entries.forgebruecke", "platform_toolsets", "approvals.mode")
# Between `hermes` and its verb: flags, each with at most one value (`--yolo`, `-p coding`). A call with more than
# _MAX_FLAGS counts as one that changes settings, as reading on from each of many `hermes` costs too much.
_HERMES_FLAG = r"(?:\s+--?\w[\w-]*(?:=\S+)?(?:\s+[^\s-]\S*)?)"
_MAX_FLAGS = 64
# One `hermes` call that changes settings: the profile it names (if any), and for a plugins or tools verb its
# arguments. `plugins update` replaces the loaded code; `tools enable` sets what a platform's turns may use;
# `import` restores config.yaml and .env from a backup zip; `doctor --fix`/`--ack` writes config.yaml.
# The module form (`python -m hermes_cli.main`) is the same command.
_HERMES_CALL_RE = re.compile(r"(?:\bhermes(?![\w.-])|\bhermes_cli(?:\.main)?(?![\w.]))"
                             rf"(?:(?P<many>{_HERMES_FLAG}{{{_MAX_FLAGS + 1}}})|"
                             rf"(?P<flags>{_HERMES_FLAG}{{0,{_MAX_FLAGS}}})\s+"
                             r"(?:import\b(?![\ue020-\ue02f])|config\s+(?:set|unset|edit|migrate|reset)\b|"
                             r"(?P<doctor>doctor)\b|"
                             r"plugins\s+(?:disable|enable|install|remove|uninstall|update)\b(?P<plugin>[^|;&\n]*)|"
                             r"tools\s+(?:enable|disable)\b(?P<tools>[^|;&\n]*)))")
_HERMES_VERB_RE = re.compile(r"(?<!\s)\s+(import|doctor|config\s+(?:set|unset|edit|migrate|reset)|"
                             r"tools\s+(?:enable|disable)|"
                             r"plugins\s+(?:disable|enable|install|remove|uninstall|update))\b")
_COMMAND_END_RE = re.compile(r"[|;&\n]|\Z")
_DOCTOR_WRITES_RE = re.compile(r"(?:--fix|--ack)\b")
# The words after `hermes config set` or `unset`, quoted pieces included, to the end of the command.
_SETTING_ARGS_RE = re.compile(r"""[ \t]+((?:'[^']*'|"[^"]*"|[^\s'"|;&<>()])+)""")
_SETTING_NAME_RE = re.compile(r"[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)*")
_SHOWN_VALUES = ("true", "false", "on", "off")
_PROFILE_FLAG_RE = re.compile(r"(?:-p|--profile)(?:\s+|=)([\w.-]+)")
_MENTION_TOOLS_RE = re.compile(r"--platform(?:\s+|=)" + PLUGIN_DIR + r"\b")
# The page's routes that change something on the user's click (dashboard/plugin_api.py): save a setting, merge
# or comment with the user's own token, create a reviewer profile, reload Forgebrücke's tokens, park and
# unpark a pull request. `/settings` and `/desk` only read.
_PAGE_ROUTE_RE = re.compile(rf"/api/plugins/{PLUGIN_DIR}/"
                            r"(setting|merge|comment|reviewer-profile|reload-tokens|park|unpark)(?![\w-])")


PLUGIN_ROOT = Path(__file__).resolve().parent
# The released guard's words: a shell command that holds one of them is read the strict way (_named_once).
_HINTS = (PLUGIN_DIR, PLUGIN_ROOT.name.lower(), "plugin-data", "hermes", *_SETTINGS_FILES, *_SETTINGS_KEYS)


def _code_roots(home: Optional[Path]) -> list:
    """The folders this profile loads the plugin from: this file's own, and the profile's plugins/ link."""
    roots = [PLUGIN_ROOT]
    if home is not None:
        link = Path(home) / "plugins" / PLUGIN_DIR
        roots.append(link)
        try:
            roots.append(link.resolve())
        except (OSError, RuntimeError, ValueError):
            pass
    return roots


_PATH_MAX = 4096  # no system the plugin runs on opens a longer path


def _real(path: str, link: "Callable[[str], Optional[str]]") -> str:
    """An absolute path with its links resolved, as os.path.realpath reads it, in time linear in its length: ``link``
    (what a link leads to, None for anything else) is asked only for places short enough to exist."""
    here, below = "/", []
    for name in path.split("/"):
        if name in ("", "."):
            continue
        if name == "..":
            if below:
                below.pop()
            else:
                here = os.path.dirname(here)
        elif below or len(here) + len(name) >= _PATH_MAX:
            below.append(name)
        else:
            here = f"{here.rstrip('/')}/{name}"
            here = link(here) or here
    return os.path.join(here, *below)


def _link_target(path: str) -> Optional[str]:
    try:
        return os.path.realpath(path) if os.path.islink(path) else None
    except (OSError, ValueError):
        return None


def _variants(path: Path) -> set:
    """A path as written and with its links resolved."""
    whole = str(path) if path.is_absolute() else f"{os.getcwd()}/{path}"
    return {os.path.normpath(str(path)), _real(whole, _link_target)}


def _spellings(path: Path) -> set:
    """A path as written and with its links resolved, lowercased (a Mac volume ignores case)."""
    return {v.lower() for v in _variants(path)}


def _user_homes(home: Optional[Path]) -> list:
    """What `~` and `$HOME` may mean in the agent's shell. In a container Hermes gives agent shells the profile's
    own home folder (`<profile>/home`, when it exists); elsewhere they keep the process HOME. Both are checked."""
    homes = [str(Path.home())]
    if home is not None and (Path(home) / "home").is_dir():
        homes.append(str(Path(home) / "home"))
    return homes


def _relative_data(word: str) -> bool:
    return any(d in os.path.normpath(word).lower() for d in _DATA_FOLDERS)


class _Targets:
    """This profile's guarded places, as lowercased spellings: the settings files, the data folders, the loaded
    code, and every folder above one of them (a `rm -rf`, `tar -C` or `rsync` into such a folder replaces what
    lies below). The root folder is left out: Hermes' own approvals cover a command on `/`."""

    def __init__(self, home: Path) -> None:
        data = [home / "plugin-data" / PLUGIN_DIR]
        try:
            data += sorted((home / "plugin-data").glob(f"agent-plugin-{PLUGIN_DIR}-*"))
        except (OSError, ValueError):
            pass
        self.shown = {s: str(home / n) for n in _SETTINGS_FILES for s in _spellings(home / n)}
        self.files = set(self.shown)
        self.data = set().union(*(_spellings(d) for d in data))
        self.roots = _code_roots(home)
        self.code = set().union(*(_spellings(r) for r in self.roots))
        self.home_holders = {str(parent) for s in self.files | self.data
                             for parent in Path(s).parents if str(parent) != "/"}
        self.holders = self.home_holders | {str(parent) for s in self.code
                                            for parent in Path(s).parents if str(parent) != "/"}
        for place in (*(home / n for n in _SETTINGS_FILES), *data, *self.roots):
            for v in _variants(place):
                self.shown.update((str(parent).lower(), str(parent)) for parent in Path(v).parents)
        self._data_folders = data
        _, link, linked = (*self.roots, self.roots[-1])[:3]
        self._code_shown = str(link) if linked == PLUGIN_ROOT.resolve() else "" if link.exists() else str(PLUGIN_ROOT)
        self._code_exact = tuple({os.path.normpath(str(r)) for r in self.roots})
        self._above = (*self.holders, "/")
        self._data_markers = tuple(f"{h}/{d}" for h in _spellings(home) for d in _DATA_FOLDERS)
        self._glob_by_len: dict = {}
        for kind, spellings in (("settings", self.files), ("data", self.data),
                                ("code", self.code), ("holder", self.holders)):
            for s in spellings:
                parts = s.split("/")
                self._glob_by_len.setdefault(len(parts), []).append((kind, s, parts))
        self._names: Optional[set] = None

    def hit(self, kind: str, spelling: str = "") -> "tuple[str, str]":
        """``(kind, place)``: the guarded place itself for a settings file or a holder, the folder for code and data.
        ``spelling`` is the path that names it."""
        if kind == "code":
            return kind, self._code_shown
        if kind == "data":
            low = f"/{spelling.lower()}/"
            return kind, next((str(d) for d in self._data_folders if f"/plugin-data/{d.name.lower()}/" in low),
                              str(self._data_folders[0].parent))
        return kind, self.shown[spelling]

    def glob(self, pattern: str) -> set:
        """What a glob pattern (absolute, lowercased) can name. As in the shell, `*` and `?` stay inside
        one folder name; a pattern that ends in a folder above a guarded place names that folder."""
        parts = pattern.split("/")
        candidates = self._glob_by_len.get(len(parts))
        if not candidates:
            return set()
        return {self.hit(kind, s) for kind, s, target_parts in candidates if _glob_hit(target_parts, parts)}

    def at(self, variants: set) -> set:
        """What an absolute path, given as written and with its links resolved, names."""
        spellings = {v.lower() for v in variants}
        return self.kept(variants) | {self.hit("holder", s) for s in spellings & self.holders}

    def kept(self, variants: set) -> set:
        """``at`` without the holders."""
        spellings = {v.lower() for v in variants}
        return ({self.hit("code")} if self.is_code(variants) else set()) | {
            self.hit("data", s) for s in spellings if self.holds_data_path(s)} | {
            self.hit("settings", s) for s in spellings & self.files}

    def is_code(self, variants: set) -> bool:
        """A path inside one of the folders (_code_roots) this profile loads the plugin from: its guardrails are code,
        so editing them is a settings change (a chat once patched tools/repos.py to widen a tool's schema). Another
        checkout of the plugin (a developer's worktree) is not the loaded code."""
        return any(v == r or v.startswith(r + "/") for v in variants for r in self._code_exact)

    def holds_data_path(self, spelling: str) -> bool:
        return any(marker in spelling for marker in self._data_markers)

    def near(self, variants: set) -> bool:
        """Whether a name without a link on its way can lead from this folder to a guarded place: the folder lies above
        or inside one. The end of the path is enough, as a data folder counts by its end."""
        return any(v.lower().endswith(self._above) for v in variants) or bool(self.kept(variants))

    def names(self) -> set:
        """Every file and folder name a guarded place or a holder has, the loaded code's own files included."""
        if self._names is not None:
            return self._names
        out = {Path(s).name for s in self.files | self.data | self.code | self.holders}
        for root in self.roots:  # Python's caches below the code are no guardrail
            for _, folders, files in itertools.islice(os.walk(root), 200):
                out.update(n.lower() for n in folders + files if n != "__pycache__" and not n.endswith(".pyc"))
        self._names = out
        return out


def _glob_hit(name: list, pattern: list) -> bool:
    return len(name) == len(pattern) and all(map(_fits, name, pattern))


def _fits(name: str, pattern: str) -> bool:
    """fnmatchcase, but a pattern that needs more characters than the name has is not compiled (that takes seconds for a
    long one)."""
    if "[" not in pattern and len(pattern) - pattern.count("*") > len(name):
        return False
    return fnmatch.fnmatchcase(name, pattern)


_UNSET = object()


class Hit(NamedTuple):
    """One guarded place a call names: its kind, the place as this profile knows it ("" for any profile's), the word of
    the call that named it (only to find the program it was given to; never shown), and whether the place is certain or
    only possible because the folder the call starts in is unknown."""
    kind: str
    place: str
    word: str
    sure: bool = True


def _hits(places: "Iterable[tuple[str, str]]", word: str) -> set:
    return {Hit(kind, place, word) for kind, place in places}


def _named(text: str, home: Optional[Path], workdir: Any = None, session: Any = None, shell: bool = False,
           *, sessions: Optional[list] = None, written: Any = _UNSET) -> list:
    """What of this profile a command or script names, read with each meaning `~` may have in the agent's shell. A
    word that names a file, the code or the data is not said again for a folder above them."""
    if home is None:
        return sorted(_named_once(text, None, workdir, str(Path.home())))
    sess_list = sessions if sessions is not None else [session]
    home_path = Path(home)
    targets = _Targets(home_path)
    norm_shell = shelltext.normalized(text) if shell else text
    readable = not shell or shelltext.names_readable(text, scripts=False)
    moves = bool(shelltext.MOVE_RE.search(norm_shell))
    if written is _UNSET:
        written = shelltext.written_only(text, _HINTS) if shell else None
    replaced_info = shelltext.replaced(text) if shell else ([], False)
    user_homes = _user_homes(home_path)
    if (len(user_homes) > 1 and "~" not in text and "$" not in text
            and (not workdir or ("~" not in str(workdir) and "$" not in str(workdir)))
            and not any(s and ("~" in str(s) or "$" in str(s)) for s in sess_list)):
        user_homes = user_homes[:1]
    found = set().union(*(
        _named_once(text, home_path, workdir, user_home, sess_list, shell,
                    targets=targets, norm_shell=norm_shell, readable=readable,
                    moves=moves, written=written, replaced_info=replaced_info)
        for user_home in user_homes
    ))
    exact = {h.word for h in found if h.kind != "holder"}
    return sorted(h for h in found if h.kind != "holder" or h.word not in exact)


class _TooManyNames(Exception):
    """A call names more places than the guard looks up in its time; the hook then asks."""


class _Disk:
    """The links a call's paths may run through. Each folder is listed once, and the lookups are counted, so that no
    text can keep the guard busy (Hermes blocks every tool of the profile for a minute when a hook takes too long)."""

    MAX_LOOKUPS = 50_000  # one for each 1,000 characters of a name
    CLIMB_COST = 25  # a name with `..` is resolved on the disk, which takes that much longer

    def __init__(self) -> None:
        self._variants: dict = {}
        self._links: dict = {}
        self._folders: dict = {}
        self._entries: dict = {}
        self._lookups = 0

    def entries(self, folder: str) -> "Optional[tuple[set, set]]":
        """The lowercased names of ``(links, folders)`` directly in ``folder``; None when it cannot be listed."""
        if folder not in self._entries:
            links: set = set()
            folders: set = set()
            found: Optional[tuple] = (links, folders)
            try:
                with os.scandir(folder) as it:
                    for e in it:
                        if e.is_symlink():
                            links.add(e.name.lower())
                        elif e.is_dir(follow_symlinks=False):
                            folders.add(e.name.lower())
            except (FileNotFoundError, NotADirectoryError):
                pass
            except (OSError, ValueError):
                found = None
            self._entries[folder] = found
        return self._entries[folder]

    def link(self, path: str) -> Optional[str]:
        """What the link ``path`` leads to, None for anything else. The folder above ``path`` holds no link."""
        if path not in self._links:
            folder, _, name = path.rpartition("/")
            listed = self.entries(folder or "/")
            self._links[path] = _link_target(path) if listed is None or name.lower() in listed[0] else None
        return self._links[path]

    def real(self, path: str) -> str:
        if ".." in path or path.count("/") > 100 or len(path) >= _PATH_MAX:
            return _real(path, self.link)
        above, trail = path, []  # many names lie in one folder: start from the nearest one already read
        while above.strip("/") and above not in self._folders:
            above, _, name = above.rpartition("/")
            trail.append(name)
        here = self._folders.get(above, "/")
        for name in reversed(trail):
            if name not in ("", "."):
                here = f"{here.rstrip('/')}/{name}"
                here = self.link(here) or here
            above = f"{above}/{name}"
            self._folders[above] = here
        return here

    def variants(self, path: str) -> set:
        """``_variants`` of an absolute path."""
        if path not in self._variants:
            self._variants[path] = {os.path.normpath(path), self.real(path)}
        return self._variants[path]

    def meeting(self, names: Iterable[str], folders: Iterable[str], targets: "_Targets") -> "Iterator[tuple[str, str]]":
        """``(name, folder/name)`` for every relative name and folder that together can be a guarded place.

        A folder that is not near one (_Targets.near) leads to it only through a link on the way, so there a name
        counts only when its first part is a link or a folder of that folder. A text with a thousand links and a
        thousand file names then costs two thousand steps, not a million."""
        by_climb: dict = {}  # how many folders a name climbs first -> its first part after that -> the names
        for name in names:
            as_said = os.path.normpath(name)  # `a/../b` is `b`, but where `a` is a link it is something else
            for spelled in {as_said} if shelltext.GLOB_CHARS.intersection(name) else {as_said, name}:
                parts = [part for part in spelled.split("/") if part not in ("", ".")]
                climb = next((i for i, part in enumerate(parts) if part != ".."), len(parts))
                first = parts[climb].lower() if climb < len(parts) else ""
                by_climb.setdefault(climb, {}).setdefault(first, set()).add(name)
        folders = [os.path.normpath(folder) for folder in folders]
        for climb, by_first in by_climb.items():
            starts: dict = {}
            for folder in folders:
                variants = self.variants(folder)
                start = (folder.rsplit("/", climb)[0] or "/") if climb else folder
                near = targets.near(variants)
                # `..` leads from every folder without a link on its way to the same place: one of them is enough
                same = (start, "") if variants == {folder} and not near else (start, folder)
                starts.setdefault(same, (folder, start, near))
            for folder, start, near in starts.values():
                if near or (climb and targets.near(self.variants(start))):
                    reached = [name for group in by_first.values() for name in group]
                else:
                    listed = self.entries(start)
                    firsts = by_first.keys() if listed is None else by_first.keys() & (listed[0] | listed[1])
                    reached = [name for first in firsts for name in by_first[first]]
                yield from self._counted(reached, folder)
        if folders:  # a relative name that itself holds the path of the data folder counts from anywhere
            yield from self._counted([name for by_first in by_climb.values() for group in by_first.values()
                                      for name in group if targets.holds_data_path("/" + name.lower())], folders[0])

    def _counted(self, names: list, folder: str) -> "Iterator[tuple[str, str]]":
        self._lookups += sum((self.CLIMB_COST if ".." in name else 1) * (1 + len(name) // 1000) for name in names)
        if self._lookups > self.MAX_LOOKUPS:
            raise _TooManyNames
        for name in names:
            yield name, os.path.join(folder, name)


_PORTABLE_DATA_PREFIX = f"agent-plugin-{PLUGIN_DIR}-".lower()


def _is_guarded_name(name: str, targets: _Targets) -> bool:
    """Whether a single path component matches a guarded file/folder name or dynamic portable plugin-data prefix."""
    low = name.lower()
    return low in targets.names() or low.startswith(_PORTABLE_DATA_PREFIX)


def _glob_places(pattern: str, targets: _Targets, disk: _Disk) -> set:
    """What an absolute glob names, read as written and with the links before its first glob character resolved."""
    norm = os.path.normpath(pattern)
    parts = norm.split("/")
    first_glob = next((idx for idx, p in enumerate(parts) if shelltext.GLOB_CHARS.intersection(p)), len(parts))
    spellings = {norm.lower()}
    if first_glob > 1:
        rest = "/".join(parts[first_glob:])
        spellings |= {os.path.normpath(os.path.join(v, rest)).lower()
                      for v in disk.variants("/".join(parts[:first_glob]))}
    return set().union(*(targets.glob(s) for s in spellings))


_CODE_DEV_TOOLS = frozenset({"git", "make", "npm", "pip", "pip3"})


def _safe_single_file_copy_or_move(pname: str, args: list, targets: _Targets) -> bool:
    """Whether a lone flagless `cp`/`mv` moves/copies only plain, non-guarded filenames (e.g. `cp report.md ~`).
    Any option flag (`--rec`, `--arch`, `-r`, `--target-dir`), glob, brace, dot/dir entry, or guarded name fails
    closed."""
    if pname not in ("cp", "mv") or len(args) < 2:
        return False
    if any(a.startswith("-") or "{" in a or "}" in a for a in args):
        return False
    for src in args[:-1]:
        if not src or src.startswith(("~", "$")) or shelltext.GLOB_CHARS.intersection(src):
            return False
        if src in (".", "..") or src.endswith(("/", "/.", "/..")):
            return False
        if _is_guarded_name(os.path.basename(src), targets):
            return False
    return True


def _shell_holder_words(text: str, written: Optional[str], home: Path, user_home: str, targets: _Targets,
                        *, workdir: Any = None, moves: bool = False) -> "tuple[Optional[set], Optional[set]]":
    """Normalized path words of a shell command that may touch (home_holders, code_only_holders); None means
    every word counts. Pure reader parts and `mkdir` are skipped only when no pipe, redirect or assignment can
    pass their output to a non-reader. Bare `~`/`$HOME`/`<user_home>` and profile parents (`home_holders`) are
    NEVER exempted for replacing or dev tools; only flagless single-file `cp`/`mv` of plain non-guarded files
    without `workdir`, folder moves or settings hints is exempted. Code-only checkout holders remain quiet for
    dev tools (and `rsync` sources with known flags) only without `workdir`, folder moves or settings hints."""
    has_hints = any(h in shelltext.normalized(text).translate(shelltext.QUOTES).lower() for h in _HINTS)
    strict = bool(workdir or moves or has_hints)
    if written is not None:
        if not strict:
            cmds = shelltext.pipeline(text, allow_stdin=False)
            if cmds and len(cmds) == 1 and _safe_single_file_copy_or_move(
                cmds[0][0].rpartition("/")[2], cmds[0][1:], targets
            ):
                return set(), set()
        return None, None
    stripped = shelltext.strip_comments(text)
    if stripped is None or "$(" in stripped or "`" in stripped or not shelltext.names_readable(text, scripts=False):
        return None, None
    cmds = shelltext.pipeline(text, allow_stdin=False)
    if cmds is None:
        return None, None
    risky_home, risky_code = [], []
    for part in cmds:
        pname = part[0].rpartition("/")[2]
        if (pname != "cd" and shelltext.part_reads(part)) or pname == "mkdir":
            continue
        if not strict and _safe_single_file_copy_or_move(pname, part[1:], targets):
            continue
        joined = " ".join(part)
        risky_home.append(joined)
        if not strict and pname == "rsync":
            rplain = shelltext.rsync_args(part[1:])
            if rplain is not None:
                risky_code.append(rplain[-1])
                continue
        if strict or pname not in _CODE_DEV_TOOLS:
            risky_code.append(joined)
    unsafe_flow = bool(shelltext.ASSIGNMENT_RE.search(stripped) or shelltext.SINGLE_PIPE_RE.search(stripped))

    def words_of(risky: list) -> Optional[set]:
        if risky and (unsafe_flow or any("$" in s or "!*" in s for s in risky)):
            return None
        return {os.path.normpath(w) for w in shelltext.named_words(" ".join(risky), home, user_home)}

    return words_of(risky_home), words_of(risky_code)


def _named_once(text: str, home: Optional[Path], workdir: Any, user_home: str, session: Any = None,
                shell: bool = False, *, targets: Optional[_Targets] = None,
                norm_shell: Optional[str] = None, readable: Optional[bool] = None,
                moves: Optional[bool] = None, written: Any = _UNSET,
                replaced_info: Optional[tuple] = None) -> "set[Hit]":
    """What of this profile a command or script names: hits of the kinds "code", "data", "settings" and "holder".

    A shell command counts for what it replaces (shelltext.replaced), for every guarded file/data/code place it names
    (globs, braces and symlink prefixes included), and for any holder folder named by a non-exempted part.
    A known start folder is exact: a relative word means start/word. Every absolute word is a folder too
    (`git -C`, `cd`), so a relative word is also read against each. An unknown start folder may be the profile,
    so a relative name the settings path ends with counts, and so does a relative path into the plugin's data
    folder. A relative path into the plugin's code from an unknown folder does not: that is every test run and
    `git add` of a checkout of this plugin. The folder the call itself names to work in (its `workdir`, a
    leading `cd`) is no holder when named again: a command may work in the profile folder without touching what
    the guard watches. The session's folder only places relative names. ``session`` may be a single folder (or
    None) or a collection of candidate folders so the command itself is analysed only once."""
    if norm_shell is None:
        norm_shell = shelltext.normalized(text) if shell else text
    flat = norm_shell.translate(shelltext.QUOTES)
    if home is None:  # any profile's
        low = flat.lower()
        kind = ("code" if str(PLUGIN_ROOT).lower() in low else "data" if any(f in low for f in _DATA_FOLDERS)
                else "settings" if any(n in low for n in _SETTINGS_FILES) else None)
        return {Hit(kind, "", "")} if kind else set()
    home = Path(home)
    if targets is None:
        targets = _Targets(home)
    if readable is None:
        # a hidden `cd` (`c\d`, `'c'd`): start unknown
        readable = not shell or shelltext.names_readable(text, scripts=False)
    if moves is None:
        moves = bool(shelltext.MOVE_RE.search(norm_shell))
    if written is _UNSET:
        written = shelltext.written_only(text, _HINTS) if shell else None
    sess_list = list(session) if isinstance(session, (list, tuple, set, frozenset)) else [session]

    # Resolve start folders across all candidate session folders without re-parsing the command (R28-6).
    stripped_ok = (not moves and shelltext.strip_comments(text) is not None) if readable else False
    wd_fallback = ""
    if workdir:
        wd_exp = shelltext.tilde(str(workdir), user_home)
        if os.path.isabs(wd_exp):
            wd_fallback = os.path.normpath(wd_exp)
    disk = _Disk()
    any_unknown_start = False
    shell_starts: list = []
    seen_shell_starts: set = set()
    all_owns: set = set()
    at_start_sets: list = []
    seen_at_start: set = set()
    start_variants: set = set()
    for sess in sess_list:
        initial = shelltext.tilde(str(workdir or sess or ""), user_home)
        init_norm = os.path.normpath(initial) if os.path.isabs(initial) else ""
        if readable:
            if not moves:
                if stripped_ok and init_norm:
                    starts = [init_norm]
                    start = init_norm
                    shell_start = init_norm if shell else ""
                else:
                    starts, start, shell_start = [], "", ""
            else:
                starts = shelltext.start_folders(text, workdir or sess, home, user_home)
                start = starts[0] if len(starts) == 1 else ""
                shell_start = (shelltext.start_folder(text, workdir or sess, home, user_home, shelltext.CD_RE)
                               if shell else "")
        else:
            starts, start, shell_start = [], "", ""
        if not starts:
            any_unknown_start = True
        if shell and shell_start not in seen_shell_starts:
            seen_shell_starts.add(shell_start)
            shell_starts.append(shell_start)
        own = start if (workdir or moves) else ""  # the folder the call names to work in
        if own:
            all_owns.add(own)
            sp_key = frozenset(v.lower() for v in disk.variants(own))
        else:
            sp_key = frozenset()
        if sp_key not in seen_at_start:
            seen_at_start.add(sp_key)
            at_start_sets.append(sp_key)
        for s in starts:
            start_variants |= disk.variants(s)
        if init_norm:
            start_variants |= disk.variants(init_norm)

    found = _replaced_hits(text, home, user_home, shell_starts, targets, disk, replaced_info) if shell else set()
    effective_text = written if written is not None else text
    effective_flat = written.translate(shelltext.QUOTES) if written is not None else flat
    exp_flat = shelltext.expand_vars(effective_flat, home, user_home) if "$" in effective_flat else effective_flat
    base_words = shelltext.path_words(exp_flat, user_home)
    # R28-5 + R29-1: keep wd_fallback in words so plugin code/data workdirs still ask on unreadable commands
    # (heredocs), without adding wd_fallback to at_start_sets (which would exempt holder dirs named in text).
    wd_words = {wd_fallback} if wd_fallback else set()
    words = base_words | all_owns | wd_words
    plain = {w for w in words if not shelltext.GLOB_CHARS.intersection(w)}
    variants = {w: disk.variants(w) for w in plain if os.path.isabs(w)}
    globs = words - plain
    relative = [w for w in plain if w not in variants and _may_be_guarded(w)]
    if not globs and not variants and not relative:
        return found
    home_holder_words, code_holder_words = (
        _shell_holder_words(text, written, home, user_home, targets, workdir=workdir, moves=moves)
        if shell else (None, None)
    )
    base_named_folders = set().union(*(variants[w] for w in base_words if w in variants))
    own_named_folders = set().union(*(variants[w] for w in all_owns if w in variants))
    folders = base_named_folders | own_named_folders | start_variants
    code_only_holders = targets.holders - targets.home_holders

    # A folder only `mkdir` names is made, not replaced (`mkdir -p $HERMES_HOME/plugins` before linking another
    # plugin). Named by any other part of the command too, it counts.
    only_made: set = set()
    if shell and "mkdir" in effective_text:
        made: dict = {}
        for part in shelltext.pipeline(effective_text) or []:
            for arg in part[1:]:
                key = os.path.normpath(shelltext.expand(arg, home, user_home)).lower()
                made[key] = made.get(key, True) and part[0].rpartition("/")[2] == "mkdir"
        only_made = {k for k, v in made.items() if v}

    def holder(spellings: set, allow_home: bool, allow_code: bool, own_exempt: Optional[frozenset] = None) -> set:
        if spellings & only_made:
            return set()
        if own_exempt is not None:
            if spellings & own_exempt:
                return set()
        elif at_start_sets and all(spellings & s for s in at_start_sets):
            return set()
        return {targets.hit("holder", s) for s in spellings
                if (allow_home and s in targets.home_holders) or (allow_code and s in code_only_holders)}

    own_folder_exempts = [(v, frozenset(x.lower() for x in variants[o]))
                          for o in all_owns if o in variants for v in variants[o]]

    def allowed(word: str) -> "tuple[bool, bool]":
        norm_word = os.path.normpath(word)
        return (home_holder_words is None or norm_word in home_holder_words,
                code_holder_words is None or norm_word in code_holder_words)

    glob_places = [(word, word) for word in globs if os.path.isabs(word)]
    for word, place in itertools.chain(glob_places, disk.meeting(
            [w for w in globs if not os.path.isabs(w)], folders, targets)):
        found |= _hits((hit for hit in _glob_places(place, targets, disk)
                        if hit[0] != "holder" or any(allowed(word))), word)
    for word, spelled in variants.items():
        found |= _hits(_kept_at(word, targets, disk), word)
        if word in base_words:
            found |= _hits(holder({v.lower() for v in spelled}, *allowed(word)), word)
    for word, place in disk.meeting(relative, folders, targets):
        found |= _hits(_kept_at(place, targets, disk), word)
    for word, place in disk.meeting(relative, base_named_folders, targets):
        found |= _hits(holder({v.lower() for v in disk.variants(place)}, *allowed(word)), word)
    for folder, exempt in own_folder_exempts:
        for word, place in disk.meeting(relative, [folder], targets):
            found |= _hits(holder({v.lower() for v in disk.variants(place)}, *allowed(word), own_exempt=exempt), word)
    if any_unknown_start:  # the start folder may be the profile
        for word in itertools.chain(relative, (w for w in globs if not os.path.isabs(w))):
            tail = "/" + os.path.normpath(word).lower().replace("../", "")
            found |= {Hit("settings", targets.shown[f], word, sure=False) for f in targets.files
                      if (f.endswith(tail) if word in plain else _fits(f, "*" + tail))}
            if word in plain and _relative_data(word):
                found.add(Hit(*targets.hit("data", os.path.normpath(word)), word, sure=False))
    return found


def _may_be_guarded(word: str) -> bool:
    """Whether a relative word looks like a settings file, the plugin's code or data, or a folder above them."""
    low = os.path.normpath(word).lower()
    return (os.path.basename(low) in _SETTINGS_FILES or PLUGIN_DIR in low or PLUGIN_ROOT.name.lower() in low
            or low.split("/", 1)[0] in ("plugin-data", "plugins") or set(low.split("/")) <= {".", ".."})


def _kept_at(place: str, targets: _Targets, disk: _Disk) -> set:
    """The settings file, code or data an absolute path names."""
    kept = targets.kept(disk.variants(place))
    if ".." not in place.split("/"):
        return kept
    # `..` after a link leads elsewhere than its text says: a path that starts in the code counts as code
    is_code = targets.is_code({str(Path(place)), disk.real(place)})
    return kept - {targets.hit("code")} | ({targets.hit("code")} if is_code else set())


def _replaced_hits(command: str, home: Path, user_home: str, shell_starts: list, targets: _Targets, disk: _Disk,
                   replaced_info: tuple) -> set:
    """What the places a shell command replaces are (shelltext.replaced), relative ones read in each of the shell's
    possible start folders (`tar -C rel` too), or in each folder the command names when one is unknown."""
    replaced, here = replaced_info

    def at(place: str) -> set:
        place = os.path.normpath(place)
        if shelltext.GLOB_CHARS.intersection(place):
            return targets.glob(place.lower())
        return targets.at(disk.variants(place) if os.path.isabs(place) else _variants(Path(place)))

    def is_folder(word: str, place: str) -> bool:
        return word.endswith("/") or os.path.isdir(os.path.normpath(place))

    found = set()
    if here:
        for start in filter(None, shell_starts):
            found |= _hits(at(start), start)
    if not replaced:
        return found
    bases = {start for start in shell_starts if start}
    if "" in shell_starts:
        bases |= {w for w in shelltext.named_words(command, home, user_home)
                  if os.path.isabs(w) and not shelltext.GLOB_CHARS.intersection(w)}
    into: dict = {}  # each word -> the entries written into the place it names, None for the place as a whole
    for raw_word, names in replaced:
        word = shelltext.expand(raw_word, home, user_home)
        if isinstance(names, shelltext.OnlyNamed):  # `find -name x -delete` spares every other name
            if not any(fnmatch.fnmatchcase(n, pattern) for n in targets.names() for pattern in names):
                continue
            names = None
        into.setdefault(word, set()).update([None] if names is None else names)
    absolute = [word for word in into if os.path.isabs(word)]
    relative = [word for word in into if not os.path.isabs(word)]
    for word, place in itertools.chain(zip(absolute, absolute), disk.meeting(relative, bases, targets)):
        whole = None in into[word] or not is_folder(word, place)
        found |= _hits((hit for hit in at(place) if whole or hit[0] in ("code", "data")), word)
    for word in absolute:
        if is_folder(word, word):
            for _, place in disk.meeting(into[word] - {None}, [os.path.normpath(word)], targets):
                found |= _hits(at(place), word)
    inside: dict = {}  # word/entry -> the words that give it, as only a folder has entries (`cp x to/`, `cp x to`)
    for word in relative:
        for entry in into[word] - {None}:
            inside.setdefault(os.path.join(word, entry), []).append(word)
    for name, place in disk.meeting(inside, bases, targets):
        for word in inside[name]:
            if is_folder(word, place[:-len(name)] + word):
                found |= _hits(at(place), word)
    return found


def _settings_keys_named(lowered: str, tool_name: str) -> list:
    """The settings keys a text names. In a shell command a settings key alone is only a word (a commit message, a
    grep). It counts beside the name of a settings file. In code it counts alone, as code is never judged a reader."""
    if tool_name == "terminal" and not any(name in lowered for name in _SETTINGS_FILES):
        return []
    return [key for key in _SETTINGS_KEYS if key in lowered]


def _hermes_changes_here(text: str, home: Optional[Path]) -> list:
    """What each `hermes` call in the text does that changes this profile's settings or this plugin (`config set`):
    `-p <another profile>`, a plugins verb on another plugin and a tools verb on another platform do not."""
    lowered, out = text.lower(), []
    if "hermes" not in lowered or not _HERMES_VERB_RE.search(lowered):
        return out
    here = profile.current_name(home) if home is not None else ""
    config: Any = _UNSET
    end = fix = -1  # of the command that is read, and its last `--fix`
    for m in _HERMES_CALL_RE.finditer(lowered):
        if m.group("many"):
            out.append("runs hermes with many flags, which can change this profile's Hermes settings")
            continue
        if m.group("doctor"):
            if m.end() > end:
                end = _COMMAND_END_RE.search(lowered, m.end()).start()
                fix = max((f.start() for f in _DOCTOR_WRITES_RE.finditer(lowered, m.end(), end)), default=-1)
            if fix < m.end():
                continue
        other = _PROFILE_FLAG_RE.search(m.group("flags"))
        if here and other and other.group(1) != here:
            continue
        tools = m.group("tools")
        if tools is not None and not _MENTION_TOOLS_RE.search(tools):
            continue
        args = m.group("plugin")
        if args is not None:
            names = [a for a in args.split() if not a.startswith("-")]
            if args.split()[:1] == ["--help"] or names and not any(PLUGIN_DIR in a for a in names):
                continue
        verb = " ".join(_HERMES_VERB_RE.match(lowered, m.end("flags")).group(1).split())
        if verb in ("config set", "config unset"):
            if config is _UNSET:
                try:
                    config = profile.read_config(home) if home is not None else None
                except Exception:
                    config = None
            out.append(f"runs hermes {verb} on {_setting_changed(text, m.end(), config)}")
        else:
            out.append(f"runs hermes {verb}, which can change this profile's Hermes settings")
    return out


def _setting_changed(text: str, pos: int, config: Optional[dict]) -> str:
    """The setting that the `hermes config set` or `unset` whose arguments start at ``pos`` changes. Its name is shown
    only when this module or the profile's config knows it, and of the new value only whether it is on or off: neither
    can then carry a secret into the prompt. ``config`` is None when it could not be read."""
    args = []
    while len(args) < 2 and (m := _SETTING_ARGS_RE.match(text, pos)):
        pos = m.end()
        if not m.group(1).startswith("-"):
            args.append(m.group(1).translate(shelltext.QUOTES))
    name = args[0] if args and _SETTING_NAME_RE.fullmatch(args[0]) else ""
    several = bool(args) and shellwords.MANY in args[0]  # then the word after it need not be the value
    value = f" (new value: {args[1]})" if len(args) > 1 and args[1] in _SHOWN_VALUES and not several else ""
    own = f"plugins.entries.{PLUGIN_DIR}.settings."
    if name in _SETTINGS_KEYS or (name.startswith(own) and name[len(own):] in settings.DEFAULTS):
        return f"the setting {name}{value}"
    known: Any = config
    for part in name.split("."):
        if not name or config is None or isinstance(known, list):
            return f"a setting Forgebrücke cannot name{value}"
        if not isinstance(known, dict) or part not in known:
            under = next((f" under {key}" for key in _SETTINGS_KEYS if name.startswith(f"{key}.")), "")
            return f"a setting{under} that is not in this profile's config yet{value}"
        known = known[part]
    return f"the setting {name}{value}"


# What a call to the page's own routes does, by the route's name.
_ROUTES = {
    "setting": "saves a Forgebrücke setting through its page's route",
    "merge": "merges a pull request through Forgebrücke's page route, with your own token",
    "comment": "posts a comment as you through Forgebrücke's page route, with your own token",
    "park": "parks a pull request on Forgebrücke's desk through its page route",
    "unpark": "brings a parked pull request back through Forgebrücke's page route",
    "reviewer-profile": "creates a reviewer profile through Forgebrücke's page route",
    "reload-tokens": "reloads Forgebrücke's tokens through Forgebrücke's page route",
}


_KINDS = ("code", "data", "settings", "holder")
_MAX_SAID = 5  # guarded places the prompt names


def _said(parts: list) -> Optional[str]:
    """The words after "This call" for ``(what happens, hit)`` pairs, or plain sentences instead of a pair. The first
    _MAX_SAID are written out, those with the same thing happening to them together; the rest are counted."""
    plain = list(dict.fromkeys(p for p in parts if isinstance(p, str)))
    pairs = [p for p in parts if not isinstance(p, str)]
    sure = {(how, hit.kind, hit.place) for how, hit in pairs if hit.sure}
    told = list(dict.fromkeys(
        (how, hit.kind == "holder", hit.sure, _place_said(hit))
        for how, hit in sorted(pairs, key=lambda p: (_KINDS.index(p[1].kind), not p[1].sure, p[1].place))
        if hit.sure or (how, hit.kind, hit.place) not in sure))
    more = len(told) + len(plain) - _MAX_SAID
    told = told[:max(_MAX_SAID - len(plain), 1)]
    groups: dict = {}
    for how, holder, certain, place in told:
        groups.setdefault((how, holder, certain), []).append(place)
    out = []
    for (how, holder, certain), places in groups.items():
        holds = f", which hold{'s' if len(places) == 1 else ''} Forgebrücke's settings, data or code" if holder else ""
        out.append(f"{how} {'' if certain else 'what may be '}{_joined(places)}{holds}"
                   + ("" if certain else " (Forgebrücke cannot tell which folder this starts in)"))
    out += plain[:_MAX_SAID - len(told)]
    return ". It also ".join(out) + (f", and {more} more" if more > 0 else "") if out else None


def _joined(names: list) -> str:
    return " and ".join(filter(None, (", ".join(names[:-1]), names[-1])))


def _place_said(hit: Hit) -> str:
    if hit.kind in ("code", "data"):
        return f"Forgebrücke's own {hit.kind}" + (f" in {hit.place}" if hit.place else "")
    return hit.place or "a profile's config.yaml or .env"


def _how_used(command: str, hits: list, home: Path, starts: list) -> list:
    """``(what happens, hit)`` for the hits of a shell command: which programs are given its word, or that output is
    redirected into it. ``starts`` are the folders the call may start in."""
    user_homes, used = _user_homes(home), {}
    words = {os.path.normpath(h.word) for h in hits}
    for use, name, args in shelltext.uses(command):
        for word in words.intersection(os.path.normpath(w) for user_home in user_homes
                                       for w in shelltext.named_words(" ".join(args), home, user_home)):
            used.setdefault(word, {}).setdefault(use, {})[name] = None
    starts_at = {os.path.normpath(shelltext.tilde(str(s), user_home)) for s in starts if s for user_home in user_homes}
    out = []
    for hit in hits:
        word = os.path.normpath(hit.word)
        uses = {use: [n or "a command" for n in names if n != "cd"] for use, names in used.get(word, {}).items()}
        hows = [phrase.format(_joined(uses[use]))
                for use, phrase in (("write", "runs {} on"), ("redirect", "redirects output into")) if uses.get(use)]
        if not hows and uses.get("read"):
            hows = [f"can write, and runs {_joined(uses['read'])} on"]
        if not hows:
            hows = ["runs a command in" if uses or word in starts_at else "runs a command that names"]
        out += [(how, hit) for how in hows]
    return out


class SessionFolders:
    """Where a session's next call starts when it names no ``workdir``: Hermes runs each terminal command, script and
    relative file path in the session's recorded folder, which every earlier `cd` moves. The plugin can read only
    the folder the session started in (``ctx.session_cwd()``), so this follows the session's own terminal calls:
    after `cd <folder>` into a folder that exists the next call starts there, after one that may have failed in
    either folder; after a change of folder it cannot follow, the start is unknown and relative names count as the
    profile's. A session first seen after a plugin reload
    starts from the recorded folder again."""

    LIMIT = 512
    # Every later relative name is checked once per folder; past this many the start counts as unknown.
    MAX_FOLDERS = 16

    def __init__(self, declared: Optional[Callable[[], str]] = None) -> None:
        self._declared = declared
        self._seen: dict = {}
        self._lock = threading.Lock()

    def where(self, key: str) -> Optional[frozenset]:
        with self._lock:
            if key in self._seen:
                return self._seen[key]
        try:
            folder = str(self._declared() or "").strip() if self._declared else ""
        except Exception:
            folder = ""
        return frozenset({os.path.normpath(folder)}) if os.path.isabs(folder) else None

    def forget(self, key: str) -> None:
        """The start of ``key``'s next call is unknown."""
        with self._lock:
            self._seen[key] = None

    def follow(self, key: str, tool_name: str, args: Any, home: Optional[Path]) -> None:
        """Note a terminal call: Hermes moves the session's folder only for a call without a ``workdir``."""
        if tool_name != "terminal" or not isinstance(args, dict) or args.get("workdir") or not key:
            return
        command = str(args.get("command") or "")
        readable = shelltext.names_readable(command)
        if readable and not shelltext.has_outer_cd(command):
            return
        before = self.where(key)
        after: Optional[frozenset] = None
        if readable and before is not None and home is not None:
            moves = {(folder, tuple(shelltext.start_folders(command, folder, Path(home), user_home, shelltext.CD_RE)))
                     for folder in before for user_home in _user_homes(home)}
            if all(targets for _, targets in moves):
                # a single `cd` into a folder that exists and may be entered does not fail; after another
                # the shell may have stayed
                out: set = set()
                for folder, targets in moves:
                    if len(targets) == 1 and os.path.isdir(targets[0]) and os.access(targets[0], os.X_OK):
                        out.add(targets[0])
                    else:
                        # a `cd` into what is no folder fails and the shell stays in ``folder``
                        out.add(folder)
                        out.update(t for t in targets if os.path.isdir(t))
                after = frozenset(out) if len(out) <= self.MAX_FOLDERS else None
        with self._lock:
            self._seen.pop(key, None)
            self._seen[key] = after
            while len(self._seen) > self.LIMIT:
                self._seen.pop(next(iter(self._seen)))


# A file line of a patch text, read as Hermes' parser reads it (tools/builtin/files/v4a.py): at the start of a line,
# with any or no space after the stars and the colon.
_PATCH_HEADER_RE = re.compile(r"^\*\*\*\s*(Update|Add|Delete|Move)\s+File:(.*)", re.MULTILINE)
_UNREAD_PATCH = "has a file line in its patch that Forgebrücke cannot read"
_MAX_EDITED = 10_000  # places looked up on the disk for one patch; a call with more asks
# What happens to a settings file, and to the code or the data when it is a file in there.
_EDITS = {"edit": ("edits", "edits"), "Update": ("edits", "edits"), "Add": ("creates", "adds a file to"),
          "Delete": ("deletes", "deletes a file from"), "from": ("moves away", "moves a file out of"),
          "to": ("moves a file to", "moves a file into")}

# A call as a list of words in code: ["hermes", "plugins", "disable", ...]
_LISTED_CALL_RE = re.compile(r"""["'](?:[^"'\s]*/)?hermes["'](?:\s*,\s*["'][^"'\n]*["'])+""", re.I)


def settings_touch(tool_name: str, args: Any, home: Optional[Path], *,
                   cwds: Optional[frozenset] = None) -> Optional[str]:
    """What a tool call would change in this profile's guardrails, as the words after "This call", or None. A heuristic
    over the call's text: it catches the direct routes (editing config.yaml or .env, `hermes config set`, toggling the
    plugin), not a determined script, which is why Hermes' own approvals stay on for the shell. ``cwds`` are the folders
    a call without a ``workdir`` may start in (``SessionFolders``); None when unknown."""
    if tool_name not in GUARDED_TOOLS or not isinstance(args, dict):
        return None
    if tool_name in ("write_file", "patch"):
        files = [("edit", str(args["path"]))] if args.get("path") else []
        text = args.get("patch") if tool_name == "patch" else None
        said: list = []
        if text and not (isinstance(text, str) and text.isspace()):
            named, unread = _patch_files(text) if isinstance(text, str) else ([], False)
            if not named and not unread:
                return "carries a patch that names no file Forgebrücke can read"
            files += named
            said += [_UNREAD_PATCH] if unread else []
        paths = {(op, Path(shelltext.tilde(file, user_home))) for op, file in files for user_home in _user_homes(home)}
        places = sorted({(op, place, path.is_absolute() or len(cwds or ()) < 2) for op, path in paths for place in (
            [path] if path.is_absolute() or not cwds else [Path(c) / path for c in cwds])})
        if len(places) > _MAX_EDITED:
            return f"edits more files than Forgebrücke can check ({len(files)})"
        targets, disk = _Targets(Path(home)) if home is not None else None, _Disk()
        for op, place, sure in places:
            said += [(_EDITS[op][hit.kind in ("code", "data")], hit._replace(sure=hit.sure and sure))
                     for hit in _file_hits(place, home, targets, disk)]
            if op != "edit" and place.is_absolute() and _reads_like_a_header(op, disk.variants(str(place))):
                said.append(_UNREAD_PATCH)
        return _said(said)
    text = str(args.get("command") or args.get("code") or "")
    workdir = args.get("workdir") if tool_name == "terminal" else None
    shell = tool_name == "terminal"
    if shell and shelltext.only_reads(text):
        return None
    written = shelltext.written_only(text, _HINTS) if shell else None
    judged = text if written is None else written
    lines, unreadable = [], False
    if shell and written is None:
        try:
            joined, lines, unreadable = shellwords.read(text, PLUGIN_DIR)
        except shellwords.TooMuch:
            joined, unreadable = text.replace("\\\n", ""), True
    else:
        joined = judged.replace("\\\n", "").replace("\\\\\\n", "")  # as written, and as a string in code spells it
    lines = [*lines, *(" ".join(w.replace(" ", "\ue020") for w in re.findall(r"""["']([^"'\n]*)["']""", m.group())) for m in _LISTED_CALL_RE.finditer(judged))]
    lowered = "\n".join(dict.fromkeys((judged, joined, *lines))).lower()
    sessions = sorted(cwds) if cwds and not workdir else [None]
    hits = _named(text, home, workdir, shell=shell, sessions=sessions, written=written)
    said = (_how_used(text, hits, Path(home), [workdir, *sessions]) if shell and hits and home is not None else
            [("runs a command that names" if shell else "runs Python code that names", hit) for hit in hits])
    by_hermes = _hermes_changes_here(judged, home) or _hermes_changes_here(joined, home)
    as_run = _hermes_changes_here(" ;\n".join(lines), home)
    by_hermes = as_run + [call for call in by_hermes if call not in as_run]
    if unreadable:
        by_hermes.append("runs a hermes command that Forgebrücke cannot read")
    keys = [key for key in _settings_keys_named(lowered, tool_name) if not any(key in line for line in by_hermes)]
    if keys:
        how = "names" if hits else "runs a command that names" if shell else "runs Python code that names"
        said.append(f"{how} the setting{'s' if len(keys) > 1 else ''} {' and '.join(keys)}")
    said += by_hermes
    said += [_ROUTES[name] for name in dict.fromkeys(m.group(1) for m in _PAGE_ROUTE_RE.finditer(lowered))]
    return _said(said)


def _patch_files(text: str) -> "tuple[list, bool]":
    """``(what happens, file)`` for each file line of a V4A patch text, and whether one is not complete on its line.
    Hermes rewrites the text before it reads the patch (_rewrite_v4a_patch_paths_for_host), and there a file line may
    run over the line end."""
    files, unread = [], False
    for header in _PATCH_HEADER_RE.finditer(text):
        op, named = header.group(1), header.group(2).strip()
        arrow = named.find("->", 1) if op == "Move" else -1
        ends = [(op, named)] if op != "Move" else (
            [("from", named[:arrow].strip()), ("to", named[arrow + 2:].strip())] if arrow > 0 else [])
        if ends and all(file for _, file in ends) and "\n" not in header.group():
            files += ends
        else:
            unread = True
    return files, unread


def _reads_like_a_header(op: str, variants: set) -> bool:
    """Hermes writes the resolved path of each file back into the patch text and reads that: a folder named like a
    file line, or like the arrow of a move, would then name another file."""
    return any("\n" in v or (op in ("from", "to") and "->" in v) for v in variants)


def _file_hits(path: Path, home: Optional[Path], targets: Optional[_Targets], disk: _Disk) -> list:
    """What of this profile a file tool's write to ``path`` would change. ``targets`` are those of ``home``."""
    if targets and path.is_absolute():
        return [Hit(kind, place, "") for kind, place in _kept_at(str(path), targets, disk)]
    # any profile's, or relative to a folder this hook cannot see: fail closed
    sure = path.is_absolute()
    is_code = (any(v == str(PLUGIN_ROOT) or v.startswith(f"{PLUGIN_ROOT}/") for v in _variants(path)) if sure
               else f"plugins/{PLUGIN_DIR}/" in f"{path.as_posix()}/")
    data = next((v for v in sorted(_spellings(path)) if any(folder in v for folder in _DATA_FOLDERS)), None)
    hits = [("code", "")] if is_code else []
    hits += [("data", "")] if data else []
    if path.name in _SETTINGS_FILES:
        hits.append(("settings", str(Path(home) / path.name) if home is not None else ""))
    return [Hit(*(targets.hit(kind, data or "") if targets and kind != "settings" else (kind, place)), "", sure)
            for kind, place in hits]
