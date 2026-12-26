"""Which Hermes profile this turn or adapter belongs to, and whether Forgebrücke is on there.

Hermes keeps some registries process-wide: an `@forgejo:` provider or a `pre_tool_call` hook registered
by one profile's load is seen by every profile the gateway serves. So the plugin asks, at call time,
whether it is enabled in the profile whose turn is running, and stays silent where it is not.
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Optional

PLUGIN = "forgebruecke"
PLATFORM = "forgebruecke"


def current_home() -> Optional[Path]:
    """The Hermes home of the running turn (the multiplexer binds it per profile), else None."""
    try:
        from hermes_constants import get_hermes_home
        return Path(get_hermes_home())
    except Exception:
        return None


def read_config(home: Path) -> dict:
    """The profile's config.yaml, read fresh each time (a few KB). Raises when it cannot be read.

    No cache on purpose: in the gateway a cache keyed on the file's mtime returned the state from
    before a `hermes config set` (measured), so a switch the user flipped was not seen."""
    path = Path(home) / "config.yaml"
    try:
        from hermes_cli.config import read_config_doc  # Hermes' own reader of a profile's config file
    except ImportError:  # outside Hermes (the plugin's own tests without it)
        import yaml

        def read_config_doc(p):
            return yaml.safe_load(Path(p).read_text(encoding="utf-8"))
    data = read_config_doc(path) or {}
    return data if isinstance(data, dict) else {}


def enabled_in(config: dict, name: str = PLUGIN) -> bool:
    plugins = config.get("plugins") if isinstance(config, dict) else None
    if not isinstance(plugins, dict):
        return False
    enabled = plugins.get("enabled") or []
    disabled = plugins.get("disabled") or []
    return name in enabled and name not in disabled


def enabled_here() -> bool:
    """True when the running profile enables the plugin, or when that cannot be told (CLI tests)."""
    home = current_home()
    if home is None:
        return True
    try:
        return enabled_in(read_config(home))
    except FileNotFoundError:
        return True
    except Exception:
        return True


def settings_of(config: dict) -> dict:
    entry = (((config.get("plugins") or {}).get("entries") or {}).get(PLUGIN) or {})
    return entry.get("settings") or {}


def setting_getter(config: dict):
    values = settings_of(config)

    def get(key: str, default: Any = None) -> Any:
        return values.get(key, default)

    return get


# Tools and Hermes toolsets that run commands, write files, start other agents or jobs, write the memory every later
# session reads, or read the owner's past sessions. A mention turn starts on a Forgejo commenter's text, so none of
# them may be in its toolset. Every `hermes-<platform>` bundle carries the shell; `hermes-webhook` is the one
# read-only bundle. `mcp` and `mcp-*` names are blocked too: they do not tell us whether the server offers shell or
# files.
HOST_TOOLS = frozenset({"terminal", "process_manage", "execute_code", "write_file", "patch", "delegate_task",
                        "cronjob_manage", "skill_manage", "browser_exec", "browser_cdp", "computer_use", "memory",
                        "session_search"})
HOST_TOOLSETS = frozenset({"terminal", "file", "code_execution", "debugging", "coding", "delegation", "cronjob",
                           "skills", "browser", "computer_use", "kanban", "memory", "session_search"})
EVERYTHING = frozenset({"all", "*", "hermes"})  # Hermes' names for every tool it has
# Hermes' own steps to a tool it lists late. The tool behind `tool_call` meets the hooks under its own name.
TOOL_SEARCH = frozenset({"tool_search", "tool_describe", "tool_call"})


def _hermes_tools(name: str) -> frozenset:
    """The tools Hermes' own resolver gives for a toolset name; empty outside Hermes and for an unknown name."""
    try:
        try:
            from tools.toolsets import resolve_toolset
        except ImportError:  # Hermes before 1.0
            from toolsets import resolve_toolset
    except ImportError:
        return frozenset()
    return frozenset(resolve_toolset(name))


def _names_host(name: str) -> bool:
    low = str(name).strip().lower()
    return (low in HOST_TOOLS or low in HOST_TOOLSETS or low == "mcp" or low.startswith("mcp-")
            or (low.startswith("hermes-") and low != "hermes-webhook"))


def reaches_host(name: str) -> bool:
    """By its name, or by the tools Hermes' own resolver finds behind it."""
    name = str(name).strip()
    return _names_host(name) or name.lower() in EVERYTHING or bool(_hermes_tools(name) & HOST_TOOLS)


def channel_toolsets(config: dict) -> Optional[list]:
    value = (config.get("platform_toolsets") or {}).get(PLATFORM)
    return list(value) if isinstance(value, (list, tuple)) else None


def _mention_names(config: dict) -> list:
    return [str(t) for t in channel_toolsets(config) or [] if str(t) != "no_mcp" and not reaches_host(t)]


def mention_toolsets(config: dict) -> list:
    """What a mention turn asks Hermes for. Hermes adds every enabled MCP server to a list that names none, so such
    a list gets Hermes' word for "no MCP server"."""
    names, servers = _mention_names(config), config.get("mcp_servers")
    named = isinstance(servers, dict) and any(t in servers for t in names)
    return names if named else [*names, "no_mcp"]


def mention_tools(config: dict) -> frozenset:
    """Every tool a mention turn may call. Hermes also offers the turn the toolsets of other plugins, whatever the
    list says, so ``channel/lockdown.py`` refuses each call outside this set."""
    return TOOL_SEARCH.union(*(_hermes_tools(t) for t in _mention_names(config)))


# What a `hermes -p <other profile>` command gets of this process's environment. Hermes loaded this profile's .env into
# it, and an environment value wins over the other profile's own: its tokens would answer for the other profile. The
# second line is what Python and Hermes need on Windows; HERMES_MANAGED makes Hermes refuse writes.
ENV_ALLOW = ("PATH", "HOME", "LANG", "LC_ALL", "LC_CTYPE", "TZ", "HERMES_HOME", "HERMES_MANAGED", "USER", "LOGNAME",
             "SYSTEMROOT", "COMSPEC", "PATHEXT", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "TEMP")


def other_profile_env(source: Optional[dict] = None) -> dict:
    """The whole environment for every command about another profile."""
    src = os.environ if source is None else source
    env = {k: src[k] for k in ENV_ALLOW if src.get(k)}
    env.setdefault("PATH", os.defpath if os.name == "nt" else "/usr/local/bin:/usr/bin:/bin")
    if src.get("TMPDIR"):
        env["TMPDIR"] = src["TMPDIR"]
    return env


def _off(value: Any) -> bool:
    return value is False or str(value).strip().lower() in ("false", "no", "off", "0")


def carried_memory(config: dict, home: Optional[Path]) -> list:
    """What Hermes would put of this profile's memory into a turn's prompt. No Hermes up to 1.1 can run one
    platform's turns without it, so this names the files with content and an external memory service."""
    section = config.get("memory")
    section = section if isinstance(section, dict) else {}
    found = []
    for key, name in (("memory_enabled", "MEMORY.md"), ("user_profile_enabled", "USER.md")):
        if home is None or _off(section.get(key)):
            continue
        try:
            if (Path(home) / "memories" / name).read_text(encoding="utf-8", errors="replace").strip():
                found.append(name)
        except FileNotFoundError:
            pass
        except OSError:
            found.append(name)
    provider = str(section.get("provider") or "").strip()
    if provider.lower() not in ("", "default", "builtin", "built-in", "none"):
        found.append(provider)
    return found


def _memory_hold(found: list, hermes: str) -> str:
    keys = ["memory_enabled false", "user_profile_enabled false"]
    if found[-1] not in ("MEMORY.md", "USER.md"):
        keys.append("provider none")
    commands = [f"`{hermes} config set memory.{key}`" for key in keys]
    return (f"a mention turn would take this profile's memory ({', '.join(found)}) into an answer everyone in the repo "
            "can read. Best: answer mentions from another profile that has no memory. Or switch the memory off here "
            f"with {' and '.join(commands)}. Or allow it: open Hermes' settings, Forgebrücke, and switch on \"Let "
            "mention answers use my memory\"")


def _toolset_reason(risky: list, hermes: str) -> str:
    return (f"platform_toolsets.{PLATFORM} holds {', '.join(risky)}, which can run commands, write files, start agents "
            "or reach Hermes' memory on this host for any Forgejo commenter; remove them, for example "
            f"{hermes} config set platform_toolsets.{PLATFORM} '[forgebruecke]'")


def mention_holds(config: dict, profile_name: str = "", home: Optional[Path] = None) -> list:
    """Why the channel answers no mention now, although it runs. In the gateway its loop is the only one that ticks
    the flows and the review requests, so these reasons never stop it."""
    hermes = f"hermes -p {profile_name}" if profile_name else "hermes"
    risky = [str(t) for t in channel_toolsets(config) or [] if reaches_host(t) and not _names_host(t)]
    out = [_toolset_reason(risky, hermes)] if risky else []
    found = carried_memory(config, home)
    if found:
        from . import settings
        if not settings.load_settings(setting_getter(config)).mention_memory:
            out.append(_memory_hold(found, hermes))
    return out


def channel_blockers(config: dict, profile_name: str = "") -> list:
    """Why the mention channel must not start in this profile, as sentences. Empty means it may.
    With ``profile_name`` the commands carry ``-p <name>``: a bare ``hermes config set`` in the user's own
    shell writes the default profile, not the one that runs the plugin."""
    out = []
    hermes = f"hermes -p {profile_name}" if profile_name else "hermes"
    if not enabled_in(config):
        out.append("the forgebruecke plugin is not enabled in this profile")
    platform = (config.get("platforms") or {}).get(PLATFORM)
    if not (isinstance(platform, dict) and platform.get("enabled", True) is not False):
        out.append(f"the profile has no platforms.{PLATFORM} block ({hermes} config set platforms.{PLATFORM} "
                   "'{enabled: true}')")
    toolsets = channel_toolsets(config)
    if toolsets is None:
        out.append(f"platform_toolsets.{PLATFORM} is not set, so a mention turn would get Hermes' default "
                   f"tools, shell included; set it to the tools a Forgejo commenter may trigger, for example "
                   f"{hermes} config set platform_toolsets.{PLATFORM} '[forgebruecke]'")
    else:
        risky = [str(t) for t in toolsets if _names_host(t)]
        if risky:
            out.append(_toolset_reason(risky, hermes))
    return out


def list_profiles(home: Optional[Path] = None) -> Optional[list]:
    """Names of the Hermes profiles on this host (``default`` plus ``profiles/*``), or None when unknown.
    The review gate takes any of them."""
    home = home or current_home()
    if home is None:
        return None
    home = Path(home)
    root = home.parent.parent if home.parent.name == "profiles" else home
    names = {"default"} if (root / "config.yaml").exists() else set()
    profiles = root / "profiles"
    if profiles.is_dir():
        names |= {p.name for p in profiles.iterdir() if p.is_dir() and (p / "config.yaml").exists()}
    return sorted(names)


def profiles_root(home: Optional[Path] = None) -> Optional[Path]:
    """``<root>/profiles`` for the Hermes root this profile lives in."""
    home = home or current_home()
    if home is None:
        return None
    home = Path(home)
    root = home.parent.parent if home.parent.name == "profiles" else home
    return root / "profiles"


def current_name(home: Optional[Path] = None) -> str:
    """This profile's name: ``default`` for the root home, else the folder name under ``profiles/``."""
    home = home or current_home()
    if home is None:
        return ""
    home = Path(home)
    return home.name if home.parent.name == "profiles" else "default"
