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

The settings guard's hook is here too; guard.py decides which calls it asks about.
"""
from __future__ import annotations

import hashlib
import importlib
import json
import os
import threading
import time
from pathlib import Path
from typing import Any, Callable, Optional

from . import guard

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


def make_settings_guard(run_context: Callable[[], RunContext], enabled_here: Callable[[], bool],
                        home: Callable[[], Optional[Path]], session_cwd: Optional[Callable[[], str]] = None):
    """Hermes skips a hook that raises, so nothing here may raise: a check that fails asks, and a run
    context that cannot be read counts as nobody there. ``session_cwd`` is ``ctx.session_cwd``."""
    folders = guard.SessionFolders(session_cwd)

    def forgebruecke_settings_guard(tool_name: str = "", args: Any = None, session_id: str = "", task_id: str = "",
                                    **_: Any):
        if tool_name not in guard.GUARDED_TOOLS:
            return None
        try:
            here = home()
        except Exception:
            here = None  # any profile's settings count
        key = str(task_id or session_id or "")
        try:
            what = guard.settings_touch(tool_name, args, here, cwds=folders.where(key) if key else None)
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
            return _block(_refusal("guardrail", f"This call {what}. That can change Forgebrücke's own rules, and "
                                                f"{reason}, so no one can approve it.", "writes"))
        given = args if isinstance(args, dict) else {}
        subject = "\n".join(str(given[k]) for k in ("path", "patch", "command", "code") if given.get(k))
        digest = hashlib.sha256(subject.encode("utf-8", errors="surrogatepass")).hexdigest()[:12]
        return {"action": "approve", "rule_key": f"{RULE_NS}settings:{tool_name}:{digest}",
                "message": f"This call {what}.\nThis can change Forgebrücke's own guardrails. Approve only if you "
                           "asked for it."}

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
