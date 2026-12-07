"""ENF-23 (AGENTS.md rule 3): no module becomes a raw reader of a Schwab field another module reads.

The fields judged are every name in `docs/schwab_fields.csv`: each canonical field's last name as
Schwab spells it, an uppercase streamer field (`LAST_PRICE`, `DELTA`), a camelCase REST field
(`openInterest`) or a plain lowercase word (`symbol`, `bid`, `gamma`). The list is read from the
base and from the pull request, so removing a row does not take a field out.

A module reads a field raw when its code takes it out of a mapping by that name: `x["NAME"]`,
`x.get("NAME")`, `x.pop("NAME")` or `"NAME" in x` / `not in x`, the name written as text or as a
module-level constant holding it (`K = "LAST_PRICE"` ... `x.get(K)`). A write (`x["NAME"] = v`) and
a type (`Literal["NAME"]`) are not reads, and neither is `m["NAME"]` where `m` is a parameter or a
name annotated in the function as a TypedDict the same module declares or imports by name from a
module of the repository that declares it, a class built on one, a union of them (`A | None`) or a
`type` alias of such a union: our record, whose field carries Schwab's name (rule 3), not Schwab's
message (a record imported from a module the repository does not hold is not seen as one). For each
field,
the Python modules of every folder but `tests/` that read it are found at the merge base and on
the pull request, and the pull request is refused when a module that did not read the field at the
merge base reads it and the field is then read by more than one module. Moving a field's one
reader and bringing readers into one parser pass; renaming one of several readers is refused like
a new one. Reads through a helper, a constant imported from another module, a loop over a table of
names, `getattr`, `itemgetter` or a `match` pattern are not seen. A field is keyed by its last
name, so two Schwab fields that share one (a quote's BID_PRICE and a book level's) count together,
and a module reading a key of the same name from any other mapping counts as a reader: our own
record read untyped, or another program's answer (Claude Code's hook `command`). `--list` names each
field read by name in more than one module: the candidates to check, each one either a second
reader to remove or one of those cases.

    python -m tools.check_one_reader --base origin/main      (or --list)
Exit 0: no module began reading a field that has another reader. Exit 1: refused, each field and
module named.
Exit 2: the check itself failed (git unavailable, the base unknown, a file it cannot read or parse,
a field list without its canonical_field column).
"""

from __future__ import annotations

import argparse
import ast
import csv
import io
import subprocess
import sys
from collections.abc import Mapping, Set
from pathlib import Path
from types import MappingProxyType

FIELDS_CSV = "docs/schwab_fields.csv"
#: no module's records: one module's source judged alone (the census's keys_read, the tests)
NO_MODULES: Mapping[str, set[str]] = MappingProxyType({})


class ToolError(Exception):
    """The check itself failed (exit 2)."""


def _git(root: Path, *args: str) -> str:
    try:
        return subprocess.run(
            ["git", *args], cwd=root, capture_output=True, text=True, encoding="utf-8", check=True
        ).stdout
    except (subprocess.CalledProcessError, FileNotFoundError, UnicodeDecodeError) as e:
        raise ToolError(f"git {' '.join(args)} failed: {e}") from e


def schwab_fields(text: str) -> set[str]:
    """Each field's own name, the last of the field list's canonical names (a `*` is no name)."""
    out = set()
    for row in csv.DictReader(io.StringIO(text)):
        if "canonical_field" not in row:
            raise ToolError(f"{FIELDS_CSV} has no canonical_field column")
        name = row["canonical_field"].rsplit(".", 1)[-1]
        if name.strip("*"):
            out.add(name)
    return out


def _constants(tree: ast.Module) -> dict[str, str]:
    """Module-level names bound once to a text (`K = "LAST_PRICE"`, `K: Final = "LAST_PRICE"`)."""
    out = {}
    for node in tree.body:
        if isinstance(node, ast.Assign):
            targets, value = node.targets, node.value
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            targets, value = [node.target], node.value
        else:
            continue
        if isinstance(value, ast.Constant) and isinstance(value.value, str):
            for target in targets:
                if isinstance(target, ast.Name):
                    out[target.id] = value.value
    return out


def _records(tree: ast.Module, known: Set[str] = frozenset()) -> set[str]:
    """Return the TypedDict classes the module declares: records of ours, never Schwab's message.

    A class built on TypedDict, or on a record (one declared before it, as Python requires, or
    one of `known`), is a record: `class BookMessage(VerbatimMessage)` is a TypedDict too. So is a
    `type` alias of a union of records declared before it (`type Item = Bar | Quote`).
    """
    out: set[str] = set()
    for n in ast.walk(tree):
        if isinstance(n, ast.ClassDef) and any(
            _base_name(b) in {"TypedDict", *known, *out} for b in n.bases
        ):
            out.add(n.name)
        elif isinstance(n, ast.TypeAlias) and _of_records(n.value, {*known, *out}):
            out.add(n.name.id)
    return out


def _of_records(annotation: ast.expr, records: Set[str]) -> bool:
    """Whether `annotation` names a record of `records`, or a union of them (None among them)."""
    if isinstance(annotation, ast.BinOp) and isinstance(annotation.op, ast.BitOr):
        sides = [
            s
            for s in (annotation.left, annotation.right)
            if not (isinstance(s, ast.Constant) and s.value is None)
        ]
        return bool(sides) and all(_of_records(s, records) for s in sides)
    origin = _origin(annotation)
    return isinstance(origin, ast.Name) and origin.id in records


#: the containers whose items a loop or a comprehension binds one by one (PEP 484, PEP 585)
_LISTS = frozenset({"list", "Sequence", "Iterable", "Collection"})


def _of_listed_records(annotation: ast.expr, records: Set[str]) -> bool:
    """Whether `annotation` is a list, sequence or iterable of records (`list[ShownRow]`)."""
    return (
        isinstance(annotation, ast.Subscript)
        and _base_name(annotation) in _LISTS
        and _of_records(annotation.slice, records)
    )


def _origin(node: ast.expr) -> ast.expr:
    """Return a parameterized generic's origin (`LadderRow` of `LadderRow[ChainLeg]`), else `node`.

    A generic record given its type arguments is still the record (PEP 695, PEP 589); a generic
    container of records (`list[Quote]`) is not one, its origin being no record.
    """
    return node.value if isinstance(node, ast.Subscript) else node


def _base_name(base: ast.expr) -> str | None:
    """Return the name a class's base is written with (`TypedDict`, `typing.TypedDict`), or None."""
    origin = _origin(base)
    if isinstance(origin, ast.Name):
        return origin.id
    return origin.attr if isinstance(origin, ast.Attribute) else None


def declared_records(sources: dict[str, str]) -> dict[str, set[str]]:
    """Map each module of `sources` (path -> text) by its dotted name to the records it declares."""
    return {
        path.removesuffix(".py").removesuffix("/__init__").replace("/", "."): _records(
            ast.parse(src)
        )
        for path, src in sources.items()
    }


def _imported_records(tree: ast.Module, declared: Mapping[str, set[str]]) -> set[str]:
    """Return the names a module binds, by `from m import R`, to a record module `m` declares."""
    return {
        a.asname or a.name
        for n in tree.body
        if isinstance(n, ast.ImportFrom)
        and n.level == 0
        and n.module is not None
        and n.module in declared
        for a in n.names
        if a.name in declared[n.module]
    }


def _record_reads(tree: ast.Module, declared: Mapping[str, set[str]]) -> set[int]:
    """Return the id of each subscript reading a name a function types as a record of ours.

    A parameter, or a name annotated in the function (`rec: Version = record[1]`), typed as a
    record the module declares or imports from the module of the repository that declares it
    (`declared`), or a union of them: `def row(m: TotalGammaMoveMessage): m["LAST_PRICE"]` reads
    our record, whose field carries Schwab's name (AGENTS.md rule 3), not Schwab's message. So
    does a name a loop or a comprehension binds from a name typed as a list of records
    (`[r["strikePrice"] for r in rows]`, `rows: list[ShownRow]`).
    """
    imported = _imported_records(tree, declared)
    records = _records(tree, imported) | imported
    out: set[int] = set()
    for f in ast.walk(tree):
        if not isinstance(f, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        args = (*f.args.posonlyargs, *f.args.args, *f.args.kwonlyargs)
        typed = [
            *((a.arg, a.annotation) for a in args),
            *(
                (n.target.id, n.annotation)
                for n in ast.walk(f)
                if isinstance(n, ast.AnnAssign) and isinstance(n.target, ast.Name)
            ),
        ]
        names = {
            name
            for name, annotation in typed
            if annotation is not None and _of_records(annotation, records)
        }
        lists = {
            name
            for name, annotation in typed
            if annotation is not None and _of_listed_records(annotation, records)
        }
        names |= {
            n.target.id
            for n in ast.walk(f)
            if isinstance(n, (ast.For, ast.comprehension))
            and isinstance(n.iter, ast.Name)
            and n.iter.id in lists
            and isinstance(n.target, ast.Name)
        }
        out |= {
            id(n)
            for n in ast.walk(f)
            if isinstance(n, ast.Subscript)
            and isinstance(n.value, ast.Name)
            and n.value.id in names
        }
    return out


def fields_read(
    src: str, fields: set[str], declared: Mapping[str, set[str]] = NO_MODULES
) -> set[str]:
    """Return the Schwab fields this module takes out of a mapping by name.

    `declared` maps each module of the repository to the records it declares (declared_records).
    """
    return keys_read(src, declared) & fields


def keys_read(src: str, declared: Mapping[str, set[str]] = NO_MODULES) -> set[str]:
    """Return every key this module reads out of a mapping: a text, or a name bound to one."""
    tree = ast.parse(src)
    named = _constants(tree)

    def key(node: ast.AST) -> str | None:
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return node.value
        if isinstance(node, ast.Name):
            return named.get(node.id)
        return None

    def literal(node: ast.AST) -> bool:
        """Whether `node` is `Literal` (`Literal["NAME"]` is a type's value, no mapping)."""
        return (isinstance(node, ast.Name) and node.id == "Literal") or (
            isinstance(node, ast.Attribute) and node.attr == "Literal"
        )

    ours = _record_reads(tree, declared)
    found = set()
    for n in ast.walk(tree):
        if isinstance(n, ast.Subscript) and isinstance(n.ctx, ast.Load) and not literal(n.value):
            if id(n) in ours:
                continue
            k = key(n.slice)
        elif (
            isinstance(n, ast.Call)
            and isinstance(n.func, ast.Attribute)
            and n.func.attr in ("get", "pop")
            and n.args
        ):
            k = key(n.args[0])
        elif (
            isinstance(n, ast.Compare)
            and len(n.ops) == 1
            and isinstance(n.ops[0], (ast.In, ast.NotIn))
        ):
            k = key(n.left)
        else:
            continue
        if k is not None:
            found.add(k)
    return found


def readers(root: Path, rev: str, fields: set[str]) -> dict[str, set[str]]:
    """Map each field to the modules at `rev` that read it raw.

    Every Python file but the tests, which read Schwab's captured answers themselves to check the
    code on its own terms, independent of it.
    """
    sources = {
        path: _git(root, "show", f"{rev}:{path}")
        for path in _git(root, "ls-tree", "-r", "--name-only", rev).splitlines()
        if path.endswith(".py") and not path.startswith("tests/")
    }
    for path, src in sources.items():
        try:
            ast.parse(src)
        except SyntaxError as e:
            raise ToolError(f"{rev}:{path} does not parse: {e}") from e
    declared = declared_records(sources)
    out: dict[str, set[str]] = {}
    for path, src in sources.items():
        for name in fields_read(src, fields, declared):
            out.setdefault(name, set()).add(path)
    return out


def _field_list(root: Path, rev: str) -> set[str]:
    return schwab_fields(_git(root, "show", f"{rev}:{FIELDS_CSV}"))


def second_readers(found: dict[str, set[str]]) -> int:
    """Each module reading a Schwab field beyond its one reader, over the whole repository."""
    return sum(len(mods) - 1 for mods in found.values())


def violations(root: Path, base: str) -> list[str]:
    """Each field a module began reading since the merge base with `base`, beside another reader."""
    fork = _git(root, "merge-base", base, "HEAD").strip()
    fields = _field_list(root, fork) | _field_list(root, "HEAD")
    before, after = readers(root, fork, fields), readers(root, "HEAD", fields)
    # one field list on both sides, so the count rises only by a module joining a field's readers,
    # which is refused below
    print(
        "second readers of Schwab fields, repo wide: "
        f"{second_readers(before)} -> {second_readers(after)}"
    )
    out = []
    for name in sorted(after):
        was = before.get(name, set())
        added = after[name] - was
        if added and len(after[name]) > 1:
            out.append(
                f"{name}: read raw by {len(after[name])} modules, {len(was)} before "
                f"(added {', '.join(sorted(added))}); one module reads a Schwab field"
            )
    return out


def main(argv: list[str] | None = None) -> int:
    """Run the check on the checkout in the working folder; return its exit code."""
    ap = argparse.ArgumentParser()
    ap.add_argument("--base")
    ap.add_argument("--list", action="store_true")
    a = ap.parse_args(argv)
    root = Path.cwd()
    try:
        if a.list:
            found = readers(root, "HEAD", _field_list(root, "HEAD"))
            for name, mods in sorted(found.items()):
                if len(mods) > 1:
                    print(f"{name}: {len(mods)} modules: {', '.join(sorted(mods))}")
            print(f"second readers of Schwab fields, repo wide: {second_readers(found)}")
            return 0
        if not a.base:
            ap.error("--base or --list")
        found = violations(root, a.base)
    except ToolError as e:
        print(f"the check failed: {e}", file=sys.stderr)
        return 2
    for v in found:
        print(v)
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main())
