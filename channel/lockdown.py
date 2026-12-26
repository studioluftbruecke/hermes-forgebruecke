"""The mention turn's allowlist, checked at every tool call.

A mention turn starts on a Forgejo commenter's text. Hermes offers it more than ``platform_toolsets.forgebruecke``
names (the toolsets of other plugins, and MCP servers connected later), so this hook refuses every other tool. The
list is read at each call: a change after the channel connected counts at once.
"""
from __future__ import annotations

import importlib
from typing import Any, Callable


def _mod(name: str):
    return importlib.import_module(f".{name}", (__package__ or "").rpartition(".")[0])


def make_mention_lockdown(run_context: Callable[[], Any]):
    """``run_context`` answers the running turn (approval.py). Nothing here may raise: Hermes skips a hook that
    does. A mention turn whose list cannot be read runs no tool."""
    def forgebruecke_mention_lockdown(tool_name: str = "", **_: Any):
        profile = _mod("profile")
        try:
            if run_context().platform != profile.PLATFORM:
                return None
        except Exception:
            return None
        try:
            if tool_name in profile.mention_tools(profile.read_config(profile.current_home())):
                return None
        except Exception:
            pass
        return {"action": "block", "message": (
            f"refused (guardrail): this turn answers a Forgejo mention, and {tool_name or 'this tool'} is not in "
            f"platform_toolsets.{profile.PLATFORM}, the tools a mention may use. Answer without it.")}

    return forgebruecke_mention_lockdown
