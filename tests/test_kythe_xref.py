"""Kythe cross-reference frontend + query surface (rtl-buddy/rtl_buddy#199).

Three layers:

1. **Canned extractor output.** ``fixtures/xref_design/kythe_entries.jsonl``
   is ``verible-verilog-kythe-extractor`` output (pinned release
   v0.0-4053-g89d4d98a, ``--file_list_root .`` so paths are relative)
   for that fixture, trimmed of the ``/kythe/complete`` facts and
   ``overrides`` edges the frontend ignores. These tests pin the wire
   parsing, definition/reference resolution, scope qualification and
   the query helpers without needing the extractor. The ones that
   refine kinds / place reference scopes also need the Verible CST and
   skip without ``verible-verilog-syntax``.
2. **CLI verbs** in-process via ``CliRunner``, with the extractor run
   monkeypatched to replay the canned output (missing-binary and
   partial-index paths included).
3. **Integration** against the real extractor binary, skipped when it
   is absent.

The fixture covers the multi-file cases the issue calls out: a package
imported across files (``xref_pkg`` → ``xref_top`` by wildcard import,
``xref_leaf`` by explicit scope), a signal driven in one always block
and read in another (``xref_top.state``), and a function called from two
places in two files (``xref_pkg.bump``).
"""

from __future__ import annotations

import base64
import json
from pathlib import Path

import jsonschema
import pytest
from typer.testing import CliRunner

from rtl_buddy_view import query
from rtl_buddy_view._verible_install import (
    KYTHE_EXTRACTOR,
    VERIBLE_TOOLS,
    find_binary,
)
from rtl_buddy_view.cli import app
from rtl_buddy_view.extractor import ModuleTable, XrefIndex
from rtl_buddy_view.frontend import Frontend, kythe, parse_to_modules

FIXTURE = (Path(__file__).parent / "fixtures" / "xref_design").resolve()
INCOMPLETE = (Path(__file__).parent / "fixtures" / "xref_incomplete").resolve()
CANNED = FIXTURE / "kythe_entries.jsonl"
PKG = str(FIXTURE / "xref_pkg.sv")
LEAF = str(FIXTURE / "xref_leaf.sv")
TOP = str(FIXTURE / "xref_top.sv")
FILES = [PKG, LEAF, TOP]

# Captured from the real extractor on a file whose `include is missing.
CANNED_STDERR = (
    "E1202 16:04:20.427535 78828380 verilog-kythe-extractor.cc:246] "
    "Encountered some issues while indexing files (could result in "
    "missing indexing data):\n"
    "\n"
    "E1202 16:04:20.427566 78828380 verilog-kythe-extractor.cc:250] "
    "'c4.svh' not in any of the 1 include paths\n"
    "I1202 16:04:20.427570 78828380 verilog-kythe-extractor.cc:251] chatter\n"
)


def _have_verible() -> bool:
    return find_binary("verible-verilog-syntax") is not None


def _require_verible() -> None:
    if not _have_verible():
        pytest.skip("verible-verilog-syntax not on PATH / vendor/")


def _require_extractor() -> None:
    _require_verible()
    if find_binary(KYTHE_EXTRACTOR) is None:
        pytest.skip(f"{KYTHE_EXTRACTOR} not on PATH / vendor/")


def _csts() -> dict[str, dict]:
    return kythe._csts_for([Path(f) for f in FILES])


def _canned_index(*, csts: dict | None = None, files=FILES, **kw) -> XrefIndex:
    with CANNED.open() as fh:
        return kythe.build_index(
            kythe.iter_entries(fh), files=files, csts=csts, root=str(FIXTURE), **kw
        )


def _table(index: XrefIndex) -> ModuleTable:
    return ModuleTable(xref=index)


@pytest.fixture(scope="module")
def refined() -> ModuleTable:
    """Canned entries + real CSTs: the full kythe-frontend fold."""
    if not _have_verible():
        pytest.skip("verible-verilog-syntax not on PATH / vendor/")
    return _table(_canned_index(csts=_csts()))


def _lines(records) -> list[tuple[str, int]]:
    return [(Path(r.location.file).name, r.location.start_line) for r in records]


# --- wire parsing -------------------------------------------------------------


def test_iter_entries_skips_blanks_and_rejoins_a_wrapped_entry() -> None:
    entry = {"source": {"signature": ""}, "fact_name": "/kythe/node/kind"}
    text = json.dumps(entry)
    lines = ["\n", text[:10] + "\n", text[10:] + "\n", "\n", "{not json\n"]
    diags: list[str] = []
    assert list(kythe.iter_entries(lines, diags)) == [entry]
    assert len(diags) == 1 and "undecodable" in diags[0]


def test_parse_diagnostics_strips_glog_prefix_banner_and_info() -> None:
    assert list(kythe.parse_diagnostics(CANNED_STDERR + "plain line\n")) == [
        "'c4.svh' not in any of the 1 include paths",
        "plain line",
    ]


def test_canned_output_indexes_every_file_and_is_complete() -> None:
    index = _canned_index()
    assert index.indexed_files == tuple(FILES)
    assert index.unindexed_files == ()
    assert index.complete


def test_file_absent_from_output_is_reported_unindexed() -> None:
    extra = str(FIXTURE / "not_in_output.sv")
    index = _canned_index(files=[*FILES, extra], diagnostics=["boom"])
    assert index.unindexed_files == (extra,)
    assert index.diagnostics == ("boom",)
    assert not index.complete


def test_without_cst_kinds_stay_coarse_and_scope_is_unknown() -> None:
    table = _table(_canned_index())
    (w,) = query.find_definition(table, "xref_pkg.W")
    assert w.kind == "variable"  # Kythe's own kind for a parameter
    assert all(r.scope is None for r in query.find_references(table, "state"))


# --- resolution + kinds -------------------------------------------------------


def test_definitions_qualified_by_declaration_scope(refined: ModuleTable) -> None:
    got = {
        d.qualified_name: (d.kind, d.scope)
        for d in refined.xref.definitions  # type: ignore[union-attr]
    }
    assert got["xref_pkg"] == ("package", "")
    assert got["xref_pkg.W"] == ("parameter", "xref_pkg")
    assert got["xref_pkg.word_t"] == ("typedef", "xref_pkg")
    assert got["xref_pkg.bump"] == ("function", "xref_pkg")
    assert got["xref_pkg.bump.v"] == ("argument", "xref_pkg.bump")
    assert got["xref_leaf"] == ("module", "")
    assert got["xref_leaf.a"] == ("port", "xref_leaf")
    assert got["xref_top.clk"] == ("port", "xref_top")
    assert got["xref_top.state"] == ("variable", "xref_top")
    assert got["xref_top.u_leaf"] == ("instance", "xref_top")


def test_definition_anchor_is_the_identifier_token(refined: ModuleTable) -> None:
    (bump,) = query.find_definition(refined, "bump")
    loc = bump.location
    assert (loc.file, loc.start_line, loc.start_column) == (PKG, 7, 29)
    assert (loc.end_line, loc.end_column) == (7, 33)


def test_package_imported_across_files(refined: ModuleTable) -> None:
    refs = query.find_references(refined, "xref_pkg")
    kinds = {(Path(r.location.file).name, r.kind, r.scope) for r in refs}
    assert ("xref_top.sv", "import", "xref_top") in kinds
    assert ("xref_leaf.sv", "ref", "xref_leaf") in kinds
    word_t = {r.scope for r in query.find_references(refined, "word_t")}
    # Used in the package itself, by explicit scope in xref_leaf and the
    # xref_top header, and through the wildcard import in xref_top's body.
    assert {"xref_pkg.bump", "xref_leaf", "xref_top"} <= word_t


def test_signal_driven_in_one_block_read_in_another(refined: ModuleTable) -> None:
    refs = query.find_references(refined, "xref_top.state")
    # Two drives in always_ff (13, 14), a read in always_comb (19) and
    # the port connection (22) — all in xref_top's body.
    assert _lines(refs) == [("xref_top.sv", n) for n in (13, 14, 19, 22)]
    assert {r.scope for r in refs} == {"xref_top"}
    assert all(r.definition and r.definition.kind == "variable" for r in refs)


def test_callers_of_function_called_from_two_files(refined: ModuleTable) -> None:
    calls = query.callers_of(refined, "xref_pkg::bump")
    assert [(r.scope, *_lines([r])[0]) for r in calls] == [
        ("xref_leaf", "xref_leaf.sv", 5),
        ("xref_top", "xref_top.sv", 19),
    ]
    assert all(r.kind == "call" for r in calls)
    # ``ref`` + ``ref/call`` on one anchor fold into a single record.
    assert len(query.find_references(refined, "bump")) == len(calls)


def test_reference_links_to_its_definition(refined: ModuleTable) -> None:
    (definition,) = query.find_definition(refined, "xref_pkg.bump")
    for ref in query.find_references(refined, "xref_pkg.bump"):
        assert ref.definition == definition
        assert ref.qualified_name == definition.qualified_name


def test_uncalled_function_has_no_callers(refined: ModuleTable) -> None:
    assert query.find_definition(refined, "never_called")
    assert query.callers_of(refined, "never_called") == []
    assert query.find_references(refined, "never_called") == []


# --- name qualification -------------------------------------------------------


def test_bare_name_matches_every_symbol_so_named(refined: ModuleTable) -> None:
    names = [d.qualified_name for d in query.find_definition(refined, "v")]
    assert names == ["xref_pkg.bump.v", "xref_pkg.never_called.v"]


@pytest.mark.parametrize(
    "spelling", ["bump.v", "xref_pkg.bump.v", "xref_pkg::bump::v", ".bump.v."]
)
def test_qualification_narrows_by_trailing_components(
    refined: ModuleTable, spelling: str
) -> None:
    names = [d.qualified_name for d in query.find_definition(refined, spelling)]
    assert names == ["xref_pkg.bump.v"]


def test_qualifier_must_match_whole_components(refined: ModuleTable) -> None:
    assert query.find_definition(refined, "ump.v") == []
    assert query.find_definition(refined, "xref_top.v") == []


@pytest.mark.parametrize("bad", ["", ".", "a..b", "a::::b"])
def test_invalid_names_raise(refined: ModuleTable, bad: str) -> None:
    with pytest.raises(ValueError):
        query.find_definition(refined, bad)


def test_queries_refuse_a_table_without_xref() -> None:
    for fn in (query.find_definition, query.find_references, query.callers_of):
        with pytest.raises(query.XrefUnavailable):
            fn(ModuleTable(), "x")


def test_xref_payload_shape() -> None:
    payload = query.xref_payload(_canned_index())
    assert list(payload) == [
        "complete",
        "indexed_files",
        "unindexed_files",
        "diagnostics",
        "definitions",
        "references",
    ]
    ref = payload["references"][0]
    assert set(ref) == {
        "name",
        "qualified_name",
        "kind",
        "scope",
        "location",
        "definition",
    }


def test_extractor_is_a_known_verible_tool() -> None:
    assert KYTHE_EXTRACTOR in VERIBLE_TOOLS


def test_unrunnable_extractor_raises(tmp_path: Path) -> None:
    with pytest.raises(kythe.KytheExtractError, match="could not run"):
        kythe._run_extractor(tmp_path / "no-such-binary", [Path(PKG)], tmp_path)


def test_exit_diagnostic_wording() -> None:
    assert kythe._exit_diagnostic(3).endswith("exited with status 3")
    assert kythe._exit_diagnostic(-11).endswith("killed by signal 11")


# --- CLI (extractor replayed from the canned output) ---------------------------


def _absolutize(line: str) -> str:
    """Rewrite one canned entry's relative paths to the fixture's absolute ones."""
    entry = json.loads(line)
    for key in ("source", "target"):
        vname = entry.get(key)
        if not vname or not vname.get("path"):
            continue
        rel = vname["path"]
        absolute = str(FIXTURE / rel)
        sig = base64.b64decode(vname["signature"]).decode()
        if sig.startswith(rel + "#"):
            sig = absolute + sig[len(rel) :]
            vname["signature"] = base64.b64encode(sig.encode()).decode()
        vname["path"] = absolute
    return json.dumps(entry)


def _replay(
    monkeypatch: pytest.MonkeyPatch,
    *,
    keep: set[str] | None = None,
    stderr: str = "",
    returncode: int = 0,
) -> None:
    """Replace the extractor run with the canned output (optionally a subset)."""
    lines = [_absolutize(raw) for raw in CANNED.read_text().splitlines() if raw]
    if keep is not None:
        lines = [ln for ln in lines if json.loads(ln)["source"]["path"] in keep]
    monkeypatch.setattr(kythe, "locate_extractor", lambda: Path("/fake/extractor"))

    def fake_run(binary: Path, files, workdir: Path):
        out = workdir / "kythe.jsonl"
        out.write_text("\n".join(lines) + "\n\n")
        return out, stderr, returncode

    monkeypatch.setattr(kythe, "_run_extractor", fake_run)


def _invoke(*args: str, filelist: Path = FIXTURE / "files.f"):
    return CliRunner().invoke(
        app,
        ["query", *args, "--top", "xref_top", "--filelist", str(filelist)],
    )


def test_query_help_lists_xref_verbs() -> None:
    result = CliRunner().invoke(app, ["query", "--help"])
    assert result.exit_code == 0
    for verb in ("find-definition", "find-references", "callers-of"):
        assert verb in result.output


def test_cli_find_definition_envelope(monkeypatch: pytest.MonkeyPatch) -> None:
    _require_verible()
    _replay(monkeypatch)
    result = _invoke("find-definition", "xref_pkg::bump")
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert list(payload) == [
        "query",
        "complete",
        "unindexed_files",
        "diagnostics",
        "results",
    ]
    assert payload["query"] == "xref_pkg::bump"
    assert payload["complete"] is True
    (hit,) = payload["results"]
    assert hit["qualified_name"] == "xref_pkg.bump"
    assert hit["kind"] == "function"
    assert hit["location"]["file"] == PKG
    assert result.stderr == ""


def test_cli_find_definition_miss_exits_one(monkeypatch: pytest.MonkeyPatch) -> None:
    _require_verible()
    _replay(monkeypatch)
    result = _invoke("find-definition", "no_such_symbol")
    assert result.exit_code == 1
    assert result.stdout == ""
    assert "query: definition of 'no_such_symbol' not found" in result.stderr


def test_cli_invalid_name_exits_one(monkeypatch: pytest.MonkeyPatch) -> None:
    _require_verible()
    _replay(monkeypatch)
    result = _invoke("find-references", "a..b")
    assert result.exit_code == 1
    assert "query: invalid symbol name 'a..b'" in result.stderr


def test_cli_find_references(monkeypatch: pytest.MonkeyPatch) -> None:
    _require_verible()
    _replay(monkeypatch)
    result = _invoke("find-references", "xref_top.state", "--frontend", "verible")
    assert result.exit_code == 0, result.output
    results = json.loads(result.stdout)["results"]
    assert [r["location"]["start_line"] for r in results] == [13, 14, 19, 22]
    assert results[0]["definition"]["qualified_name"] == "xref_top.state"


def test_cli_empty_answers_for_existing_symbol_exit_zero(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _require_verible()
    _replay(monkeypatch)
    for verb in ("find-references", "callers-of"):
        result = _invoke(verb, "never_called")
        assert result.exit_code == 0, result.output
        assert json.loads(result.stdout)["results"] == []


def test_cli_unknown_symbol_exits_one(monkeypatch: pytest.MonkeyPatch) -> None:
    _require_verible()
    _replay(monkeypatch)
    for verb in ("find-references", "callers-of"):
        result = _invoke(verb, "no_such_symbol")
        assert result.exit_code == 1
        assert "query: symbol 'no_such_symbol' not found" in result.stderr


def test_cli_callers_of(monkeypatch: pytest.MonkeyPatch) -> None:
    _require_verible()
    _replay(monkeypatch)
    result = _invoke("callers-of", "bump")
    assert result.exit_code == 0, result.output
    results = json.loads(result.stdout)["results"]
    assert [(r["kind"], r["scope"]) for r in results] == [
        ("call", "xref_leaf"),
        ("call", "xref_top"),
    ]


def test_cli_missing_extractor_is_actionable(monkeypatch: pytest.MonkeyPatch) -> None:
    _require_verible()
    monkeypatch.setattr(kythe, "find_binary", lambda name: None)
    result = _invoke("find-definition", "bump")
    assert result.exit_code == 1
    assert result.stdout == ""
    assert f"kythe: {KYTHE_EXTRACTOR} not found on PATH or in vendor/verible/" in (
        result.stderr
    )
    assert "scripts/fetch_verible.py" in result.stderr


def test_cli_partial_index_is_flagged_on_stderr_and_stdout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The extractor crashed after the package: two files have no data."""
    _require_verible()
    _replay(monkeypatch, keep={PKG}, stderr=CANNED_STDERR, returncode=1)
    result = _invoke("find-definition", "bump")
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["complete"] is False
    assert payload["unindexed_files"] == [LEAF, TOP]
    assert payload["diagnostics"] == [
        "'c4.svh' not in any of the 1 include paths",
        f"{KYTHE_EXTRACTOR} exited with status 1",
    ]
    assert "kythe: cross-reference data is incomplete" in result.stderr
    assert f"kythe: no cross-reference data for {TOP}" in result.stderr
    # A miss over a partial index says so.
    miss = _invoke("find-definition", "xref_top.state")
    assert miss.exit_code == 1
    assert "cross-reference data is incomplete" in miss.stderr.splitlines()[-1]


def test_cli_slang_frontend_still_exits_two() -> None:
    result = _invoke("find-definition", "bump", "--frontend", "slang")
    assert result.exit_code == 2
    assert "frontend:" in result.stderr


def test_render_json_carries_xref_only_for_kythe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _require_verible()
    _replay(monkeypatch)
    base = ["--top", "xref_top", "-f", str(FIXTURE / "files.f")]
    runner = CliRunner()
    with_xref = runner.invoke(app, [*base, "--format", "json", "--frontend", "kythe"])
    plain = runner.invoke(app, [*base, "--format", "json"])
    assert with_xref.exit_code == 0, with_xref.output
    assert plain.exit_code == 0, plain.output
    kythe_view = json.loads(with_xref.stdout)
    verible_view = json.loads(plain.stdout)
    schema = json.loads(
        (Path(__file__).parent.parent / "schemas" / "view-v1.json").read_text()
    )
    jsonschema.validate(instance=kythe_view, schema=schema)
    assert "xref" not in verible_view
    xref = kythe_view.pop("xref")
    assert xref["complete"] is True
    assert {d["qualified_name"] for d in xref["definitions"]} >= {
        "xref_pkg.bump",
        "xref_top.state",
    }
    assert kythe_view == verible_view
    tree_k = runner.invoke(app, [*base, "--frontend", "kythe"])
    tree_v = runner.invoke(app, base)
    assert tree_k.stdout == tree_v.stdout


# --- integration: the real extractor ------------------------------------------


def test_real_extractor_matches_canned_fold() -> None:
    _require_extractor()
    table = parse_to_modules([Path(f) for f in FILES], frontend=Frontend.kythe)
    structural = parse_to_modules([Path(f) for f in FILES], frontend=Frontend.verible)
    assert table.modules_by_name == structural.modules_by_name
    assert structural.xref is None
    assert table.xref is not None and table.xref.complete
    canned = _canned_index(csts=_csts())
    assert table.xref.definitions == canned.definitions
    assert table.xref.references == canned.references


def test_real_extractor_cli_verbs() -> None:
    _require_extractor()
    calls = _invoke("callers-of", "xref_pkg.bump")
    assert calls.exit_code == 0, calls.output
    assert [r["scope"] for r in json.loads(calls.stdout)["results"]] == [
        "xref_leaf",
        "xref_top",
    ]
    defn = _invoke("find-definition", "xref_top.state")
    assert defn.exit_code == 0, defn.output


def test_real_extractor_missing_include_marks_index_incomplete() -> None:
    _require_extractor()
    result = CliRunner().invoke(
        app,
        [
            "query",
            "find-references",
            "uses_inc.t",
            "--top",
            "uses_inc",
            "--filelist",
            str(INCOMPLETE / "files.f"),
        ],
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["complete"] is False
    assert payload["unindexed_files"] == []
    assert any("absent_defs.svh" in d for d in payload["diagnostics"])
    assert [r["location"]["start_line"] for r in payload["results"]] == [11, 12]
    assert "kythe: cross-reference data is incomplete" in result.stderr
