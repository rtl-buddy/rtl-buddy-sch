"""SV semantic data model + CST walker.

The frontend layer returns a list of :class:`Module` dataclasses;
everything downstream of this module (graph builder, renderers, query
API) works on these in-memory objects with no further parser
dependency. Source anchors (`(file, line, col)`) are attached to every
node so consumers can cite or jump to the originating SV source.

Phase 1 scope: ``module``, ``port``, ``parameter``, ``instance``,
``port connection`` (named and positional). Generate constructs
(``for`` / ``if`` / ``case``) are kept as a template
(:attr:`Module.generate_body`) and unrolled by
:mod:`rtl_buddy_view.generate` (rtl-buddy-sch#209).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal


@dataclass(frozen=True)
class SourceLocation:
    """File + 1-indexed line/column pair from the source CST.

    All fields after ``file`` are optional so consumers can opt into
    however much precision the frontend gave them. ``end_*`` fields are
    populated when the CST node carries a span rather than a point.
    """

    file: str
    start_line: int | None = None
    start_column: int | None = None
    end_line: int | None = None
    end_column: int | None = None


@dataclass(frozen=True)
class Port:
    name: str
    direction: Literal["input", "output", "inout"] | None
    # Verbatim source slice of the type (e.g. ``"logic [7:0]"``). We
    # don't try to parse type expressions in Phase 1 — the slice is
    # enough for diagram labels and LLM context.
    type_text: str | None
    location: SourceLocation | None
    # SystemVerilog "interface ports" (``test_mem_if.sub m``) are
    # bundles of signals rather than scalar wires. They have no
    # direction (interfaces are bidirectional by construction) and
    # cannot be value-badge-eligible in the wave overlay. Default
    # ``"wire"`` keeps existing producers + consumers untouched;
    # ``port_kind == "interface"`` is the only value that adds the
    # follow-up fields. (rtl-buddy-view#102)
    #
    # ``"interface_signal"`` is the per-signal flattening output of
    # :func:`flatten_interface_ports` (#105): a synthesized scalar
    # port carrying a real ``direction`` pinned by the source
    # interface's modport. ``interface_type`` and ``modport``
    # remain populated so the SPA can render "from <iface>.<mp>"
    # styling.
    port_kind: Literal["wire", "interface", "interface_signal"] = "wire"
    # Populated only when ``port_kind == "interface"``:
    #   - ``interface_type``: the interface name (``test_mem_if``).
    #   - ``modport``: the named modport from the ``.modport`` suffix
    #     (``sub``). May be ``None`` when the source declared a bare
    #     interface port without a modport (``test_mem_if m;``).
    interface_type: str | None = None
    modport: str | None = None


@dataclass(frozen=True)
class Parameter:
    name: str
    # Verbatim source slice of the default value expression
    # (e.g. ``"8"``, ``"`MAX_WIDTH"``). Same rationale as
    # :attr:`Port.type_text`.
    default_text: str | None
    location: SourceLocation | None


@dataclass(frozen=True)
class PortConnection:
    """A single ``.port_name(net_expr)`` (named) or positional binding.

    ``port_name`` is None for positional connections (the index in the
    parent :class:`Instance.port_connections` list is the positional
    index).
    """

    port_name: str | None
    # Verbatim source slice of the net expression. Phase 2 may upgrade
    # this to a parsed expression tree if/when the JSON renderer needs
    # structural info (e.g. for fanout overlays).
    net_expr_text: str
    location: SourceLocation | None


@dataclass(frozen=True)
class ParameterOverride:
    """A single ``.PARAM(value)`` (named) or positional parameter override."""

    param_name: str | None
    value_text: str
    location: SourceLocation | None


@dataclass(frozen=True)
class Instance:
    name: str
    module_name: str
    param_overrides: tuple[ParameterOverride, ...]
    port_connections: tuple[PortConnection, ...]
    location: SourceLocation | None
    # The unresolved generate condition guarding this instance, or
    # ``None`` when it is elaborated unconditionally (rtl-buddy-sch#209).
    # Set only on instances unrolled out of an ``if`` / ``case``
    # generate construct whose condition the parameter evaluator could
    # not decide: every such arm is kept, and this carries the
    # undecided guards joined with ``&&`` (``"USE_FAST"``,
    # ``"!(MODE == 2)"``). Exposed on the hierarchy as
    # :attr:`rtl_buddy_view.graph.HierNode.is_conditional`.
    generate_condition: str | None = None


@dataclass(frozen=True)
class DpiFunction:
    """One ``import "DPI-C"`` / ``export "DPI-C"`` item in a module body.

    DPI is one of the ways a golden model attaches to a design, so
    these declarations are first-class extractor output rather than
    trivia (rtl-buddy-view#127). ``c_symbol`` is the name the C side
    links against: the alias in the
    ``import "DPI-C" c_name = function sv_name(...)`` form, or the SV
    name itself when no alias is given. The same rule applies to
    exports (``export "DPI-C" c_name = function sv_name;``).
    """

    sv_name: str
    c_symbol: str
    direction: Literal["import", "export"]
    # Verbatim source slice of the function/task prototype (e.g.
    # ``"function int c_add(input int a, input int b)"``), trailing
    # ``;`` stripped. Same "don't parse type expressions" rationale
    # as :attr:`Port.type_text`.
    signature: str | None
    location: SourceLocation | None
    # Call sites of the imported function observed inside the
    # declaring module's body — best-effort: only simple
    # (non-hierarchical) function-call references are recorded, and
    # only where the CST makes the match cheap. Always empty for
    # exports (those are called from C).
    call_sites: tuple[SourceLocation, ...] = ()


@dataclass(frozen=True)
class Assign:
    """One ``assign lhs = rhs;`` target inside a module body.

    A single ``assign`` statement may carry several comma-separated
    targets (``assign a = b, c = d;``); each becomes its own
    :class:`Assign`. Both sides are verbatim source slices — same
    "don't parse expressions in the frontend" rationale as
    :attr:`Port.type_text`. The connectivity analyzer
    (:mod:`rtl_buddy_view.connectivity`) is what turns them into
    net-alias groups.

    The same record carries a **procedural** assignment
    (:attr:`Module.procedural_assigns`): its right-hand side flows into
    its left-hand side just the same, while the conditions that steer
    it are kept apart (:attr:`Module.procedural_conditions`).
    """

    lhs_text: str
    rhs_text: str
    location: SourceLocation | None


@dataclass(frozen=True)
class NetDecl:
    """One net or variable declared in a module body.

    ``logic [18:0] cmd_payload_apb;`` and ``wire [2:0] sel;`` both
    land here — one record per *declarator*, so
    ``logic [7:0] a, b;`` yields two entries sharing a
    ``type_text``.

    ``type_text`` is the verbatim source slice of the declared type
    including its packed dimensions (``"logic [18:0]"``,
    ``"wire signed [7:0]"``, ``"wire"``) — same "don't parse type
    expressions in the frontend" rationale as :attr:`Port.type_text`,
    and the same consumer:
    :func:`rtl_buddy_view.connectivity.port_width`.

    Module **ports** are deliberately *not* repeated here — they are
    already :attr:`Module.ports`, and a name declared as both (the
    redundant ``wire [3:0] a;`` a non-ANSI header allows) is recorded
    once, as the port.

    Why the extractor cares: a net driven only by a continuous assign
    has no driving *pin*, so its width is knowable only from its own
    declaration. Without these records a schematic draws no bus slash
    on exactly the bundles worth labelling.
    """

    name: str
    type_text: str | None
    location: SourceLocation | None


@dataclass(frozen=True)
class GenerateLoop:
    """A ``for (genvar …) begin : label … end`` generate construct.

    A template, not an elaboration: the header is kept as source text
    and :mod:`rtl_buddy_view.generate` unrolls it against a parameter
    environment. ``label`` is the block name, or the LRM default
    ``genblk<N>`` (IEEE 1800-2017 § 27.6) when the block is unnamed.
    ``local_nets`` names the nets/variables declared directly in the
    body: each iteration has its own copy, so a binding to one is
    qualified with the iteration's scope (``g[0].w``) when unrolled.
    ``local_params`` are the body's own ``localparam``s.
    """

    label: str
    genvar: str
    init_text: str
    cond_text: str
    step_text: str
    items: tuple["GenerateItem", ...]
    local_nets: tuple[str, ...] = ()
    local_params: tuple[Parameter, ...] = ()
    location: SourceLocation | None = None


@dataclass(frozen=True)
class GenerateArm:
    """One generate block of an ``if`` / ``case`` generate construct.

    ``guards`` is the conjunction that selects this arm, as
    ``(condition source text, required truth value)`` pairs: the
    ``else`` of ``if (A) … else if (B) …`` is ``(("A", False),
    ("B", False))``. Directly nested conditionals (an ``else if``, or
    an ``if`` arm whose only item is another ``if`` without
    ``begin``/``end``) are flattened into extra arms of the outer
    construct, which is how the LRM scopes them. A ``case`` item's
    guard is ``(expr) == (label)``.
    """

    label: str
    guards: tuple[tuple[str, bool], ...]
    items: tuple["GenerateItem", ...]
    local_nets: tuple[str, ...] = ()
    local_params: tuple[Parameter, ...] = ()


@dataclass(frozen=True)
class GenerateConditional:
    """An ``if`` / ``case`` generate construct: mutually exclusive arms."""

    arms: tuple[GenerateArm, ...]
    location: SourceLocation | None = None


@dataclass(frozen=True)
class Module:
    name: str
    ports: tuple[Port, ...]
    parameters: tuple[Parameter, ...]
    instances: tuple[Instance, ...]
    location: SourceLocation | None
    # Cell of any documentation comment immediately preceding the
    # module declaration. Verible's CST preserves leading trivia, so
    # we capture it here for downstream consumers (LLM context, doc
    # generators). May be empty.
    leading_doc: str = ""
    # DPI import/export items declared in the module body (#127).
    # Verible frontend only: the slang frontend is a stub
    # (NotImplementedError, see frontend/slang.py), so there is no
    # slang path to leave this absent from yet.
    dpi_functions: tuple[DpiFunction, ...] = ()
    # Continuous assignments (``assign lhs = rhs;``) in the module
    # body. Additive with a default so every existing construction
    # site (tests, the slang stub, downstream fixtures) keeps
    # working unchanged. Consumed by
    # :func:`rtl_buddy_view.connectivity.scope_connectivity` to hop
    # net aliases when computing sibling-to-sibling dataflow; the
    # JSON renderer deliberately does NOT emit these (JSON_CONTRACT
    # stays untouched).
    assigns: tuple[Assign, ...] = ()
    # Net/variable declarations in the module body (``logic [18:0]
    # payload;``). Additive with a default for the same reason
    # ``assigns`` is. Consumed by
    # :func:`rtl_buddy_view.connectivity.scope_connectivity` to width
    # nets that no pin drives; no renderer emits them, so the JSON /
    # graph / ELK contracts stay untouched.
    net_decls: tuple[NetDecl, ...] = ()
    # Assignments inside ``always`` / ``always_ff`` / ``always_comb`` /
    # ``always_latch`` blocks (``q <= d;``, ``c = a;``, ``c += a;``, and
    # a ``for`` initializer), one :class:`Assign` per statement, in
    # document order. Additive with a default, like ``assigns``.
    # Consumed by :func:`rtl_buddy_view.connectivity.scope_connectivity`
    # as value flow from the right-hand side into the left
    # (rtl-buddy-sch#210); not emitted by any renderer.
    procedural_assigns: tuple[Assign, ...] = ()
    # Verbatim slices of the expressions that steer those blocks
    # without being assigned anywhere: ``if`` and loop conditions,
    # ``case`` selectors and item labels. Deliberately *not* value
    # flow — the reset in ``if (!rst_n)`` would otherwise join every
    # register's data group. Read only to tell which nets the body's
    # logic reads (:func:`rtl_buddy_view.connectivity.logic_nets`).
    procedural_conditions: tuple[str, ...] = ()
    # The module body's instances and assigns **in source order with
    # their generate constructs intact** (rtl-buddy-sch#209). Empty for
    # a module without any generate construct — the flat
    # ``instances`` / ``assigns`` above are then the whole story.
    # When non-empty, ``instances`` and ``assigns`` are this template
    # unrolled against the module's own parameter defaults, and the
    # hierarchy builder re-unrolls it per placement when a parent's
    # overrides change a bound (:func:`rtl_buddy_view.generate.elaborate`).
    generate_body: tuple["GenerateItem", ...] = ()
    # Body-level ``localparam`` (and body ``parameter``) declarations.
    # Header parameters stay in ``parameters``; these feed only the
    # generate evaluator's environment, so no renderer emits them.
    local_params: tuple[Parameter, ...] = ()


#: One entry of a generate template, in source order.
GenerateItem = Instance | Assign | GenerateLoop | GenerateConditional


@dataclass(frozen=True)
class InterfaceSignal:
    """One signal declared inside a SystemVerilog interface body.

    Mirrors :class:`Port` but lives at the interface-body level —
    interface ports flatten down to one synthesized :class:`Port`
    per signal when a modport pins the direction. (#105.)
    """

    name: str
    type_text: str | None
    location: SourceLocation | None


@dataclass(frozen=True)
class Modport:
    """A named modport declaration inside an interface.

    Each tuple holds signal names (declared inside the interface
    body) grouped by direction. A signal may appear in only one of
    the three buckets per modport.
    """

    name: str
    inputs: tuple[str, ...] = ()
    outputs: tuple[str, ...] = ()
    inouts: tuple[str, ...] = ()
    location: SourceLocation | None = None


@dataclass(frozen=True)
class Interface:
    """A SystemVerilog interface declaration. (#105.)

    Captured so that interface ports on instantiated modules can be
    flattened into per-signal :class:`Port`-shaped entries with
    synthesized directions (from the modport). When no matching
    interface entry exists (blackbox interface, parametric type the
    elaborator didn't simplify), consumers fall back to the bundle
    row from #102.
    """

    name: str
    parameters: tuple[Parameter, ...]
    signals: tuple[InterfaceSignal, ...]
    modports: tuple[Modport, ...]
    location: SourceLocation | None


def flatten_interface_ports(
    module: "Module", table: "ModuleTable | None"
) -> tuple[Port, ...]:
    """Expand interface ports on ``module`` into per-signal scalar ports.

    For each port with ``port_kind == "interface"``:

    * If ``table`` is None, or the interface type isn't in
      ``table.interfaces_by_name``, or the named modport isn't in
      that interface, or the modport has no signals → keep the
      original bundle port unchanged. This is the graceful-fallback
      contract from #102.
    * Otherwise → emit one synthesized :class:`Port` per signal in
      the modport. Direction comes from the modport's input/output/inout
      bucket; name is ``"{port.name}.{signal.name}"``; ``port_kind``
      is ``"interface_signal"`` so downstream renderers can apply
      "from interface" styling without confusing it with a bare wire.

    Non-interface ports pass through verbatim. Source order is
    preserved (interface signals slot in where the bundle port sat),
    so block-flow's input/output column layout stays predictable.
    (#105.)
    """
    if not module.ports:
        return module.ports
    interfaces_by_name = table.interfaces_by_name if table is not None else {}
    out: list[Port] = []
    for port in module.ports:
        if port.port_kind != "interface":
            out.append(port)
            continue
        iface = interfaces_by_name.get(port.interface_type or "")
        modport = None
        if iface is not None and port.modport is not None:
            modport = next(
                (mp for mp in iface.modports if mp.name == port.modport),
                None,
            )
        if iface is None or modport is None:
            # Unresolved: keep the bundle row (matches the #102 SPA
            # fallback). When the interface is in scope but the
            # modport name is missing we also can't pin directions —
            # treating it as a bundle is safer than guessing.
            out.append(port)
            continue
        signal_type: dict[str, str | None] = {
            s.name: s.type_text for s in iface.signals
        }
        flattened = _flattened_signals_from_modport(
            port=port, modport=modport, signal_type=signal_type
        )
        if not flattened:
            # Modport without any directional entries — same fallback
            # as an unresolved type. Keeps the bundle visible rather
            # than silently dropping the port.
            out.append(port)
            continue
        out.extend(flattened)
    return tuple(out)


def _flattened_signals_from_modport(
    *,
    port: Port,
    modport: "Modport",
    signal_type: dict[str, str | None],
) -> list[Port]:
    """Build the list of synthesized scalar ports for one modport.

    Helper extracted so :func:`flatten_interface_ports` stays linear
    and the per-direction emit can be reasoned about in isolation.
    """
    flat: list[Port] = []
    for direction, signals in (
        ("input", modport.inputs),
        ("output", modport.outputs),
        ("inout", modport.inouts),
    ):
        for sig_name in signals:
            flat.append(
                Port(
                    name=f"{port.name}.{sig_name}",
                    direction=direction,  # type: ignore[arg-type]
                    type_text=signal_type.get(sig_name),
                    location=port.location,
                    port_kind="interface_signal",
                    interface_type=port.interface_type,
                    modport=port.modport,
                )
            )
    return flat


@dataclass(frozen=True)
class Definition:
    """One declaration site of a named SystemVerilog symbol.

    Populated only by the ``kythe`` frontend (rtl-buddy/rtl_buddy#199),
    which reads ``verible-verilog-kythe-extractor`` output at the
    frontend boundary; nothing here carries a Kythe vname or raw fact.

    ``qualified_name`` is the declaration scope chain joined with ``.``
    — ``cfg_pkg.WIDTH``, ``top.r``, ``cfg_pkg.inc.v`` — i.e. *where the
    symbol is declared*, not an elaborated instance path. ``scope`` is
    that chain minus the last component (``""`` for a symbol declared
    at compilation-unit scope: a module, package, interface, macro).
    Unnamed scopes the extractor cannot name (generate blocks) appear
    as ``anonymous-scope-<N>`` components.

    ``kind`` is one of :data:`XREF_DEFINITION_KINDS`: the Kythe node
    kind, refined against the Verible CST where Kythe is coarse (Kythe
    reports parameters, ports, instances and enum typedefs all as
    ``variable``, and tasks as ``function``).

    ``location`` anchors the declared identifier token itself.
    """

    name: str
    qualified_name: str
    kind: str
    scope: str
    location: SourceLocation


#: Definition kinds the kythe frontend emits. Anything Kythe reports
#: that the frontend does not recognise passes through verbatim.
XREF_DEFINITION_KINDS: tuple[str, ...] = (
    "module",
    "interface",
    "program",
    "package",
    "class",
    "typedef",
    "function",
    "task",
    "parameter",
    "port",
    "argument",
    "instance",
    "genvar",
    "constant",
    "member",
    "variable",
    "macro",
)

#: Reference kinds: a plain use, a function/task call site, and the
#: package named by an ``import pkg::…;`` item.
XREF_REFERENCE_KINDS: tuple[str, ...] = ("ref", "call", "import")


@dataclass(frozen=True)
class Reference:
    """One use site of a named symbol, resolved by the Kythe extractor.

    ``name`` / ``qualified_name`` name the *referenced* symbol (same
    spelling as :attr:`Definition.qualified_name`), so a reference and
    the definition it resolves to share a ``qualified_name``.
    ``definition`` is that definition — the first declaration site in
    source order when a symbol has several (a non-ANSI port declared
    twice) — or ``None`` when the extractor resolved the use to a
    symbol it emitted no declaration anchor for.

    ``kind`` is one of :data:`XREF_REFERENCE_KINDS`. ``scope`` is the
    qualified name of the innermost module / interface / program /
    package / class / function / task whose body contains the use
    (``""`` at compilation-unit scope); ``None`` only when no Verible
    CST was available to place it.
    """

    name: str
    qualified_name: str
    kind: str
    scope: str | None
    location: SourceLocation
    definition: Definition | None = None


@dataclass(frozen=True)
class XrefIndex:
    """Cross-reference data folded in from the Kythe extractor.

    ``indexed_files`` are the input files the extractor produced data
    for; ``unindexed_files`` are input files it produced **nothing**
    for (no cross-reference answer can cover them).  ``diagnostics``
    are the extractor's own error lines (a missing `` `include``, a
    syntax error inside an included file, a non-zero exit): the
    extractor does not say which file they belong to, so any of them
    means some indexed file may be only partially indexed.
    :attr:`complete` is false in either case — callers must surface
    that rather than present a partial answer as the whole story.
    """

    definitions: tuple[Definition, ...] = ()
    references: tuple[Reference, ...] = ()
    indexed_files: tuple[str, ...] = ()
    unindexed_files: tuple[str, ...] = ()
    diagnostics: tuple[str, ...] = ()

    @property
    def complete(self) -> bool:
        return not self.unindexed_files and not self.diagnostics


@dataclass
class ModuleTable:
    """Result of running the frontend over a project's source files.

    Phase 1 returns one of these per ``parse_to_modules`` call. The
    ``modules_by_name`` mapping is what the graph builder consumes;
    ``unresolved`` carries module-name references the extractor saw
    but couldn't resolve to a definition (libraries, blackboxes,
    missing files) — kept around so renderers can mark those nodes
    explicitly rather than silently dropping them.
    """

    modules_by_name: dict[str, Module] = field(default_factory=dict)
    unresolved: set[str] = field(default_factory=set)
    # Populated when the frontend encountered ``interface`` declarations.
    # Keyed by interface name. Consumers (json_render, dot, tree,
    # mermaid) use this to flatten interface ports into per-signal
    # rows via :func:`flatten_interface_ports`. (#105.)
    interfaces_by_name: dict[str, Interface] = field(default_factory=dict)
    # Cross-reference data (definitions + references), populated only
    # by the ``kythe`` frontend (rtl-buddy/rtl_buddy#199). ``None`` —
    # not an empty index — for the verible / slang frontends, so
    # consumers can tell "not asked for" from "asked for, found
    # nothing". Read through :mod:`rtl_buddy_view.query`'s
    # ``find_definition`` / ``find_references`` / ``callers_of``.
    xref: XrefIndex | None = None
