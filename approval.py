"""The agent lane for writes: Hermes' approval gate, one-use tickets, and the unattended refusal.

Three lanes: the user's click (the desk), the agent's tool call (this module), unattended runs
(refused here until a flow names a write for its stage).

The ``pre_tool_call`` hook either blocks with a sentence, or returns Hermes' public directive
``{"action": "approve", "message", "rule_key"}`` so Hermes asks the human with the plan's text. The
plugin never approves anything itself. Hermes skips a hook that raises, so the hook leaves a
one-use ticket for exactly the plan it sent to the gate, and the handler refuses a call without
one. A denied or timed-out approval revokes the ticket (``post_approval_response``). With
``dry_run`` on, the hook lets the call through without asking and the handler only previews.

Restated from Hermes' own rule (not a public import): a run is unattended when it is a cron job, a
single-query ``hermes chat -q``/``-z`` run, or a session on the webhook, msgraph_webhook or api_server
surface, or on this plugin's own mention channel. Inside Hermes' plugin host (``plugins.isolation:
host``) the process environment is the host's, so a command-line surface counts as unattended there.
When Hermes cannot say whether a turn is a single-query one, writes are refused. ``hermes -z``
auto-approves inside Hermes' gate, which is why this check runs first.
"""
from __future__ import annotations

import fnmatch
import functools
import hashlib
import importlib
import itertools
import json
import os
import re
import shlex
import stat
import threading
import time
from pathlib import Path
from typing import Any, Callable, Optional

UNATTENDED_PLATFORMS = frozenset({"webhook", "msgraph_webhook", "api_server"})
MENTION_PLATFORM = "forgebruecke"  # the plugin's own channel: a forge user started the turn
REVIEW_SOURCE = "forgebruecke-review"
# flows/runner.py starts each review worker with an ephemeral system prompt that begins with this marker.
# Hermes carries that prompt with the session (agent.session_client_env), so the turn can tell it is a
# worker. The marker only narrows what a turn may read; nobody outside the host can set it.
REVIEW_MARKER = "[forgebruecke-review]"
RULE_PREFIX = "plugin_rule:"  # Hermes' namespace for a plugin rule_key (tools/approval.py)
RULE_NS = "forgebruecke:"


def _mod(name: str):
    return importlib.import_module(f".{name}", __package__ or __name__.rpartition(".")[0])


def _truthy(value: Any) -> bool:
    return str(value or "").strip().lower() in ("1", "true", "yes", "on")


HOST_ONESHOT_SURFACES = frozenset({"", "cli", "oneshot"})  # what a `-z` or `-q` turn reports in the plugin host


class RunContext:
    def __init__(self, cron: bool = False, single_query: bool = False, platform: str = "",
                 unknown: bool = False, chat_id: str = "", source: str = "", *,
                 origin_unknown: bool = False, host_oneshot: bool = False) -> None:
        self.cron, self.single_query, self.platform = cron, single_query, (platform or "").strip().lower()
        self.source = (source or "").strip().lower()
        self.origin_unknown = origin_unknown  # the session's surface could not be read: who started the turn?
        self.version_silent = unknown  # this Hermes does not say whether the turn is a single-query one
        self.unknown = unknown or origin_unknown  # no telling whether a person is present: fail closed
        self.host_oneshot = host_oneshot
        self.chat_id = chat_id or ""

    def lane(self) -> "tuple[str, str]":
        """``(lane, scope_repo)`` for reads (access.py): a mention turn reads only its thread's repo."""
        if self.source == REVIEW_SOURCE or self.origin_unknown:
            return "mention", ""  # no thread repo, so the turn reads nothing (load_access refuses)
        if self.platform == MENTION_PLATFORM:
            return "mention", _mod("access").thread_repo(self.chat_id)
        return "agent", ""

    def unattended_reason(self) -> Optional[str]:
        if self.origin_unknown:
            return "Forgebrücke cannot tell whether a person is present (it cannot read who started this turn)"
        if self.version_silent:
            return ("Forgebrücke cannot tell whether a person is present: this Hermes version does not say, so "
                    "writes are refused (update Forgebrücke)")
        if self.host_oneshot:
            return ("this turn runs in Hermes' plugin host from the command line, where Forgebrücke cannot see "
                    "whether a person is present (plugins.isolation: in_process brings the approval card back)")
        if self.cron:
            return "this is a cron job"
        if self.single_query:
            return "this is a single-query run (hermes chat -q or -z)"
        if self.source == REVIEW_SOURCE:
            return "this turn is a Forgebrücke review worker"
        if self.platform in UNATTENDED_PLATFORMS:
            return f"this session runs on the unattended {self.platform} surface"
        if self.platform == MENTION_PLATFORM:
            return ("this turn answers a Forgejo mention, where the answer itself is the only write "
                    "(say in the answer what should change)")
        return None


def _session_env(name: str) -> str:
    try:
        from gateway.session_context import get_session_env
        return get_session_env(name, "") or ""
    except Exception:
        import os
        return os.environ.get(name, "") or ""


def _review_worker() -> bool:
    try:
        from agent.session_client_env import session_env
        prompt = session_env("HERMES_EPHEMERAL_SYSTEM_PROMPT", "") or ""
    except Exception:
        import os
        prompt = os.environ.get("HERMES_EPHEMERAL_SYSTEM_PROMPT", "") or ""
    return prompt.lstrip().startswith(REVIEW_MARKER)


def _finite_turn() -> Optional[bool]:
    """True on a gateway-admitted ``chat -q``/``-z`` turn; None when the marker cannot be read.

    If it moves, writes are refused rather than left to Hermes' gate, which auto-approves single-query runs."""
    try:
        # Private on purpose: Hermes 0.23.1 has no public signal for a gateway-admitted `chat -q`/`-z` turn.
        from gateway.session_finite import finite_turn_required
    except ImportError:
        return None
    try:
        return finite_turn_required() is True
    except Exception:
        return None


def run_context_from(ctx) -> RunContext:
    cron = False
    try:
        cron = ctx.current_cron_execution() is not None
    except Exception:
        pass
    cron = cron or _truthy(_session_env("HERMES_CRON_SESSION"))
    finite = _finite_turn()
    single = bool(finite) or _truthy(_session_env("HERMES_SINGLE_QUERY_SESSION"))
    origin_unknown = False
    surface: Optional[str] = None
    try:
        surface = str(ctx.session_surface() or "").strip().lower()
        platform = surface or _session_env("HERMES_SESSION_PLATFORM")
    except Exception:
        platform = _session_env("HERMES_SESSION_PLATFORM")
        origin_unknown = not platform
    # In the plugin host the environment is the host's: only the surface ctx forwards tells a `-z` turn apart.
    in_host = os.environ.get("HERMES_PLUGIN_HOST_PROCESS") == "1"
    host_oneshot = in_host and (surface is None or surface in HOST_ONESHOT_SURFACES)
    return RunContext(cron, single, platform, unknown=finite is None, chat_id=_session_env("HERMES_SESSION_CHAT_ID"),
                      source=REVIEW_SOURCE if _review_worker() else _session_env("HERMES_SESSION_SOURCE"),
                      origin_unknown=origin_unknown, host_oneshot=host_oneshot)


class ApprovalTickets:
    APPROVED_CHOICES = frozenset({"once", "session", "always"})

    def __init__(self, ttl_s: float = 900.0, clock: Optional[Callable[[], float]] = None) -> None:
        self.ttl_s = ttl_s
        self._clock = clock or time.monotonic
        self._tickets: dict = {}
        self._lock = threading.Lock()

    @staticmethod
    def key(tool: str, session_id: Any, args: Any) -> str:
        material = json.dumps({"t": tool, "s": str(session_id or ""), "a": args if isinstance(args, dict) else {}},
                              sort_keys=True, default=str)
        return hashlib.sha256(material.encode("utf-8", errors="surrogatepass")).hexdigest()

    def revoke(self, key: str) -> None:
        with self._lock:
            self._tickets.pop(key, None)

    def revoke_rule(self, rule_key: str) -> int:
        with self._lock:
            dropped = 0
            for key in list(self._tickets):
                kept = [t for t in self._tickets[key] if t[2] != rule_key]
                dropped += len(self._tickets[key]) - len(kept)
                if kept:
                    self._tickets[key] = kept
                else:
                    del self._tickets[key]
            return dropped

    def issue(self, key: str, signature: tuple, rule_key: str) -> None:
        with self._lock:
            self._tickets.setdefault(key, []).append((self._clock(), signature, rule_key))

    def take(self, key: str) -> Optional[tuple]:
        with self._lock:
            now = self._clock()
            live = [t for t in self._tickets.get(key, []) if now - t[0] <= self.ttl_s]
            if not live:
                self._tickets.pop(key, None)
                return None
            ticket = live.pop(0)
            if live:
                self._tickets[key] = live
            else:
                self._tickets.pop(key, None)
            return ticket[1]


TICKETS = ApprovalTickets()


def _refusal(code: str, message: str, setting: str = "") -> dict:
    out = {"ok": False, "error": code, "message": message, "sent": False}
    if setting:
        out["setting"] = setting
    return out


def precheck(run: RunContext) -> Optional[dict]:
    reason = run.unattended_reason()
    if reason:
        return _refusal("unattended", f"A write needs a person to approve it, and {reason}. Nothing was sent. "
                                      "Reads still work.")
    return None


def _block(body: dict) -> dict:
    text = f"refused ({body['error']}): {body['message']}"
    if body.get("setting"):
        text += f" Setting: {body['setting']}."
    if "Nothing was sent" not in text:
        text += " Nothing was sent to Forgejo."
    return {"action": "block", "message": text}


_STANDING_PLANS = frozenset({("forgejo_flows", "set"), ("forgejo_flows", "resume"), ("forgejo_repos", "preset")})


def make_gate(load_access: Callable[[], Any], run_context: Callable[[], RunContext],
              tickets: ApprovalTickets = TICKETS, extra: Optional[dict] = None):
    """``extra`` maps more tool names to a spec with ``gated(args)``, ``plan(access, args)`` and
    ``execute(access, plan)`` (forgejo_flows' set and resume); they share the one ticket path."""
    write = _mod("tools.write")
    acc = _mod("access")
    extra = extra or {}

    def forgebruecke_write_gate(tool_name: str = "", args: Any = None, session_id: str = "", **_: Any):
        spec = extra.get(tool_name)
        if tool_name not in write.WRITE_TOOLS and (spec is None or not spec.gated(args)):
            return None
        args = args if isinstance(args, dict) else {}
        key = tickets.key(tool_name, session_id, args)
        tickets.revoke(key)  # first, so nothing below can leave an older ticket usable
        refused = precheck(run_context())
        if refused:
            return _block(refused)
        try:
            access = load_access()
            p = spec.plan(access, args) if spec is not None else write.plan(access, tool_name, args)
        except acc.Refusal as r:
            return _block(r.to_dict())
        except _mod("client").ForgejoError as e:
            return _block(_refusal(e.kind, e.message))
        except ValueError as e:  # a flow file that does not parse
            return _block(_refusal("bad_args", str(e)))
        except Exception as e:  # fail closed
            return _block(_refusal("internal", type(e).__name__))
        if access.settings.dry_run:
            return None  # the handler previews; nothing to approve
        # "Always" in Hermes covers every later call with this key, so the key names the action too. A flow and
        # a protection preset decide what runs unattended later, so their key also names the plan itself.
        action = p.extra.get("action")
        rule_key = f"{RULE_NS}{tool_name}:{action}:{p.repo}" if action else f"{RULE_NS}{tool_name}:{p.repo}"
        if (tool_name, action) in _STANDING_PLANS:
            plan = json.dumps({"extra": p.extra, "text": p.preview}, sort_keys=True, default=str)
            rule_key += ":" + hashlib.sha256(plan.encode("utf-8", errors="surrogatepass")).hexdigest()[:12]
        tickets.issue(key, p.signature(), rule_key)
        return {"action": "approve", "message": p.approval_text("Hermes' account"),
                "rule_key": rule_key}

    return forgebruecke_write_gate


def make_observer(tickets: ApprovalTickets = TICKETS):
    def forgebruecke_approval_observer(pattern_key: str = "", choice: Any = None, **_: Any) -> None:
        rule = str(pattern_key or "")
        rule = rule[len(RULE_PREFIX):] if rule.startswith(RULE_PREFIX) else rule
        if rule.startswith(RULE_NS) and str(choice or "") not in ApprovalTickets.APPROVED_CHOICES:
            tickets.revoke_rule(rule)

    return forgebruecke_approval_observer


def run_write(tool: str, args: dict, session_id: Any, load_access: Callable[[], Any], run: RunContext,
              tickets: ApprovalTickets = TICKETS, spec: Any = None) -> dict:
    """The handler body: only a plan the gate sent to Hermes' approval runs, re-planned and compared."""
    write = _mod("tools.write")
    acc = _mod("access")
    key = tickets.key(tool, session_id, args)
    refused = precheck(run)
    if refused:
        tickets.revoke(key)
        return refused
    try:
        access = load_access()
        p = spec.plan(access, args) if spec is not None else write.plan(access, tool, args)
    except acc.Refusal as r:
        tickets.revoke(key)
        return r.to_dict()
    except _mod("client").ForgejoError as e:
        tickets.revoke(key)
        return _refusal(e.kind, e.message)
    except ValueError as e:
        tickets.revoke(key)
        return _refusal("bad_args", str(e))
    if access.settings.dry_run:
        tickets.revoke(key)
        return write.preview(p)
    approved = tickets.take(key)
    if approved is None:
        return _refusal("not_approved", "This call did not pass Forgebrücke's approval hook, so nothing was sent. "
                                        "Writes run only after the user approves them in Hermes.")
    if p.signature() != approved:
        return _refusal("not_approved", "The write changed between the approval and now (Forgejo changed in between); "
                                        "nothing was sent. Ask again.")
    return spec.execute(access, p) if spec is not None else write.execute(access, p)


# --- The agent may not quietly loosen its own guardrails ----------------------------------------------
#
# The guard watches this profile's own settings: its config.yaml and .env, the plugin copy it loaded,
# `hermes` commands that change this profile or this plugin, and the page's route that saves a setting.
# The same names elsewhere (another profile's config, a repo's .env, a checkout of this plugin that is
# not the loaded one, another plugin) are not its business, so a profile that develops code, Forgebrücke
# included, can keep the plugin on.
#
# A shell command is judged in two steps. First: can it write? It cannot when every part of its pipeline is
# a reader (_READERS, _SUBCOMMAND_READERS) without a writing argument and nothing is redirected into a file.
# One part that may write makes the whole command one that may write. Code for execute_code is never a
# reader. Second, only for a command that may write: where do the names in it point (_named)? A relative name
# is read in the folder the call starts in (SessionFolders); when that folder is unknown, it may be the profile.
#
# A folder above a guarded place (a holder: the profile folder, the gateway's HOME, a checkout the profile loads
# the plugin from) counts in two cases. A command replaces it: the folder of `tar -x -C`/`unzip -d`, the target
# of `cp -r` and `rsync`, what `rm`, `mv` or `find -delete` remove (_replaced), or the start folder itself when
# `tar -x` names no folder. Or the command is read the strict way, as the released guard read every command
# with a `workdir`, a change of folder or one of its words (_HINTS: hermes, forgebruecke, plugin-data,
# config.yaml, .env, a settings key): then any holder it names counts. A holder that is only a read source or
# a tool's working folder (`git -C`, `make -C`, `npm --prefix`) in a command without those words does not.

GUARDED_TOOLS = ("write_file", "patch", "terminal", "execute_code")
PLUGIN_DIR = "forgebruecke"
# Hermes names the data folder after the plugin, or `agent-plugin-<name>-<hash>` for a portable plugin.
_DATA_FOLDERS = (f"plugin-data/{PLUGIN_DIR}", f"plugin-data/agent-plugin-{PLUGIN_DIR}-")
_SETTINGS_FILES = ("config.yaml", ".env")
_SETTINGS_KEYS = ("plugins.entries.forgebruecke", "platform_toolsets", "approvals.mode")
# A word of a command that may be a path. `=`, `:`, quotes and brackets end it, so `--env-file=.env` and
# `open('.env')` give `.env`, while `process.env` and `.env.example` stay whole and are other names. Glob
# characters and the comma of a brace list stay in the word; _words expands braces and _named matches globs.
_PATH_WORD_RE = re.compile(r"[\w.~${}/+@%*?,-]+")
_GLOB_CHARS = frozenset("*?[")
_BRACE_RE = re.compile(r"(?<!\$)\{([^{},]*,[^{}]*)\}")
_HARMLESS_REDIRECT_RE = re.compile(r"(?<!\d)\d*>&\d+(?=$|[\s;|&)<>])|(?:(?<!\d)\d*|&)>\s*/dev/null(?=$|[\s;|&)<>])")
# Commands that cannot write a file or execute an arbitrary command regardless of arguments (also safe behind xargs).
_UNCONDITIONAL_READERS = frozenset({
    "cat", "head", "tail", "grep", "egrep", "fgrep",
    "ls", "stat", "wc", "diff", "cmp", "comm", "file", "cd", "pwd", "echo",
    "test", "[", "cut", "tr", "nl", "jq", "du", "printenv",
    "id", "whoami", "uname", "which", "type", "readlink", "realpath", "dirname", "basename",
    "true", "false", "paste", "fold", "fmt", "column", "rev", "tac", "seq",
    "md5sum", "sha1sum", "sha256sum", "shasum", "cksum", "strings", "hexdump", "od",
    "zcat", "gzcat", "bzcat", "xzcat", "zgrep", "ps", "pgrep", "df", "free", "uptime",
})
# None of these can change a file, unless an argument matches the pattern beside the name or _LONG_WRITERS.
_READERS: dict = {
    **dict.fromkeys(_UNCONDITIONAL_READERS),
    "less": re.compile(r"-[a-zA-Z]*[oO].*|\+.*", re.S),
    "rg": None,
    "tree": re.compile(r"-[a-zA-Z]*o.*", re.S),
    "find": re.compile(r"-(?:delete|exec|execdir|ok|okdir|fprint0?|fprintf|fls)"),
    "sort": re.compile(r"-[a-zA-Z]*o.*", re.S),
    "uniq": re.compile(r"[^-].*", re.S),  # reads only as a filter: a second file name would be its output
    "sed": re.compile(r"-[a-zA-Z]*[if].*|.*(?:^|[^\w.-])[wWe](?:\s+\S|$).*", re.S),
    "awk": re.compile(r"-[if].*|.*(?:>|\||system).*", re.S),
    "yq": re.compile(r"-[a-zA-Z]*[is].*", re.S),  # -i edits in place, -s splits into files
}
# Long options that write or execute a command, per tool. GNU tools take any unambiguous start of a long option
# (`sed --in` is `--in-place`), so an argument counts when its name is the start of one of these.
_LONG_WRITERS: dict = {
    "sed": ("in-place", "file"),
    "sort": ("output",),
    "awk": ("include", "file", "load"),
    "git": ("output", "open-files-in-pager", "config-env", "git-dir", "work-tree",
            "upload-pack", "exec-path", "receive-pack"),
    "docker-compose": ("output",),
    "yq": ("inplace", "split-exp"),
    "rg": ("pre",),
    "less": ("log-file", "LOG-FILE"),
}
# These read only with one of the named subcommands: (their options that take a value, the subcommands, a
# writing argument). `git add` and `git commit` write inside .git only, unless --git-dir or --work-tree
# move it; `git -c` can name a program to run.
_SUBCOMMAND_READERS: dict = {
    "git": (frozenset({"-C", "-c", "--git-dir", "--work-tree", "--namespace"}),
            frozenset({"status", "diff", "log", "show", "grep", "blame", "ls-files", "ls-tree", "rev-parse",
                       "rev-list", "describe", "cat-file", "shortlog", "check-ignore", "add", "commit",
                       "merge-base", "name-rev", "for-each-ref", "count-objects", "ls-remote",
                       "show-ref", "show-branch", "diff-tree", "diff-index", "diff-files"}),
            re.compile(r"-O.*|-c", re.S)),
    "docker-compose": (frozenset({"-f", "--file", "-p", "--project-name", "--project-directory", "--profile",
                                  "--env-file", "--ansi", "--progress", "--parallel"}),
                       frozenset({"config", "ps", "logs", "ls", "images", "top", "version"}),
                       re.compile(r"-o", re.S)),
}
_GIT_BRANCH_LIST_FLAGS = frozenset({
    "-a", "--all", "-r", "--remotes", "-v", "-vv", "--verbose", "--show-current",
    "-l", "--list", "--no-color", "--color", "--merged", "--no-merged", "--abbrev",
})
_GIT_BRANCH_LIST_PREFIXES = ("--format=", "--sort=", "--color=", "--abbrev=")
_GIT_TAG_LIST_FLAGS = frozenset({
    "-l", "--list", "--no-color", "--color", "--merged", "--no-merged", "--contains", "--points-at", "-n",
})
_GIT_TAG_LIST_PREFIXES = ("--format=", "--sort=", "--color=", "--contains=", "--points-at=", "-n")
_SHELL_OPERATORS = frozenset("();<>|&")
_QUOTES = str.maketrans("", "", "'\"")
# `$HERMES_HOME`, `${HERMES_HOME}` and the forms with a default or a check (`${HERMES_HOME:-...}`, `:?`, `:=`):
# each is the variable's value whenever it is set, which in the agent's shell it is.
_SHELL_VAR_RE = re.compile(r"\$(\{)?(HERMES_HOME|HOME|OLDPWD|PWD)(?(1)(?::?[-=?][^}]*)?\}|(?![A-Za-z0-9_]))")
# A change of folder anywhere in the text: after one, the folder the call started in proves nothing. `-C` with
# a relative folder (`git -C ../x`, `make -C sub`) moves too; with an absolute one its words are read there.
_CD_RE = re.compile(r"(?<![\w./-])(?:cd|pushd|popd)(?![\w./-])|OLDPWD")
_MOVE_RE = re.compile(_CD_RE.pattern + r"|(?<![\w-])-C(?!\s*['\"]?[/~$])")
_LEADING_CD_RE = re.compile(r"\s*cd\s+(\S+)\s*(?:&&|$)")
_LEADING_CD_START_RE = re.compile(r"^\s*(?:(?:/[^\s;&|()]+/)?cd)(?=\s|$)")
# After one of these a part of the command runs although the `cd` before it failed, or in another shell.
_RUNS_ANYWAY_RE = re.compile(r"[;\n()]|\|\||(?<![&>])&(?![&>])")
# Between `hermes` and its verb: flags, each with at most one value (`--yolo`, `-p coding`).
_HERMES_FLAGS = r"(?P<flags>(?:\s+--?\w[\w-]*(?:=\S+)?(?:\s+[^\s-]\S*)?)*)\s+"
# Strict allowlists for read-only `hermes` CLI invocations (_hermes_reads): valued flags MUST consume their value.
_HERMES_VALUED_FLAGS = frozenset({
    "-p", "--profile", "-m", "--model", "-t", "--toolsets", "--provider", "--base-url",
    "--max-turns", "-w", "--workdir", "-c", "--config",
})
_HERMES_BOOL_FLAGS = frozenset({
    "--verbose", "-v", "--debug", "--no-color", "--json",
})
_HERMES_DOCTOR_FLAGS = frozenset({"--live", "--json", "--no-color", "--verbose", "-v"})
_HERMES_SOLO_FLAGS = frozenset({"--json", "--no-color", "--verbose", "-v", "--all"})
_HERMES_SUB_FLAGS = frozenset({
    "--json", "--no-color", "--verbose", "-v", "--ci", "--all", "--raw", "--short",
    "--paths", "--enabled", "--disabled",
})
_HERMES_READ_VERBS = {
    "config": frozenset({"get", "show", "path", "env-path", "check", "list", "validate"}),
    "plugins": frozenset({"list", "show", "status", "doctor", "validate", "info", "search"}),
    "tools": frozenset({"list", "show", "status"}),
    "profile": frozenset({"list", "show", "current", "path"}),
    "pm": frozenset({"list", "show", "status", "check", "info"}),
}
_HERMES_READ_SOLO = frozenset({"status", "version", "doctor"})
# One `hermes` call that changes settings: the profile it names (if any), and for a plugins or tools verb its
# arguments. `plugins update` replaces the loaded code; `tools enable` sets what a platform's turns may use;
# `import` restores config.yaml and .env from a backup zip; `doctor --fix`/`--ack` writes config.yaml.
# The module form (`python -m hermes_cli.main`) is the same command.
_HERMES_CALL_RE = re.compile(r"(?:\bhermes(?![\w.-])|\bhermes_cli(?:\.main)?(?![\w.]))" + _HERMES_FLAGS
                             + r"(?:import\b|config\s+(?:set|unset|edit|migrate|reset)\b|"
                             r"doctor\b[^|;&\n]*(?:--fix|--ack)\b|"
                             r"plugins\s+(?:disable|enable|install|remove|uninstall|update)\b(?P<plugin>[^|;&\n]*)|"
                             r"tools\s+(?:enable|disable)\b(?P<tools>[^|;&\n]*))")
_PROFILE_FLAG_RE = re.compile(r"(?:-p|--profile)(?:\s+|=)([\w.-]+)")
_MENTION_TOOLS_RE = re.compile(r"--platform(?:\s+|=)" + MENTION_PLATFORM + r"\b")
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


def _is_plugin_code(path: Path, home: Optional[Path]) -> bool:
    """A path inside the plugin copy this profile loaded: its guardrails are code, so editing them is a
    settings change (a chat once patched tools/repos.py to widen a tool's schema). Another checkout of
    the plugin (a developer's worktree) is not the loaded code."""
    if not path.is_absolute():  # relative to a working directory this hook cannot see: fail closed
        return f"plugins/{PLUGIN_DIR}/" in f"{path.as_posix()}/"
    candidates = [path]
    try:
        candidates.append(path.resolve())
    except (OSError, RuntimeError, ValueError):
        pass
    for p in candidates:
        for root in _code_roots(home):
            try:
                p.relative_to(root)
                return True
            except ValueError:
                continue
    return False


def _variants(path: Path) -> set:
    """A path as written and with its links resolved."""
    out = {os.path.normpath(str(path))}
    try:
        out.add(str(path.resolve()))
    except (OSError, RuntimeError, ValueError):  # ValueError: a NUL byte the system refuses
        pass
    return out


def _spellings(path: Path) -> set:
    """A path as written and with its links resolved, lowercased (a Mac volume ignores case)."""
    return {v.lower() for v in _variants(path)}


def _is_plugin_data(path: Path, home: Optional[Path]) -> bool:
    """A path in the plugin's data folder: flow overrides, the pause list and review verdicts live there,
    and the tools that change them ask first. A relative path may start in the profile: fail closed."""
    if home is None or not path.is_absolute():
        markers = list(_DATA_FOLDERS)
    else:
        markers = [f"{h}/{d}" for h in _spellings(Path(home)) for d in _DATA_FOLDERS]
    return any(marker in spelling for spelling in _spellings(path) for marker in markers)


def _user_homes(home: Optional[Path]) -> list:
    """What `~` and `$HOME` may mean in the agent's shell. In a container Hermes gives agent shells the profile's
    own home folder (`<profile>/home`, when it exists); elsewhere they keep the process HOME. Both are checked."""
    homes = [str(Path.home())]
    if home is not None and (Path(home) / "home").is_dir():
        homes.append(str(Path(home) / "home"))
    return homes


def _tilde(word: str, user_home: str) -> str:
    """`~` and `~/...` with ``user_home``; `~user/...` as the system names it."""
    if not word.startswith("~"):
        return word
    if word == "~" or word.startswith("~/"):
        return user_home + word[1:]
    return os.path.expanduser(word)


def _expand_vars(text: str, home: Path, user_home: str) -> str:
    """`$HERMES_HOME` and `$HOME` written out (also with a default, `${HERMES_HOME:-...}`). `$PWD` and `$OLDPWD`
    become `.`, a relative path like any other (a move of folder already makes the start folder unknown)."""
    values = {"HERMES_HOME": str(home), "HOME": user_home, "PWD": ".", "OLDPWD": "."}
    return _SHELL_VAR_RE.sub(lambda m: values[m.group(2)], text)


def _expand(word: str, home: Path, user_home: str) -> str:
    return _tilde(_expand_vars(word, home, user_home), user_home)


def _start_folder(command: str, workdir: Any, home: Path, user_home: str, moves_re: "re.Pattern" = _MOVE_RE) -> str:
    """The folder every part of a shell command runs in, or "" when its text cannot tell.

    That is the call's absolute workdir when nothing in the text changes folder. One `cd` may lead: in
    `cd <folder> && ...` the rest runs only there, as long as no `;`, newline, `||`, single `&` or bracket
    follows, after which a part runs although the `cd` failed. With ``moves_re=_CD_RE`` it is the shell's
    folder, which a tool's own `-C` does not move."""
    stripped = _strip_shell_comments(command)
    if stripped is None:
        return ""
    command = stripped
    folder = _tilde(str(workdir or ""), user_home)
    moves = len(moves_re.findall(command))
    if moves:
        lead = _LEADING_CD_RE.match(command)
        if not lead or moves > 1 or _RUNS_ANYWAY_RE.search(command, lead.end()):
            return ""
        raw_target = lead.group(1).translate(_QUOTES)
        if _GLOB_CHARS.intersection(raw_target) or "{" in raw_target or "}" in raw_target:
            return ""
        target = _expand(raw_target, home, user_home)
        if (target.startswith(("-", "~")) or "$" in target or "`" in target
                or _GLOB_CHARS.intersection(target) or "{" in target or "}" in target):
            return ""
        folder = os.path.join(folder, target)
    return os.path.normpath(folder) if os.path.isabs(folder) else ""


def _start_folders(command: str, workdir: Any, home: Path, user_home: str,
                   moves_re: "re.Pattern" = _MOVE_RE) -> list:
    """All folders parts of a shell command may run in, or [] when unknown. Extends ``_start_folder`` for
    a single leading ``cd <target>`` in a compound/multiline command when the starting folder is already
    known (e.g. ``cd api\npython3 app.py`` or ``cd api && cmd || true``)."""
    stripped = _strip_shell_comments(command)
    if stripped is None:
        return []
    command = stripped
    exact = _start_folder(command, workdir, home, user_home, moves_re)
    if exact:
        return [exact]
    if (_ASSIGNMENT_RE.search(command) or any(tok in command for tok in ("$(", "`", "<<", "${"))
            or not _names_readable(command, scripts=True)
            or not _LEADING_CD_START_RE.match(command)):
        return []
    before = _tilde(str(workdir or ""), user_home)
    if not os.path.isabs(before):
        return []
    if len(moves_re.findall(command)) != 1:
        return []
    cmds = _commands(command)
    if not cmds or cmds[0][0].rpartition("/")[2] != "cd":
        return []
    cds = [c for c in cmds if c[0].rpartition("/")[2] == "cd"]
    if len(cds) != 1 or len(cds[0]) != 2:
        return []
    raw_target = cds[0][1]
    if (raw_target.startswith("-") or "$" in raw_target or "`" in raw_target
            or _GLOB_CHARS.intersection(raw_target) or "{" in raw_target or "}" in raw_target):
        return []
    target = _expand(raw_target, home, user_home)
    if (target.startswith(("-", "~")) or "$" in target or "`" in target
            or _GLOB_CHARS.intersection(target) or "{" in target or "}" in target):
        return []
    dest = os.path.normpath(os.path.join(before, target))
    return sorted({os.path.normpath(before), dest})


def _relative_data(word: str) -> bool:
    return any(d in os.path.normpath(word).lower() for d in _DATA_FOLDERS)


def _braces(word: str, limit: int = 64) -> list:
    """A word with its brace lists written out, as the shell does (`config.yaml{.new,}`)."""
    if "{" not in word:
        return [word]
    out, todo = [], [word]
    while todo and len(out) + len(todo) <= limit:
        w = todo.pop()
        m = _BRACE_RE.search(w)
        if not m:
            out.append(w)
            continue
        todo.extend(w[:m.start()] + alt + w[m.end():] for alt in m.group(1).split(","))
    return out + todo


def _words(flat: str, user_home: str) -> set:
    """The path words of a command: braces written out, commas split, `~` expanded. `{}` belong to a word only
    for `${...}`, already written out; a brace at an end is awk's or find's (`{print > "config.yaml"}`)."""
    raw = set(_PATH_WORD_RE.findall(flat))
    if "{" not in flat and "}" not in flat and "," not in flat and "~" not in flat:
        return raw
    out = set()
    for word in raw:
        for whole in _braces(word):
            for part in whole.split(","):
                part = part.strip("{}")
                if part:
                    out.add(_tilde(part, user_home))
    return out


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
        self.files = set().union(*(_spellings(home / n) for n in _SETTINGS_FILES))
        self.data = set().union(*(_spellings(d) for d in data))
        self.roots = _code_roots(home)
        self.code = set().union(*(_spellings(r) for r in self.roots))
        self.home_holders = {str(parent) for s in self.files | self.data
                             for parent in Path(s).parents if str(parent) != "/"}
        self.holders = self.home_holders | {str(parent) for s in self.code
                                            for parent in Path(s).parents if str(parent) != "/"}
        self._code_exact = tuple({os.path.normpath(str(r)) for r in self.roots})
        self._data_markers = tuple(f"{h}/{d}" for h in _spellings(home) for d in _DATA_FOLDERS)
        self._glob_by_len: dict = {}
        for kind, spellings in (("settings", self.files), ("data", self.data),
                                ("code", self.code), ("holder", self.holders)):
            for s in spellings:
                parts = s.split("/")
                self._glob_by_len.setdefault(len(parts), []).append((kind, parts))
        self._names: Optional[set] = None

    def glob(self, pattern: str) -> set:
        """Which kinds a glob pattern (absolute, lowercased) can name. As in the shell, `*` and `?` stay inside
        one folder name; a pattern that ends in a folder above a guarded place names that folder."""
        parts = pattern.split("/")
        candidates = self._glob_by_len.get(len(parts))
        if not candidates:
            return set()
        return {kind for kind, target_parts in candidates if _glob_hit(target_parts, parts)}

    def at_variants(self, raw_variants: set) -> set:
        """Which kinds an already-resolved absolute path's variant spellings name, holders included."""
        spellings = {v.lower() for v in raw_variants}
        is_code = any(v == r or v.startswith(r + "/") for v in raw_variants for r in self._code_exact)
        is_data = any(m in s for s in spellings for m in self._data_markers)
        return {kind for kind, hit in (
            ("code", is_code), ("data", is_data),
            ("settings", bool(spellings & self.files)), ("holder", bool(spellings & self.holders))) if hit}

    def at(self, place: str, home: Path, var_cache: Optional[dict] = None,
           dir_links: Optional[dict] = None) -> set:
        """Which kinds an absolute path (or glob) names, holders included."""
        if _GLOB_CHARS.intersection(place):
            return self.glob(os.path.normpath(place).lower())
        if os.path.isabs(place):
            norm = os.path.normpath(place)
            raw_variants = (_cached_path_variants(norm, var_cache, dir_links)
                            if var_cache is not None else _variants(Path(norm)))
            return self.at_variants(raw_variants)
        path, spellings = Path(place), _spellings(Path(place))
        return {kind for kind, hit in (
            ("code", _is_plugin_code(path, home)), ("data", _is_plugin_data(path, home)),
            ("settings", bool(spellings & self.files)), ("holder", bool(spellings & self.holders))) if hit}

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
    return len(name) == len(pattern) and all(fnmatch.fnmatchcase(n, p) for n, p in zip(name, pattern))


_UNSET = object()


def _named(text: str, home: Optional[Path], workdir: Any = None, session: Any = None, shell: bool = False,
           *, sessions: Optional[list] = None, written: Any = _UNSET) -> Optional[str]:
    """What of this profile a command or script names, read with each meaning `~` may have in the agent's shell."""
    if home is None:
        return _named_once(text, None, workdir, str(Path.home()))
    sess_list = sessions if sessions is not None else [session]
    home_path = Path(home)
    targets = _Targets(home_path)
    norm_shell = _normalize_shell_text(text) if shell else text
    readable = not shell or _names_readable(text, scripts=False)
    moves = bool(_MOVE_RE.search(norm_shell))
    if written is _UNSET:
        written = _written_only(text) if shell else None
    replaced_info = _replaced(text) if shell else ([], False)
    user_homes = _user_homes(home_path)
    if (len(user_homes) > 1 and "~" not in text and "$" not in text
            and (not workdir or ("~" not in str(workdir) and "$" not in str(workdir)))
            and not any(s and ("~" in str(s) or "$" in str(s)) for s in sess_list)):
        user_homes = user_homes[:1]
    found = {
        _named_once(text, home_path, workdir, user_home, sess_list, shell,
                    targets=targets, norm_shell=norm_shell, readable=readable,
                    moves=moves, written=written, replaced_info=replaced_info)
        for user_home in user_homes
    }
    return next((kind for kind in _KINDS if kind in found), None)


_KINDS = ("code", "data", "settings", "holder")


def _dir_info(folder: str, cache: dict) -> "tuple[Optional[frozenset], Optional[frozenset]]":
    """``(symlinks, dirs_and_symlinks)`` directly inside ``folder`` (empty if missing, ``(None, None)`` on error)."""
    res = cache.get(folder, _UNSET)
    if res is not _UNSET:
        return res
    try:
        links, dirs_links = set(), set()
        with os.scandir(folder) as it:
            for e in it:
                if e.is_symlink():
                    links.add(e.name)
                    dirs_links.add(e.name)
                elif e.is_dir(follow_symlinks=False):
                    dirs_links.add(e.name)
        res = (frozenset(links), frozenset(dirs_links))
    except FileNotFoundError:
        res = (frozenset(), frozenset())
    except (OSError, ValueError):
        res = (None, None)
    cache[folder] = res
    return res


def _dir_symlinks(folder: str, cache: dict) -> Optional[frozenset]:
    """Names of symlink entries directly inside ``folder`` (empty if missing, None if unreadable)."""
    return _dir_info(folder, cache)[0]


_PORTABLE_DATA_PREFIX = f"agent-plugin-{PLUGIN_DIR}-".lower()


def _is_guarded_name(name: str, targets: _Targets) -> bool:
    """Whether a single path component matches a guarded file/folder name or dynamic portable plugin-data prefix."""
    low = name.lower()
    return low in targets.names() or low.startswith(_PORTABLE_DATA_PREFIX)


def _cached_path_variants(p_str: str, var_cache: dict, dir_links: Optional[dict] = None) -> set:
    """``_variants(Path(p_str))`` backed by ``var_cache``; walks up to the nearest cached ancestor and
    skips ``Path.resolve()`` at every non-symlink component along the way."""
    res = var_cache.get(p_str)
    if res is not None:
        return res
    if ".." not in p_str.split("/"):
        norm = os.path.normpath(p_str)
        res = var_cache.get(norm)
        if res is not None:
            var_cache[p_str] = res
            return res
        if dir_links is not None and os.path.isabs(norm):
            trail: list = []
            cur = norm
            while cur not in var_cache:
                parent, base = os.path.split(cur)
                if not parent or parent == cur or not base or base in (".", ".."):
                    break
                trail.append(base)
                cur = parent
            if cur in var_cache and trail:
                anc = cur
                for seg in reversed(trail):
                    nxt = os.path.normpath(os.path.join(anc, seg))
                    links = _dir_symlinks(anc, dir_links)
                    if links is not None and seg not in links:
                        var_cache[nxt] = {os.path.normpath(os.path.join(v, seg)) for v in var_cache[anc]}
                    else:
                        var_cache[nxt] = _variants(Path(nxt))
                    anc = nxt
                res = var_cache[anc]
                var_cache[norm] = res
                var_cache[p_str] = res
                return res
        res = _variants(Path(p_str))
        var_cache[norm] = res
        var_cache[p_str] = res
        return res
    res = _variants(Path(p_str))
    var_cache[p_str] = res
    return res


def _glob_variants(pattern: str, var_cache: Optional[dict] = None, dir_links: Optional[dict] = None) -> set:
    """An absolute glob pattern as written and with its longest glob-free directory prefix resolved."""
    norm = os.path.normpath(pattern)
    out = {norm.lower()}
    if not os.path.isabs(norm):
        return out
    parts = norm.split("/")
    first_glob = next((idx for idx, p in enumerate(parts) if _GLOB_CHARS.intersection(p)), len(parts))
    if first_glob > 1:
        prefix = "/".join(parts[:first_glob])
        rest = "/".join(parts[first_glob:])
        variants = (_cached_path_variants(prefix, var_cache, dir_links)
                    if var_cache is not None else _variants(Path(prefix)))
        for v in variants:
            out.add(os.path.normpath(os.path.join(v, rest)).lower())
    return out


_CODE_DEV_TOOLS = frozenset({"git", "make", "npm", "pip", "pip3"})
_RSYNC_SAFE_SHORT = frozenset("avzrnptgoDlHcuq")
_RSYNC_SAFE_LONG = frozenset({"--archive", "--verbose", "--recursive", "--compress", "--dry-run"})
_SINGLE_PIPE_RE = re.compile(r"(?<!\|)\|(?!\|)")


def _rsync_safe_args(args: list) -> Optional[list]:
    """Positional arguments of an `rsync` call when every option is a known single-token flag (so no valued
    option like `--exclude foo` can shift the destination out of `plain[-1]`), or None."""
    plain = []
    for arg in args:
        if arg.startswith("--"):
            if arg not in _RSYNC_SAFE_LONG:
                return None
        elif arg.startswith("-") and len(arg) > 1:
            if not set(arg[1:]) <= _RSYNC_SAFE_SHORT:
                return None
        else:
            plain.append(arg)
    return plain if len(plain) >= 2 else None


def _safe_single_file_copy_or_move(pname: str, args: list, targets: _Targets) -> bool:
    """Whether a lone flagless `cp`/`mv` moves/copies only plain, non-guarded filenames (e.g. `cp report.md ~`).
    Any option flag (`--rec`, `--arch`, `-r`, `--target-dir`), glob, brace, dot/dir entry, or guarded name fails closed."""
    if pname not in ("cp", "mv") or len(args) < 2:
        return False
    if any(a.startswith("-") or "{" in a or "}" in a for a in args):
        return False
    for src in args[:-1]:
        if not src or src.startswith(("~", "$")) or _GLOB_CHARS.intersection(src):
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
    has_hints = any(h in _normalize_shell_text(text).translate(_QUOTES).lower() for h in _HINTS)
    strict = bool(workdir or moves or has_hints)
    if written is not None:
        if not strict:
            cmds = _pipeline(text, allow_stdin=False)
            if cmds and len(cmds) == 1 and _safe_single_file_copy_or_move(
                cmds[0][0].rpartition("/")[2], cmds[0][1:], targets
            ):
                return set(), set()
        return None, None
    stripped = _strip_shell_comments(text)
    if stripped is None or "$(" in stripped or "`" in stripped or not _names_readable(text, scripts=False):
        return None, None
    cmds = _pipeline(text, allow_stdin=False)
    if cmds is None:
        return None, None
    risky_home, risky_code = [], []
    for part in cmds:
        pname = part[0].rpartition("/")[2]
        if (pname != "cd" and _part_reads(part)) or pname == "mkdir":
            continue
        if not strict and _safe_single_file_copy_or_move(pname, part[1:], targets):
            continue
        joined = " ".join(part)
        risky_home.append(joined)
        if not strict and pname == "rsync":
            rplain = _rsync_safe_args(part[1:])
            if rplain is not None:
                risky_code.append(rplain[-1])
                continue
        if strict or pname not in _CODE_DEV_TOOLS:
            risky_code.append(joined)
    unsafe_flow = bool(_ASSIGNMENT_RE.search(stripped) or _SINGLE_PIPE_RE.search(stripped))
    home_var = any("$" in s or "!$" in s or "!*" in s for s in risky_home)
    code_var = any("$" in s or "!$" in s or "!*" in s for s in risky_code)
    home_words: Optional[set] = (None if (risky_home and (unsafe_flow or home_var)) else
                                 {os.path.normpath(w) for w in _words(
                                     _expand_vars(" ".join(risky_home).translate(_QUOTES), home, user_home),
                                     user_home)} if risky_home else set())
    if risky_code == risky_home:
        code_words = home_words
    else:
        code_words = (None if (risky_code and (unsafe_flow or code_var)) else
                      {os.path.normpath(w) for w in _words(
                          _expand_vars(" ".join(risky_code).translate(_QUOTES), home, user_home),
                          user_home)} if risky_code else set())
    return home_words, code_words


def _named_once(text: str, home: Optional[Path], workdir: Any, user_home: str, session: Any = None,
                shell: bool = False, *, targets: Optional[_Targets] = None,
                norm_shell: Optional[str] = None, readable: Optional[bool] = None,
                moves: Optional[bool] = None, written: Any = _UNSET,
                replaced_info: Optional[tuple] = None) -> Optional[str]:
    """What of this profile a command or script names: "code", "data", "settings", "holder" or None.

    A shell command counts for what it replaces (_replaced), for every guarded file/data/code place it names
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
        norm_shell = _normalize_shell_text(text) if shell else text
    flat = norm_shell.translate(_QUOTES)
    if home is None:  # any profile's
        low = flat.lower()
        return ("code" if str(PLUGIN_ROOT).lower() in low else "data" if any(f in low for f in _DATA_FOLDERS)
                else "settings" if any(n in low for n in _SETTINGS_FILES) else None)
    home = Path(home)
    if targets is None:
        targets = _Targets(home)
    if readable is None:
        readable = not shell or _names_readable(text, scripts=False)  # a hidden `cd` (`c\d`, `'c'd`): start unknown
    if moves is None:
        moves = bool(_MOVE_RE.search(norm_shell))
    if written is _UNSET:
        written = _written_only(text) if shell else None
    sess_list = list(session) if isinstance(session, (list, tuple, set, frozenset)) else [session]

    # Resolve start folders across all candidate session folders without re-parsing the command (R28-6).
    stripped_ok = (not moves and _strip_shell_comments(text) is not None) if readable else False
    wd_fallback = ""
    if workdir:
        wd_exp = _tilde(str(workdir), user_home)
        if os.path.isabs(wd_exp):
            wd_fallback = os.path.normpath(wd_exp)
    var_cache: dict = {}
    dir_links: dict = {}

    def _cached_variants(p_str: str) -> set:
        return _cached_path_variants(p_str, var_cache, dir_links)

    any_unknown_start = False
    shell_starts: list = []
    seen_shell_starts: set = set()
    all_owns: set = set()
    at_start_sets: list = []
    seen_at_start: set = set()
    start_variants: set = set()
    for sess in sess_list:
        initial = _tilde(str(workdir or sess or ""), user_home)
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
                starts = _start_folders(text, workdir or sess, home, user_home)
                start = starts[0] if len(starts) == 1 else ""
                shell_start = _start_folder(text, workdir or sess, home, user_home, _CD_RE) if shell else ""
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
            sp_key = frozenset(v.lower() for v in _cached_variants(own))
        else:
            sp_key = frozenset()
        if sp_key not in seen_at_start:
            seen_at_start.add(sp_key)
            at_start_sets.append(sp_key)
        for s in starts:
            start_variants |= _cached_variants(s)
        if init_norm:
            start_variants |= _cached_variants(init_norm)

    found = (_replaced_kinds_multi(text, home, user_home, shell_starts, targets, replaced_info=replaced_info,
                                   var_cache=var_cache, dir_links=dir_links)
             if shell else set())
    effective_text = written if written is not None else text
    effective_flat = written.translate(_QUOTES) if written is not None else flat
    exp_flat = _expand_vars(effective_flat, home, user_home) if "$" in effective_flat else effective_flat
    base_words = _words(exp_flat, user_home)
    # R28-5 + R29-1: keep wd_fallback in words so plugin code/data workdirs still ask on unreadable commands
    # (heredocs), without adding wd_fallback to at_start_sets (which would exempt holder dirs named in text).
    wd_words = {wd_fallback} if wd_fallback else set()
    words = base_words | all_owns | wd_words
    plain = {w for w in words if not _GLOB_CHARS.intersection(w)}
    variants = {w: _cached_variants(w) for w in plain if os.path.isabs(w)}
    hints = (PLUGIN_DIR, PLUGIN_ROOT.name.lower())
    need_words_check = (len(plain) < len(words) or bool(variants)
                        or any((lambda low: os.path.basename(low) in _SETTINGS_FILES or any(h in low for h in hints)
                                or low.split("/", 1)[0] in ("plugin-data", "plugins")
                                or set(low.split("/")) <= {".", ".."})(os.path.normpath(w).lower())
                               for w in plain))
    if not need_words_check:
        return next((kind for kind in _KINDS if kind in found), None)
    home_holder_words, code_holder_words = (
        _shell_holder_words(text, written, home, user_home, targets, workdir=workdir, moves=moves)
        if shell else (None, None)
    )
    base_named_folders = set().union(*(variants[w] for w in base_words if w in variants))
    own_named_folders = set().union(*(variants[w] for w in all_owns if w in variants))
    named_folders = base_named_folders | own_named_folders
    folders = named_folders | start_variants
    code_only_holders = targets.holders - targets.home_holders

    # A folder only `mkdir` names is made, not replaced (`mkdir -p $HERMES_HOME/plugins` before linking another
    # plugin). Named by any other part of the command too, it counts.
    only_made: set = set()
    if shell and "mkdir" in effective_text:
        made: dict = {}
        for part in _pipeline(effective_text) or []:
            for arg in part[1:]:
                key = os.path.normpath(_expand(arg, home, user_home)).lower()
                made[key] = made.get(key, True) and part[0].rpartition("/")[2] == "mkdir"
        only_made = {k for k, v in made.items() if v}

    def holder(spellings: set, allow_home: bool, allow_code: bool, own_exempt: Optional[frozenset] = None) -> bool:
        if spellings & only_made:
            return False
        if own_exempt is not None:
            if spellings & own_exempt:
                return False
        elif at_start_sets and all(spellings & s for s in at_start_sets):
            return False
        return ((allow_home and bool(spellings & targets.home_holders))
                or (allow_code and bool(spellings & code_only_holders)))

    own_folder_exempts = [(v, frozenset(x.lower() for x in variants[o]))
                          for o in all_owns if o in variants for v in variants[o]]

    holder_roots = targets.holders | {"/"}
    if len(plain) < len(words):
        non_holder_folders = {
            f for f in folders
            if all(v.lower() not in holder_roots for v in _cached_variants(f))
        }
    else:
        non_holder_folders = set()

    for word in words:
        norm_word = os.path.normpath(word)
        low = norm_word.lower()
        allow_home = home_holder_words is None or norm_word in home_holder_words
        allow_code = code_holder_words is None or norm_word in code_holder_words
        if word not in plain:  # a glob: match it against every guarded place
            is_abs_glob = os.path.isabs(word)
            bases = [""] if is_abs_glob else folders
            can_prune = not is_abs_glob and ".." not in word.split("/") and norm_word not in (".", "..")
            if can_prune:
                wparts = norm_word.split("/")
                wfirst_glob = next((idx for idx, p in enumerate(wparts) if _GLOB_CHARS.intersection(p)), len(wparts))
                whead = wparts[0]
            for base in bases:
                if can_prune and base in non_holder_folders:
                    if wfirst_glob == 0:
                        continue
                    cur = base
                    pruned = False
                    for seg_i in range(wfirst_glob):
                        seg = wparts[seg_i]
                        links, dirs_links = _dir_info(cur, dir_links)
                        if links is None or seg in links:
                            break
                        if seg_i == wfirst_glob - 1 or (dirs_links is not None and seg not in dirs_links):
                            pruned = True
                            break
                        cur = os.path.join(cur, seg)
                    if pruned:
                        continue
                for variant in _glob_variants(os.path.join(base, word), var_cache, dir_links):
                    hits = targets.glob(variant)
                    if "holder" in hits and not (allow_home or allow_code):
                        hits.discard("holder")
                    found |= hits
            if any_unknown_start and not os.path.isabs(word):
                tail = "*/" + low.replace("../", "")
                found |= {"settings"} if any(fnmatch.fnmatchcase(f, tail) for f in targets.files) else set()
            continue
        if word in variants:
            path = Path(word)
            spellings = {v.lower() for v in variants[word]}
            in_base = word in base_words
            found.update(kind for kind, hit in (
                ("code", _is_plugin_code(path, home)), ("data", _is_plugin_data(path, home)),
                ("settings", bool(spellings & targets.files)),
                ("holder", in_base and holder(spellings, allow_home, allow_code))) if hit)
            continue
        first = low.split("/", 1)[0]
        if not (os.path.basename(low) in _SETTINGS_FILES or any(h in low for h in hints)
                or first in ("plugin-data", "plugins") or set(low.split("/")) <= {".", ".."}):
            continue
        places = [Path(os.path.join(folder, word)) for folder in folders]
        tail = "/" + low.replace("../", "")
        rel_holder = (
            any(holder(_spellings(Path(os.path.join(f, word))), allow_home, allow_code) for f in base_named_folders)
            or any(holder(_spellings(Path(os.path.join(f, word))), allow_home, allow_code, own_exempt=ex)
                   for f, ex in own_folder_exempts)
        )
        found.update(kind for kind, hit in (
            ("code", any(_is_plugin_code(p, home) for p in places)),
            ("data", any(_is_plugin_data(p, home) for p in places) or (any_unknown_start and _relative_data(word))),
            ("settings", any(_spellings(p) & targets.files for p in places)
             or (any_unknown_start and any(f.endswith(tail) for f in targets.files))),
            ("holder", rel_holder))
                     if hit)
    return next((kind for kind in _KINDS if kind in found), None)


# Commands that replace what lies in the folders they are given (_replaced). A wrapper runs the command after it.
_REMOVERS = frozenset({"rm", "rmdir", "unlink", "shred"})
_WRAPPERS = frozenset({"sudo", "doas", "env", "nice", "nohup", "time", "command", "builtin", "exec"})
_ASSIGNMENT_RE = re.compile(r"(?<![A-Za-z0-9_])[A-Za-z_]\w*=")
_FIND_ACTIONS = frozenset({"-delete", "-exec", "-execdir", "-ok", "-okdir"})


def _commands(command: str) -> Optional[list]:
    """Each simple command of a shell text as its words: leading assignments and wrappers dropped, the file
    after a redirect dropped. None when the text cannot be split."""
    if len(command) <= 200_000:
        res = _commands_cached(command)
    else:
        res = _commands_impl(command)
    return None if res is None else [list(p) for p in res]


@functools.lru_cache(maxsize=64)
def _commands_cached(command: str) -> Optional[tuple]:
    return _commands_impl(command)


def _commands_impl(command: str) -> Optional[tuple]:
    parts: Optional[list] = None
    if (len(command) <= 200_000 and ">" not in command and "<" not in command
            and "`" not in command and "$(" not in command and "(" not in command and ")" not in command):
        piped = _pipeline_cached(command, False)
        if piped is not None:
            parts = [list(p) for p in piped]
    if parts is None:
        stripped = _strip_shell_comments(command)
        if stripped is None:
            return None
        text = _HARMLESS_REDIRECT_RE.sub(" ", stripped).replace("\n", " ; ")
        lexer = shlex.shlex(text, posix=True, punctuation_chars=True)
        lexer.whitespace = " \t\n"
        lexer.whitespace_split = True
        lexer.commenters = ""
        try:
            tokens = list(lexer)
        except ValueError:
            return None
        parts, words, skip = [], [], False
        for token in tokens:
            if skip:
                skip = False
            elif token and _SHELL_OPERATORS.issuperset(token):
                skip = bool(set(token) & set("<>"))
                if not skip:
                    parts.append(words)
                    words = []
            else:
                words.append(token)
        parts.append(words)
    out = []
    for words in parts:
        while words and (_ASSIGNMENT_RE.match(words[0]) or words[0].rpartition("/")[2] in _WRAPPERS):
            words = words[1:]
            while words and words[0].startswith("-"):
                words = words[1:]
        if words:
            out.append(tuple(words))
    return tuple(out)


def _replaced(command: str) -> "tuple[list, bool]":
    """What a shell command writes over or removes: ``(word, names)`` pairs, where ``names`` are the entries it
    writes into the folder ``word`` (`cp report.md ~` writes ~/report.md, not ~) and None means the place as a
    whole; and whether it unpacks into the folder it runs in (`tar -x` or `unzip` without a folder)."""
    out, here = [], False
    for words in _commands(command) or []:
        name, args = words[0].rpartition("/")[2], words[1:]
        plain = [a for a in args if not a.startswith("-") or a == "-"]
        if name in ("xargs", "parallel"):  # its arguments come from the input: every word may be one
            inner = _xargs_command(args) if name == "xargs" else None
            if inner is None or (inner and not _part_reads(inner)):
                out += [(w, None) for part in _commands(command) or [] for w in part[1:] if not w.startswith("-")]
        elif name in _REMOVERS:
            out += [(w, None) for w in plain]
        elif name in ("cp", "mv", "ln", "install"):
            out += _copied(name, args)
        elif name == "rsync" and len(plain) >= 2:
            safe = _rsync_safe_args(args)
            if safe is not None:
                out.append((safe[-1], None))
            else:
                out += [(w, None) for w in plain]
        elif name in ("tar", "gtar", "bsdtar") and _tar_extracts(args):
            folder = _option_value(args, ("-C", "--directory"))
            here = here or folder is None
            out += [(folder, None)] if folder else []
        elif name == "unzip" and not {"-l", "-t", "-v", "-Z"} & set(args):
            folder = _option_value(args, ("-d",))
            here = here or folder is None
            out += [(folder, None)] if folder else []
        elif name == "find" and _FIND_ACTIONS & set(args):
            paths = list(itertools.takewhile(lambda a: not a.startswith(("-", "(", "!", ")")), args))
            out += [(p, _find_names(args)) for p in paths or ["."]]
    return out, here


# Strict safe subset of xargs options for read-only analysis; unknown, combined or legacy flags (`-e`, `-l`,
# `-rI`) fail closed (None) so GNU optional-attached-value options never hide the inner command.
_XARGS_SAFE_BOOL = frozenset({"-0", "--null", "-r", "--no-run-if-empty", "-t", "--verbose"})
_XARGS_SAFE_NUM = frozenset({"-n", "-P", "-L", "-s", "--max-args", "--max-procs", "--max-lines", "--max-chars"})


def _xargs_command(args: list) -> Optional[list]:
    """The command xargs runs when only safe, unambiguous options precede it: [] when none is named (xargs
    then runs `echo`), or None when any unknown, combined, or legacy option appears."""
    i, repls = 0, []
    while i < len(args) and args[i].startswith("-"):
        arg = args[i]
        if arg == "--":
            i += 1
            break
        if arg in _XARGS_SAFE_BOOL:
            i += 1
        elif arg in _XARGS_SAFE_NUM:
            if i + 1 >= len(args) or not args[i + 1].isdigit():
                return None
            i += 2
        elif arg == "-I":
            if i + 1 >= len(args) or not args[i + 1]:
                return None
            repls.append(args[i + 1])
            i += 2
        elif arg.startswith("-I") and len(arg) > 2:
            repls.append(arg[2:])
            i += 1
        elif "=" in arg:
            opt, val = arg.split("=", 1)
            if opt in _XARGS_SAFE_NUM and val.isdigit():
                i += 1
            else:
                return None
        else:
            return None
    inner = args[i:]
    if inner and any(r in inner[0] for r in repls):
        return None  # replace-str inside command name could rewrite a reader into a writer
    return inner


def _copied(name: str, args: list) -> list:
    """The places `cp`, `mv`, `ln` or `install` write. A folder target as a whole only when `cp -r` copies into it
    or a source is a glob; else the entries named after each source. `mv` also removes its sources."""
    folder = _option_value(args, ("-t", "--target-directory"))
    plain, skip = [], False
    for arg in args:
        if skip:
            skip = False
        elif arg in ("-t", "--target-directory", "-S", "--suffix", "-m", "--mode", "-o", "--owner", "-g", "--group"):
            skip = True
        elif not arg.startswith("-") or arg == "-":
            plain.append(arg)
    if folder is None:
        if len(plain) < 2:
            return []
        folder, sources = plain[-1], plain[:-1]
    else:
        sources = plain
    flags = "".join(a[1:] for a in args if a.startswith("-") and not a.startswith("--"))
    whole = name == "cp" and (bool(set(flags) & set("rRa")) or "--recursive" in args or "--archive" in args)
    whole = whole or any(_GLOB_CHARS.intersection(s) for s in sources)
    out = [(s, None) for s in sources] if name == "mv" else []
    names = None if whole else tuple(os.path.basename(s.rstrip("/")) or s for s in sources)
    return out + [(folder, names)]


def _option_value(args: list, options: tuple) -> Optional[str]:
    """The value of the last of ``options`` in ``args`` (`-C dir`, `--directory=dir`), or None."""
    value = None
    for i, arg in enumerate(args):
        if arg in options and i + 1 < len(args):
            value = args[i + 1]
        for option in options:
            if option.startswith("--") and arg.startswith(option + "="):
                value = arg.split("=", 1)[1]
    return value


def _tar_extracts(args: list) -> bool:
    first = args[0] if args else ""
    return (("x" in first and not first.startswith("-"))
            or any(a.startswith("-") and not a.startswith("--") and "x" in a for a in args)
            or bool({"--extract", "--get"} & set(args)))


class _OnlyNamed(tuple):
    """The name patterns a `find` expression requires of every entry it acts on."""


def _find_names(args: list) -> "Optional[_OnlyNamed]":
    """The `-name`/`-iname` patterns of a `find` expression, or None when it may act on any entry (no such test,
    or an `-o`, a `!` or a path test)."""
    if {"-o", "-or", "!", "-not", "-path", "-wholename", "-regex", "-iregex", "-ipath"} & set(args):
        return None
    names = [args[i + 1].lower() for i, a in enumerate(args[:-1]) if a in ("-name", "-iname")]
    return _OnlyNamed(names) if names else None


def _replaced_kinds(command: str, home: Path, user_home: str, start: str, targets: _Targets) -> set:
    """Which kinds the places a shell command replaces are (_replaced), relative ones read in the shell's folder
    ``start`` (`tar -C rel` too), or in each folder the command names when that is unknown."""
    return _replaced_kinds_multi(command, home, user_home, [start], targets)


def _replaced_kinds_multi(command: str, home: Path, user_home: str, shell_starts: list,
                          targets: _Targets, *, replaced_info: Optional[tuple] = None,
                          var_cache: Optional[dict] = None, dir_links: Optional[dict] = None) -> set:
    """Union of ``_replaced_kinds`` over candidate shell start folders, parsing ``command`` only once."""
    replaced, here = _replaced(command) if replaced_info is None else replaced_info
    if not replaced and not here:
        return set()
    if var_cache is None:
        var_cache = {}
    if dir_links is None:
        dir_links = {}
    found = set()
    if here:
        for ss in shell_starts:
            if ss:
                found |= targets.at(ss, home, var_cache, dir_links)
    if not replaced:
        return found
    need_named = any(not ss for ss in shell_starts)
    named = ({w for w in _words(_expand_vars(command.translate(_QUOTES), home, user_home), user_home)
              if os.path.isabs(w) and not _GLOB_CHARS.intersection(w)} if need_named else set())
    bases = sorted({ss for ss in shell_starts if ss} | named)
    dir_kinds_cache: dict = {b: targets.at(b, home, var_cache, dir_links) for b in bases}
    holder_roots = targets.holders | {"/"}
    holder_bases = [b for b in bases if b.lower() in holder_roots]
    safe_walk_bases = {
        b for b in bases
        if not (dir_kinds_cache[b] & {"code", "data"})
        and not any(v.lower() in holder_roots for v in _cached_path_variants(b, var_cache, dir_links))
    }
    base_info = {b: _dir_info(b, dir_links) for b in safe_walk_bases}
    base_pfx = {b: ("" if b == "/" else b) for b in bases}
    _lstat = os.lstat
    _islnk = stat.S_ISLNK
    use_dir_fd = _lstat in os.supports_dir_fd
    o_dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    seen_items: set = set()
    seen_pdirs: set = set()
    safe_single_seg: list = []  # (norm_rel, seg0, leaf) batched per safe base using dir_fd
    for raw_word, names in replaced:
        word = raw_word if ("$" not in raw_word and not raw_word.startswith("~")) else _expand(raw_word, home, user_home)
        item_key = (word, tuple(names) if isinstance(names, list) else names)
        if item_key in seen_items:
            continue
        seen_items.add(item_key)
        if isinstance(names, _OnlyNamed):  # `find -name x -delete` spares every other name
            guarded = targets.names()
            if not any(fnmatch.fnmatchcase(n, pattern) for n in guarded for pattern in names):
                continue
            places = [word] if os.path.isabs(word) else [os.path.join(b, word) for b in bases]
            for place in places:
                found |= targets.at(os.path.normpath(place), home, var_cache, dir_links)
            continue
        if names is None:
            has_glob = bool(_GLOB_CHARS.intersection(word))
            if not os.path.isabs(word) and not has_glob and ".." not in word.split("/"):
                norm_rel = os.path.normpath(word)
                rel_parent, leaf = os.path.split(norm_rel)
                if leaf and leaf not in (".", ".."):
                    is_guarded = _is_guarded_name(leaf, targets)
                    rel_segs = rel_parent.split("/") if rel_parent else ()
                    n_segs = len(rel_segs)
                    if n_segs == 1 and not is_guarded and safe_walk_bases:
                        safe_single_seg.append((norm_rel, rel_segs[0], leaf))
                        rem_bases = [b for b in bases if b not in safe_walk_bases]
                    else:
                        rem_bases = bases
                    for b in rem_bases:
                        walk_safe = False
                        pdir = b
                        if n_segs and b in safe_walk_bases:
                            pruned = False
                            cur = b
                            for seg_i, seg in enumerate(rel_segs):
                                links, dirs_links = base_info[b] if seg_i == 0 else _dir_info(cur, dir_links)
                                if links is None or seg in links:
                                    break
                                if dirs_links is not None and seg not in dirs_links:
                                    pruned = True
                                    break
                                cur = f"{'' if cur == '/' else cur}/{seg}"
                            else:
                                walk_safe = True
                            if pruned:
                                continue
                            pdir = cur if walk_safe else f"{base_pfx[b]}/{rel_parent}"
                        elif rel_parent:
                            pdir = f"{base_pfx[b]}/{rel_parent}"
                        if walk_safe:
                            pk = set()
                        else:
                            pk = dir_kinds_cache.get(pdir)
                            if pk is None:
                                pk = targets.at(pdir, home, var_cache, dir_links)
                                dir_kinds_cache[pdir] = pk
                            if pk & {"code", "data"}:
                                found |= pk & {"code", "data"}
                        full_leaf = f"{'' if pdir == '/' else pdir}/{leaf}"
                        if not is_guarded:
                            cached_dir = dir_links.get(pdir, _UNSET)
                            if cached_dir is not _UNSET:
                                links = cached_dir[0]
                                if links is not None and leaf not in links:
                                    continue
                            elif walk_safe and pdir not in seen_pdirs:
                                seen_pdirs.add(pdir)
                                try:
                                    if not _islnk(_lstat(full_leaf).st_mode):
                                        continue
                                except (OSError, ValueError):
                                    continue
                            else:
                                links = _dir_symlinks(pdir, dir_links)
                                if links is not None and leaf not in links:
                                    continue
                        found |= targets.at(full_leaf, home, var_cache, dir_links)
                    continue
            if has_glob and not os.path.isabs(word) and ".." not in word.split("/"):
                for b in holder_bases:
                    found |= targets.glob(os.path.normpath(os.path.join(b, word)).lower())
            else:
                places = [word] if os.path.isabs(word) else [os.path.join(b, word) for b in bases]
                for place in places:
                    found |= targets.at(os.path.normpath(place), home, var_cache, dir_links)
            continue
        places = [word] if os.path.isabs(word) else [os.path.join(b, word) for b in bases]
        for place in places:
            place = os.path.normpath(place)
            if os.path.isdir(place) or word.endswith("/"):
                pk = dir_kinds_cache.get(place)
                if pk is None:
                    pk = targets.at(place, home, var_cache, dir_links)
                    dir_kinds_cache[place] = pk
                if pk & {"code", "data"}:
                    found |= pk & {"code", "data"}
                place_links = _dir_symlinks(place, dir_links)
                for n in dict.fromkeys(names):
                    if ("/" not in n and n not in (".", "..") and not _GLOB_CHARS.intersection(n)
                            and not _is_guarded_name(n, targets) and place_links is not None and n not in place_links):
                        continue
                    found |= targets.at(os.path.normpath(os.path.join(place, n)), home, var_cache, dir_links)
            else:
                found |= targets.at(place, home, var_cache, dir_links)
    if safe_single_seg:
        for b in bases:
            if b not in safe_walk_bases:
                continue
            b_links, b_dirs_links = base_info[b]
            b_pfx = base_pfx[b]
            if b_links is not None and not b_links and b_dirs_links is not None and not b_dirs_links:
                continue
            fd = None
            if use_dir_fd:
                try:
                    fd = os.open(b, o_dir_flags)
                except (OSError, ValueError):
                    fd = None
            try:
                seen_segs: set = set()
                for norm_rel, seg0, leaf in safe_single_seg:
                    if b_links is not None and seg0 not in b_links:
                        if b_dirs_links is not None and seg0 not in b_dirs_links:
                            continue
                        if seg0 not in seen_segs:
                            seen_segs.add(seg0)
                            try:
                                st = _lstat(norm_rel, dir_fd=fd) if fd is not None else _lstat(f"{b_pfx}/{norm_rel}")
                                if not _islnk(st.st_mode):
                                    continue
                            except (OSError, ValueError):
                                continue
                            found |= targets.at(f"{b_pfx}/{norm_rel}", home, var_cache, dir_links)
                            continue
                        pdir = f"{b_pfx}/{seg0}"
                        links = _dir_symlinks(pdir, dir_links)
                        if links is not None and leaf not in links:
                            continue
                        found |= targets.at(f"{pdir}/{leaf}", home, var_cache, dir_links)
                        continue
                    pdir = f"{b_pfx}/{seg0}"
                    pk = dir_kinds_cache.get(pdir)
                    if pk is None:
                        pk = targets.at(pdir, home, var_cache, dir_links)
                        dir_kinds_cache[pdir] = pk
                    if pk & {"code", "data"}:
                        found |= pk & {"code", "data"}
                    links = _dir_symlinks(pdir, dir_links)
                    if links is not None and leaf not in links:
                        continue
                    found |= targets.at(f"{pdir}/{leaf}", home, var_cache, dir_links)
            finally:
                if fd is not None:
                    os.close(fd)
    return found


def _names_settings_key(lowered: str, tool_name: str) -> bool:
    """In a shell command a settings key alone is only a word (a commit message, a grep). It counts beside the
    name of a settings file. In code it counts alone, as code is never judged a reader."""
    return (any(key in lowered for key in _SETTINGS_KEYS)
            and (tool_name != "terminal" or any(name in lowered for name in _SETTINGS_FILES)))


def _hermes_changes_here(lowered: str, home: Optional[Path]) -> bool:
    """Whether a `hermes` call changes this profile's settings or this plugin: `-p <another profile>`, a
    plugins verb on another plugin and a tools verb on another platform do not."""
    here = _mod("profile").current_name(home) if home is not None else ""
    for m in _HERMES_CALL_RE.finditer(lowered):
        profile = _PROFILE_FLAG_RE.search(m.group("flags"))
        if here and profile and profile.group(1) != here:
            continue
        tools = m.group("tools")
        if tools is not None and not _MENTION_TOOLS_RE.search(tools):
            continue
        args = m.group("plugin")
        if args is not None:
            names = [a for a in args.split() if not a.startswith("-")]
            if names and not any(PLUGIN_DIR in a for a in names):
                continue
        return True
    return False


def _skip_lc(command: str, pos: int) -> int:
    """Advance past any consecutive POSIX `\\\n` line continuations starting at ``pos``."""
    n = len(command)
    while pos + 1 < n and command[pos] == "\\" and command[pos + 1] == "\n":
        pos += 2
    return pos


def _normalize_shell_text(command: str) -> str:
    """Comment- and continuation-normalized shell text; fails closed on unparseable constructs by collapsing
    `\\\n` so path/hint/move scans never miss split names (`co\\\nnfig.yaml`, `c\\\nd`)."""
    stripped = _strip_shell_comments(command)
    return stripped if stripped is not None else command.replace("\\\n", "")


def _strip_shell_comments(command: str) -> Optional[str]:
    """Single-pass POSIX shell comment and `\\\n` line-continuation stripper: removes `#...` comments that
    begin a word after whitespace at top level and removes unquoted/double-quoted `\\\n` continuations in
    lockstep so `# '` comments never desync line continuations and split delimiters (`$\\\n'`, `$\\\n{`,
    `"$\\\n(`, `<\\\n<`) cannot evade detection; keeps `a#b` and quoted `#`, never treats `\r` as whitespace,
    and returns None (fail closed) on ANSI-C `$'...'`, unclosed quotes, or `#` inside grouping/brackets/
    parameter-expansion/backticks/heredocs where bash may not treat `#` as a comment."""
    if "#" not in command and "\\\n" not in command and "'" not in command and '"' not in command:
        return command
    if len(command) <= 200_000:
        return _strip_shell_comments_cached(command)
    return _strip_shell_comments_impl(command)


@functools.lru_cache(maxsize=64)
def _strip_shell_comments_cached(command: str) -> Optional[str]:
    return _strip_shell_comments_impl(command)


def _strip_shell_comments_impl(command: str) -> Optional[str]:
    out, quote, i, n, at_word_start = [], "", 0, len(command), True
    paren_depth = bracket_depth = param_depth = 0
    has_backtick = has_heredoc = unbalanced = has_dquote_expansion = after_rparen = False
    while i < n:
        c = command[i]
        if c == "\\" and i + 1 < n and command[i + 1] == "\n":
            if has_dquote_expansion or has_backtick or has_heredoc or unbalanced:
                return None
            if quote != "'":
                # POSIX line continuation joins adjacent characters without introducing whitespace.
                i += 2
                continue
        if c == "\\" and quote != "'" and i + 1 < n:
            out.append(command[i:i + 2])
            i += 2
            at_word_start = False
            after_rparen = False
            continue
        if quote:
            if quote == '"' and (c == "`" or (c == "$" and (j := _skip_lc(command, i + 1)) < n and command[j] in "({")):
                has_dquote_expansion = True
            if c == quote:
                quote = ""
            out.append(c)
            at_word_start = False
            after_rparen = False
            i += 1
            continue
        if c in "'\"":
            quote = c
            out.append(c)
            at_word_start = False
            after_rparen = False
            i += 1
            continue
        if c == "#" and at_word_start:
            if (paren_depth or bracket_depth or param_depth or has_backtick
                    or has_heredoc or unbalanced or has_dquote_expansion or after_rparen):
                return None
            while i < n and command[i] != "\n":
                i += 1
            after_rparen = False
            continue
        if c == "`":
            has_backtick = True
        elif c == "<" and (j := _skip_lc(command, i + 1)) < n and command[j] == "<":
            has_heredoc = True
        elif c == "$":
            j = _skip_lc(command, i + 1)
            if j < n and command[j] == "'":
                return None
            if j < n and command[j] == "{":
                param_depth += 1
                out.append("${")
                at_word_start = False
                after_rparen = False
                i = j + 1
                continue
        elif c == "{" and param_depth > 0:
            param_depth += 1
        elif c == "}" and param_depth > 0:
            param_depth -= 1
        elif c == "(":
            paren_depth += 1
        elif c == ")":
            if paren_depth > 0:
                paren_depth -= 1
            else:
                unbalanced = True
        elif c == "[":
            bracket_depth += 1
        elif c == "]":
            if bracket_depth > 0:
                bracket_depth -= 1
            else:
                unbalanced = True
        out.append(c)
        if c == ")":
            at_word_start = True
            after_rparen = True
        elif c in " \t\n;|&(":
            at_word_start = True
            after_rparen = False
        else:
            at_word_start = False
            after_rparen = False
        i += 1
    if quote:
        return None
    res = "".join(out)
    return None if "$'" in res else res


def _pipeline(command: str, *, allow_stdin: bool = False) -> Optional[list]:
    """The command's parts between `|`, `;` and `&&`, each a list of words. None when it redirects into a
    file, substitutes a command, uses ANSI-C quoting, opens a subshell or cannot be split."""
    use_stdin = allow_stdin and ("<" in command)
    if len(command) <= 200_000:
        res = _pipeline_cached(command, use_stdin)
    else:
        res = _pipeline_impl(command, use_stdin)
    return None if res is None else [list(p) for p in res]


@functools.lru_cache(maxsize=64)
def _pipeline_cached(command: str, allow_stdin: bool) -> Optional[tuple]:
    return _pipeline_impl(command, allow_stdin)


def _pipeline_impl(command: str, allow_stdin: bool) -> Optional[tuple]:
    stripped = _strip_shell_comments(command)
    if stripped is None:
        return None
    text = _HARMLESS_REDIRECT_RE.sub(" ", stripped).replace("\n", " ; ")
    if "`" in text or "$(" in text:
        return None
    lexer = shlex.shlex(text, posix=True, punctuation_chars=True)
    lexer.whitespace = " \t\n"
    lexer.whitespace_split = True
    lexer.commenters = ""  # shlex would cut `a#b; sed -i ...` at the `#`, the shell does not
    parts: list = [[]]
    skip_next = False
    try:
        for token in lexer:
            if skip_next:
                if _SHELL_OPERATORS.issuperset(token):
                    return None
                skip_next = False
                continue
            if not _SHELL_OPERATORS.issuperset(token):
                parts[-1].append(token)
            elif allow_stdin and token == "<":
                skip_next = True
            elif _SHELL_OPERATORS.intersection(token) - {"|", ";", "&"}:
                return None
            else:
                parts.append([])
    except ValueError:
        return None
    return None if skip_next else tuple(tuple(p) for p in parts if p)


def _subcommand_with_rest(args: list, valued: frozenset) -> "tuple[str, list]":
    """The first argument that is neither an option nor an option's value, plus the arguments after it."""
    skip = False
    for idx, arg in enumerate(args):
        if skip or arg.startswith("-"):
            skip = not skip and arg in valued
            continue
        return arg, args[idx + 1:]
    return "", []


def _git_read_subcommand(sub: str, sub_args: list) -> bool:
    """Strictly read-only forms of git subcommands that also have mutating modes (`branch`, `remote`, `tag`)."""
    if sub == "branch":
        if not sub_args:
            return True
        listing = bool({"-l", "--list"} & set(sub_args))
        for arg in sub_args:
            if arg.startswith("-"):
                if arg not in _GIT_BRANCH_LIST_FLAGS and not arg.startswith(_GIT_BRANCH_LIST_PREFIXES):
                    return False
            elif not listing:
                return False
        return True
    if sub == "remote":
        if not sub_args or sub_args in (["-v"], ["--verbose"]):
            return True
        return (sub_args[0] in ("show", "get-url")
                and all((not a.startswith("-")) or a in ("-n", "--all", "--push") for a in sub_args[1:]))
    if sub == "tag":
        if not sub_args:
            return True
        return (sub_args[0] in ("-l", "--list")
                and all((not a.startswith("-")) or a in _GIT_TAG_LIST_FLAGS
                        or a.startswith(_GIT_TAG_LIST_PREFIXES) for a in sub_args))
    return False


def _hermes_reads(args: list) -> bool:
    """Whether a `hermes` CLI invocation only reads or prints help/version; valued flags strictly consume their
    following value token so `-p status config set ...` never mistakes the profile name for a read verb, and
    trailing flags are checked so mutating flags like `doctor --fix` / `--ack` never pass."""
    before_dd = args[:args.index("--")] if "--" in args else args
    if before_dd in (["--version"], ["-V"]):
        return True
    i = 0
    while i < len(before_dd):
        arg = before_dd[i]
        if arg in ("--help", "-h"):
            return True
        if arg in _HERMES_VALUED_FLAGS:
            if i + 1 >= len(before_dd):
                return False
            i += 2
            continue
        if arg.startswith("--") and "=" in arg and arg.split("=", 1)[0] in _HERMES_VALUED_FLAGS:
            i += 1
            continue
        if arg in _HERMES_BOOL_FLAGS:
            i += 1
            continue
        if arg.startswith("-"):
            return False
        break
    rest = [a.lower() for a in before_dd[i:]]
    if "--help" in rest or "-h" in rest:
        return True
    if not rest:
        return False
    if rest[0] in _HERMES_READ_SOLO:
        allowed = _HERMES_DOCTOR_FLAGS if rest[0] == "doctor" else _HERMES_SOLO_FLAGS
        return all(a in allowed for a in rest[1:])
    if rest[0] in _HERMES_READ_VERBS and len(rest) >= 2 and rest[1] in _HERMES_READ_VERBS[rest[0]]:
        return all((not a.startswith("-")) or a in _HERMES_SUB_FLAGS for a in rest[2:])
    return False


def _part_reads(words: list) -> bool:
    """Whether one part of a pipeline can only read: a reader without a writing argument, `hermes config get`,
    or a `hermes` call that only prints its help."""
    name, args = words[0].rpartition("/")[2], words[1:]
    if name == "[[":
        return len(args) >= 2 and args[-1] == "]]"
    if name == "hermes":
        return _hermes_reads(args)
    if name == "xargs":
        inner = _xargs_command(args)
        return inner is not None and (not inner or inner[0].rpartition("/")[2] in _UNCONDITIONAL_READERS)
    if name == "docker" and args[:1] == ["compose"]:
        name, args = "docker-compose", args[1:]
    if name in _SUBCOMMAND_READERS:
        valued, subcommands, writes = _SUBCOMMAND_READERS[name]
        sub, sub_args = _subcommand_with_rest(args, valued)
        if sub not in subcommands and not (name == "git" and _git_read_subcommand(sub, sub_args)):
            return False
    elif name in _READERS:
        writes = _READERS[name]
    else:
        return False
    if _long_writes(args, _LONG_WRITERS.get(name, ())):
        return False
    return writes is None or not any(writes.fullmatch(arg) for arg in args)


def _long_writes(args: list, longs: tuple) -> bool:
    """Whether an argument is a writing long option or the start of one (`--in` for `--in-place`)."""
    for arg in args:
        if arg.startswith("--") and len(arg) > 2:
            given = arg[2:].split("=", 1)[0]
            if any(option.startswith(given) for option in longs):
                return True
    return False


def _only_reads(command: str) -> bool:
    """Whether a shell command can only read: every part of its pipeline reads and nothing is redirected into
    a file. Judging part by part would let `ls .env | xargs rm` pass."""
    parts = _pipeline(command, allow_stdin=True)
    return parts is not None and all(_part_reads(words) for words in parts)


# Each kind of thing a call can change, in the order the guard names them, with its sentence.
_WHAT = {
    "code": "runs a command that can change Forgebrücke's own code",
    "data": "runs a command that can change Forgebrücke's own data",
    "settings": "runs a command that touches config.yaml, .env or the plugin's settings",
    "hermes": "changes Hermes settings through the hermes command",
    "setting": "saves a Forgebrücke setting through its page's route",
    "merge": "merges a pull request through Forgebrücke's page route, with your own token",
    "comment": "posts a comment as you through Forgebrücke's page route, with your own token",
    "park": "parks a pull request on Forgebrücke's desk through its page route",
    "unpark": "brings a parked pull request back through Forgebrücke's page route",
    "reviewer-profile": "creates a reviewer profile through Forgebrücke's page route",
    "reload-tokens": "reloads Forgebrücke's tokens through Forgebrücke's page route",
    "holder": "runs a command that can change a folder that holds Forgebrücke's settings, data or code",
}


# `cp` and `tar` (creating an archive) read their sources and write one place. With only these options, the
# written place is all that counts; any other option (`--remove-files`, `-t`, `--suffix`) leaves the whole
# command to the usual reading. So does a `cp` that may leave a link to its source: `-s`, `-l`, `-P`, `-d`, `-a`,
# or `-r` without `-L` (it copies a linked folder, such as the profile's plugin link, as a link), as a write
# through the link would change the source.
_CP_FLAGS = frozenset("RrpfinvuxLHT")
_CP_LONG = frozenset({"--recursive", "--force", "--verbose", "--update", "--no-clobber", "--interactive",
                      "--dereference", "--parents", "--preserve", "--one-file-system"})
_TAR_FLAGS = frozenset("czjJvp")
_TAR_LONG = frozenset({"--create", "--gzip", "--bzip2", "--xz", "--zstd", "--verbose", "--exclude-vcs"})


def _cp_written(args: list) -> Optional[list]:
    plain = []
    for arg in args:
        if arg.startswith("--") and len(arg) > 2:
            if arg not in _CP_LONG and not arg.startswith(("--preserve=", "--no-preserve=")):
                return None
        elif arg.startswith("-") and len(arg) > 1:
            if not set(arg[1:]) <= _CP_FLAGS:
                return None
        else:
            plain.append(arg)
    flags = "".join(a[1:] for a in args if a.startswith("-") and not a.startswith("--"))
    recursive = bool(set(flags) & set("rR")) or "--recursive" in args
    if recursive and "L" not in flags and "--dereference" not in args:
        return None
    return [plain[-1]] if len(plain) >= 2 else None


def _tar_written(args: list) -> Optional[list]:
    args, archive, create = list(args), None, False
    if args and not args[0].startswith("-"):  # the old form: `tar czf ARCHIVE ...`
        letters = args.pop(0)
        if not set(letters) <= _TAR_FLAGS | {"f"} or letters.count("f") > 1:
            return None
        create = "c" in letters
        if "f" in letters:
            if not args:
                return None
            archive = args.pop(0)
    while args:
        arg = args.pop(0)
        if arg in ("-C", "--directory", "-f", "--file"):
            if not args:
                return None
            value = args.pop(0)
            archive = value if arg in ("-f", "--file") else archive
        elif arg.startswith("--file="):
            archive = arg.split("=", 1)[1]
        elif arg.startswith(("--directory=", "--exclude=")) or arg in _TAR_LONG:
            create = create or arg == "--create"
        elif arg.startswith("-") and len(arg) > 1 and not arg.startswith("--"):
            letters = arg[1:]
            if not set(letters) <= _TAR_FLAGS | {"f"} or ("f" in letters and not letters.endswith("f")):
                return None
            create = create or "c" in letters
            if letters.endswith("f"):
                if not args:
                    return None
                archive = args.pop(0)
        elif arg.startswith("-"):
            return None
    if not create or archive is None:
        return None
    return [] if archive == "-" else [archive]


_TEE_SAFE_FLAGS = frozenset({"-a", "--append", "-i", "--ignore-interrupts"})


def _reader_redirect_targets(command: str) -> Optional[list]:
    """When a command has readable names, no folder moves or settings hints, and every part is a pure reader
    (or a `tee` sink with only append/ignore flags) whose only write is output redirection or `tee` targets
    (`du -sh * > /tmp/sizes.txt`, `ls <home> | tee /tmp/listing.txt`), return the written target words; else None."""
    stripped = _strip_shell_comments(command)
    if (stripped is None or "$'" in stripped or "$(" in stripped or "`" in stripped
            or (">" not in stripped and "tee" not in stripped)):
        return None
    unquoted_low = re.sub(r"\\(.)", r"\1", stripped.translate(_QUOTES)).lower()
    if (_MOVE_RE.search(command) or _MOVE_RE.search(stripped)
            or any(h in unquoted_low for h in _HINTS) or not _names_readable(command)):
        return None
    text = _HARMLESS_REDIRECT_RE.sub(" ", stripped).replace("\n", " ; ")
    lexer = shlex.shlex(text, posix=True, punctuation_chars=True)
    lexer.whitespace = " \t\n"
    lexer.whitespace_split = True
    lexer.commenters = ""
    try:
        tokens = list(lexer)
    except ValueError:
        return None
    parts: list = [[]]
    targets: list = []
    expect: Optional[str] = None
    for token in tokens:
        if expect is not None:
            if _SHELL_OPERATORS.issuperset(token):
                return None
            if expect == "out":
                targets.append(token)
            expect = None
            continue
        if not _SHELL_OPERATORS.issuperset(token):
            parts[-1].append(token)
        elif token == "<":
            expect = "in"
        elif ">" in token and "(" not in token and ")" not in token:
            expect = "out"
        elif _SHELL_OPERATORS.intersection(token) - {"|", ";", "&"}:
            return None
        else:
            parts.append([])
    if expect is not None:
        return None
    non_empty = [p for p in parts if p]
    if not non_empty:
        return None
    for p in non_empty:
        pname = p[0].rpartition("/")[2]
        if pname in ("cd", "pushd", "popd"):
            return None
        if pname == "tee":
            tee_files = []
            for arg in p[1:]:
                if arg.startswith("-"):
                    if arg not in _TEE_SAFE_FLAGS:
                        return None
                else:
                    tee_files.append(arg)
            if not tee_files:
                return None
            targets.extend(tee_files)
        elif not _part_reads(p):
            return None
    if not targets or any("$" in t or "!$" in t or "!*" in t for t in targets):
        return None
    return targets


def _written_only(command: str) -> Optional[str]:
    """For a lone `cp`/`tar c` with known options, or pure readers with output redirection, the places written
    as a command text; else None."""
    parts = _pipeline(command)
    if parts and len(parts) == 1:
        words = parts[0]
        name = words[0].rpartition("/")[2]
        written = _cp_written(words[1:]) if name == "cp" else _tar_written(words[1:]) if name == "tar" else None
        if written is not None:
            return " ".join(shlex.quote(w) for w in written)
    redirected = _reader_redirect_targets(command)
    return None if redirected is None else " ".join(shlex.quote(w) for w in redirected)


# Command names that can change the shell's folder without a `cd` in the text: a script read into the shell, or
# text run as a command. Shell words that only lead to the command name stay before it.
_FOLDER_UNSEEN = frozenset({
    "source", ".", "eval", "exec", "alias", "enable", "function", "coproc",
    "trap", "mapfile", "readarray", "shopt", "fc", "bind", "compgen", "complete",
})
_SHELL_WORDS = frozenset({"if", "then", "else", "elif", "fi", "do", "done", "while", "until", "for", "case", "esac",
                          "select", "!", "}"})
_TRANSPARENT_PREFIXES = frozenset({"builtin", "command", "time"})
_PLAIN_NAME_RE = re.compile(r"[\w./+:@%\[-]+")


_RAW_MULTI_OPS = ("&>>", "<<-", "<<<", "&&", "||", "|&", "&>", "<<", ">>", "<&", ">&", "<>", ">|")
_RAW_REDIR_OPS = frozenset({"<", ">", "<<", ">>", "<<<", "<<-", "<&", ">&", "<>", ">|", "&>", "&>>"})
_RAW_CMD_SEP_OPS = frozenset({"|", "||", "|&", ";", "&", "&&", "(", ")", "{", "\n"})


def _names_readable(command: str, scripts: bool = True) -> bool:
    """Whether the guard can read every command name in a shell text: each is a plain word (no quote, backslash or
    `$`, which can spell `cd` as `c\\d`, `'c'd` or `$go`) and, with ``scripts``, none can change the folder unseen
    (the folder for the session's next call; within a call the released guard trusted `source .env && ...`).
    Transparent shell prefixes (`builtin`, `command`, `time` and their flags) and leading/interleaved redirections
    (`</dev/null`, `2>/dev/null`, `2>&1`, `&>/dev/null`) keep the wrapped command checked."""
    words = _raw_words(command)
    if words is None:
        return False
    first, prefix_opts, skip_redir = True, False, False
    idx, n = 0, len(words)
    while idx < n:
        word = words[idx]
        if word in _RAW_REDIR_OPS:
            skip_redir = True
            idx += 1
            continue
        if word in _RAW_CMD_SEP_OPS:
            first, prefix_opts, skip_redir = True, False, False
            idx += 1
            continue
        if skip_redir:
            skip_redir = False
            idx += 1
            continue
        if first:
            if (idx + 1 < n and words[idx + 1] in _RAW_REDIR_OPS and words[idx + 1][0] in "<>"
                    and (word.isdigit() or (word.startswith("{") and word.endswith("}")))):
                idx += 1
                continue
            if _ASSIGNMENT_RE.match(word) or word in _SHELL_WORDS:
                prefix_opts = False
                idx += 1
                continue
            if not _PLAIN_NAME_RE.fullmatch(word):
                return False
            if word in _TRANSPARENT_PREFIXES:
                prefix_opts = True
                idx += 1
                continue
            if prefix_opts and word.startswith("-"):
                if word == "--":
                    prefix_opts = False
                idx += 1
                continue
            prefix_opts = False
            if scripts and word in _FOLDER_UNSEEN:
                return False
            first = False
        idx += 1
    return True


def _raw_words(command: str) -> Optional[tuple]:
    """The words of a shell text as written (quotes and backslashes kept) and its operators (adjacent multi-char
    operators preserved so `& >` stays distinct from `&>`); comments are stripped first so `# (` or `# '` never
    desyncs parsing, and double quotes use balanced scanning so nested quotes inside `"$(...)"`/`"${...}"`
    cannot swallow following commands. None when a quote is left open or ANSI-C `$'...'` quoting appears."""
    if len(command) <= 200_000:
        return _raw_words_cached(command)
    return _raw_words_impl(command)


@functools.lru_cache(maxsize=64)
def _raw_words_cached(command: str) -> Optional[tuple]:
    return _raw_words_impl(command)


def _parse_heredoc_delim(text: str, pos: int) -> "tuple[Optional[str], bool, int]":
    """Parse a POSIX heredoc operator (`<<` or `<<-`) and its delimiter starting at ``pos``.
    Returns ``(delim, strip_tabs, next_pos)``, or ``(None, False, pos)`` when malformed/unclosed."""
    n = len(text)
    if not text.startswith("<<", pos) or text.startswith("<<<", pos):
        return None, False, pos
    i = pos + 2
    strip_tabs = i < n and text[i] == "-"
    if strip_tabs:
        i += 1
    while i < n and text[i] in " \t":
        i += 1
    delim: list = []
    while i < n and text[i] not in " \t\n;|&()<>":
        ch = text[i]
        if ch == "\\" and i + 1 < n:
            if text[i + 1] == "\n":
                i += 2
                continue
            delim.append(text[i + 1])
            i += 2
        elif ch == "'":
            i += 1
            while i < n and text[i] != "'":
                delim.append(text[i])
                i += 1
            if i >= n:
                return None, False, pos
            i += 1
        elif ch == '"':
            i += 1
            while i < n and text[i] != '"':
                if text[i] == "\\" and i + 1 < n:
                    nxt = text[i + 1]
                    if nxt == "\n":
                        i += 2
                        continue
                    if nxt in '$`"\\':
                        delim.append(nxt)
                        i += 2
                        continue
                    delim.append("\\")
                    i += 1
                else:
                    delim.append(text[i])
                    i += 1
            if i >= n:
                return None, False, pos
            i += 1
        elif ch in "$`":
            return None, False, pos
        else:
            delim.append(ch)
            i += 1
    if not delim:
        return None, False, pos
    return "".join(delim), strip_tabs, i


def _consume_heredocs(text: str, pos: int, pending: list, buf: Optional[list]) -> "tuple[int, bool]":
    """Consume queued heredoc bodies starting at ``pos`` (just after the newline that triggered them).
    Appends consumed lines to ``buf`` when given. Returns ``(next_pos, all_closed)``."""
    n = len(text)
    i = pos
    all_closed = True
    for delim, strip_tabs in pending:
        found = False
        while i < n:
            nl = text.find("\n", i)
            end = n if nl == -1 else nl + 1
            line = text[i:n if nl == -1 else nl]
            if buf is not None:
                buf.append(text[i:end])
            i = end
            check = line.lstrip("\t") if strip_tabs else line
            if check == delim:
                found = True
                break
        if not found:
            all_closed = False
    pending.clear()
    return i, all_closed


def _raw_words_impl(command: str) -> Optional[tuple]:
    text = _strip_shell_comments(command)
    if text is None:
        return None
    out, word, quote, i, n = [], "", "", 0, len(text)
    while i < n:
        c = text[i]
        if c == "\\" and quote != "'" and i + 1 < n:
            word, i = word + text[i:i + 2], i + 2
            continue
        if quote:
            quote = "" if c == quote else quote
            word += c
            i += 1
            continue
        if c == '"':
            end, closed = _scan_balanced(text, i + 1, [], "dq")
            if not closed:
                return None
            seg = text[i + 1:end - 1]
            if (any(tok in seg for tok in ("$(", "${", "`"))
                    and (any(tok in seg for tok in ("'", '"', "\n", "#", "<<", "[[", "case"))
                         or seg.count("(") > seg.count("$("))):
                return None
            word += text[i:end]
            i = end
            continue
        if c == "'":
            quote, word = c, word + c
            i += 1
            continue
        if c in " \t\n" or c in _SHELL_OPERATORS:
            if word:
                out.append(word)
                word = ""
            if c == "\n":
                out.append(c)
                i += 1
                continue
            if c in _SHELL_OPERATORS:
                if c == "<" and text.startswith("<<", i) and not text.startswith("<<<", i):
                    return None
                matched = c
                for op in _RAW_MULTI_OPS:
                    if text.startswith(op, i):
                        matched = op
                        break
                out.append(matched)
                i += len(matched)
                continue
            i += 1
            continue
        word += c
        i += 1
    if quote:
        return None
    if word:
        out.append(word)
    return tuple(out)


def _has_outer_cd(command: str) -> bool:
    """Whether ``command`` mentions a folder-changing command outside verified subshell parentheses and quotes;
    comments are stripped first and heredocs, parameter expansions, command substitutions, `[[`, unbalanced or
    mid-word parens, and unparseable / `$'...'` inputs fail closed (True) so SessionFolders invalidates cwd."""
    text = _strip_shell_comments(command)
    if text is None:
        return True
    if not _CD_RE.search(text):
        return False
    if any(tok in text for tok in ("<<", "${", "$(", "`", "[[")):
        return True
    outer, quote, depth, i, n, at_cmd_start = [], "", 0, 0, len(text), True
    while i < n:
        c = text[i]
        if c == "\\" and quote != "'" and i + 1 < n:
            at_cmd_start = False
            i += 2
            continue
        if quote:
            if c == quote:
                quote = ""
            at_cmd_start = False
            i += 1
            continue
        if c in "'\"":
            quote = c
            at_cmd_start = False
            i += 1
            continue
        if c == "(":
            if depth == 0 and not at_cmd_start:
                return True  # mid-word `(` is not a subshell: fail closed
            depth += 1
            outer.append(" ")
            at_cmd_start = True
        elif c == ")":
            if depth == 0:
                return True  # unbalanced: fail closed
            depth -= 1
            outer.append(" ")
            at_cmd_start = False
        else:
            if depth == 0:
                outer.append(c)
            at_cmd_start = c in " \t\n;|&("
        i += 1
    if quote or depth != 0:
        return True
    return bool(_CD_RE.search("".join(outer)))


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
        readable = _names_readable(command)
        if readable and not _has_outer_cd(command):
            return
        before = self.where(key)
        after: Optional[frozenset] = None
        if readable and before is not None and home is not None:
            moves = {(folder, tuple(_start_folders(command, folder, Path(home), user_home, _CD_RE)))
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


def settings_touch(tool_name: str, args: Any, home: Optional[Path], *,
                   cwds: Optional[frozenset] = None) -> Optional[str]:
    """What a tool call would change in this profile's guardrails, or None. A heuristic over the call's
    text: it catches the direct routes (editing config.yaml or .env, `hermes config set`, toggling the
    plugin), not a determined script, which is why Hermes' own approvals stay on for the shell. ``cwds`` are
    the folders a call without a ``workdir`` may start in (``SessionFolders``); None when unknown."""
    if tool_name not in GUARDED_TOOLS or not isinstance(args, dict):
        return None
    if tool_name in ("write_file", "patch"):
        raw = str(args.get("path") or "")
        if not raw:
            return None
        for user_home in _user_homes(home):
            path = Path(_tilde(raw, user_home))
            places = [path] if path.is_absolute() or not cwds else [Path(c) / path for c in sorted(cwds)]
            for place in places:
                what = _file_touch(raw, place, home)
                if what:
                    return what
        return None
    text = str(args.get("command") or args.get("code") or "")
    workdir = args.get("workdir") if tool_name == "terminal" else None
    shell = tool_name == "terminal"
    if shell and _only_reads(text):
        return None
    written = _written_only(text) if shell else None
    lowered = (text if written is None else written).lower()
    sessions = sorted(cwds) if cwds and not workdir else [None]
    kind = _named(text, home, workdir, shell=shell, sessions=sessions, written=written)
    if kind is None and _names_settings_key(lowered, tool_name):
        kind = "settings"
    if kind is None and "hermes" in lowered and _hermes_changes_here(lowered, home):
        kind = "hermes"
    if kind is None:
        route = _PAGE_ROUTE_RE.search(lowered)
        kind = route.group(1) if route else None
    return _WHAT[kind] if kind else None


_SUBJECT_MAX = 120
_WORKDIR_MAX = 60
_ANSI_RE = re.compile(r"(?:\x1b\[|\x9b)[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07\x1b\n]*(?:\x07|\x1b\\)|\x1b[^\x1b\n]")
_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]+")
_SECRET_WORDS = (
    r"(?:token|secret|password|passwd|api[_-]?key|private[_-]?key|auth[_-]?key|access[_-]?key|"
    r"credential|authorization|oauth2[_-]?bearer|bearer[_-]?token)"
)
_SECRET_WORD_RE = re.compile(rf"(?i){_SECRET_WORDS}")
# Linear-time shell/YAML value: either a quoted (or ANSI-C `$'...'`) token or an unquoted run, followed by
# any shell-concatenated segments (`'foo'\''bar'`, `foo'bar'`, `foo"bar"`), without crossing a closing quote
# followed by whitespace or a shell separator (`'Header: val' -X POST`).
_QUOTED_ATOM = r"(?:\$'(?:\\.|[^'\\])*'|'[^']*'|\"(?:\\.|[^\"\\])*\")"
_UNQUOTED_CONT = (
    r"(?:\\.|'(?:(?![\s;|&)]|$)[^']*)'|\"(?:(?![\s;|&)]|$)(?:\\.|[^\"\\])*)\""
    r"|\$'(?:\\.|[^'\\])*'|[^'\"\s\\$]+|\$(?!'))"
)
_UNQUOTED_START = r"(?:\\.|[^'\"\s\\$]+|\$(?!'))"
_SECRET_VAL = rf"(?:{_QUOTED_ATOM}{_UNQUOTED_CONT}*|{_UNQUOTED_START}{_UNQUOTED_CONT}*)"
_ESC_DQUOTE_VAL = r'\\"(?:[^"\\]|\\(?!"))*\\"'
_ESC_SQUOTE_VAL = r"\\'(?:[^'\\]|\\(?!'))*\\'"
_AUTH_SCHEMES = (
    r"(?:Bearer|Basic|Token|Digest|ApiKey|Api-Key|OAuth|Bot|Negotiate|DPoP|Signature|"
    r"AWS4-HMAC-SHA256|SSWS|HOBA|Mutual|Vapid|GNAP|PrivateToken)"
)

_AUTH_SCHEME_PREFIX_RE = re.compile(rf"(?i)^[ \t]*({_AUTH_SCHEMES})[ \t]+\S")
def _is_fstr_quote_at(text: str, pos: int, limit: int) -> bool:
    """Return True if the quote at ``pos`` is preceded by a Python f/t-string prefix within ``text[limit:pos]``."""
    if pos <= limit or text[pos - 1] not in "fFtTrR":
        return False
    p = pos - 1
    if p > limit and text[p - 1] in "fFtTrR":
        p -= 1
    if p > limit and (text[p - 1].isalnum() or text[p - 1] == "_"):
        return False
    return any(c in "fFtT" for c in text[p:pos])


def _skip_plain_py_quote(text: str, pos: int, unclosed_q_from: dict,
                         closed_q_memo: "Optional[dict]" = None) -> "Optional[int]":
    if closed_q_memo is not None and pos in closed_q_memo:
        return closed_q_memo[pos]
    n = len(text)
    ch = text[pos]
    tq = ch * 3
    if text.startswith(tq, pos):
        if pos >= unclosed_q_from.get(tq, n):
            return None
        q_end = pos + 3
        while q_end < n:
            if text[q_end] == "\\" and q_end + 1 < n:
                q_end += 2
            elif text.startswith(tq, q_end):
                res = q_end + 3
                if closed_q_memo is not None:
                    closed_q_memo[pos] = res
                return res
            else:
                q_end += 1
        unclosed_q_from[tq] = min(unclosed_q_from.get(tq, n), pos)
        return None
    if pos >= unclosed_q_from.get(ch, n):
        return None
    q_end = pos + 1
    while q_end < n and text[q_end] != ch:
        q_end += 2 if text[q_end] == "\\" and q_end + 1 < n else 1
    if q_end < n:
        res = q_end + 1
        if closed_q_memo is not None:
            closed_q_memo[pos] = res
        return res
    unclosed_q_from[ch] = min(unclosed_q_from.get(ch, n), pos)
    return None


def _skip_py_fstr(text: str, start_q: int, last_nl: int, fstr_memo: dict, unclosed_q_from: dict,
                  closed_q_memo: "Optional[dict]" = None) -> "Optional[int]":
    """O(n)-amortized PEP 701 Python f/t-string scanner starting at quote index ``start_q``."""
    if start_q in fstr_memo:
        res = fstr_memo[start_q]
        return None if res < 0 else res
    n = len(text)
    ch0 = text[start_q]
    d0 = ch0 * 3 if text.startswith(ch0 * 3, start_q) else ch0
    fstack: list = [("fstr", d0, start_q)]
    j = start_q + len(d0)
    while j < n and fstack:
        top = fstack[-1]
        if isinstance(top, tuple):
            _, delim, fpos = top
            if text[j] == "\\" and j + 1 < n:
                j += 2 if text[j + 1] not in "{}" else 1
                continue
            if text.startswith(delim, j):
                j += len(delim)
                fstack.pop()
                fstr_memo[fpos] = j
                continue
            if text[j] == "{":
                if j + 1 < n and text[j + 1] == "{":
                    j += 2
                else:
                    fstack.append("fexpr")
                    j += 1
                continue
            if text[j] == "}" and j + 1 < n and text[j + 1] == "}":
                j += 2
                continue
            j += 1
            continue
        if top == "fspec":
            if text[j] == "{":
                fstack.append("fexpr")
            elif text[j] == "}":
                fstack.pop()
            j += 1
            continue
        ch = text[j]
        if ch == "#" and j < last_nl:
            j = text.find("\n", j) + 1
            continue
        if ch in ("'", '"'):
            if _is_fstr_quote_at(text, j, start_q):
                if j in fstr_memo:
                    res = fstr_memo[j]
                    if res < 0:
                        break
                    j = res
                    continue
                dq = ch * 3 if text.startswith(ch * 3, j) else ch
                fstack.append(("fstr", dq, j))
                j += len(dq)
                continue
            q_end = _skip_plain_py_quote(text, j, unclosed_q_from, closed_q_memo)
            if q_end is not None:
                j = q_end
                continue
            j += 3 if text.startswith(ch * 3, j) else 1
            continue
        if ch == "{":
            fstack.append("fbrace")
        elif ch == "}":
            fstack.pop()
        elif ch == "(":
            fstack.append("fparen")
        elif ch == ")" and top == "fparen":
            fstack.pop()
        elif ch == "[":
            fstack.append("fbrack")
        elif ch == "]" and top == "fbrack":
            fstack.pop()
        elif ch == ":" and top == "fexpr" and not text.startswith(":=", j):
            fstack[-1] = "fspec"
        j += 1
    for item in fstack:
        if isinstance(item, tuple):
            fstr_memo[item[2]] = -1
    res = fstr_memo.get(start_q, -1)
    return None if res < 0 else res


def _scan_subscript_chain(raw: str, pos: int) -> "tuple[list[tuple[int, int]], int, bool, int]":
    """Scan one or more balanced `[...]` subscripts starting at ``raw[pos] == '['``, honoring shell quoting,
    parameter/command expansions, and Python PEP 701 f/t-strings. Returns ``(spans, end_pos, closed, open_depth)``."""
    rn = len(raw)
    spans: list[tuple[int, int]] = []
    fstr_memo: dict[int, int] = {}
    unclosed_q_from: dict[str, int] = {}
    last_nl = raw.rfind("\n")
    while pos < rn and raw[pos] == "[":
        open_p = pos
        pos += 1
        depth = 1
        while pos < rn and depth > 0:
            ch = raw[pos]
            if ch == "[":
                depth += 1
                pos += 1
            elif ch == "]":
                depth -= 1
                pos += 1
            elif ch in ("'", '"') and _is_fstr_quote_at(raw, pos, open_p):
                f_end = _skip_py_fstr(raw, pos, last_nl, fstr_memo, unclosed_q_from)
                if f_end is not None:
                    pos = f_end
                else:
                    pos = _scan_param_atom(raw, pos)
            else:
                pos = _scan_param_atom(raw, pos)
        if depth != 0:
            return spans, open_p, False, depth
        spans.append((open_p, pos))
    return spans, pos, bool(spans), 0


def _find_unmatched_rbrack(raw: str) -> int:
    """Return index of the first unquoted top-level `]` in ``raw`` (closing an earlier token's `[`), or -1."""
    rn = len(raw)
    pos = 0
    depth = 0
    fstr_memo: dict[int, int] = {}
    unclosed_q_from: dict[str, int] = {}
    last_nl = raw.rfind("\n")
    while pos < rn:
        ch = raw[pos]
        if ch == "[":
            depth += 1
            pos += 1
        elif ch == "]":
            if depth == 0:
                return pos
            depth -= 1
            pos += 1
        elif ch in ("'", '"') and _is_fstr_quote_at(raw, pos, 0):
            f_end = _skip_py_fstr(raw, pos, last_nl, fstr_memo, unclosed_q_from)
            pos = f_end if f_end is not None else _scan_param_atom(raw, pos)
        else:
            pos = _scan_param_atom(raw, pos)
    return -1


def _scan_tok_brackets(raw: str) -> "tuple[list[tuple[int, int]], int, int]":
    """Scan all top-level `[...]` spans and any trailing unclosed `[` anywhere in ``raw`` (honoring shell
    quotes, escapes, and PEP 701 f/t-strings). Returns ``(closed_spans, unclosed_pos, open_depth)``."""
    rn = len(raw)
    pos = 0
    closed_spans: list[tuple[int, int]] = []
    fstr_memo: dict[int, int] = {}
    unclosed_q_from: dict[str, int] = {}
    last_nl = raw.rfind("\n")
    while pos < rn:
        ch = raw[pos]
        if ch == "[":
            open_p = pos
            pos += 1
            depth = 1
            while pos < rn and depth > 0:
                c2 = raw[pos]
                if c2 == "[":
                    depth += 1
                    pos += 1
                elif c2 == "]":
                    depth -= 1
                    pos += 1
                elif c2 in ("'", '"') and _is_fstr_quote_at(raw, pos, open_p):
                    f_end = _skip_py_fstr(raw, pos, last_nl, fstr_memo, unclosed_q_from)
                    pos = f_end if f_end is not None else _scan_param_atom(raw, pos)
                else:
                    pos = _scan_param_atom(raw, pos)
            if depth != 0:
                return closed_spans, open_p, depth
            closed_spans.append((open_p, pos))
        elif ch in ("'", '"') and _is_fstr_quote_at(raw, pos, 0):
            f_end = _skip_py_fstr(raw, pos, last_nl, fstr_memo, unclosed_q_from)
            pos = f_end if f_end is not None else _scan_param_atom(raw, pos)
        else:
            pos = _scan_param_atom(raw, pos)
    return closed_spans, -1, 0


def _parse_assign_token(raw: str, unq: str) -> "Optional[tuple[str, str]]":
    """O(n) parser for shell assignment tokens (`VAR=v`, `VAR+=v`, `VAR[nested[0]]=v`, `[key]=v`,
    `CFG['api_token]']=v`), scanning raw quotes/escapes and PEP 701 f-strings inside `[...]` before
    falling back to `unq` only when raw brackets did not close cleanly."""
    rn = len(raw)
    pos = 0
    while pos < rn and (raw[pos].isalnum() or raw[pos] in "_.-"):
        pos += 1
    ident_end = pos
    if pos < rn and raw[pos] == "[":
        spans, end_pos, closed, _ = _scan_subscript_chain(raw, pos)
        if closed and spans:
            pos = end_pos
            if pos == rn:
                return None
            if raw[pos] == "+" and pos + 1 < rn and raw[pos + 1] == "=":
                pos += 1
            if raw[pos] == "=":
                lhs_raw = raw[:pos]
                lhs = ("".join(t[2] for t in _tokenize_shell_spans(lhs_raw))
                       if any(c in lhs_raw for c in "'\"\\") else lhs_raw)
                return lhs, raw[pos + 1:]
            if raw[pos] in "'\"\\":
                tail_unq = "".join(t[2] for t in _tokenize_shell_spans(raw[pos:]))
                if tail_unq.startswith("=") or tail_unq.startswith("+="):
                    lhs_raw = raw[:pos]
                    lhs = ("".join(t[2] for t in _tokenize_shell_spans(lhs_raw))
                           if any(c in lhs_raw for c in "'\"\\") else lhs_raw)
                    if tail_unq.startswith("+="):
                        return lhs + "+", tail_unq[2:]
                    return lhs, tail_unq[1:]
            return None
    elif ident_end > 0:
        if pos < rn and raw[pos] == "+" and pos + 1 < rn and raw[pos + 1] == "=":
            pos += 1
        if pos < rn and raw[pos] == "=":
            return raw[:pos], raw[pos + 1:]
    n = len(unq)
    pos = 0
    while pos < n and (unq[pos].isalnum() or unq[pos] in "_.-"):
        pos += 1
    ident_end = pos
    if pos < n and unq[pos] == "[":
        pos += 1
        depth = 1
        while pos < n and depth > 0:
            ch = unq[pos]
            if ch == "[":
                depth += 1
            elif ch == "]":
                depth -= 1
            pos += 1
        if depth != 0:
            return None
    elif ident_end == 0:
        return None
    if pos < n and unq[pos] == "+":
        pos += 1
    if pos < n and unq[pos] == "=":
        return unq[:pos], unq[pos + 1:]
    return None
_CURL_USER_FLAG_RE = re.compile(r"^(?:-[A-Za-z0-9#.:]*[uU]|--(?:proxy-)?user)$")
_CURL_USER_ATT_RE = re.compile(r"^(?:-[A-Za-z0-9#.:]*[uU]|--(?:proxy-)?user=)")
_CURL_HDR_FLAG_RE = re.compile(r"^(?:-[A-Za-z0-9#.:]*H|--(?:proxy-)?header)$")
_CURL_HDR_ATT_RE = re.compile(r"^(-[A-Za-z0-9#.:]*H|--(?:proxy-)?header=)(.+)$", re.S)
_SHELL_C_BINS = frozenset({"sh", "bash", "zsh", "dash", "ksh"})
_SHELL_LONG_VALUED_OPTS = frozenset({"--rcfile", "--init-file"})
_URL_SCHEME_STRICT = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+.-")


def _url_cred_spans(
    text: str,
    *,
    allow_spaces: bool = False,
    stop_quotes: bool = False,
    stop_after_at_ws: bool = False,
) -> "list[tuple[int, int]]":
    """Return ``(start, end)`` credential spans for ``scheme://user:pass@host`` in single-pass O(n) time."""
    if "://" not in text or "@" not in text:
        return []
    spans: list[tuple[int, int]] = []
    cur, n = 0, len(text)
    stop_chars = "/\n\r" if allow_spaces else ("/ \t\n\r'\"" if stop_quotes else "/ \t\n\r")
    while cur < n:
        idx = text.find("://", cur)
        if idx == -1:
            break
        if idx == 0 or text[idx - 1] not in _URL_SCHEME_STRICT:
            cur = idx + 3
            continue
        s = idx - 1
        has_alpha = False
        while s >= cur and text[s] in _URL_SCHEME_STRICT:
            c = text[s]
            if "A" <= c <= "Z" or "a" <= c <= "z":
                has_alpha = True
            s -= 1
        if not has_alpha:
            cur = idx + 3
            continue
        auth_start = idx + 3
        j = auth_start
        colon = -1
        at_pos = -1
        while j < n and text[j] not in stop_chars:
            ch = text[j]
            if allow_spaces and stop_after_at_ws and ch in " \t" and colon != -1 and at_pos > colon + 1:
                break
            if ch == ":" and colon == -1:
                colon = j
            elif ch == "@":
                at_pos = j
            j += 1
        if colon != -1 and at_pos > colon + 1:
            if (not allow_spaces or not any(c in " \t\n\r" for c in text[auth_start:colon])):
                if (at_pos - colon - 1 != 10 or not text.startswith("[REDACTED]", colon + 1)):
                    spans.append((colon + 1, at_pos))
        cur = at_pos + 1 if at_pos != -1 else idx + 3
    return spans


def _apply_redactions(text: str, spans: "list[tuple[int, int]]") -> str:
    if not spans:
        return text
    out: list[str] = []
    pos = 0
    for s, e in spans:
        out.append(text[pos:s])
        out.append("[REDACTED]")
        pos = e
    out.append(text[pos:])
    return "".join(out)


def _scrub_url_before_redacted(text: str) -> str:
    """Redact ``scheme://user:pass`` passwords that precede a ``[REDACTED]`` marker after KV scrubbing removed ``@``."""
    if "://" not in text or "[REDACTED]" not in text:
        return text
    n = len(text)
    out: list[str] = []
    pos, cur = 0, 0
    while cur < n:
        idx = text.find("://", cur)
        if idx == -1:
            break
        if idx == 0 or text[idx - 1] not in _URL_SCHEME_STRICT:
            cur = idx + 3
            continue
        s = idx - 1
        has_alpha = False
        while s >= cur and text[s] in _URL_SCHEME_STRICT:
            c = text[s]
            if "A" <= c <= "Z" or "a" <= c <= "z":
                has_alpha = True
            s -= 1
        if not has_alpha:
            cur = idx + 3
            continue
        j = idx + 3
        colon = -1
        while j < n and text[j] not in "/\n\r \t'\"@":
            if text[j] == ":" and colon == -1:
                colon = j
                break
            j += 1
        if colon != -1:
            k = colon + 1
            if text.startswith("[REDACTED]", k):
                cur = k + 10
                continue
            # Redact up to closing quote, `@`, `/`, newline, or `[REDACTED]`
            end_p = k
            while end_p < n and text[end_p] not in "/\n\r'\"@":
                if text.startswith("[REDACTED]", end_p):
                    end_p += 10
                    break
                end_p += 1
            if end_p > k:
                out.append(text[pos:k])
                out.append("[REDACTED]")
                pos = end_p
                cur = end_p
                continue
        cur = idx + 3
    if not pos:
        return text
    out.append(text[pos:])
    return "".join(out)


def _scrub_url_creds(
    text: str,
    *,
    allow_spaces: bool = False,
    stop_quotes: bool = False,
    stop_after_at_ws: bool = False,
) -> str:
    """Single-pass O(n) redactor for ``scheme://user:pass@host`` credentials regardless of leading flag prefixes."""
    spans = _url_cred_spans(
        text,
        allow_spaces=allow_spaces,
        stop_quotes=stop_quotes,
        stop_after_at_ws=stop_after_at_ws,
    )
    return _apply_redactions(text, spans)
_AUTH_IN_TOKEN_RE = re.compile(
    rf"(?i)(\bauthorization[ \t]*:[ \t]*(?:{_AUTH_SCHEMES}[ \t]+)?)((?:[^\\\r\n]|\\(?![rn]))+)"
)
_INLINE_HDR_LINE_RE = re.compile(
    r"(?im)((?:^|(?<=[\r\n])|(?<=\\[rn]))[ \t]*)([A-Za-z0-9_.-]+)[ \t]*:[ \t]*((?:[^\\\r\n]|\\(?![rn]))+)"
)

# All patterns below are strictly linear-time (disjoint branches, no overlapping quantifiers).
_AUTH_HDR_RE = re.compile(
    rf"(?i)(\bauthorization[ \t]*:[ \t]*(?:{_AUTH_SCHEMES}[ \t]+)?)([^'\"\n#<>;|&]+)"
)
_CURL_USER_FLAG_SCAN_RE = re.compile(
    r"(?<![A-Za-z0-9_-])(?:(-[A-Za-z0-9#.:]*?[uU])([ \t]*)|(--user|--proxy-user)([ \t]+|=))"
)
_CURL_USER_VAL_RE = re.compile(
    rf"(?:\$'((?:\\.|[^'\\:\n])*):(?:\\.|[^'\\\n])+'{_UNQUOTED_CONT}*|"
    rf"'([^':\n]*)(?::[^'\n]+'{_UNQUOTED_CONT}*|':{_SECRET_VAL})|"
    rf"\"((?:\\.|[^\"\\:\n])*)(?::(?:\\.|[^\"\\\n])+\"{_UNQUOTED_CONT}*|\":{_SECRET_VAL})|"
    rf"([^'\"\s:&|)]*):{_SECRET_VAL})"
)
_CFG_SET_RE = re.compile(
    rf"(?i)(\bconfig(?:ure)?(?:[ \t]+--?[A-Za-z][\w-]*)*[ \t]+(?:set[ \t]+)?)(\S+)([ \t]+)({_SECRET_VAL})"
)
_FLAG_TOK_RE = re.compile(r"(?<![A-Za-z0-9_-])--[A-Za-z0-9_-]+")
_FLAG_VAL_RE = re.compile(rf"([ \t]*=[ \t]*|[ \t]+)({_SECRET_VAL})")
_QUOTED_KV_KEY_RE = re.compile(r"(\\?['\"])([A-Za-z0-9_.-]+)\1([ \t]*(?::|\])[ \t]*)")
_QUOTED_ASSIGN_OP_RE = re.compile(r"(?:\+[ \t]*)?=[ \t]*")
_QUOTED_KV_VAL_RE = re.compile(rf"({_ESC_DQUOTE_VAL}|{_ESC_SQUOTE_VAL}|{_SECRET_VAL})")
_PLAIN_KV_KEY_RE = re.compile(r"(?<![A-Za-z0-9_.-])([A-Za-z0-9_.-]+)(?![A-Za-z0-9_.-])")
_PLAIN_KV_OP_RE = re.compile(r"[ \t]*(?:\+[ \t]*)?=[ \t]*|:[ \t]*")
_PARAM_OP_RE = re.compile(
    r"^([!#]?(?:[A-Za-z0-9_]+(?:\[[^\]\n]*\])?|[@*#?$!-]))(:?[-=?+]|##?|%%?|//?[^/]*/?)([\s\S]*)$"
)
_PARAM_SIMPLE_OP_RE = re.compile(r"(:?[-=?+]|##?|%%?)([\s\S]*)$")
_PARAM_VALUE_OPS = frozenset({"-", ":-", "=", ":=", "+", ":+", "?", ":?"})
_CASE_LEAD_KEYWORDS = frozenset({"if", "then", "else", "elif", "do", "while", "until", "!", "{", "time", "coproc"})
_RAW_TOKEN_PATTERNS = (
    (re.compile(r"\bsk-(?:proj-|live-|test-)?[A-Za-z0-9_-]{16,}\b"), "[REDACTED]"),
    (re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|glpat-[A-Za-z0-9_-]{16,})"),
     "[REDACTED]"),
    (re.compile(r"\b(?:xox[baprs]-[A-Za-z0-9-]{10,}|AKIA[0-9A-Z]{16})"), "[REDACTED]"),
    (re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b"), "[REDACTED]"),
)


_ANSI_C_SIMPLE = {"a": "\a", "b": "\b", "e": "\x1b", "E": "\x1b", "f": "\f", "n": "\n", "r": "\r",
                  "t": "\t", "v": "\v", "\\": "\\", "'": "'", '"': '"'}
_HEX_DIGITS = frozenset("0123456789abcdefABCDEF")
_OCT_DIGITS = frozenset("01234567")


def _decode_ansi_c_escape(text: str, pos: int) -> "tuple[str, int]":
    """Decode one backslash escape inside bash `$'...'` starting at the character after `\\`."""
    n = len(text)
    if pos >= n:
        return "\\", pos
    c = text[pos]
    if c in _ANSI_C_SIMPLE:
        return _ANSI_C_SIMPLE[c], pos + 1
    if c in ("x", "u", "U"):
        limit = 2 if c == "x" else 4 if c == "u" else 8
        end = pos + 1
        while end < n and end - (pos + 1) < limit and text[end] in _HEX_DIGITS:
            end += 1
        if end > pos + 1:
            cp = int(text[pos + 1:end], 16)
            if 0 <= cp <= 0x10FFFF and not (0xD800 <= cp <= 0xDFFF):
                return chr(cp), end
            return "\ufffd", end
    if c in _OCT_DIGITS:
        end = pos
        while end < n and end - pos < 3 and text[end] in _OCT_DIGITS:
            end += 1
        return chr(int(text[pos:end], 8) & 0xFF), end
    return c, pos + 1


_SCAN_CMD_FRAMES = frozenset({"sub", "paren", "paren_empty", "proc_sub", "case_body"})
_SCAN_IN_CMD_FRAMES = frozenset({
    "sub", "paren", "paren_empty", "proc_sub",
    "case_after_kw", "case_word", "case_in",
    "case_pat", "case_pat_cont", "case_body",
})
_SCAN_ARITH_FRAMES = frozenset({"arith", "arith_cmd", "arith_paren"})
_SCAN_DBRACKET_FRAMES = frozenset({"dbracket", "dbracket_grp", "dbracket_inner_paren"})
_ARITH_OP_CHARS = frozenset("+-*/%=<>&|^,?:!~")


def _scan_balanced(
    text: str,
    i: int,
    buf: list,
    initial: str = "dq",
) -> "tuple[int, bool]":
    """Single-pass non-recursive O(n) scanner for POSIX double-quoted strings (``initial='dq'``) and unquoted
    `${...}` parameter expansions (``initial='param'``), tracking nested `$(...)`, `${...}`, backticks,
    heredocs, `[[ ... ]]`, `#` comments inside `$(...)`, and command-position `case ... in pat) ... ;; esac`."""
    n = len(text)
    stack = [initial]
    cmd_start = [initial != "dq"]
    lead_prefix: list = [None]
    spec_case: list = [None]
    popped_case: list = [0]
    chain_popped: list = [0]
    has_ternary: list = [False]
    word_chars: list = []
    word_clean = True
    at_word_start = True
    pending_heredocs: list = []
    heredoc_broken = False
    heredoc_last: "Optional[tuple[dict[str, int], dict[str, int]]]" = None

    def _is_arith_heredoc(pos: int) -> bool:
        nonlocal heredoc_last
        if text.startswith("<<<", pos):
            return True
        if not text.startswith("<<", pos) or text.startswith("<<=", pos):
            return False
        delim, strip_tabs, next_pos = _parse_heredoc_delim(text, pos)
        if delim is None:
            return False
        if any(q in text[pos + 2:next_pos] for q in "'\"\\"):
            return True
        if heredoc_last is None:
            plain_last: dict[str, int] = {}
            tab_last: dict[str, int] = {}
            p = 0
            while p < n:
                ln_end = text.find("\n", p)
                line = text[p:n if ln_end == -1 else ln_end]
                plain_last[line] = p
                tab_last[line.lstrip("\t")] = p
                if ln_end == -1:
                    break
                p = ln_end + 1
            heredoc_last = (plain_last, tab_last)
        tbl = heredoc_last[1] if strip_tabs else heredoc_last[0]
        return tbl.get(delim, -1) > next_pos

    cmd_frames = _SCAN_CMD_FRAMES
    in_cmd_frames = _SCAN_IN_CMD_FRAMES
    arith_frames = _SCAN_ARITH_FRAMES

    def _push(frame: str, cstart: bool = False, lpref: "Optional[str]" = None) -> None:
        stack.append(frame)
        cmd_start.append(cstart)
        lead_prefix.append(lpref)
        spec_case.append(None)
        popped_case.append(0)
        chain_popped.append(chain_popped[-1] if (frame == "arith_paren" and chain_popped) else 0)
        has_ternary.append(False)

    def _pop() -> None:
        stack.pop()
        cmd_start.pop()
        lead_prefix.pop()
        spec_case.pop()
        popped_case.pop()
        chain_popped.pop()
        has_ternary.pop()

    def _unwind_arith() -> bool:
        """Convert speculative `arith`/`arith_cmd` (plus nested `arith_paren`s and any speculatively popped
        case-pattern parens) into nested subshell/case frames when non-arithmetic shell syntax appears."""
        idx = len(stack) - 1
        while idx >= 0 and stack[idx] == "arith_paren":
            idx -= 1
        if idx < 0 or stack[idx] not in ("arith", "arith_cmd"):
            return False
        kind = stack[idx]
        saved_popped = popped_case[idx:]
        del stack[idx:]
        del cmd_start[idx:]
        del lead_prefix[idx:]
        del spec_case[idx:]
        del popped_case[idx:]
        del chain_popped[idx:]
        del has_ternary[idx:]
        _push("sub" if kind == "arith" else "paren", False)
        _push("paren", True)
        for _ in range(saved_popped[0]):
            _push("paren", True)
            _push("case_body", True)
        for pcnt in saved_popped[1:]:
            _push("paren", True)
            for _ in range(pcnt):
                _push("paren", True)
                _push("case_body", True)
        return True

    def _flush_word(clean_end: bool) -> None:
        if not word_chars:
            return
        w = "".join(word_chars)
        word_chars.clear()
        top_now = stack[-1]
        if top_now in arith_frames:
            sc = spec_case[-1]
            if sc is None:
                if w == "esac" and word_clean and clean_end and cmd_start[-1] and chain_popped[-1] > 0:
                    if _unwind_arith() and stack and stack[-1] == "case_body":
                        _pop()
                        return
                if w == "case" and word_clean and clean_end and cmd_start[-1] and i < n and text[i] in " \t\n":
                    spec_case[-1] = "after_kw"
                    return
                if w in _CASE_LEAD_KEYWORDS and word_clean and clean_end and cmd_start[-1]:
                    return
                cmd_start[-1] = False
                return
            if sc in ("in_op", "in_nonop"):
                if w == "in" and word_clean and (clean_end or (i < n and text[i] == "(")):
                    if sc == "in_nonop":
                        if _unwind_arith():
                            lead_prefix[-1] = None
                            _push("case_pat", False)
                            return
                    else:
                        spec_case[-1] = "pat_start"
                        return
                spec_case[-1] = None
                cmd_start[-1] = False
                return
            if sc == "pat_start":
                if w == "esac" and word_clean and clean_end:
                    _unwind_arith()
                    return
                if word_clean:
                    if _unwind_arith():
                        lead_prefix[-1] = None
                        _push("case_pat_cont", False)
                        return
                spec_case[-1] = "pat_body_val"
                return
            if sc == "pat_ws_op":
                spec_case[-1] = "pat_body_val"
                return
            if sc in ("word_op", "word_nonop", "word_exp", "pat_body_op", "pat_body_val"):
                return
            spec_case[-1] = None
            cmd_start[-1] = False
            return
        in_cmd_now = top_now in in_cmd_frames
        if in_cmd_now and lead_prefix[-1] in ("function", "function_name") and cmd_start[-1]:
            lead_prefix[-1] = None if clean_end else "function_name"
            return
        if word_clean and clean_end and in_cmd_now:
            if w == "case" and cmd_start[-1] and top_now in cmd_frames:
                lead_prefix[-1] = None
                _push("case_after_kw", False)
                return
            if w == "in" and top_now == "case_in":
                stack[-1] = "case_pat"
                cmd_start[-1] = False
                lead_prefix[-1] = None
                return
            if w == "esac" and (top_now == "case_pat" or (top_now == "case_body" and cmd_start[-1])):
                _pop()
                return
            if w == "time" and cmd_start[-1]:
                lead_prefix[-1] = "time"
                return
            if w == "coproc" and cmd_start[-1]:
                lead_prefix[-1] = "coproc"
                return
            if w == "function" and cmd_start[-1]:
                lead_prefix[-1] = "function"
                return
            if w == "for" and cmd_start[-1]:
                cmd_start[-1] = False
                lead_prefix[-1] = "for"
                return
            if w in _CASE_LEAD_KEYWORDS and cmd_start[-1]:
                lead_prefix[-1] = None
                return
            if lead_prefix[-1] == "coproc" and cmd_start[-1]:
                lead_prefix[-1] = None
                return
        if top_now == "case_pat":
            stack[-1] = "case_pat_cont"
        cmd_start[-1] = False
        lead_prefix[-1] = None

    while i < n and stack:
        top = stack[-1]
        c = text[i]
        if top == "maybe_fn_paren" and c not in " \t)":
            stack[-1] = "array_paren"
            top = "array_paren"
        elif top == "paren_empty" and c not in " \t)":
            stack[-1] = "paren"
            top = "paren"
        if top == "dq":
            outer = len(stack) == 1 and initial == "dq"
            if c == "\\" and i + 1 < n:
                nxt = text[i + 1]
                if outer:
                    if nxt == "\n":
                        i += 2
                        continue
                    if nxt in '$`"\\':
                        buf.append(nxt)
                        i += 2
                    else:
                        buf.append("\\")
                        i += 1
                else:
                    buf.append(text[i:i + 2])
                    i += 2
                continue
            if c == "`":
                buf.append("`")
                i += 1
                while i < n:
                    if text[i] == "\\" and i + 1 < n:
                        nxt = text[i + 1]
                        if outer:
                            if nxt == "\n":
                                i += 2
                                continue
                            if nxt in '$`"\\':
                                buf.append(nxt)
                                i += 2
                                continue
                        buf.append(text[i:i + 2])
                        i += 2
                    elif text[i] == "`":
                        buf.append("`")
                        i += 1
                        break
                    else:
                        buf.append(text[i])
                        i += 1
                continue
            if c == '"':
                _pop()
                if not outer:
                    buf.append('"')
                word_clean = False
                at_word_start = False
                i += 1
                continue
            if c == "$" and i + 1 < n and text[i + 1] in "({":
                if text.startswith("$((", i):
                    buf.append("$((")
                    _push("arith", True)
                    word_clean = True
                    at_word_start = True
                    i += 3
                    continue
                buf.append(text[i:i + 2])
                _push("sub" if text[i + 1] == "(" else "param", True)
                word_clean = True
                at_word_start = True
                i += 2
                continue
            buf.append(c)
            i += 1
            continue
        if c == "\\" and i + 1 < n and text[i + 1] == "\n":
            buf.append("\\\n")
            i += 2
            continue
        if c.isalnum() or c == "_":
            if top in arith_frames:
                sc = spec_case[-1]
                if sc in ("after_kw", "word_op"):
                    spec_case[-1] = "word_nonop"
                elif sc in ("pat_body_op", "pat_ws_op"):
                    spec_case[-1] = "pat_body_val"
                elif sc == "pat_ws_val":
                    spec_case[-1] = None
            word_chars.append(c)
            buf.append(c)
            at_word_start = False
            i += 1
            continue
        if word_chars:
            _flush_word(c in " \t\n;|&()<>")
            if not stack:
                break
        top = stack[-1]
        if c == " " or c == "\t":
            buf.append(c)
            if top == "case_after_kw":
                stack[-1] = "case_word"
            elif top == "case_word" and not at_word_start:
                stack[-1] = "case_in"
            elif top in arith_frames:
                sc = spec_case[-1]
                if sc == "word_nonop":
                    spec_case[-1] = "in_nonop"
                elif sc in ("word_op", "word_exp"):
                    spec_case[-1] = "in_op"
                elif sc == "pat_body_op":
                    spec_case[-1] = "pat_ws_op"
                elif sc == "pat_body_val":
                    spec_case[-1] = "pat_ws_val"
            if lead_prefix[-1] == "function_name":
                lead_prefix[-1] = None
            word_clean = True
            at_word_start = True
            i += 1
            continue
        in_cmd = top in in_cmd_frames
        if c == "#" and top in arith_frames and (at_word_start or (i > 0 and text[i - 1] == ")")):
            if spec_case[-1] not in ("in_op", "in_nonop", "pat_start") and _unwind_arith():
                top = stack[-1]
                in_cmd = True
                at_word_start = True
        if (c == "#" and at_word_start
                and (in_cmd or top == "array_paren"
                     or (top in arith_frames and spec_case[-1] in ("in_op", "in_nonop", "pat_start")))):
            while i < n and text[i] != "\n":
                buf.append(text[i])
                i += 1
            word_clean = True
            at_word_start = True
            continue
        if top == "case_pat" and c not in " \t\n()":
            stack[-1] = "case_pat_cont"
            top = "case_pat_cont"
        if c == "<" and top in arith_frames and text.startswith("<<", i) and _is_arith_heredoc(i) and _unwind_arith():
            top = stack[-1]
            in_cmd = True
        if c == "<" and in_cmd and text.startswith("<<<", i):
            buf.append("<<<")
            i += 3
            cmd_start[-1] = False
            lead_prefix[-1] = None
            word_clean = True
            at_word_start = True
            continue
        if c == "<" and in_cmd and text.startswith("<<", i):
            delim, strip_tabs, next_i = _parse_heredoc_delim(text, i)
            if delim is not None:
                buf.append(text[i:next_i])
                pending_heredocs.append((delim, strip_tabs))
                i = next_i
                word_clean = True
                at_word_start = True
                continue
            heredoc_broken = True
        if c in "<>&" and top in cmd_frames:
            redir_op = None
            for rop in ("&>>", "&>", ">|", ">&", "<&", "<>", ">>"):
                if text.startswith(rop, i):
                    redir_op = rop
                    break
            if redir_op is not None:
                buf.append(redir_op)
                i += len(redir_op)
                cmd_start[-1] = False
                lead_prefix[-1] = None
                word_clean = True
                at_word_start = True
                continue
        if c == ";" and top in arith_frames and _unwind_arith():
            top = stack[-1]
            in_cmd = True
        if (c == "[" and at_word_start and top in arith_frames
                and text.startswith("[["+ "", i) and (i + 2 >= n or text[i + 2] in " \t\n")
                and _unwind_arith()):
            top = stack[-1]
            in_cmd = True
        if (c == "[" and at_word_start and top in cmd_frames and cmd_start[-1]
                and text.startswith("[["+ "", i) and (i + 2 >= n or text[i + 2] in " \t\n")):
            buf.append("[[")
            lead_prefix[-1] = None
            _push("dbracket", False)
            word_clean = False
            at_word_start = False
            i += 2
            continue
        if (c == "]" and at_word_start and top == "dbracket"
                and text.startswith("]]", i) and (i + 2 >= n or text[i + 2] in " \t\n;|&()<>")):
            buf.append("]]")
            _pop()
            word_clean = False
            at_word_start = False
            i += 2
            continue
        if c == "(" and top in _SCAN_DBRACKET_FRAMES:
            buf.append("(")
            if i > 0 and text[i - 1] in "<>":
                _push("proc_sub", True)
                word_clean = True
                at_word_start = True
            elif top in ("dbracket", "dbracket_grp") and at_word_start:
                _push("dbracket_grp", False)
                word_clean = True
                at_word_start = True
            else:
                _push("dbracket_inner_paren", False)
                word_clean = False
                at_word_start = False
            i += 1
            continue
        if c == ")" and top == "dbracket_inner_paren":
            buf.append(")")
            _pop()
            word_clean = False
            at_word_start = False
            i += 1
            continue
        if c == ")" and top == "dbracket_grp":
            buf.append(")")
            _pop()
            word_clean = True
            at_word_start = True
            i += 1
            continue
        if (c == "-" and at_word_start and in_cmd and lead_prefix[-1] == "time" and cmd_start[-1]
                and i + 1 < n and text[i + 1] in "p-"
                and (i + 2 >= n or text[i + 2] in " \t\n")):
            buf.append(text[i:i + 2])
            if text[i + 1] == "-":
                lead_prefix[-1] = None
            word_clean = False
            at_word_start = False
            i += 2
            continue
        if c == "`":
            if top in arith_frames:
                sc = spec_case[-1]
                if sc in ("after_kw", "word_op", "word_exp"):
                    spec_case[-1] = "word_exp"
                elif sc in ("pat_start", "pat_body_op", "pat_ws_op"):
                    spec_case[-1] = "pat_body_val"
                elif sc in ("in_op", "in_nonop", "pat_ws_val"):
                    spec_case[-1] = None
            buf.append("`")
            i += 1
            while i < n:
                if text[i] == "\\" and i + 1 < n:
                    buf.append(text[i:i + 2])
                    i += 2
                elif text[i] == "`":
                    buf.append("`")
                    i += 1
                    break
                else:
                    buf.append(text[i])
                    i += 1
            if in_cmd and lead_prefix[-1] in ("function", "function_name") and cmd_start[-1]:
                lead_prefix[-1] = "function_name"
            else:
                cmd_start[-1] = False
            word_clean = False
            at_word_start = False
            continue
        if c == "\\" and i + 1 < n:
            if top in arith_frames:
                sc = spec_case[-1]
                if sc in ("after_kw", "word_op", "word_nonop", "word_exp"):
                    spec_case[-1] = "word_nonop"
                elif sc in ("pat_start", "pat_body_op", "pat_body_val", "pat_ws_op", "pat_ws_val") and _unwind_arith():
                    lead_prefix[-1] = None
                    _push("case_pat_cont", False)
                    top = "case_pat_cont"
                    in_cmd = True
                elif chain_popped[-1] > 0 and _unwind_arith():
                    top = stack[-1]
                    in_cmd = True
                elif sc in ("in_op", "in_nonop"):
                    spec_case[-1] = None
            buf.append(text[i:i + 2])
            i += 2
            if in_cmd and lead_prefix[-1] in ("function", "function_name") and cmd_start[-1]:
                lead_prefix[-1] = "function_name"
            else:
                cmd_start[-1] = False
            word_clean = False
            at_word_start = False
        elif c == "$" and i + 1 < n and text[i + 1] == "'":
            if top in arith_frames:
                sc = spec_case[-1]
                if sc in ("after_kw", "word_op", "word_nonop", "word_exp"):
                    spec_case[-1] = "word_nonop"
                elif sc in ("pat_start", "pat_body_op", "pat_body_val", "pat_ws_op", "pat_ws_val") and _unwind_arith():
                    lead_prefix[-1] = None
                    _push("case_pat_cont", False)
                    top = "case_pat_cont"
                    in_cmd = True
                elif chain_popped[-1] > 0 and _unwind_arith():
                    top = stack[-1]
                    in_cmd = True
                elif sc in ("in_op", "in_nonop"):
                    spec_case[-1] = None
            buf.append("$'")
            i += 2
            while i < n and text[i] != "'":
                if text[i] == "\\" and i + 1 < n:
                    buf.append(text[i:i + 2])
                    i += 2
                else:
                    buf.append(text[i])
                    i += 1
            if i < n:
                buf.append("'")
                i += 1
            if in_cmd and lead_prefix[-1] in ("function", "function_name") and cmd_start[-1]:
                lead_prefix[-1] = "function_name"
            else:
                cmd_start[-1] = False
            word_clean = False
            at_word_start = False
        elif c == "'":
            if top in arith_frames:
                sc = spec_case[-1]
                if sc in ("after_kw", "word_op", "word_nonop", "word_exp"):
                    spec_case[-1] = "word_nonop"
                elif sc in ("pat_start", "pat_body_op", "pat_body_val", "pat_ws_op", "pat_ws_val") and _unwind_arith():
                    lead_prefix[-1] = None
                    _push("case_pat_cont", False)
                    top = "case_pat_cont"
                    in_cmd = True
                elif chain_popped[-1] > 0 and _unwind_arith():
                    top = stack[-1]
                    in_cmd = True
                elif sc in ("in_op", "in_nonop"):
                    spec_case[-1] = None
            buf.append("'")
            i += 1
            while i < n and text[i] != "'":
                buf.append(text[i])
                i += 1
            if i < n:
                buf.append("'")
                i += 1
            if in_cmd and lead_prefix[-1] in ("function", "function_name") and cmd_start[-1]:
                lead_prefix[-1] = "function_name"
            else:
                cmd_start[-1] = False
            word_clean = False
            at_word_start = False
        elif c == '"' or (c == "$" and i + 1 < n and text[i + 1] == '"'):
            if top in arith_frames:
                sc = spec_case[-1]
                if sc in ("after_kw", "word_op", "word_nonop", "word_exp"):
                    spec_case[-1] = "word_nonop"
                elif sc == "pat_start" and _unwind_arith():
                    lead_prefix[-1] = None
                    _push("case_pat_cont", False)
                    top = "case_pat_cont"
                    in_cmd = True
                elif sc in ("pat_body_op", "pat_ws_op"):
                    spec_case[-1] = "pat_body_val"
                elif sc in ("in_op", "in_nonop", "pat_ws_val"):
                    spec_case[-1] = None
            if c == "$":
                buf.append('$"')
                i += 2
            else:
                buf.append('"')
                i += 1
            if in_cmd and lead_prefix[-1] in ("function", "function_name") and cmd_start[-1]:
                lead_prefix[-1] = "function_name"
            else:
                cmd_start[-1] = False
                lead_prefix[-1] = None
            _push("dq", False)
            word_clean = False
            at_word_start = False
        elif c == "$" and i + 1 < n and text[i + 1] in "({":
            if top in arith_frames:
                sc = spec_case[-1]
                if sc in ("after_kw", "word_op", "word_exp"):
                    spec_case[-1] = "word_exp"
                elif sc in ("pat_start", "pat_body_op", "pat_ws_op"):
                    spec_case[-1] = "pat_body_val"
                elif sc in ("in_op", "in_nonop", "pat_ws_val"):
                    spec_case[-1] = None
            if text.startswith("$((", i):
                buf.append("$((")
                _push("arith", True)
                word_clean = True
                at_word_start = True
                i += 3
            else:
                buf.append(text[i:i + 2])
                _push("sub" if text[i + 1] == "(" else "param", True)
                word_clean = True
                at_word_start = True
                i += 2
        elif c == ";" and top == "case_body" and i + 1 < n and text[i + 1] in ";&":
            step = 3 if text.startswith(";;&", i) else 2
            buf.append(text[i:i + step])
            stack[-1] = "case_pat"
            cmd_start[-1] = False
            lead_prefix[-1] = None
            word_clean = True
            at_word_start = True
            i += step
        elif c == "(" and top == "case_pat":
            buf.append("(")
            stack[-1] = "case_pat_cont"
            word_clean = True
            at_word_start = True
            i += 1
        elif c == "(" and top in ("case_pat_cont", "pat_paren"):
            buf.append("(")
            _push("pat_paren", False)
            word_clean = False
            at_word_start = False
            i += 1
        elif c == ")" and top == "pat_paren":
            buf.append(")")
            _pop()
            word_clean = False
            at_word_start = False
            i += 1
        elif c == ")" and top in ("case_pat", "case_pat_cont"):
            buf.append(")")
            stack[-1] = "case_body"
            cmd_start[-1] = True
            lead_prefix[-1] = None
            word_clean = True
            at_word_start = True
            i += 1
        elif c == "(" and top in ("arith", "arith_cmd", "for_arith_cmd", "arith_paren"):
            if (top in arith_frames and i > 0 and text[i - 1] in "<>"
                    and spec_case[-1] in (
                        "after_kw", "word_op", "word_nonop", "word_exp",
                        "pat_start", "pat_body_op", "pat_body_val",
                    )):
                if spec_case[-1] in ("after_kw", "word_op", "word_exp"):
                    spec_case[-1] = "word_nonop"
                buf.append("(")
                _push("proc_sub", True)
                word_clean = True
                at_word_start = True
                i += 1
            elif top in arith_frames and spec_case[-1] == "pat_start" and _unwind_arith():
                lead_prefix[-1] = None
                _push("case_pat_cont", False)
                buf.append("(")
                word_clean = True
                at_word_start = True
                i += 1
            else:
                if top in arith_frames and spec_case[-1] in ("pat_body_op", "pat_ws_op"):
                    spec_case[-1] = "pat_body_val"
                else:
                    spec_case[-1] = None
                buf.append("(")
                _push("arith_paren", top != "for_arith_cmd")
                word_clean = True
                at_word_start = True
                i += 1
        elif c == ")" and top == "arith_paren":
            sc = spec_case[-1]
            unwound_pat = False
            if sc in ("pat_body_op", "pat_ws_op"):
                if _unwind_arith():
                    lead_prefix[-1] = None
                    _push("case_body", True)
                    buf.append(")")
                    word_clean = True
                    at_word_start = True
                    i += 1
                    unwound_pat = True
            elif sc in ("pat_body_val", "pat_ws_val"):
                k = i + 1
                while k < n and text[k] in " \t\n":
                    k += 1
                arith_follow = (
                    k < n and (
                        text[k] in ")+-*/%=<>&|^,?"
                        or text.startswith("!=", k)
                        or (text[k] == ":" and len(stack) >= 2 and has_ternary[-2])
                    )
                    and not _is_arith_heredoc(k)
                    and not any(text.startswith(rop, k) for rop in (">&", "<&", ">|", "<>", "&>"))
                )
                if not arith_follow and _unwind_arith():
                    lead_prefix[-1] = None
                    _push("case_body", True)
                    buf.append(")")
                    word_clean = True
                    at_word_start = True
                    i += 1
                    unwound_pat = True
            if not unwound_pat:
                was_spec_pat = sc in ("pat_body_val", "pat_ws_val")
                buf.append(")")
                _pop()
                if was_spec_pat and stack and stack[-1] in arith_frames:
                    popped_case[-1] += 1
                    chain_popped[-1] += 1
                word_clean = False
                at_word_start = False
                i += 1
        elif c == ")" and top in ("arith", "arith_cmd", "for_arith_cmd"):
            if text.startswith("))", i):
                buf.append("))")
                was_cmd = top in ("arith_cmd", "for_arith_cmd")
                _pop()
                if was_cmd and stack and lead_prefix[-1] == "for_arith":
                    cmd_start[-1] = True
                    lead_prefix[-1] = None
                word_clean = False
                at_word_start = was_cmd
                i += 2
            elif top in arith_frames and spec_case[-1] in ("pat_body_op", "pat_body_val", "pat_ws_op", "pat_ws_val") and _unwind_arith():
                lead_prefix[-1] = None
                _push("case_body", True)
                buf.append(")")
                word_clean = True
                at_word_start = True
                i += 1
            else:
                buf.append(")")
                stack[-1] = "sub" if top == "arith" else "paren"
                cmd_start[-1] = True
                lead_prefix[-1] = None
                spec_case[-1] = None
                word_clean = True
                at_word_start = True
                i += 1
        elif c == "(" and top == "case_word" and i > 0 and text[i - 1] in "<>":
            buf.append("(")
            _push("proc_sub", True)
            word_clean = True
            at_word_start = True
            i += 1
        elif c == "(" and top == "array_paren":
            buf.append("(")
            if i > 0 and text[i - 1] in "<>":
                _push("proc_sub", True)
                word_clean = True
            else:
                _push("array_paren", False)
                word_clean = False
            at_word_start = True
            i += 1
        elif c == ")" and top in ("array_paren", "maybe_fn_paren"):
            buf.append(")")
            was_fn = top == "maybe_fn_paren"
            _pop()
            if was_fn and stack and stack[-1] in cmd_frames:
                cmd_start[-1] = True
                lead_prefix[-1] = None
            word_clean = False
            at_word_start = was_fn
            i += 1
        elif c == "(" and top in cmd_frames:
            if text.startswith("((", i) and (cmd_start[-1] or lead_prefix[-1] == "for"):
                buf.append("((")
                is_for = lead_prefix[-1] == "for"
                lead_prefix[-1] = "for_arith" if is_for else None
                _push("for_arith_cmd" if is_for else "arith_cmd", not is_for)
                word_clean = True
                at_word_start = True
                i += 2
            elif i > 0 and text[i - 1] in "<>":
                buf.append("(")
                cmd_start[-1] = False
                lead_prefix[-1] = None
                _push("proc_sub", True)
                word_clean = True
                at_word_start = True
                i += 1
            elif cmd_start[-1]:
                buf.append("(")
                _push("paren_empty", True)
                word_clean = True
                at_word_start = True
                i += 1
            else:
                buf.append("(")
                _push("array_paren" if (i > 0 and text[i - 1] == "=") else "maybe_fn_paren", False)
                word_clean = False
                at_word_start = True
                i += 1
        elif c == ")" and top in ("sub", "paren", "paren_empty", "proc_sub"):
            buf.append(")")
            was_fn_paren = top == "paren_empty"
            was_paren = top == "paren"
            _pop()
            parent_cmd = bool(stack and stack[-1] in cmd_frames)
            if was_fn_paren and parent_cmd:
                cmd_start[-1] = True
                lead_prefix[-1] = None
            elif was_paren and parent_cmd:
                cmd_start[-1] = False
                lead_prefix[-1] = None
            word_clean = False
            at_word_start = (was_fn_paren or was_paren) and parent_cmd
            i += 1
        elif c == "{" and top in ("param", "brace"):
            buf.append("{")
            _push("brace", False)
            word_clean = True
            at_word_start = True
            i += 1
        elif c == "}" and top in ("param", "brace"):
            buf.append("}")
            _pop()
            word_clean = False
            at_word_start = False
            i += 1
        else:
            buf.append(c)
            if c == "\n":
                if top == "case_after_kw":
                    stack[-1] = "case_word"
                elif top == "case_word" and not at_word_start:
                    stack[-1] = "case_in"
                elif top in arith_frames:
                    sc = spec_case[-1]
                    if sc == "word_nonop":
                        spec_case[-1] = "in_nonop"
                    elif sc in ("word_op", "word_exp"):
                        spec_case[-1] = "in_op"
                    elif sc == "pat_body_op":
                        spec_case[-1] = "pat_ws_op"
                    elif sc == "pat_body_val":
                        spec_case[-1] = "pat_ws_val"
                    elif sc is None:
                        cmd_start[-1] = True
                if top in cmd_frames:
                    cmd_start[-1] = True
                lead_prefix[-1] = None
                word_clean = True
                at_word_start = True
                i += 1
                if in_cmd and pending_heredocs:
                    i, ok = _consume_heredocs(text, i, pending_heredocs, buf)
                    if not ok:
                        heredoc_broken = True
                continue
            if c in ";|&":
                if top in arith_frames:
                    if (c == "|" and spec_case[-1] in ("pat_body_op", "pat_body_val", "pat_ws_op", "pat_ws_val")
                            and not text.startswith("||", i)):
                        spec_case[-1] = "pat_start"
                    else:
                        spec_case[-1] = None
                        cmd_start[-1] = True
                elif top in cmd_frames:
                    cmd_start[-1] = True
                lead_prefix[-1] = None
                word_clean = True
                at_word_start = True
            elif c in " \t":
                if top == "case_after_kw":
                    stack[-1] = "case_word"
                elif top == "case_word" and not at_word_start:
                    stack[-1] = "case_in"
                if lead_prefix[-1] == "function_name":
                    lead_prefix[-1] = None
                word_clean = True
                at_word_start = True
            else:
                if top in arith_frames:
                    sc = spec_case[-1]
                    if sc == "after_kw":
                        if c == "$":
                            spec_case[-1] = "word_exp"
                        elif c in _ARITH_OP_CHARS:
                            spec_case[-1] = "word_op"
                        else:
                            spec_case[-1] = "word_nonop"
                    elif sc == "word_op":
                        if c == "$":
                            spec_case[-1] = "word_exp"
                        elif c not in _ARITH_OP_CHARS:
                            spec_case[-1] = "word_nonop"
                    elif sc == "pat_start":
                        if c == "$":
                            spec_case[-1] = "pat_body_val"
                        elif c in _ARITH_OP_CHARS:
                            spec_case[-1] = "pat_body_op"
                        elif _unwind_arith():
                            lead_prefix[-1] = None
                            _push("case_pat_cont", False)
                        else:
                            spec_case[-1] = "pat_body_op"
                    elif sc == "pat_body_op":
                        if c == "$":
                            spec_case[-1] = "pat_body_val"
                        elif c in "+-" and i > 0 and text[i - 1] == c:
                            spec_case[-1] = "pat_body_val"
                        elif c not in _ARITH_OP_CHARS and _unwind_arith():
                            lead_prefix[-1] = None
                            _push("case_pat_cont", False)
                    elif sc == "pat_ws_op":
                        if c == "$":
                            spec_case[-1] = "pat_body_val"
                        elif c in _ARITH_OP_CHARS:
                            spec_case[-1] = "pat_body_op"
                        elif _unwind_arith():
                            lead_prefix[-1] = None
                            _push("case_pat_cont", False)
                        else:
                            spec_case[-1] = "pat_body_op"
                    elif sc == "pat_body_val":
                        if c in _ARITH_OP_CHARS:
                            spec_case[-1] = "pat_body_op"
                        elif c not in "[]$" and _unwind_arith():
                            lead_prefix[-1] = None
                            _push("case_pat_cont", False)
                    elif sc == "pat_ws_val":
                        if c in _ARITH_OP_CHARS:
                            spec_case[-1] = "pat_body_op"
                        else:
                            spec_case[-1] = None
                    elif sc in ("in_op", "in_nonop"):
                        spec_case[-1] = None
                    elif sc is None:
                        if c == "?":
                            has_ternary[-1] = True
                        keep_arith_start = cmd_start[-1] and at_word_start and (
                            (c == "{" and (i + 1 >= n or text[i + 1] in " \t\n"))
                            or (c == "!" and (i + 1 >= n or text[i + 1] in " \t\n("))
                        )
                        if not keep_arith_start:
                            cmd_start[-1] = False
                    word_clean = False
                    at_word_start = False
                elif c == "!" and top in ("dbracket", "dbracket_grp") and at_word_start:
                    word_clean = False
                    at_word_start = True
                elif in_cmd and lead_prefix[-1] in ("function", "function_name") and cmd_start[-1]:
                    lead_prefix[-1] = "function_name"
                    word_clean = False
                    at_word_start = False
                else:
                    keep_cmd_start = (
                        top in cmd_frames and cmd_start[-1] and at_word_start and (
                            (c == "{" and (i + 1 >= n or text[i + 1] in " \t\n"))
                            or (c == "!" and (i + 1 >= n or text[i + 1] in " \t\n("))
                        )
                    )
                    if not keep_cmd_start:
                        cmd_start[-1] = False
                    lead_prefix[-1] = None
                    word_clean = False
                    at_word_start = False
            i += 1
    if word_chars and stack:
        _flush_word(True)
    return i, (not stack and not pending_heredocs and not heredoc_broken)


def _scan_param_atom(text: str, pos: int) -> int:
    """Advance ``pos`` past one quoted/escaped/expanded atom inside a `${...}` subscript or `/pat/` pattern."""
    n = len(text)
    ch = text[pos]
    if ch == "\\" and pos + 1 < n:
        return pos + 2
    if ch == "$" and pos + 1 < n and text[pos + 1] == "'":
        pos += 2
        while pos < n and text[pos] != "'":
            pos += 2 if text[pos] == "\\" and pos + 1 < n else 1
        return pos + 1 if pos < n else pos
    if ch == "'":
        pos += 1
        while pos < n and text[pos] != "'":
            pos += 1
        return pos + 1 if pos < n else pos
    if ch == '"' or (ch == "$" and pos + 1 < n and text[pos + 1] == '"'):
        end, _ = _scan_balanced(text, pos + (2 if ch == "$" else 1), [], "dq")
        return end
    if ch == "$" and pos + 1 < n and text[pos + 1] in "({":
        if text.startswith("$((", pos):
            end, _ = _scan_balanced(text, pos + 3, [], "arith")
            return end
        end, _ = _scan_balanced(text, pos + 2, [], "sub" if text[pos + 1] == "(" else "param")
        return end
    if ch == "`":
        pos += 1
        while pos < n and text[pos] != "`":
            pos += 2 if text[pos] == "\\" and pos + 1 < n else 1
        return pos + 1 if pos < n else pos
    return pos + 1


def _parse_param_var(raw_inner: str) -> "Optional[tuple[str, Optional[str], int]]":
    """Parse `${...}` variable head and optional balanced `[subscript]`, returning `(head, sub_or_None, pos)`."""
    n = len(raw_inner)
    if not n:
        return None
    pos = 1 if raw_inner[0] in "!#" else 0
    if pos >= n:
        return None
    if raw_inner[pos] in "@*#?$!-":
        pos += 1
        return raw_inner[:pos], None, pos
    if not (raw_inner[pos].isalnum() or raw_inner[pos] == "_"):
        return None
    while pos < n and (raw_inner[pos].isalnum() or raw_inner[pos] == "_"):
        pos += 1
    head = raw_inner[:pos]
    if pos < n and raw_inner[pos] == "[":
        brack_start = pos
        pos += 1
        depth = 1
        while pos < n and depth > 0:
            ch = raw_inner[pos]
            if ch == "[":
                depth += 1
                pos += 1
            elif ch == "]":
                depth -= 1
                pos += 1
            else:
                pos = _scan_param_atom(raw_inner, pos)
        if depth != 0:
            return None
        return head, raw_inner[brack_start + 1:pos - 1], pos
    return head, None, pos


def _scan_param_slash_op(raw_inner: str, op_start: int) -> "tuple[str, str, bool, str]":
    """O(n) scan of `/pat[/repl]` starting at `op_start`, returning `(op_prefix, pat, has_repl_slash, body)`."""
    n = len(raw_inner)
    pos = op_start + 1
    if pos < n and raw_inner[pos] == "/":
        pos += 1
    elif pos < n and raw_inner[pos] in "#%":
        pos += 1
    pat_start = pos
    unclosed_bracket = False
    has_slash = False
    while pos < n:
        if raw_inner[pos] == "/":
            has_slash = True
            pat_end = pos
            pos += 1
            return raw_inner[op_start:pat_start], raw_inner[pat_start:pat_end], True, raw_inner[pos:]
        if raw_inner[pos] == "[" and not unclosed_bracket:
            j = pos + 1
            if j < n and raw_inner[j] in "!^":
                j += 1
            if j < n and raw_inner[j] == "]":
                j += 1
            closed_brack = False
            while j < n:
                if raw_inner[j] == "[" and j + 1 < n and raw_inner[j + 1] in ":=.":
                    tag = raw_inner[j + 1]
                    end_cls = raw_inner.find(tag + "]", j + 2, min(n, j + 20))
                    if end_cls != -1:
                        cls_body = raw_inner[j + 2:end_cls]
                        valid_cls = (
                            (cls_body.isascii() and cls_body.isalpha()) if tag == ":"
                            else (bool(cls_body) and not any(ch in cls_body for ch in "] \t\n"))
                        )
                        if valid_cls:
                            j = end_cls + 2
                            continue
                    j += 1
                elif raw_inner[j] == "]":
                    j += 1
                    closed_brack = True
                    break
                else:
                    j = _scan_param_atom(raw_inner, j)
            if closed_brack:
                pos = j
                continue
            unclosed_bracket = True
            pos += 1
            continue
        pos = _scan_param_atom(raw_inner, pos)
    return raw_inner[op_start:pat_start], raw_inner[pat_start:], has_slash, ""


def _split_param_expansion(raw_inner: str) -> "Optional[tuple[str, str, str]]":
    """O(n) split of `${...}` inner text into `(var_part, op, body)`, supporting nested/quoted `[...]`
    subscripts and escaped/quoted `/` in `${var/pat/repl}`."""
    parsed = _parse_param_var(raw_inner)
    if parsed is None:
        return None
    _, _, pos = parsed
    if pos >= len(raw_inner):
        return None
    if raw_inner[pos] == "/":
        op_prefix, pat, has_slash, body = _scan_param_slash_op(raw_inner, pos)
        if not has_slash or not body:
            return None
        return raw_inner[:pos], op_prefix + pat + "/", body
    m = _PARAM_SIMPLE_OP_RE.match(raw_inner, pos)
    if not m or not m.group(2):
        return None
    return raw_inner[:pos], m.group(1), m.group(2)


def _scrub_cmd_subs(text: str, _depth: int) -> str:
    """Scrub `$(...)`, `$((...))`, and backtick command-substitution bodies with shell comment handling enabled,
    and scrub non-cmdsub outer segments with `_allow_comments=False`."""
    if _depth >= 6:
        return text
    p_sub = text.find("$(", 0)
    p_bt = text.find("`", 0)
    if p_sub == -1 and p_bt == -1:
        return text
    out, i, n, changed = [], 0, len(text), False

    def _emit_outer(chunk: str) -> None:
        nonlocal changed
        if not chunk:
            return
        if _depth < 6 and any(c in chunk for c in " \t\n'\""):
            sc = _scrub_shell_tokens(chunk, _depth=6, _allow_comments=False)
            if sc != chunk:
                changed = True
                out.append(sc)
                return
        out.append(chunk)

    while i < n:
        if p_sub != -1 and p_sub < i:
            p_sub = text.find("$(", i)
        if p_bt != -1 and p_bt < i:
            p_bt = text.find("`", i)
        if p_sub == -1 and p_bt == -1:
            _emit_outer(text[i:])
            break
        if p_bt == -1 or (p_sub != -1 and p_sub < p_bt):
            _emit_outer(text[i:p_sub])
            if text.startswith("$((", p_sub):
                end_i, closed = _scan_balanced(text, p_sub + 3, [], "arith")
            else:
                end_i, closed = _scan_balanced(text, p_sub + 2, [], "sub")
            inner = text[p_sub + 2:end_i - 1] if closed else text[p_sub + 2:]
            scrubbed = _scrub_shell_tokens(inner, _depth=_depth + 1, _allow_comments=True)
            if scrubbed != inner:
                changed = True
            out.append("$(")
            out.append(scrubbed)
            if closed:
                out.append(")")
                i = end_i
            else:
                i = n
                break
        else:
            _emit_outer(text[i:p_bt])
            j = p_bt + 1
            while j < n:
                if text[j] == "\\" and j + 1 < n:
                    j += 2
                elif text[j] == "`":
                    break
                else:
                    j += 1
            closed = j < n
            inner = text[p_bt + 1:j]
            scrubbed = _scrub_shell_tokens(inner, _depth=_depth + 1, _allow_comments=True)
            if scrubbed != inner:
                changed = True
            out.append("`")
            out.append(scrubbed)
            if closed:
                out.append("`")
                i = j + 1
            else:
                i = n
                break
    return "".join(out) if changed else text


def _scrub_param_subpart(part: str, depth: int) -> str:
    """Scrub nested `${...}`, `$(...)`, backticks, or quoted/escaped secrets inside a parameter-expansion
    subscript, operator/pattern, or non-split body without branching."""
    if depth >= 6 or not part:
        return part
    cur = _scrub_cmd_subs(part, depth - 1) if ("$(" in part or "`" in part) else part
    if any(c in cur for c in "'\"`\\") or "$(" in cur:
        return _scrub_shell_tokens(cur, _depth=depth, _allow_comments=False)
    if "${" in cur:
        return _scrub_param_expansions(cur, depth)
    return cur


def _scrub_param_slice(rest: str, depth: int) -> str:
    """Scrub `${VAR:off[:len]}` slice operands without letting leading `:` defeat flag/token matching."""
    parts, start, pos, n = [], 0, 0, len(rest)
    while pos < n:
        if rest[pos] == ":":
            parts.append(_scrub_param_subpart(rest[start:pos], depth))
            pos += 1
            start = pos
        else:
            pos = _scan_param_atom(rest, pos)
    parts.append(_scrub_param_subpart(rest[start:], depth))
    return ":".join(parts)


def _param_key_is_secret(var_name: str, sub: "Optional[str]") -> bool:
    if _SECRET_WORD_RE.search(var_name):
        return True
    if not sub:
        return False
    if _SECRET_WORD_RE.search(sub):
        return True
    if any(c in sub for c in "'\"\\"):
        unq_sub = " ".join(t[2] for t in _tokenize_shell_spans(sub))
        if _SECRET_WORD_RE.search(unq_sub):
            return True
    return False


def _scrub_param_expansions(text: str, _depth: int) -> str:
    """Single-pass O(n) redactor for `${VAR:-...}` / `${VAR#...}` / `${VAR/...}` / `${VAR[...]}` / `${VAR^...}` / `${VAR:...}`."""
    if _depth >= 6 or "${" not in text:
        return text
    out, i, n, changed = [], 0, len(text), False
    while i < n:
        if text[i] == "$" and i + 1 < n and text[i + 1] == "{":
            buf: list = []
            end, _ = _scan_balanced(text, i + 2, buf, "param")
            inner = "".join(buf)
            closed = inner.endswith("}")
            raw_inner = inner[:-1] if closed else inner
            parsed = _parse_param_var(raw_inner)
            if parsed is not None:
                head, sub, pos = parsed
                var_name = head.lstrip("!#")
                is_secret_key = _param_key_is_secret(var_name, sub)
                scrubbed_var = f"{head}[{_scrub_param_subpart(sub, _depth + 1)}]" if sub is not None else head
                rn = len(raw_inner)
                if pos >= rn:
                    scrubbed_tail = ""
                elif raw_inner[pos] == "/":
                    op_prefix, pat, has_slash, body = _scan_param_slash_op(raw_inner, pos)
                    scrubbed_pat = _scrub_param_subpart(pat, _depth + 1)
                    if has_slash:
                        if (is_secret_key
                                and body.strip() and not body.strip().startswith("[REDACTED]")):
                            scrubbed_body = "[REDACTED]"
                        else:
                            b_sub = _scrub_cmd_subs(body, _depth) if ("$(" in body or "`" in body) else body
                            scrubbed_body = _scrub_shell_tokens(b_sub, _depth=_depth + 1, _allow_comments=False)
                        scrubbed_tail = op_prefix + scrubbed_pat + "/" + scrubbed_body
                    else:
                        scrubbed_tail = op_prefix + scrubbed_pat
                else:
                    m = _PARAM_SIMPLE_OP_RE.match(raw_inner, pos)
                    if m and m.group(2):
                        op, body = m.group(1), m.group(2)
                        if (op in _PARAM_VALUE_OPS and is_secret_key
                                and body.strip() and not body.strip().startswith("[REDACTED]")):
                            scrubbed_body = "[REDACTED]"
                        else:
                            b_sub = _scrub_cmd_subs(body, _depth) if ("$(" in body or "`" in body) else body
                            scrubbed_body = _scrub_shell_tokens(b_sub, _depth=_depth + 1, _allow_comments=False)
                        scrubbed_tail = op + scrubbed_body
                    elif raw_inner[pos] in "^,":
                        op_len = 2 if pos + 1 < rn and raw_inner[pos + 1] == raw_inner[pos] else 1
                        scrubbed_tail = raw_inner[pos:pos + op_len] + _scrub_param_subpart(
                            raw_inner[pos + op_len:], _depth + 1
                        )
                    elif raw_inner[pos] == ":":
                        scrubbed_tail = ":" + _scrub_param_slice(raw_inner[pos + 1:], _depth + 1)
                    else:
                        scrubbed_tail = _scrub_param_subpart(raw_inner[pos:], _depth + 1)
                scrubbed_inner = scrubbed_var + scrubbed_tail
            else:
                scrubbed_inner = _scrub_param_subpart(raw_inner, _depth + 1)
            if scrubbed_inner != raw_inner:
                out.append("${" + scrubbed_inner + ("}" if closed else ""))
                changed = True
                i = end
                continue
            out.append(text[i:end])
            i = end
            continue
        out.append(text[i])
        i += 1
    return "".join(out) if changed else text


_UNCLOSED_SEG_SPLIT_RE = re.compile(r"(&&|\|\||[;&|\n])")


def _tokenize_shell_spans_checked(text: str, _allow_comments: bool = True) -> "tuple[list, Optional[int]]":
    """Single-pass O(n) POSIX shell tokenizer returning ``(tokens, unclosed_pos)`` where each token is
    ``(start, end, unquoted, is_op)`` and ``unclosed_pos`` is the index of the first unclosed quote or
    `${...}` opener (or ``None`` when balanced)."""
    tokens, i, n = [], 0, len(text)
    unclosed_pos: Optional[int] = None
    while i < n:
        c = text[i]
        if c in " \t\n\r":
            i += 1
            continue
        if c == "#" and _allow_comments:
            start = i
            nl = text.find("\n", i)
            i = n if nl == -1 else nl
            tokens.append((start, i, text[start:i], True))
            continue
        if c == "`":
            tokens.append((i, i + 1, "`", True))
            i += 1
            continue
        if c in _SHELL_OPERATORS:
            start = i
            while i < n and text[i] in _SHELL_OPERATORS:
                i += 1
            tokens.append((start, i, text[start:i], True))
            continue
        start, buf = i, []
        while i < n and text[i] not in " \t\n\r`" and text[i] not in _SHELL_OPERATORS:
            ch = text[i]
            if ch == "\\" and i + 1 < n:
                if text[i + 1] != "\n":
                    buf.append(text[i + 1])
                i += 2
            elif ch == "$" and i + 1 < n and text[i + 1] == "'":
                open_pos = i
                i += 2
                while i < n and text[i] != "'":
                    if text[i] == "\\" and i + 1 < n:
                        dec, i = _decode_ansi_c_escape(text, i + 1)
                        buf.append(dec)
                    else:
                        buf.append(text[i])
                        i += 1
                if i < n:
                    i += 1
                elif unclosed_pos is None:
                    unclosed_pos = open_pos
            elif ch == "'":
                open_pos = i
                i += 1
                while i < n and text[i] != "'":
                    buf.append(text[i])
                    i += 1
                if i < n:
                    i += 1
                elif unclosed_pos is None:
                    unclosed_pos = open_pos
            elif ch == '"' or (ch == "$" and i + 1 < n and text[i + 1] == '"'):
                open_pos = i
                i, closed = _scan_balanced(text, i + (2 if ch == "$" else 1), buf, "dq")
                if not closed and unclosed_pos is None:
                    unclosed_pos = open_pos
            elif ch == "$" and i + 1 < n and text[i + 1] == "{":
                open_pos = i
                buf.append("${")
                i, closed = _scan_balanced(text, i + 2, buf, "param")
                if not closed and unclosed_pos is None:
                    unclosed_pos = open_pos
            else:
                buf.append(ch)
                i += 1
        tokens.append((start, i, "".join(buf), False))
    return tokens, unclosed_pos


def _tokenize_shell_spans(text: str) -> list:
    return _tokenize_shell_spans_checked(text)[0]


def _scrub_header_value(hname: str, hval: str) -> str:
    if hname.strip().lower() == "authorization":
        sm = _AUTH_SCHEME_PREFIX_RE.match(hval)
        if sm:
            return f"{hname}: {sm.group(1)} [REDACTED]"
    return f"{hname}: [REDACTED]"


def _redact_inline_hdr(m: "re.Match") -> str:
    prefix, hname, hval = m.group(1), m.group(2), m.group(3)
    if not _SECRET_WORD_RE.search(hname) or not hval.strip() or hval.strip().startswith("[REDACTED]"):
        return m.group(0)
    return prefix + _scrub_header_value(hname, hval)


def _scrub_token_body(part: str, outer_len: int, depth: int) -> str:
    """Scrub expansions, nested shell syntax, URL creds, headers, and KV pairs inside a kept token or prefix."""
    cur = part
    if depth < 6 and "${" in cur:
        cur = _scrub_param_expansions(cur, depth)
    if depth < 6 and ("$(" in cur or "`" in cur) and len(cur) < outer_len:
        if "#" in cur or "'" in cur:
            cur = _scrub_cmd_subs(cur, depth)
        else:
            cur = _scrub_shell_tokens(cur, _depth=depth + 1, _allow_comments=False)
    elif (depth < 7 and not (cur.startswith("${") and "}" not in cur)
          and any(c in cur for c in " \t\n'\"") and len(cur) < outer_len):
        cur = _scrub_shell_tokens(cur, _depth=7, _allow_comments=False)
    if "://" in cur and "@" in cur:
        url_spans = _url_cred_spans(cur, allow_spaces=True, stop_after_at_ws=(depth >= 7))
        if url_spans:
            if (":" in cur or "=" in cur) and _SECRET_WORD_RE.search(cur):
                kv_spans: list[tuple[int, int]] = []
                _scrub_quoted_kv(cur, _out_spans=kv_spans)
                _scrub_plain_kv(cur, _out_spans=kv_spans)
                if kv_spans:
                    all_spans = sorted(url_spans + kv_spans)
                    merged: list[tuple[int, int]] = []
                    for s_i, e_i in all_spans:
                        if merged and s_i <= merged[-1][1]:
                            if e_i > merged[-1][1]:
                                merged[-1] = (merged[-1][0], e_i)
                        else:
                            merged.append((s_i, e_i))
                    cur = _apply_redactions(cur, merged)
                else:
                    cur = _apply_redactions(cur, url_spans)
            else:
                cur = _apply_redactions(cur, url_spans)
    if ":" in cur or "=" in cur:
        if ":" in cur:
            cur = _AUTH_IN_TOKEN_RE.sub(_redact_auth_hdr, cur)
            cur = _INLINE_HDR_LINE_RE.sub(_redact_inline_hdr, cur)
        cur = _scrub_quoted_kv(cur)
        cur = _scrub_plain_kv(cur)
    return cur


def _sq_span_is_barrier(text: str, i: int, j: int) -> bool:
    """Return True if closed single-quoted span ``text[i:j+1]`` alters shell tokenization when exposed
    outside single quotes (odd trailing backslashes, unescaped trailing `$`, `${`, `$(`, or `` ` ``)."""
    bs = 0
    k = j - 1
    while k > i and text[k] == "\\":
        bs += 1
        k -= 1
    if bs % 2 == 1:
        return True
    if j > i + 1 and text[j - 1] == "$":
        bs2 = 0
        k = j - 2
        while k > i and text[k] == "\\":
            bs2 += 1
            k -= 1
        if bs2 % 2 == 0:
            return True
    return (
        text.find("${", i + 1, j) != -1
        or text.find("$(", i + 1, j) != -1
        or text.find("`", i + 1, j) != -1
    )


_BARRIER_EXPAND_SPLIT_RE = re.compile(r"(\$\{|\$\(|`)")
_BARRIER_ESC_DQ_RE = re.compile(r'\\+"')
_BARRIER_ESC_SQ_RE = re.compile(r"\\+'")


def _scrub_comment_piece(piece: str, bdepth: int, _depth: int = 6) -> str:
    """Run shell-token scrubbing and bounded quote-segment scrubbing on a `#`-comment piece."""
    cur = _scrub_shell_tokens(piece, _depth=_depth, _allow_comments=False)
    for q_in in ("'", '"'):
        if q_in in cur:
            cur = _scrub_comment_quote_segments(cur, q_in, bdepth=bdepth)
    return cur


def _scrub_comment_unescaped_variants(cur: str, bdepth: int, _depth: int = 6) -> str:
    """Try unescaping `\\"` and `\\'` inside `#`-comment pieces so quote-concatenated secrets hidden
    behind escaped quotes are redacted; adopt a variant only if it actually redacts something."""
    if '\\"' in cur:
        unesc = _BARRIER_ESC_DQ_RE.sub('"', cur)
        cur2 = _scrub_comment_piece(unesc, bdepth, _depth=_depth)
        if cur2 != unesc:
            cur = cur2
    if "\\'" in cur:
        unesc = _BARRIER_ESC_SQ_RE.sub("'", cur)
        cur2 = _scrub_comment_piece(unesc, bdepth, _depth=_depth)
        if cur2 != unesc:
            cur = cur2
    if '\\"' in cur and "\\'" in cur:
        unesc = _BARRIER_ESC_SQ_RE.sub("'", _BARRIER_ESC_DQ_RE.sub('"', cur))
        cur2 = _scrub_comment_piece(unesc, bdepth, _depth=_depth)
        if cur2 != unesc:
            cur = cur2
    return cur


def _scrub_barrier_interior(inner: str, bdepth: int = 0) -> str:
    """Scrub the interior of a closed quote-barrier span in a `#`-comment in O(len(inner)) time,
    handling unflipped, flipped-parity, nested-barrier, and escaped-quote secrets even after `${`/`$(`/`` ` ``."""
    if not inner:
        return inner
    parts = _BARRIER_EXPAND_SPLIT_RE.split(inner)
    changed = False
    child_depth = bdepth - 1
    for idx in range(0, len(parts), 2):
        p = parts[idx]
        if not p:
            continue
        cur = _scrub_comment_piece(p, child_depth)
        cur = _scrub_comment_unescaped_variants(cur, child_depth)
        if cur != p:
            parts[idx] = cur
            changed = True
    return "".join(parts) if changed else inner


def _scrub_comment_body(body: str, _depth: int = 6) -> str:
    """Strictly O(len(body)) scrubber for a shell `#`-comment body (normal, flipped-parity, nested barriers,
    and escaped-quote payloads)."""
    cur = _scrub_shell_tokens(body, _depth=_depth, _allow_comments=False)
    if "'" in cur or '"' in cur:
        for qch in ("'", '"'):
            if qch in cur:
                cur = _scrub_comment_quote_segments(cur, qch, bdepth=1)
    cur = _scrub_comment_unescaped_variants(cur, bdepth=0, _depth=_depth)
    return cur


def _scrub_comment_quote_segments(text: str, qch: str, bdepth: int = 1) -> str:
    """Partition a `#`-comment body into disjoint segments at top-level quote barriers (`\\'`, `\\"`,
    closed `$'...'` containing `\\'` or expansions, and closed opposing/same-quote spans with barriers),
    scrubbing both segment tails and barrier interiors. Strictly O(len(text))."""
    if qch not in text:
        return text
    other = '"' if qch == "'" else "'"
    n = len(text)
    # Entries: (s_idx, e_idx, qpos, is_barrier_inner)
    segments: list[tuple[int, int, int, bool]] = []
    seg_start = 0
    first_q = -1
    i = 0
    while i < n:
        c = text[i]
        if c == "\\" and i + 1 < n:
            if text[i + 1] in ("'", '"'):
                if first_q != -1 or (seg_start > 0 and seg_start < i):
                    segments.append((seg_start, i, first_q, False))
                i += 2
                seg_start = i
                first_q = -1
                continue
            i += 2
            continue
        if c == "$" and i + 1 < n and text[i + 1] == "'":
            j = i + 2
            has_bs_q = False
            has_other = False
            has_expand = False
            while j < n and text[j] != "'":
                if text[j] == "\\" and j + 1 < n:
                    if text[j + 1] == "'":
                        has_bs_q = True
                    elif text[j + 1] == '"':
                        has_other = True
                    j += 2
                    continue
                if text[j] == '"':
                    has_other = True
                elif (text[j] == "`" or (text[j] == "$" and j + 1 < n and text[j + 1] in "{(")):
                    has_expand = True
                j += 1
            if j < n:
                if has_expand:
                    if first_q != -1 or (seg_start > 0 and seg_start < i):
                        segments.append((seg_start, i, first_q, False))
                    if bdepth >= 0 and j > i + 2:
                        segments.append((i + 2, j, 2, True))
                    i = j + 1
                    seg_start = i
                    first_q = -1
                    continue
                if qch == "'":
                    if has_bs_q:
                        if first_q != -1 or (seg_start > 0 and seg_start < i):
                            segments.append((seg_start, i, first_q, False))
                        seg_start = i
                        first_q = i + 1
                    elif first_q == -1:
                        first_q = i + 1
                    i = j + 1
                    continue
                if has_other or has_bs_q:
                    if first_q != -1 or (seg_start > 0 and seg_start < i):
                        segments.append((seg_start, i, first_q, False))
                    if bdepth >= 0 and j > i + 2:
                        segments.append((i + 2, j, 2, True))
                    i = j + 1
                    seg_start = i
                    first_q = -1
                    continue
                i = j + 1
                continue
            if qch == "'" and first_q == -1:
                first_q = i + 1
            break
        if c == other:
            j = i + 1
            has_qch = False
            has_expand = False
            while j < n and text[j] != other:
                if other == '"' and text[j] == "\\" and j + 1 < n:
                    if text[j + 1] == qch:
                        has_qch = True
                    j += 2
                    continue
                if text[j] == qch:
                    has_qch = True
                elif other == '"' and (text[j] == "`" or (text[j] == "$" and j + 1 < n and text[j + 1] in "{(" )):
                    has_expand = True
                j += 1
            if j < n:
                is_other_barrier = has_qch or (
                    _sq_span_is_barrier(text, i, j) if other == "'" else has_expand
                )
                if is_other_barrier:
                    if first_q != -1 or (seg_start > 0 and seg_start < i):
                        segments.append((seg_start, i, first_q, False))
                    if bdepth >= 0 and j > i + 1:
                        segments.append((i + 1, j, 1 if other == '"' else 0, True))
                    i = j + 1
                    seg_start = i
                    first_q = -1
                    continue
                i = j + 1
                continue
            break
        if c == qch:
            if first_q == -1:
                first_q = i
            j = i + 1
            has_expand = False
            while j < n and text[j] != qch:
                if qch == '"' and text[j] == "\\" and j + 1 < n:
                    j += 2
                    continue
                if qch == '"' and (text[j] == "`" or (text[j] == "$" and j + 1 < n and text[j + 1] in "{(" )):
                    has_expand = True
                j += 1
            if j >= n:
                break
            is_barrier = _sq_span_is_barrier(text, i, j) if qch == "'" else has_expand
            if is_barrier:
                if (first_q != -1 and first_q < i) or (seg_start > 0 and seg_start < i):
                    segments.append((seg_start, i, first_q if first_q < i else -1, False))
                if bdepth >= 0 and j > i + 1:
                    segments.append((i + 1, j, 1 if qch == '"' else 0, True))
                i = j + 1
                seg_start = i
                first_q = -1
                continue
            i = j + 1
            continue
        i += 1
    if first_q != -1 or (seg_start > 0 and seg_start < n):
        segments.append((seg_start, n, first_q, False))
    if not segments:
        return text
    out: list[str] = []
    pos = 0
    changed = False
    for s_idx, e_idx, qpos, is_barrier_inner in segments:
        if is_barrier_inner:
            inner = text[s_idx:e_idx]
            cur_in = _scrub_barrier_interior(inner, bdepth=bdepth)
            if cur_in != inner:
                out.append(text[pos:s_idx])
                out.append(cur_in)
                pos = e_idx
                changed = True
        elif s_idx > 0:
            seg = text[s_idx:e_idx]
            cur_seg = _scrub_shell_tokens(seg, _depth=6, _allow_comments=False)
            if qpos != -1:
                rel_q = (qpos - s_idx) if cur_seg == seg else cur_seg.find(qch)
                if rel_q != -1:
                    tail = cur_seg[rel_q + 1:]
                    stail = _scrub_shell_tokens(tail, _depth=6, _allow_comments=False)
                    if bdepth >= 0 and other in stail:
                        stail = _scrub_comment_quote_segments(stail, other, bdepth=bdepth - 1)
                    if stail != tail:
                        cur_seg = cur_seg[:rel_q + 1] + stail
            if cur_seg != seg:
                out.append(text[pos:s_idx])
                out.append(cur_seg)
                pos = e_idx
                changed = True
        elif qpos != -1:
            tail = text[qpos + 1:e_idx]
            stail = _scrub_shell_tokens(tail, _depth=6, _allow_comments=False)
            if bdepth >= 0 and other in stail:
                stail = _scrub_comment_quote_segments(stail, other, bdepth=bdepth - 1)
            if stail != tail:
                out.append(text[pos:qpos + 1])
                out.append(stail)
                pos = e_idx
                changed = True
    if not changed:
        return text
    out.append(text[pos:])
    return "".join(out)


def _scrub_gap_open_url(gap_raw: str) -> str:
    """Redact an unclosed ``scheme://user:pass`` prefix in a bracket-split token (allowing quoted or
    quote-split usernames and passwords), preserving any trailing ``<sep><secret_id>`` identifier."""
    sch_idx = gap_raw.rfind("://")
    if sch_idx <= 0 or gap_raw[sch_idx - 1] not in _URL_SCHEME_STRICT:
        return _scrub_url_before_redacted(gap_raw + "[REDACTED]")[:-10]
    s = sch_idx - 1
    has_alpha = False
    while s >= 0 and gap_raw[s] in _URL_SCHEME_STRICT:
        c = gap_raw[s]
        if "A" <= c <= "Z" or "a" <= c <= "z":
            has_alpha = True
        s -= 1
    if not has_alpha:
        return _scrub_url_before_redacted(gap_raw + "[REDACTED]")[:-10]
    scheme_start = s + 1
    prefix = gap_raw[:scheme_start]
    if "://" in prefix:
        if "@" in prefix:
            prefix = _scrub_url_creds(prefix, stop_quotes=False)
        last_at_p = prefix.rfind("@")
        if prefix.rfind("://") > last_at_p:
            p_idx = prefix.find("://", last_at_p + 1)
            if p_idx != -1:
                pj = p_idx + 3
                p_colon = -1
                pn = len(prefix)
                while pj < pn and prefix[pj] not in "/\n\r \t@":
                    if prefix[pj] == ":":
                        p_colon = pj
                        break
                    pj += 1
                if p_colon != -1:
                    pk = p_colon + 1
                    tail_p = prefix[pk:]
                    dq_odd = tail_p.count('"') % 2
                    sq_odd = tail_p.count("'") % 2
                    prefix = prefix[:pk] + "[REDACTED]" + ('"' if dq_odd else "") + ("'" if sq_odd else "")
    n = len(gap_raw)
    j = sch_idx + 3
    colon = -1
    while j < n and gap_raw[j] not in "/\n\r \t@":
        if gap_raw[j] == ":":
            colon = j
            break
        j += 1
    if colon == -1:
        return prefix + gap_raw[scheme_start:]
    k = colon + 1
    if gap_raw.startswith("[REDACTED]", k):
        return prefix + gap_raw[scheme_start:]
    sep_pos = -1
    for idx in range(n - 1, k, -1):
        if gap_raw[idx] in ":,.;" and gap_raw[idx - 1] in ("'", '"', ")", "]"):
            cand_tail = gap_raw[idx + 1:]
            if (cand_tail and _SECRET_WORD_RE.search(cand_tail)
                    and ("[REDACTED]" in cand_tail or not any(c in cand_tail for c in "'\" \t\n\r/"))):
                sep_pos = idx
                break
    if sep_pos > k:
        pw_seg = gap_raw[k:sep_pos]
        if pw_seg == "[REDACTED]" or (len(pw_seg) == 11 and pw_seg.startswith("[REDACTED]") and pw_seg[-1] in ("'", '"')):
            return prefix + gap_raw[scheme_start:]
        close_q = (pw_seg[-1] if pw_seg and pw_seg[-1] in ("'", '"')
                   and gap_raw[:k].count(pw_seg[-1]) % 2 == 1 else "")
        return prefix + gap_raw[scheme_start:k] + "[REDACTED]" + close_q + gap_raw[sep_pos:]
    if k < n:
        pw_seg = gap_raw[k:]
        close_q = (pw_seg[-1] if pw_seg and pw_seg[-1] in ("'", '"')
                   and gap_raw[:k].count(pw_seg[-1]) % 2 == 1 else "")
        return prefix + gap_raw[scheme_start:k] + "[REDACTED]" + close_q
    return prefix + gap_raw[scheme_start:]


def _preserve_redacted_quote(scrubbed: str, raw: str) -> str:
    """Keep quotes around a trailing ``[REDACTED]`` when ``raw`` ended with a quote, so later KV passes
    still extend across Python implicit string concatenations."""
    if scrubbed.endswith("[REDACTED]") and raw and raw[-1] in ("'", '"'):
        q = raw[-1]
        return scrubbed[:-10] + f"{q}[REDACTED]{q}"
    return scrubbed


def _scrub_piece_open_url(piece: str, open_url: bool, keep_secret_word: bool = False) -> "tuple[str, bool]":
    """Advance cross-piece URL credential state across bracket-split segments of a single shell token."""
    cur = piece
    if open_url:
        if "@" in cur:
            at_i = cur.rfind("@")
            if at_i > 0 and cur[:at_i] != "[REDACTED]" and not (keep_secret_word and _SECRET_WORD_RE.search(cur[:at_i])):
                cur = "[REDACTED]" + cur[at_i:]
            open_url = False
        else:
            if cur and cur != "[REDACTED]" and not (keep_secret_word and _SECRET_WORD_RE.search(cur)):
                cur = "[REDACTED]"
    if "://" in cur:
        after_s = cur.rsplit("://", 1)[1]
        if "@" not in after_s and not any(c in " \t" for c in after_s):
            cur = _scrub_gap_open_url(cur)
            open_url = True
    return cur, open_url


def _advance_py_concat_end(
    text: str,
    cur_end: int,
    last_nl: int,
    fstr_memo: dict,
    unclosed_q_from: dict,
    closed_q_memo: dict,
) -> int:
    """Advance past adjacent Python implicit string concatenations (including multi-token triple-quoted
    strings) directly in ``text``, independent of shell quote-parity token boundaries."""
    n = len(text)
    while cur_end < n:
        p = cur_end
        while p < n:
            ch = text[p]
            if ch in " \t":
                p += 1
            elif ch == "\\" and p + 1 < n and text[p + 1] in "\r\n":
                p += 2
                if p < n and text[p - 1] == "\r" and text[p] == "\n":
                    p += 1
            else:
                break
        if p >= n:
            break
        nq = _py_str_quote_pos(text, p)
        if nq == -1:
            break
        is_triple = text.startswith(text[nq] * 3, nq)
        if _is_fstr_quote_at(text, nq, p):
            q_end = _skip_py_fstr(text, nq, last_nl, fstr_memo, unclosed_q_from, closed_q_memo)
        else:
            q_end = _skip_plain_py_quote(text, nq, unclosed_q_from, closed_q_memo)
        if q_end is None:
            break
        if (not is_triple and q_end < n
                and text[q_end] not in " \t\r\n\\,)}]:;+'\""
                and _py_str_quote_pos(text, q_end) == -1):
            break
        cur_end = q_end
    return cur_end


def _extend_rem_span_past_triple(
    text: str,
    rem_start: int,
    tokens: list,
    scan_i: int,
    last_nl: int,
    fstr_memo: dict,
    unclosed_q_from: dict,
    closed_q_memo: dict,
) -> "tuple[int, int]":
    """Extend ``tokens[scan_i][1]`` past any Python triple-quoted literal that opens inside
    ``text[rem_start:tokens[scan_i][1]]`` and closes in a subsequent shell token."""
    n_tok = len(tokens)
    cur_search = rem_start
    span_end = tokens[scan_i][1]
    while cur_search < span_end:
        p_dq = text.find('"""', cur_search, span_end)
        p_sq = text.find("'''", cur_search, span_end)
        cand = p_dq if (p_dq != -1 and (p_sq == -1 or p_dq < p_sq)) else p_sq
        if cand == -1:
            break
        c_end = (_skip_py_fstr(text, cand, last_nl, fstr_memo, unclosed_q_from, closed_q_memo)
                 if _is_fstr_quote_at(text, cand, cur_search)
                 else _skip_plain_py_quote(text, cand, unclosed_q_from, closed_q_memo))
        if c_end is not None and c_end > span_end:
            while scan_i < n_tok and tokens[scan_i][1] < c_end:
                scan_i += 1
            if scan_i >= n_tok:
                return n_tok - 1, c_end
            span_end = tokens[scan_i][1]
            cur_search = c_end
        else:
            cur_search = c_end if (c_end is not None and c_end > cand) else (cand + 3)
    return scan_i, span_end


def _scrub_rem_tail(rem_raw: str, _depth: int) -> str:
    cur = (_scrub_shell_tokens(rem_raw, _depth=_depth + 1, _allow_comments=False)
           if _depth < 6 else rem_raw)
    cur = _scrub_plain_kv(_scrub_quoted_kv(cur))
    return _preserve_redacted_quote(cur, rem_raw)


def _scrub_shell_tokens(text: str, _depth: int = 0, _allow_comments: bool = True) -> str:
    """Linear-time shell-token redaction pass that unquotes arbitrary POSIX quote concatenations (`foo' sec'`,
    `'alice:'sec`, `https://alice:***@...`, `-H 'Authorization: Key ***'`, `bash -lc`, `eval`, `$"..."`,
    and `$'\x2du'`) before inline regex scrubbing."""
    tokens, unclosed_pos = _tokenize_shell_spans_checked(text, _allow_comments=_allow_comments)
    if not tokens:
        return text
    edits: list = []
    i, n, shell_scan_end, text_len = 0, len(tokens), 0, len(text)
    shell_c_scripts: set[int] = set()
    shell_opt_flags: set[int] = set()
    last_nl = text.rfind("\n")
    last_at = text.rfind("@")
    assign_fstr_memo: dict[int, int] = {}
    assign_unclosed_q_from: dict[str, int] = {}
    assign_closed_q_memo: dict[int, int] = {}
    brack_open = 0
    while i < n:
        start, end, unq, is_op = tokens[i]
        if is_op:
            if unq in (";", "&&", "||"):
                brack_open = 0
            if unq.startswith("#") and len(unq) > 1:
                body = unq[1:]
                scrubbed_body = _scrub_comment_body(body, _depth=min(_depth + 1, 6))
                if scrubbed_body != body:
                    edits.append((start, end, "#" + scrubbed_body))
            i += 1
            continue
        if i in shell_c_scripts:
            nested = _scrub_shell_tokens(unq, _depth=_depth + 1)
            if nested != unq:
                edits.append((start, end, f"'{nested}'"))
            i += 1
            continue
        if _depth < 6 and i >= shell_scan_end and unq.rpartition("/")[2] in _SHELL_C_BINS:
            j = i + 1
            saw_c = False
            while j < n and not tokens[j][3]:
                tok_j = tokens[j][2]
                if tok_j in ("--", "-"):
                    shell_opt_flags.add(j)
                    j += 1
                    break
                if tok_j in _SHELL_LONG_VALUED_OPTS:
                    shell_opt_flags.add(j)
                    consume = 1
                elif tok_j.startswith("--"):
                    if "=" not in tok_j and not _SECRET_WORD_RE.search(tok_j):
                        shell_opt_flags.add(j)
                    consume = 0
                elif len(tok_j) > 1 and tok_j[0] in ("-", "+"):
                    shell_opt_flags.add(j)
                    flags = tok_j[1:]
                    if tok_j[0] == "-" and "c" in flags:
                        saw_c = True
                    consume = flags.count("o") + flags.count("O")
                else:
                    break
                j += 1
                while consume > 0 and j < n and not tokens[j][3]:
                    shell_opt_flags.add(j)
                    j += 1
                    consume -= 1
            shell_scan_end = max(shell_scan_end, j)
            if saw_c and j < n and not tokens[j][3]:
                shell_c_scripts.add(j)
                shell_scan_end = max(shell_scan_end, j + 1)
                i += 1
                continue
        if _depth < 6 and unq == "eval" and i + 1 < n and not tokens[i + 1][3]:
            j = i + 1
            while j < n and not tokens[j][3]:
                j += 1
            joined = " ".join(tokens[k][2] for k in range(i + 1, j))
            nested = _scrub_shell_tokens(joined, _depth=_depth + 1)
            if nested != joined:
                edits.append((tokens[i + 1][0], tokens[j - 1][1], f"'{nested}'"))
            i = j
            continue
        if unq.startswith("-"):
            if (i not in shell_opt_flags and _CURL_USER_FLAG_RE.fullmatch(unq)
                    and i + 1 < n and (i + 1) not in shell_c_scripts
                    and not tokens[i + 1][3] and ":" in tokens[i + 1][2]):
                ns, ne, nunq, _ = tokens[i + 1]
                user = _scrub_token_body(nunq.split(":", 1)[0], text_len, _depth)
                edits.append((ns, ne, f"{user}:[REDACTED]"))
                i += 2
                continue
            if ":" in unq and _CURL_USER_ATT_RE.match(unq):
                before, after = unq.split(":", 1)
                if after:
                    before = _scrub_token_body(before, text_len, _depth)
                    edits.append((start, end, f"{before}:[REDACTED]"))
                    i += 1
                    continue
            if (i not in shell_opt_flags and _CURL_HDR_FLAG_RE.fullmatch(unq)
                    and i + 1 < n and (i + 1) not in shell_c_scripts
                    and not tokens[i + 1][3] and ":" in tokens[i + 1][2]):
                ns, ne, nunq, _ = tokens[i + 1]
                hname, hval = nunq.split(":", 1)
                if _SECRET_WORD_RE.search(hname) and hval.strip():
                    hname = _scrub_token_body(hname, text_len, _depth)
                    edits.append((ns, ne, f"'{_scrub_header_value(hname, hval)}'"))
                    i += 2
                    continue
            if ":" in unq:
                hm = _CURL_HDR_ATT_RE.match(unq)
                if hm and ":" in hm.group(2):
                    prefix, rest = hm.group(1), hm.group(2)
                    hname, hval = rest.split(":", 1)
                    if _SECRET_WORD_RE.search(hname) and hval.strip():
                        hname = _scrub_token_body(hname, text_len, _depth)
                        edits.append((start, end, f"{prefix}'{_scrub_header_value(hname, hval)}'"))
                        i += 1
                        continue
            if unq.startswith("--"):
                if "=" in unq:
                    fname, fval = unq.split("=", 1)
                    if _SECRET_WORD_RE.search(fname) and fval:
                        fname = _scrub_token_body(fname, text_len, _depth)
                        edits.append((start, end, f"{fname}=[REDACTED]"))
                        i += 1
                        continue
                elif (_SECRET_WORD_RE.search(unq) and i + 1 < n and (i + 1) not in shell_c_scripts
                      and not tokens[i + 1][3] and not tokens[i + 1][2].startswith("-")):
                    if any(c in unq for c in "$`'\" \t\n:="):
                        scrubbed_flag = _scrub_token_body(unq, text_len, _depth)
                        if scrubbed_flag != unq:
                            edits.append((start, end, scrubbed_flag))
                    ns, ne, _, _ = tokens[i + 1]
                    edits.append((ns, ne, "[REDACTED]"))
                    i += 2
                    continue
        if (i >= 2 and not tokens[i - 2][3] and not tokens[i - 1][3]
                and tokens[i - 2][2].lower() == "config" and tokens[i - 1][2].lower() == "set"
                and _SECRET_WORD_RE.search(unq) and i + 1 < n and (i + 1) not in shell_c_scripts
                and not tokens[i + 1][3]):
            if any(c in unq for c in "$`'\" \t\n:="):
                scrubbed_key = _scrub_token_body(unq, text_len, _depth)
                if scrubbed_key != unq:
                    edits.append((start, end, scrubbed_key))
            ns, ne, _, _ = tokens[i + 1]
            edits.append((ns, ne, "[REDACTED]"))
            i += 2
            continue
        if "=" in unq:
            parsed_assign = _parse_assign_token(text[start:end], unq)
            if parsed_assign is not None and _SECRET_WORD_RE.search(parsed_assign[0]):
                k, v = parsed_assign
                k_scrubbed = _scrub_token_body(k, text_len, _depth) if any(c in k for c in "$`'\" \t\n:=") else k
                if v:
                    raw_tok_a = text[start:end]
                    eq_idx = raw_tok_a.find("=")
                    raw_rhs_a = raw_tok_a[eq_idx + 1:] if eq_idx != -1 else ""
                    if raw_rhs_a.startswith("[REDACTED]"):
                        if len(raw_rhs_a) > 10 and raw_rhs_a[10] in ",)}]:;":
                            rem_r = raw_rhs_a[10:]
                            rem_s = _scrub_rem_tail(rem_r, _depth)
                            if rem_s != rem_r or k_scrubbed != k:
                                edits.append((start, end, f"{k_scrubbed}=[REDACTED]{rem_s}"))
                        elif k_scrubbed != k:
                            edits.append((start, end, f"{k_scrubbed}={raw_rhs_a}"))
                        i += 1
                        continue
                    rq_a = _py_str_quote_pos(raw_rhs_a, 0)
                    end_edit = end
                    next_i = i + 1
                    tail_suffix = ""
                    if rq_a != -1:
                        rhs_base = start + eq_idx + 1
                        first_q_pos = rhs_base + rq_a
                        if _is_fstr_quote_at(text, first_q_pos, rhs_base):
                            first_q_end = _skip_py_fstr(
                                text, first_q_pos, last_nl,
                                assign_fstr_memo, assign_unclosed_q_from, assign_closed_q_memo,
                            )
                        else:
                            first_q_end = _skip_plain_py_quote(
                                text, first_q_pos, assign_unclosed_q_from, assign_closed_q_memo,
                            )
                        if first_q_end is not None:
                            concat_end = _advance_py_concat_end(
                                text, first_q_end, last_nl,
                                assign_fstr_memo, assign_unclosed_q_from, assign_closed_q_memo,
                            )
                            if concat_end < end and text[concat_end] not in ",)}]:;":
                                if len(raw_rhs_a) >= rq_a + 2 and raw_rhs_a[-1] in ("'", '"'):
                                    concat_end = _advance_py_concat_end(
                                        text, end, last_nl,
                                        assign_fstr_memo, assign_unclosed_q_from, assign_closed_q_memo,
                                    )
                                else:
                                    concat_end = end
                            scan_i = i
                            while scan_i < n and tokens[scan_i][1] < concat_end:
                                scan_i += 1
                            if scan_i < n and tokens[scan_i][1] == concat_end:
                                end_edit = concat_end
                                next_i = scan_i + 1
                            elif scan_i < n and tokens[scan_i][0] < concat_end < tokens[scan_i][1]:
                                if text[concat_end] in ",)}]:; \t\r\n" or text.endswith(('"""', "'''"), 0, concat_end):
                                    scan_i, span_end = _extend_rem_span_past_triple(
                                        text, concat_end, tokens, scan_i, last_nl,
                                        assign_fstr_memo, assign_unclosed_q_from, assign_closed_q_memo,
                                    )
                                    rem_raw = text[concat_end:span_end]
                                    tail_suffix = _scrub_rem_tail(rem_raw, _depth)
                                    end_edit = span_end
                                    next_i = scan_i + 1
                    edits.append((start, end_edit, f"{k_scrubbed}=[REDACTED]{tail_suffix}"))
                    i = next_i
                    continue
                if (i + 1 < n and tokens[i + 1][3] and tokens[i + 1][0] == end
                        and tokens[i + 1][2].startswith("(")):
                    if k_scrubbed != k:
                        edits.append((start, end, f"{k_scrubbed}="))
                    arr_start = tokens[i + 1][0]
                    arr_end, arr_closed = _scan_balanced(text, arr_start + 1, [], "array_paren")
                    if arr_end > arr_start + (2 if arr_closed else 1):
                        edits.append((arr_start, arr_end, "([REDACTED])" if arr_closed else "([REDACTED]"))
                    i += 1
                    while i < n and tokens[i][0] < arr_end:
                        i += 1
                    continue
        raw_tok = text[start:end]
        if '"""' in raw_tok or "'''" in raw_tok:
            q0_tq = _py_str_quote_pos(raw_tok, 0)
            handled_tq0 = False
            if q0_tq != -1 and raw_tok.startswith(raw_tok[q0_tq] * 3, q0_tq):
                tq_ch = raw_tok[q0_tq]
                tq_str = tq_ch * 3
                tq_abs = start + q0_tq
                tq_end = (_skip_py_fstr(text, tq_abs, last_nl, assign_fstr_memo, assign_unclosed_q_from, assign_closed_q_memo)
                          if _is_fstr_quote_at(text, tq_abs, start)
                          else _skip_plain_py_quote(text, tq_abs, assign_unclosed_q_from, assign_closed_q_memo))
                if tq_end is not None and tq_end > end:
                    cur_tq = _scrub_token_body(unq, text_len, _depth)
                    if cur_tq != unq:
                        cur_safe = cur_tq.replace(tq_str, "\\" + tq_ch + tq_ch * 2)
                        edits.append((start, end, raw_tok[:q0_tq + 3] + cur_safe))
                    i += 1
                    handled_tq0 = True
                    continue
            if not handled_tq0:
                tq_pos = -1
                tq_end = None
                search_p = (q0_tq + 3) if (q0_tq != -1 and raw_tok.startswith(raw_tok[q0_tq] * 3, q0_tq)) else 0
                rn_tq = len(raw_tok)
                while search_p < rn_tq:
                    p_dq = raw_tok.find('"""', search_p)
                    p_sq = raw_tok.find("'''", search_p)
                    cand = p_dq if (p_dq != -1 and (p_sq == -1 or p_dq < p_sq)) else p_sq
                    if cand == -1:
                        break
                    # Only treat `cand` as an opening triple-quote when preceded by a Python delimiter
                    # (optionally followed by a 1-2 char string prefix), not a closing `"""` mid-token.
                    is_open_cand = False
                    if cand > 0:
                        if raw_tok[cand - 1] in "=:,([{+;":
                            is_open_cand = True
                        elif (cand >= 2 and raw_tok[cand - 1] in _PY_STR_PREFIXES
                              and raw_tok[cand - 2] in "=:,([{+;"):
                            is_open_cand = True
                        elif (cand >= 3 and raw_tok[cand - 2:cand] in _PY_STR_PREFIXES
                              and raw_tok[cand - 3] in "=:,([{+;"):
                            is_open_cand = True
                    if not is_open_cand:
                        search_p = cand + 3
                        continue
                    c_abs = start + cand
                    c_end = (_skip_py_fstr(text, c_abs, last_nl, assign_fstr_memo, assign_unclosed_q_from, assign_closed_q_memo)
                             if _is_fstr_quote_at(text, c_abs, start)
                             else _skip_plain_py_quote(text, c_abs, assign_unclosed_q_from, assign_closed_q_memo))
                    if c_end is not None and c_end > end:
                        tq_pos = cand
                        tq_end = c_end
                        break
                    search_p = cand + 3
                if tq_pos != -1 and tq_end is not None:
                    tq_end = _advance_py_concat_end(
                        text, tq_end, last_nl,
                        assign_fstr_memo, assign_unclosed_q_from, assign_closed_q_memo,
                    )
                    chunk = text[start:tq_end]
                    chunk_kv = _scrub_plain_kv(_scrub_quoted_kv(chunk))
                    chunk_kv = _scrub_url_creds(chunk_kv, stop_quotes=True)
                    # R26-1: walk the tokens past the literal only when the chunk holds a secret. Walking first
                    # and discarding the walk rescanned every later chained triple-quoted literal per token.
                    if chunk_kv != chunk:
                        scan_i = i
                        while scan_i < n and tokens[scan_i][1] < tq_end:
                            scan_i += 1
                        if scan_i < n and tq_end < tokens[scan_i][1]:
                            scan_i, span_end = _extend_rem_span_past_triple(
                                text, tq_end, tokens, scan_i, last_nl,
                                assign_fstr_memo, assign_unclosed_q_from, assign_closed_q_memo,
                            )
                        else:
                            span_end = tokens[scan_i][1] if scan_i < n else tq_end
                        chunk_kv = _preserve_redacted_quote(chunk_kv, chunk)
                        if tq_end < span_end:
                            rem_raw = text[tq_end:span_end]
                            chunk_kv += _scrub_rem_tail(rem_raw, _depth)
                        edits.append((start, span_end, chunk_kv))
                        i = scan_i + 1
                        continue
        if "]" in raw_tok and brack_open > 0:
            first_rb = _find_unmatched_rbrack(raw_tok)
            if first_rb >= 0:
                rn = len(raw_tok)
                after_rb = first_rb
                while after_rb < rn and raw_tok[after_rb] == "]":
                    after_rb += 1
                rest = raw_tok[after_rb:]
                c_spans: list[tuple[int, int]] = []
                c_unclosed = -1
                c_open = 0
                if rest.startswith(("[", ".", ":", ",", ")", ";")):
                    c_spans, c_unclosed, c_open = _scan_tok_brackets(rest)
                c_closed = (c_open == 0)
                tail_after = "" if not c_closed else (rest[c_spans[-1][1]:] if c_spans else rest)
                is_assign_tail = tail_after.startswith(("=", "+="))
                is_sep_tail = tail_after.startswith((".", ":", ",", ")", ";"))
                if not c_closed or tail_after in ("", ",", ")", ";", ":") or is_assign_tail or is_sep_tail:
                    head_raw = raw_tok[:first_rb]
                    head_unq = ("".join(t[2] for t in _tokenize_shell_spans(head_raw))
                                if head_raw else "")
                    op_str = "+=" if tail_after.startswith("+=") else ("=" if tail_after.startswith("=") else "")
                    rhs_raw = tail_after[len(op_str):] if op_str else (tail_after if is_sep_tail else "")
                    rhs_unq = ("".join(t[2] for t in _tokenize_shell_spans(rhs_raw))
                               if rhs_raw else "")
                    # Avoid splitting a single shell URL/auth token that happens to contain `]=`
                    head_quoted_end = bool(head_raw) and head_raw[-1] in ("'", '"', ")", "]")
                    cross_url = (not head_quoted_end and "://" in head_unq and "@" in rest
                                 and not any(c in " \t@" for c in head_unq.rsplit("://", 1)[1]))
                    cross_hdr = (bool(rhs_raw) and bool(head_raw) and not head_quoted_end
                                 and ":" in head_unq and _SECRET_WORD_RE.search(head_unq))
                    if not cross_url and not cross_hdr:
                        brack_open = max(0, brack_open - (after_rb - first_rb)) + c_open
                        has_cross_url = ("://" in unq and "@" in unq
                                         and bool(_url_cred_spans(unq, allow_spaces=True, stop_after_at_ws=(_depth >= 7))))
                        open_url = False
                        sub_changed = False
                        if head_unq:
                            head_cur = _scrub_token_body(head_unq, text_len, _depth)
                            if has_cross_url:
                                head_cur, open_url = _scrub_piece_open_url(head_cur, open_url)
                            if head_cur != head_unq:
                                escaped = head_cur.replace("\\", "\\\\").replace('"', '\\"')
                                head_piece = f'"{escaped}"'
                                sub_changed = True
                            else:
                                head_piece = head_raw
                        else:
                            head_piece = head_raw
                        rest_pieces: list[str] = []
                        cur_p = 0
                        for s_i, e_i in c_spans:
                            gap_raw = rest[cur_p:s_i]
                            if gap_raw:
                                gap_unq = "".join(t[2] for t in _tokenize_shell_spans(gap_raw))
                                gap_cur = _scrub_token_body(gap_unq, text_len, _depth) if gap_unq else ""
                                if has_cross_url and gap_cur:
                                    gap_cur, open_url = _scrub_piece_open_url(gap_cur, open_url, keep_secret_word=True)
                                if gap_cur != gap_unq:
                                    escaped = gap_cur.replace("\\", "\\\\").replace('"', '\\"')
                                    rest_pieces.append(f'"{escaped}"' if (any(c in gap_cur for c in " \t\n'\"") or gap_raw[0] in "'\"") else gap_cur)
                                    sub_changed = True
                                else:
                                    rest_pieces.append(gap_raw)
                            sub_raw = rest[s_i + 1:e_i - 1]
                            sub_unq = ("".join(t[2] for t in _tokenize_shell_spans(sub_raw))
                                       if sub_raw else "")
                            sub_cur = _scrub_token_body(sub_unq, text_len, _depth) if sub_unq else ""
                            if has_cross_url and sub_cur:
                                sub_cur, open_url = _scrub_piece_open_url(sub_cur, open_url)
                            if sub_cur != sub_unq:
                                escaped = sub_cur.replace("\\", "\\\\").replace('"', '\\"')
                                rest_pieces.append(f'["{escaped}"]')
                                sub_changed = True
                            else:
                                rest_pieces.append(rest[s_i:e_i])
                            cur_p = e_i
                        if not c_closed:
                            gap_raw = rest[cur_p:c_unclosed]
                            if gap_raw:
                                gap_unq = "".join(t[2] for t in _tokenize_shell_spans(gap_raw))
                                gap_cur = _scrub_token_body(gap_unq, text_len, _depth) if gap_unq else ""
                                if has_cross_url and gap_cur:
                                    gap_cur, open_url = _scrub_piece_open_url(gap_cur, open_url, keep_secret_word=True)
                                if gap_cur != gap_unq:
                                    escaped = gap_cur.replace("\\", "\\\\").replace('"', '\\"')
                                    rest_pieces.append(f'"{escaped}"' if (any(c in gap_cur for c in " \t\n'\"") or gap_raw[0] in "'\"") else gap_cur)
                                    sub_changed = True
                                else:
                                    rest_pieces.append(gap_raw)
                            rest_pieces.append("[")
                            ctail_raw = rest[c_unclosed + 1:]
                            ctail_unq = ("".join(t[2] for t in _tokenize_shell_spans(ctail_raw))
                                         if ctail_raw else "")
                            ctail_cur = _scrub_token_body(ctail_unq, text_len, _depth) if ctail_unq else ""
                            if has_cross_url and ctail_cur:
                                ctail_cur, open_url = _scrub_piece_open_url(ctail_cur, open_url)
                            if ctail_cur != ctail_unq:
                                escaped = ctail_cur.replace("\\", "\\\\").replace('"', '\\"')
                                rest_pieces.append(f'"{escaped}"')
                                sub_changed = True
                            else:
                                rest_pieces.append(ctail_raw)
                        elif rhs_raw:
                            rhs_kv = (_scrub_plain_kv(_scrub_quoted_kv(rhs_raw))
                                      if (is_sep_tail and ("'" in rhs_raw or '"' in rhs_raw) and (":" in rhs_raw or "=" in rhs_raw))
                                      else rhs_raw)
                            if rhs_kv != rhs_raw:
                                if rhs_kv.endswith("[REDACTED]") and rhs_raw[-1] in ("'", '"'):
                                    rhs_kv = rhs_kv[:-10] + '"[REDACTED]"'
                                rest_pieces.append(rhs_kv)
                                sub_changed = True
                            else:
                                rhs_cur = _scrub_token_body(rhs_unq, text_len, _depth) if rhs_unq else ""
                                if has_cross_url and rhs_cur:
                                    rhs_cur, open_url = _scrub_piece_open_url(rhs_cur, open_url)
                                if rhs_cur != rhs_unq:
                                    escaped = rhs_cur.replace("\\", "\\\\").replace('"', '\\"')
                                    rhs_piece = f'"{escaped}"' if any(c in rhs_cur for c in " \t\n'\"") else rhs_cur
                                    rest_pieces.append(op_str + rhs_piece)
                                    sub_changed = True
                                else:
                                    rest_pieces.append(tail_after)
                        else:
                            rest_pieces.append(tail_after)
                        if sub_changed:
                            rebuilt = head_piece + raw_tok[first_rb:after_rb] + "".join(rest_pieces)
                            edits.append((start, end, rebuilt))
                        i += 1
                        continue
        if "[" in raw_tok:
            sub_spans, unclosed_p, open_depth = _scan_tok_brackets(raw_tok)
            first_lb = sub_spans[0][0] if sub_spans else unclosed_p
            pre_lb = raw_tok[:first_lb] if first_lb > 0 else ""
            pre_lb_quoted_end = bool(pre_lb) and pre_lb[-1] in (")", "]")
            after_scheme = pre_lb.rsplit("://", 1)[1] if "://" in pre_lb else ""
            url_crosses_lb = (
                first_lb > 0 and not pre_lb_quoted_end
                and "://" in pre_lb
                and (("@" in raw_tok[first_lb:] and not any(c in " \t@" for c in after_scheme))
                     or (open_depth > 0 and end <= last_at and not any(c in " \t@/" for c in after_scheme)))
            )
            pre_lb_tail_id = (pre_lb.rsplit(":", 1)[-1].rsplit(",", 1)[-1].rsplit(".", 1)[-1].rsplit(";", 1)[-1]
                              if url_crosses_lb else "")
            pre_lb_secret = bool(pre_lb_tail_id and _SECRET_WORD_RE.search(pre_lb_tail_id))
            if (not url_crosses_lb or pre_lb_secret or (open_depth > 0 and "@" not in raw_tok[first_lb:])) and open_depth > 0:
                brack_open += open_depth
                has_cross_url = ("://" in unq and "@" in unq
                                 and bool(_url_cred_spans(unq, allow_spaces=True, stop_after_at_ws=(_depth >= 7))))
                open_url = False
                pieces: list[str] = []
                sub_changed = False
                cur_p = 0
                for s_i, e_i in sub_spans:
                    gap_raw = raw_tok[cur_p:s_i]
                    if gap_raw:
                        if url_crosses_lb and cur_p == 0:
                            g_url = _scrub_gap_open_url(gap_raw)
                            open_url = True
                            if g_url != gap_raw:
                                pieces.append(g_url)
                                sub_changed = True
                            else:
                                pieces.append(gap_raw)
                        else:
                            gap_unq = "".join(t[2] for t in _tokenize_shell_spans(gap_raw))
                            gap_cur = _scrub_token_body(gap_unq, text_len, _depth) if gap_unq else ""
                            if has_cross_url and gap_cur:
                                gap_cur, open_url = _scrub_piece_open_url(gap_cur, open_url, keep_secret_word=True)
                            if gap_cur != gap_unq:
                                escaped = gap_cur.replace("\\", "\\\\").replace('"', '\\"')
                                pieces.append(f'"{escaped}"' if (any(c in gap_cur for c in " \t\n'\"") or gap_raw[0] in "'\"") else gap_cur)
                                sub_changed = True
                            else:
                                pieces.append(gap_raw)
                    sub_raw = raw_tok[s_i + 1:e_i - 1]
                    sub_unq = ("".join(t[2] for t in _tokenize_shell_spans(sub_raw))
                               if sub_raw else "")
                    sub_cur = _scrub_token_body(sub_unq, text_len, _depth) if sub_unq else ""
                    if has_cross_url and sub_cur:
                        sub_cur, open_url = _scrub_piece_open_url(sub_cur, open_url)
                    elif url_crosses_lb and "@" in sub_cur:
                        at_i = sub_cur.rfind("@")
                        if at_i > 0 and sub_cur[:at_i] != "[REDACTED]":
                            sub_cur = "[REDACTED]" + sub_cur[at_i:]
                    if sub_cur != sub_unq:
                        escaped = sub_cur.replace("\\", "\\\\").replace('"', '\\"')
                        pieces.append(f'["{escaped}"]')
                        sub_changed = True
                    else:
                        pieces.append(raw_tok[s_i:e_i])
                    cur_p = e_i
                gap_raw = raw_tok[cur_p:unclosed_p]
                if gap_raw:
                    if url_crosses_lb and cur_p == 0:
                        g_url = _scrub_gap_open_url(gap_raw)
                        open_url = True
                        if g_url != gap_raw:
                            pieces.append(g_url)
                            sub_changed = True
                        else:
                            pieces.append(gap_raw)
                    else:
                        gap_unq = "".join(t[2] for t in _tokenize_shell_spans(gap_raw))
                        gap_cur = _scrub_token_body(gap_unq, text_len, _depth) if gap_unq else ""
                        if has_cross_url and gap_cur:
                            gap_cur, open_url = _scrub_piece_open_url(gap_cur, open_url, keep_secret_word=True)
                        if gap_cur != gap_unq:
                            escaped = gap_cur.replace("\\", "\\\\").replace('"', '\\"')
                            pieces.append(f'"{escaped}"' if (any(c in gap_cur for c in " \t\n'\"") or gap_raw[0] in "'\"") else gap_cur)
                            sub_changed = True
                        else:
                            pieces.append(gap_raw)
                pieces.append("[")
                tail_raw = raw_tok[unclosed_p + 1:]
                tail_unq = ("".join(t[2] for t in _tokenize_shell_spans(tail_raw))
                            if tail_raw else "")
                tail_cur = _scrub_token_body(tail_unq, text_len, _depth) if tail_unq else ""
                if has_cross_url and tail_cur:
                    tail_cur, open_url = _scrub_piece_open_url(tail_cur, open_url)
                elif url_crosses_lb and "@" in tail_cur:
                    at_i = tail_cur.rfind("@")
                    if at_i > 0 and tail_cur[:at_i] != "[REDACTED]":
                        tail_cur = "[REDACTED]" + tail_cur[at_i:]
                if tail_cur != tail_unq:
                    escaped = tail_cur.replace("\\", "\\\\").replace('"', '\\"')
                    pieces.append(f'"{escaped}"')
                    sub_changed = True
                else:
                    pieces.append(tail_raw)
                if sub_changed:
                    edits.append((start, end, "".join(pieces)))
                i += 1
                continue
            if (not url_crosses_lb or pre_lb_secret) and sub_spans:
                after_last = raw_tok[sub_spans[-1][1]:]
                is_assign_after = after_last.startswith(("=", "+="))
                is_sep_after = after_last.startswith((".", ":", ",", ")", ";"))
                if after_last in ("", ",", ")", ":", ";") or is_assign_after or is_sep_after:
                    has_cross_url = ("://" in unq and "@" in unq
                                     and bool(_url_cred_spans(unq, allow_spaces=True, stop_after_at_ws=(_depth >= 7))))
                    open_url = False
                    op_str = "+=" if after_last.startswith("+=") else ("=" if after_last.startswith("=") else "")
                    rhs_raw = after_last[len(op_str):] if op_str else (after_last if is_sep_after else "")
                    rhs_unq = ("".join(t[2] for t in _tokenize_shell_spans(rhs_raw))
                               if rhs_raw else "")
                    pieces = []
                    sub_changed = False
                    cur_p = 0
                    for s_i, e_i in sub_spans:
                        gap_raw = raw_tok[cur_p:s_i]
                        if gap_raw:
                            if url_crosses_lb and cur_p == 0:
                                g_url = _scrub_gap_open_url(gap_raw)
                                open_url = True
                                if g_url != gap_raw:
                                    pieces.append(g_url)
                                    sub_changed = True
                                else:
                                    pieces.append(gap_raw)
                            else:
                                gap_unq = "".join(t[2] for t in _tokenize_shell_spans(gap_raw))
                                gap_cur = _scrub_token_body(gap_unq, text_len, _depth) if gap_unq else ""
                                if has_cross_url and gap_cur:
                                    gap_cur, open_url = _scrub_piece_open_url(gap_cur, open_url, keep_secret_word=True)
                                if gap_cur != gap_unq:
                                    escaped = gap_cur.replace("\\", "\\\\").replace('"', '\\"')
                                    pieces.append(f'"{escaped}"' if (any(c in gap_cur for c in " \t\n'\"") or gap_raw[0] in "'\"") else gap_cur)
                                    sub_changed = True
                                else:
                                    pieces.append(gap_raw)
                        sub_raw = raw_tok[s_i + 1:e_i - 1]
                        sub_unq = ("".join(t[2] for t in _tokenize_shell_spans(sub_raw))
                                   if sub_raw else "")
                        sub_cur = _scrub_token_body(sub_unq, text_len, _depth) if sub_unq else ""
                        if has_cross_url and sub_cur:
                            sub_cur, open_url = _scrub_piece_open_url(sub_cur, open_url)
                        elif url_crosses_lb and "@" in sub_cur:
                            at_i = sub_cur.rfind("@")
                            if at_i > 0 and sub_cur[:at_i] != "[REDACTED]":
                                sub_cur = "[REDACTED]" + sub_cur[at_i:]
                        if sub_cur != sub_unq:
                            escaped = sub_cur.replace("\\", "\\\\").replace('"', '\\"')
                            pieces.append(f'["{escaped}"]')
                            sub_changed = True
                        else:
                            pieces.append(raw_tok[s_i:e_i])
                        cur_p = e_i
                    if rhs_raw:
                        rhs_kv = (_scrub_plain_kv(_scrub_quoted_kv(rhs_raw))
                                  if (is_sep_after and ("'" in rhs_raw or '"' in rhs_raw) and (":" in rhs_raw or "=" in rhs_raw))
                                  else rhs_raw)
                        if rhs_kv != rhs_raw:
                            if rhs_kv.endswith("[REDACTED]") and rhs_raw[-1] in ("'", '"'):
                                rhs_kv = rhs_kv[:-10] + '"[REDACTED]"'
                            pieces.append(rhs_kv)
                            sub_changed = True
                        else:
                            rhs_cur = _scrub_token_body(rhs_unq, text_len, _depth) if rhs_unq else ""
                            if has_cross_url and rhs_cur:
                                rhs_cur, open_url = _scrub_piece_open_url(rhs_cur, open_url)
                            if rhs_cur != rhs_unq:
                                escaped = rhs_cur.replace("\\", "\\\\").replace('"', '\\"')
                                rhs_piece = f'"{escaped}"' if any(c in rhs_cur for c in " \t\n'\"") else rhs_cur
                                pieces.append(op_str + rhs_piece)
                                sub_changed = True
                            else:
                                pieces.append(after_last)
                    else:
                        pieces.append(after_last)
                    if sub_changed:
                        edits.append((start, end, "".join(pieces)))
                    i += 1
                    continue
        if (("'" in raw_tok or '"' in raw_tok) and "://" in raw_tok and "@" in raw_tok
                and (":" in raw_tok or "=" in raw_tok) and _SECRET_WORD_RE.search(raw_tok)):
            raw_kv = _scrub_plain_kv(_scrub_quoted_kv(raw_tok))
            if raw_kv != raw_tok:
                raw_kv = _scrub_url_creds(raw_kv, stop_quotes=True)
                unq_kv = "".join(t[2] for t in _tokenize_shell_spans(raw_kv))
                rem_spans = _url_cred_spans(unq_kv, allow_spaces=True, stop_after_at_ws=(_depth >= 7))
                if rem_spans:
                    res_kv = _preserve_redacted_quote(_apply_redactions(unq_kv, rem_spans), raw_tok)
                    keep_unwrapped = res_kv.endswith(('"[REDACTED]"', "'[REDACTED]'"))
                    edits.append((start, end, res_kv if (keep_unwrapped or not any(c in res_kv for c in " \t\n'")) else f"'{res_kv}'"))
                    i += 1
                    continue
                if _url_cred_spans(unq, allow_spaces=True, stop_after_at_ws=(_depth >= 7)):
                    raw_kv_u = _scrub_gap_open_url(raw_kv)
                    if raw_kv_u == raw_kv:
                        raw_kv_u = _scrub_url_before_redacted(raw_kv)
                    if raw_kv_u == raw_kv and "://" in unq_kv:
                        unq_kv_u = _scrub_url_before_redacted(unq_kv)
                        if unq_kv_u != unq_kv:
                            res_kv = _preserve_redacted_quote(unq_kv_u, raw_tok)
                            keep_unwrapped = res_kv.endswith(('"[REDACTED]"', "'[REDACTED]'"))
                            edits.append((start, end, res_kv if (keep_unwrapped or not any(c in res_kv for c in " \t\n'")) else f"'{res_kv}'"))
                            i += 1
                            continue
                    raw_kv = raw_kv_u
                raw_kv = _preserve_redacted_quote(raw_kv, raw_tok)
                edits.append((start, end, raw_kv))
                i += 1
                continue
        cur = _scrub_token_body(unq, text_len, _depth)
        if cur != unq:
            q0 = _py_str_quote_pos(raw_tok, 0)
            was_py_quoted = False
            if q0 != -1 and len(raw_tok) >= q0 + 2 and raw_tok[-1] == raw_tok[q0]:
                q0_abs = start + q0
                single_end = (_skip_py_fstr(text, q0_abs, last_nl, assign_fstr_memo, assign_unclosed_q_from, assign_closed_q_memo)
                              if _is_fstr_quote_at(text, q0_abs, start)
                              else _skip_plain_py_quote(text, q0_abs, assign_unclosed_q_from, assign_closed_q_memo))
                was_py_quoted = (single_end == end)
            if was_py_quoted:
                if raw_tok[q0] == "'" and "'" not in cur and "\\" not in cur:
                    edits.append((start, end, f"'{cur}'"))
                else:
                    escaped = cur.replace("\\", "\\\\").replace('"', '\\"')
                    edits.append((start, end, f'"{escaped}"'))
            else:
                cur_out = _preserve_redacted_quote(cur, raw_tok)
                if cur_out != cur:
                    edits.append((start, end, cur_out))
                else:
                    # Preserve a closing Python triple-quote (and optional trailing delimiters) so an
                    # earlier unclosed `"""` / `'''` token still closes for `_scrub_plain_kv` / `_scrub_quoted_kv`.
                    tq_tail = ""
                    if '"""' in raw_tok or "'''" in raw_tok:
                        r_end = len(raw_tok)
                        while r_end > 0 and raw_tok[r_end - 1] in ",)}]:;":
                            r_end -= 1
                        if r_end >= 3 and raw_tok[r_end - 3:r_end] in ('"""', "'''"):
                            cand_tail = raw_tok[r_end - 3:]
                            if not cur.endswith(cand_tail):
                                tq_tail = cand_tail
                    if tq_tail:
                        base_cur = cur[:-len(raw_tok[r_end:])] if (r_end < len(raw_tok) and cur.endswith(raw_tok[r_end:])) else cur
                        edits.append((start, end, base_cur + tq_tail))
                    else:
                        edits.append((start, end, f"'{cur}'" if any(c in cur for c in " \t\n'") else cur))
            i += 1
            continue
        if unq.lower() == "authorization:":
            j = i + 1
            vals = []
            while j < n and j not in shell_c_scripts and not tokens[j][3] and not tokens[j][2].startswith(("#", "-")):
                vals.append(tokens[j])
                j += 1
            if vals:
                if len(vals) >= 2 and _AUTH_SCHEME_PREFIX_RE.match(vals[0][2] + " x"):
                    edits.append((vals[1][0], vals[-1][1], "[REDACTED]"))
                else:
                    edits.append((vals[0][0], vals[-1][1], "[REDACTED]"))
                i = j
                continue
        i += 1
    if edits:
        out, pos = [], 0
        for s, e, rep in edits:
            out.append(text[pos:s])
            out.append(rep)
            pos = e
        out.append(text[pos:])
        res = "".join(out)
    else:
        res = text
    if _depth <= 5 and unclosed_pos is not None and _UNCLOSED_SEG_SPLIT_RE.search(res):
        parts = _UNCLOSED_SEG_SPLIT_RE.split(res)
        for idx in range(0, len(parts), 2):
            if parts[idx]:
                parts[idx] = _scrub_shell_tokens(parts[idx], _depth=6, _allow_comments=_allow_comments)
        res = "".join(parts)
    return res


def _redact_auth_hdr(m: "re.Match") -> str:
    val = m.group(2)
    stripped = val.strip()
    if not stripped or stripped.startswith("[REDACTED]"):
        return m.group(0)
    trail = val[len(val.rstrip(" \t")):]
    return m.group(1) + "[REDACTED]" + trail


def _scrub_curl_user(text: str) -> str:
    """Linear-time redactor for `-u`/`-U`/`--user`/`--proxy-user` credentials without quadratic backtracking."""
    out, pos = [], 0
    for m in _CURL_USER_FLAG_SCAN_RE.finditer(text):
        if m.start() < pos:
            continue
        vm = _CURL_USER_VAL_RE.match(text, m.end())
        if not vm:
            continue
        flag = m.group(1) if m.group(1) is not None else m.group(3)
        sep = m.group(2) if m.group(1) is not None else m.group(4)
        if vm.group(1) is not None:
            rep = f"{flag}{sep}$'{vm.group(1)}:[REDACTED]'"
        elif vm.group(2) is not None:
            rep = f"{flag}{sep}'{vm.group(2)}:[REDACTED]'"
        elif vm.group(3) is not None:
            rep = f'{flag}{sep}"{vm.group(3)}:[REDACTED]"'
        else:
            rep = f"{flag}{sep}{vm.group(4)}:[REDACTED]"
        out.append(text[pos:m.start()])
        out.append(rep)
        pos = vm.end()
    if not pos:
        return text
    out.append(text[pos:])
    return "".join(out)


def _scrub_flags(text: str) -> str:
    """Redact values of `--*` CLI flags whose own name contains a secret keyword, without letting preceding
    boolean flags (`--silent --private-token <val>`) consume the secret flag as their value."""
    out, pos = [], 0
    for m in _FLAG_TOK_RE.finditer(text):
        if m.start() < pos or not _SECRET_WORD_RE.search(m.group(0)):
            continue
        vm = _FLAG_VAL_RE.match(text, m.end())
        if not vm:
            continue
        sep, val = vm.group(1), vm.group(2)
        if ("=" not in sep and val.startswith("-")) or val.startswith("[REDACTED]"):
            continue
        out.append(text[pos:vm.start(2)])
        out.append("[REDACTED]")
        pos = vm.end(2)
    if not pos:
        return text
    out.append(text[pos:])
    return "".join(out)


def _redact_keyed(m: "re.Match", key_idx: int, val_idx: int) -> str:
    key, val = m.group(key_idx), m.group(val_idx)
    if not _SECRET_WORD_RE.search(key) or val.startswith("[REDACTED]"):
        return m.group(0)
    if key.lower() == "authorization" and m.string[m.end():].lstrip(" \t").startswith("[REDACTED]"):
        return m.group(0)
    return m.group(0)[:m.start(val_idx) - m.start(0)] + "[REDACTED]"


def _make_bracket_skipper(text: str):
    """Return an O(n)-amortized matcher ``skip_chain(pos) -> int`` advancing past any chained ``[...][...]``
    subscripts starting at ``pos`` (with optional spaces/tabs). Starts locally at each ``[`` (never from index 0)
    so prior quoted ``[`` characters cannot invert quote parity, skips Python ``#`` comments and PEP 701
    nested-quote f/t-strings inside subscripts, and path-compresses chains for O(n) worst case."""
    n = len(text)
    last_nl = text.rfind("\n")
    memo: dict[int, int] = {}
    chain_memo: dict[int, int] = {}
    fstr_memo: dict[int, int] = {}
    unclosed_q_from: dict[str, int] = {}
    closed_q_memo: dict[int, int] = {}

    def _find_one(start: int) -> "Optional[int]":
        if start in memo:
            res = memo[start]
            return None if res < 0 else res
        bstack = [start]
        k = start + 1
        while k < n and bstack:
            if k in memo:
                res = memo[k]
                if res < 0:
                    break
                k = res
                continue
            ch = text[k]
            if ch == "#" and k < last_nl:
                k = text.find("\n", k) + 1
                continue
            if ch == "\\" and k + 1 < n:
                nxt = text[k + 1]
                if nxt in ("'", '"'):
                    esc_q = "\\" + nxt
                    if k < unclosed_q_from.get(esc_q, n):
                        q_end = k + 2
                        while q_end < n:
                            if text[q_end] == "\\" and q_end + 1 < n:
                                if text[q_end + 1] == nxt:
                                    q_end += 2
                                    break
                                q_end += 2
                            else:
                                q_end += 1
                        else:
                            unclosed_q_from[esc_q] = min(unclosed_q_from.get(esc_q, n), k)
                            k += 2
                            continue
                        k = q_end
                        continue
                k += 2
                continue
            if ch in ("'", '"'):
                if _is_fstr_quote_at(text, k, start):
                    f_end = _skip_py_fstr(text, k, last_nl, fstr_memo, unclosed_q_from, closed_q_memo)
                    if f_end is not None:
                        k = f_end
                        continue
                q_end = _skip_plain_py_quote(text, k, unclosed_q_from, closed_q_memo)
                if q_end is not None:
                    k = q_end
                    continue
            if ch == "[":
                bstack.append(k)
            elif ch == "]":
                memo[bstack.pop()] = k + 1
            k += 1
        for open_idx in bstack:
            memo[open_idx] = -1
        res = memo.get(start, -1)
        return None if res < 0 else res

    def _skip_chain(pos: int) -> int:
        cur = pos
        visited: list[int] = []
        while cur < n:
            ws = cur
            while ws < n and text[ws] in " \t":
                ws += 1
            if ws >= n or text[ws] != "[":
                break
            if ws in chain_memo:
                cur = chain_memo[ws]
                break
            close_pos = _find_one(ws)
            if close_pos is None:
                chain_memo[ws] = cur
                break
            visited.append(ws)
            cur = close_pos
        for idx in visited:
            chain_memo[idx] = cur
        return cur

    return _skip_chain


_PY_STR_PREFIXES = frozenset({
    "r", "u", "b", "f", "t", "R", "U", "B", "F", "T",
    "rb", "rB", "Rb", "RB", "br", "bR", "Br", "BR",
    "rf", "rF", "Rf", "RF", "fr", "fR", "Fr", "FR",
    "rt", "rT", "Rt", "RT", "tr", "tR", "Tr", "TR",
})


def _py_str_quote_pos(text: str, pos: int) -> int:
    n = len(text)
    if pos >= n:
        return -1
    if text[pos] in ("'", '"'):
        return pos
    if pos + 1 < n and text[pos] in _PY_STR_PREFIXES and text[pos + 1] in ("'", '"'):
        return pos + 1
    if pos + 2 < n and text[pos:pos + 2] in _PY_STR_PREFIXES and text[pos + 2] in ("'", '"'):
        return pos + 2
    return -1


def _match_kv_val(text: str, pos: int, last_nl: int, fstr_memo: dict, unclosed_q_from: dict,
                  closed_q_memo: dict, val_memo: dict) -> "Optional[tuple[int, int]]":
    if pos in val_memo:
        return val_memo[pos]
    best_end = -1
    qpos = _py_str_quote_pos(text, pos)
    if qpos != -1:
        if _is_fstr_quote_at(text, qpos, pos):
            end_q = _skip_py_fstr(text, qpos, last_nl, fstr_memo, unclosed_q_from, closed_q_memo)
        else:
            end_q = _skip_plain_py_quote(text, qpos, unclosed_q_from, closed_q_memo)
        if end_q is not None:
            best_end = end_q
    vm = _QUOTED_KV_VAL_RE.match(text, pos)
    if vm and vm.end(1) > best_end:
        best_end = vm.end(1)
    res = (pos, best_end) if best_end > pos else None
    val_memo[pos] = res
    return res


def _scan_skip_region(text: str, start: int, chars_ok: str, memo: dict) -> int:
    """Strictly O(n)-amortized scan over ``chars_ok``, `#...\n` comments, and `\\\r?\n` continuations."""
    n = len(text)
    probe = start
    visited: list[int] = []
    while probe < n:
        if probe in memo:
            probe = memo[probe]
            break
        ch = text[probe]
        if ch in chars_ok:
            if ch in "\r\n([":
                visited.append(probe)
            probe += 1
        elif ch == "#":
            visited.append(probe)
            nl = text.find("\n", probe)
            probe = n if nl == -1 else nl + 1
        elif ch == "\\" and probe + 1 < n and text[probe + 1] in "\r\n":
            visited.append(probe)
            probe += 2
            if probe < n and text[probe - 1] == "\r" and text[probe] == "\n":
                probe += 1
        else:
            break
    memo[start] = probe
    for v in visited:
        memo[v] = probe
    return probe


def _skip_kv_rhs_prefix(text: str, pos: int, last_nl: int, fstr_memo: dict, unclosed_q_from: dict,
                        closed_q_memo: dict, nl_memo: dict, wrap_memo: dict, colon_memo: dict,
                        *, allow_nl_before_quote: bool = False) -> "tuple[int, bool]":
    """Skip explicit `\\<newline>` continuations and parenthesized/bracketed Python RHS wrappers
    (`(`, `[`, whitespace, newlines, `# ...\n` comments) before a secret value literal in O(n) amortized.
    Returns ``(new_pos, in_wrapper)``."""
    n = len(text)
    while pos < n:
        while pos < n and text[pos] in " \t":
            pos += 1
        if pos < n and text[pos] == "\\" and pos + 1 < n and text[pos + 1] in "\r\n":
            pos += 2
            if pos < n and text[pos - 1] == "\r" and text[pos] == "\n":
                pos += 1
            continue
        break
    if allow_nl_before_quote and pos < n and text[pos] in "\r\n#":
        probe = _scan_skip_region(text, pos, " \t\r\n", nl_memo)
        qpos = _py_str_quote_pos(text, probe)
        if probe < n and (qpos != -1 or text[probe] in "(["):
            if qpos != -1:
                is_dict_key = colon_memo.get(probe)
                if is_dict_key is None:
                    is_dict_key = False
                    if _is_fstr_quote_at(text, qpos, probe):
                        end_q = _skip_py_fstr(text, qpos, last_nl, fstr_memo, unclosed_q_from, closed_q_memo)
                    else:
                        end_q = _skip_plain_py_quote(text, qpos, unclosed_q_from, closed_q_memo)
                    if end_q is not None:
                        after_q = end_q
                        while after_q < n and text[after_q] in " \t":
                            after_q += 1
                        if after_q < n and text[after_q] == ":":
                            is_dict_key = True
                    colon_memo[probe] = is_dict_key
                if is_dict_key:
                    return pos, False
            pos = probe
    if pos < n and text[pos] in "([":
        nxt = pos + 1
        if nxt < n and (text[nxt] in " \t\r\n(\\[#'\"" or _py_str_quote_pos(text, nxt) != -1):
            probe = _scan_skip_region(text, pos, "([ \t\r\n", wrap_memo)
            if probe < n and text[probe] not in ")]":
                return probe, True
    return pos, False


def _extend_concat_quoted_rhs(text: str, val_s: int, val_e: int, in_wrapper: bool,
                              last_nl: int, fstr_memo: dict, unclosed_q_from: dict,
                              closed_q_memo: dict, val_memo: dict, nl_memo: dict,
                              concat_memo: "Optional[dict]" = None) -> int:
    """Extend a quoted secret value span across adjacent Python implicit string concatenations
    on the same line, inside `(...)` / `[...]` wrappers, or across `\\<newline>` continuations."""
    if val_s >= val_e or _py_str_quote_pos(text, val_s) == -1:
        return val_e
    key0 = (val_e, in_wrapper)
    if concat_memo is not None and key0 in concat_memo:
        return concat_memo[key0]
    n = len(text)
    cur_e = val_e
    visited: list[tuple[int, bool]] = []
    while cur_e < n:
        ckey = (cur_e, in_wrapper)
        if concat_memo is not None and ckey in concat_memo:
            cur_e = concat_memo[ckey]
            break
        visited.append(ckey)
        if in_wrapper:
            probe = _scan_skip_region(text, cur_e, " \t\r\n", nl_memo)
        else:
            probe = cur_e
            while probe < n:
                ch = text[probe]
                if ch in " \t":
                    probe += 1
                elif ch == "\\" and probe + 1 < n and text[probe + 1] in "\r\n":
                    probe += 2
                    if probe < n and text[probe - 1] == "\r" and text[probe] == "\n":
                        probe += 1
                else:
                    break
        if probe >= n or _py_str_quote_pos(text, probe) == -1:
            break
        span = _match_kv_val(text, probe, last_nl, fstr_memo, unclosed_q_from, closed_q_memo, val_memo)
        if span is None:
            break
        after_q = span[1]
        while after_q < n and text[after_q] in " \t":
            after_q += 1
        if after_q < n and text[after_q] == ":":
            break
        cur_e = span[1]
    if concat_memo is not None:
        for vk in visited:
            concat_memo[vk] = cur_e
    return cur_e


def _scrub_quoted_kv(text: str, *, _out_spans: "Optional[list[tuple[int, int]]]" = None) -> str:
    """Redact quoted key:value and subscripted key['sub']... = value secrets without non-secret skips."""
    out, pos, n = [], 0, len(text)
    skip_brackets = None
    last_nl = text.rfind("\n")
    fstr_memo: dict[int, int] = {}
    unclosed_q_from: dict[str, int] = {}
    closed_q_memo: dict[int, int] = {}
    val_memo: dict[int, Optional[tuple[int, int]]] = {}
    nl_memo: dict[int, int] = {}
    wrap_memo: dict[int, int] = {}
    colon_memo: dict[int, bool] = {}
    ws_memo: dict[int, int] = {}
    concat_memo: dict[tuple[int, bool], int] = {}
    for m in _QUOTED_KV_KEY_RE.finditer(text):
        if m.start() < pos or not _SECRET_WORD_RE.search(m.group(2)):
            continue
        val_start = m.end()
        if "]" in m.group(3):
            if val_start < n and (text[val_start] == "[" or text[val_start] in " \t"):
                if skip_brackets is None:
                    skip_brackets = _make_bracket_skipper(text)
                val_start = skip_brackets(val_start)
            while val_start < n and text[val_start] in " \t":
                val_start += 1
            op_m = _QUOTED_ASSIGN_OP_RE.match(text, val_start)
            if not op_m:
                continue
            val_start = op_m.end()
        val_start, in_wrapper = _skip_kv_rhs_prefix(
            text, val_start, last_nl, fstr_memo, unclosed_q_from, closed_q_memo,
            nl_memo, wrap_memo, colon_memo, allow_nl_before_quote=True
        )
        if text.startswith("[REDACTED]", val_start) and (val_start + 10 >= n or text[val_start + 10] in " \t\r\n,)}];"):
            continue
        span = _match_kv_val(text, val_start, last_nl, fstr_memo, unclosed_q_from, closed_q_memo, val_memo)
        if span is None:
            continue
        val_s, val_e = span
        if text.startswith("[REDACTED]", val_s) and (val_e - val_s == 10 or text[val_s + 10] in ",)}];"):
            continue
        if m.group(2).lower() == "authorization":
            k = ws_memo.get(val_e)
            if k is None:
                k = val_e
                while k < n and text[k] in " \t":
                    k += 1
                ws_memo[val_e] = k
            if text.startswith("[REDACTED]", k):
                continue
        val_e = _extend_concat_quoted_rhs(
            text, val_s, val_e, in_wrapper, last_nl, fstr_memo, unclosed_q_from, closed_q_memo,
            val_memo, nl_memo, concat_memo,
        )
        if _out_spans is not None:
            _out_spans.append((val_s, val_e))
            pos = val_e
            continue
        out.append(text[pos:val_s])
        out.append("[REDACTED]")
        pos = val_e
    if _out_spans is not None or not pos:
        return text
    out.append(text[pos:])
    return "".join(out)


def _scrub_plain_kv(text: str, *, _out_spans: "Optional[list[tuple[int, int]]]" = None) -> str:
    """Redact plain key=val / key: val / key['a']['b'] = val secrets without non-secret skips."""
    out, pos, n = [], 0, len(text)
    skip_brackets = None
    last_nl = text.rfind("\n")
    fstr_memo: dict[int, int] = {}
    unclosed_q_from: dict[str, int] = {}
    closed_q_memo: dict[int, int] = {}
    val_memo: dict[int, Optional[tuple[int, int]]] = {}
    nl_memo: dict[int, int] = {}
    wrap_memo: dict[int, int] = {}
    colon_memo: dict[int, bool] = {}
    ws_memo: dict[int, int] = {}
    concat_memo: dict[tuple[int, bool], int] = {}
    for m in _PLAIN_KV_KEY_RE.finditer(text):
        if m.start() < pos or not _SECRET_WORD_RE.search(m.group(1)):
            continue
        val_start = m.end()
        has_brackets = False
        if val_start < n and (text[val_start] == "[" or text[val_start] in " \t"):
            if skip_brackets is None:
                skip_brackets = _make_bracket_skipper(text)
            after_brack = skip_brackets(val_start)
            if after_brack > val_start:
                val_start = after_brack
                has_brackets = True
        if has_brackets:
            while val_start < n and text[val_start] in " \t":
                val_start += 1
            op_m = _QUOTED_ASSIGN_OP_RE.match(text, val_start)
            if not op_m:
                continue
            rhs_start, in_wrapper = _skip_kv_rhs_prefix(
                text, op_m.end(), last_nl, fstr_memo, unclosed_q_from, closed_q_memo,
                nl_memo, wrap_memo, colon_memo, allow_nl_before_quote=True
            )
        else:
            op_m = _PLAIN_KV_OP_RE.match(text, val_start)
            if not op_m:
                continue
            is_eq = "=" in op_m.group(0)
            rhs_start, in_wrapper = _skip_kv_rhs_prefix(
                text, op_m.end(), last_nl, fstr_memo, unclosed_q_from, closed_q_memo,
                nl_memo, wrap_memo, colon_memo, allow_nl_before_quote=is_eq
            )
        if text.startswith("[REDACTED]", rhs_start) and (rhs_start + 10 >= n or text[rhs_start + 10] in " \t\r\n,)}];"):
            continue
        span = _match_kv_val(text, rhs_start, last_nl, fstr_memo, unclosed_q_from, closed_q_memo, val_memo)
        if span is None:
            continue
        val_s, val_e = span
        if text.startswith("[REDACTED]", val_s) and (val_e - val_s == 10 or text[val_s + 10] in ",)}];"):
            continue
        if m.group(1).lower() == "authorization":
            k = ws_memo.get(val_e)
            if k is None:
                k = val_e
                while k < n and text[k] in " \t":
                    k += 1
                ws_memo[val_e] = k
            if text.startswith("[REDACTED]", k):
                continue
        val_e = _extend_concat_quoted_rhs(
            text, val_s, val_e, in_wrapper, last_nl, fstr_memo, unclosed_q_from, closed_q_memo,
            val_memo, nl_memo, concat_memo,
        )
        if _out_spans is not None:
            _out_spans.append((val_s, val_e))
            pos = val_e
            continue
        out.append(text[pos:val_s])
        out.append("[REDACTED]")
        pos = val_e
    if _out_spans is not None or not pos:
        return text
    out.append(text[pos:])
    return "".join(out)


# The approval card's excerpt (at most `_SUBJECT_MAX` characters) reads at most `_SCRUB_WINDOW` characters of a
# call, which bounds its cost on every reachable path.
_SCRUB_WINDOW = 2048
# Where a secret could be (round 27): the excerpt ends before the first one. Names are a short, stable list; the
# syntax that carries a value after a name (YAML on the next line, `|=`, `set KEY VALUE`, heredocs, tuples) is not,
# so nothing at or after a name is shown and the scrubber only ever sees text without one.
_CUT_NAME_RE = re.compile(
    r"(?=[A-Za-z])(?:(?i:token|secret|oauth|pass(?:wd|word|phrase|code)|(?:api|private|auth|access)[\s_.-]?key"
    r"|credential|authori[sz]ation|bearer|cookie|signature|service[_.-]?account|webhook"
    r"|(?:store|key|db|smtp|root|admin|user|trust|pg|mysql|redis|proxy|ftp|mail|vpn|ssl|api|smb|ldap|sudo|cert|vault|git)pass(?![A-Za-z])"
    r"|(?:bind|db|root|admin|user|ldap|pg|mysql|redis|smtp|smb|sudo|ssh|ftp|proxy|vpn|cert|vault|git)pw(?![A-Za-z])"
    r"|(?:master|app|signing|encrypt(?:ion)?|priv|client|fal|ssh|gpg|tls|ssl|hmac|jwt|proxy|enc|sec|aes|session)key(?![A-Za-z])"
    r"|basicauth(?![A-Za-z])"
    r"|\bcreds?(?![A-Za-z])"
    r"|\b(?:keys?|pass|pw|pwd|auth|creds?|jwt|pat|psk)(?:[_.-][A-Za-z0-9_.-]*|\d+)"
    r"|\b(?:keys?|pass|pw|pwd|auth|jwt|pat|psk|sshpass)(?:"
    r"[ \t\v\f\r]*\](?:[ \t\v\f\r]*\[[^\]\n]{0,64}\]){0,4}(?:[ \t\v\f\r\n]*(?:[|?+:]?=|:|,)|\s+or\b)"
    r"|[ \t\v\f\r]*(?:[|?+:]?=|:|,)"
    r"|[ \t\v\f\r]*\n[ \t\v\f\r]*(?:[|?+:]?=|:)"
    r"|[ \t\v\f\r]*\)\s+or\b)"
    r"|\b(?:set|setenv)(?:[ \t]+[^\s;|&]+){0,3}[ \t]+(?:keys?|pass|pw|pwd|auth|creds?|jwt|pat|psk|sshpass)\b"
    r"|\bsig=)"
    r"|(?-i:\bSSHPASS(?![A-Za-z]))"
    r"|(?-i:[a-z](?:Keys?|Pass|Pw|Pwd|Auth|Creds?|Jwt|Pat|Psk)(?![a-z]))"
    r"|(?-i:\b(?:keys?|pass|pw|pwd|auth|creds?|jwt|pat|psk)[A-Z]))"
    r"|(?=[_.-])(?i:-----BEGIN"
    r"|[_.-](?:(?:keys?|pass|pw|pwd|auth|creds?)(?![A-Za-z])|(?:jwt|pat|psk)(?![A-Za-z0-9]))"
    r"|--set(?:[ \t]+[^\s;|&]+){0,3}[ \t]+(?:keys?|pass|pw|pwd|auth|creds?|jwt|pat|psk|sshpass)\b"
    r"|--?(?:(?:keys?|pass(?:in|out)?|pw|pwd|auth|creds?)(?![A-Za-z])|(?:jwt|pat|psk)(?![A-Za-z0-9])))"
    r"|(?-i:[0-9](?:Keys?|Pass|Pw|Pwd|Auth|Creds?|Jwt|Pat|Psk)(?![a-z]))",
    re.ASCII,
)
_CUT_NAME_HINTS = (
    "key", "pass", "pw", "auth", "cred", "jwt", "pat", "psk",
    "token", "secret", "oauth", "bearer", "cookie", "sig", "service", "webhook", "-----begin",
)
_CUT_USERINFO_RE = re.compile(r":[^\s/@:]+@")
_PY_PFX_SQUASH = r"(?:(?:[rRuUbBfFtT]|[fFbBtT][rR]|[rR][fFbBtT])[ \t]+)?"
_CUT_USER_FLAG_RE = re.compile(
    r"(?:(?<!\S)|(?<=[\[,(]))(?:-[A-TV-Za-tv-z0-9#]*[uU]|--(?:proxy-)?user)"
    r"(?:[ \t]*|=|\s*,\s*" + _PY_PFX_SQUASH + r")[^\s:,;|\n\[(\]]*:"
)
_CUT_SCHEME_RE = re.compile(r"(?<![A-Za-z0-9+.-])[0-9+.-]*[A-Za-z][A-Za-z0-9+.-]*://")
_CUT_TOKEN_RE = re.compile(r"[A-Za-z0-9_+=-]{32,}")
# Known token prefixes (and real-shaped FAL `<uuid>:<32+ hex>` keys), also for shorter or single-case tokens.
_CUT_PREFIX_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:(?:[sr]k_(?:live|test)_|hf_|npm_|AIza|gh[pousr]_|github_pat_|glpat-|glrt-|glsa_"
    r"|xox[abeopsr]-|AKIA|ASIA|gsk_|xai-|whsec_|pplx-|do[opr]_v1_|shp(?:at|ca|pa|ss)_|sbp_|pypi-"
    r"|sntryu_|ntn_|lin_api_|tvly-|pcsk_|figd_|pscale_tkn_|tgp_v1_|NRAK-|sq0(?:csp|atp)-)[A-Za-z0-9_-]{12,}"
    r"|dt0c01\.[A-Za-z0-9_.-]{12,}"
    r"|(?:hv[sbr]\.|SG\.)[A-Za-z0-9_.-]{20,}"
    r"|(?:csk-|fc-)[A-Za-z0-9_-]{20,}"
    r"|(?<!_)(?:r8_|re_|fw_|vcp_|rnd_|glc_|ops_|cfat_)[A-Za-z0-9_-]{20,}"
    r"|dapi[0-9a-f]{32}(?![0-9a-fA-F])"
    r"|[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}:[0-9a-fA-F]{32,})"
)
_PY_STDIN_KWARG_RE = re.compile(
    r"(?:\b(?:input|stdin)[ \t]*=|\.(?:communicate|stdin\.write(?:lines)?)[ \t]*\(|\bfile[ \t]*=[^\n,)=;]*stdin\b)"
)
_PY_STDIN_FEED_RE = re.compile(
    r"(?:\b(?:input|stdin)[ \t]*=|\.(?:communicate|write(?:lines|_text|_bytes)?)[ \t]*\(|\bfile[ \t]*=[^\n,)=;]*stdin\b)"
)
_PY_FILE_WRITE_FAST_RE = re.compile(
    r"(?:\bfile[ \t]*=|\b(?:NamedTemporaryFile|TemporaryFile|SpooledTemporaryFile|mkstemp)[ \t]*\()"
)
_PY_OPEN_CALL_RE = re.compile(r"\b(?:open|fdopen)[ \t]*\(")
_PY_POPEN_CALL_RE = re.compile(r"\bpopen[ \t]*\(")
_PY_WRITE_MODE_RE = re.compile(r"(?:mode[ \t]*=[ \t]*)?['\"][rbt]{0,2}[wa+x][rbt+]{0,2}['\"]")
_PY_POPEN_WRITE_MODE_RE = re.compile(r"(?:mode[ \t]*=[ \t]*)?['\"][bt]?w[bt]?['\"]")
_PY_OPEN_STRUCT_RE = re.compile(r"\b(?:open|fdopen)[ \t]*\(|[()'\",#]")
_PY_POPEN_STRUCT_RE = re.compile(r"\bpopen[ \t]*\(|[()'\",#]")
_PY_METHOD_CALL_RE = re.compile(r"\.[A-Za-z_][A-Za-z0-9_]*\(")
_CUT_REDIS_AUTH_RE = re.compile(r"(?i:\bAUTH\b)")
_SUBCMD_ARG_RE = re.compile(r"(?<![ \t])[ \t]+((?!\||>|&|;)\S)|,[ \t\r\n]*((?!-|\]|\)|,)\S)")
_SMB_SHELL_SHARE_RE = re.compile(r"(?<!\S)(?:['\"](?://|\\\\)|(?://|\\\\))")
_SMB_PY_SHARE_RE = re.compile(
    r"(?<![A-Za-z0-9_])(?:(?:[fFbBtT][rR]|[rR][fFbBtT]|[rRuUbBfFtT])?)(?:'''|\"\"\"|'|\")(?://|\\\\)"
)
# Tools whose short flag or subcommand carries a password with no secret keyword in the command text (R28-4..R35-6).
# Fourth field `raw=True` scans `text` (preserving quotes around spaces inside one arg).
# `flag_re=None` triggers only when stdin is piped/heredoc/procsub/temp-file (`|`, `<<`, `<(`, `>`+`<`) or Python stdin/pipe-fed.
_CUT_TOOL_PASS_FLAGS = (
    (re.compile(r"(?<![A-Za-z0-9_.-])sshpass\b"), None, re.compile(r"(?<![A-Za-z0-9_.-])-[A-Za-ce-oq-z]*[pd]\S*"), False),
    (re.compile(r"(?<![A-Za-z0-9_.-])sshpass\b"), None, re.compile(
        r"(?<![A-Za-z0-9_.-])-[A-Za-eg-z]*f(?:[ \t]*|\s*,\s*" + _PY_PFX_SQUASH + r")(?:/dev/(?:stdin\b|fd/)|<\()"
    ), False),
    (re.compile(r"(?<![A-Za-z0-9_.-])sshpass\b"), None, None, False),
    (re.compile(r"(?<![A-Za-z0-9_.-])(?:un)?zip\b"), None, re.compile(r"(?<![A-Za-z0-9_.-])-[A-OQ-Za-z0-9]*P\S*"), False),
    (re.compile(r"(?<![A-Za-z0-9_.-])(?:7z[arz]?|(?:un)?rar)\b"), None, re.compile(r"(?<![A-Za-z0-9_.-])-h?p\S*"), False),
    (re.compile(r"(?<![A-Za-z0-9_.-])openssl\b"), None, re.compile(r"(?<![A-Za-z0-9_.-])-[kK]\S*"), False),
    (re.compile(r"(?<![A-Za-z0-9_.-])(?:mysql(?:dump|admin)?|mariadb(?:-dump)?|mongo(?:sh|dump|restore|export|import)?|cqlsh|twine|ncftp(?:put|get|ls)?)\b"),
     None, re.compile(r"(?<![A-Za-z0-9_.-])-[A-Za-oq-z0-9]*p\S*"), False),
    (re.compile(r"(?<![A-Za-z0-9_.-])(?:docker|podman|nerdctl|helm|skopeo|oras|buildah|crane)\b"),
     re.compile(r"\blogin\b"), re.compile(r"(?<![A-Za-z0-9_.-])-[A-Za-oq-z0-9]*p\S*"), False),
    (re.compile(r"(?<![A-Za-z0-9_.-])(?:redis|valkey)-cli\b"), None, re.compile(r"(?<![A-Za-z0-9_.-])-a\S*"), False),
    (re.compile(r"(?<![A-Za-z0-9_.-])(?:redis|valkey)-cli\b"), _CUT_REDIS_AUTH_RE, _SUBCMD_ARG_RE, False),
    (re.compile(r"(?<![A-Za-z0-9_.-])(?:redis|valkey)-cli\b"),
     re.compile(r"(?i:\bAUTH\b)|(?<![A-Za-z0-9_.-])(?:-[A-Za-wy-z]*x\b|--askpass\b)"), None, False),
    (re.compile(r"(?<![A-Za-z0-9_.-])(?:https?|xh)\b(?!:)"), None, re.compile(r"(?<![A-Za-z0-9_.-])-[A-Zb-z0-9]*a\S*"), False),
    (re.compile(r"(?<![A-Za-z0-9_.-])ldap(?:search|modify|add|delete|whoami|compare)\b"),
     None, re.compile(r"(?<![A-Za-z0-9_.-])-[A-Za-vx-z]*w\S*"), False),
    (re.compile(r"(?<![A-Za-z0-9_.-])ldap(?:search|modify|add|delete|whoami|compare)\b"),
     None, re.compile(
         r"(?:(?<!\S)|(?<=[\[,(]))-[A-Za-xz0-9]*y(?:[ \t]*|\s*,\s*" + _PY_PFX_SQUASH + r")(?:/dev/(?:stdin\b|fd/)|-(?![A-Za-z0-9_.-])|<<<|<\()"
     ), False),
    (re.compile(r"(?<![A-Za-z0-9_.-])ldap(?:search|modify|add|delete|whoami|compare)\b"),
     re.compile(r"(?:(?<!\S)|(?<=[\[,(]))-[A-VX-Za-z0-9]*W[A-VX-Za-z0-9]*\b"), None, False),
    (re.compile(r"(?<![A-Za-z0-9_.-])(?:mosquitto_(?:pub|sub)|sqlcmd|ipmitool|bcp)\b"),
     None, re.compile(r"(?<![A-Za-z0-9_.-])-[A-OQ-Za-z0-9]*P\S*"), False),
    (re.compile(r"(?<![A-Za-z0-9_.-])ipmitool\b"),
     None, re.compile(
         r"(?:(?<!\S)|(?<=[\[,(]))-[A-EG-Za-z0-9]*f(?:[ \t]*|\s*,\s*" + _PY_PFX_SQUASH + r")(?:/dev/(?:stdin\b|fd/)|-(?![A-Za-z0-9_.-])|<<<|<\()"
     ), False),
    (re.compile(r"(?<![A-Za-z0-9_.-])ipmitool\b"),
     re.compile(r"(?:(?<!\S)|(?<=[\[,(]))-[A-Zb-z0-9]*a[A-Zb-z0-9]*\b"), None, False),
    (re.compile(r"(?<![A-Za-z0-9_.-])smbclient\b"),
     None, re.compile(
         r"(?:(?<!\S)|(?<=[\[,(]))(?:-[B-Za-z0-9]*A(?:[ \t]*|\s*,\s*" + _PY_PFX_SQUASH + r")|--authentication-file(?:[ \t]+|=|\s*,\s*" + _PY_PFX_SQUASH + r"))(?:/dev/(?:stdin\b|fd/)|-(?![A-Za-z0-9_.-])|<<<|<\()"
     ), False),
    (re.compile(r"(?<![A-Za-z0-9_.-])ncftp(?:put|get|ls)?\b"),
     None, re.compile(
         r"(?:(?<!\S)|(?<=[\[,(]))-[A-EG-Za-z0-9]*f(?:[ \t]*|\s*,\s*" + _PY_PFX_SQUASH + r")(?:/dev/(?:stdin\b|fd/)|-(?![A-Za-z0-9_.-])|<<<|<\()"
     ), False),
    (re.compile(r"(?<![A-Za-z0-9_.-])ssh-keygen\b"),
     None, re.compile(r"(?<![A-Za-z0-9_.-])-[A-MOQ-Za-z0-9]*[NP]\S*"), False),
    (re.compile(r"(?<![A-Za-z0-9_.-])sudo\b"),
     None, re.compile(r"(?<![A-Za-z0-9_.-])(?:-[A-RT-Za-z]*S\S*|--stdin\b)"), False),
    (re.compile(r"(?<![A-Za-z0-9_.-])vault\b"),
     re.compile(r"\blogin\b"), _SUBCMD_ARG_RE, False),
    (re.compile(r"(?<![A-Za-z0-9_.-])vault\b"),
     re.compile(r"\blogin\b"), None, False),
    (re.compile(r"(?<![A-Za-z0-9_.-])rclone\b"),
     re.compile(r"\bobscure\b"), _SUBCMD_ARG_RE, False),
    (re.compile(r"(?<![A-Za-z0-9_.-])rclone\b"),
     re.compile(r"\bobscure\b"), None, False),
    (re.compile(r"(?<![A-Za-z0-9_.-])ansible-vault\b"),
     re.compile(r"\bencrypt_string\b"), _SUBCMD_ARG_RE, False),
    (re.compile(r"(?<![A-Za-z0-9_.-])ansible-vault\b"),
     re.compile(r"\bencrypt_string\b"), None, False),
    (re.compile(r"(?<![A-Za-z0-9_.-])ansible-vault\b"),
     None, re.compile(
         r"(?:(?<!\S)|(?<=[\[,(]))--vault-id(?:[ \t]+|=|\s*,\s*" + _PY_PFX_SQUASH + r")(?:[^\s@;,\[(=]*@)?(?:<\(|/dev/(?:stdin\b|fd/))"
     ), False),
    (re.compile(r"(?<![A-Za-z0-9_.-])ansible-vault\b"),
     re.compile(
         r"(?:(?<!\S)|(?<=[\[,(]))--vault-id(?:[ \t]+|=|\s*,\s*" + _PY_PFX_SQUASH + r")(?:[^\s@;,\[(=]*@)?prompt\b"
     ), None, False),
    (re.compile(r"(?<![A-Za-z0-9_.-])kinit\b"), None, None, False),
    (re.compile(r"(?<![A-Za-z0-9_.-])snmp(?:walk|get(?:next)?|set|bulk(?:walk|get)|trap)\b"),
     None, re.compile(r"(?<![A-Za-z0-9_.-])-(?!v2c(?![A-Za-z0-9_]))[B-WY-Za-bd-z0-9]*[cAX]\S*"), False),
    (re.compile(r"(?<![A-Za-z0-9_.-])curl\b"),
     None, re.compile(
         r"(?:(?<!\S)|(?<=[\[,(]))(?:-[A-JL-Za-z0-9#]*K(?:[ \t]*|\s*,\s*" + _PY_PFX_SQUASH + r")|--(?:config|netrc-file)(?:[ \t]+|=|\s*,\s*" + _PY_PFX_SQUASH + r")|-[A-Za-ac-z0-9#]*b(?:[ \t]*|\s*,\s*" + _PY_PFX_SQUASH + r")|--cookie(?:[ \t]+|=|\s*,\s*" + _PY_PFX_SQUASH + r"))(?:/dev/(?:stdin\b|fd/)|-(?![A-Za-z0-9_.-])|<<<|<\()"
     ), False),
    (re.compile(r"(?<![A-Za-z0-9_.-])glab\b"),
     re.compile(r"\blogin\b"), re.compile(r"(?<![A-Za-z0-9_.-])(?:-[A-Za-su-z0-9]*t\S*|--stdin\b)"), False),
    (re.compile(r"(?<![A-Za-z0-9_.-])tea\b"),
     re.compile(r"\blogin\b"), re.compile(r"(?<![A-Za-z0-9_.-])-[A-Za-oq-su-z0-9]*[pt]\S*"), False),
    (re.compile(r"(?<![A-Za-z0-9_.-])cargo\b"),
     re.compile(r"\blogin\b"), _SUBCMD_ARG_RE, False),
    (re.compile(r"(?<![A-Za-z0-9_.-])cargo\b"),
     re.compile(r"\blogin\b"), None, False),
    (re.compile(r"(?<![A-Za-z0-9_.-])poetry\b"),
     re.compile(r"\bpublish\b"), re.compile(r"(?<![A-Za-z0-9_.-])-[A-Za-oq-z0-9]*p\S*"), False),
    (re.compile(r"(?<![A-Za-z0-9_.-])uv\b"),
     re.compile(r"\bpublish\b"), re.compile(r"(?<![A-Za-z0-9_.-])-[A-Za-oq-su-z0-9]*[pt]\S*"), False),
    (re.compile(r"(?<![A-Za-z0-9_.-])npm\b"),
     re.compile(r"\b(?:login|adduser)\b"), None, False),
    (re.compile(r"(?<![A-Za-z0-9_.-])cryptsetup\b"),
     None, re.compile(
         r"(?:(?<!\S)|(?<=[\[,(]))(?:-[A-Za-ce-z0-9]*d(?:[ \t]*|\s*,\s*" + _PY_PFX_SQUASH + r")|--key-file(?:[ \t]+|=|\s*,\s*" + _PY_PFX_SQUASH + r"))(?:/dev/(?:stdin\b|fd/)|-(?![A-Za-z0-9_.-])|<<<|<\()"
     ), False),
    (re.compile(r"(?<![A-Za-z0-9_.-])cryptsetup\b"),
     re.compile(r"\b(?:open|(?:luks|plain|loopaes|tcrypt|bitlk|fvault2)Open|luks(?:Format|AddKey|ChangeKey|RemoveKey|KillSlot|Resume)|reencrypt|resize|refresh)\b"),
     None, False),
    (re.compile(r"(?<![A-Za-z0-9_.-])r?age\b"),
     None, re.compile(
         r"(?:(?<!\S)|(?<=[\[,(]))(?:-[A-Za-hj-z0-9]*i(?:[ \t]*|\s*,\s*" + _PY_PFX_SQUASH + r")|--identity(?:[ \t]+|=|\s*,\s*" + _PY_PFX_SQUASH + r"))(?:/dev/(?:stdin\b|fd/)|-(?![A-Za-z0-9_.-])|<<<|<\()"
     ), False),
    (re.compile(r"(?<![A-Za-z0-9_.-])r?age\b"),
     re.compile(r"(?:(?<!\S)|(?<=[\[,(]))-[A-Za-oq-z0-9]*p[A-Za-oq-z0-9]*\b"), None, False),
)
# Tool flags reading credentials from a file path; cut to 0 when `>`/`|`/`<<` or a Python write precedes the tool (R36-5..R39-1).
_CRED_FILE_TOOLS = frozenset((
    "sshpass", "curl", "ansible-vault", "ipmitool", "smbclient",
    "ldapsearch", "ldapmodify", "ldapadd", "ldapdelete", "ldapwhoami", "ldapcompare",
    "ncftp", "ncftpput", "ncftpget", "ncftpls",
    "cryptsetup", "age", "rage",
))
_CUT_CRED_FILE_FLAGS = (
    (re.compile(r"(?<![A-Za-z0-9_.-])sshpass\b"),
     re.compile(r"(?<![A-Za-z0-9_.-])-[A-Za-eg-z]*f\S*")),
    (re.compile(r"(?<![A-Za-z0-9_.-])curl\b"),
     re.compile(r"(?:(?<!\S)|(?<=[\[,(]))(?:-[A-JL-Za-z0-9#]*K\S*|--(?:config|netrc-file)\b|-[A-Za-ac-z0-9#]*b\S*|--cookie\b)")),
    (re.compile(r"(?<![A-Za-z0-9_.-])ansible-vault\b"),
     re.compile(r"(?:(?<!\S)|(?<=[\[,(]))--vault-id\b")),
    (re.compile(r"(?<![A-Za-z0-9_.-])ipmitool\b"),
     re.compile(r"(?:(?<!\S)|(?<=[\[,(]))-[A-EG-Za-z0-9]*f\S*")),
    (re.compile(r"(?<![A-Za-z0-9_.-])ldap(?:search|modify|add|delete|whoami|compare)\b"),
     re.compile(r"(?:(?<!\S)|(?<=[\[,(]))-[A-Za-xz0-9]*y\S*")),
    (re.compile(r"(?<![A-Za-z0-9_.-])smbclient\b"),
     re.compile(r"(?:(?<!\S)|(?<=[\[,(]))(?:-[B-Za-z0-9]*A\S*|--authentication-file\b)")),
    (re.compile(r"(?<![A-Za-z0-9_.-])ncftp(?:put|get|ls)?\b"),
     re.compile(r"(?:(?<!\S)|(?<=[\[,(]))-[A-EG-Za-z0-9]*f\S*")),
    (re.compile(r"(?<![A-Za-z0-9_.-])cryptsetup\b"),
     re.compile(r"(?:(?<!\S)|(?<=[\[,(]))(?:-[A-Za-ce-z0-9]*d\S*|--key-file\b)")),
    (re.compile(r"(?<![A-Za-z0-9_.-])r?age\b"),
     re.compile(r"(?:(?<!\S)|(?<=[\[,(]))(?:-[A-Za-hj-z0-9]*i\S*|--identity\b)")),
)
# Separator-gated flags (`curl -u/-U/-E/-b`, `smbclient -U`, `lftp -u`) scanned monotonically in O(n) (R33-1..R36-6).
_CUT_SEP_FLAG_SPECS = (
    (re.compile(r"(?<![A-Za-z0-9_.-])curl\b"),
     re.compile(r"(?:(?<!\S)|(?<=['\"]))(?:-[A-DF-TV-Za-tv-z0-9#]*[uUE]|--(?:proxy-)?(?:user|cert))"), ":", True),
    (re.compile(r"(?<![A-Za-z0-9_.-])curl\b"),
     re.compile(r"(?:(?<!\S)|(?<=['\"]))(?:-[A-Za-ac-z0-9#]*b|--cookie)"), "=", False),
    (re.compile(r"(?<![A-Za-z0-9_.-])smbclient\b"),
     re.compile(r"(?:(?<!\S)|(?<=['\"]))(?:-[A-TV-Za-z0-9]*U|--user)"), "%", False),
    (re.compile(r"(?<![A-Za-z0-9_.-])lftp\b"),
     re.compile(r"(?:(?<!\S)|(?<=['\"]))(?:-[A-Za-tv-z0-9]*u|--user)"), ",", False),
)
_CUT_TOOL_ANY_RE = re.compile(
    r"(?<![A-Za-z0-9_.-])(?:sshpass|(?:un)?zip|7z[arz]?|(?:un)?rar|openssl|mysql(?:dump|admin)?|"
    r"mariadb(?:-dump)?|mongo(?:sh|dump|restore|export|import)?|cqlsh|twine|ncftp(?:put|get|ls)?|"
    r"docker|podman|nerdctl|helm|skopeo|oras|buildah|crane|"
    r"(?:redis|valkey)-cli|(?:https?|xh)(?!:)|ldap(?:search|modify|add|delete|whoami|compare)|"
    r"mosquitto_(?:pub|sub)|sqlcmd|ipmitool|bcp|ssh-keygen|sudo|vault|rclone|ansible-vault|kinit|"
    r"snmp(?:walk|get(?:next)?|set|bulk(?:walk|get)|trap)|curl|smbclient|lftp|"
    r"glab|tea|cargo|poetry|uv|npm|cryptsetup|r?age)\b"
)
_CUT_SQUASHED = frozenset("'\"\\`")
_PY_STR_PFX1 = frozenset("rRuUbBfFtT")
_PY_STR_PFX2 = frozenset(("fr", "rf", "br", "rb", "tr", "rt"))
_CONT_RE = re.compile(r"(?<!\\)((?:\\\\)*)\\\r?\n")
_QSPACE_RE = re.compile(r"(['\"])[ \t\r\n\v\f]+(?=['\"])")
_PY_PFX_Q_RE = re.compile(r"(?<![A-Za-z0-9_'\"])((?:[fFbBtT][rR]|[rR][fFbBtT]|[rRuUbBfFtT]))(?=['\"])")
_STRIP_Q_TRANS = str.maketrans("", "", "'\"\\`")
_UNICODE_WS_RE = re.compile(r"[\x85\u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000]")


def _prep_for_cut(text: str) -> str:
    """Strip ANSI/8-bit CSI/OSC escapes and normalize Unicode whitespace before `_secret_cut` scans (R29-6, R30-7)."""
    if "\x1b" in text or "\x9b" in text:
        text = _ANSI_RE.sub("", text)
    if not text.isascii():
        text = _UNICODE_WS_RE.sub(" ", text)
    return text


def _has_sep(chunk: str, sep: str, disallow_scheme: bool) -> bool:
    if not disallow_scheme:
        return sep in chunk
    pos = chunk.find(sep)
    while pos != -1:
        if not chunk.startswith("://", pos):
            return True
        pos = chunk.find(sep, pos + 3)
    return False


_SHELL_WORD_PLAIN_RE = re.compile(r"[^\s'\"\\]+")
_DQUOTE_PLAIN_RE = re.compile(r"[^\"\\\n]+")
_SQUOTE_PLAIN_RE = re.compile(r"[^'\\\n]+")


def _skip_shell_ws(text: str, k: int) -> int:
    """Skip horizontal shell whitespace and POSIX `\\r?\\n` line continuations (R34-3)."""
    n = len(text)
    while k < n:
        ch = text[k]
        if ch in " \t":
            k += 1
        elif ch == "\\" and k + 1 < n and text[k + 1] == "\n":
            k += 2
        elif ch == "\\" and k + 2 < n and text[k + 1] == "\r" and text[k + 2] == "\n":
            k += 3
        else:
            break
    return k


_SHELL_DQUOTE_PLAIN_RE = re.compile(r'[^"\\]+')
_SHELL_SQUOTE_PLAIN_RE = re.compile(r"[^'\\]+")
_PY_EXPR_PLAIN_RE = re.compile(r"[^\s#'\"()\[\]{},;+.%]+")


def _skip_py_ws_comments(text: str, k: int) -> int:
    """Skip whitespace and Python `#...\n` comments monotonically in O(n) (R35-3)."""
    n = len(text)
    while k < n:
        ch = text[k]
        if ch.isspace():
            k += 1
        elif ch == "#":
            nl = text.find("\n", k + 1)
            if nl == -1:
                return n
            k = nl + 1
        else:
            break
    return k


def _scan_shell_word(text: str, k: int) -> int:
    n = len(text)
    while k < n and not text[k].isspace():
        ch = text[k]
        if ch == "\\":
            if k + 2 < n and text[k + 1] == "\r" and text[k + 2] == "\n":
                k += 3
            else:
                k = min(k + 2, n)
        elif ch == "'":
            end = text.find("'", k + 1)
            k = n if end == -1 else end + 1
        elif ch == '"':
            k += 1
            while k < n and text[k] != '"':
                if text[k] == "\\":
                    if k + 2 < n and text[k + 1] == "\r" and text[k + 2] == "\n":
                        k += 3
                    else:
                        k = min(k + 2, n)
                else:
                    m = _SHELL_DQUOTE_PLAIN_RE.match(text, k)
                    k = m.end() if m else k + 1
            if k < n and text[k] == '"':
                k += 1
        else:
            m = _SHELL_WORD_PLAIN_RE.match(text, k)
            k = m.end() if m else k + 1
    return k


def _py_str_prefix_start(text: str, quote_idx: int) -> Optional[int]:
    """If `quote_idx` opens a standalone or Python-prefixed string literal, return the token start; else None."""
    if quote_idx == 0:
        return 0
    prev = text[quote_idx - 1]
    if not (prev.isalnum() or prev == "_"):
        return quote_idx
    if prev in _PY_STR_PFX1:
        if quote_idx == 1 or not (text[quote_idx - 2].isalnum() or text[quote_idx - 2] == "_"):
            return quote_idx - 1
        if (quote_idx >= 2 and text[quote_idx - 2:quote_idx].lower() in _PY_STR_PFX2
                and (quote_idx == 2 or not (text[quote_idx - 3].isalnum() or text[quote_idx - 3] == "_"))):
            return quote_idx - 2
    return None


def _scan_quoted_literal(text: str, q_idx: int, *, allow_nl: bool = False) -> tuple[int, int, int]:
    """Scan a single-, double-, or triple-quoted literal starting at `q_idx`; return (val_start, val_end, after_end)."""
    n = len(text)
    q = text[q_idx]
    if text[q_idx:q_idx + 3] == q * 3:
        k = q_idx + 3
        val_start = k
        tq = q * 3
        end = text.find(tq, k)
        if end == -1:
            return val_start, n, n
        while k < n:
            bs = text.find("\\", k, end)
            if bs == -1:
                return val_start, end, end + 3
            k = min(bs + 2, n)
            if k > end:
                end = text.find(tq, k)
                if end == -1:
                    return val_start, n, n
        return val_start, n, n
    k = q_idx + 1
    val_start = k
    if allow_nl:
        plain_re = _SHELL_DQUOTE_PLAIN_RE if q == '"' else _SHELL_SQUOTE_PLAIN_RE
        while k < n and text[k] != q:
            if text[k] == "\\":
                k = min(k + 2, n)
            else:
                m = plain_re.match(text, k)
                k = m.end() if m else k + 1
    else:
        plain_re = _DQUOTE_PLAIN_RE if q == '"' else _SQUOTE_PLAIN_RE
        while k < n and text[k] != q and text[k] != "\n":
            if text[k] == "\\":
                k = min(k + 2, n)
            else:
                m = plain_re.match(text, k)
                k = m.end() if m else k + 1
    return val_start, k, min(n, k + 1) if (k < n and text[k] == q) else k


def _py_lit_quote_idx(text: str, k: int) -> Optional[int]:
    """If `text[k:]` starts a Python string literal (with optional prefix), return quote index; else None."""
    n = len(text)
    if k >= n:
        return None
    ch = text[k]
    if ch in ("'", '"'):
        return k
    if ch in _PY_STR_PFX1:
        if k + 1 < n and text[k + 1] in ("'", '"'):
            return k + 1
        if k + 2 < n and text[k:k + 2].lower() in _PY_STR_PFX2 and text[k + 2] in ("'", '"'):
            return k + 2
    return None


_PY_EXPR_KW = frozenset(("or", "and", "if", "else"))


def _py_context_parens(text: str, tok_start: int) -> tuple[bool, int]:
    """Return `(in_py_ctx, open_parens)` by walking back over whitespace and wrapper `(` before `tok_start` (R39-3..R39-5)."""
    j = tok_start - 1
    open_parens = 0
    while j >= 0:
        while j >= 0 and text[j].isspace():
            j -= 1
        if j >= 0 and text[j] == "(":
            open_parens += 1
            j -= 1
            continue
        break
    prev = text[j] if j >= 0 else ""
    return (open_parens > 0 or prev in "[,=+:%{"), open_parens


def _has_py_open_write(
    text: str,
    limit: int,
    *,
    popen_only: bool = False,
    skip_single_write_before: Optional[int] = None,
) -> bool:
    """Monotonic O(n) check for write-mode Python `open`/`.open`/`fdopen` (or `popen`) calls in `text[:limit]` (R39-2)."""
    if popen_only:
        if "popen" not in text[:limit] or not _PY_POPEN_WRITE_MODE_RE.search(text, 0, limit):
            return False
        head_re, mode_re, struct_re = _PY_POPEN_CALL_RE, _PY_POPEN_WRITE_MODE_RE, _PY_POPEN_STRUCT_RE
    else:
        if "open" not in text[:limit] or not _PY_WRITE_MODE_RE.search(text, 0, limit):
            return False
        head_re, mode_re, struct_re = _PY_OPEN_CALL_RE, _PY_WRITE_MODE_RE, _PY_OPEN_STRUCT_RE
    pos = 0
    while pos < limit:
        m = head_re.search(text, pos, limit)
        if not m:
            return False
        is_dot = (not popen_only) and m.start() > 0 and text[m.start() - 1] == "."
        k = m.end()
        depth = 1
        stack: list[list] = [[1, is_dot, False]]
        k0 = _skip_py_ws_comments(text, k)
        if k0 < limit and (is_dot or text.startswith("mode", k0)) and mode_re.match(text, k0):
            stack[-1][2] = True
        for sm in struct_re.finditer(text, k, limit):
            idx = sm.start()
            if idx < k:
                continue
            end = sm.end()
            if end - idx > 1:
                depth += 1
                n_dot = (not popen_only) and idx > 0 and text[idx - 1] == "."
                frame = [depth, n_dot, False]
                stack.append(frame)
                k = end
                k0 = _skip_py_ws_comments(text, k)
                if k0 < limit and (n_dot or text.startswith("mode", k0)) and mode_re.match(text, k0):
                    frame[2] = True
                continue
            ch = text[idx]
            if ch == "(":
                depth += 1
                k = end
            elif ch == ")":
                if stack[-1][0] == depth:
                    frame = stack.pop()
                    if frame[2]:
                        if not (
                            skip_single_write_before is not None
                            and text.startswith(").write", idx)
                            and ")" not in text[idx + 1:skip_single_write_before]
                        ):
                            return True
                depth -= 1
                k = end
                if not stack:
                    break
            elif ch == ",":
                k = end
                if stack[-1][0] == depth:
                    k0 = _skip_py_ws_comments(text, k)
                    if k0 < limit and mode_re.match(text, k0):
                        stack[-1][2] = True
            elif ch == "#":
                nl = text.find("\n", end, limit)
                k = limit if nl == -1 else nl + 1
                if k >= limit:
                    break
            else:
                _, _, after = _scan_quoted_literal(text, idx)
                k = after if after > idx else end
        else:
            k = limit
        if any(f[2] for f in stack):
            return True
        pos = max(pos + 1, k)
    return False


def _has_py_file_write(text: str, limit: int, *, skip_single_write_before: Optional[int] = None) -> bool:
    chunk = text[:limit]
    if ("file" in chunk or "Temp" in chunk or "mkstemp" in chunk) and _PY_FILE_WRITE_FAST_RE.search(text, 0, limit):
        return True
    return _has_py_open_write(text, limit, popen_only=False, skip_single_write_before=skip_single_write_before)


def _skip_shell_redir(text: str, k: int) -> Optional[int]:
    """If `text[k:]` starts a POSIX/bash shell redirection (`2>/dev/null`, `< /dev/null`, `>> f`, `&>/dev/null`, `2>&1`), return index after its target word; else None (R39-3)."""
    n = len(text)
    j = k
    while j < n and text[j].isdigit():
        j += 1
    if j >= n:
        return None
    ch = text[j]
    if j > k and ch not in "><":
        return None
    if ch == "&":
        if j + 1 < n and text[j + 1] == ">":
            j += 3 if (j + 2 < n and text[j + 2] == ">") else 2
        else:
            return None
    elif ch == ">":
        j += 2 if (j + 1 < n and text[j + 1] in ">|&") else 1
    elif ch == "<":
        if j + 2 < n and text[j + 1:j + 3] in ("<<", "<-"):
            j += 3
        elif j + 1 < n and text[j + 1] in "<>&":
            j += 2
        else:
            j += 1
    else:
        return None
    j = _skip_shell_ws(text, j)
    if j < n and text[j] not in "|&;)\n":
        j = _scan_shell_word(text, j)
    return j


def _scan_py_arg_expr(
    text: str,
    k: int,
    sep: str,
    disallow_scheme: bool,
    *,
    expect_op: bool = False,
    strict_shell_stop: bool = False,
    open_parens: int = 0,
) -> tuple[bool, int]:
    """Monotonically scan one Python list element expression up to top-level `,`/']'/')', checking quoted literals (R35-3..R39-4)."""
    n = len(text)
    start_k = k
    depth = 0
    while k < n:
        prev_k = k
        k = _skip_py_ws_comments(text, k)
        if k >= n:
            break
        crossed_nl = "\n" in text[prev_k:k]
        ch = text[k]
        if depth == 0 and ch in ",])};":
            if ch == ")" and open_parens > 0:
                open_parens -= 1
                expect_op = True
                k += 1
                continue
            break
        if depth == 0 and strict_shell_stop and expect_op:
            if ch in "+.%":
                if k > start_k and (ch in "+%" or _PY_METHOD_CALL_RE.match(text, k) is not None):
                    strict_shell_stop = False
                expect_op = False
                k += 1
                continue
            if ch in "([{":
                depth += 1
                k += 1
                continue
            q_idx = _py_lit_quote_idx(text, k)
            if q_idx is not None:
                if (not crossed_nl and text[q_idx:q_idx + 3] != text[q_idx] * 3
                        and q_idx + 1 < n and text[q_idx + 1] == "-"):
                    break
                vs, ve, after = _scan_quoted_literal(text, q_idx)
                if _has_sep(text[vs:ve], sep, disallow_scheme):
                    return True, after
                k = after if after > k else k + 1
                continue
            m_kw = _PY_EXPR_PLAIN_RE.match(text, k)
            if m_kw and m_kw.group() in _PY_EXPR_KW:
                strict_shell_stop = False
                expect_op = False
                k = m_kw.end()
                continue
            break
        if ch in "([{":
            depth += 1
            expect_op = True
            k += 1
            continue
        if ch in ")]}":
            if depth > 0:
                depth -= 1
            expect_op = True
            k += 1
            continue
        q_idx = _py_lit_quote_idx(text, k)
        if q_idx is not None:
            vs, ve, after = _scan_quoted_literal(text, q_idx)
            if _has_sep(text[vs:ve], sep, disallow_scheme):
                return True, after
            k = after if after > k else k + 1
            expect_op = True
            continue
        if ch in "+.%":
            expect_op = False
            k += 1
            continue
        m = _PY_EXPR_PLAIN_RE.match(text, k)
        k = m.end() if m else k + 1
        if depth == 0:
            expect_op = True
    return False, k


def _advance_py_elem(text: str, k: int, *, extra_close: int = 0) -> int:
    """Monotonically advance past the rest of a Python list element expression to top-level `,`/']'/')'/'}'/';' (R36-4, R39-3)."""
    n = len(text)
    depth = 0
    while k < n:
        k = _skip_py_ws_comments(text, k)
        if k >= n:
            break
        ch = text[k]
        if depth == 0 and ch in ",]};":
            break
        if ch in "([{":
            depth += 1
            k += 1
            continue
        if ch in ")]}":
            if depth > 0:
                depth -= 1
                k += 1
                continue
            if ch == ")" and extra_close > 0:
                extra_close -= 1
                k += 1
                continue
            break
        q_idx = _py_lit_quote_idx(text, k)
        if q_idx is not None:
            _, _, after = _scan_quoted_literal(text, q_idx)
            k = after if after > k else k + 1
            continue
        if ch in "+.%":
            k += 1
            continue
        m = _PY_EXPR_PLAIN_RE.match(text, k)
        k = m.end() if m else k + 1
    return k


_SMB_VALUED_SHORT = frozenset("UWpmcsIOTdARbilntDMo")
_SMB_VALUED_LONG = frozenset((
    "--user", "--workgroup", "--port", "--max-protocol", "--command", "--configfile",
    "--ip-address", "--socket-options", "--tar", "--debuglevel", "--authentication-file",
    "--name-resolve", "--send-buffer", "--scope", "--log-basename", "--netbiosname",
    "--timeout", "--directory", "--message", "--option", "--signing", "--realm",
    "--client-protection", "--kerberos-ccache", "--use-kerberos",
))


def _smb_flag_takes_arg(tok: str) -> bool:
    """Return True when an smbclient option token consumes the following argument token (R37-4)."""
    if tok.startswith("--"):
        return "=" not in tok and tok in _SMB_VALUED_LONG
    if tok.startswith("-") and len(tok) >= 2:
        if len(tok) == 2:
            return tok[1] in _SMB_VALUED_SHORT
        if tok[1] in _SMB_VALUED_SHORT:
            return False
        return tok[-1] in _SMB_VALUED_SHORT and all(c.isalnum() and c not in _SMB_VALUED_SHORT for c in tok[1:-1])
    return False


def _scan_smb_py_pw(text: str, k: int) -> tuple[bool, int, Optional[str]]:
    """Scan one Python argument expression after an smbclient share; cut if any non-empty literal isn't a flag (R36-4, R37-4)."""
    n = len(text)
    depth = 0
    flag_tok: Optional[str] = None
    has_extra = False
    while k < n:
        k = _skip_py_ws_comments(text, k)
        if k >= n:
            break
        ch = text[k]
        if depth == 0 and ch in ",])};":
            break
        if ch in "([{":
            depth += 1
            k += 1
            continue
        if ch in ")]}":
            if depth > 0:
                depth -= 1
            k += 1
            continue
        q_idx = _py_lit_quote_idx(text, k)
        if q_idx is not None:
            vs, ve, after = _scan_quoted_literal(text, q_idx)
            if vs < ve:
                if text[vs] != "-":
                    return True, after, None
                if flag_tok is None:
                    flag_tok = text[vs:ve]
                else:
                    has_extra = True
            k = after if after > k else k + 1
            continue
        if ch in "+.%":
            has_extra = True
            k += 1
            continue
        m = _PY_EXPR_PLAIN_RE.match(text, k)
        has_extra = True
        k = m.end() if m else k + 1
    if flag_tok is not None and has_extra:
        flag_tok = "-_"
    return False, k, flag_tok


def _scan_smb_pos(text: str, raw_from: int) -> Optional[int]:
    """Monotonic O(n) scanner for `smbclient //srv/share [opts...] <password>` in shell and Python list syntax (R33-3..R38-4)."""
    earliest: Optional[int] = None
    n = len(text)
    pos = raw_from
    while pos < n:
        m = _SMB_SHELL_SHARE_RE.search(text, pos)
        if not m:
            break
        share_start = m.start()
        share_end = _scan_shell_word(text, share_start)
        end_pos = max(m.end(), share_end)
        if share_end > share_start and text[share_end - 1] not in ",)]":
            k = _skip_shell_ws(text, share_end)
            if k > share_end and k < n:
                ch = text[k]
                is_py_plus = (
                    ch == "+"
                    and text[share_start] in ("'", '"')
                    and share_end - share_start >= 2
                    and text[share_end - 1] == text[share_start]
                )
                if not is_py_plus:
                    while k < n:
                        redir_end = _skip_shell_redir(text, k)
                        if redir_end is not None:
                            end_pos = max(end_pos, redir_end)
                            k = _skip_shell_ws(text, redir_end)
                            if k == redir_end:
                                break
                            continue
                        ch = text[k]
                        if ch in "|><&;,])}\n":
                            break
                        if ch == "-" or (ch in ("'", '"') and k + 1 < n and text[k + 1] == "-"):
                            tok_end = _scan_shell_word(text, k)
                            end_pos = max(end_pos, tok_end)
                            raw_tok = text[k:tok_end]
                            tok = (
                                raw_tok[1:-1]
                                if len(raw_tok) >= 2 and raw_tok[0] in ("'", '"') and raw_tok[-1] == raw_tok[0]
                                else raw_tok
                            )
                            k_next = _skip_shell_ws(text, tok_end)
                            if tok == "--":
                                if k_next > tok_end:
                                    k = k_next
                                    while k < n:
                                        r_end = _skip_shell_redir(text, k)
                                        if r_end is not None:
                                            end_pos = max(end_pos, r_end)
                                            k = _skip_shell_ws(text, r_end)
                                            if k == r_end:
                                                break
                                            continue
                                        if text[k] not in "|><&;,])}\n":
                                            earliest = k
                                        break
                                break
                            if _smb_flag_takes_arg(tok):
                                if k_next > tok_end:
                                    k = k_next
                                    while k < n:
                                        r_end = _skip_shell_redir(text, k)
                                        if r_end is None:
                                            break
                                        end_pos = max(end_pos, r_end)
                                        k = _skip_shell_ws(text, r_end)
                                    if k < n and text[k] not in "|>&;,])}\n":
                                        arg_end = _scan_shell_word(text, k)
                                        end_pos = max(end_pos, arg_end)
                                        k = _skip_shell_ws(text, arg_end)
                                        if k == arg_end:
                                            break
                                        continue
                                break
                            if k_next == tok_end:
                                break
                            k = k_next
                            continue
                        earliest = k
                        break
                    if earliest is not None:
                        break
        pos = end_pos
    pos = raw_from
    while pos < n:
        m = _SMB_PY_SHARE_RE.search(text, pos)
        if not m:
            break
        q_idx = _py_lit_quote_idx(text, m.start())
        if q_idx is None:
            pos = m.end()
            continue
        _, _, after = _scan_quoted_literal(text, q_idx)
        _, share_open_parens = _py_context_parens(text, m.start())
        k = _advance_py_elem(text, after, extra_close=share_open_parens)
        end_pos = max(m.end(), after, k)
        skip_next = False
        after_eoo = False
        while k < n and text[k] == ",":
            elem_start = _skip_py_ws_comments(text, k + 1)
            if elem_start >= n or text[elem_start] in "])};":
                end_pos = max(end_pos, elem_start)
                break
            if after_eoo:
                if earliest is None or elem_start < earliest:
                    earliest = elem_start
                break
            if skip_next:
                skip_next = False
                k = _advance_py_elem(text, elem_start)
                end_pos = max(end_pos, k)
                continue
            found, end_k, flag_tok = _scan_smb_py_pw(text, elem_start)
            end_pos = max(end_pos, end_k)
            if found:
                if earliest is None or elem_start < earliest:
                    earliest = elem_start
                break
            if flag_tok == "--":
                after_eoo = True
                k = end_k
                continue
            if flag_tok is not None:
                skip_next = _smb_flag_takes_arg(flag_tok)
            k = end_k
        pos = end_pos
    return earliest


def _scan_sep_flag(text: str, raw_from: int, flag_re: re.Pattern, sep: str, disallow_scheme: bool) -> Optional[int]:
    """Monotonic O(n) scanner for separator-gated tool flags across shell and Python list syntax (R33-1..R35-6)."""
    n = len(text)
    pos = raw_from
    while pos < n:
        m = flag_re.search(text, pos)
        if not m:
            return None
        ms, me = m.start(), m.end()
        is_long = text[ms:ms + 2] == "--"
        if ms > 0 and text[ms - 1] in ("'", '"'):
            q = text[ms - 1]
            if ms >= 3 and text[ms - 3:ms] == q * 3:
                q_idx, qlen, close_q = ms - 3, 3, q * 3
            else:
                q_idx, qlen, close_q = ms - 1, 1, q
            tok_start = _py_str_prefix_start(text, q_idx)
            if tok_start is None:
                pos = me
                continue
            in_py_ctx, open_parens = _py_context_parens(text, tok_start)
            if tok_start < q_idx or qlen == 3:
                in_py_ctx = True
            shell_word_ctx = (not in_py_ctx) and tok_start > 0 and text[tok_start - 1] in " \t"
            if text[me:me + qlen] == close_q:
                # Separate quoted flag token: shell `'flag' val`, `"--cert"=val`, `"-E"val`, or Python `"flag", <expr>` / `("-E") + <expr>`.
                k = me + qlen
                ws_start = k
                min_pos = k
                if k < n and text[k] == "=":
                    k += 1
                    val_end = _scan_shell_word(text, k)
                    if _has_sep(text[k:val_end], sep, disallow_scheme):
                        return tok_start
                    pos = max(min_pos, val_end)
                    continue
                if not is_long and k < n and not text[k].isspace() and text[k] not in ");|&":
                    ach = text[k]
                    is_att = True
                    if ach == ",":
                        is_att = (
                            shell_word_ctx
                            and k + 1 < n and not text[k + 1].isspace()
                            and text[k + 1] not in "])};"
                        )
                    elif ach in "]}":
                        is_att = (k + 1 < n and not text[k + 1].isspace() and text[k + 1] not in ",)]};|&")
                    elif ach in "+%":
                        if shell_word_ctx:
                            is_att = (k + 1 < n and not text[k + 1].isspace())
                        elif in_py_ctx:
                            is_att = False
                        else:
                            is_att = (k + 1 < n and not text[k + 1].isspace() and text[k + 1] != "(")
                    if is_att:
                        val_end = _scan_shell_word(text, k)
                        if _has_sep(text[k:val_end], sep, disallow_scheme):
                            return tok_start
                        min_pos = max(min_pos, val_end)
                        if ach not in ",+#%":
                            pos = min_pos
                            continue
                if k < n and text[k] == ",":
                    found, end_k = _scan_py_arg_expr(text, k + 1, sep, disallow_scheme, strict_shell_stop=False)
                    if found:
                        return tok_start
                    pos = max(min_pos, end_k)
                    continue
                if k < n and text[k] == "+":
                    found, end_k = _scan_py_arg_expr(
                        text, k + 1, sep, disallow_scheme, strict_shell_stop=False, open_parens=open_parens
                    )
                    if found:
                        return tok_start
                    pos = max(min_pos, end_k)
                    continue
                if open_parens > 0:
                    k_unw = _skip_py_ws_comments(text, k)
                    rem_parens = open_parens
                    while rem_parens > 0 and k_unw < n and text[k_unw] == ")":
                        rem_parens -= 1
                        k_unw = _skip_py_ws_comments(text, k_unw + 1)
                    if rem_parens < open_parens and k_unw < n:
                        if text[k_unw] == ",":
                            found, end_k = _scan_py_arg_expr(
                                text, k_unw + 1, sep, disallow_scheme, strict_shell_stop=False
                            )
                            if found:
                                return tok_start
                            pos = max(min_pos, end_k)
                            continue
                        if text[k_unw] in "+.%":
                            found, end_k = _scan_py_arg_expr(
                                text, k_unw, sep, disallow_scheme,
                                expect_op=True, strict_shell_stop=False, open_parens=rem_parens,
                            )
                            if found:
                                return tok_start
                            pos = max(min_pos, end_k)
                            continue
                k_ws = _skip_shell_ws(text, k)
                if k_ws < n and text[k_ws] not in ",\n#+" and k_ws > ws_start:
                    val_end = _scan_shell_word(text, k_ws)
                    if _has_sep(text[k_ws:val_end], sep, disallow_scheme):
                        return tok_start
                    q_ws = _py_lit_quote_idx(text, k_ws)
                    if q_ws is not None:
                        qch = text[q_ws]
                        if (val_end - q_ws >= 2 and text[val_end - 1] == qch
                                and text[q_ws:q_ws + 3] != qch * 3
                                and text.find(qch, q_ws + 1, val_end - 1) == -1):
                            lit_after = val_end
                        else:
                            _, _, lit_after = _scan_quoted_literal(text, q_ws)
                        k_after = _skip_py_ws_comments(text, lit_after)
                        rem_parens = open_parens
                        while rem_parens > 0 and k_after < n and text[k_after] == ")":
                            rem_parens -= 1
                            k_after = _skip_py_ws_comments(text, k_after + 1)
                        if k_after < n:
                            c_after = text[k_after]
                            unwrapped = rem_parens < open_parens
                            q_next = None if (c_after in "+.%" or unwrapped) else _py_lit_quote_idx(text, k_after)
                            has_nl_after = "\n" in text[lit_after:k_after]
                            if c_after in "+.%" or (
                                q_next is not None and (
                                    has_nl_after or in_py_ctx or not (
                                        text[q_next:q_next + 3] != text[q_next] * 3
                                        and q_next + 1 < n and text[q_next + 1] == "-"
                                    )
                                )
                            ):
                                found, end_k = _scan_py_arg_expr(
                                    text, k_after, sep, disallow_scheme,
                                    expect_op=True,
                                    strict_shell_stop=(c_after not in "+.%" and not has_nl_after and not in_py_ctx),
                                    open_parens=rem_parens,
                                )
                                if found:
                                    return tok_start
                                pos = max(min_pos, val_end, end_k)
                                continue
                    pos = max(min_pos, val_end)
                    continue
                k_py = _skip_py_ws_comments(text, k_ws)
                if k_py < n and text[k_py] == ",":
                    found, end_k = _scan_py_arg_expr(text, k_py + 1, sep, disallow_scheme, strict_shell_stop=False)
                    if found:
                        return tok_start
                    pos = max(min_pos, end_k)
                    continue
                if k_py < n and text[k_py] == "+":
                    found, end_k = _scan_py_arg_expr(
                        text, k_py + 1, sep, disallow_scheme, strict_shell_stop=False, open_parens=open_parens
                    )
                    if found:
                        return tok_start
                    pos = max(min_pos, end_k)
                    continue
                if k_py < n and _py_lit_quote_idx(text, k_py) is not None:
                    found, end_k = _scan_py_arg_expr(
                        text, k_py, sep, disallow_scheme,
                        strict_shell_stop=(not in_py_ctx and "\n" not in text[ws_start:k_py]),
                        open_parens=open_parens,
                    )
                    if found:
                        return tok_start
                    pos = max(min_pos, end_k)
                    continue
                pos = max(min_pos, k_py)
                continue
            # Inline quoted flag+value: `"-Ecert:S"`, `"--cert=$CERT":S`, `"--cert={}".format(...)`, `'-Ecert\n:S'`.
            if is_long:
                if me >= n or text[me] != "=":
                    pos = me
                    continue
                vs = me + 1
            else:
                vs = me + 1 if (me < n and text[me] == "=") else me
            _, ve, after = _scan_quoted_literal(text, q_idx, allow_nl=(qlen == 1))
            if _has_sep(text[vs:ve], sep, disallow_scheme):
                return tok_start
            sw_end = after
            is_py_method = False
            is_shell_att = False
            if after < n and not text[after].isspace() and text[after] not in ");|&":
                ach = text[after]
                is_shell_att = True
                if ach == ",":
                    if shell_word_ctx:
                        is_shell_att = (
                            after + 1 < n and not text[after + 1].isspace()
                            and text[after + 1] not in "])};"
                        )
                    else:
                        is_shell_att = (
                            sep == "," and not in_py_ctx
                            and after + 1 < n and not text[after + 1].isspace()
                            and text[after + 1] not in "])};'\""
                        )
                elif ach in "]}":
                    is_shell_att = (
                        after + 1 < n and not text[after + 1].isspace() and text[after + 1] not in ",)]};|&"
                    )
                elif ach in "+%":
                    if shell_word_ctx:
                        is_shell_att = (sep == ach) or (after + 1 < n and not text[after + 1].isspace())
                    elif in_py_ctx:
                        is_shell_att = False
                    else:
                        is_shell_att = (
                            sep == ach
                            or (after + 1 < n and not text[after + 1].isspace() and text[after + 1] not in "([{")
                        )
                if is_shell_att:
                    sw_end = _scan_shell_word(text, after)
                    is_py_method = (ach == "." and _PY_METHOD_CALL_RE.match(text, after) is not None)
                    if not is_py_method:
                        if _has_sep(text[after:sw_end], sep, disallow_scheme):
                            return tok_start
            k_next = _skip_py_ws_comments(text, after)
            rem_parens = open_parens
            k_cont = k_next
            while rem_parens > 0 and k_cont < n and text[k_cont] == ")":
                rem_parens -= 1
                k_cont = _skip_py_ws_comments(text, k_cont + 1)
            unwrapped = rem_parens < open_parens
            if k_cont < n and (text[k_cont] in "+.%" or (not unwrapped and _py_lit_quote_idx(text, k_cont) is not None)):
                has_nl_next = "\n" in text[after:k_cont]
                is_py_op_cont = text[k_cont] in "+.%" and (
                    unwrapped or k_cont > after or not is_shell_att or is_py_method
                    or (k_cont + 1 < n and _py_lit_quote_idx(text, k_cont + 1) is not None)
                )
                found, end_k = _scan_py_arg_expr(
                    text, k_cont, sep, disallow_scheme,
                    expect_op=True,
                    strict_shell_stop=(not has_nl_next and not is_py_op_cont and not in_py_ctx),
                    open_parens=rem_parens,
                )
                if found:
                    return tok_start
                pos = max(me, after, sw_end, end_k)
                continue
            pos = max(me, after, sw_end)
            continue
        # Unquoted shell flag.
        k = me
        if is_long:
            if k < n and text[k] == "=":
                k += 1
            else:
                k_ws = _skip_shell_ws(text, k)
                if k_ws > k:
                    k = k_ws
                else:
                    pos = me
                    continue
        else:
            if k < n and text[k] == "=":
                k += 1
            else:
                k = _skip_shell_ws(text, k)
        val_end = _scan_shell_word(text, k)
        if _has_sep(text[k:val_end], sep, disallow_scheme):
            return ms
        pos = max(me, val_end)
    return None


def _cut_views(text: str, path: bool) -> tuple[str, str, Optional[str]]:
    """Build C-accelerated continuation-stripped, quote-squashed, and space-preserving views (R32-3..R36-7)."""
    if not path and ("\\\n" in text or "\\\r\n" in text):
        t = _CONT_RE.sub(r"\1", text)
        if t == text:
            t = text
    else:
        t = text
    t_sq = _QSPACE_RE.sub(r"\1", t)
    sq = _PY_PFX_Q_RE.sub(r"\1 ", t_sq).translate(_STRIP_Q_TRANS)
    if t_sq == t:
        return t, sq, None
    sp = _PY_PFX_Q_RE.sub(r"\1 ", t).translate(_STRIP_Q_TRANS)
    return t, sq, sp


def _build_cont_map(text: str) -> list[int]:
    """Exact index map from continuation-stripped text back to raw `text` (R35-6, R36-7)."""
    m1: list[int] = []
    prev = 0
    for cm in _CONT_RE.finditer(text):
        m1.extend(range(prev, cm.end(1)))
        prev = cm.end()
    m1.extend(range(prev, len(text)))
    return m1


def _build_cut_map(text: str, path: bool, squash_qspace: bool, *, to_cont: bool = False) -> list[int]:
    """Exact index map from a `_cut_views` string back to raw `text` (or `t` when `to_cont=True`), built lazily."""
    n = len(text)
    if not path and ("\\\n" in text or "\\\r\n" in text):
        t_parts: list[str] = []
        m1: Optional[list[int]] = None if to_cont else []
        prev = 0
        for cm in _CONT_RE.finditer(text):
            keep_end = cm.end(1)
            t_parts.append(text[prev:keep_end])
            if m1 is not None:
                m1.extend(range(prev, keep_end))
            prev = cm.end()
        t_parts.append(text[prev:])
        if m1 is not None:
            m1.extend(range(prev, n))
        t = "".join(t_parts)
    else:
        t, m1 = text, None
    if squash_qspace:
        t2_parts: list[str] = []
        m2: Optional[list[int]] = []
        prev = 0
        for qm in _QSPACE_RE.finditer(t):
            keep_end = qm.start() + 1
            t2_parts.append(t[prev:keep_end])
            m2.extend(range(prev, keep_end))
            prev = qm.end()
        t2_parts.append(t[prev:])
        m2.extend(range(prev, len(t)))
        t2 = "".join(t2_parts)
    else:
        t2, m2 = t, None
    pfx_ends = {pm.end() for pm in _PY_PFX_Q_RE.finditer(t2)}
    out: list[int] = []
    for idx, ch in enumerate(t2):
        raw = idx if m2 is None else m2[idx]
        if m1 is not None:
            raw = m1[raw]
        if idx in pfx_ends:
            out.append(raw)
        if ch not in _CUT_SQUASHED:
            out.append(raw)
    return out


def _has_stdin_feed(text: str, last_raw_pos: int, py_stdin: bool) -> tuple[bool, bool]:
    """Return (triggered, cut_to_zero) for a stdin-reading tool whose last invocation starts at `last_raw_pos` (R35-2..R36-5)."""
    before = text[:last_raw_pos]
    if "|" in before or (">" in before and "<" in text) or py_stdin:
        return True, True
    if "<<" in text or "<(" in text:
        return True, False
    return False, False


def _tool_flag_cut(
    text: str,
    squashed: str,
    map_idx,
    *,
    scan_text: Optional[str] = None,
    map_to_scan=None,
    map_scan_to_raw=None,
    scanned_sep: Optional[dict] = None,
    scanned_smb: Optional[list] = None,
    py_stdin_cache: Optional[list[Optional[bool]]] = None,
) -> Optional[int]:
    """Earliest raw index of a short password flag on a known tool (`sshpass -p`, `unzip -P`, `openssl -k`, …)."""
    seen_tools = {m.group() for m in _CUT_TOOL_ANY_RE.finditer(squashed)}
    if not seen_tools:
        return None
    seen_str = " ".join(seen_tools)
    if py_stdin_cache is None:
        py_stdin_cache = [None]

    def _py_stdin() -> bool:
        val = py_stdin_cache[0]
        if val is None:
            val = bool(_PY_STDIN_FEED_RE.search(text) or _has_py_open_write(text, len(text), popen_only=True))
            py_stdin_cache[0] = val
        return val

    stext = text if scan_text is None else scan_text
    m2s = map_idx if map_to_scan is None else map_to_scan
    s2r = (lambda i: i) if map_scan_to_raw is None else map_scan_to_raw
    earliest: Optional[int] = None
    for tool_re, sub_re, flag_re, use_raw in _CUT_TOOL_PASS_FLAGS:
        if not tool_re.search(seen_str):
            continue
        m = tool_re.search(squashed)
        if not m:
            continue
        scan_from = m.end()
        if sub_re is not None:
            sm = sub_re.search(squashed, scan_from)
            if not sm:
                continue
            scan_from = sm.end()
        if flag_re is None:
            last_m = m
            for cand_m in tool_re.finditer(squashed, m.end()):
                last_m = cand_m
            raw_pos = map_idx(m.start())
            last_raw_pos = map_idx(last_m.start())
            triggered, cut0 = _has_stdin_feed(text, last_raw_pos, _py_stdin())
            if triggered:
                hit = 0 if cut0 else raw_pos
                if earliest is None or hit < earliest:
                    earliest = hit
            continue
        if use_raw:
            raw_from = map_idx(scan_from)
            fm = flag_re.search(text, raw_from)
            if fm:
                hit = fm.start(fm.lastindex) if fm.lastindex else fm.start()
                if earliest is None or hit < earliest:
                    earliest = hit
        else:
            fm = flag_re.search(squashed, scan_from)
            if fm:
                pos = fm.start(fm.lastindex) if fm.lastindex else fm.start()
                hit = map_idx(pos)
                if earliest is None or hit < earliest:
                    earliest = hit
    if seen_tools & _CRED_FILE_TOOLS:
        has_py_write: Optional[bool] = None

        def _py_file_write() -> bool:
            nonlocal has_py_write
            if has_py_write is None:
                has_py_write = _has_py_file_write(text, len(text))
            return has_py_write

        if ">" in text or "|" in text or "<<" in text or _py_stdin() or _py_file_write():
            for tool_re, flag_re in _CUT_CRED_FILE_FLAGS:
                if not tool_re.search(seen_str):
                    continue
                m = tool_re.search(squashed)
                if not m:
                    continue
                last_m = m
                for cand_m in tool_re.finditer(squashed, m.end()):
                    last_m = cand_m
                last_raw_pos = map_idx(last_m.start())
                before = text[:last_raw_pos]
                if (">" in before or "|" in before or "<<" in before
                        or (_py_stdin() and _PY_STDIN_FEED_RE.search(text, 0, last_raw_pos))
                        or (_py_file_write() and _has_py_file_write(text, last_raw_pos))):
                    if flag_re.search(squashed, m.end()):
                        return 0
    if "redis-cli" in seen_tools or "valkey-cli" in seen_tools:
        am = _CUT_REDIS_AUTH_RE.search(squashed)
        if am:
            raw_auth = map_idx(am.start())
            cli_rx = re.compile(r"(?<![A-Za-z0-9_.-])(?:redis|valkey)-cli\b")
            first_cli, last_cli = None, None
            for cm in cli_rx.finditer(squashed):
                if first_cli is None:
                    first_cli = cm
                last_cli = cm
            raw_cli = map_idx(first_cli.start()) if first_cli else len(text)
            last_raw_cli = map_idx(last_cli.start()) if last_cli else len(text)
            triggered, cut0 = _has_stdin_feed(text, last_raw_cli, _py_stdin())
            if triggered:
                hit = 0 if cut0 else min(raw_auth, raw_cli)
                if earliest is None or hit < earliest:
                    earliest = hit
    if "smbclient" in seen_tools:
        m = re.search(r"(?<![A-Za-z0-9_.-])smbclient\b", squashed)
        if m:
            prev_smb = scanned_smb[0] if scanned_smb is not None else None
            if not (prev_smb is not None and m.end() >= prev_smb and stext[:prev_smb] == squashed[:prev_smb]):
                s_from = m2s(m.end())
                if prev_smb is None or s_from < prev_smb:
                    if scanned_smb is not None:
                        scanned_smb[0] = s_from
                    hit = _scan_smb_pos(stext, s_from)
                    if hit is not None:
                        raw_hit = s2r(hit)
                        if earliest is None or raw_hit < earliest:
                            earliest = raw_hit
    for idx, (tool_re, flag_re, sep, disallow_scheme) in enumerate(_CUT_SEP_FLAG_SPECS):
        if sep not in stext or not tool_re.search(seen_str):
            continue
        m = tool_re.search(squashed)
        if not m:
            continue
        if scanned_sep is not None:
            prev_from = scanned_sep.get(idx)
            if prev_from is not None and m.end() >= prev_from and stext[:prev_from] == squashed[:prev_from]:
                continue
        s_from = m2s(m.end())
        if stext.find(sep, s_from) == -1:
            continue
        if scanned_sep is not None:
            prev_from = scanned_sep.get(idx)
            if prev_from is not None and prev_from <= s_from:
                continue
            scanned_sep[idx] = s_from
        hit = _scan_sep_flag(stext, s_from, flag_re, sep, disallow_scheme)
        if hit is not None:
            raw_hit = s2r(hit)
            if earliest is None or raw_hit < earliest:
                earliest = raw_hit
    return earliest


def _url_cut(text: str, complete: bool) -> Optional[int]:
    """Start of the first URL whose authority holds credentials (`user:pass@`, `user@`, or a colon that is not a
    port), or None. A port running into the end of a cut-off text counts as credentials."""
    n = len(text)
    for m in _CUT_SCHEME_RE.finditer(text):
        k = m.end()
        if k < n and text[k] == "[":
            close = text.find("]", k, k + 64)
            k = close + 1 if close != -1 else n
        colon = None
        while k < n and text[k] not in "/?#" and not text[k].isspace():
            if text[k] == "@":
                return m.start()
            if text[k] == ":":
                colon = k
            k += 1
        if colon is not None:
            port = text[colon + 1:k]
            if not (port.isdigit() and len(port) <= 5) or (k == n and not complete):
                return m.start()
    return None


def _secret_cut(text: str, *, complete: bool = True, path: bool = False) -> int:
    """How much of ``text`` the card may show: up to the word (for a path, the segment) holding the first secret
    name, URL or `user:pass` credentials, curl user flag, tool password flag, PEM block, known token prefix or long
    token-shaped word (upper case, lower case and digits, so hashes, UUIDs and numbered folders do not count). When
    a name comes first with a `|` or `>` anywhere before it, its value can come before it (`echo <value> | ...`),
    so there the cut moves to the start of the text. Quotes and backslashes are dropped before names are matched,
    so `"PASS""WORD"=` counts. In a path a name counts only with a `=` or `:` after it in its segment, so file names
    such as `credentials.json` stay visible. Linear in ``len(text)``."""
    n = len(text)
    if "'" in text or '"' in text or "\\" in text or "`" in text:
        cont_text, squashed, spaced = _cut_views(text, path)
        has_cont = cont_text is not text
        sq_cache: list[Optional[list[int]]] = [None]
        sp_cache: list[Optional[list[int]]] = [None]
        sq_t_cache: list[Optional[list[int]]] = [None]
        sp_t_cache: list[Optional[list[int]]] = [None]
        cont_cache: list[Optional[list[int]]] = [None]

        def _map_sq(idx: int) -> int:
            km = sq_cache[0]
            if km is None:
                km = _build_cut_map(text, path, True)
                sq_cache[0] = km
            return km[idx] if idx < len(km) else n

        def _map_sp(idx: int) -> int:
            km = sp_cache[0]
            if km is None:
                km = _build_cut_map(text, path, False)
                sp_cache[0] = km
            return km[idx] if idx < len(km) else n

        def _map_sq_t(idx: int) -> int:
            if not has_cont:
                return _map_sq(idx)
            km = sq_t_cache[0]
            if km is None:
                km = _build_cut_map(text, path, True, to_cont=True)
                sq_t_cache[0] = km
            return km[idx] if idx < len(km) else len(cont_text)

        def _map_sp_t(idx: int) -> int:
            if not has_cont:
                return _map_sp(idx)
            km = sp_t_cache[0]
            if km is None:
                km = _build_cut_map(text, path, False, to_cont=True)
                sp_t_cache[0] = km
            return km[idx] if idx < len(km) else len(cont_text)

        def _map_t_raw(idx: int) -> int:
            if not has_cont:
                return idx
            km = cont_cache[0]
            if km is None:
                km = _build_cont_map(text)
                cont_cache[0] = km
            return km[idx] if idx < len(km) else n
    else:
        cont_text, squashed, spaced = text, text, None

        def _map_sq(idx: int) -> int:
            return idx

        _map_sp = _map_sq_t = _map_sp_t = _map_t_raw = _map_sq
    name_at = None
    for view, vmap in ((squashed, _map_sq), (spaced, _map_sp)) if spaced is not None else ((squashed, _map_sq),):
        low_view = view.lower()
        if not any(h in low_view for h in _CUT_NAME_HINTS):
            continue
        for m in _CUT_NAME_RE.finditer(view):
            if path:
                seg_end = view.find("/", m.start())
                seg = view[m.start():seg_end if seg_end != -1 else len(view)]
                if "=" not in seg and ":" not in seg:
                    continue
            cand = vmap(m.start())
            if name_at is None or cand < name_at:
                name_at = cand
            break
    hits = [] if name_at is None else [name_at]
    if ":" in squashed:
        if "@" in squashed:
            m = _CUT_USERINFO_RE.search(squashed)
            if m:
                hits.append(_map_sq(m.start()))
        m = _CUT_USER_FLAG_RE.search(squashed)
        if m:
            hits.append(_map_sq(m.start()))
    tool_hit: Optional[int] = None
    if not path:
        scanned_sep: dict = {}
        scanned_smb: list[Optional[int]] = [None]
        py_stdin_cache: list[Optional[bool]] = [None]
        tool_hit = _tool_flag_cut(
            text, squashed, _map_sq,
            scan_text=cont_text, map_to_scan=_map_sq_t, map_scan_to_raw=_map_t_raw,
            scanned_sep=scanned_sep, scanned_smb=scanned_smb, py_stdin_cache=py_stdin_cache,
        )
        if spaced is not None:
            sh = _tool_flag_cut(
                text, spaced, _map_sp,
                scan_text=cont_text, map_to_scan=_map_sp_t, map_scan_to_raw=_map_t_raw,
                scanned_sep=scanned_sep, scanned_smb=scanned_smb, py_stdin_cache=py_stdin_cache,
            )
            if sh is not None and (tool_hit is None or sh < tool_hit):
                tool_hit = sh
        if tool_hit is not None:
            hits.append(tool_hit)
    url = _url_cut(text, complete)
    if url is not None:
        hits.append(url)
    m = _CUT_PREFIX_RE.search(text)
    if m:
        hits.append(m.start())
    for m in _CUT_TOKEN_RE.finditer(text):
        word = m.group()
        if (any(c.isdigit() for c in word) and any(c.isupper() for c in word)
                and any(c.islower() for c in word)):
            hits.append(m.start())
            break
    if not hits:
        return len(text)
    first = min(hits)
    start = first
    while start > 0 and not text[start - 1].isspace() and not (path and text[start - 1] == "/"):
        start -= 1
    if not path and (name_at is not None or tool_hit is not None):
        for cut_idx in (name_at, tool_hit):
            if cut_idx is None:
                continue
            before_cut = text[:cut_idx]
            if "|" in before_cut or ">" in before_cut or "<<" in before_cut or "<(" in before_cut:
                return 0
            m_py = _PY_STDIN_FEED_RE.search(text, 0, cut_idx)
            if m_py and (text[m_py.start()] != "." or ")" in text[m_py.end():cut_idx]):
                return 0
            if _has_py_file_write(text, cut_idx, skip_single_write_before=cut_idx):
                return 0
        if _PY_STDIN_KWARG_RE.search(text) or _has_py_open_write(text, len(text), popen_only=True):
            return 0
    return start


def _scrub_text(text: str) -> str:
    """Strip lone surrogates and ANSI/control sequences, scrub the secret values it recognises, and collapse
    whitespace to a single line. Reads at most `_SCRUB_WINDOW` characters. It does not catch every way a value can
    follow its name: call it through `_scrub_and_trim` or `_scrub_and_trim_path`, which first cut the text before
    the first secret (`_secret_cut`)."""
    raw = text or ""
    windowed = len(raw) > _SCRUB_WINDOW
    clean = raw[:_SCRUB_WINDOW].encode("utf-8", errors="replace").decode("utf-8")
    clean = _ANSI_RE.sub("", clean)
    clean = _scrub_shell_tokens(clean)
    clean = _AUTH_HDR_RE.sub(_redact_auth_hdr, clean)
    clean = _scrub_url_creds(clean, stop_quotes=True)
    clean = _scrub_curl_user(clean)
    clean = _CFG_SET_RE.sub(lambda m: _redact_keyed(m, 2, 4), clean)
    clean = _scrub_flags(clean)
    clean = _scrub_quoted_kv(clean)
    clean = _scrub_plain_kv(clean)
    for pattern, repl in _RAW_TOKEN_PATTERNS:
        clean = pattern.sub(repl, clean)
    if windowed and not clean.endswith("…"):
        clean += "…"
    return " ".join(_CTRL_RE.sub(" ", clean).split())


def _scrub_and_trim(text: str, limit: int = _SUBJECT_MAX) -> str:
    """The command or code as the card shows it: cut before the first secret, scrubbed, trimmed from the right."""
    raw = text or ""
    window = raw[:_SCRUB_WINDOW]
    prepped = _prep_for_cut(window)
    cut = _secret_cut(prepped, complete=len(raw) <= _SCRUB_WINDOW)
    clean = _scrub_text(prepped[:cut])
    if cut < len(prepped) or len(raw) > _SCRUB_WINDOW:
        clean = f"{clean.rstrip('…').rstrip()} …".lstrip()
    if len(clean) > limit:
        return clean[:max(1, limit - 1)].rstrip() + "…"
    return clean


def _scrub_and_trim_path(text: str, limit: int = _SUBJECT_MAX) -> str:
    """Sanitize, scrub secret values, and keep the tail of long paths so the target filename stays visible.
    A path longer than the scrub window is no real file path and is not shown."""
    raw = text or ""
    if len(raw) > _SCRUB_WINDOW:
        return "…"
    prepped = _prep_for_cut(raw)
    cut = _secret_cut(prepped, path=True)
    clean = _scrub_text(prepped[:cut])
    if cut < len(prepped):
        clean = f"{clean.rstrip('…')}…"
    if len(clean) <= limit:
        return clean
    tail_len = max(1, limit - 1)
    return "…" + clean[-tail_len:]


def _guard_excerpt(tool_name: str, given: dict) -> str:
    """Human-readable, secret-scrubbed excerpt of what the intercepted tool call is running or editing."""
    if tool_name == "terminal":
        cmd = _scrub_and_trim(str(given.get("command") or ""), _SUBJECT_MAX)
        if not cmd:
            return ""
        wd = _scrub_and_trim_path(str(given.get("workdir") or ""), _WORKDIR_MAX)
        return f"Command: {cmd} (in {wd})" if wd else f"Command: {cmd}"
    if tool_name in ("write_file", "patch"):
        target = _scrub_and_trim_path(str(given.get("path") or ""), _SUBJECT_MAX)
        return f"Path: {target}" if target else ""
    if tool_name == "execute_code":
        code = _scrub_and_trim(str(given.get("code") or ""), _SUBJECT_MAX)
        return f"Code: {code}" if code else ""
    return ""


def _file_touch(raw: str, path: Path, home: Optional[Path]) -> Optional[str]:
    """What a write_file or patch on ``path`` (``raw`` as the call wrote it) would change, or None."""
    if _is_plugin_code(path, home):
        return f"edits Forgebrücke's own code ({_scrub_and_trim_path(raw, 80)})"
    if _is_plugin_data(path, home):
        return f"edits Forgebrücke's own data ({_scrub_and_trim_path(raw, 80)})"
    names = set(_SETTINGS_FILES)
    if home is not None and path.is_absolute():
        if _spellings(path) & set().union(*(_spellings(home / n) for n in names)):
            return f"edits {_scrub_and_trim_path(str(path), 80)}"
        return None
    return f"edits {_scrub_and_trim_path(raw, 80)}" if path.name in names else None


def make_settings_guard(run_context: Callable[[], RunContext], enabled_here: Callable[[], bool],
                        home: Callable[[], Optional[Path]], session_cwd: Optional[Callable[[], str]] = None):
    """Hermes skips a hook that raises, so nothing here may raise: a check that fails asks, and a run
    context that cannot be read counts as nobody there. ``session_cwd`` is ``ctx.session_cwd``."""
    folders = SessionFolders(session_cwd)

    def forgebruecke_settings_guard(tool_name: str = "", args: Any = None, session_id: str = "", task_id: str = "",
                                    **_: Any):
        if tool_name not in GUARDED_TOOLS:
            return None
        try:
            here = home()
        except Exception:
            here = None  # any profile's settings count
        key = str(task_id or session_id or "")
        try:
            what = settings_touch(tool_name, args, here, cwds=folders.where(key) if key else None)
        except Exception:
            what = "could not be checked by Forgebrücke's settings guard"
        try:
            folders.follow(key, tool_name, args, here)
        except Exception:
            folders.forget(key)
        if not what:
            return None
        try:
            if not enabled_here():  # after the text check: enabled_here parses the profile's YAML
                return None
        except Exception:
            pass  # the guard stays on
        try:
            reason = run_context().unattended_reason()
        except Exception:
            reason = RunContext(unknown=True).unattended_reason()
        if reason:
            return _block(_refusal("guardrail", f"This call {what}, which can change Forgebrücke's own rules, and "
                                                f"{reason}, so no one can approve it.", "writes"))
        given = args if isinstance(args, dict) else {}
        subject = str(given.get("path") or given.get("command") or given.get("code") or "")
        digest = hashlib.sha256(subject.encode("utf-8", errors="surrogatepass")).hexdigest()[:12]
        try:
            excerpt = _guard_excerpt(tool_name, given)
        except Exception:
            excerpt = ""
        lines = [f"This call {what}."]
        if excerpt:
            lines.append(excerpt)
        lines.append("This can change Forgebrücke's own guardrails. Approve only if you asked for it.")
        return {"action": "approve", "rule_key": f"{RULE_NS}settings:{tool_name}:{digest}",
                "message": "\n".join(lines)}

    return forgebruecke_settings_guard


def make_review_lockdown(review_worker: Callable[[], bool] = _review_worker):
    """A review worker answers its verdict and calls no tool. Hermes adds the profile's plugin toolsets to the
    worker's ``-t no_mcp`` selection, so this hook refuses every call such a session makes. Nothing here may
    raise: Hermes skips a hook that does."""
    def forgebruecke_review_lockdown(tool_name: str = "", **_: Any):
        try:
            worker = review_worker()
        except Exception:
            worker = False
        if not worker:
            return None
        return _block(_refusal("guardrail", f"A Forgebrücke review worker calls no tool, so {tool_name or 'this call'} "
                                            "was refused. Answer with the verdict JSON only."))

    return forgebruecke_review_lockdown
