# Workbook slices

[Русский](../ru/slices.md) · **English**

The job canon is `context.json` / `context.md` (schema `1.16.0`) and `graph.json` / `graph.md` (schema `1.7.0`). The slice below is a projection of those files. A route returns it in the response and does not write a second JSON. It does not replace `blocks[].rows`. Cells, AST, and edges are not copied into the slice.

Related documents: [overview](overview.md), [architecture](architecture.md), [graph](graph.md).

## Who reads the slice

The slice is one observation: a row × a period, with the fields below already joined. It does not hand over raw `values[]` and ask the reader to join the axis, `axes`, and the cell.

## Example

The response of `GET /v1/context-jobs/{id}/observations`. The object is not written into the job JSON: it is assembled from the row, that axis's series, and `links` / trace. A timeline row has no `scenario` key.

```json
{
  "schema_version": "observation-2",
  "truncated": false,
  "observations": [
    {
      "row_key": "Operation|10|Operation!r8",
      "label": "Revenue",
      "period_id": "Y5",
      "value": "1234.56",
      "value_status": "cached",
      "normalized_value": "1234560",
      "scale_factor": 1000,
      "unit": {
        "kind": "money",
        "currency": "GBP",
        "scale": "k"
      },
      "formula": {
        "text": "=RC[-1]*(1+Growth)",
        "class": "cross_period",
        "precedents": []
      },
      "source": {
        "sheet": "Operation",
        "cell": "H10"
      },
      "timeline": {
        "axis_id": "Operation!r8",
        "start_date": "2026-01-01",
        "end_date": "2026-12-31"
      }
    }
  ]
}
```

`Y5` is the period key of that axis. A flag on the same period is a separate `flags` entry.

## How to request the slice

Do not put `context.json` or `graph.json` in the prompt. Read graph counters from the passport. Read numbers from observations.

| Route | Schema | What is inside |
| --- | --- | --- |
| `GET /v1/context-jobs?status=&q=` | a list from `meta.json` | Session books. `context.json` is not opened. `q` is a piece of the file name |
| `GET .../summary` | `summary-2` | Workbook counters, graph counters, and warnings: `unresolved.count`, `external.count`, `dangling`, `missing_cached_values`. No `links` and no cell cache |
| `GET .../catalog` | `catalog-2` | Rows and axes without numbers. A period carries `flags` and `group_key`, omitted when empty the same way as the axis in `context.json`. No formula class: one row has a different class per period. Filters: `q` (case-insensitive substring of the row's own label), `sheet`, `limit`, `offset`. `q=General` matches a label that contains General. A child with another label does not enter. The path is not searched |
| `GET .../observations` | `observation-2` | The only response that carries a cell cache |

A period that carries a flag is named from the catalog periods.

While a job is still running, read status from `GET /v1/context-jobs/{id}`. The passport does not replace that poll: without `context.json` or `graph.json`, the passport and observations answer 409 `report_not_ready`.

Observations require at least one selector: repeatable `row_key` or `q`. `q` is the same case-insensitive substring of the row's own label as the catalog. The path is not searched. A request with neither returns 400 `selector_required`. The route does not send the whole book. `period_id` does not satisfy that selector requirement. An unknown selector inside a finished job is 200 and an empty list. A foreign `job_id` is 404.

`limit` defaults to 24 and stops at 48. Past the limit the observation list is cut and `truncated=true`. `precedent_depth` defaults to 0 and stops at 3. Depth 0 does not call trace: the precedent list is empty and `precedents_total` is 0. Depth 1–3 calls the current `trace_graph` and embeds the whole walk at that depth. `precedents_total` is the length of that list. A wider walk on this route is a higher `precedent_depth`. Above 3 the response is 422. Beyond that depth, read `graph/trace`. Each item carries `depth` and the `label` of the context row with the same `row_key`. With no `row_key`, `label` is null. A number outside the range is 422.

The `ETag` of catalog, summary, and observations is strong: schema, `content_sha256`, and the file stat. Summary and observations also include the `graph.json` stat. Observation validators always include the selected IR cell cache, when present, because it verifies monetary formula copies even at depth 0. With `precedent_depth > 0`, they also include the index, selected edges, and presence data for whole rows and columns. HEAD and conditional responses do not open those artifacts. If a publication changes while being read, the service rebuilds the response from a fresh snapshot. If the publication is no longer available or keeps changing, it returns `409 report_not_ready` without an ETag. The same URL repeated with `If-None-Match` returns 304 and an empty body. `HEAD` of the same path returns that `ETag` and an empty body. It uses the file stat and does not parse the artifact or build the projection. 400 and 409 do not send an `ETag`. The cell address and the formula class are response fields. They are still not written into `context.json`.

## Slice field → current artifact

| Slice field | Where it comes from | How it enters the prompt |
| --- | --- | --- |
| `row_key`, `label` | `blocks[].rows` | As stored |
| `period_id` | `axes[].periods[]` of the axis the row's series belongs to | Axis key (`Y5`, a calendar year, a date). Grain comes from that axis |
| `value` | `row.series[]` with the same `axis_id`, otherwise `row.values[i]` | Excel cache string or `null`. Not a float: formulas are not recalculated |
| `value_status` | `row.value_statuses[i]` | `cached`, `empty`, `zero_explicit`, or `not_applicable`. An empty cell is not replaced with zero |
| `normalized_value` | `series.normalized_values[i]` on the selected axis | Normalized number as a string, or `null`. Copies reflect the confirmed source |
| `scale_factor` | Local row multiplier or verified multiplier for this position | `1` / `1000` / `1000000` / `1000000000`, or `null` |
| `scenario` | header of a params value/scenario column (`cells[].header`) | `Live` or `Case N`. Absent on a timeline row |
| `timeline.start_date`, `end_date` | `axes[].periods[]` | ISO when the axis was built from a Start/End band. Otherwise the keys are absent |
| `unit.kind`, `currency`, `scale` | Local `hints` refined for this cell | `scale` is the token `unit` / `k` / `m` / `bn`. The multiplier is the separate `scale_factor` |
| `formula.text` | the link with the same `row_key` and `period_id`, otherwise `row.formula` | The formula text of this period. No link means the row fingerprint or `null`. A stub formula is not substituted |
| `formula.class` | `links[].formula_class` | The class of this cell in the response. It is not in `context.json`. AST is not copied |
| `formula.precedents` | `trace_graph` when `precedent_depth` is 1–3 | `depth`, `label`, `row_key`, `period_id`, the cache in `value`, the address in `cell`. `depth` 1 is a direct input. `label` is the context row with the same `row_key`. The list is the whole walk at the requested depth, and `precedents_total` is its length. Depth 0 leaves the list empty and `precedents_total` at 0. A wider walk is a higher `precedent_depth` or `graph/trace` |
| `source.sheet`, `source.cell` | the sheet and the source coordinates described below | The address is computed in the response. `context.json` has no per-cell `source` |
| `timeline.group_key`, `flags` | `axes[].periods[]` with the same `period_key` on the series axis | Copied into the slice so the model does not join. `group_key` is set on a month under a repeated year |

`flags` (case, covenant, repayment, and other 0/1 overlays) come from the axis whose rows contain the flags.

## Normalizing copies

Starting with context schema `1.16.0`, the publisher and observations use the
same source checks. The selected formula branch must link matching caches.
Checks cover intermediate references, local units and the active number
format. A cycle, an unconfirmed branch or conflicting source units prevent
scale inheritance. If the source has only a currency and no normalized
amount, the copy can also have a `null` normalized value.

For a verified copy of `11` in thousands of dollars, the series and observation
both report `11000`. Normalization starts from the original cache `11`,
preserved in `values`. The multiplier has already been applied. The flat
`row.normalized_values` mirrors the first series. Row `hints` and `scale_factor`
stay local. Adjacent periods can have different or missing multipliers.

The optional `series.local_normalized_values` stores the result before
inheritance only for positions whose number changed. Keys are zero-based
indices into that series, for example `{"2":"11"}`. When IR is available,
the slice starts from the local result and verifies the formula and source
again. Replacing IR changes the ETag and can revoke a multiplier. Without IR,
the slice reads the published amounts without further unit evidence.
The observation ETag representation version advances from 16 to 17.
The response schema remains `observation-2`.

Existing `1.15.0` snapshots remain readable. The slice still checks their
copies against IR. Their `context.json` retains its original numbers until
rebuilt. Consumers of that file need to reload the new publication.

## Cell addresses for horizontal and vertical axes

Follow the row's `series[].axis_id` to its axis and select the period at the same position as the value in the series. Excel row and column numbers start at 1.

- For a horizontal axis, the context row's `row` and the period's `col` give the value's address.
- An axis with `transposed: true` lists periods down the sheet. The period's `row` is the Excel row of the value, and the context row's `value_col` is its Excel column. The period's `col` locates the period label, and the context row's `row` locates the series label.

For example, on sheet `Model`, a vertical series with `value_col: 17` and a period with `row: 23` has its value at `Model!Q23`.

## What the slice does not contain

- A replacement of `context.json` by a catalog of observations. Completeness stays the row: one row, one fingerprint, `values[]` along the axis.
- `validation_context`.
- Replacing `value` with the multiplier or a JSON number. The cache stays a string; the multiplier and the base amount are separate fields.
- AST. It stays in `ir/cells.parquet` and enters a conversation only as a separate request, not in the ordinary prompt.
- A second JSON on disk. The slice is a route response, not a job file.

## How to read context and graph

- Join `values[i]` to `periods[i]`. `period.index` starts at 1 and is not an array index.
- On a timeline, years live in `axes[]`. An empty `block.periods` on that block is normal. On params, columns live in `block.periods`.
- The row hierarchy is `label_path`. `parent_label` may name a coarser section.
- An empty `row.formula` means the row's columns have no formula. Take a year's formula from the link with the same `row_key` and `period_id`, or from trace. No such link means the value is an input.
- Look up a name in the formula text in `refs` and in `workbook.defined_names`. A local cell and a local range are already replaced by an address in `refs`. A token with no `!` means the name is not one cell and not one range in this workbook. A name formula that contains `[` or `#REF!` points outside this workbook.
- `dangling` of 0 does not mean every name resolved. Read `unresolved.count` and `external.count` on the `summary` passport, not in the full `graph.json`. `ids` holds at most 32 entries; the full number is `count`.
- A question such as "DSCR in 2030" finds the row by label and `row_key`, then the period.
- The warning counts formula cells missing a cache, except cells marked `not_applicable`. `workbook.missing_cached_values` counts every formula cell without a cache.
- Do not put `graph.json`, `graph.md`, or a wide block table into the prompt. Take graph counters from `summary`. When `numeric_summary.constant` is true, quote one value and the addresses of the first and last periods. Do not compress the exact `values` in JSON.
- Do not recalculate. The Excel cache remains the source of the number.
