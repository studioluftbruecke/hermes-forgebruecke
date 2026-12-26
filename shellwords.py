"""The `hermes` commands of a shell text as the shell runs them: line continuations, quotes, escapes, `$IFS`, braces and
the variables the text itself sets are resolved. guard.py applies its rule for `hermes` to the result as well as to the
text as written.

What cannot be known here (another variable, the output of a command) becomes a placeholder. A `hermes` command whose
verb is one is reported as unreadable. Quotes and brackets that do not close are read to the end of the text: a
text that is far longer written out raises TooMuch, and the guard then asks.
"""
from __future__ import annotations

import itertools
import math
import re
from typing import Iterable, Iterator, NamedTuple, Optional

MANY, ONE, HERMES = "\ue010", "\ue011", "\ue012"  # any number of words; one word; a text that names hermes
_PLACEHOLDERS = re.compile(f"[{MANY}{ONE}{HERMES}]")
# Quoted characters that would mean something to the shell, or to a rule that reads the words joined by blanks.
_SPECIAL = " \t\n|;&<>(){},'\"$`\\#"
_HIDE = str.maketrans({c: chr(0xE020 + i) for i, c in enumerate(_SPECIAL)})
_SHOW = str.maketrans({chr(0xE020 + i): c for i, c in enumerate(_SPECIAL)})

_PLAIN_RE = re.compile(r"""[^\\'"`$(){}<>|;&#\s]+""")
_QUOTED_PLAIN_RE = re.compile(r'[^\\"`$]+')
_IN_BRACES_PLAIN_RE = re.compile(r"""[^\\'"`$}]+""")
_NAME_RE = re.compile(r"[A-Za-z_]\w*|[0-9@*#?$!-]")
_PARAM_RE = re.compile(r"([A-Za-z_]\w*|[0-9@*])(:?[-=]|)")
_ANSI_RE = re.compile(r"((?:[^'\\]|\\.)*)'?", re.DOTALL)
_ANSI_ESCAPE_RE = re.compile(r"\\(?:x([0-9A-Fa-f]{1,2})|u([0-9A-Fa-f]{1,4})|U([0-9A-Fa-f]{1,8})|([0-7]{1,3})|(.))",
                             re.DOTALL)
_ANSI_LETTERS = {"n": "\n", "t": "\t", "r": "\r", "a": "\a", "b": "\b", "f": "\f", "v": "\v", "e": "\x1b", "E": "\x1b"}
_REDIRECT_RE = re.compile(r"&>>?|<<<|<<-?|<>|<&|>&|>>|>\||[<>]")
_DELIMITER_RE = re.compile(r"""[ \t]*((?:'[^']*'|"[^"]*"|\\.|[^\s|;&<>()'"\\])+)""")
_ASSIGNED_RE = re.compile(r"([A-Za-z_]\w*)(\+?)=")
_BRACE_LIST_RE = re.compile(r"\{([^{}]*,[^{}]*)\}")

_SHELL_WORDS = frozenset({"if", "then", "else", "elif", "do", "while", "until", "!", "{", "time", "coproc"})
_DECLARES = frozenset({"export", "local", "declare", "typeset", "readonly"})
_SHELLS = frozenset({"bash", "sh", "zsh", "dash", "ksh", "ash", "fish", "eval", "su"})
# Commands that run the command after them, with their options that take a value.
_WRAPPERS = {
    "sudo": {"-u", "-g", "-h", "-p", "-C", "-r", "-t", "-U", "-D", "-R", "-T", "--user", "--group"},
    "doas": {"-u", "-C"}, "env": {"-u", "-C", "--unset", "--chdir"}, "nice": {"-n", "--adjustment"},
    "ionice": {"-c", "-n", "-p"}, "nohup": set(), "time": {"-f", "-o"}, "command": set(), "builtin": set(),
    "exec": {"-a"}, "timeout": {"-s", "-k", "--signal", "--kill-after"},
    "stdbuf": {"-i", "-o", "-e"}, "setsid": set(), "eval": set(), "parallel": {"-j", "--jobs"},
    "xargs": {"-I", "-n", "-P", "-L", "-s", "-d", "-a", "-E", "--max-args", "--max-procs", "--delimiter", "--arg-file"},
}
_HERMES_NAMES = frozenset({"hermes", "hermes.exe", "hermes_cli", "hermes_cli.main"})
_HERMES_FLAGS = frozenset({"--yolo", "--verbose", "-v", "--debug", "--no-color", "--json"})  # those without a value
_VERBS = frozenset({"config", "plugins", "tools"})  # each followed by a verb of its own
_MAX_DEPTH = 4
_MAX_NAMED = 64  # times one command may name hermes and still be read
_MAX_WAYS = 32  # readings of one command, and values of one word


class _Var(NamedTuple):
    name: str
    quoted: bool
    default: "Optional[list]" = None


class _Frame:
    """An open bracket: ``close`` ends it, ``words`` are those of the simple command being read, ``word`` its last one.
    Its result is one word when the bracket stands in double quotes (``one_word``); what is in it is read as quoted
    only when it is no command."""

    def __init__(self, close: str, one_word: bool = False, start: int = 0) -> None:
        self.close, self.one_word, self.start = close, one_word, start
        self.quoted = one_word and close not in (")", "`")
        self.words: list = []
        self.word: Optional[list] = None
        self.skip = False  # the word is the file of a redirect
        self.commands = 0
        self.cases = 0  # open `case` commands, whose patterns end with a `)` that closes nothing
        self.param: Optional[re.Match] = None


class _Scan:
    """One pass over a text. ``commands`` are its simple commands, ``bodies`` its heredocs, ``joined`` the text without
    its line continuations."""

    def __init__(self, text: str, quoted: bool = False) -> None:
        self.text, self.commands, self.bodies, self.joined = text, [], [], []
        self._heredocs: list = []
        self._stack = [_Frame("")]
        if quoted:  # an open heredoc: only its expansions run
            self._stack[0].word = []
            self._stack.append(_Frame("never", one_word=True))
        i, n = 0, len(text)
        while i < n:
            i = self._step(i)
        while len(self._stack) > 1:
            self._pop(n)
        self._end_command()

    # --- words
    def _owner(self) -> _Frame:
        """The frame whose word is being read: a double quote reads on in the word around it."""
        return next(f for f in reversed(self._stack) if f.close not in ('"', "never"))

    def _add(self, piece: "str | _Var") -> None:
        owner = self._owner()
        owner.word = owner.word or []
        owner.word.append(piece)

    def _end_word(self) -> None:
        top = self._stack[-1]
        if top.word is not None:
            if top.word == ["{"]:
                top.word = None
                self._end_command()
            elif not top.skip:
                if top.word in (["case"], ["esac"]) and all(
                        isinstance(w[0], str) and w[0] in _SHELL_WORDS for w in top.words if w):
                    top.cases += 1 if top.word == ["case"] else -1
                top.words.append(top.word)
            top.word, top.skip = None, False

    def _end_command(self) -> None:
        top = self._stack[-1]
        if top.word is not None and top.word != ["{"]:
            self._end_word()
        top.word, top.skip = None, False
        if top.words:
            self.commands.append(top.words)
            top.commands += 1
            top.words = []

    def _pop(self, end: int) -> None:
        """Close the innermost bracket; its result joins the word around it."""
        top = self._stack[-1]
        if top.close in ('"', "never"):
            self._stack.pop()
            return
        if top.close == "}":
            self._stack.pop()
            default = top.word or []
            name, op = top.param.groups() if top.param else ("", "")
            self._add(_Var(name, top.quoted, default) if op else ONE if top.quoted else MANY)
            return
        self._end_command()
        self._stack.pop()
        owner = self._owner()
        if top.close == ")" and not top.one_word and self.text[top.start - 1:top.start] not in ("$", "<", ">"):
            if owner.word is not None and not top.commands:  # `f()`: a function, its body is the next command
                owner.word = None
                owner.words = []
            elif owner.word is not None:
                self._add(MANY)
            return
        names_hermes = "hermes" in self.text[top.start:end][:4000].lower()
        self._add(HERMES if names_hermes else ONE if top.one_word else MANY)

    # --- one step
    def _step(self, i: int) -> int:
        text, top = self.text, self._stack[-1]
        c = text[i]
        if c == "\\":
            if text.startswith("\n", i + 1):
                return i + 2
            keep = top.quoted and top.close != "}" and text[i + 1:i + 2] not in ("$", "`", '"', "\\")
            self._add((text[i:i + 2] if keep else text[i + 1:i + 2]).translate(_HIDE))
            return self._keep(i, i + 2)
        if c == "$":
            return self._dollar(i)
        if c == "`":
            opened = next((k for k, f in enumerate(self._stack) if f.close == "`"), None)
            if opened is None:
                self._stack.append(_Frame("`", self._is_quoted(), i + 1))
            else:
                while len(self._stack) > opened:
                    self._pop(i)
            return self._keep(i, i + 1)
        if top.quoted and top.close in ('"', "never"):
            if c == '"' and top.close == '"':
                self._stack.pop()
                return self._keep(i, i + 1)
            end = i + 1 if c == '"' else _QUOTED_PLAIN_RE.match(text, i).end()
            self._add(text[i:end].translate(_HIDE))
            return self._keep(i, end)
        if c == '"':
            self._add("")
            self._stack.append(_Frame('"', one_word=True))
            return self._keep(i, i + 1)
        if c == "'" and not (top.close == "}" and top.quoted):
            end = text.find("'", i + 1)
            end = len(text) if end < 0 else end
            self._add(text[i + 1:end].translate(_HIDE))
            return self._keep(i, end + 1)
        if top.close == "}":
            if c == "}":
                self._pop(i)
                return self._keep(i, i + 1)
            end = i + 1 if c == "'" else _IN_BRACES_PLAIN_RE.match(text, i).end()
            top.word = top.word or []
            top.word.append(text[i:end] if not top.quoted else text[i:end].translate(_HIDE))
            return self._keep(i, end)
        return self._plain(i)

    def _plain(self, i: int) -> int:
        """A step outside quotes."""
        text, top = self.text, self._stack[-1]
        c = text[i]
        plain = _PLAIN_RE.match(text, i)
        if plain or c in "{}" or (c == "#" and top.word is not None):
            end = plain.end() if plain else i + 1
            self._add(text[i:end])
            return self._keep(i, end)
        if c == "#":
            end = text.find("\n", i)
            return self._keep(i, len(text) if end < 0 else end)
        if c == "\n":
            self._end_command()
            return self._bodies(self._keep(i, i + 1))
        if c.isspace():
            if c in " \t":
                self._end_word()
            else:  # a carriage return is a character like any other
                self._add(c)
            return self._keep(i, i + 1)
        redirect = _REDIRECT_RE.match(text, i)
        if redirect and text.startswith("(", redirect.end()) and redirect.group() in "<>":
            self._stack.append(_Frame(")", start=i + 1))
            return self._keep(i, i + 2)
        if redirect:
            if top.word and len(top.word) == 1 and isinstance(top.word[0], str) and top.word[0].isdigit():
                top.word = None  # the `2` of `2>`
            self._end_word()
            end = redirect.end()
            if redirect.group() in ("<<", "<<-") and (delimiter := _DELIMITER_RE.match(text, end)):
                raw = delimiter.group(1)
                name = re.sub(r"[\\'\"]", "", raw)
                self._heredocs.append((name, name != raw, redirect.group() == "<<-"))
                end = delimiter.end()
            else:
                top.skip = True
            return self._keep(i, end)
        if c == "(":
            self._stack.append(_Frame(")", start=i))
            return self._keep(i, i + 1)
        self._end_word()
        if c == ")" and top.close == ")" and top.cases <= 0:
            self._pop(i)
        else:
            self._end_command()
        return self._keep(i, i + 1)

    def _dollar(self, i: int) -> int:
        text, quoted = self.text, self._is_quoted()
        if text.startswith("(", i + 1):
            self._stack.append(_Frame(")", quoted, i + 1))
            return self._keep(i, i + 2)
        if text.startswith("{", i + 1):
            self._stack.append(_Frame("}", quoted, i))
            param = _PARAM_RE.match(text, i + 2)
            if param and text.startswith("}", param.end()) and not param.group(2):
                self._stack.pop()
                self._variable(param.group(1), quoted)
                return self._keep(i, param.end() + 1)
            if param and param.group(1) == "IFS" and not quoted:
                self._stack[-1].param = None
            elif param and param.group(2):
                self._stack[-1].param = param
                return self._keep(i, param.end())
            return self._keep(i, i + 2)
        if text.startswith("'", i + 1) and not quoted:
            ansi = _ANSI_RE.match(text, i + 2)
            self._add(_ANSI_ESCAPE_RE.sub(_ansi_char, ansi.group(1)).translate(_HIDE))
            return self._keep(i, ansi.end())
        if text.startswith('"', i + 1) and not quoted:
            return self._keep(i, i + 1)
        name = _NAME_RE.match(text, i + 1)
        if not name:
            self._add("$".translate(_HIDE))
            return self._keep(i, i + 1)
        self._variable(name.group(), quoted)
        return self._keep(i, name.end())

    def _variable(self, name: str, quoted: bool) -> None:
        self._add(_Var(name, quoted) if name != "IFS" else " ".translate(_HIDE) if quoted else " ")

    def _is_quoted(self) -> bool:
        return self._stack[-1].quoted

    def _keep(self, start: int, end: int) -> int:
        self.joined.append(self.text[start:end])
        return end

    def _bodies(self, i: int) -> int:
        """Read the bodies of the heredocs opened on the line that ends before ``i``."""
        for delimiter, literal, tabs in self._heredocs:
            lines, n = [], len(self.text)
            while i < n:
                end = self.text.find("\n", i)
                end = n if end < 0 else end
                line = self.text[i:end]
                i = min(end + 1, n)
                while not literal and i < n and (len(line) - len(line.rstrip("\\"))) % 2:
                    end = self.text.find("\n", i)
                    end = n if end < 0 else end
                    line = line[:-1] + self.text[i:end]
                    i = min(end + 1, n)
                self.joined.append(line + "\n")
                if (line.lstrip("\t") if tabs else line) == delimiter:
                    break
                lines.append(line)
            body = "\n".join(lines)
            self.bodies.append(body)
            if not literal and ("$" in body or "`" in body):
                self.commands += _Scan(body, quoted=True).commands
        self._heredocs = []
        return i


def _ansi_char(m: "re.Match") -> str:
    code = next((int(digits, 16 if k < 3 else 8) for k, digits in enumerate(m.groups()[:4]) if digits), None)
    if code is None:
        return _ANSI_LETTERS.get(m.group(5), m.group(5))
    return chr(code) if code < 0x110000 else ""


# --- from pieces to words

class TooMuch(ValueError):
    """The text is far longer written out than as it stands."""


class _Budget:
    """What one text may cost when its variables are written out."""

    def __init__(self) -> None:
        self.characters, self.words = 4_000_000, 1_500_000

    def take(self, characters: int = 0, words: int = 0) -> None:
        self.characters -= characters
        self.words -= words
        if self.characters < 0 or self.words < 0:
            raise TooMuch


class _Values:
    """What the variables of a text may hold: every value it gives them, wherever it does."""

    def __init__(self, commands: list, budget: _Budget) -> None:
        self.budget = budget
        self._given: dict = {}
        self._known: dict = {}
        for words in commands:
            texts = [w[0] if w and isinstance(w[0], str) else "" for w in words]
            if texts[:1] == ["for"] and len(texts) > 2 and texts[2] == "in":
                self._given.setdefault(texts[1], []).extend(words[3:])
            for k, word in enumerate(words):
                assigned = _ASSIGNED_RE.match(word[0]) if word and isinstance(word[0], str) else None
                if assigned:
                    value = [word[0][assigned.end():], *word[1:]]
                    self._given.setdefault(assigned.group(1), []).append([MANY] if assigned.group(2) else value)
                elif k and texts[k] not in _SHELL_WORDS and texts[0] not in _DECLARES and texts[0] not in ("env", "sudo"):
                    break

    def of(self, name: str) -> list:
        """The values of a variable as texts whose blanks part words; [] when the text gives it none."""
        if name not in self._known:
            self._known[name] = [MANY]  # a variable set from itself
            given = self._given.get(name, [])
            found: list = []
            for value in given[:_MAX_WAYS]:
                found += self.ways(value)
            found = list(dict.fromkeys(found))
            if len(given) > _MAX_WAYS or len(found) > _MAX_WAYS or any(len(v) > 4000 for v in found):
                found = [MANY]
            self._known[name] = found
        return self._known[name]

    def ways(self, word: list) -> list:
        """The texts a word may stand for."""
        out = [""]
        for piece in word:
            if isinstance(piece, str):
                options = [piece]
            else:
                self.budget.take(characters=sum(map(len, self.of(piece.name))) * len(out))
                values = [v.translate(_SHOW).translate(_HIDE) if piece.quoted else _unquoted(v)
                          for v in self.of(piece.name)]
                if piece.default is not None:
                    values += self.ways(piece.default)
                unknown = HERMES if "hermes" in piece.name.lower() and piece.name.upper() != "HERMES_HOME" else (
                    ONE if piece.quoted else MANY)
                options = values if values and piece.default is None else [*values, unknown]
            if len(out) * len(options) > _MAX_WAYS:
                options = [MANY]
            out = [a + b for a in out for b in options] if len(options) > 1 or len(out) > 1 else [out[0] + options[0]]
        return out


def _unquoted(value: str) -> str:
    """An unquoted variable's value: its blanks part words, its other characters mean nothing to the shell."""
    return " ".join(part.translate(_HIDE) for part in value.translate(_SHOW).split())


def _braces(word: str) -> list:
    """A word with its brace lists written out, in the shell's order."""
    out, todo = [], [word]
    while todo:
        w = todo.pop()
        m = _BRACE_LIST_RE.search(w)
        if not m or len(out) + len(todo) > 2 * _MAX_WAYS:
            out.append(w)
            continue
        todo += reversed([w[:m.start()] + part + w[m.end():] for part in m.group(1).split(",")])
    return out


def _readings(words: list, values: _Values) -> "Iterator[list]":
    """The word lists one simple command may run as."""
    if all(len(w) == 1 and isinstance(w[0], str) for w in words) and not any("{" in w[0] for w in words):
        yield [part for w in words for part in (w[0].split(" ") if " " in w[0] else w)]
        return
    ways, count = [], 1
    for word in words:
        options = values.ways(word)
        count *= len(options)
        ways.append(options if count <= _MAX_WAYS else [MANY])
        count = min(count, _MAX_WAYS)
    readings = math.prod(map(len, ways))
    values.budget.take(words=sum(sum(said.count(" ") + 1 for said in options) * readings // len(options) for options in ways))
    for combination in itertools.product(*ways):
        out = []
        for word, said in zip(words, combination):
            parts = [p for whole in (_braces(said) if "{" in said else [said]) for p in whole.split(" ")]
            out += [p for p in parts if p] or ([""] if any(isinstance(p, str) for p in word) and said == "" else [])
        yield out


# --- the hermes commands

class Read(NamedTuple):
    """``joined`` is the text without its line continuations, ``lines`` the `hermes` commands (and those that name
    ``mark``) with their words parted by one blank, ``unreadable`` whether one hides its verb."""
    joined: str
    lines: list
    unreadable: bool


def read(text: str, mark: str) -> Read:
    lines: dict = {}
    joined, unreadable = _read(text, mark, lines, 0, _Budget())
    return Read(joined, list(lines), unreadable)


def _read(text: str, mark: str, lines: dict, depth: int, budget: _Budget) -> "tuple[str, bool]":
    scan = _Scan(text)
    joined = "".join(scan.joined) if "\\\n" in text else text
    if joined != text:  # a continuation may have parted a `$` from its bracket
        scan = _Scan(joined)
    values, unreadable = _Values(scan.commands, budget), False
    strings, runs_text = dict.fromkeys(scan.bodies), False
    for words in scan.commands:
        for said in _readings(words, values):
            names = [w.rpartition("/")[2] for w in said]
            runs_text = runs_text or not _SHELLS.isdisjoint(names)
            strings.update((s, None) for w in said if (s := w.translate(_SHOW)) != w)
            if "eval" in names:
                strings[" ".join(said[names.index("eval") + 1:]).translate(_SHOW)] = None
            hermes = [i for i, name in enumerate(names) if _is_hermes(name) and not _ASSIGNED_RE.match(said[i])]
            if hermes or any(mark in w.lower() for w in said):
                line = " ".join(f"{w[:-1]}hermes" if name == HERMES else w for w, name in zip(said, names))
                lines[line] = None
                if _PLACEHOLDERS.search(line):  # a part of a word that is not known may be empty
                    lines[" ".join(_PLACEHOLDERS.sub("", w) or w for w in line.split(" "))] = None
            if len(hermes) > 1:  # a word behind the command itself is only an argument
                command = _walk(said, len(said))[0]
                hermes = [i for i in hermes if i <= command or said[i - 1] == "-m"]
            unreadable = unreadable or len(hermes) > _MAX_NAMED or any(names[i] != HERMES and _hides_its_verb(said, i) for i in hermes)
    if runs_text and depth < _MAX_DEPTH:
        for string in strings:
            unreadable = _read(string, mark, lines, depth + 1, budget)[1] or unreadable
    return joined, unreadable


def _is_hermes(name: str) -> bool:
    return name == HERMES or _PLACEHOLDERS.sub("", name).lower() in _HERMES_NAMES


def _hides_its_verb(words: list, at: int) -> bool:
    """Whether word ``at``, a `hermes`, is the command and what it is to do cannot be read."""
    wrapper = _command_at(words, at)
    if wrapper is None:
        return False
    args, from_input = words[at + 1:], wrapper in ("xargs", "parallel")
    if from_input:
        marks = {"{}", *(b for a, b in zip(words[:at], words[1:at]) if a == "-I"),
                 *(w[2:] for w in words[:at] if w.startswith("-I") and len(w) > 2)}
        args = [MANY if a.translate(_SHOW) in marks else a for a in args]
    i = 0
    while i < len(args) and args[i].startswith("-"):
        flag = args[i]
        i += 1
        if (i < len(args) and flag not in _HERMES_FLAGS and "=" not in flag and args[i] not in _VERBS
                and not args[i].startswith("-")):
            if args[i] == MANY and i + 1 == len(args):
                return True
            i += 1  # its value
    verb = args[i:i + 2]
    if not verb:
        return from_input
    return bool(_PLACEHOLDERS.search(verb[0])) or (
        verb[0].lower() in _VERBS and (bool(_PLACEHOLDERS.search(verb[1])) if len(verb) > 1 else from_input))


def _command_at(words: list, at: int) -> Optional[str]:
    """The last wrapper before word ``at`` ("" for none) when that word is the command, else None."""
    i, wrapper = _walk(words, at)
    if i == at or (i < at and words[at - 1] == "-m" and words[i].rpartition("/")[2].startswith("python")):
        return wrapper
    return None


def _walk(words: list, end: int) -> "tuple[int, str]":
    """Where the command that the wrappers before it run stands, looked for up to word ``end``, and the last wrapper."""
    i, wrapper = 0, ""
    while i < end:
        name = words[i].rpartition("/")[2]
        if words[i] in _SHELL_WORDS or _ASSIGNED_RE.match(words[i]):
            i += 1
        elif name in _WRAPPERS:
            wrapper, i = name, i + 1
            while i < end and words[i].startswith("-"):
                i += 2 if words[i] in _WRAPPERS[name] else 1
            i += name == "timeout"
        else:
            break
    return i, wrapper
