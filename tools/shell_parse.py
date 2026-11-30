r"""SHELL PARSE: the one reader of what a shell command runs, and where.

Every command guard reads a command through `read`; no guard splits, tokenizes or unquotes a
command itself. No policy lives here: it answers structural questions and refuses nothing.

`read` returns each statement the command runs, in order, with its words unquoted, reading the
command as bash or, for the PowerShell tool, as PowerShell:

  * statements end at ; & && || | ;; a line break, and the ( ) or { } of a group, outside quotes;
  * a statement behind a keyword (if, then, elif, else, do, while, until, !) or a wrapper (env,
    time, nice, nohup, sudo, stdbuf, xargs, timeout N, command, exec, call, wsl, uv/poetry/pipenv/
    pdm/hatch run, each with its options' values) is the command it wraps; leading VAR=val
    (export/declare too; PowerShell $env:VAR=val, $x = ) assignments are its `env`;
  * nested statements come before the statement that runs them: a command substitution $( ),
    `` (bash) and <( ), a ( ), @( ) or { } script block inside a statement, a shell's command
    string (bash/sh/zsh/dash/ksh -c, pwsh/powershell -Command, cmd /c or /k, eval, iex, env -S), a
    heredoc or <<< string fed to a shell, echo/printf/Write-Output text or a cat heredoc piped into
    one, the literal commands a python program hands os.system or subprocess, and find's -exec
    command;
  * text in quotes is one word, never a statement; a heredoc body or a PowerShell here-string is
    data unless a shell reads it;
  * cd, pushd, chdir, Set-Location, Push-Location and sl are statements like any other, and set
    the `cwd` of the statements after them (a group or nested command keeps its own).

The lexer is written by hand, not on `shlex`: shlex (posix, punctuation_chars) glues a line break
into a word, splits `$(` into `$` and `(`, gives `"$(x)"` (runs x) and `'$(x)'` (text) the same
word, knows no backticks, heredocs or PowerShell, and drops the backslashes of a Windows path
(`C:\Git\cmd\git.exe` becomes `C:Gitcmdgit.exe`). In PowerShell the backtick is the escape and a
backslash is always a character.

Not seen into (the law guard refuses each, tools/operator_law_guard.py): a program built at run
time (a `$` or substitution in a bash program word, PowerShell `& $x` / `. $x` / `& (...)`, a script
block made from text), text piped into a shell, cmd, python or node, a PowerShell -EncodedCommand,
Invoke-Expression. Not seen and not refused: a script file a statement runs, a shell command a
python program builds at run time, the command xargs builds from its input (`xargs sh -c`), a
PowerShell here-string's $( ), a `hatch run env:cmd` script name, and an alias or function defined
earlier.

A bash backslash before an ordinary character is dropped by bash (`r\m` runs rm) and kept in a
Windows path (`C:\Git\cmd\git.exe`): such a statement is read both ways and both are judged.
"""

from __future__ import annotations

import ast
import logging
import os
import re
import shlex
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath

log = logging.getLogger("shell_parse")
_WINDOWS = os.name == "nt"
_ABS_RE = re.compile(r"^(?:[A-Za-z]:[/\\]|[/\\])")
#: MSYS / Cygwin drive spellings: the Bash tool on this host is Git Bash, so `cd "/c/Users/..."` is
#: the ordinary form.
_MSYS_DRIVE_RE = re.compile(r"^/(?:cygdrive/)?([A-Za-z])(?=/|$)")


def _msys_to_windows(path: str) -> str:
    if not _WINDOWS or not path:
        return path
    m = _MSYS_DRIVE_RE.match(path.replace("\\", "/"))
    if not m:
        return path
    rest = path.replace("\\", "/")[m.end() :]
    return f"{m.group(1).upper()}:{rest or '/'}"


def normalize_repo(path) -> str:
    """Return the repository identity of `path`: absolute, forward slashes, case-folded on Windows.

    A drive letter spelled upper- or lower-case is one repository.
    """
    try:
        p = Path(local_path(str(path))).resolve()
    except (OSError, ValueError, RuntimeError) as e:  # git cannot run in it either
        log.warning(
            "shell_parse: the path %r does not resolve, so it is no repository: %r", path, e
        )
        return ""
    s = str(p).replace("\\", "/").rstrip("/")
    return s.casefold() if _WINDOWS else s


def repo_root_of(path) -> str:
    """Return the normalized root of the git repository containing `path`, or "" when none.

    Reads the filesystem only: a PreToolUse hook runs on every command, so no `git` subprocess here.
    """
    try:
        p = Path(local_path(str(path)))
        if not p.exists():
            return ""
        p = p.resolve()
        if p.is_file():
            p = p.parent
        for cand in (p, *p.parents):
            if (cand / ".git").exists():
                return normalize_repo(cand)
    except (OSError, ValueError, RuntimeError) as e:  # git cannot run in it either
        log.warning(
            "shell_parse: the path %r cannot be read, so it is in no repository: %r", path, e
        )
        return ""
    return ""


def local_path(path: str) -> str:
    """Return `path` as this machine's Python opens it, however the shell spelled it.

    Git Bash's drive (`/c/Users`) is Windows's (`C:/Users`), and a leading `~` is the user's home,
    as both shells expand it.
    """
    return os.path.expanduser(_msys_to_windows(path))


def _join_dir(base: str, path: str) -> str:
    """Resolve `path` against `base`; "" when it is relative and `base` is unknown."""
    path = local_path(path)
    if _ABS_RE.match(path):
        return path
    if not base:
        return ""
    return os.path.join(_msys_to_windows(base), path)


def program_name(token: str) -> str:
    r"""Return the program a command word runs, however it is spelled, on every OS.

    `C:\Git\cmd\git.exe`, `/usr/bin/git` and `Git.EXE` are all `git`.
    """
    return PureWindowsPath(token.strip("\"'")).name.lower().removesuffix(".exe")


@dataclass(frozen=True, eq=False)
class Statement:
    """One command the shell runs.

    It holds its words unquoted, program first; the same words as written; its redirects as
    (operator, target); its heredoc body (None without one); its leading assignments; the
    directory it runs in ("" when unknown); the statement a pipe takes its input from (None when
    it is not piped); whether it was read as PowerShell (a `pwsh -Command` string inside a bash
    command is).
    """

    words: tuple[str, ...]
    raw: tuple[str, ...]
    redirects: tuple[tuple[str, str], ...] = ()
    heredoc: str | None = None
    env: tuple[str, ...] = ()
    cwd: str = ""
    upstream: Statement | None = None
    powershell: bool = False

    @property
    def program(self) -> str:
        return program_name(self.words[0]) if self.words else ""

    @property
    def text(self) -> str:
        return " ".join(self.raw)

    @property
    def stdin(self) -> str | None:
        """Return the text it reads on stdin when the command itself holds it.

        That is its heredoc or <<< string, or what a pipe hands it from echo/printf/Write-Output,
        a printed PowerShell string or a cat heredoc; None otherwise.
        """
        if self.heredoc is not None:
            return self.heredoc
        strings = [t for op, t in self.redirects if op.endswith("<<<")]
        up = self.upstream
        if strings or up is None:
            return strings[0] if strings else None
        if up.program in _PRINTERS:
            return " ".join(up.words[1:])
        if (
            len(up.raw) == 1 and up.raw[0][:1] in "\"'@"
        ):  # a PowerShell string printed into the pipe
            return up.words[0]
        return up.heredoc if up.program == "cat" else None

    @property
    def writes(self) -> list[str]:
        """Return the files its redirects write.

        The redirects are `>`, `>>`, `N>`, `>|`, `&>` (not an fd dup like `2>&1`).
        """
        return [t for op, t in self.redirects if _WRITE_REDIRECT.fullmatch(op)]


def read(cmd: str, cwd: str = "", powershell: bool = False) -> list[Statement]:
    """Return every statement `cmd` runs, in order.

    `cwd` is the directory it starts in; `powershell` reads it as PowerShell (the PowerShell
    tool), else as bash.
    """
    return _read(cmd, {"cwd": cwd, "last": None, "ps": powershell}, None)


# ── lexing ───────────────────────────────────────────────────────────────────────────────────
_SPACE = " \t\r"
#: what ends an unquoted word
_WORD_END = _SPACE + "\n;&|<>)}"
#: a keyword written against bash arithmetic, `for((`, `if((`
_KEYWORD_ARITH = re.compile(r"(?:for|if|elif|while|until)(?=\(\()")
#: what a backslash escapes outside quotes, in bash
_ESCAPED = set(_SPACE + "\"'\\$`;&|<>(){}#*?[]~!")
_SEPARATORS = (
    ("&&", "&&"),
    ("||", "||"),
    (";;", ";"),
    ("|&", "|"),
    (";", ";"),
    ("|", "|"),
    ("&", "&"),
)
_REDIRECT = re.compile(r"\d*(?:<<<|<<-|<<|<>|<&|>>|>&|>\||<|>)|&>>|&>")
_WRITE_REDIRECT = re.compile(r"\d*>>?\|?|&>>?")
_HEREDOC_OP = re.compile(r"<<-?(?!<)\s*(['\"]?)\\?(?P<tag>[\w.-]+)\1")
_HERE_STRING = re.compile(r"@(['\"])\r?\n")


@dataclass
class _Word:
    value: str
    raw: str
    nested: list[str]
    #: bash's reading when it differs: an unquoted backslash before an ordinary character is
    #: dropped by bash (`r\m` runs rm) but kept in `value` (`C:\Git\cmd\git.exe` is a path)
    bash: str | None = None

    @property
    def as_bash(self) -> str:
        return self.value if self.bash is None else self.bash


def _heredoc_body(s: str, i: int, tag: str) -> tuple[str, int]:
    """Return the body starting at `i` up to the line that is `tag`, and that line's end index."""
    lines = []
    while i <= len(s):
        k = s.find("\n", i)
        k = len(s) if k < 0 else k
        if s[i:k].strip() == tag:
            return "\n".join(lines), k
        lines.append(s[i:k])
        i = k + 1
    return "\n".join(lines), len(s)


class _Lexer:
    """The tokens of one command text, read as bash or (`ps`) as PowerShell."""

    def __init__(self, s: str, ps: bool):
        self.s, self.ps = s, ps
        self.escape = "`" if ps else "\\"
        #: what `tokens` has read: the tokens, the heredocs whose body comes at the line's end,
        #: whether a statement starts here, and PowerShell's call operator just read (`& `, `. `)
        self.out: list[list] = []
        self.pending: list[list] = []
        self.fresh, self.called = True, ""

    def close(self, i: int, opener: str = "(", closer: str = ")") -> int:
        """Return the index of the `closer` matching an `opener` just before `i`.

        Quotes and heredoc bodies are passed over; len(s) if none.
        """
        s, depth, tags = self.s, 1, []
        while i < len(s):
            c = s[i]
            if c == self.escape:
                i += 2
            elif not self.ps and s.startswith("$'", i):
                i = self.ansi(i + 2, [])
            elif c == "'":
                i = self.single(i + 1, [])
            elif c == '"':
                i = self.double(i + 1, [], [])
            elif c == "<" and not self.ps and (m := _HEREDOC_OP.match(s, i)):
                tags.append(m.group("tag"))
                i = m.end()
            elif c == "\n" and tags:
                for tag in tags:
                    _body, i = _heredoc_body(s, i + 1, tag)
                tags = []
            else:
                depth += (c == opener) - (c == closer)
                if depth == 0:
                    return i
                i += 1
        return len(s)

    def arith_end(self, i: int) -> int | None:
        """Return the index of the first `)` of the `))` closing bash arithmetic.

        Called at `((` (i on the first); None when the parentheses are nested subshells,
        `((a); b)`.
        """
        k = self.close(i + 2)
        return k if self.s[k + 1 : k + 2] == ")" else None

    def single(self, i: int, value: list[str]) -> int:
        """Read the inside of a single-quoted string opened before `i` into `value`.

        `''` is a quote in PowerShell. Returns the index past its close.
        """
        s = self.s
        while True:
            j = s.find("'", i)
            if j < 0:
                value.append(s[i:])
                return len(s)
            value.append(s[i:j])
            if self.ps and s[j + 1 : j + 2] == "'":
                value.append("'")
                i = j + 2
            else:
                return j + 1

    def ansi(self, i: int, value: list[str]) -> int:
        """Read the inside of bash's $'...' opened before `i` into `value`.

        A backslash escapes there. Returns the index past its close.
        """
        s = self.s
        while i < len(s) and s[i] != "'":
            value.append(s[i + 1 : i + 2] if s[i] == "\\" else s[i])
            i += 2 if s[i] == "\\" else 1
        return i + 1

    def double(self, i: int, value: list[str], nested: list[str]) -> int:
        """Read the inside of a double-quoted string opened before `i` into `value`.

        Returns the index past its close.
        """
        s = self.s
        while i < len(s):
            c = s[i]
            if c == '"':
                if self.ps and s[i + 1 : i + 2] == '"':
                    value.append('"')
                    i += 2
                    continue
                return i + 1
            if c == self.escape and (self.ps or s[i + 1 : i + 2] in ('"', "\\", "$", "`", "\n")):
                value.append("" if s[i + 1 : i + 2] == "\n" else s[i + 1 : i + 2])
                i += 2
            elif s.startswith("$(", i):
                i = self.substitution(i, value, nested)
            elif c == "`":
                i = self.backtick(i, value, nested)
            else:
                value.append(c)
                i += 1
        return i

    def substitution(self, i: int, value: list[str], nested: list[str]) -> int:
        """Read a substitution at `$(` / `@(` (i on the sigil).

        The text joins the word and its command `nested`; `$(( ))` is arithmetic and runs nothing.
        Returns the index past it.
        """
        j = self.close(i + 2)
        inner = self.s[i + 2 : j]
        if not (self.s[i] == "$" and inner.startswith("(")):
            nested.append(inner)
        value.append(self.s[i : j + 1])
        return j + 1

    def backtick(self, i: int, value: list[str], nested: list[str]) -> int:
        j = self.s.find("`", i + 1)
        if j < 0:
            value.append("`")
            return i + 1
        nested.append(self.s[i + 1 : j])
        value.append(self.s[i : j + 1])
        return j + 1

    def sigil(self, i: int, value: list[str], nested: list[str]) -> int | None:
        """Read what the `$` or `@` at `i` opens into `value`, its commands into `nested`.

        That is bash's $'...', a PowerShell here-string @'...'@ (data), a substitution $( ) / @( ),
        or ${var} / a PowerShell @{} table. Returns the index past it; None when it opens none.
        """
        s = self.s
        if not self.ps and s.startswith("$'", i):
            return self.ansi(i + 2, value)
        if self.ps and (m := _HERE_STRING.match(s, i)):
            end = s.find("\n" + m.group(1) + "@", m.end() - 1)
            end = len(s) if end < 0 else end
            value.append(s[m.end() : end])
            return min(end + 3, len(s))
        if s[i + 1 : i + 2] == "(":
            return self.substitution(i, value, nested)
        if s[i + 1 : i + 2] == "{":
            j = self.close(i + 2, "{", "}")
            nested += self.substituted(s[i + 2 : j])
            value.append(s[i : j + 1])
            return j + 1
        return None

    def escaped(self, i: int, value: list[str]) -> int:
        r"""Read the escape character at `i`, outside quotes, into `value`.

        Before a line break it joins the lines; before a character it escapes, that character.
        Otherwise it is kept as "\0": bash drops it, a Windows path keeps it, and both readings
        are judged. Returns the index past it.
        """
        nxt = self.s[i + 1 : i + 2]
        if nxt == "\n":
            return i + 2
        if nxt and (self.ps or nxt in _ESCAPED):
            value.append(nxt)
            return i + 2
        value.append("\0")
        return i + 1

    def substituted(self, text: str) -> list[str]:
        """Return the commands substituted inside `text`.

        `text` is a ( ) or ${ } within a word (`a=($(x))`) or bash arithmetic, its own ( ) included
        (`(( ($(x)) > 0 ))`).
        """
        out: list[str] = []
        for t in _Lexer(text, self.ps).tokens():
            if t[0] in ("w", "redir"):
                out += (t[1] if t[0] == "w" else t[2]).nested
            elif t[0] == "group":
                out += self.substituted(t[1])
            elif t[0] == "arith":
                out += t[1]
        return out

    def word(self, i: int) -> _Word:
        """Return the word starting at `i`: quotes removed, substitutions recorded in `nested`."""
        s, start, value, nested = self.s, i, [], []
        while i < len(s) and s[i] not in _WORD_END:
            c = s[i]
            if c == "'":
                i = self.single(i + 1, value)
            elif c == '"':
                i = self.double(i + 1, value, nested)
            elif c in "$@" and (past := self.sigil(i, value, nested)) is not None:
                i = past
            elif c == self.escape:
                i = self.escaped(i, value)
            elif c == "`":
                i = self.backtick(i, value, nested)
            elif c in "({":  # inside a word: `.Kill()`, `::Start('x')`, `a=(x y)`
                j = self.close(i + 1, c, ")" if c == "(" else "}")
                if (
                    c == "{" and not self.ps and "".join(value).endswith("()")
                ):  # bash `name(){ body }`
                    nested.append(s[i + 1 : j])
                else:
                    nested += (
                        [s[i + 1 : j]] if self.ps else self.substituted(s[i + 1 : j])
                    )  # PowerShell runs ( )
                    value.append(s[i : j + 1])
                i = j + 1
            else:
                value.append(c)
                i += 1
        text = "".join(value)
        return _Word(
            text.replace("\0", "\\"),
            s[start:i],
            nested,
            text.replace("\0", "") if "\0" in text else None,
        )

    def tokens(self) -> list[list]:
        """Return the tokens of the text.

        Each is ["w", _Word], ["op", separator], ["redir", operator, _Word, heredoc body],
        ["group", text] or ["arith", the commands substituted in it]. A lexer reads its text once.
        """
        s, i = self.s, 0
        while i < len(s):
            c = s[i]
            if (past := self.skipped(i)) is not None:
                i = past
            elif c == "\n":
                i = self.line_end(i)
            elif c in ")}":  # unbalanced: a case pattern's end
                self.out.append(["op", ";"])
                self.fresh = True
                i += 1
            elif (past := self.arith(i)) is not None:
                i = past
            elif c in "({":
                i = self.bracketed(i, c)
            elif self.calls(i, c):
                self.called = c + " "
                i += 1
            elif sep := next(
                (
                    (t, op)
                    for t, op in _SEPARATORS
                    if s.startswith(t, i) and not (t == "&" and s.startswith("&>", i))
                ),
                None,
            ):
                self.out.append(["op", sep[1]])
                self.fresh, self.called = True, ""
                i += len(sep[0])
            elif m := _REDIRECT.match(s, i):
                i = self.redirected(i, m)
            else:
                i = self.plain_word(i)
        return self.out

    def skipped(self, i: int) -> int | None:
        """Return the index past the space, line continuation or comment at `i`; None if none."""
        s, c = self.s, self.s[i]
        if c in _SPACE:
            return i + 1
        if c == self.escape and s[i + 1 : i + 2] == "\n":  # a line continuation
            return i + 2
        if c == "#":  # a comment, to the end of the line
            j = s.find("\n", i)
            return len(s) if j < 0 else j
        return None

    def line_end(self, i: int) -> int:
        """Take the line break at `i`, each heredoc begun on its line reading its body after it.

        Returns the index past the last body read, or past the line break.
        """
        for tok in self.pending:  # `<<\EOF` ends at EOF
            tok[3], i = _heredoc_body(self.s, i + 1, tok[2].value.replace("\\", ""))
        self.pending = []
        out = self.out
        if not (out and out[-1][0] == "op" and out[-1][1] in ("|", "&&", "||")):
            out.append(["op", ";"])
        self.fresh = True
        return i + 1

    def arith(self, i: int) -> int | None:
        """Return the index past bash arithmetic at `i`; None if none.

        `for((` and `if((` written with no space are a keyword's word; `(( ))` at a statement's
        start or after `for` is arithmetic, the commands substituted in it read.
        """
        if self.ps:
            return None
        s, out = self.s, self.out
        if self.fresh and (m := _KEYWORD_ARITH.match(s, i)):
            out.append(["w", _Word(m.group(0), m.group(0), [])])
            return m.end()
        if (
            s.startswith("((", i)
            and (self.fresh or (out[-1][0] == "w" and out[-1][1].value == "for"))
            and (k := self.arith_end(i)) is not None
        ):
            out.append(["arith", self.substituted(s[i + 2 : k])])
            self.fresh = False
            return k + 2
        return None

    def bracketed(self, i: int, c: str) -> int:
        """Take the ( ) or { } opened by `c` at `i`; return the index past it.

        At a statement's start it is a group (a ( ) subshell, a { } block); inside a statement
        it is part of a word (`a=(x y)`, `.Kill()`).
        """
        s = self.s
        j = self.close(i + 1, c, ")" if c == "(" else "}")
        inner, after = s[i + 1 : j], s[j + 1 : j + 2]
        if self.fresh and not self.called and (not after or after in _WORD_END):
            self.out.append(["group", inner])
            return j + 1
        rest = self.word(j + 1)
        self.out.append(
            [
                "w",
                _Word(
                    s[i : j + 1] + rest.value,
                    self.called + s[i : j + 1] + rest.raw,
                    [inner, *rest.nested],
                ),
            ]
        )
        self.fresh, self.called = False, ""
        return j + 1 + len(rest.raw)

    def calls(self, i: int, c: str) -> bool:
        r"""Whether `c` at `i` is PowerShell's call or dot-source operator.

        As in `& "C:\x y\gh" pr`, `$r = & $gh` and `. $f`: at a statement's start, or after an
        assignment to a variable.
        """
        s, out = self.s, self.out
        return (
            self.ps
            and (c == "&" and s[i + 1 : i + 2] != "&" or c == "." and s[i + 1 : i + 2] in _SPACE)
            and (
                self.fresh
                or [t[0] for t in out[-2:]] == ["w", "w"]
                and out[-1][1].value == "="
                and out[-2][1].value.startswith("$")
            )
        )

    def redirected(self, i: int, m: re.Match[str]) -> int:
        """Take the redirection `m` at `i` with its target word; return the index past it.

        A heredoc's body is read at its line's end (line_end); `<( )` or `>( )` is a process
        substitution, a word.
        """
        s = self.s
        op, j = m.group(0), m.end()
        if op in ("<", ">") and s[j : j + 1] == "(":
            k = self.close(j + 1)
            self.out.append(["w", _Word(s[i : k + 1], s[i : k + 1], [s[j + 1 : k]])])
            self.fresh = False
            return k + 1
        while j < len(s) and s[j] in _SPACE:
            j += 1
        target = self.word(j)
        tok = ["redir", op, target, None]
        self.out.append(tok)
        if op in ("<<", "<<-"):
            self.pending.append(tok)
        self.fresh = False
        return j + len(target.raw)

    def plain_word(self, i: int) -> int:
        """Take the word at `i`, at least one character; return the index past it.

        One written `& word` or `. word` is a program, not a printed string. After `until`,
        `time` and the like a ( ) or { } still opens a group (`until { ...; }`, `time ( ... )`).
        """
        w = self.word(i)
        past = i + max(len(w.raw), 1)
        if self.called:
            w, self.called = _Word(w.value, self.called + w.raw, w.nested), ""
        self.out.append(["w", w])
        self.fresh = self.fresh and w.raw in _GROUP_PREFIX
        return past


# ── statements ───────────────────────────────────────────────────────────────────────────────
_KEYWORDS = frozenset(
    {"if", "then", "elif", "else", "do", "while", "until", "!", "fi", "done", "esac"}
)
#: words after which a ( ) or { } still opens a group
_GROUP_PREFIX = _KEYWORDS | {"time"}
_ASSIGNMENT = re.compile(r"^(?:\$env:)?[A-Za-z_]\w*\+?=", re.I)
#: programs that run the command they are given, and their options that take a separate value
_WRAPPERS = {
    "env": {"-u", "--unset", "-C", "--chdir", "-S", "--split-string"},
    "time": {"-f", "--format", "-o", "--output"},
    "nice": {"-n", "--adjustment"},
    "nohup": set(),
    "stdbuf": {"-i", "-o", "-e"},
    "sudo": {"-u", "-g", "-h", "-p", "-C", "-D", "-U", "-r", "-t"},
    "xargs": {
        "-I",
        "-n",
        "-P",
        "-L",
        "-s",
        "-d",
        "-E",
        "-a",
        "--max-args",
        "--max-procs",
        "--delimiter",
    },
    "timeout": {"-s", "--signal", "-k", "--kill-after"},
    "command": set(),
    "exec": {"-a"},
    "call": set(),
    "wsl": {"-d", "--distribution", "-u", "--user", "--cd"},
}
#: project runners whose `run` runs the command after it (`uv run python ...`), and their options
#: that take a separate value
_RUNNERS = {
    "uv": {
        "--with",
        "--with-editable",
        "--with-requirements",
        "-p",
        "--python",
        "--project",
        "--directory",
        "--package",
        "--extra",
        "--group",
        "--only-group",
        "--no-group",
        "--env-file",
        "--index",
        "--default-index",
        "-i",
        "--index-url",
        "--extra-index-url",
        "-f",
        "--find-links",
        "--python-platform",
        "--config-file",
        "--cache-dir",
        "--color",
        "--exclude-newer",
        "--resolution",
        "--prerelease",
        "--link-mode",
        "-C",
        "--config-setting",
        "--keyring-provider",
        "--allow-insecure-host",
        "--python-preference",
        "--index-strategy",
        "-P",
        "--upgrade-package",
        "--refresh-package",
        "--reinstall-package",
        "--no-binary-package",
        "--no-build-package",
        "--exclude-newer-package",
    },
    "poetry": {"-C", "--directory", "-P", "--project"},
    "pipenv": set(),
    "pdm": {"-p", "--project"},
    "hatch": set(),
}
#: builtins whose VAR=val arguments set the environment
_EXPORTS = frozenset({"export", "declare", "typeset", "readonly", "local"})
#: what a python program can hand a shell: os.system / os.popen / subprocess's runners
_PY_SHELL_CALLS = frozenset(
    {
        "system",
        "popen",
        "run",
        "call",
        "check_call",
        "check_output",
        "Popen",
        "getoutput",
        "getstatusoutput",
    }
)
PYTHON = re.compile(r"python[\d.]*w?|py")
_CD = frozenset({"cd", "pushd", "chdir", "set-location", "push-location", "sl"})
_SH = frozenset({"bash", "sh", "zsh", "dash", "ksh"})
PWSH = frozenset({"pwsh", "powershell"})
#: PowerShell's command that runs the text it is given
IEX = frozenset({"iex", "invoke-expression"})


def pwsh_option(args, name: str) -> int | None:
    """Return the index of PowerShell option `name` among `args`, or None when it is absent.

    The option may be spelled as any prefix of it (`-c`, `-com`, `-Command`).
    """
    return next((i for i, a in enumerate(args) if len(a) > 1 and name.startswith(a.lower())), None)


def operands(args) -> list[str]:
    """Return every word of `args` that may name a path, the flags left out.

    A flag's value given in the same word is kept: PowerShell's `-Path:data\\ed.db` and a long
    option's `--target-directory=data`.
    """
    out: list[str] = []
    for word in args:
        if word.startswith("--"):
            value = word.partition("=")[2]
        elif word.startswith("-"):
            value = word.partition(":")[2]
        else:
            value = word
        if value:
            out.append(value)
    return out


_SH_COMMAND = re.compile(r"-[A-Za-z]*c[A-Za-z]*")
#: a shell's option that reads its commands from stdin, and its options that take a value (`-o`
#: alone or last in a combined flag, `-eo pipefail`)
_SH_STDIN = re.compile(r"-[A-Za-z]*s[A-Za-z]*")
_SH_VALUED = re.compile(r"[-+][A-Za-z]*[oO]|--rcfile|--init-file")
_PRINTERS = frozenset({"echo", "printf", "write-output"})
_EXEC = frozenset({"-exec", "-execdir", "-ok", "-okdir"})


def _read(s: str, ctx: dict, upstream: Statement | None) -> list[Statement]:
    """Return the statements of `s`.

    `ctx` holds the directory in effect, the last statement read (the input of a pipe that follows
    a group) and whether `s` is PowerShell.
    """
    out: list[Statement] = []
    words: list[_Word] = []
    redirs: list[list] = []
    for tok in _Lexer(s, ctx["ps"]).tokens():
        if tok[0] == "w":
            words.append(tok[1])
        elif tok[0] == "redir":
            redirs.append(tok)
        elif tok[0] == "group":  # a subshell: a cd inside it stays inside it
            inner = _read(tok[1], {**ctx, "last": None}, upstream)
            out += inner
            ctx["last"] = inner[-1] if inner else ctx["last"]
        elif tok[0] == "arith":  # runs no program; its substitutions run
            for text in tok[1]:
                out += _nested(text, ctx)
        else:
            out += _statement(words, redirs, ctx, upstream)
            upstream = ctx["last"] if tok[1] == "|" else None
            words, redirs = [], []
    out += _statement(words, redirs, ctx, upstream)
    return out


def _nested(text: str, ctx: dict, ps: bool | None = None) -> list[Statement]:
    return _read(
        text, {"cwd": ctx["cwd"], "last": None, "ps": ctx["ps"] if ps is None else ps}, None
    )


def _statement(
    words: list[_Word], redirs: list[list], ctx: dict, upstream: Statement | None
) -> list[Statement]:
    out: list[Statement] = []
    for w in [*words, *(r[2] for r in redirs)]:
        for text in w.nested:
            out += _nested(text, ctx)
    heredoc = next((r[3] or "" for r in redirs if r[1] in ("<<", "<<-")), None)
    kept = [r for r in redirs if r[1] not in ("<<", "<<-")]
    redirects = tuple((r[1], r[2].value) for r in kept)
    raws = [w.raw for w in words]
    if any(
        w.bash is not None for w in [*words, *(r[2] for r in kept)]
    ):  # bash's reading too, its cd kept to itself
        out += _command(
            [w.as_bash for w in words],
            raws,
            tuple((r[1], r[2].as_bash) for r in kept),
            heredoc,
            {**ctx},
            upstream,
        )
    return out + _command([w.value for w in words], raws, redirects, heredoc, ctx, upstream)


def _skip_options(vals: list[str], i: int, takes) -> int:
    """Return the index past the options starting at `i`, those in `takes` with their value."""
    while i < len(vals) and vals[i].startswith("-") and vals[i] != "-":
        if vals[i] == "--":
            return i + 1
        i += 2 if vals[i] in takes else 1
    return i


def _skip_wrapper(vals: list[str], i: int) -> int | None:
    """Return the index past wrapper `vals[i]` and its options.

    Timeout's duration is passed too, and a runner's options on both sides of its `run`; None for
    a runner whose subcommand is not `run`.
    """
    name = program_name(vals[i])
    if name in _RUNNERS:
        j = _skip_options(vals, i + 1, _RUNNERS[name])
        return _skip_options(vals, j + 1, _RUNNERS[name]) if vals[j : j + 1] == ["run"] else None
    i = _skip_options(vals, i + 1, _WRAPPERS[name])
    return i + 1 if name == "timeout" else i


def _env_split(vals: list[str], i: int) -> int | None:
    """Return the index of the -S of an `env -S 'cmd args'` at `vals[i]`, or None."""
    if i >= len(vals) or program_name(vals[i]) != "env":
        return None
    return next((j for j in range(i + 1, len(vals)) if vals[j] in ("-S", "--split-string")), None)


def _prefix(vals: list[str]) -> tuple[int, list[str]]:
    """Return the index of the program in `vals` and the assignments written before it.

    Passed over: keywords, VAR=val and PowerShell `$x =` assignments, export and its options, and
    wrappers with their options. An `env -S` is not passed: its string is the command.
    """
    env: list[str] = []
    i = 0
    while i < len(vals):
        if vals[i] in _KEYWORDS:
            i += 1
        elif _ASSIGNMENT.match(vals[i]):
            env.append(vals[i])
            i += 1
        elif vals[i].startswith("$") and vals[i + 1 : i + 2] == ["="]:  # PowerShell `$x = <cmd>`
            env.append(vals[i] + "=")
            i += 2
        elif vals[i] in _EXPORTS:
            i += 1
            while i < len(vals) and vals[i].startswith("-"):
                i += 1
        elif (
            (program_name(vals[i]) in _WRAPPERS or program_name(vals[i]) in _RUNNERS)
            and _env_split(vals, i) is None
            and (past := _skip_wrapper(vals, i)) is not None
        ):
            i = past
        else:
            break
    return i, env


def _command(
    vals: list[str],
    raws: list[str],
    redirects: tuple,
    heredoc: str | None,
    ctx: dict,
    upstream: Statement | None,
) -> list[Statement]:
    i, env = _prefix(vals)
    if (split := _env_split(vals, i)) is not None:
        return _nested(" ".join(vals[split + 1 :]), ctx)  # env -S 'cmd args'
    vals, raws = vals[i:], raws[i:]
    if not (vals or env or redirects or heredoc is not None):
        return []
    st = Statement(
        tuple(vals), tuple(raws), redirects, heredoc, tuple(env), ctx["cwd"], upstream, ctx["ps"]
    )
    if vals and program_name(vals[0]) in _CD:
        target = next((v for v in vals[1:] if v.lower() != "/d" and not v.startswith("-")), "")
        ctx["cwd"] = _join_dir(ctx["cwd"], target) if target else ctx["cwd"]
        return [st]
    out: list[Statement] = []
    for script, ps in _scripts(st):
        out += _nested(script, ctx, ps)
    out += _exec_commands(st, ctx)
    ctx["last"] = st
    return [*out, st]


def _scripts(st: Statement) -> list[tuple[str, bool]]:
    """Return the command strings `st` hands a shell to run, each with whether it is PowerShell."""
    name, args = st.program, list(st.words[1:])
    if name == "eval":
        return [(" ".join(args), False)]
    if name in IEX:
        return [(" ".join(args) if args else st.stdin or "", True)]
    if PYTHON.fullmatch(name):
        return [(script, False) for c in python_code(st) for script in _python_shell_commands(c)]
    if name == "cmd":  # its command is what follows its first /c or /k (// in Git Bash), if any
        # read as PowerShell reads a line: in cmd, as there, a backslash is a path's, not an escape
        flags = [i for i, a in enumerate(args) if a.lower() in ("/c", "/k", "//c", "//k")]
        return [(" ".join(args[i + 1 :]), True) for i in flags[:1]]
    ps = name in PWSH
    if name in _SH:
        k = next((i for i, a in enumerate(args) if _SH_COMMAND.fullmatch(a)), None)
        if k is not None:
            return [(a, False) for a in args[k + 1 : k + 2]]
    elif ps:
        k = _pwsh_command(args)
        if k is not None and args[k + 1 : k + 2] != ["-"]:
            return [(" ".join(args[k + 1 :]), True)]
    else:
        return []
    return [(st.stdin, ps)] if st.stdin is not None and reads_stdin(st) else []


#: python options that read no program (versions, help, the py launcher's listings)
_PY_INFO = frozenset(
    {"-V", "-VV", "--version", "-h", "--help", "-0", "-0p", "--list", "--list-paths"}
)
#: python options whose next argument is their value, not a script
_PY_VALUE_OPTIONS = frozenset({"-W", "-X"})
#: node options whose next argument is their value, not a script
_NODE_VALUE_OPTIONS = frozenset(
    {
        "-r",
        "--require",
        "--import",
        "--loader",
        "--experimental-loader",
        "-C",
        "--conditions",
        "--input-type",
    }
)
#: a script file that is stdin
_STDIN_FILES = ("-", "/dev/stdin")


def _pwsh_command(args) -> int | None:
    """Return the index of pwsh's command-string option.

    The option is -Command (any prefix) or -CommandWithArgs / -cwa.
    """
    k = pwsh_option(args, "-command")
    return (
        k
        if k is not None
        else next(
            (
                i
                for i, a in enumerate(args)
                if a.lower() == "-cwa"
                # a prefix no longer than -command is -Command's, found above
                or (len(a) > len("-command") and "-commandwithargs".startswith(a.lower()))
            ),
            None,
        )
    )


def python_code(st: Statement) -> list[str]:
    """Return the program text a python statement runs.

    That is its -c code (`-c code`, `-ccode`, `-Ic code`), or the stdin text it reads as its
    program.
    """
    args, i = list(st.words[1:]), 0
    while i < len(args):
        a = args[i]
        if re.fullmatch(r"-[A-Za-z]*c", a):
            return args[i + 1 : i + 2]
        if a.startswith("-c"):
            return [a[2:]]
        if a.startswith("-m") or not a.startswith("-"):
            break
        i += 2 if a in _PY_VALUE_OPTIONS else 1
    return [st.stdin] if st.stdin is not None and reads_stdin(st) else []


def _python_reads_stdin(args: list[str]) -> bool:
    """Return whether python given `args` reads its program on stdin.

    It does when its options end with no -c, -m, information option or script, or with `-` /
    `/dev/stdin` as the script.
    """
    i = 0
    while i < len(args):
        a = args[i]
        if a in _STDIN_FILES:
            return True
        if a.startswith(("-c", "-m")) or a in _PY_INFO or not a.startswith("-"):
            return False
        i += 2 if a in _PY_VALUE_OPTIONS else 1
    return True


def _sh_reads_stdin(args: list[str]) -> bool:
    """Return whether a shell given `args` reads its commands on stdin.

    It does with no -c among its options and no script after them, a script `-` / `/dev/stdin`,
    or an -s among its options.
    """
    j = 0  # past the options: `-x`, `+x` (off), `-o name`, `-eo name`, `--`
    while j < len(args) and args[j][:1] in "-+" and args[j] not in ("-", "+"):
        if args[j] == "--":
            j += 1
            break
        j += 2 if _SH_VALUED.fullmatch(args[j]) else 1
    if any(_SH_COMMAND.fullmatch(a) for a in args[:j]):
        return False
    return (
        j >= len(args) or args[j] in _STDIN_FILES or any(_SH_STDIN.fullmatch(a) for a in args[:j])
    )


def reads_stdin(st: Statement) -> bool:
    """Return whether a shell, cmd, PowerShell, python or node statement reads its program on stdin.

    It does with no command string (-c, /c, -Command, -e) and no script file, or `-` /
    `/dev/stdin` in its place.
    """
    name, args = st.program, list(st.words[1:])
    if PYTHON.fullmatch(name):
        return _python_reads_stdin(args)
    if name in _SH:
        return _sh_reads_stdin(args)
    if name == "cmd":
        return not any(a.lower() in ("/c", "/k", "//c", "//k") for a in args)
    if name in PWSH:
        k = _pwsh_command(args)
        if k is not None:
            return args[k + 1 : k + 2] in ([], ["-"])
        f = pwsh_option(args, "-file")
        return (
            args[f + 1 : f + 2] in ([], ["-"])
            if f is not None
            else all(a.startswith("-") for a in args)
        )
    if name == "node":
        if any(a.split("=")[0] in ("-e", "--eval", "-p", "--print") for a in args):
            return False
        j = _skip_options(args, 0, _NODE_VALUE_OPTIONS)
        return j >= len(args) or args[j] in _STDIN_FILES
    return False


def unseen(st: Statement) -> str:
    """Return what this reader cannot see into in `st`, or "".

    That is a program built at run time (a `$` or substitution anywhere in a bash program word:
    `$cmd`, `./$cmd`, `g$(echo h)`; in PowerShell `& $x`, `. $x`, `& (...)`, where a bare `$x...`
    is an expression, or a script block made from text), text piped into a shell, cmd or node
    (python has its own ban), a PowerShell -EncodedCommand, Invoke-Expression. The guards refuse a
    statement this names.
    """
    if not st.words:  # an assignment or a redirect alone runs no program
        return ""
    name, args, first = st.program, st.words[1:], st.words[0]
    if name in IEX:
        return "Invoke-Expression runs text"
    if name in PWSH and (
        pwsh_option(args, "-encodedcommand") is not None or "-ec" in (a.lower() for a in args)
    ):
        return "-EncodedCommand"
    called = st.raw[0].startswith(
        ("& ", ". ")
    )  # PowerShell's call or dot-source operator, as written
    if called and first.startswith(("$", "(")):
        return f"the program is built at run time ({first})"
    if not called and not st.powershell and ("$" in first or "`" in first):
        return f"the program is built at run time ({first})"
    if st.powershell and any(
        t in r.lower()
        for r in st.raw
        if r[:1] not in "\"'@"
        for t in ("[scriptblock]::create", ".invokescript(")
    ):
        return "a script block made from text"
    if st.upstream is not None and not PYTHON.fullmatch(name) and reads_stdin(st):
        return f"text piped into {name}"
    return ""


def _python_tree(code: str) -> ast.Module | None:
    """Return python source parsed; None when Python could not compile it either.

    Code that does not compile runs nothing. The causes are a syntax error, a null byte or an
    unencodable character (ValueError), or nesting too deep for the parser (MemoryError,
    RecursionError).
    """
    try:
        return ast.parse(code)
    except (SyntaxError, ValueError, MemoryError, RecursionError) as e:
        log.warning("shell_parse: python code that does not compile runs nothing: %r", e)
        return None


def python_calls(code: str) -> list[ast.Call]:
    """Return every call python source makes; none when it does not compile."""
    tree = _python_tree(code)
    return [n for n in ast.walk(tree) if isinstance(n, ast.Call)] if tree else []


def python_strings(code: str) -> list[str]:
    """Return every string constant python source holds; none when it does not compile."""
    tree = _python_tree(code)
    return (
        [
            n.value
            for n in ast.walk(tree)
            if isinstance(n, ast.Constant) and isinstance(n.value, str)
        ]
        if tree
        else []
    )


def _python_shell_commands(code: str) -> list[str]:
    """Return the literal commands a python program hands a shell.

    For example `os.system('git reset --hard')` or `subprocess.run(['git', 'reset', '--hard'])`;
    code that does not parse runs nothing.
    """
    out = []
    for n in python_calls(code):
        if not n.args:
            continue
        f = n.func  # the name called: os.system -> system, run -> run; a call of a call has none
        called = (
            f.attr if isinstance(f, ast.Attribute) else f.id if isinstance(f, ast.Name) else None
        )
        if called not in _PY_SHELL_CALLS:
            continue
        arg = n.args[0]
        if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
            out.append(arg.value)
        elif isinstance(arg, ast.List | ast.Tuple) and all(
            isinstance(e, ast.Constant) and isinstance(e.value, str) for e in arg.elts
        ):
            out.append(shlex.join(e.value for e in arg.elts))  # an argv list: each element one word
    return out


def _exec_commands(st: Statement, ctx: dict) -> list[Statement]:
    """Return the commands find runs with -exec / -execdir / -ok / -okdir, each up to `;` or `+`."""
    if st.program != "find":
        return []
    out: list[Statement] = []
    w, r = st.words, st.raw
    for i, a in enumerate(w):
        if a in _EXEC:
            j = next((k for k in range(i + 1, len(w)) if w[k] in (";", "+")), len(w))
            out += _command(
                list(w[i + 1 : j]), list(r[i + 1 : j]), (), None, {**ctx, "last": None}, None
            )
    return out


# ── git ──────────────────────────────────────────────────────────────────────────────────────
#: git's global options that take a separate value
_GIT_GLOBAL_WITH_ARG = frozenset(
    {
        "-C",
        "-c",
        "--git-dir",
        "--work-tree",
        "--namespace",
        "--super-prefix",
        "--exec-path",
        "--config-env",
    }
)


def git_parts(words) -> tuple[list[str], str, list[str]]:
    """Return (global options, subcommand, its arguments) of a git statement's words.

    `-C <path>` takes a separate value; ([], "", []) when the words run no git subcommand.
    """
    if not words or program_name(words[0]) != "git":
        return [], "", []
    rest = list(words[1:])
    i = 0
    while i < len(rest) and rest[i].startswith("-"):
        i += 2 if rest[i] in _GIT_GLOBAL_WITH_ARG else 1
    return (rest[:i], rest[i], rest[i + 1 :]) if i < len(rest) else ([], "", [])


def git_subcommand(words) -> tuple[str, list[str]]:
    """(subcommand, its arguments) of a git statement's words; ("", []) when there is none."""
    _globals, sub, args = git_parts(words)
    return sub, args


def git_repo(st: Statement) -> str:
    """Return the repository a git statement acts on, as git itself finds it.

    Every `-C` moves the folder, each relative to the one before (git's own rule). Then a
    `--git-dir` or `--work-tree`, or the `GIT_DIR` or `GIT_WORK_TREE` the statement sets, names the
    repository, read from that folder.
    """
    g, where, target = git_parts(st.words)[0], st.cwd, ""
    for i, a in enumerate(g):
        name, eq, val = a.partition("=")
        value = val if eq else (g[i + 1] if i + 1 < len(g) else "")
        if name == "-C":
            where = _join_dir(where, value)
        elif name in ("--git-dir", "--work-tree") and not target:
            target = value
    for assignment in st.env:
        name, _, val = assignment.partition("=")
        if name.upper() in ("GIT_DIR", "GIT_WORK_TREE") and not target:
            target = val.strip("\"'")
    return repo_root_of((target and _join_dir(where, target)) or where)
