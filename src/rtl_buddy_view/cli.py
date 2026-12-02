"""Typer CLI for ``rtl-buddy-view``.

Phase 4 (#17) surface::

    rtl-buddy-view --top <module> --filelist <file> \\
                   [--format tree|dot|mermaid|json] [--output <path>] \\
                   [--frontend verible|slang|kythe] \\
                   [--overlay name=path]... \\
                   [--list-overlays] \\
                   [--clock-legend] [--block-diagram [--prune-flags]] \\
                   [--params all|none]

``--overlay name=path`` is the single generalized hook for every
overlay type — clock, reset, coverage, wave, axi-perf, hints and
phys all ship as built-ins today; third-party overlays register via
the entry-point group. The flag is repeatable;
loaders dispatch through :class:`rtl_buddy_view.overlays.OverlayRegistry`.

The pre-#17 ``--cdc-annotations`` / ``--rdc-annotations`` flags
stay as deprecated aliases: when set, they emit a stderr warning
and rewrite internally to ``--overlay clock=…`` / ``--overlay
reset=…``. They'll be removed in the next major bump.

Two subcommands sit alongside the render callback::

    rtl-buddy-view query <verb> …    # JSON answers over the hierarchy
                                     # (+ find-definition / find-references /
                                     #  callers-of over Kythe cross-refs)
    rtl-buddy-view graph -f <file> --top <module> -o graph.json

``graph`` (#126) exports the design tier of the knowledge graph —
a different artifact from ``--format json``, see
:mod:`rtl_buddy_view.graph_export`.
"""

from __future__ import annotations

import json
import os
import sys
from dataclasses import asdict
from enum import Enum
from pathlib import Path
from typing import IO, Annotated

import typer

from rtl_buddy_view._filelist import FilelistError, parse_filelist
from rtl_buddy_view.axi_perf_annotations import (
    AxiPerfAnnotationsError,
    AxiPerfMap,
)
from rtl_buddy_view.annotations import (
    AnnotationsError,
    DomainMap,
)
from rtl_buddy_view.clock_colors import (
    ClockColorMap,
    ClockColorsError,
    chosen_clock_colors,
)
from rtl_buddy_view.coverage_annotations import (
    DEFAULT_URL_BASE as COVERAGE_DEFAULT_URL_BASE,
    CoverageAnnotationsError,
    CoverageMap,
)
from rtl_buddy_view import graph_export, query
from rtl_buddy_view.extractor import ModuleTable, XrefIndex
from rtl_buddy_view import elk_export
from rtl_buddy_view.frontend import Frontend, parse_to_modules
from rtl_buddy_view.frontend.kythe import (
    KytheExtractError,
    KytheUnavailable,
    attach_xref,
)
from rtl_buddy_view.frontend.verible import VeribleParseError, VeribleUnavailable
from rtl_buddy_view.graph import (
    HierarchyError,
    HierNode,
    build_hierarchy,
    find_tb_top,
)
from rtl_buddy_view.hints import (
    HintMap,
    HintsError,
    apply_hints,
    bind_hint_keys,
    design_names,
    hide_all_params,
    merge_hint_maps,
    resolve_hints,
    scan_pragmas,
)
from rtl_buddy_view.overlays import OverlayError, OverlayRegistry, default_registry
from rtl_buddy_view.phys_annotations import (
    PhysAnnotationsError,
    PhysJoin,
    PhysModel,
    join_hierarchy,
)
from rtl_buddy_view.render import dot as dot_render
from rtl_buddy_view.render import json_render
from rtl_buddy_view.render import mermaid as mermaid_render
from rtl_buddy_view.render import tree as tree_render
from rtl_buddy_view.reset_annotations import (
    ResetAnnotationsError,
    ResetDomainMap,
)
from rtl_buddy_view.wave_annotations import (
    WaveAnnotationsError,
    WaveMap,
)

app = typer.Typer(
    help="RTL hierarchy and connectivity visualization.",
    no_args_is_help=True,
)


class OutputFormat(str, Enum):
    tree = "tree"
    dot = "dot"
    mermaid = "mermaid"
    json = "json"
    elk = "elk"


class ParamsMode(str, Enum):
    """Which parameter overrides a box shows (rtl-buddy-sch#196)."""

    all = "all"
    none = "none"


class CoverageMetric(str, Enum):
    """Which coverage channel drives the viewer's heatmap tint."""

    lines = "lines"
    branches = "branches"
    toggles = "toggles"


def _version_callback(value: bool) -> None:
    """Print ``rtl-buddy-view <X.Y.Z>`` and exit, for ``--version``.

    Eager so it fires before the required-option validation in
    ``main()``. Downstream consumers (rtl_buddy's tool_manifest)
    probe this to enforce a version floor, so the format is a
    contract: the literal ``rtl-buddy-view`` followed by the
    importlib.metadata version string. The literal survives the
    distribution rename to ``rtl-buddy-sch`` — released rtl_buddy
    matches ``rtl-buddy-view\\s+<ver>`` and must keep parsing.
    """
    if not value:
        return
    import rtl_buddy_view

    typer.echo(f"rtl-buddy-view {rtl_buddy_view.__version__}")
    raise typer.Exit(code=0)


@app.callback(invoke_without_command=True)
def main(
    ctx: typer.Context,
    version: bool = typer.Option(
        False,
        "--version",
        callback=_version_callback,
        is_eager=True,
        help="Print the rtl-buddy-view version and exit.",
    ),
    top: str = typer.Option(
        None,
        "--top",
        "-t",
        help="DUT top module name. When --tb-top is also set, the "
        "renderer elaborates from --tb-top and records this name in "
        "view.json::dut_top so the SPA can mark every DUT instance. "
        "When --tb-top is unset, the renderer elaborates from --top "
        "(today's behaviour). At least one of --top or --tb-top is "
        "required.",
    ),
    tb_top: str = typer.Option(
        None,
        "--tb-top",
        help="Testbench top module name. Independent of --top: when "
        "set on its own, the renderer elaborates from this module and "
        "records view.json::tb_top; overlays (CDC, AXI perf, ...) "
        "still anchor under their own design_top at load time by "
        "walking nodes[] for module-name matches. Combine with --top "
        "to record both anchors.",
    ),
    filelist: Path | None = typer.Option(
        None,
        "--filelist",
        "-f",
        exists=True,
        readable=True,
        help="Path to a filelist (one source file per line; "
        "rtl-buddy filelist conventions to be honored once the "
        "Verible frontend lands — see issue #1).",
    ),
    output_format: OutputFormat = typer.Option(
        OutputFormat.tree,
        "--format",
        case_sensitive=False,
        help="Output format. tree = ASCII; dot = Graphviz; "
        "mermaid = markdown-embeddable flowchart; json = "
        "machine-readable (rtl_buddy consumes this); elk = "
        "engine-neutral ELK-shaped schematic payload with ports, "
        "pins and bus widths, for an elkjs canvas (docs/elk-json-v1.md).",
    ),
    output_path: Path | None = typer.Option(
        None,
        "--output",
        "-o",
        help="Write the rendered diagram to this file (default: stdout).",
    ),
    frontend: Frontend = typer.Option(
        Frontend.verible,
        "--frontend",
        case_sensitive=False,
        help="Parser frontend. verible (default) operates on the source "
        "CST; slang (Phase 2) is the elaborated fallback; kythe is the "
        "verible parse plus cross-references from "
        "verible-verilog-kythe-extractor (emitted as the `xref` block "
        "with --format json; other formats are unchanged).",
    ),
    overlays_flag: list[str] = typer.Option(
        [],
        "--overlay",
        help="Overlay annotation in the form name=path "
        "(repeatable). Examples: --overlay clock=clock-map.json, "
        "--overlay reset=reset-map.json. Run --list-overlays for "
        "the names this binary supports.",
    ),
    list_overlays: bool = typer.Option(
        False,
        "--list-overlays",
        help="Print the registered overlays + their schema versions and exit.",
    ),
    cdc_annotations: Path | None = typer.Option(
        None,
        "--cdc-annotations",
        exists=True,
        readable=True,
        help="(Deprecated; use --overlay clock=PATH.) Clock-domain map "
        "JSON from `rtl-buddy-cdc --emit-domain-map`.",
        hidden=True,
    ),
    rdc_annotations: Path | None = typer.Option(
        None,
        "--rdc-annotations",
        exists=True,
        readable=True,
        help="(Deprecated; use --overlay reset=PATH.) Reset-domain map "
        "JSON from `rtl-buddy-cdc --emit-reset-domain-map`.",
        hidden=True,
    ),
    coverage_metric: CoverageMetric = typer.Option(
        CoverageMetric.lines,
        "--coverage-metric",
        case_sensitive=False,
        help="Coverage overlay only: which channel (lines, branches, "
        "toggles) drives the heatmap tint. Recorded in "
        "view.json::overlay_meta.coverage.metric for the web viewer. "
        "No effect without --overlay coverage=PATH.",
    ),
    coverage_url_base: str = typer.Option(
        COVERAGE_DEFAULT_URL_BASE,
        "--coverage-url-base",
        help="Coverage overlay only: Coverview server base URL used "
        "to build per-node deep links (default: the Coverview dev "
        "server address).",
    ),
    clock_legend: bool = typer.Option(
        False,
        "--clock-legend",
        help="Dot format only: emit a side legend listing each clock "
        "with its assigned color swatch. No effect without a clock overlay.",
    ),
    block_diagram: bool = typer.Option(
        False,
        "--block-diagram",
        help="Dot format only: render a documentation block diagram "
        "instead of the instantiation tree. Nesting becomes "
        "containment (each non-leaf instance is its own box) and the "
        "arrows show sibling-to-sibling dataflow — which block drives "
        "which net — rather than parent-to-child port maps. Ignored "
        "with a warning for other formats.",
    ),
    params_mode: ParamsMode = typer.Option(
        ParamsMode.all,
        "--params",
        case_sensitive=False,
        help="Dot and mermaid only: which parameter overrides each box "
        "shows. all (default) shows every override, narrowed per "
        "module or instance by a '// rbsch: params=…' pragma; none "
        "shows no parameter rows anywhere, overriding the pragmas. "
        "JSON / ELK payloads always carry every override.",
    ),
    prune_flags: bool = typer.Option(
        False,
        "--prune-flags",
        help="With --block-diagram: draw no boundary flag for a root "
        "port that no edge lands on — typically clock and reset ports "
        "whose edges the dataflow classifier drops. A flag an edge or "
        "CDC / RDC arrow names is always kept, and so is one whose "
        "port the top's own assign / always logic reads or writes.",
    ),
    no_pragmas: bool = typer.Option(
        False,
        "--no-pragmas",
        help="Ignore in-source '// rbsch:' diagram pragmas (leaf, "
        "collapse, hide, label=…). They are scanned automatically "
        "from the filelist's sources and rewrite the hierarchy for "
        "every format; this is the escape hatch for seeing the "
        "design as written. Does not affect --overlay hints=PATH.",
    ),
) -> None:
    """Render the hierarchy of ``--top`` to ``--format``."""
    # A subcommand (``query``) is being dispatched — the render
    # options on this callback are unused defaults, so the required-
    # option validation below must not fire.
    if ctx.invoked_subcommand is not None:
        return

    registry = default_registry()

    if list_overlays:
        for overlay in registry:
            source = registry.source_of(overlay.name)
            typer.echo(f"{overlay.name}\t{overlay.schema_version}\t({source})")
        raise typer.Exit(code=0)

    # `--filelist` and at least one of `--top` / `--tb-top` are
    # mandatory for actual rendering, but `--list-overlays` is a pure
    # diagnostic so we accept the invocation without them. Validate
    # here instead of marking the options as required at the typer
    # level.
    if filelist is None:
        typer.echo("error: --filelist is required", err=True)
        raise typer.Exit(code=2)
    if top is None and tb_top is None:
        typer.echo("error: --top or --tb-top is required", err=True)
        raise typer.Exit(code=2)

    if block_diagram and output_format is not OutputFormat.dot:
        # Additive flag, so an ignored value must never be silent —
        # a user asking for a block diagram and getting a tree back
        # deserves to know which half of the request was dropped.
        typer.echo(
            f"warning: --block-diagram applies to --format dot only "
            f"(got {output_format.value}); ignoring",
            err=True,
        )
        block_diagram = False
    if prune_flags and not block_diagram:
        typer.echo(
            "warning: --prune-flags applies to --block-diagram only; ignoring",
            err=True,
        )
        prune_flags = False
    if params_mode is ParamsMode.none and output_format not in (
        OutputFormat.dot,
        OutputFormat.mermaid,
    ):
        typer.echo(
            f"warning: --params applies to --format dot and mermaid only "
            f"(got {output_format.value}); ignoring",
            err=True,
        )
        params_mode = ParamsMode.all

    overlay_specs = _collect_overlays(overlays_flag, cdc_annotations, rdc_annotations)

    annotations: dict[str, object] = {}
    for name, path in overlay_specs:
        try:
            overlay = registry.get(name)
        except OverlayError as e:
            typer.echo(f"overlay: {e}", err=True)
            raise typer.Exit(code=1) from None
        try:
            annotations[name] = overlay.load(path)
        except (
            AnnotationsError,
            ResetAnnotationsError,
            AxiPerfAnnotationsError,
            WaveAnnotationsError,
            CoverageAnnotationsError,
            PhysAnnotationsError,
            HintsError,
            ClockColorsError,
        ) as e:
            # Loader exceptions carry the overlay's own prefix in
            # their message; we just qualify with the overlay name
            # here so the user sees which artefact failed when
            # multiple --overlay flags were supplied.
            typer.echo(f"overlay {name}: {e}", err=True)
            raise typer.Exit(code=1) from None

    table = _parse_design_or_exit(filelist, frontend)

    # (The option is declared ``str`` with a ``None`` default — the
    # typer convention here — so narrow before rebinding.)
    detected_tb_top = _resolve_tb_top(table, top, tb_top)
    if detected_tb_top is not None:
        tb_top = detected_tb_top

    # The rendered root is whatever ``--tb-top`` resolved to; when only
    # --top is supplied, fall back to DUT-rooted (byte-identical to the
    # pre-tb-top behaviour). Both names survive into view.json as
    # descriptive fields regardless of which was used as the root.
    rendered_top = tb_top if tb_top is not None else top

    root = _build_hierarchy_or_exit(table, rendered_top)

    # Diagram hints (epic #159) rewrite the *graph*, not the render,
    # so they apply once here and every format sees the same design.
    # In-source pragmas are the default input (the sources are
    # already named by the filelist); the sidecar overlay is the
    # override for IP whose source can't carry comments.
    root, hint_map = _apply_hints_or_warn(
        root,
        table,
        filelist,
        no_pragmas=no_pragmas,
        sidecar=annotations.get("hints"),
    )
    if params_mode is ParamsMode.none:
        # After the hint rewrite, so it beats every ``params=`` pragma.
        root = hide_all_params(root)

    domain_map: DomainMap | None = annotations.get("clock")  # type: ignore[assignment]
    reset_map: ResetDomainMap | None = annotations.get("reset")  # type: ignore[assignment]
    axi_perf_map: AxiPerfMap | None = annotations.get("axi-perf")  # type: ignore[assignment]
    wave_map: WaveMap | None = annotations.get("wave")  # type: ignore[assignment]
    coverage_map: CoverageMap | None = annotations.get("coverage")  # type: ignore[assignment]
    phys_model: PhysModel | None = annotations.get("phys")  # type: ignore[assignment]

    # The overlay protocol's load(path) has no channel for CLI knobs,
    # so the Coverview URL base is assigned post-load. Deep links in
    # view.json and the overlay_meta block both read it from the map.
    if coverage_map is not None:
        coverage_map.url_base = coverage_url_base

    # Phase 7b (rtl-buddy/rtl-buddy-sch#22): the physical overlay is the
    # one built-in whose join is a walk of the whole hierarchy rather
    # than a per-node lookup, so it happens once, here, against the
    # *hint-rewritten* root — a collapsed subtree is one scope, and its
    # leaf rows must roll up into it rather than into nodes the diagram
    # no longer shows.
    phys_join: PhysJoin | None = None
    if phys_model is not None:
        phys_join = join_hierarchy(phys_model, root)
        for note in phys_join.meta["notes"]:
            typer.echo(f"overlay phys: {note}", err=True)

    # Phase 6e (#99): TB-context clock + reset map. When a
    # ``tb_clock_map.json`` is loaded via ``--overlay clock-tb=…``,
    # merge its TB-side clock + reset entries into the DUT-side
    # maps. DUT-side wins inside every DUT instance (the rule pinned
    # by #99's TB-overlay story); TB-side fills outside. The renderer
    # then sees one unified DomainMap / ResetDomainMap, so existing
    # per-node clock/reset contribution code paths apply unchanged.
    from rtl_buddy_view.tb_clock_map import (
        TbClockMap,
        merge_into_domain_map,
        merge_into_reset_map,
    )

    tb_clock_map_raw = annotations.get("clock-tb")
    tb_clock_map: TbClockMap | None = (
        tb_clock_map_raw if isinstance(tb_clock_map_raw, TbClockMap) else None
    )
    if tb_clock_map is not None:
        domain_map = merge_into_domain_map(
            domain_map,
            tb_clock_map,
            root=root,
            dut_top_module=top,
            warn_stream=sys.stderr,
        )
        if tb_clock_map.resets:
            reset_map = merge_into_reset_map(
                reset_map,
                tb_clock_map,
                root=root,
                dut_top_module=top,
                warn_stream=sys.stderr,
            )
    # Author-chosen clock colours (rtl-buddy-sch#196): the overlay map
    # over ``// rbsch: clock color=…`` pragmas on the clock ports of the
    # rendered root or the domain map's design top.
    clock_color_map = annotations.get("clock-colors")
    clock_colors = chosen_clock_colors(
        domain_map,
        hints=hint_map,
        modules=(root.module_name,)
        + ((domain_map.design_top,) if domain_map is not None else ()),
        overlay=clock_color_map if isinstance(clock_color_map, ClockColorMap) else None,
    )

    # Carry the original axi-perf.json path through to the JSON
    # renderer so view.json can carry a top-level `axi_perf.source`
    # field — the SPA's "Open in marimo" button reads it to skip the
    # test/suite_dir prompts (Phase 2.5 of the marimo umbrella).
    axi_perf_source: Path | None = None
    for name, path in overlay_specs:
        if name == "axi-perf":
            axi_perf_source = path
            break

    sink: IO[str]
    if output_path is None:
        sink = sys.stdout
        _render(
            root,
            output_format,
            sink,
            domain_map,
            reset_map,
            axi_perf_map,
            wave_map,
            clock_legend,
            top,
            tb_top,
            axi_perf_source=axi_perf_source,
            module_table=table,
            coverage_map=coverage_map,
            coverage_metric=coverage_metric.value,
            phys_join=phys_join,
            block_diagram=block_diagram,
            hints=hint_map,
            clock_colors=clock_colors,
            prune_flags=prune_flags,
        )
    else:
        with output_path.open("w") as sink:
            _render(
                root,
                output_format,
                sink,
                domain_map,
                reset_map,
                axi_perf_map,
                wave_map,
                clock_legend,
                top,
                tb_top,
                axi_perf_source=axi_perf_source,
                module_table=table,
                coverage_map=coverage_map,
                coverage_metric=coverage_metric.value,
                phys_join=phys_join,
                block_diagram=block_diagram,
                hints=hint_map,
                clock_colors=clock_colors,
                prune_flags=prune_flags,
            )


def _collect_overlays(
    overlay_args: list[str],
    cdc_alias: Path | None,
    rdc_alias: Path | None,
) -> list[tuple[str, Path]]:
    """Parse + canonicalise the user's overlay specs.

    Resolves the two deprecated aliases (``--cdc-annotations`` /
    ``--rdc-annotations``) into the new ``--overlay name=path`` form
    with a stderr deprecation warning each. Rejects malformed
    ``name=path`` and duplicate names in the same invocation.
    """
    specs: list[tuple[str, Path]] = []
    seen: set[str] = set()

    def _add(name: str, path: Path, *, source_label: str) -> None:
        if name in seen:
            typer.echo(
                f"overlay: duplicate overlay {name!r} "
                f"(supplied via {source_label}); each overlay may "
                f"be passed at most once per invocation",
                err=True,
            )
            raise typer.Exit(code=2)
        seen.add(name)
        specs.append((name, path))

    if cdc_alias is not None:
        typer.echo(
            "warning: --cdc-annotations is deprecated; "
            "use --overlay clock=PATH instead.",
            err=True,
        )
        _add("clock", cdc_alias, source_label="--cdc-annotations")

    if rdc_alias is not None:
        typer.echo(
            "warning: --rdc-annotations is deprecated; "
            "use --overlay reset=PATH instead.",
            err=True,
        )
        _add("reset", rdc_alias, source_label="--rdc-annotations")

    for spec in overlay_args:
        if "=" not in spec:
            typer.echo(
                f"overlay: malformed spec {spec!r} — expected name=path",
                err=True,
            )
            raise typer.Exit(code=2)
        name, _, raw_path = spec.partition("=")
        name = name.strip()
        raw_path = raw_path.strip()
        if not name or not raw_path:
            typer.echo(
                f"overlay: malformed spec {spec!r} — name and path both required",
                err=True,
            )
            raise typer.Exit(code=2)
        path = Path(raw_path)
        # The ``wave`` overlay's path argument carries an optional
        # ``:<time_spec>`` suffix (``foo.vcd:12500ns``), so the
        # literal path string won't exist as a file. Defer the
        # existence check to the wave loader, which strips the time
        # suffix before opening the VCD.
        if name != "wave" and not path.exists():
            typer.echo(
                f"overlay {name}: file not found: {path}",
                err=True,
            )
            raise typer.Exit(code=1)
        _add(name, path, source_label=f"--overlay {name}=…")

    return specs


def _render(
    root,
    fmt: OutputFormat,
    sink: IO[str],
    domain_map: DomainMap | None,
    reset_map: ResetDomainMap | None,
    axi_perf_map: AxiPerfMap | None,
    wave_map: WaveMap | None,
    clock_legend: bool,
    dut_top: str | None,
    tb_top: str | None,
    *,
    axi_perf_source: Path | None = None,
    module_table: ModuleTable | None = None,
    coverage_map: CoverageMap | None = None,
    coverage_metric: str = "lines",
    phys_join: PhysJoin | None = None,
    block_diagram: bool = False,
    hints: HintMap | None = None,
    clock_colors: dict[str, str] | None = None,
    prune_flags: bool = False,
) -> None:
    # The coverage overlay contributes to view.json only (the web
    # viewer paints the heatmap); tree/dot/mermaid output is
    # byte-identical with or without it. The phys overlay adds one
    # suffix to the ASCII tree on top of that — dot / mermaid stay
    # untouched there too.
    if fmt is OutputFormat.tree:
        tree_render.render(
            root,
            sink,
            domain_map=domain_map,
            reset_map=reset_map,
            phys_join=phys_join,
        )
    elif fmt is OutputFormat.dot:
        dot_render.render(
            root,
            sink,
            domain_map=domain_map,
            reset_map=reset_map,
            axi_perf_map=axi_perf_map,
            with_legend=clock_legend,
            block_diagram=block_diagram,
            module_table=module_table,
            hints=hints,
            clock_colors=clock_colors,
            prune_flags=prune_flags,
        )
    elif fmt is OutputFormat.mermaid:
        mermaid_render.render(
            root,
            sink,
            domain_map=domain_map,
            reset_map=reset_map,
            clock_colors=clock_colors,
        )
    elif fmt is OutputFormat.elk:
        # The exporter reads formal pin names and declared widths off
        # the module table, so an absent table is not a degraded
        # payload — it is an empty one. The CLI always supplies it.
        elk_export.render(
            root,
            sink,
            module_table=module_table if module_table is not None else ModuleTable(),
            domain_map=domain_map,
            hints=hints,
        )
    elif fmt is OutputFormat.json:
        json_render.render(
            root,
            sink,
            domain_map=domain_map,
            reset_map=reset_map,
            axi_perf_map=axi_perf_map,
            wave_map=wave_map,
            coverage_map=coverage_map,
            coverage_metric=coverage_metric,
            phys_join=phys_join,
            axi_perf_source=axi_perf_source,
            with_legend=clock_legend,
            module_table=module_table,
            dut_top=dut_top,
            tb_top=tb_top,
            hints=hints,
        )
    else:  # pragma: no cover
        raise ValueError(f"Unknown format: {fmt}")


def _apply_hints_or_warn(
    root: HierNode,
    table: ModuleTable,
    filelist: Path,
    *,
    no_pragmas: bool,
    sidecar: object,
) -> tuple[HierNode, HintMap]:
    """Scan pragmas, merge the sidecar, and rewrite the hierarchy.

    Returns the rewritten root *and* the resolved map: the box
    vocabulary is fully consumed by the rewrite, but the net
    vocabulary (phase 2) is consumed downstream — by the connectivity
    analyzer and the dot/ELK renderers — so the map itself must
    survive to the render call.

    The I/O half of the hint layer: :mod:`rtl_buddy_view.hints` never
    opens a file for the in-source path, so the sources are read here
    and keyed by the same resolved path string the frontend recorded
    in every ``SourceLocation`` — that string equality *is* the
    association, so it must not be re-derived or normalised.

    Unreadable sources are skipped rather than fatal: a file the
    frontend already parsed but that we can't re-read is a hint-layer
    problem, and losing a hint should never lose the diagram.
    """
    # Wildcard keys (``g[*].u_x``) expand against the names the
    # elaborated design actually has — every placement's own unrolling,
    # not only the table's default one (rtl-buddy-sch#217).
    names = design_names(table, root)
    pragma_hints = HintMap()
    if not no_pragmas:
        sources: dict[str, str] = {}
        try:
            files = parse_filelist(filelist)
        except FilelistError:  # pragma: no cover - main() already validated
            files = []
        for path in files:
            try:
                sources[str(path)] = path.read_text()
            except OSError:  # pragma: no cover - raced/permission-denied source
                continue
        pragma_hints = bind_hint_keys(
            resolve_hints(scan_pragmas(sources), table), names
        )

    hints = pragma_hints
    if isinstance(sidecar, HintMap):
        # Sidecar over pragma: pointing at a file on the command line
        # is the more deliberate act, and it's the only lever available
        # for source the author can't edit. Each map is bound on its
        # own first, so a sidecar wildcard still beats a pragma.
        hints = merge_hint_maps(pragma_hints, bind_hint_keys(sidecar, names))

    warnings: list[str] = []
    hinted = apply_hints(root, hints, warnings=warnings)
    for message in list(hints.warnings) + warnings:
        typer.echo(f"hints: {message}", err=True)
    return hinted, hints


def _parse_design_or_exit(filelist: Path, frontend: Frontend) -> ModuleTable:
    """Filelist → ModuleTable with the CLI's error/exit-code contract.

    Shared by the render path (``main``) and every ``query``
    subcommand so both surfaces fail with identical stderr text and
    exit codes: 1 for filelist/parse errors, 2 for a frontend that
    isn't implemented.
    """
    try:
        files = parse_filelist(filelist)
    except FilelistError as e:
        typer.echo(f"filelist: {e}", err=True)
        raise typer.Exit(code=1) from None

    try:
        table = parse_to_modules(files, frontend=frontend)
    except (VeribleUnavailable, VeribleParseError) as e:
        typer.echo(f"verible: {e}", err=True)
        raise typer.Exit(code=1) from None
    except (KytheUnavailable, KytheExtractError) as e:
        typer.echo(f"kythe: {e}", err=True)
        raise typer.Exit(code=1) from None
    except NotImplementedError as e:
        typer.echo(f"frontend: {e}", err=True)
        raise typer.Exit(code=2) from None
    if table.xref is not None:
        _warn_incomplete_xref(table.xref)
    return table


def _warn_incomplete_xref(index: XrefIndex) -> None:
    """Tell the user which files the cross-reference data doesn't cover.

    An incomplete index still answers — the structural parse is whole —
    but every answer drawn from it may be missing entries, so it is
    never presented silently as complete (rtl-buddy/rtl_buddy#199).
    """
    if index.complete:
        return
    typer.echo(
        "kythe: cross-reference data is incomplete; answers may miss "
        "definitions or references in the files below",
        err=True,
    )
    for path in index.unindexed_files:
        typer.echo(f"kythe: no cross-reference data for {path}", err=True)
    for message in index.diagnostics:
        typer.echo(f"kythe: extractor reported: {message}", err=True)


def _resolve_tb_top(
    table: ModuleTable, top: str | None, tb_top: str | None
) -> str | None:
    """Fix up a ``--tb-top`` hint that doesn't name a real module.

    The testbench *config* name (e.g. ``tb_apb``) frequently differs
    from the actual top module (commonly just ``tb_top``), so a
    best-effort hint should still produce a TB-rooted result instead
    of a "module not found" error. Recovers the real top from the
    elaborated design; returns the hint unchanged when it already
    resolves or when detection is ambiguous.

    Shared by the render path and ``graph`` so both surfaces accept
    the same sloppy hint with the same stderr note.
    """
    if tb_top is None or top is None or tb_top in table.modules_by_name:
        return tb_top
    detected = find_tb_top(table, top)
    if detected is None:
        return tb_top
    typer.echo(
        f"tb-top: {tb_top!r} is not a module in the design; "
        f"auto-detected {detected!r} as the testbench top.",
        err=True,
    )
    return detected


def _build_hierarchy_or_exit(table: ModuleTable, top: str) -> HierNode:
    try:
        return build_hierarchy(table, top)
    except HierarchyError as e:
        typer.echo(f"hierarchy: {e}", err=True)
        raise typer.Exit(code=1) from None


# --- `query` subcommands (#198 in rtl_buddy) --------------------------------
#
# Thin CLI over :mod:`rtl_buddy_view.query` so shell pipelines, agents,
# and non-Python tooling can hit the same surface Python consumers get
# from ``import rtl_buddy_view.query`` — without a Python harness.
# Output is JSON on stdout (``source-snippet`` emits plain text: its
# whole point is the line-number-prefixed citation format).

query_app = typer.Typer(
    help="Query the elaborated hierarchy: JSON answers on stdout, "
    "for shell pipelines and agent tool use. Thin wrapper over the "
    "rtl_buddy_view.query Python API.",
    no_args_is_help=True,
)
app.add_typer(query_app, name="query")


_QueryTop = Annotated[
    str,
    typer.Option(
        "--top",
        "-t",
        help="Top module the queried hierarchy is rooted at.",
    ),
]
_QueryFilelist = Annotated[
    Path,
    typer.Option(
        "--filelist",
        "-f",
        exists=True,
        readable=True,
        help="Path to a filelist (one source file per line).",
    ),
]
_QueryFrontend = Annotated[
    Frontend,
    typer.Option(
        "--frontend",
        case_sensitive=False,
        help="Parser frontend (verible|slang|kythe).",
    ),
]


class QueryFormat(str, Enum):
    json = "json"
    tree = "tree"


def _location_payload(node: HierNode) -> dict | None:
    """The module-definition anchor for ``node`` (None for blackboxes)."""
    if node.module is None or node.module.location is None:
        return None
    return asdict(node.module.location)


def _node_payload(node: HierNode, *, with_children: bool = True) -> dict:
    """JSON projection of one :class:`HierNode`.

    Mirrors the per-node field names of view.json v1 (instance_path,
    module_name, instance_name, is_blackbox, param_overrides,
    location) so consumers that already read ``rb hier --format
    json`` output don't learn a second vocabulary. ``children`` is
    nested recursively for ``subtree``; ``instances-of`` omits it.
    """
    payload: dict = {
        "instance_path": node.instance_path,
        "module_name": node.module_name,
        "instance_name": node.instance.name if node.instance is not None else None,
        "is_blackbox": node.is_blackbox,
        "param_overrides": [asdict(po) for po in node.instance.param_overrides]
        if node.instance is not None
        else [],
        "location": _location_payload(node),
    }
    if with_children:
        payload["children"] = [_node_payload(c) for c in node.children]
    return payload


def _emit_json(payload: object) -> None:
    typer.echo(json.dumps(payload, indent=2))


def _subtree_or_exit(root: HierNode, instance_path: str) -> HierNode:
    node = query.subtree(root, instance_path)
    if node is None:
        typer.echo(
            f"query: instance path {instance_path!r} not found "
            f"(hierarchy is rooted at {root.instance_path!r})",
            err=True,
        )
        raise typer.Exit(code=1)
    return node


@query_app.command("find-module")
def query_find_module(
    name: Annotated[str, typer.Argument(help="Module name to look up.")],
    top: _QueryTop,
    filelist: _QueryFilelist,
    frontend: _QueryFrontend = Frontend.verible,
) -> None:
    """Print the module definition (ports, parameters, instances) as JSON.

    Exits 1 with a message on stderr when the module is not defined
    in the filelist's sources. ``--top`` is accepted for surface
    uniformity but module lookup is hierarchy-independent.
    """
    table = _parse_design_or_exit(filelist, frontend)
    module = query.find_module(table, name)
    if module is None:
        typer.echo(f"query: module {name!r} not found", err=True)
        raise typer.Exit(code=1)
    _emit_json(asdict(module))


@query_app.command("subtree")
def query_subtree(
    instance_path: Annotated[
        str,
        typer.Argument(
            help="Dot-separated absolute instance path from the top "
            "(e.g. 'counter.u_ff')."
        ),
    ],
    top: _QueryTop,
    filelist: _QueryFilelist,
    frontend: _QueryFrontend = Frontend.verible,
    output_format: Annotated[
        QueryFormat,
        typer.Option(
            "--format",
            case_sensitive=False,
            help="json = nested node objects; tree = the ASCII renderer "
            "rooted at the matched instance.",
        ),
    ] = QueryFormat.json,
) -> None:
    """Print the hierarchy subtree rooted at an instance path.

    Exits 1 when the path doesn't resolve.
    """
    table = _parse_design_or_exit(filelist, frontend)
    root = _build_hierarchy_or_exit(table, top)
    node = _subtree_or_exit(root, instance_path)
    if output_format is QueryFormat.tree:
        tree_render.render(node, sys.stdout)
    else:
        _emit_json(_node_payload(node))


@query_app.command("instances-of")
def query_instances_of(
    module_name: Annotated[
        str, typer.Argument(help="Module name to find instances of.")
    ],
    top: _QueryTop,
    filelist: _QueryFilelist,
    frontend: _QueryFrontend = Frontend.verible,
) -> None:
    """Print every instance of a module across the hierarchy as a JSON list.

    Blackbox instances are included. An empty list is a valid answer
    (exit 0) — the module exists nowhere under ``--top``.
    """
    table = _parse_design_or_exit(filelist, frontend)
    root = _build_hierarchy_or_exit(table, top)
    nodes = query.instances_of(root, module_name)
    _emit_json([_node_payload(n, with_children=False) for n in nodes])


@query_app.command("port-connections")
def query_port_connections(
    instance_path: Annotated[
        str,
        typer.Argument(help="Dot-separated absolute instance path from the top."),
    ],
    top: _QueryTop,
    filelist: _QueryFilelist,
    frontend: _QueryFrontend = Frontend.verible,
) -> None:
    """Print the port-connection list of one instance as JSON.

    The top node has no instantiation site, so querying it yields
    ``[]`` (exit 0). An unresolvable path exits 1.
    """
    table = _parse_design_or_exit(filelist, frontend)
    root = _build_hierarchy_or_exit(table, top)
    _subtree_or_exit(root, instance_path)
    conns = query.port_connections(root, instance_path)
    _emit_json([asdict(c) for c in conns])


@query_app.command("source-snippet")
def query_source_snippet(
    instance_path: Annotated[
        str,
        typer.Argument(help="Dot-separated absolute instance path from the top."),
    ],
    top: _QueryTop,
    filelist: _QueryFilelist,
    frontend: _QueryFrontend = Frontend.verible,
    context: Annotated[
        int,
        typer.Option(
            "--context",
            min=0,
            help="Lines of surrounding context on each side.",
        ),
    ] = 2,
    line_numbers: Annotated[
        bool,
        typer.Option(
            "--line-numbers/--no-line-numbers",
            help="Prefix each line with its 1-indexed source line number "
            "(the LLM-citation format).",
        ),
    ] = True,
) -> None:
    """Print the module-definition source of an instance, with context.

    Plain text on stdout, line-number-prefixed by default — the same
    citation contract as the Python API's ``source_snippet``. Exits 1
    when the path doesn't resolve or no source is available (blackbox,
    or the file vanished between parse and read).
    """
    table = _parse_design_or_exit(filelist, frontend)
    root = _build_hierarchy_or_exit(table, top)
    node = _subtree_or_exit(root, instance_path)
    loc = node.module.location if node.module is not None else None
    snippet = query.source_snippet(
        loc, context_lines=context, with_line_numbers=line_numbers
    )
    if not snippet:
        suffix = " (blackbox — no module definition)" if node.is_blackbox else ""
        typer.echo(
            f"query: no source available for {instance_path!r}{suffix}",
            err=True,
        )
        raise typer.Exit(code=1)
    typer.echo(snippet)


# --- cross-reference verbs (rtl-buddy/rtl_buddy#199) ------------------------
#
# Symbol lookups over the kythe frontend's definitions / references. They
# always need the cross-reference data, so they load it whatever
# ``--frontend`` says (``verible`` is upgraded to ``kythe``; the
# structural table is identical). Output is one JSON envelope per call:
#
#     {"query": <name as given>, "complete": bool,
#      "unindexed_files": [...], "diagnostics": [...], "results": [...]}
#
# ``complete`` / ``unindexed_files`` / ``diagnostics`` restate the index
# coverage the ``kythe:`` stderr lines already warned about, so a
# consumer reading stdout alone can still tell a partial answer from a
# whole one.


def _parse_with_xref_or_exit(filelist: Path, frontend: Frontend) -> ModuleTable:
    effective = Frontend.kythe if frontend is Frontend.verible else frontend
    table = _parse_design_or_exit(filelist, effective)
    if table.xref is not None:
        return table
    # A structural frontend that doesn't fold cross-references in itself
    # (only slang, a stub that raises before reaching here today).
    try:  # pragma: no cover
        table = attach_xref(table, parse_filelist(filelist))
    except (KytheUnavailable, KytheExtractError) as e:  # pragma: no cover
        typer.echo(f"kythe: {e}", err=True)
        raise typer.Exit(code=1) from None
    assert table.xref is not None  # pragma: no cover
    _warn_incomplete_xref(table.xref)  # pragma: no cover
    return table  # pragma: no cover


def _xref_envelope(name: str, index: XrefIndex, results: list) -> dict:
    return {
        "query": name,
        "complete": index.complete,
        "unindexed_files": list(index.unindexed_files),
        "diagnostics": list(index.diagnostics),
        "results": [asdict(r) for r in results],
    }


def _symbol_lookup_or_exit(table: ModuleTable, name: str) -> tuple[list, list]:
    """(definitions, references) matching ``name``; exit 1 on a bad name."""
    try:
        return query.find_definition(table, name), query.find_references(table, name)
    except ValueError as e:
        typer.echo(f"query: {e}", err=True)
        raise typer.Exit(code=1) from None


def _symbol_miss_exit(name: str, index: XrefIndex, what: str) -> None:
    suffix = (
        ""
        if index.complete
        else " (cross-reference data is incomplete; see the kythe: lines above)"
    )
    typer.echo(f"query: {what} {name!r} not found{suffix}", err=True)
    raise typer.Exit(code=1)


_SymbolName = Annotated[
    str,
    typer.Argument(
        help="Symbol name: a bare identifier (every match) or a "
        "declaration-scope-qualified name with '.' (or '::') separators, "
        "e.g. 'r', 'top.r', 'cfg_pkg.inc' / 'cfg_pkg::inc'.",
    ),
]


@query_app.command("find-definition")
def query_find_definition(
    name: _SymbolName,
    top: _QueryTop,
    filelist: _QueryFilelist,
    frontend: _QueryFrontend = Frontend.verible,
) -> None:
    """Print the declaration site(s) of a symbol as a JSON envelope.

    Needs verible-verilog-kythe-extractor (loaded whatever --frontend
    says). Exits 1 when no definition matches. ``--top`` is accepted
    for surface uniformity; symbol lookup is hierarchy-independent.
    """
    table = _parse_with_xref_or_exit(filelist, frontend)
    assert table.xref is not None
    definitions, _ = _symbol_lookup_or_exit(table, name)
    if not definitions:
        _symbol_miss_exit(name, table.xref, "definition of")
    _emit_json(_xref_envelope(name, table.xref, definitions))


@query_app.command("find-references")
def query_find_references(
    name: _SymbolName,
    top: _QueryTop,
    filelist: _QueryFilelist,
    frontend: _QueryFrontend = Frontend.verible,
) -> None:
    """Print every use site of a symbol (refs, calls, imports) as JSON.

    An empty ``results`` list for a symbol that is declared is a valid
    answer (exit 0); a name that matches neither a definition nor a
    reference exits 1.
    """
    table = _parse_with_xref_or_exit(filelist, frontend)
    assert table.xref is not None
    definitions, references = _symbol_lookup_or_exit(table, name)
    if not definitions and not references:
        _symbol_miss_exit(name, table.xref, "symbol")
    _emit_json(_xref_envelope(name, table.xref, references))


@query_app.command("callers-of")
def query_callers_of(
    symbol: _SymbolName,
    top: _QueryTop,
    filelist: _QueryFilelist,
    frontend: _QueryFrontend = Frontend.verible,
) -> None:
    """Print the call sites of a function or task as JSON.

    Each result's ``scope`` names the caller (the module / function /
    task body the call sits in). An empty list for a symbol that exists
    is a valid answer (exit 0); an unknown symbol exits 1.
    """
    table = _parse_with_xref_or_exit(filelist, frontend)
    assert table.xref is not None
    definitions, references = _symbol_lookup_or_exit(table, symbol)
    if not definitions and not references:
        _symbol_miss_exit(symbol, table.xref, "symbol")
    _emit_json(
        _xref_envelope(symbol, table.xref, [r for r in references if r.kind == "call"])
    )


# --- `graph` verb (rtl-buddy-view#126) --------------------------------------
#
# The design tier of the cross-repo knowledge graph. Deliberately a
# sibling of `query` rather than another `--format`: the output is a
# different *artifact* (a durable, mergeable node-link graph keyed by
# design entities), not another rendering of the same view.json
# payload, and it takes no overlay flags — volatile per-run data
# belongs in the results overlay, never in graph.json.


@app.command("graph")
def graph_cmd(
    filelist: Annotated[
        Path,
        typer.Option(
            "--filelist",
            "-f",
            exists=True,
            readable=True,
            help="Path to a filelist (one source file per line).",
        ),
    ],
    top: Annotated[
        str | None,
        typer.Option(
            "--top",
            "-t",
            help="DUT top module. Roots the export unless --tb-top is given.",
        ),
    ] = None,
    tb_top: Annotated[
        str | None,
        typer.Option(
            "--tb-top",
            help="Testbench top module. When given, the export is rooted "
            "here so the SV testbench hierarchy lands in the graph too. "
            "A hint that isn't a real module is auto-corrected from the "
            "elaborated design.",
        ),
    ] = None,
    output_path: Annotated[
        Path | None,
        typer.Option(
            "--output",
            "-o",
            help="Write graph.json here (parent dirs created). Default: stdout. "
            "A graph-meta.json provenance sidecar is written alongside it.",
        ),
    ] = None,
    frontend: _QueryFrontend = Frontend.verible,
    project_root: Annotated[
        Path | None,
        typer.Option(
            "--project-root",
            exists=True,
            file_okay=False,
            help="Root that node file paths are emitted relative to. "
            "Defaults to the current working directory.",
        ),
    ] = None,
    meta: Annotated[
        bool,
        typer.Option(
            "--meta/--no-meta",
            help="With --output, also write the graph-meta.json sidecar "
            "(input content hashes + generator provenance).",
        ),
    ] = True,
) -> None:
    """Export the elaborated design as a node-link knowledge graph.

    Emits ``graph.json`` v1 (``docs/graph-json-v1.md``): module /
    instance / port / parameter / interface / modport nodes joined by
    ``instantiates``, ``child_of``, ``instance_of``, ``connects``,
    ``implements`` and ``overrides`` edges. The envelope is NetworkX
    node-link JSON, which is what ``graphify merge-graphs`` and
    ``graphify query`` accept.

    Exit codes match the render surface: 1 for a bad filelist / parse
    failure / unresolved top, 2 for a missing top or an unimplemented
    frontend.
    """
    if top is None and tb_top is None:
        typer.echo("error: --top or --tb-top is required", err=True)
        raise typer.Exit(code=2)

    table = _parse_design_or_exit(filelist, frontend)
    tb_top = _resolve_tb_top(table, top, tb_top)
    rendered_top = tb_top if tb_top is not None else top
    assert rendered_top is not None  # guarded above
    root = _build_hierarchy_or_exit(table, rendered_top)

    root_dir = (project_root or Path.cwd()).resolve()
    payload = graph_export.build_graph(
        root,
        table,
        project_root=root_dir,
        project_root_rel=_project_root_rel(root_dir, output_path),
        dut_top=top,
        tb_top=tb_top,
        frontend=frontend.value,
    )

    if output_path is None:
        json.dump(payload, sys.stdout, indent=2)
        sys.stdout.write("\n")
        return

    output_path.parent.mkdir(parents=True, exist_ok=True)
    with output_path.open("w") as sink:
        json.dump(payload, sink, indent=2)
        sink.write("\n")
    if meta:
        meta_path = output_path.with_name(f"{output_path.stem}-meta.json")
        try:
            files = parse_filelist(filelist)
        except FilelistError:  # pragma: no cover - parse already succeeded
            files = []
        meta_payload = graph_export.build_meta(payload, files, project_root=root_dir)
        with meta_path.open("w") as sink:
            json.dump(meta_payload, sink, indent=2)
            sink.write("\n")


def _project_root_rel(project_root: Path, output_path: Path | None) -> str:
    """``graph.project_root_rel``: project root relative to graph.json.

    Node ``file`` fields are project-relative, so a consumer holding
    only the graph file needs one hop to get back to the sources:
    ``dirname(graph.json)/project_root_rel/<node file>``. Writing to
    the contract's ``<root>/artefacts/graph/graph.json`` therefore
    yields ``"../.."``. Streaming to stdout has no anchor to be
    relative to, so it degrades to ``"."`` (i.e. "resolve against
    wherever you save this").
    """
    if output_path is None:
        return "."
    out_dir = output_path.resolve().parent
    try:
        return Path(os.path.relpath(project_root, out_dir)).as_posix()
    except ValueError:  # pragma: no cover - different drives on Windows
        return project_root.as_posix()


# Quiet unused-import warning for the type-only re-export the docstring references.
_ = OverlayRegistry
