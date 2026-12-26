"""What a shell command's text says, for the settings guard (guard.py): its parts, which of them can only read,
the folder they run in, the places they replace and the path words in them. Text only: nothing here looks at the
file system or knows this profile's guarded places.
"""
from __future__ import annotations

import functools
import itertools
import os
import re
import shlex
from pathlib import Path
from typing import Any, Optional

# A word of a command that may be a path. `=`, `:`, quotes and brackets end it, so `--env-file=.env` and
# `open('.env')` give `.env`, while `process.env` and `.env.example` stay whole and are other names. Glob
# characters and the comma of a brace list stay in the word; path_words expands braces, the guard matches globs.
_PATH_WORD_RE = re.compile(r"[\w.~${}/+@%*?,-]+")
GLOB_CHARS = frozenset("*?[")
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
QUOTES = str.maketrans("", "", "'\"")
# `$HERMES_HOME`, `${HERMES_HOME}` and the forms with a default or a check (`${HERMES_HOME:-...}`, `:?`, `:=`):
# each is the variable's value whenever it is set, which in the agent's shell it is.
_SHELL_VAR_RE = re.compile(r"\$(\{)?(HERMES_HOME|HOME|OLDPWD|PWD)(?(1)(?::?[-=?][^}]*)?\}|(?![A-Za-z0-9_]))")
_PLAIN_VAR_RE = re.compile(r"\$(HERMES_HOME|HOME|OLDPWD|PWD)(?![A-Za-z0-9_])")
# A change of folder anywhere in the text: after one, the folder the call started in proves nothing. `-C` with
# a relative folder (`git -C ../x`, `make -C sub`) moves too; with an absolute one its words are read there.
CD_RE = re.compile(r"(?<![\w./-])(?:cd|pushd|popd)(?![\w./-])|OLDPWD")
MOVE_RE = re.compile(CD_RE.pattern + r"|(?<![\w-])-C(?!\s*['\"]?[/~$])")
_LEADING_CD_RE = re.compile(r"\s*cd\s+(\S+)\s*(?:&&|$)")
_LEADING_CD_START_RE = re.compile(r"^\s*(?:(?:/[^\s;&|()]+/)?cd)(?=\s|$)")
# After one of these a part of the command runs although the `cd` before it failed, or in another shell.
_RUNS_ANYWAY_RE = re.compile(r"[;\n()]|\|\||(?<![&>])&(?![&>])")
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


def tilde(word: str, user_home: str) -> str:
    """`~` and `~/...` with ``user_home``; `~user/...` as the system names it."""
    if not word.startswith("~"):
        return word
    if word == "~" or word.startswith("~/"):
        return user_home + word[1:]
    return os.path.expanduser(word)


def expand_vars(text: str, home: Path, user_home: str) -> str:
    """`$HERMES_HOME` and `$HOME` written out (also with a default, `${HERMES_HOME:-...}`). `$PWD` and `$OLDPWD`
    become `.`, a relative path like any other (a move of folder already makes the start folder unknown)."""
    values = {"HERMES_HOME": str(home), "HOME": user_home, "PWD": ".", "OLDPWD": "."}
    last = text.rfind("}") + 1  # after it no `${` form ends, and looking for the end of each would take too long
    return (_SHELL_VAR_RE.sub(lambda m: values[m.group(2)], text[:last])
            + _PLAIN_VAR_RE.sub(lambda m: values[m.group(1)], text[last:]))


def expand(word: str, home: Path, user_home: str) -> str:
    return tilde(expand_vars(word, home, user_home), user_home)


def start_folder(command: str, workdir: Any, home: Path, user_home: str, moves_re: "re.Pattern" = MOVE_RE) -> str:
    """The folder every part of a shell command runs in, or "" when its text cannot tell.

    That is the call's absolute workdir when nothing in the text changes folder. One `cd` may lead: in
    `cd <folder> && ...` the rest runs only there, as long as no `;`, newline, `||`, single `&` or bracket
    follows, after which a part runs although the `cd` failed. With ``moves_re=CD_RE`` it is the shell's
    folder, which a tool's own `-C` does not move."""
    stripped = strip_comments(command)
    if stripped is None:
        return ""
    command = stripped
    folder = tilde(str(workdir or ""), user_home)
    moves = len(moves_re.findall(command))
    if moves:
        lead = _LEADING_CD_RE.match(command)
        if not lead or moves > 1 or _RUNS_ANYWAY_RE.search(command, lead.end()):
            return ""
        raw_target = lead.group(1).translate(QUOTES)
        if GLOB_CHARS.intersection(raw_target) or "{" in raw_target or "}" in raw_target:
            return ""
        target = expand(raw_target, home, user_home)
        if (target.startswith(("-", "~")) or "$" in target or "`" in target
                or GLOB_CHARS.intersection(target) or "{" in target or "}" in target):
            return ""
        folder = os.path.join(folder, target)
    return os.path.normpath(folder) if os.path.isabs(folder) else ""


def start_folders(command: str, workdir: Any, home: Path, user_home: str,
                   moves_re: "re.Pattern" = MOVE_RE) -> list:
    """All folders parts of a shell command may run in, or [] when unknown. Extends ``start_folder`` for
    a single leading ``cd <target>`` in a compound/multiline command when the starting folder is already
    known (e.g. ``cd api\npython3 app.py`` or ``cd api && cmd || true``)."""
    stripped = strip_comments(command)
    if stripped is None:
        return []
    command = stripped
    exact = start_folder(command, workdir, home, user_home, moves_re)
    if exact:
        return [exact]
    if (ASSIGNMENT_RE.search(command) or any(tok in command for tok in ("$(", "`", "<<", "${"))
            or not names_readable(command, scripts=True)
            or not _LEADING_CD_START_RE.match(command)):
        return []
    before = tilde(str(workdir or ""), user_home)
    if not os.path.isabs(before):
        return []
    if len(moves_re.findall(command)) != 1:
        return []
    cmds = commands(command)
    if not cmds or cmds[0][0].rpartition("/")[2] != "cd":
        return []
    cds = [c for c in cmds if c[0].rpartition("/")[2] == "cd"]
    if len(cds) != 1 or len(cds[0]) != 2:
        return []
    raw_target = cds[0][1]
    if (raw_target.startswith("-") or "$" in raw_target or "`" in raw_target
            or GLOB_CHARS.intersection(raw_target) or "{" in raw_target or "}" in raw_target):
        return []
    target = expand(raw_target, home, user_home)
    if (target.startswith(("-", "~")) or "$" in target or "`" in target
            or GLOB_CHARS.intersection(target) or "{" in target or "}" in target):
        return []
    dest = os.path.normpath(os.path.join(before, target))
    return sorted({os.path.normpath(before), dest})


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


def path_words(flat: str, user_home: str) -> set:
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
                    out.add(tilde(part, user_home))
    return out
_RSYNC_SAFE_SHORT = frozenset("avzrnptgoDlHcuq")
_RSYNC_SAFE_LONG = frozenset({"--archive", "--verbose", "--recursive", "--compress", "--dry-run"})
SINGLE_PIPE_RE = re.compile(r"(?<!\|)\|(?!\|)")


def named_words(text: str, home: Path, user_home: str) -> set:
    """The path words of a text with its quotes dropped and `$HOME`, `$HERMES_HOME` and `~` written out."""
    return path_words(expand_vars(text.translate(QUOTES), home, user_home), user_home)


def rsync_args(args: list) -> Optional[list]:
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


# Commands that replace what lies in the folders they are given (replaced). A wrapper runs the command after it.
_REMOVERS = frozenset({"rm", "rmdir", "unlink", "shred"})
_WRAPPERS = frozenset({"sudo", "doas", "env", "nice", "nohup", "time", "command", "builtin", "exec"})
ASSIGNMENT_RE = re.compile(r"(?<![A-Za-z0-9_])[A-Za-z_]\w*=")
_FIND_ACTIONS = frozenset({"-delete", "-exec", "-execdir", "-ok", "-okdir"})


def commands(command: str) -> Optional[list]:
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


def _split(text: str) -> Optional[list]:
    """The simple commands of a comment-free shell text as ``(words, redirect targets)``, or None when it cannot be
    split. The word after a `<` belongs to neither."""
    lexer = shlex.shlex(_HARMLESS_REDIRECT_RE.sub(" ", text).replace("\n", " ; "), posix=True, punctuation_chars=True)
    lexer.whitespace = " \t\n"
    lexer.whitespace_split = True
    lexer.commenters = ""
    parts: list = [([], [])]
    redirect = ""
    try:
        for token in lexer:
            if redirect:
                if ">" in redirect:
                    parts[-1][1].append(token)
                redirect = ""
            elif token and _SHELL_OPERATORS.issuperset(token):
                redirect = token if set(token) & set("<>") else ""
                if not redirect:
                    parts.append(([], []))
            else:
                parts[-1][0].append(token)
    except ValueError:
        return None
    return parts


def _unwrapped(words: list) -> list:
    """The words of a simple command without the assignments and wrappers before its name."""
    i = 0
    while i < len(words) and (ASSIGNMENT_RE.match(words[i]) or words[i].rpartition("/")[2] in _WRAPPERS):
        i += 1
        while i < len(words) and words[i].startswith("-"):
            i += 1
    return words[i:]


def _commands_impl(command: str) -> Optional[tuple]:
    parts: Optional[list] = None
    if (len(command) <= 200_000 and ">" not in command and "<" not in command
            and "`" not in command and "$(" not in command and "(" not in command and ")" not in command):
        piped = _pipeline_cached(command, False)
        if piped is not None:
            parts = [list(p) for p in piped]
    if parts is None:
        stripped = strip_comments(command)
        if stripped is None:
            return None
        split = _split(stripped)
        if split is None:
            return None
        parts = [words for words, _ in split]
    return tuple(tuple(words) for words in map(_unwrapped, parts) if words)


# The program names the approval prompt may show (guard.py). Any other is "a command" there.
_SHOWN_PROGRAMS = frozenset(_READERS) | _REMOVERS | frozenset(_SUBCOMMAND_READERS) | frozenset({
    "7z", "ansible", "bash", "bsdtar", "bun", "bunzip2", "bzip2", "cargo", "chattr", "chgrp", "chmod", "chown",
    "cp", "cpio", "csplit", "curl", "dash", "dd", "deno", "docker", "ed", "emacs", "envsubst", "ex", "fish", "gh",
    "go", "gtar", "gunzip", "gzip", "hermes", "install", "java", "ln", "make", "mkdir", "mv", "nano", "nginx",
    "node", "npm", "npx", "nvim", "openssl", "parallel", "patch", "perl", "php", "pip", "pip3", "pnpm", "podman",
    "psql", "pytest", "python", "python3", "rclone", "rsync", "ruby", "scp", "setfacl", "sh", "source", "split",
    "sponge", "sqlite3", "ssh", "systemctl", "tar", "tea", "tee", "touch", "truncate", "unzip", "uv", "uvx", "vi",
    "vim", "wget", "xargs", "xz", "yarn", "zip", "zsh",
})
_HEREDOC_RE = re.compile(r"(?<!<)<<-?[ \t]*(['\"]?)([\w.-]+)\1")


def _without_heredoc_bodies(command: str) -> str:
    out: list = []
    ends: list = []
    for line in command.split("\n"):
        if ends:
            if line.lstrip("\t") == ends[0]:
                ends.pop(0)
            continue
        out.append(line)
        ends += [m.group(2) for m in _HEREDOC_RE.finditer(line)]
    return "\n".join(out)


def uses(command: str) -> list:
    """How a command uses its words: ``(use, program, words)`` with the use ``"write"``, ``"read"`` or ``"redirect"``,
    and "" for a program that is none of ``_SHOWN_PROGRAMS``. Empty when the text cannot be split; what only a heredoc
    body holds is left out. It words the approval prompt; no decision rests on it."""
    text = strip_comments(_without_heredoc_bodies(command))
    out = []
    for words, targets in (_split(text) if text is not None else None) or []:
        words = _unwrapped(words)
        if targets:
            out.append(("redirect", "", targets))
        if len(words) > 1:
            name = words[0].rpartition("/")[2]
            out.append(("read" if part_reads(words) else "write", name if name in _SHOWN_PROGRAMS else "", words[1:]))
    return out


def replaced(command: str) -> "tuple[list, bool]":
    """What a shell command writes over or removes: ``(word, names)`` pairs, where ``names`` are the entries it
    writes into the folder ``word`` (`cp report.md ~` writes ~/report.md, not ~) and None means the place as a
    whole; and whether it unpacks into the folder it runs in (`tar -x` or `unzip` without a folder)."""
    out, here = [], False
    parts, any_word = commands(command) or [], False
    for words in parts:
        name, args = words[0].rpartition("/")[2], words[1:]
        plain = [a for a in args if not a.startswith("-") or a == "-"]
        if name in ("xargs", "parallel"):  # its arguments come from the input: every word may be one
            inner = _xargs_command(args) if name == "xargs" else None
            any_word = any_word or inner is None or bool(inner and not part_reads(inner))
        elif name in _REMOVERS:
            out += [(w, None) for w in plain]
        elif name in ("cp", "mv", "ln", "install"):
            out += _copied(name, args)
        elif name == "rsync" and len(plain) >= 2:
            safe = rsync_args(args)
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
    if any_word:
        out += [(w, None) for part in parts for w in part[1:] if not w.startswith("-")]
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
    whole = whole or any(GLOB_CHARS.intersection(s) for s in sources)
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


class OnlyNamed(tuple):
    """The name patterns a `find` expression requires of every entry it acts on."""


def _find_names(args: list) -> "Optional[OnlyNamed]":
    """The `-name`/`-iname` patterns of a `find` expression, or None when it may act on any entry (no such test,
    or an `-o`, a `!` or a path test)."""
    if {"-o", "-or", "!", "-not", "-path", "-wholename", "-regex", "-iregex", "-ipath"} & set(args):
        return None
    names = [args[i + 1].lower() for i, a in enumerate(args[:-1]) if a in ("-name", "-iname")]
    return OnlyNamed(names) if names else None


def _skip_lc(command: str, pos: int) -> int:
    """Advance past any consecutive POSIX `\\\n` line continuations starting at ``pos``."""
    n = len(command)
    while pos + 1 < n and command[pos] == "\\" and command[pos + 1] == "\n":
        pos += 2
    return pos


def normalized(command: str) -> str:
    """Comment- and continuation-normalized shell text; fails closed on unparseable constructs by collapsing
    `\\\n` so path/hint/move scans never miss split names (`co\\\nnfig.yaml`, `c\\\nd`)."""
    stripped = strip_comments(command)
    return stripped if stripped is not None else command.replace("\\\n", "")


def strip_comments(command: str) -> Optional[str]:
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


def pipeline(command: str, *, allow_stdin: bool = False) -> Optional[list]:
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
    stripped = strip_comments(command)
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


def part_reads(words: list) -> bool:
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


def only_reads(command: str) -> bool:
    """Whether a shell command can only read: every part of its pipeline reads and nothing is redirected into
    a file. Judging part by part would let `ls .env | xargs rm` pass."""
    parts = pipeline(command, allow_stdin=True)
    return parts is not None and all(part_reads(words) for words in parts)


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


def _reader_redirect_targets(command: str, hints: tuple) -> Optional[list]:
    """When a command has readable names, no folder moves or settings hints, and every part is a pure reader
    (or a `tee` sink with only append/ignore flags) whose only write is output redirection or `tee` targets
    (`du -sh * > /tmp/sizes.txt`, `ls <home> | tee /tmp/listing.txt`), return the written target words; else None."""
    stripped = strip_comments(command)
    if (stripped is None or "$'" in stripped or "$(" in stripped or "`" in stripped
            or (">" not in stripped and "tee" not in stripped)):
        return None
    unquoted_low = re.sub(r"\\(.)", r"\1", stripped.translate(QUOTES)).lower()
    if (MOVE_RE.search(command) or MOVE_RE.search(stripped)
            or any(h in unquoted_low for h in hints) or not names_readable(command)):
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
        elif not part_reads(p):
            return None
    if not targets or any("$" in t or "!$" in t or "!*" in t for t in targets):
        return None
    return targets


def written_only(command: str, hints: tuple) -> Optional[str]:
    """For a lone `cp`/`tar c` with known options, or pure readers with output redirection, the places written
    as a command text; else None. ``hints`` are the words after which a redirect is judged with the whole command."""
    parts = pipeline(command)
    if parts and len(parts) == 1:
        words = parts[0]
        name = words[0].rpartition("/")[2]
        written = _cp_written(words[1:]) if name == "cp" else _tar_written(words[1:]) if name == "tar" else None
        if written is not None:
            return " ".join(shlex.quote(w) for w in written)
    redirected = _reader_redirect_targets(command, hints)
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


def names_readable(command: str, scripts: bool = True) -> bool:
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
            if ASSIGNMENT_RE.match(word) or word in _SHELL_WORDS:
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


def _dquote_end(text: str, i: int) -> Optional[int]:
    """The index after the `"` that closes the double quote opened just before ``i``. None when it stays open, or when
    an expansion in it holds more than plain words: quotes, a comment or brackets may nest there."""
    start, n, nested = i, len(text), []
    while i < n and text[i] != '"':
        c = text[i]
        if c == "\\":
            i += 2
            continue
        if nested and c == nested[-1]:
            nested.pop()
        elif c == "`" and "`" not in nested:
            nested.append("`")
        elif c == "$" and text[i + 1:i + 2] in ("(", "{") and "`" not in nested:
            nested.append(")" if text[i + 1] == "(" else "}")
            i += 1
        elif nested and c + nested[-1] in ("()", "{}"):
            nested.append(nested[-1])
        i += 1
    if i >= n:
        return None
    seg = text[start:i]
    if any(tok in seg for tok in ("$(", "${", "`")) and (
            nested or any(tok in seg for tok in ("'", '"', "\n", "#", "<<", "[[", "case"))
            or seg.count("(") > seg.count("$(")):
        return None
    return i + 1


def _raw_words_impl(command: str) -> Optional[tuple]:
    text = strip_comments(command)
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
            end = _dquote_end(text, i + 1)
            if end is None:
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


def has_outer_cd(command: str) -> bool:
    """Whether ``command`` mentions a folder-changing command outside verified subshell parentheses and quotes;
    comments are stripped first and heredocs, parameter expansions, command substitutions, `[[`, unbalanced or
    mid-word parens, and unparseable / `$'...'` inputs fail closed (True) so SessionFolders invalidates cwd."""
    text = strip_comments(command)
    if text is None:
        return True
    if not CD_RE.search(text):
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
    return bool(CD_RE.search("".join(outer)))
