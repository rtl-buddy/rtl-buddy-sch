"""Kythe cross-reference frontend (rtl-buddy/rtl_buddy#199, Phase 1).

A Kythe extraction alone cannot build the module table — it has no
notion of port connections, parameter overrides or generate templates.
So the ``kythe`` frontend is the Verible structural parse
(:func:`rtl_buddy_view.frontend.verible.parse`) **plus** one run of
``verible-verilog-kythe-extractor`` over the same files, whose entries
are folded into :attr:`ModuleTable.xref` as typed
:class:`~rtl_buddy_view.extractor.Definition` /
:class:`~rtl_buddy_view.extractor.Reference` records.

Kythe is only a wire format here. This module is the one place that
sees vnames, base64 fact values and edge kinds; everything it returns
is the package's own frozen dataclasses anchored by
:class:`~rtl_buddy_view.extractor.SourceLocation`.

Two things the extractor's output does not carry are recovered from the
Verible CST the structural parse already produced (and cached):

- **Precise kinds.** Kythe reports parameters, ports, instances, genvars
  and enum typedefs all as ``variable``, and tasks as ``function``. The
  innermost declaring CST node of each definition anchor refines that
  (``kParamDeclaration`` → ``parameter``, ``kTaskHeader`` → ``task``…).
- **The enclosing scope of a reference.** Kythe anchors a use but does
  not say which module / function body it sits in; the innermost scope
  declaration (module, interface, program, package, class, function,
  task) whose CST span contains the anchor does.

Files the extractor cannot index
--------------------------------
The extractor is run once over the whole filelist (cross-file
resolution — a package used in another file — needs one run, in
filelist order, since it resolves names in definition order). It does
not fail on a bad file: it skips it, logs an unattributed
``Syntax error.`` / ``'x.svh' not in any of the N include paths`` line
on stderr and exits 0. The frontend therefore records

- ``XrefIndex.unindexed_files`` — input files the output has no file
  node for (no cross-reference data at all), and
- ``XrefIndex.diagnostics`` — the extractor's error lines plus any
  non-zero exit status (the file they concern is unknowable, so any of
  them means *some* file may be partially indexed),

and :attr:`XrefIndex.complete` is false if either is non-empty. The
structural parse is unaffected: a file the extractor drops still
contributes its modules to the table. Callers (the CLI) must surface an
incomplete index rather than present its answers as complete.
"""

from __future__ import annotations

import base64
import dataclasses
import json
import os
import re
import subprocess
import tempfile
from bisect import bisect_right
from collections.abc import Iterable, Iterator, Mapping, Sequence
from pathlib import Path

from rtl_buddy_view._verible_install import KYTHE_EXTRACTOR, find_binary
from rtl_buddy_view.extractor import (
    Definition,
    ModuleTable,
    Reference,
    SourceLocation,
    XrefIndex,
)
from rtl_buddy_view.offsets import OffsetIndex


class KytheUnavailable(RuntimeError):
    """Raised when ``verible-verilog-kythe-extractor`` can't be found."""


class KytheExtractError(RuntimeError):
    """Raised when the extractor binary exists but could not be executed."""


def locate_extractor() -> Path:
    """Return the extractor path or raise :class:`KytheUnavailable`.

    Same resolution as every other Verible tool (:func:`find_binary`):
    ``PATH`` first, then the vendored pinned release, which ships the
    extractor in the same tarball as ``verible-verilog-syntax``.
    """
    found = find_binary(KYTHE_EXTRACTOR)
    if found is None:
        raise KytheUnavailable(
            f"{KYTHE_EXTRACTOR} not found on PATH or in vendor/verible/; "
            "the kythe frontend and the find-definition / find-references "
            "/ callers-of queries need it. It ships in the same pinned "
            "Verible release as verible-verilog-syntax: install it with "
            "`uv run python scripts/fetch_verible.py`, or put a Verible "
            "install that includes it on PATH."
        )
    return found


def parse(files: list[Path]) -> ModuleTable:
    """Verible structural parse + Kythe cross-references, one table."""
    from rtl_buddy_view.frontend.verible import parse as verible_parse

    return attach_xref(verible_parse(files), files)


def attach_xref(table: ModuleTable, files: list[Path]) -> ModuleTable:
    """Return ``table`` with :attr:`ModuleTable.xref` filled from ``files``.

    Runs the extractor once over ``files`` (in order) and folds its
    entries into an :class:`XrefIndex`. Raises :class:`KytheUnavailable`
    when the binary is missing.
    """
    binary = locate_extractor()
    csts = _csts_for(files)
    names = [str(p) for p in files]
    with tempfile.TemporaryDirectory(prefix="rtl-buddy-kythe-") as tmp:
        out_path, stderr, returncode = _run_extractor(binary, files, Path(tmp))
        diagnostics = list(parse_diagnostics(stderr))
        if returncode != 0:
            diagnostics.append(_exit_diagnostic(returncode))
        with out_path.open("r", encoding="utf-8", errors="replace") as fh:
            index = build_index(
                iter_entries(fh, diagnostics),
                files=names,
                csts=csts,
                diagnostics=diagnostics,
            )
    return dataclasses.replace(table, xref=index)


# --- extractor I/O -----------------------------------------------------------


def _run_extractor(
    binary: Path, files: Sequence[Path], workdir: Path
) -> tuple[Path, str, int]:
    """Run the extractor; return (output path, stderr text, exit status).

    The file list carries absolute paths with ``--file_list_root /`` so
    the output's ``path`` fields are the same absolute strings the
    structural parse anchored its locations with. Include directories
    are the source files' own directories, in filelist order — the
    nearest equivalent of "search the including file's directory".
    """
    file_list = workdir / "files.f"
    file_list.write_text("".join(f"{Path(p).resolve()}\n" for p in files))
    out_path = workdir / "kythe.jsonl"
    include_dirs: list[str] = []
    for p in files:
        parent = str(Path(p).resolve().parent)
        if parent not in include_dirs:
            include_dirs.append(parent)
    cmd = [
        str(binary),
        "--file_list_path",
        str(file_list),
        "--file_list_root",
        "/",
        "--print_kythe_facts",
        "json",
    ]
    if include_dirs:
        cmd += ["--include_dir_paths", ",".join(include_dirs)]
    # stdout goes straight to a file rather than through a pipe: the
    # output inlines every source file's text, so it can be large. (No
    # ``--output_path``: the pinned release predates that flag.)
    try:
        with out_path.open("w", encoding="utf-8") as sink:
            proc = subprocess.run(
                cmd, check=False, stdout=sink, stderr=subprocess.PIPE, text=True
            )
    except OSError as e:
        raise KytheExtractError(f"could not run {binary}: {e}") from None
    return out_path, proc.stderr, proc.returncode


def _exit_diagnostic(returncode: int) -> str:
    if returncode < 0:
        return f"{KYTHE_EXTRACTOR} was killed by signal {-returncode}"
    return f"{KYTHE_EXTRACTOR} exited with status {returncode}"


# glog prefix: ``E1202 16:01:30.890583 78785569 file.cc:250] message``.
_GLOG_RE = re.compile(r"^([IWEF])\d{4} [\d:.]+\s+\d+ [^\]]*\] ?(.*)$")
_GLOG_BANNER = "Encountered some issues while indexing files"


def parse_diagnostics(stderr: str) -> Iterator[str]:
    """Yield the extractor's warning/error messages from its stderr.

    Strips the glog prefix, drops ``I``-level lines and the generic
    "Encountered some issues" banner that precedes the real messages.
    """
    for raw in stderr.splitlines():
        line = raw.strip()
        if not line:
            continue
        m = _GLOG_RE.match(line)
        if m is None:
            yield line
            continue
        level, message = m.group(1), m.group(2).strip()
        if level == "I" or not message or message.startswith(_GLOG_BANNER):
            continue
        yield message


def iter_entries(
    lines: Iterable[str], diagnostics: list[str] | None = None
) -> Iterator[dict]:
    """Decode the extractor's ``--print_kythe_facts json`` stream.

    One JSON object per line, with a trailing blank line. A line that
    does not decode is tolerated by joining it with the next ones until
    it does (defensive: no released extractor has been seen to wrap an
    entry); anything still undecodable at EOF is reported through
    ``diagnostics`` instead of being dropped silently.
    """
    pending = ""
    for line in lines:
        text = pending + line
        if not text.strip():
            pending = ""
            continue
        try:
            entry = json.loads(text)
        except json.JSONDecodeError:
            pending = text
            continue
        pending = ""
        if isinstance(entry, dict):
            yield entry
    if pending.strip() and diagnostics is not None:
        diagnostics.append(
            f"{KYTHE_EXTRACTOR} output ended with an undecodable entry "
            f"({len(pending)} bytes)"
        )


def _csts_for(files: Sequence[Path]) -> dict[str, dict]:
    """The (cached) Verible CST of each file, keyed like the output paths."""
    from rtl_buddy_view.cst_cache import get_or_compute
    from rtl_buddy_view.frontend.verible import _run_verible, locate_binary

    binary = locate_binary()
    return {
        str(path): get_or_compute(path, verible_binary=binary, compute=_run_verible)
        for path in files
    }


# --- entries → XrefIndex (pure) ----------------------------------------------

# A vname is (signature, path, language, root, corpus); used as an opaque key.
_VName = tuple[str, str, str, str, str]

# CST declaration tags that open a named scope, and the definition kind
# that owns each.
_SCOPE_TAGS: dict[str, str] = {
    "kModuleDeclaration": "module",
    "kInterfaceDeclaration": "interface",
    "kProgramDeclaration": "program",
    "kPackageDeclaration": "package",
    "kClassDeclaration": "class",
    "kFunctionDeclaration": "function",
    "kTaskDeclaration": "task",
}

# Innermost-wins CST tags that refine Kythe's coarse ``variable`` kind.
_VARIABLE_TAGS: dict[str, str] = {
    "kTypeDeclaration": "typedef",
    "kParamDeclaration": "parameter",
    "kGenvarDeclaration": "genvar",
    "kGateInstance": "instance",
    "kPortItem": "port",
    "kPortDeclaration": "port",
    "kStructUnionMember": "member",
    "kDataDeclaration": "variable",
    "kNetDeclaration": "variable",
}

# Kythe's ``function`` covers tasks too.
_CALLABLE_TAGS: dict[str, str] = {
    "kTaskDeclaration": "task",
    "kTaskHeader": "task",
    "kTaskPrototype": "task",
    "kFunctionDeclaration": "function",
    "kFunctionHeader": "function",
    "kFunctionPrototype": "function",
}

_RECORD_TAGS: dict[str, str] = {
    "kTypeDeclaration": "typedef",
    "kClassDeclaration": "class",
}

_INTEREST_TAGS = (
    frozenset(_SCOPE_TAGS) | frozenset(_VARIABLE_TAGS) | frozenset(_CALLABLE_TAGS)
)

# Kythe node kinds that map 1:1 onto ours.
_DIRECT_KINDS: dict[str, str] = {
    "package": "package",
    "interface": "interface",
    "talias": "typedef",
    "macro": "macro",
    "constant": "constant",
}

_EDGE_PREFIX = "/kythe/edge/"
_REF_KINDS: dict[str, str] = {"ref": "ref", "ref/call": "call", "ref/imports": "import"}

# A CST ancestor chain: ((tag, node id), ...) outermost first.
_Chain = tuple[tuple[str, int], ...]


@dataclasses.dataclass
class _CstIndex:
    """Token start offsets → ancestor chain of interesting CST nodes."""

    starts: list[int]
    chains: list[_Chain]

    def chain_at(self, offset: int) -> _Chain:
        i = bisect_right(self.starts, offset) - 1
        return self.chains[i] if i >= 0 else ()


def _index_cst(tree: dict | None) -> _CstIndex:
    pairs: list[tuple[int, _Chain]] = []
    counter = 0
    stack: list[tuple[object, _Chain]] = [(tree, ())]
    while stack:
        node, chain = stack.pop()
        if not isinstance(node, dict):
            continue
        if "start" in node and not node.get("children"):
            pairs.append((int(node["start"]), chain))
            continue
        tag = node.get("tag")
        if tag in _INTEREST_TAGS:
            counter += 1
            chain = chain + ((str(tag), counter),)
        for child in reversed(node.get("children") or ()):
            stack.append((child, chain))
    pairs.sort(key=lambda p: p[0])
    return _CstIndex(starts=[p[0] for p in pairs], chains=[p[1] for p in pairs])


def _b64(value: str) -> str:
    try:
        return base64.b64decode(value).decode("utf-8", errors="replace")
    except (ValueError, TypeError):
        return ""


def _vname(raw: object) -> _VName:
    d = raw if isinstance(raw, dict) else {}
    return (
        str(d.get("signature", "")),
        str(d.get("path", "")),
        str(d.get("language", "")),
        str(d.get("root", "")),
        str(d.get("corpus", "")),
    )


def _offset_index(text: bytes) -> OffsetIndex:
    starts = [0]
    pos = text.find(b"\n")
    while pos != -1:
        starts.append(pos + 1)
        pos = text.find(b"\n", pos + 1)
    return OffsetIndex(line_starts=tuple(starts))


def build_index(
    entries: Iterable[dict],
    *,
    files: Sequence[str],
    csts: Mapping[str, dict] | None = None,
    diagnostics: Sequence[str] = (),
    root: str = "/",
) -> XrefIndex:
    """Fold raw extractor ``entries`` into an :class:`XrefIndex`. Pure.

    ``files`` are the input files (absolute path strings, as the
    structural parse records them); ``csts`` their Verible CSTs, keyed
    the same way — without one, a file's definitions keep Kythe's coarse
    kind and its references get ``scope=None``. Relative ``path`` fields
    in the entries resolve against ``root`` (``/`` for a real run, whose
    paths are absolute; a fixture directory for canned output).
    """

    def norm(path: str) -> str:
        return os.path.normpath(os.path.join(root, path)) if path else path

    facts: dict[_VName, dict[str, str]] = {}
    texts: dict[str, bytes] = {}
    parent: dict[_VName, _VName] = {}
    bindings: list[tuple[_VName, _VName]] = []
    ref_kind: dict[tuple[_VName, _VName], str] = {}
    file_nodes: set[str] = set()

    for entry in entries:
        source = _vname(entry.get("source"))
        edge = entry.get("edge_kind")
        if edge is None:
            name = str(entry.get("fact_name", ""))
            raw = str(entry.get("fact_value", ""))
            if name == "/kythe/text":
                try:
                    texts[norm(source[1])] = base64.b64decode(raw)
                except (ValueError, TypeError):
                    pass
                continue
            value = _b64(raw)
            facts.setdefault(source, {})[name] = value
            if name == "/kythe/node/kind" and value == "file":
                file_nodes.add(norm(source[1]))
            continue
        kind = str(edge)
        if not kind.startswith(_EDGE_PREFIX):
            continue
        kind = kind[len(_EDGE_PREFIX) :]
        target = _vname(entry.get("target"))
        if kind == "childof":
            parent[source] = target
        elif kind == "defines/binding":
            bindings.append((source, target))
        elif kind == "ref" or kind.startswith("ref/"):
            ours = _REF_KINDS.get(kind, kind[len("ref/") :] if "/" in kind else kind)
            key = (source, target)
            # ``ref`` + ``ref/call`` on one anchor is one call site.
            if ref_kind.get(key, "ref") == "ref":
                ref_kind[key] = ours

    offsets: dict[str, OffsetIndex] = {p: _offset_index(t) for p, t in texts.items()}
    cst_index: dict[str, _CstIndex] = {
        norm(p): _index_cst(tree) for p, tree in (csts or {}).items()
    }

    def node_kind(v: _VName) -> str | None:
        return facts.get(v, {}).get("/kythe/node/kind")

    def node_name(v: _VName) -> str:
        sig = _b64(v[0]).rstrip("#")
        return sig.rsplit("#", 1)[-1]

    qualified_cache: dict[_VName, str] = {}

    def qualified(v: _VName) -> str:
        if v in qualified_cache:
            return qualified_cache[v]
        # Verible spells a scoped node's signature as
        # ``<file path>#<scope>#…#<name>#`` — the whole declaration
        # chain, including generate blocks it emits no node for
        # (``anonymous-scope-<N>``). Nodes not rooted in a file (macros
        # and their formals) fall back to walking ``childof`` edges.
        sig = _b64(v[0])
        prefix = v[1] + "#"
        if v[1] and sig.startswith(prefix):
            parts = [c for c in sig[len(prefix) :].split("#") if c]
        else:
            parts = []
            seen: set[_VName] = set()
            cur: _VName | None = v
            while cur is not None and cur not in seen and cur[2] == "verilog":
                seen.add(cur)
                parts.insert(0, node_name(cur))
                cur = parent.get(cur)
        qualified_cache[v] = ".".join(parts)
        return qualified_cache[v]

    def anchor_loc(a: _VName) -> tuple[str, int, SourceLocation] | None:
        f = facts.get(a, {})
        try:
            start = int(f["/kythe/loc/start"])
            end = int(f["/kythe/loc/end"])
        except (KeyError, ValueError):
            return None
        path = norm(a[1])
        idx = offsets.get(path)
        if idx is None:
            return path, start, SourceLocation(file=path)
        sl, sc = idx.line_col(start)
        el, ec = idx.line_col(end)
        return path, start, SourceLocation(path, sl, sc, el, ec)

    def chain_for(path: str, offset: int) -> _Chain | None:
        idx = cst_index.get(path)
        return idx.chain_at(offset) if idx is not None else None

    # Definitions.
    definitions: list[tuple[Definition, _VName, _Chain | None, str]] = []
    seen_bindings: set[tuple[_VName, _VName]] = set()
    for anchor, node in bindings:
        if (anchor, node) in seen_bindings:
            continue
        seen_bindings.add((anchor, node))
        loc = anchor_loc(anchor)
        kythe_kind = node_kind(node)
        if loc is None or kythe_kind is None:
            continue
        path, start, location = loc
        chain = chain_for(path, start)
        kind = _refine_kind(
            kythe_kind,
            facts.get(node, {}).get("/kythe/subkind"),
            chain,
            parent_kind=node_kind(parent[node]) if node in parent else None,
        )
        qname = qualified(node)
        scope = qname.rsplit(".", 1)[0] if "." in qname else ""
        definitions.append(
            (
                Definition(node_name(node), qname, kind, scope, location),
                node,
                chain,
                path,
            )
        )
    definitions.sort(key=lambda d: _loc_key(d[0].location, d[0].qualified_name))

    first_def: dict[_VName, Definition] = {}
    scope_owner: dict[tuple[str, int], str] = {}
    for definition, node, chain, path in definitions:
        first_def.setdefault(node, definition)
        if chain is None or definition.kind not in _SCOPE_TAGS.values():
            continue
        owner = next((e for e in reversed(chain) if e[0] in _SCOPE_TAGS), None)
        if owner is not None and _SCOPE_TAGS[owner[0]] == definition.kind:
            scope_owner[(path, owner[1])] = definition.qualified_name

    # References.
    references: list[Reference] = []
    for (anchor, target), kind in ref_kind.items():
        loc = anchor_loc(anchor)
        if loc is None:
            continue
        path, start, location = loc
        chain = chain_for(path, start)
        ref_scope: str | None
        if chain is None:
            ref_scope = None
        else:
            ref_scope = next(
                (
                    scope_owner[(path, e[1])]
                    for e in reversed(chain)
                    if (path, e[1]) in scope_owner
                ),
                "",
            )
        qname = qualified(target) or node_name(target)
        references.append(
            Reference(
                name=node_name(target),
                qualified_name=qname,
                kind=kind,
                scope=ref_scope,
                location=location,
                definition=first_def.get(target),
            )
        )
    references.sort(key=lambda r: (*_loc_key(r.location, r.qualified_name), r.kind))

    wanted = [norm(f) for f in files]
    return XrefIndex(
        definitions=tuple(d[0] for d in definitions),
        references=tuple(references),
        indexed_files=tuple(f for f in wanted if f in file_nodes),
        unindexed_files=tuple(f for f in wanted if f not in file_nodes),
        diagnostics=tuple(diagnostics),
    )


def _loc_key(loc: SourceLocation, name: str) -> tuple[str, int, int, str]:
    return (loc.file, loc.start_line or 0, loc.start_column or 0, name)


def _refine_kind(
    kythe_kind: str,
    subkind: str | None,
    chain: _Chain | None,
    *,
    parent_kind: str | None,
) -> str:
    """Map a Kythe node kind onto :data:`XREF_DEFINITION_KINDS`."""
    if kythe_kind in _DIRECT_KINDS:
        return _DIRECT_KINDS[kythe_kind]
    inner = tuple(reversed(chain)) if chain else ()
    if kythe_kind == "record":
        if subkind:
            return subkind
        return next((_RECORD_TAGS[t] for t, _ in inner if t in _RECORD_TAGS), "record")
    if kythe_kind == "function":
        return next(
            (_CALLABLE_TAGS[t] for t, _ in inner if t in _CALLABLE_TAGS), "function"
        )
    if kythe_kind == "variable":
        kind = "variable"
        for tag, _ in inner:
            if tag in _VARIABLE_TAGS:
                kind = _VARIABLE_TAGS[tag]
                break
            if tag in _SCOPE_TAGS:
                break
        if kind == "port" and parent_kind == "function":
            return "argument"
        return kind
    return kythe_kind
