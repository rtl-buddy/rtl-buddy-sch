# rtl-buddy-sch

> **Names, precisely.** The repo and the PyPI distribution are
> **`rtl-buddy-sch`** (releases ≤ 0.5.0 published as
> `rtl-buddy-view`; the repo rename invalidated that PyPI project's
> trusted publisher, so the distribution follows the repo). The hub
> display name is `rtl-buddy-sch` (short: `sch`), alongside siblings
> `rtl-buddy-graph` (`gph`) and `rtl-buddy-coverage` (`cov`) —
> defined in [`viewer/src/displayNames.js`](viewer/src/displayNames.js).
> Everything consumers touch keeps its name: the `rtl-buddy-view`
> console script (a `rtl-buddy-sch` alias also installs), the import
> package `rtl_buddy_view`, the `view.json` artefact, the `/view`
> route, the `tool.name` stamp, and the `view` hub-protocol origin.
> The wire origin becomes `sch` no earlier than protocol v2.

RTL hierarchy and connectivity visualization. Pluggable parser
frontend ([Verible](https://github.com/chipsalliance/verible) for
source-faithful CST, [slang](https://github.com/MikePopoloski/slang)
via [pyslang](https://pypi.org/project/pyslang/) for elaborated views
of generates / parameterized instances, and a `kythe` frontend that adds
go-to-definition / find-references data from Verible's
`verible-verilog-kythe-extractor`) → in-memory hierarchy graph →
four renderers (ASCII tree, Graphviz `.dot`, Mermaid, JSON). With an
optional clock-domain map from [rtl-buddy-cdc](https://github.com/rtl-buddy/rtl-buddy-cdc),
every renderer overlays clock-domain context and flags asynchronous
CDC crossings inline. Integrated into [rtl-buddy](https://github.com/rtl-buddy/rtl_buddy)
as `rb hier` — the recommended entry point for users with a
`models.yaml`-backed project.

## Why

Engineers reviewing an unfamiliar SystemVerilog design want a quick
answer to "what instantiates what, with which parameters, and how
their ports connect" — without firing up a commercial tool (Sigasi
Visualizer, DVT) or paging through RTL by hand. The open-source EDA
stack has strong synthesis (Yosys), simulation (Verilator, Icarus),
and waveform viewing (Surfer, GTKWave) but no first-class source-level
hierarchy browser.

This is **not** netlist visualization. Yosys `show` + netlistsvg
covers the gate-level case beautifully. `rtl-buddy-view` operates one
level up: on the *source* hierarchy, preserving comments, parameter
overrides, and source positions, so the rendered diagram is something
you can hand to an engineer (or an LLM) and have them navigate the
design from.

## Architecture

```
  SV sources + --top
        │
        ▼
  ┌─────────────────┐
  │   frontend      │
  │   ├─ verible    │  verible-verilog-syntax --export_json
  │   │             │  content-hashed CST cache (XDG)
  │   └─ slang      │  pyslang elaborate (Phase 2 fallback)
  └────────┬────────┘
           ▼
  ┌─────────────────┐
  │ extractor       │  Module { name, ports, params, instances,
  │ (CST → model)   │           location }  (frozen dataclasses)
  └────────┬────────┘
           ▼
  ┌─────────────────┐
  │ hierarchy graph │  build_hierarchy(table, top) → HierNode tree
  │                 │  unresolved children → blackbox leaves
  └────────┬────────┘
           │              ┌─ optional: rtl-buddy-cdc domain map
           │              │  (annotations.load_domain_map)
           │              │
           ├─ connectivity │  scope_connectivity(module, table)
           │  (per scope)  │  → sibling dataflow for --block-diagram
           ▼              ▼
  ┌─────────────────────────────────┐
  │ renderers       │ query API     │
  │ tree / dot /    │ walk, subtree,│
  │ mermaid / json  │ port_…, …     │
  └─────────────────────────────────┘
```

Same shape as [rtl-buddy-cdc](https://github.com/rtl-buddy/rtl-buddy-cdc):
pure analyzer at the core, frontend is a thin wrapper, source
anchors carried through every layer.

## Install

```bash
uv sync
# optional elaboration frontend
uv sync --extra slang
# fetch the pinned Verible binary into vendor/
uv run python scripts/fetch_verible.py
```

On macOS, `brew install verible` is also fine — the tool prefers a
PATH binary over the vendored copy.

### Building the wheel with the Vue SPA shipped

The wheel includes a pre-built copy of the Vue 3 viewer SPA so
`rtl_buddy`'s hub (`rb hub start --serve-viewer`) can discover it via
`importlib.resources` without the user passing `--viewer-bundle`. To
build a wheel locally:

```bash
uv run python scripts/prebuild_viewer.py    # npm ci + npm run build + stage
uv build --wheel                            # produces dist/*.whl
```

The prebuild step copies `viewer/dist/*` to `src/rtl_buddy_view/_viewer_bundle/`
(gitignored) and filters out source maps. The `Wheel` CI workflow
runs the same two steps on every PR touching `src/`, `viewer/`, or
`pyproject.toml`, and fails if the published wheel doesn't contain
`_viewer_bundle/index.html` + a JS asset.

Programmatic access from downstream code:

```python
from rtl_buddy_view import viewer_bundle
path = viewer_bundle.path()  # Path | None
```

Returns `None` when iterating from a checkout without a staged
bundle — callers fall back to their own placeholder.

## Use via `rb hier`

If your project already uses [rtl-buddy](https://github.com/rtl-buddy/rtl_buddy),
the recommended entry point is `rb hier <model>` — it derives `--top`
and `--filelist` from the model declared in `models.yaml`, writes the
generated filelist to `artefacts/hier/<model>/hier.f`, and forwards
every renderer flag below. All examples in the Quickstart below
translate to `rb hier <model> --format <fmt>` once the model is
registered.

The wrapper lives at
[`tools/hier_rtl_buddy_view.py`](https://github.com/rtl-buddy/rtl_buddy/blob/main/src/rtl_buddy/tools/hier_rtl_buddy_view.py)
in the rtl-buddy repo and reaches `rtl-buddy-view` via PATH. Install
this package into the same virtualenv so `rb hier` picks it up.

## Quickstart

```bash
# ASCII tree — the fastest way to eyeball a design
uv run rtl-buddy-view \
    --top counter_with_subs \
    --filelist tests/fixtures/counter_with_subs/files.f \
    --format tree

# Graphviz .dot, written to a file for piping through `dot -Tsvg`
uv run rtl-buddy-view \
    --top counter_with_subs \
    --filelist tests/fixtures/counter_with_subs/files.f \
    --format dot --output hier.dot
dot -Tsvg hier.dot -o hier.svg

# Block diagram — dataflow between siblings, nesting as containment
uv run rtl-buddy-view \
    --top blk_top \
    --filelist tests/fixtures/block_diagram_demo/files.f \
    --format dot --block-diagram --output block.dot
dot -Tsvg block.dot -o block.svg

# Mermaid — paste straight into a GitHub PR or README
uv run rtl-buddy-view \
    --top counter_with_subs \
    --filelist tests/fixtures/counter_with_subs/files.f \
    --format mermaid

# Machine-readable JSON (the format `rb hier` consumes)
uv run rtl-buddy-view \
    --top counter_with_subs \
    --filelist tests/fixtures/counter_with_subs/files.f \
    --format json --output hier.json

# ELK schematic payload — blocks, full pinouts and net bundles,
# ready for an elkjs canvas (docs/elk-json-v1.md)
uv run rtl-buddy-view \
    --top blk_top \
    --filelist tests/fixtures/block_diagram_demo/files.f \
    --format elk --output elk.json
```

### Overlays — `--overlay name=path`

Every overlay is dispatched through a single repeatable flag. The
built-ins today are `clock`, `clock-tb`, `clock-colors`, `reset`,
`coverage`, `phys`, `wave`, `axi-perf` and `hints`:

```bash
uv run rtl-buddy-view --list-overlays
# clock    1.0
# phys     1.0
# reset    1.0

uv run rtl-buddy-view \
    --top top \
    --filelist tests/fixtures/two_clock_two_reset_design/files.f \
    --overlay clock=tests/fixtures/two_clock_two_reset_design/clock_map.json \
    --overlay reset=tests/fixtures/two_clock_two_reset_design/reset_map.json \
    --format tree
```

`--list-overlays` enumerates the registered overlay names + their
schema versions. Unknown overlay names surface the registered set
in the error message so typos self-correct. Third-party packages
register additional overlays via the
`rtl_buddy_view.overlays` entry-point group — see
[`docs/overlays.md`](docs/overlays.md) for the protocol + a
worked example.

> **Deprecation note.** The pre-Phase-4 `--cdc-annotations` and
> `--rdc-annotations` flags still work as aliases (with a
> deprecation warning each), rewriting internally to
> `--overlay clock=…` / `--overlay reset=…`. They'll be removed in
> the next major bump.

### Clock-domain overlay (consuming `--overlay clock=…`)

When rtl-buddy-cdc has produced a `--emit-domain-map` JSON for the
same design, the `clock` overlay tints subtree nodes by their
clock domain, tags per-node labels, and marks asynchronous
crossings with `⚠CDC`:

```bash
uv run rtl-buddy-view \
    --top two_clock_design \
    --filelist tests/fixtures/two_clock_design/files.f \
    --overlay clock=tests/fixtures/two_clock_design/domain_map.json \
    --format dot --clock-legend --output two_clock.dot
```

Without `--overlay clock=…` (or with an empty map), output is
byte-identical to the un-annotated case.

From domain-map schema 1.2 (rtl-buddy-cdc#307) each crossing also says
which synchronizer scheme lint recognised (`2ff`, `gray`, `handshake`,
…) and which CDC findings survived waivers. A crossing with a scheme
**and** an empty findings list is drawn as recognised-safe: no `⚠`, a
solid teal edge or outline (the reset-synchroniser teal) and a label
naming the scheme, such as `2FF clk_a→clk_b` (`✓CDC[2FF clk_a→clk_b]`
in the tree). Any other crossing keeps the `⚠CDC` hazard look: no
scheme, findings present, findings `null` (the rules never ran), or a
1.1 map without the keys. A destination with both kinds stays a
hazard and lists only its hazards after the `⚠`. Clock-domain fills
are the same either way.

Each clock in a figure gets a **distinct** pastel swatch, dealt in
sorted clock-name order (the same rule the hub canvas uses), so two
domains of one diagram never share a colour while swatches last;
only a design with more than seven clocks falls back to a stable
name hash. To *choose* colours — a document set where `s_clk` is
always blue — pass a `clock-colors` overlay, or put
`// rbsch: clock color=blue` on the clock's port:

```bash
cat > clock-colors.json <<'JSON'
{"schema_version": "1.0", "clocks": {"s_clk": "blue", "f_clk": "#fde68a"}}
JSON
uv run rtl-buddy-view --top soc_top --filelist soc.f \
    --overlay clock=domain_map.json --overlay clock-colors=clock-colors.json \
    --format dot --block-diagram --clock-legend
```

Colours are a swatch name (`blue`, `green`, `yellow`, `pink`,
`purple`, `orange`, `cyan`) or `#rrggbb`. The fills, cluster
outlines, crossing cells, legend and `--format mermaid` styles of one
figure all use the same assignment.

### Reset-domain overlay (consuming `--overlay reset=…`)

When rtl-buddy-cdc has produced a `--emit-reset-domain-map` JSON for
the same design, the `reset` overlay adds per-flop reset
binding/polarity, reset-synchroniser markers, and `⚠RDC` markers
on reset crossings. Composable with `--overlay clock=…`:

```bash
uv run rtl-buddy-view \
    --top top \
    --filelist tests/fixtures/two_clock_two_reset_design/files.f \
    --overlay clock=tests/fixtures/two_clock_two_reset_design/clock_map.json \
    --overlay reset=tests/fixtures/two_clock_two_reset_design/reset_map.json \
    --format tree
```

Output:

```
top  [clk_b]
├── u_rstgen : rstsync  [clk_b]
│   └── u_sync : ff  [clk_b]  ✓rstsync
└── u_fifo : fifo  [clk_a]
    ├── u_wr_ptr : ff  [clk_a, rst_n↓]
    └── u_rd_ptr : ff  [clk_b, rst_n↓]  ⚠RDC[rst_n:async-deassert]
```

Reset overlay surface, by renderer:

| Format | Reset binding | Synchronizer | RDC crossing |
|---|---|---|---|
| `tree` | `[<reset>↓]` (down for active-low, up for active-high) joined into the clock bracket | `✓rstsync` after the bracket | `⚠RDC[reset:kind]` suffix |
| `dot` | reset bracket line in node label | teal outline (`#0d9488`) + `✓rstsync` line | dashed-orange edge (`#ea580c`); dashed-orange arrow from top frame's reset-port anchor when applicable |
| `mermaid` | reset bracket line in node label | teal stroke + `✓rstsync` line | dashed arrow + orange stroke on destination |
| `json` | per-node `reset` object | per-node `is_reset_synchronizer: true` | per-node `reset_crossings_in[]` |

When CDC and RDC both apply to the same flop, **CDC takes
precedence on stroke / border colour** (silicon-failing
metastability is the more severe hazard), while the RDC marker rides
on the label. The other warning still surfaces — nothing is hidden.

Without `--rdc-annotations`, no reset decoration is emitted; the
output is byte-identical to the clock-only / un-annotated case.

### Coverage overlay (consuming `--overlay coverage=…`)

When rtl_buddy's Verilator coverage flow has produced LCOV data
(`rb -M cov regression --coverage-merge --coverage-coverview`), the
`coverage` overlay rolls it up per module and ships the result in
`view.json` for the web viewer, which tints each node red→green by
covered percentage (gray = no data) and shows per-node progress bars
for lines / branches / toggles plus a [Coverview](https://github.com/rtl-buddy/coverview)
deep link. The path argument accepts any of the three shapes that
flow leaves on disk:

```bash
# a Coverview-typed directory (coverage_line_*.info, coverage_branch_*.info, ...)
uv run rtl-buddy-view \
    --top counter \
    --filelist tests/fixtures/counter_with_subs/files.f \
    --overlay coverage=tests/fixtures/coverage/coverview_regression \
    --format json --output view.json

# ... or the packed archive            --overlay coverage=coverview_regression.zip
# ... or a single combined LCOV file   --overlay coverage=cov_dir/coverage_merged.info
```

Each node whose defining module has LCOV data in range gets an
`overlays.coverage` block:

```json
{
  "lines":    {"covered": 1, "total": 2, "pct": 50.0},
  "branches": {"covered": 1, "total": 2, "pct": 50.0},
  "toggles":  {"covered": 2, "total": 3, "pct": 66.7},
  "coverview_link": "http://localhost:5173/#/verif%2Fblk%2Fcounter.sv?L=5"
}
```

The join is by **source range, not instance path** — LCOV knows
files and lines, never elaborated instances — so all instances of a
module share one rollup. Channels without data are omitted; modules
with no LCOV data at all carry no block and render gray. Two knobs:
`--coverage-metric lines|branches|toggles` selects which channel
drives the viewer's heatmap tint (default `lines`), and
`--coverage-url-base URL` points the deep links at a non-default
Coverview server.

The overlay contributes to `--format json` only — tree / dot /
mermaid output stays byte-identical with or without it. Heatmap
rendering on the desktop formats and coverage diffing against a
baseline are out of scope for v1 (see #20).

To try the full loop in a browser using only in-tree fixtures:

```bash
# 1. produce a view.json the dev viewer can fetch
mkdir -p viewer/public
uv run rtl-buddy-view --top counter \
    --filelist tests/fixtures/counter_with_subs/files.f \
    --overlay coverage=tests/fixtures/coverage/coverview_regression \
    --coverage-url-base http://localhost:5174/ \
    --format json --output viewer/public/coverage_demo_view.json

# 2. serve the viewer and open it
cd viewer && npm install && npm run dev
# → http://localhost:5173/?view=coverage_demo_view.json
#   tick "coverage" in the Overlays panel for the heatmap
```

The hub chip will sit at "connecting…" under plain `npm run dev` —
that's expected (there's no `rb hub` behind the Vite origin) and
nothing coverage-related needs it. For the "Open in Coverview ↗"
deep links to land, run [Coverview](https://github.com/rtl-buddy/coverview)
at the `--coverage-url-base` address **with the matching archive
loaded** — either drop the `coverview_regression.zip` into its file
picker once per tab, or bake the data in the way deployments do
(`embed.py --inject-data <archive>.zip`, then serve `dist/`), which
makes cold deep links resolve with no interaction.

### Physical overlay (consuming `--overlay phys=…`)

When `rb synth` / `rb power` have published a physical model
(`phys-model.json` + its discovery manifest, rtl-buddy/rtl_buddy#558),
the `phys` overlay projects it onto the elaborated hierarchy: **area
and cell counts** from the model's per-RTL-module rows, **power**
rolled up from its per-leaf-instance rows. Point the flag at the
manifest, the model, or the artefact directory holding either:

```bash
uv run rtl-buddy-view \
    --top phys_top \
    --filelist tests/fixtures/phys_design/files.f \
    --overlay phys=tests/fixtures/phys_design/phys-manifest.json \
    --format tree
# phys_top  [area=11.17µm² P=2.86µW]
# ├── u_sub : phys_sub  [area=5.59µm² P=2.52µW]
# │   └── u_leaf : phys_leaf  [area=4.52µm² P=2.43µW]
# └── u_dff : DFF_X1  [area=4.52µm² P=0.27µW]
```

Each node the model measured gets an `overlays.phys` block:

```json
{
  "cell_count": 2,
  "area_um2": 5.586,
  "leakage_uw": 0.0174,
  "internal_uw": 0.0714,
  "switching_uw": 0.0,
  "dynamic_uw": 0.0714,
  "total_uw": 0.0888,
  "leaf_instances": 1,
  "subtree_leakage_uw": 0.0965,
  "subtree_internal_uw": 2.3514,
  "subtree_switching_uw": 0.0675,
  "subtree_dynamic_uw": 2.4189,
  "subtree_total_uw": 2.5154,
  "subtree_leaf_instances": 2
}
```

Two joins, and they are different joins. **Area** matches the node's
module name against the model's RTL-module rows; the producer's area
column already rolls the submodules up, so it is a subtree figure with
no self counterpart — un-rolling it would mean subtracting the
children's areas, and the view carries no instance multiplicity to do
that correctly for an array or a generate loop. **Power** matches the
model's
rootless instance paths — rooted the way the hub's `/phy` pane roots
one — and attributes each leaf row to its nearest enclosing scope,
then rolls the parents up. The instance rows' `module` field holds the
*Liberty cell* (`DFF_X1`), which is joined to nothing: a design with
an RTL module of that name would otherwise collect every flop's power.

A model of another design attaches nothing and says so rather than
guessing, a wrapper top (`--tb-top`) is rooted at the model top's
instance, and a half-filled model (synthesis without power, or the
reverse) contributes the half it has with a note naming the missing
command. The overlay adds one suffix to the ASCII tree and the
`view.json` blocks above; dot / mermaid / elk output stays
byte-identical with or without it.

In the browser the two channels are fill saturation (area) and an
outer ring (power) on the shared heat tokens, with a bivariate legend,
a self-vs-subtree toggle for the power channel, and per-node figures
plus share-of-parent bars in the detail panel. Full contract, composition rules with the
clock / coverage / reset overlays, and limitations:
[`docs/phys-overlay.md`](docs/phys-overlay.md).

## CLI

```
rtl-buddy-view [OPTIONS]

--top, -t TEXT          Top module name. [required]
--filelist, -f PATH     One source file per line; +incdir+/-y/-f rejected.
                        [required]
--format [tree|dot|mermaid|json|elk]
                        Output format. [default: tree]
                        elk = engine-neutral ELK-shaped schematic
                        payload (ports, formal pins, bus widths) for
                        an elkjs canvas; see docs/elk-json-v1.md.
--output, -o PATH       Write to file instead of stdout.
--frontend [verible|slang|kythe]
                        Parser frontend. [default: verible]
                        (slang activation is a Phase 2 follow-up.)
                        kythe = the verible parse plus cross-references
                        (see "Cross-references" below); with
                        --format json they land in a top-level `xref`
                        block, every other format is unchanged.
--overlay name=path     Apply the named overlay. Repeatable.
                        Built-ins: axi-perf, clock, clock-colors,
                        clock-tb, coverage, hints, phys, reset, wave.
                        Examples: --overlay clock=clock-map.json
                                  --overlay reset=reset-map.json
                                  --overlay phys=phys-manifest.json
                                  --overlay clock-colors=colors.json
--list-overlays         List registered overlays + their schema
                        versions and exit.
--cdc-annotations PATH  (Deprecated; use --overlay clock=PATH.)
--rdc-annotations PATH  (Deprecated; use --overlay reset=PATH.)
--clock-legend          Dot-format only: emit a side legend mapping
                        clocks → palette colors. Requires a clock
                        overlay.
--block-diagram         Dot-format only: render a documentation block
                        diagram — nesting as containment, arrows as
                        sibling dataflow — instead of the
                        instantiation tree. Warns and is ignored for
                        other formats.
--prune-flags           With --block-diagram: draw no boundary flag
                        for a root port no edge lands on (clock /
                        reset ports whose edges the classifier
                        drops). Flags an edge or CDC / RDC arrow
                        names are always kept, and so are ports the
                        top's own assign / always logic reads or
                        writes. Warns and is ignored without
                        --block-diagram.
--params [all|none]     Dot and mermaid: which parameter overrides
                        each box shows. all (default) = every one,
                        narrowed by `// rbsch: params=…` pragmas;
                        none = no parameter rows anywhere. JSON / ELK
                        payloads always carry every override. Warns
                        and is ignored for other formats.
--no-pragmas            Ignore in-source `// rbsch:` diagram pragmas
                        (leaf / collapse / hide / label=…), which are
                        otherwise scanned from the filelist's sources
                        for every format. Does not affect
                        --overlay hints=PATH.
--version               Print `rtl-buddy-view <X.Y.Z>` and exit.
```

### `rbsch` pragmas — author-guided diagrams

Inference can't know intent: which blocks are the story, which are
noise, or what a block should be *called* in a design document. A
`// rbsch:` magic comment next to the RTL says so, and gets reviewed
and refactored with the code it describes:

```systemverilog
// rbsch: leaf
module ip_cdc_sync #(parameter int STAGES = 2) (…);

  // rbsch: label="CSR block (PeakRDL)"
  demo_tiny_alu_subsys_csr u_csr (…);

  ip_async_fifo #(.DEPTH(8)) u_afifo (  // rbsch: collapse
```

`leaf` / `collapse` / `hide` rewrite the hierarchy graph, so `tree`,
`dot`, `mermaid` and `json` all agree on what exists; `label` retitles
the box in the dot renderer.

For integration tops, `params=none` / `params="W,DEPTH"` trims a
box's parameter rows, `hide` on a root port drops its boundary flag,
`bundle=apb` on a group of root ports draws them as one flag, and
`// rbsch: clock color=blue` pins a clock's colour — together with
`--params none` and `--prune-flags` they turn a generated
`--block-diagram` into a document figure. The same vocabulary loads from a JSON
sidecar for IP whose source can't carry comments, and wins on
conflict:

```bash
uv run rtl-buddy-view --top demo_tiny_alu_subsys_top \
    --filelist demo.f --format dot --block-diagram \
    --overlay hints=docs/demo.hints.json
```

Sidecar keys reach generate-scoped targets by the name every output
prints — `top.g[0].u_x` for one iteration, `top.g[*].u_x` for all of
them (`*` matches within one dot-separated segment) — and a key that
names nothing in the design warns.

Unknown keys warn on stderr with the known set instead of failing the
run. Full vocabulary, association rules and sidecar schema:
[`docs/rbsch-pragmas.md`](docs/rbsch-pragmas.md).

### `query` subcommands

A thin CLI over the [`rtl_buddy_view.query`](src/rtl_buddy_view/query.py)
Python API, so shell pipelines, agents, and non-Python tooling can ask
the same questions without a Python harness
([rtl_buddy#198](https://github.com/rtl-buddy/rtl_buddy/issues/198)).
Every subcommand takes the same design-loading options as the renderer
(`--top`, `--filelist`, `--frontend`) and prints JSON to stdout —
except `source-snippet`, whose output *is* the line-number-prefixed
citation text.

```sh
rtl-buddy-view query find-module <name>           --top T -f files.f
rtl-buddy-view query subtree <instance.path>      --top T -f files.f [--format json|tree]
rtl-buddy-view query instances-of <module-name>   --top T -f files.f
rtl-buddy-view query port-connections <inst.path> --top T -f files.f
rtl-buddy-view query source-snippet <inst.path>   --top T -f files.f [--context N] [--no-line-numbers]
```

```sh
# every instance of a module, piped through jq
rtl-buddy-view query instances-of counter_ff -t counter -f files.f \
  | jq -r '.[].instance_path'

# cite the module body of an instance, ±2 lines of context
rtl-buddy-view query source-snippet counter.u_ff -t counter -f files.f
```

Exit codes: `0` success (an empty `instances-of` list is a valid
answer), `1` lookup miss / parse failure, `2` usage errors. Node
objects reuse the view.json v1 per-node vocabulary (`instance_path`,
`module_name`, `instance_name`, `is_blackbox`, `param_overrides`,
`location`); `find-module` / `port-connections` serialize the
`extractor` dataclasses verbatim. Consumed downstream by
`rb hier-query` in [rtl_buddy](https://github.com/rtl-buddy/rtl_buddy).

### Cross-references (`--frontend kythe`)

The `kythe` frontend answers the questions the hierarchy can't — where
a net is driven and read, which blocks touch a signal, where a parameter
or typedef is used, what an `import pkg::*` resolves to
([rtl_buddy#199](https://github.com/rtl-buddy/rtl_buddy/issues/199)).
It is the Verible structural parse (the module table is identical) plus
one run of `verible-verilog-kythe-extractor` over the filelist, whose
output is folded into typed `Definition` / `Reference` records on
`ModuleTable.xref`. Kythe is only the wire format; nothing downstream
sees a vname. The extractor ships in the same pinned Verible release
as `verible-verilog-syntax`, so `scripts/fetch_verible.py` installs it
too (PATH still wins).

Three `query` verbs use it. They always load the cross-reference data,
whatever `--frontend` says (`--top` is accepted for uniformity; lookup
is hierarchy-independent):

```sh
rtl-buddy-view query find-definition <name>  --top T -f files.f
rtl-buddy-view query find-references <name>  --top T -f files.f
rtl-buddy-view query callers-of <symbol>     --top T -f files.f
```

**Names.** A symbol is named by its *declaration scope*, components
joined with `.` (`::` is accepted too): `cfg_pkg.WIDTH`, `top.r`,
`cfg_pkg.inc.v`. A name matches when it equals the trailing components
of a symbol's qualified name, so a bare `r` matches every `r` and
`top.r` narrows to module `top`'s. These are declaration scopes, not
instance paths: `sub.a` is port `a` of module `sub`. Generate blocks
appear as `anonymous-scope-<N>` (the extractor doesn't name them).

**Output** is one JSON envelope:

```jsonc
{
  "query": "xref_pkg::bump",
  "complete": true,            // false: some file is not (fully) indexed
  "unindexed_files": [],       // input files with no cross-reference data
  "diagnostics": [],           // the extractor's own error lines
  "results": [ /* Definition (find-definition) or Reference records */ ]
}
```

A `Definition` is `{name, qualified_name, kind, scope, location}`; `kind`
is one of `module interface program package class typedef function task
parameter port argument instance genvar constant member variable macro`.
A `Reference` is `{name, qualified_name, kind, scope, location,
definition}` with `kind` `ref` / `call` / `import`, `scope` the
qualified name of the module / function / task body the use sits in
(for `callers-of`, the caller), and `definition` the record it resolves
to. `location` is the identifier token's `SourceLocation`.

Exit codes: `0` success — including an empty `results` list for a symbol
that exists; `1` for a `find-definition` miss, a name that matches no
symbol at all, an invalid name, a parse failure, or a missing extractor
binary (`kythe: verible-verilog-kythe-extractor not found on PATH or in
vendor/verible/; …`); `2` for an unimplemented frontend (`slang`).

**Incomplete data is never silent.** The extractor skips files it can't
index and reports problems (a missing `` `include``, a syntax error in an
included file) on stderr without naming the file. When that happens the
structural parse still succeeds, every `kythe:`-prefixed stderr line
names the unindexed files and the extractor's messages, and `complete`
is `false` in the envelope (and in view.json's `xref` block).

Known extractor limits: files are indexed in filelist order and names
resolve against what came before (list packages first, as for a
compiler); an `import` in a module *header* (`module m import p::*; (…)`)
is not followed, so uses through it are not reported — put the import
in the module body; references into a generate block by index
(`g[0].w`) and macro uses are not reported.

### `graph` — design knowledge graph

`rtl-buddy-view graph` exports the elaborated design as a node-link
knowledge graph: one node per design *entity* (module, instance,
port, parameter, interface, modport, DPI function), joined by typed
edges (`instantiates`, `child_of`, `instance_of`, `connects`,
`implements`, `overrides`, `imports_dpi`, `exports_dpi`, `calls`).
It is the design tier of the cross-repo graph in [rtl_buddy#375](https://github.com/rtl-buddy/rtl_buddy/issues/375)
([view#126](https://github.com/rtl-buddy/rtl-buddy-view/issues/126)),
and it merges with rtl-buddy's config and binding tiers by node-id
union.

```sh
# DUT-rooted, to stdout
rtl-buddy-view graph -f files.f --top counter

# TB-rooted, to the artefact path the graph contract pins
rtl-buddy-view graph -f files.f --top soc_top --tb-top tb_top \
    --project-root . -o artefacts/graph/graph.json
```

```
--filelist, -f PATH     One source file per line. [required]
--top, -t TEXT          DUT top module. Roots the export unless --tb-top is set.
--tb-top TEXT           Testbench top; roots the export so the TB hierarchy
                        lands in the graph. A wrong hint is auto-corrected.
--output, -o PATH       Write here (parents created) instead of stdout; also
                        writes the <stem>-meta.json provenance sidecar.
--project-root PATH     Root that node file paths are relative to. [default: cwd]
--frontend [verible|slang|kythe]
                        Parser frontend. [default: verible]
--meta / --no-meta      Write the provenance sidecar. [default: --meta]
```

This is *not* another rendering of `view.json` — that one is a
render snapshot keyed by instance; this one is a query index keyed
by design entity. Overlays deliberately don't apply: nothing
per-run (test status, seeds, coverage) goes in `graph.json`. The
envelope is NetworkX node-link JSON, so `graphify merge-graphs` /
`graphify query` and `networkx.node_link_graph(data,
edges="links")` read it as-is. Schema:
[`schemas/graph-v1.json`](schemas/graph-v1.json); full reference:
[`docs/graph-json-v1.md`](docs/graph-json-v1.md).

### `elk.json` v1 (`--format elk`)

The ELK schematic payload: a **nested** node tree (one node per
instance, ELK's compound-node shape) carrying every declared port as
an ELK port with its direction, bit width and clock/reset flag, plus
per-scope net-bundle edges that attach to formal pins rather than box
borders. It is engine-neutral by construction — no `layoutOptions`,
no sizes, no sides — so the consumer (the SPA's elkjs canvas,
rtl-buddy-sch#163 P2) owns every presentation decision. Everything
rtl-buddy-specific lives under a single `rb` key per object, which
keeps the file a valid ELK graph. Full reference:
[`docs/elk-json-v1.md`](docs/elk-json-v1.md).

### `view.json` v1 (`--format json`)

The JSON output is the locked v1 contract that the Phase 5 web
viewer (#18) and `rb hier` consume. Schema lives at
`schemas/view-v1.json`; the full field-by-field reference is in
[`docs/view-json-v1.md`](docs/view-json-v1.md). Each node carries:

- a stable `id` (full instance path), `module`, `instance_name`,
  `is_blackbox`, `parameters` dict, and `ports[]` with `expr` +
  `anchor` joined from the parent instantiation;
- a `source` block with `decl_line` / `decl_col` for the module
  declaration alongside the instance anchor;
- a `link` URI of the form
  `rtlbuddy://open?file=…&line=…&col=…` (the hub in Phase 10b is
  the URI handler);
- an `overlays` block keyed by overlay name with per-node
  metadata.

`overlays_present` at the top level lists the active overlays so a
viewer can render its panel of toggles without scanning every node.

Tree output running on a real terminal also wraps each instance
name in an OSC-8 hyperlink pointing at the same `rtlbuddy://` URI
— click-through into the hub straight from your terminal. Pipes /
redirects auto-disable OSC-8 so plain-text capture stays
machine-readable; `NO_COLOR=1` is also respected.

## Public API

A small surface is exported as a stable, SemVer-covered Python API for downstream rtl-buddy tools that need the same Verible-CST infrastructure (currently [`rtl-buddy-axi-profiler`](https://github.com/rtl-buddy/rtl-buddy-axi-profiler/issues/34) and the upcoming [`rtl-buddy-xeno`](https://github.com/rtl-buddy/rtl-buddy-xeno/issues/4); see [view#109](https://github.com/rtl-buddy/rtl-buddy-view/issues/109) for the promotion rationale). The contract:

| Symbol                                            | Purpose                                                              |
| ------------------------------------------------- | -------------------------------------------------------------------- |
| `rtl_buddy_view.frontend.verible.locate_binary`   | Locate `verible-verilog-syntax` — PATH-first, vendored fallback      |
| `rtl_buddy_view.query.find_definition` / `find_references` / `callers_of` | Cross-reference lookups over a `kythe`-frontend `ModuleTable` (rtl_buddy#199) |
| `rtl_buddy_view.cst_cache.get_or_compute`         | Content-hashed CST cache; takes `verible_binary`, `compute`, `cache_dir` |
| `rtl_buddy_view.cst_cache.cache_root`             | Cache-root path; takes optional `override`                           |
| `rtl_buddy_view.offsets.OffsetIndex`              | Byte-offset → `(line, column)`, UTF-8-correct, O(log n)              |
| `rtl_buddy_view.extractor.SourceLocation`         | Frozen `(file, start_line, start_column, end_line, end_column)`      |

Plus the existing `extractor` dataclasses (`Module`, `Port`, `Parameter`, `Instance`) consumed via the JSON renderer's pinned contract.

Anything **not** in that list (graph internals, renderer internals, the SPA bundle path, the underscore-prefixed modules) is implementation detail and may change without notice. The legacy underscore-prefixed imports (`rtl_buddy_view._cst_cache`, `rtl_buddy_view._offsets`) remain available as deprecation shims for one minor version with a `DeprecationWarning` pointing at the new locations.

### CST cache — shared across rtl-buddy tools

The cache directory is a **shared resource** across any rtl-buddy tool that imports `cst_cache`. Resolution order, decreasing precedence:

1. `cache_dir` keyword argument to `get_or_compute` (caller-injected; the rtl_buddy orchestrator's preferred path — it reads `cfg-cst-cache.dir` from `root_config.yaml` and passes it through).
2. `RTL_BUDDY_CACHE_DIR` environment variable.
3. `RTL_BUDDY_VIEW_CACHE_DIR` (deprecated alias; emits a `DeprecationWarning`).
4. `$XDG_CACHE_HOME/rtl-buddy/sv-cst/` (per the XDG Base Directory spec).
5. `~/.cache/rtl-buddy/sv-cst/` (XDG default).

If only the legacy `<xdg-cache>/rtl-buddy-view/cst/` directory exists on disk, it is read as a one-time fallback with a `DeprecationWarning`. New writes always go to the new path.

`RTL_BUDDY_NO_CACHE=1` disables caching entirely (useful for CI and Verible-overhead measurement); `RTL_BUDDY_VIEW_NO_CACHE` is honoured as a deprecated alias.

Every entry holds the **bare CST tree**, never Verible's raw `--export_json` envelope `{"<path>": {"tree": ...}}`. Because all tools share one key per file content, `get_or_compute` enforces that shape itself: it unwraps an envelope returned by a `compute` callback before storing it, and an envelope-shaped entry written by an older tool reads back as the bare tree and is rewritten in place ([rtl-buddy-sch#186](https://github.com/rtl-buddy/rtl-buddy-sch/issues/186)). As a backstop, the Verible frontend raises a parse error — rather than returning an empty module table — when a file's CST holds no module but its source has an unconditional `module` declaration.

## Versioning & compatibility

Two contracts are versioned independently:

- **The `view.json` payload** is versioned by its `schema_version` field (`schemas/view-v1.json`). `1.x` is backward-compatible: minor bumps only *add* fields, never rename or retype existing ones, so any `1.x` consumer can rely on field presence + type per the schema.
- **The Python API** in [Public API](#public-api) is treated as stable and follows SemVer once the package reaches `1.0`.

While `rtl-buddy-view` is pre-`1.0`, downstream consumers (rtl_buddy, the axi-profiler, xeno) should **pin a floor and guard at runtime rather than cap the upper bound**:

```toml
# good — floor only, no speculative upper cap
rtl-buddy-view >= 0.2.1
```

`0.2.1` is the first PyPI release that clears the `0.2.0` filelist `IsADirectoryError` and ships the compiled SPA. An upper cap like `< 0.3.0` would be a *guess* at where a break lands; pin the known-good floor instead and let the consumer enforce it at runtime by probing `rtl-buddy-view --version` (or `importlib.metadata.version("rtl-buddy-view")`) and raising a clear upgrade error when it sees something older than its floor. Once this package cuts `1.0`, the SemVer-safe range becomes the conventional `>=1,<2`.

The CLI exposes the probe directly:

```console
$ rtl-buddy-view --version
rtl-buddy-view 0.2.1
```

Consumers extract the version with `r"rtl-buddy-view\s+(\d+\.\d+(?:\.\d+)?)"` (the optional third component + the trailing `.devN+g<sha>` tolerate untagged/shallow builds); the same string is available in-process as `rtl_buddy_view.__version__`.

## Roadmap

- **Phase 1** ✅ — Verible frontend, semantic extractor, hierarchy
  graph, ASCII tree + Graphviz renderers, query API.
  ([#1](https://github.com/rtl-buddy/rtl-buddy-view/issues/1))
- **Phase 2** ✅ — Mermaid + JSON renderers, clock-domain overlay
  consuming rtl-buddy-cdc's schema-v1.0 domain map, deterministic
  output across all formats, JSON contract pinned for downstream
  `rb hier`. ([#2](https://github.com/rtl-buddy/rtl-buddy-view/issues/2))
- **Phase 3** ✅ — Reset-domain overlay consuming rtl-buddy-cdc's
  schema-v1.0 reset-domain map: per-flop reset binding + polarity,
  reset-synchroniser markers, dashed-orange RDC edges, and
  combined-overlay rendering across all four output formats.
  ([#3](https://github.com/rtl-buddy/rtl-buddy-view/issues/3))
- **Phase 4** — Generalised overlay plugin layer
  (`--overlay name=path`), locked `view.json` v1 schema, OSC-8
  hyperlinks in the tree renderer.
  ([#17](https://github.com/rtl-buddy/rtl-buddy-view/issues/17))
- **Phase 7b** ✅ — Physical overlay: area as fill saturation, power
  as an outer ring, bivariate legend, self-vs-subtree power toggle, and a
  hierarchy roll-up of the physical model `rb synth` / `rb power`
  publish. ([rtl-buddy/rtl-buddy-sch#22](https://github.com/rtl-buddy/rtl-buddy-sch/issues/22),
  producer epic [rtl-buddy/rtl_buddy#558](https://github.com/rtl-buddy/rtl_buddy/issues/558))

## License

BSD 3-Clause. See `LICENSE`.

### Third-party notices

The wheel ships the compiled Vue SPA, and the Vite build inlines its
runtime npm dependencies into it — so an install of `rtl-buddy-sch`
redistributes third-party code. Most of it is MIT (Vue, Pinia,
Chart.js, `vue-chartjs`), but `@viz-js/viz` is an MIT wrapper around
**Graphviz compiled to WebAssembly**, and Graphviz is **EPL-2.0**.

[`THIRD-PARTY-NOTICES.md`](THIRD-PARTY-NOTICES.md) lists every
redistributed component with its version, license and upstream, spells
out the two-layer viz.js case, and carries the full EPL text. It is
packaged into the wheel's `.dist-info/licenses/` next to `LICENSE`.
