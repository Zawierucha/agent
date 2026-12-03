---
name: sc-dataset-cell-annotation
version: 0.1.0
description: Use when annotating validated .h5ad files via CellTypist.
author: Piotr Zawierucha, Hermes Agent
license: MIT
platforms: [linux]
metadata:
  hermes:
    tags: [annotation, celltypist, anndata, cell-type, scrna-seq]
    category: research
---

# sc-dataset-cell-annotation

## Purpose and scope

Assign per-cell cell-type labels to AnnData objects that already passed the
project's contract v1.1 ingestion validation, using CellTypist models supplied
by the user. The skill owns the full annotation procedure: input admission,
model selection, prediction, confidence handling, output validation, and
reporting. It is dataset-independent: no GSE/GSM paths, no model names, and no
matrix assumptions are hardcoded — every input is evidence-checked at runtime.

This skill does NOT search or download GEO data, does NOT create or modify
production `.h5ad` files under `data/anndata/`, does NOT download CellTypist
models, and does NOT write to `data/geo.duckdb`. It writes annotated copies to
`data/annotated/<GSE>/<GSM>.annotated.h5ad` plus run-dir JSON artifacts.

## Preconditions

1. The input `.h5ad` passed AnnData ingestion validation: its
   `obs["cell_type"]` is entirely null and it re-validates against
   `data/anndata_schema.json` (v1.1). In a pipeline run, admission is the
   current run's audit artifact: only GSMs categorized `verified_loaded` are
   annotatable; file presence alone is never an admission token.
2. CellTypist is installed in the runtime environment
   (`pyproject.toml` dependency group `annotation`: `celltypist>=1.7.1,<2`; install with `uv sync --group annotation`).
   If it is missing the tool fails `E_CELLYPIST_MISSING` with install
   guidance; it never downloads anything.
3. Models are mounted by the user and provided via `CELLTYPIST_FOLDER`
   (CellTypist layout: `$CELLTYPIST_FOLDER/data/models/*.pkl`) or an explicit
   `--model-folder`. The mount may be read-only. Expected container mount
   (documented, performed by the user):
   `-v /path/to/models:/data/celltypist/data/models:ro` with
   `-e CELLTYPIST_FOLDER=/data/celltypist`.

## Inputs and outputs

- Input: one validated contract-v1.1 `.h5ad` file (typically
  `data/anndata/<GSE>/<GSM>.h5ad`).
- Output: a separate `*.annotated.h5ad` file (convention:
  `data/annotated/<GSE>/<GSM>.annotated.h5ad`) containing:
  - `obs["cell_type"]` — predicted label (kept even when low-confidence);
  - `obs["cell_type_confidence"]` — float32 probability of the final label
    (native float32 storage: the AnnData 0.13 H5AD writer cannot serialize
    nullable `Float32Array`; the contract validator accepts both);
  - `obs["cell_type_model"]` / `obs["cell_type_method"]` — provenance strings;
  - `obs["cell_type_status"]` — `annotated` | `low_confidence` |
    `annotation_missing`;
  - `uns["cell_annotation"]` — provenance block (tool, model, threshold,
    gene overlap, `input_sha256`, UTC timestamp, counts).
- Original X, layers, obs columns, var, and uns stay byte-preserved; the
  annotated file is contract v1.1 plus exactly the four new obs columns.
- JSON report per run/file (`--report`, stdout payload mirrors it).

## How to invoke the tool

```bash
uv run python .agents/tools/sc_dataset/geo_anndata_annotate.py \
    --input data/anndata/<GSE>/<GSM>.h5ad \
    --output data/annotated/<GSE>/<GSM>.annotated.h5ad \
    --model Cells_Intestinal_Tract.pkl \
    --confidence-threshold 0.5 \
    --report data/annotated/<GSE>/<GSM>.annotation_report.json --pretty
```

Model names and paths here are illustrative; the run plan supplies the actual
model. Flags: `--input`, `--output`, `--model`, `--model-folder`,
`--confidence-threshold` (default 0.5), `--majority-voting`,
`--over-clustering-column`, `--min-gene-overlap` (default 100), `--force`
(`--overwrite`), `--mask-low-confidence`, `--list-models`, `--schema`,
`--report`, `--pretty`, `--verbose`. Exit codes: 0 for `success` or
`already_annotated`, 1 tool error (JSON payload on stdout), 2 usage error.

## Model selection

Choose the model from the mounted catalog for the tissue/lineage that matches
the dataset's `obs["tissue"]` / `uns["source_gse"]` metadata — for example an
intestinal model for gut datasets (`Cells_Intestinal_Tract.pkl` style names)
and immune models for PBMC data. List available models from the mount only
(`ls "$CELLTYPIST_FOLDER/data/models"`) and record the choice plus its reason
in the run report. Never infer the model from a dataset accession or hardcode
a model directory. If no mounted model plausibly fits the tissue, do not
annotate — report `model_uncertain` and defer.

## Validating annotation results

The tool fail-closes internally; the skill adds a per-run check after the
batch:

1. Every produced file reopens against the contract v1.1 base + exactly the
   four annotation columns, with X/obs/var/uns byte-equality already asserted
   by the tool's reopen self-check (atomic tmp -> validate -> replace).
2. Coverage partition: every input cell ends up `annotated`,
   `low_confidence`, or `annotation_missing`; the counts must sum to `n_cells`.
3. Sanity: `gene_overlap >= --min-gene-overlap`; label distribution is
   recorded per GSE (a single label covering >95% of cells is a red flag to
   report, not a silent pass; `Heterogeneous` from majority voting is a
   legitimate label).
4. `uns["cell_annotation"]["input_sha256"]` matches the hash of the admitted
   input file — this is also the idempotency token (see rerun semantics).

## Low-confidence policy

Predictions below `--confidence-threshold` keep their label
(evidence-preserving) but get `cell_type_status="low_confidence"`; downstream
analysis filters on status, not the annotation stage. Lowering the threshold
never rewrites `cell_type`. `annotation_missing` marks cells with no usable
probability evidence.

## Error handling and reporting

All errors return JSON `{status:"error", error:{code,message,details}}` on
stdout, exit 1 (usage errors exit 2). Codes: `E_USAGE`, `E_INPUT_MISSING`,
`E_SCHEMA_INVALID`, `E_INPUT_INVALID` (input fails canonical v1.1 validation;
details list the failed checks), `E_CELL_TYPE_FILLED` (input already
annotated — investigate, do not bypass), `E_MATRIX_SEMANTICS` (no raw-count
evidence; never assume), `E_MATRIX_INVALID` (non-finite or negative counts),
`E_MODEL_MISSING` (lists every searched path), `E_MODEL_INVALID` (model file
unreadable or incompatible), `E_CELLYPIST_MISSING`, `E_GENE_OVERLAP`
(insufficient symbol match; reports counts), `E_OVER_CLUSTERING_COLUMN`,
`E_OUTPUT_EXISTS` (stale or foreign output; use `--force`),
`E_OUTPUT_INVALID` (self-check failed; tmp removed), `E_ANNOTATION_FAILED`,
`E_REPORT_WRITE`, `E_INTERNAL`. Per-file failures in a
batch are recorded and the batch continues; environment/config failures
(`E_MODEL_MISSING`, `E_CELLYPIST_MISSING`) abort the run. Report every
failure with its code and message verbatim — never relabel a technical
failure as a biological outcome.

## Independence and rerun

The skill is runnable standalone for debugging (single `--input`/`--output`).
A rerun on an unchanged input against an output whose
`uns["cell_annotation"]["input_sha256"]` matches returns
`already_annotated` (exit 0) without recomputing — no repeated work. A
different input hash yields `E_OUTPUT_EXISTS`; replacing output requires
`--force` with a stated reason.

## Definition of Done

An annotation run is complete only when every admitted file is either
(a) annotated: output exists, passed the tool reopen self-check, and the
coverage partition sums to the cell count, or (b) explicitly failed with an
error code and message recorded in the run report. Silent skips, partially
written files, or "the command exited 0" without reading the JSON payload are
not completion.

## Known limitations

- Requires raw-count evidence; normalized/unknown matrices are refused by
  design until a proven counts source exists.
- Models must be user-mounted; the tool never fetches anything.
- `--majority-voting` needs the full CellTypist stack (scanpy, leidenalg) and
  is off by default for determinism and dependency weight.
- Label quality is bounded by model/tissue match; low-confidence handling is
  a status flag, not a quality guarantee.
- No DuckDB persistence in this stage; annotation evidence is file/report
  based until a schema migration is approved.
