"""PreToolUse guard for the two things git cannot refuse by itself.

  * LIVE-CHECKOUT PROTECTION: the production primary (`EdWebConsole`, `.git` a directory)
    is `main == origin/main` and never edited in place. An Edit/Write of any file inside it,
    a shell write (`cp`/`sed -i`/`tee`/redirect) into it, a linked worktree reaching into it,
    and any git verb that moves it off main are refused at the moment of the command.
  * MAIN REF: main is the branch the production checkout runs, and every checkout of the
    repository shares it, so a git command that writes `refs/heads/main` is refused from ANY
    checkout (`update-ref`, `branch -f/-d/-D/-m/-M/-c/-C` naming main, a fetch refspec into
    main, a local `push . X:main`). main moves only by a PR merged on GitHub, then
    `git pull --ff-only` in production. A push to GitHub's main is refused by GitHub: main's
    branch protection requires a pull request, administrators included.
  * TREE-DESTRUCTIVE GIT (`operating_process_lock.reset_guard_violations`, the ONE owner):
    `reset --hard`, `checkout -- <path>`, `clean -f`, `push --force` and every `stash` but
    `stash list` on any target, and the reset/restore class on product paths.
  * PIPED COMMITS: `git commit | tail` reports the filter's exit code and hides a
    failed hook; refused before it runs.

Exit 2 BLOCKS. No env kill-switch. No Stop path. Reads nothing but the payload.
"""

from __future__ import annotations

import json
import logging
import re
import sys
from pathlib import Path

import tools.operating_process_lock as opl
from tools.hook_chain import (  # the ONE roster of each class
    BASH_TOOLS,
    MUTATING_TOOLS,
    runs_no_command,
)
from tools.pretooluse_guard import holds_checkout, live_file, session_checkout
from tools.shell_parse import (  # the ONE shell reader
    Statement,
    _join_dir,
    git_repo,
    git_subcommand,
    normalize_repo,
    operands,
    read,
)

REPO = Path(__file__).resolve().parent.parent
log = logging.getLogger("process_lock_guard")

#: The file-mutating tool class is decided ONCE (tools.hook_chain.MUTATING_TOOLS, Cursor's
#: StrReplace/Delete included) and imported here; no private copy.
_EDIT_TOOLS = MUTATING_TOOLS


#: Keys across the two continua that carry an edit target path.
_EDIT_TARGET_KEYS = ("file_path", "notebook_path", "path")


def _primary_worktree_root(repo: Path) -> Path | None:
    """Return the PRIMARY working tree root when `repo` is a LINKED worktree.

    None when `repo` IS the primary (its .git is a directory) or the layout is unreadable.

    Pure file logic, no subprocess: a linked worktree's `.git` is a FILE reading
    `gitdir: <primary>/.git/worktrees/<name>`; the primary root is the path above `.git`.
    """
    dotgit = repo / ".git"
    if not dotgit.is_file():
        return None
    try:
        text = dotgit.read_text(encoding="utf-8", errors="replace")
    except OSError as e:  # unreadable: the checkout is taken as production itself, refusing more
        log.warning("process_lock_guard: %s cannot be read: %r", dotgit, e)
        return None
    m = re.search(r"^gitdir:\s*(.+?)\s*$", text, re.M)
    if not m:
        return None
    gitdir = Path(m.group(1))
    # <primary>/.git/worktrees/<name> -> <primary>
    for parent in gitdir.parents:
        if parent.name == ".git":
            return parent.parent
    return None


#: Git subcommands that move HEAD, create/re-point/delete a branch, or write history in the
#: checkout they run against. On the production primary these are refused; reads, fetch, the
#: fast-forward-to-origin/main update, and return-to-main are allowed (_prod_forbidden_git_reason).
#: git subcommands that write the checkout's tree or index without moving HEAD
_PROD_TREE_WRITERS = ("apply", "rm", "mv", "read-tree", "checkout-index", "update-index")
#: `git apply` options that only read the patch against the tree
_APPLY_READS = frozenset({"--check", "--stat", "--numstat", "--summary"})
_PROD_MOVE_SUBCOMMANDS = frozenset(
    {
        "commit",
        "reset",
        "rebase",
        "cherry-pick",
        "revert",
        "am",
        "merge",
        "pull",
        "checkout",
        "switch",
        "branch",
        *_PROD_TREE_WRITERS,
    }
)
#: `git branch` listings that read, aimed at production: `--list` (`-l`) and `--contains`
_BRANCH_LISTING = frozenset({"-l", "--list", "--contains"})


def _prod_forbidden_git_reason(words: tuple[str, ...]) -> str | None:
    """Return WHY a git statement is forbidden on the production primary, or None if allowed.

    The statement is one already known to TARGET the production primary; None means it is an
    allowed production operation (its subcommand and arguments classified). ALLOWED on
    production: reads/fetch; `git merge|pull --ff-only origin/main` (the merge-then-fast-forward
    update, invariant #5); `git checkout|switch main` (return to main); `git checkout -- <path>`
    file-restore (left to the destructive-git rail).
    """
    sub, args = git_subcommand(words)
    if not sub:
        return None
    if sub not in _PROD_MOVE_SUBCOMMANDS:
        return None  # status/log/diff/show/add/fetch/worktree/stash/... allowed
    if sub in ("checkout", "switch"):
        if "--" in args:
            return None  # file-restore, not a branch move
        creates = any(a in ("-b", "-B", "-c", "-C") for a in args)
        refs = [a for a in args if not a.startswith("-")]
        if not creates and refs == ["main"]:
            return None  # return-to-main recovery is sanctioned
        if creates:
            return f"`git {sub} -b` creates/moves onto a new branch"
        return f"`git {sub} {refs[0] if refs else ''}`".rstrip() + " moves the checkout off main"
    if sub in ("merge", "pull"):
        ff = "--ff-only" in args
        refs = [a for a in args if not a.startswith("-")]
        if ff and refs in ([], ["origin/main"], ["origin", "main"]):
            return None  # the fast-forward-to-origin/main production update
        return f"`git {sub}` (only `--ff-only origin/main` is allowed on production)"
    if sub == "branch":
        mutating = any(
            a
            in (
                "-m",
                "-M",
                "-c",
                "-C",
                "-d",
                "-D",
                "-f",
                "--force",
                "--move",
                "--copy",
                "--delete",
                "--edit-description",
            )
            for a in args
        )
        lists = any(
            a.split("=")[0] in _BRANCH_LISTING for a in args
        )  # a pattern or a commit, not a name
        creates = not lists and any(not a.startswith("-") for a in args)
        return "`git branch` creates/moves/deletes a branch" if (mutating or creates) else None
    if sub in _PROD_TREE_WRITERS:
        if sub == "apply" and _APPLY_READS & set(args) and "--apply" not in args:
            return None  # reads the patch against the tree, writes nothing
        return f"`git {sub}` writes the checkout's files or index"
    return f"`git {sub}` writes history / moves HEAD in the checkout"


def prod_checkout_git_move_violations(statements: list[Statement]) -> list[str]:
    """PREVENT an assigned agent MOVING or committing to the PRODUCTION checkout.

    It prevents, not merely detects (live-checkout invariant #1/#4). The production checkout is
    the PRIMARY working tree of this repo (its `.git` is a directory; linked dev worktrees have a
    `.git` FILE).

    EVERY git invocation in a chained command is judged independently against the production
    primary: a harmless leading `git status` (or a `git -C <dev-worktree>`) cannot launder a
    later checkout/switch/branch/commit/merge/reset aimed at the primary. A verb that would move
    HEAD off main, create/re-point a branch, or write history in the primary BLOCKs; dev
    worktrees are unconstrained. Refused at the moment of the command. Not subject-disableable.
    """
    primary = _primary_worktree_root(REPO) or REPO
    primary_norm = normalize_repo(primary)
    out: list[str] = []
    for st in statements:
        reason = _prod_forbidden_git_reason(st.words)
        if reason and git_repo(st) == primary_norm:  # a git aimed at a dev worktree is not refused
            out.append(
                f"PROD_CHECKOUT_LOCK (live-checkout invariant): {reason} in the "
                f"PRODUCTION checkout {primary}. That checkout is production ONLY — always "
                f"main == origin/main. Do this in the separate dev worktree and land via PR; "
                f"production updates by fast-forward to origin/main. See "
                f"AGENTS.md."
            )
    return out


_MAIN_REFS = (
    "main",
    "heads/main",
    "refs/heads/main",
)  # git resolves a destination `heads/main` to refs/heads/main
_BRANCH_WRITE_FLAGS = frozenset(
    {"-f", "--force", "-d", "-D", "--delete", "-m", "-M", "--move", "-c", "-C", "--copy"}
)


#: the remote-tracking ref production fast-forwards to: written only from GitHub's main
_ORIGIN_MAIN = ("refs/remotes/origin/main", "remotes/origin/main", "origin/main")


def _update_ref_target(args: list[str]) -> str:
    """The ref an update-ref writes or deletes: its first operand, past `-m <reason>`."""
    operands = [
        a for i, a in enumerate(args) if not a.startswith("-") and args[i - 1 : i] != ["-m"]
    ]
    return operands[0] if operands else ""


def _refspec_writes_main(refspec: str) -> bool:
    """Whether a fetch or local push refspec writes main, or writes origin/main from another ref."""
    src, _, dest = refspec.partition(":")
    return dest in _MAIN_REFS or (
        dest in _ORIGIN_MAIN and src.lstrip("+") not in ("main", "heads/main", "refs/heads/main")
    )


def _writes_main(words: tuple[str, ...]) -> bool:
    """One git statement writes refs/heads/main, or makes origin/main name another branch."""
    sub, args = git_subcommand(words)
    refs = [a for a in args if not a.startswith("-")]
    if sub == "update-ref":
        return _update_ref_target(args) in ("refs/heads/main", *_ORIGIN_MAIN)
    if sub == "branch":
        return any(a in _BRANCH_WRITE_FLAGS for a in args) and any(r in _MAIN_REFS for r in refs)
    if sub in ("fetch", "push"):
        if sub == "push" and refs[:1] != ["."]:
            return False  # a push to GitHub: its branch protection refuses one to main
        return any(_refspec_writes_main(r) for r in refs[1:] if ":" in r)
    return False


def main_ref_write_violations(statements: list[Statement]) -> list[str]:
    """Return the refusal of a git command that writes refs/heads/main, from any checkout.

    Every checkout shares the branch the production checkout runs, so the checkout a command runs
    in cannot protect it.
    """
    return [
        f"MAIN_REF_LOCK: `{st.text}` writes refs/heads/main, the branch the production "
        f"checkout runs, or points origin/main, what it fast-forwards to, at another branch. "
        f"main moves only by a PR merged on GitHub, then `git pull --ff-only` in production."
        for st in statements
        if _writes_main(st.words)
    ]


def production_checkout_edit_violations(
    tool_input: dict, repo: Path = REPO, cwd: str = ""
) -> list[str]:
    """Return the refusal of an Edit or Write whose target belongs to the production checkout.

    The production checkout is the live one. From a linked worktree, the session's own
    (`session_checkout` of the payload's `cwd`, whichever checkout's hooks run): any file inside
    the production checkout that is not under that worktree's root (a worktree nested at
    `<primary>/.claude/worktrees/<name>` owns its files). From the production checkout itself: any
    of its files (`live_file`). The topology is file logic only (`_primary_worktree_root`); a
    target that cannot be placed raises, and hook_chain refuses the event.
    """
    primary = _primary_worktree_root(repo) or repo
    own = session_checkout(cwd, primary, repo)
    out: list[str] = []
    for key in _EDIT_TARGET_KEYS:
        raw = tool_input.get(key)
        if not raw or not isinstance(raw, str):
            continue
        resolved = live_file(raw, repo, primary, own)
        if resolved is not None:
            out.append(
                f"PROD_CHECKOUT_EDIT: {resolved} belongs to the PRODUCTION checkout {primary}, the "
                f"live one. Make the change in a dev worktree and land it by PR. See AGENTS.md."
            )
    return out


def _shell_write_dest_paths(st: Statement) -> list[str]:
    """Return the destination file operand(s) a shell statement WRITES.

    They include a `>` / `>>` redirect on ANY command (e.g. `printf x > static/index.html`,
    `echo x > static/app.js`), PLUS the material file-mutating verbs
    cp/mv/install/rsync/ln/tee/sed -i/perl -i/truncate/dd of=; what it deletes or moves away is
    `_shell_removed_paths`. The caller keeps those inside the production primary; an in-place
    edit there is refused whichever of its operands (a sed script among them) names the file.
    """
    dests: list[str] = [t for t in st.writes if t.lower() not in _NOT_A_FILE]
    verb = st.program
    if not verb:
        return dests
    args = list(st.words[1:])
    positionals = operands(args)
    if verb in ("cp", "mv", "install", "ln"):
        # the last operand, or the directory -t names, when every operand counts (the flag may be
        # spelled in a cluster or abbreviated); a copy's sources are reads
        dests += positionals if any(map(_names_target, args)) else positionals[-1:]
    elif verb in ("rsync", "xcopy"):
        dests += positionals[-1:]  # DEST is the last operand; sources are reads
    elif verb == "robocopy":
        dests += positionals[1:2]  # robocopy SOURCE DEST [files] writes into DEST
    elif verb in ("tee", "truncate"):
        dests += positionals  # each operand is written or emptied
    elif verb in ("sed", "gsed", "perl"):
        # in-place: -i / -i.bak / a combined short flag carrying 'i' (perl -pi, sed -ni) /
        # --in-place
        if any(
            (a.startswith("-") and not a.startswith("--") and "i" in a)
            or a == "--in-place"
            or a.startswith("--in-place=")
            for a in args
        ):
            dests += positionals  # in-place edit of every file operand
    elif verb == "dd":
        dests += [a[3:] for a in args if a.startswith("of=")]
    elif verb in ("curl", "wget"):
        # a download that lands on a path is a write: curl -o FILE / --output FILE, wget -O FILE
        dests += [
            nxt
            for flag, nxt in zip(args, args[1:])
            if flag in ("-o", "--output", "-O", "--output-document")
        ]
    elif verb in ("awk", "gawk"):
        if any(a.startswith("inplace") for a in args):
            dests += positionals
    elif verb in _PS_DEST_PARAM:
        dests += _ps_write_dest_paths(st, *_PS_DEST_PARAM[verb])
    dests += _write_flag_dest_paths(args)
    return [d for d in dests if d]  # an empty name (`> ""`) is no file


#: commands that move their operands away from where they were, in bash, cmd and PowerShell
_MOVERS = frozenset({"mv", "move-item", "move", "mi"})


def _shell_removed_paths(st: Statement) -> list[str]:
    """Return every path a statement deletes, renames, empties or moves away, folders included.

    A move's destination is among them, which can only refuse more.
    """
    args = list(st.words[1:])
    positionals = operands(args)
    if st.program in _DELETERS or st.program in _MOVERS:
        return positionals
    if st.program == "rsync" and any(a.startswith("--rem") for a in args):
        return positionals[:-1]  # --remove-source-files, in any unambiguous prefix
    if st.program == "robocopy" and any(a.lower() in ("/mov", "/move") for a in args):
        return positionals[:1]
    return []


def _descends(st: Statement) -> bool:
    """Return whether a delete may descend into the folders it names.

    `rm -r` (in a cluster or `--recursive` by any prefix), Remove-Item's `-Recurse` (by any
    prefix), and cmd's `rmdir /s`, `rd /s` and `del /s`. A single-dash word with an `r` anywhere
    counts (`-Force` too), which can only refuse more.
    """
    for word in (w.lower() for w in st.words[1:]):
        name = word.lstrip("-").partition(":")[0]
        if word == "/s" or (word.startswith("--") and "recursive".startswith(name) and name):
            return True
        if word.startswith("-") and not word.startswith("--") and "r" in name:
            return True
    return False


def _names_target(word: str) -> bool:
    """Return whether `word` is cp's, mv's, install's or ln's `-t DIR` in any spelling.

    GNU's short flags combine (`-rt`), and a long option is taken by any unambiguous prefix of
    its name (`--target`, `--target-directory=DIR`); `--target-directory` is the only one of the
    four commands' long options to begin with `t`.
    """
    if word.startswith("--"):
        name = word.partition("=")[0]
        return len(name) > 2 and "--target-directory".startswith(name)
    return word.startswith("-") and "t" in word


#: the long forms of an explicit write-intent flag (a bare `-i` collides with grep/sort/pip)
_WRITE_FLAGS = frozenset({"--write", "--in-place", "--inplace", "--fix", "--apply", "--output"})


def _write_flag_dest_paths(args: list[str]) -> list[str]:
    """Return the operands an explicit write-intent flag handed to ANY command rewrites.

    For example a repo codemod invoked as `python tools/rewrite.py --write server.py`, `ruff check
    --fix server.py`, a formatter. The first such flag's inline value and the operands AFTER it
    are written; operands before it (the script being RUN) are reads.
    """
    for idx, a in enumerate(args):
        flag, _, inline = a.partition("=")
        if flag in _WRITE_FLAGS:
            operands = [t for t in args[idx + 1 :] if not t.startswith("-")]
            return [inline, *operands] if inline else operands
    return []


#: -LiteralPath and its aliases, a parameter of every cmdlet below
_PS_LITERAL = ("literalpath", "pspath", "lp")
_PS_CONTENT = (("path", *_PS_LITERAL), ())
_PS_COPY = (("destination",), ("path", *_PS_LITERAL))
#: each PowerShell write cmdlet, by its name and aliases (lower-case): the parameters, aliases
#: included, that name what it writes, then those that name the source a copy or a move reads.
#: Copy-Item and Move-Item read their first positional and write the next; Set-Content,
#: Add-Content and Out-File write their first. A write landing directly in the PRODUCTION
#: checkout never reaches a commit or CI, so this rail is its only guard; in a dev worktree ruff
#: and pytest catch a mangled write once it is committed.
_PS_DEST_PARAM = {
    "set-content": _PS_CONTENT,
    "add-content": _PS_CONTENT,
    "ac": _PS_CONTENT,
    "out-file": (("filepath", "path", *_PS_LITERAL), ()),
    "copy-item": _PS_COPY,
    "copy": _PS_COPY,
    "cpi": _PS_COPY,
    "move-item": _PS_COPY,
    "move": _PS_COPY,
    "mi": _PS_COPY,
}
#: PowerShell parameters that take a value: the word after one is that value, never a path
_PS_VALUE_PARAMS = frozenset(
    {
        "-value",
        "-encoding",
        "-filter",
        "-include",
        "-exclude",
        "-credential",
        "-stream",
        "-delimiter",
        "-width",
        "-inputobject",
        "-itemtype",
    }
)
#: commands that delete, rename or empty their operands, in bash, cmd and PowerShell
_DELETERS = frozenset(
    {
        "rm",
        "del",
        "erase",
        "rmdir",
        "rd",
        "unlink",
        "remove-item",
        "ri",
        "rename-item",
        "rni",
        "ren",
        "rename",
        "clear-content",
        "clc",
    }
)
#: a redirect target that is no file
_NOT_A_FILE = frozenset({"/dev/null", "nul", "$null"})


def _ps_write_dest_paths(
    st: Statement, dest_names: tuple[str, ...], source_names: tuple[str, ...]
) -> list[str]:
    """Return the paths a PowerShell write cmdlet writes in one statement, as PowerShell binds them.

    A parameter is named by any prefix of its name or alias (`-Dest`, `-LP`), its value in the
    next word or after a colon (`-Destination:x`). A value parameter (`-Value x`) spelled in full
    takes the next word; any other flag is read as a switch, so the word after it counts as a
    positional, which can only refuse more. With no destination named, a copy or move writes
    every positional but the first, or all of them when its source is named. A documented limit:
    a destination built from a bare `$variable` (no literal path token) is not resolvable by this
    or any static table. `dest_names` and `source_names` are the cmdlet's row of `_PS_DEST_PARAM`.
    """
    dests: list[str] = []
    positionals: list[str] = []
    source_named = False
    words = iter(st.words[1:])
    for word in words:
        if len(word) < 2 or not word.startswith("-"):
            positionals.append(word)
            continue
        name, colon, value = word[1:].partition(":")
        name = name.lower()
        writes = any(n.startswith(name) for n in dest_names)
        reads = any(n.startswith(name) for n in source_names)
        if not colon and (writes or reads or f"-{name}" in _PS_VALUE_PARAMS):
            value = next(words, "")
        if writes:
            dests.append(value)
        source_named = source_named or reads
    if dests:
        return dests
    if not source_names:  # a content cmdlet writes the one file it names
        return positionals[:1]
    return positionals if source_named else positionals[1:]


def production_checkout_shell_app_write_violations(
    statements: list[Statement], cwd: str = ""
) -> list[str]:
    """PREVENT a materially-equivalent SHELL edit to any file of the PRODUCTION checkout.

    The Bash companion to production_checkout_edit_violations (Edit/Write) and to the universal
    shell source-write bans (redirect/heredoc/-c payload in operator_law_guard). For EACH segment
    of a chained command (cwd tracked, so a leading `cd` cannot mislocate a later write), blocks
    a `>`/`>>` redirect or cp/mv/install/tee/sed -i/perl -i/truncate/dd whose destination resolves
    to a file INSIDE the production primary — whichever session runs it. Dev-worktree paths,
    the session's own worktree nested inside the primary included (`session_checkout` of the
    payload's `cwd`), are its own and stay free. Not subject-disableable.
    """
    primary = _primary_worktree_root(REPO) or REPO
    own = session_checkout(cwd, primary, REPO)
    out: list[str] = []
    for st in statements:  # each destination against its statement's cwd
        base = st.cwd or str(primary)
        for dest in _shell_write_dest_paths(st):
            target = _join_dir(base, dest)
            # a destination that is the checkout's own folder is written into (cp x.py <checkout>)
            into = Path(target).resolve() == primary.resolve()
            resolved = primary if into else live_file(target, primary, primary, own)
            if resolved is not None:
                out.append(
                    f"PROD_CHECKOUT_EDIT (shell): a shell command "
                    f"writes {resolved} — a file of the PRODUCTION checkout {primary}. "
                    f"Development does not modify the live checkout by ANY means; make the change "
                    f"in the separate dev worktree and land via PR. "
                    f"See AGENTS.md."
                )
        # a delete or a move takes a link itself; a delete that descends may go through it
        follows = (False, True) if _descends(st) else (False,)
        for gone in _shell_removed_paths(st):
            target = _join_dir(base, gone)
            places = [live_file(target, primary, primary, own, follow) for follow in follows]
            if holds_checkout(target, primary) or any(places):
                out.append(
                    f"PROD_CHECKOUT_EDIT (shell): a shell command removes {target}, which is "
                    f"or holds a file of the PRODUCTION checkout {primary}. Development does "
                    f"not modify the live checkout by ANY means. See AGENTS.md."
                )
    return out


def pretooluse_block(tool: str, tool_input: dict, payload_cwd: str = "") -> list[str]:
    out: list[str] = []
    if tool in _EDIT_TOOLS:
        out.extend(production_checkout_edit_violations(tool_input, cwd=payload_cwd))
    watched_socket = runs_no_command({"tool_name": tool, "tool_input": tool_input})
    if tool in BASH_TOOLS and not watched_socket:  # one roster (hook_chain.BASH_TOOLS)
        cmd = tool_input["command"]  # always sent for a shell tool; missing: refused
        ps = tool == "PowerShell"
        statements = read(cmd, payload_cwd or "", ps)
        # piped commits mask hook failures as exit 0 — block BEFORE it runs.
        out.extend(opl.commit_pipe_violations(cmd, ps))
        # the tree-destructive git CLASS, soft forms included, blocks BEFORE the tree is touched.
        out.extend(opl.reset_guard_violations(cmd, ps))
        # Live-checkout invariant #1/#4: PREVENT a git branch-move/commit/reset/merge that
        # TARGETS the production checkout, at the moment of the command (not just at next launch).
        # Every git invocation in the chain is judged on its own — no laundering by a harmless
        # first.
        out.extend(prod_checkout_git_move_violations(statements))
        out.extend(main_ref_write_violations(statements))
        # Live-checkout invariant #4: a materially-equivalent SHELL write to a production file
        # (cp/mv/sed -i/tee/...) is blocked too, not only Edit/Write tool calls.
        out.extend(production_checkout_shell_app_write_violations(statements, payload_cwd))
    return out


def main() -> int:
    try:
        payload = json.load(sys.stdin)
    except (json.JSONDecodeError, ValueError):
        sys.stderr.write(
            "BLOCKED by operating process lock: the hook payload is not readable "
            "JSON, so the tool call cannot be judged. Unreadable is not clean.\n"
        )
        return 2
    if not isinstance(payload, dict):
        sys.stderr.write("BLOCKED by operating process lock: the hook payload is not an object.\n")
        return 2

    tool = payload.get("tool_name") or ""
    ti = payload.get("tool_input") or {}
    payload_cwd = str(payload.get("cwd") or "")

    if tool in _EDIT_TOOLS or tool in BASH_TOOLS:
        bad = pretooluse_block(tool, ti, payload_cwd)
    else:
        return 0  # no Stop path

    if not bad:
        return 0
    sys.stderr.write(
        "BLOCKED by operating process lock.\n\n"
        + "".join(f"  {b}\n" for b in bad)
        + "\nSee AGENTS.md\n"
    )
    return 2


if __name__ == "__main__":
    sys.exit(main())
