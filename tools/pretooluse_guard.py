"""Where an edit target lies, for both of process_lock_guard's production-checkout rails.

`live_file` places it in the production checkout (`checkout_path`), keeps every file there
(`production_path`: the checkout stays `main == origin/main`, AGENTS.md Authority) and leaves a
worktree of its own its own files. A library, not a hook.
"""

from __future__ import annotations

import os
import re
from pathlib import Path

#: a linked worktree's `.git` file: the path of its entry in the primary's `.git/worktrees`
_GITDIR = re.compile(r"^gitdir:\s*(.+?)\s*$", re.M)
#: a part of a path the shell expands to names
_GLOB = re.compile(r"[*?\[]")


def session_checkout(cwd: str, primary: Path, hook_checkout: Path) -> Path:
    """Return the checkout the session works in: the linked worktree of `primary` holding `cwd`.

    Claude Code sends the session's folder as the payload's `cwd`. A session the app starts at the
    production checkout and works in `<primary>/.claude/worktrees/<name>` runs the production
    checkout's hooks, and that worktree is still its own. A folder is a linked worktree of
    `primary` only as git registered it: its `.git` file names `<primary>/.git/worktrees/<name>`,
    and that entry's `gitdir` file names the folder's `.git` back. Anything else, or no `cwd`, is
    the hook's own checkout.
    """
    if not cwd:
        return hook_checkout
    start = Path(cwd).resolve()
    entries = (primary / ".git" / "worktrees").resolve()
    for folder in (start, *start.parents):
        dotgit = folder / ".git"
        if dotgit.is_dir():
            return hook_checkout
        if dotgit.is_file():
            named = _GITDIR.search(dotgit.read_text(encoding="utf-8", errors="replace"))
            if named is None:
                return hook_checkout
            entry = (folder / named.group(1)).resolve()  # an absolute path stays as written
            back = entry / "gitdir"
            registered = (
                entry.parent == entries
                and back.is_file()
                and (entry / back.read_text(encoding="utf-8").strip()).resolve() == dotgit.resolve()
            )
            return folder if registered else hook_checkout
    return hook_checkout


def checkout_path(target: str, base: Path, primary: Path, follow: bool = True) -> Path | None:
    """Return `target` resolved (joined to `base` when relative) when it is inside `primary`.

    `primary` is a checkout; None when `target` is outside it. Not `follow`ing, a link that is the
    target's last part is placed where it sits, as a delete or a move of it takes the link alone. A
    path that cannot be resolved raises: the guard that asked cannot decide, and hook_chain refuses
    an event a guard raises on.
    """
    path = Path(target)
    full = path if path.is_absolute() else base / path
    whole = follow or full.name in ("", "..")
    resolved = full.resolve() if whole else full.parent.resolve() / full.name
    return resolved if resolved.is_relative_to(primary.resolve()) else None


def production_path(target: str, base: Path, primary: Path, follow: bool = True) -> Path | None:
    """Return `checkout_path`, kept when it names a file: any file of the checkout.

    Never the checkout itself or a device Windows reserves (`NUL`), which no write lands in.
    """
    resolved = checkout_path(target, base, primary, follow)
    if resolved is None or resolved == primary.resolve():
        return None
    # NUL, CON: Windows devices, no file (os.path.isreserved exists only where Windows runs); it
    # counts a name with `*` reserved too, but such a name is a pattern the shell expands to files
    named = "\0" in str(resolved) or _GLOB.search(resolved.name)
    device = os.name == "nt" and not named and os.path.isreserved(resolved)
    return None if device else resolved


def holds_checkout(target: str, primary: Path) -> bool:
    """Return whether the absolute path `target` is `primary` or a folder holding it.

    A delete or a move of such a folder takes the checkout whole. A pattern the shell expands
    (`../*`) is judged by the folder it expands in, which may hold the checkout.
    """
    parts = Path(target).parts
    glob = next((i for i, part in enumerate(parts) if _GLOB.search(part)), len(parts))
    return primary.resolve().is_relative_to(Path(*parts[:glob]).resolve())


def live_file(
    target: str, base: Path, primary: Path, own: Path, follow: bool = True
) -> Path | None:
    """Return `production_path`, but never a file under `own` when that is a worktree of its own.

    `own` is the checkout the session works in (`session_checkout`); a worktree nested at
    `<primary>/.claude/worktrees/<name>` owns its files. Both production-checkout rails, the Edit
    rail and the shell rail, place a target with this.
    """
    resolved = production_path(target, base, primary, follow)
    ours = own.resolve() != primary.resolve() and resolved is not None
    return None if ours and resolved.is_relative_to(own.resolve()) else resolved
