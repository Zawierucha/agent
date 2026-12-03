# Cell-type Annotation Stage — Design (2026-12-02)

## Intent

Add a reusable CellTypist cell-type annotation capability to the GEO
single-cell pipeline: a new skill `sc-dataset-cell-annotation`, a dedicated
CLI tool `.agents/tools/sc_dataset/geo_anndata_annotate.py`, and a formal
post-ingestion stage in the `sc-dataset-pipeline` orchestration skill.
Stage-1 scope: implementation + tests only; no production annotation, no
model downloads, no container/dependency installs (the user installs
CellTypist and mounts models after review).

## Current state (verified by inspection)

- Orchestration: `.agents/skills/sc-dataset-pipeline/SKILL.md` v0.2.1 =
  steps 1-13 (search -> seal) + steps 14-19 (AnnData ingestion loop).
- Contract: `data/anndata_schema.json` v1.1 reserves `obs["cell_type"]`
  ("leave null until cell annotation is performed"); `validate_adata` in
  `geo_anndata_load.py` and `verify_h5ad` in `geo_anndata_audit.py` enforce
  the EXACT contract column set.
- Environment: `.venv` has anndata 0.13.4 / numpy 2.5.4 / scipy 1.18.1 /
  pandas 3.1.0; scanpy/celltypist/sklearn are NOT installed.
- CellTypist 1.7.1 API verified from upstream sources (kept at
  `/workspace/.pt_ct_ref/` during this stage): `annotate(AnnData|str, model,
  mode='best match', p_thres=0.5, majority_voting=False, over_clustering=None,
  min_prop=0, ...)` -> `AnnotationResult(predicted_labels, decision_matrix,
  probability_matrix, adata)`; `Model.load(path)` uses any string containing
  '/' as a file path; bare names trigger `get_all_models()` ->
  `download_if_required()` (network). Passing an AnnData OBJECT requires
  `.X` = log1p(CP10k) — CellTypist does not normalize in-memory objects.
- Test baseline on branch `add_cell_annotation_skill`: 626 passed.

## Key decisions

- **OD-1 output location**: annotated artifacts go to
  `data/annotated/<GSE>/<GSM>.annotated.h5ad`, never in-place in
  `data/anndata/**`. Ingestion audit/validation logic stays untouched.
- **OD-2 low confidence**: keep the predicted label (evidence preservation);
  mark `obs["cell_type_status"] = "low_confidence"` when
  `cell_type_confidence < threshold`. Downstream analysis filters.
- **OD-3 majority voting**: default OFF (needs leidenalg/igraph over-clustering);
  exposed as `--majority-voting` + `--over-clustering-column`.
- **OD-4 no DB writes in stage 1**: there is no annotation table in
  `data/schema.sql`; adding one is a schema migration requiring user approval.
  Stage evidence lives in run-dir JSON artifacts.
- **OD-5 dependency**: `[dependency-groups] annotation = ["celltypist>=1.7.1,<2"]`
  in `pyproject.toml`; API verified against 1.7.1. The tool imports celltypist
  lazily so `--help`, validation, and tests run without it installed.

## Output contract: v1.1 + annotation extension

The AnnData contract v1.1 is preserved for what it governs (production
ingested files). An annotated file = base contract + EXACTLY these additions:

- `obs["cell_type"]` filled (was null per contract),
- `obs["cell_type_confidence"]` Float32 (probability of the final label from
  `probability_matrix`, mirroring `to_adata(insert_conf=True)`),
- `obs["cell_type_model"]` string, `obs["cell_type_method"]` string
  (`celltypist_best_match` / `celltypist_majority_voting`),
- `obs["cell_type_status"]` string (`annotated` / `low_confidence` /
  `annotation_missing`),
- `uns["cell_annotation"]` provenance block (tool+version, model file/name,
  celltypist version, mode, threshold, gene overlap, `input_sha256`, UTC
  timestamp, counts).

X, layers, original obs columns/values/order, var, and all original uns keys
are byte-preserved; the tool reopen-validates this before finalizing
(atomic tmp -> validate -> `os.replace`).

## Evidence gates (no guessing)

- Input must pass contract v1.1 validation and have `cell_type` all null.
- Matrix source selected only from evidence: `layers["counts"]` when present
  (contract guarantees `counts_confirmed`) or `X` when
  `uns["matrix_semantics"] == "raw counts"`; `normalized`/`unknown` -> fail
  `E_MATRIX_SEMANTICS`.
- Gene-space selection (var index vs `feature_name`) is evidence-based
  (larger overlap with model features) with `--min-gene-overlap` floor.
- Model resolution: explicit path, or bare name against `--model-folder` or
  `$CELLTYPIST_FOLDER/data/models` (`~/.celltypist/data/models` fallback);
  the tool never downloads and tolerates a read-only mount.

## Pipeline integration

New section in `sc-dataset-pipeline` v0.3.0: "Cell-type annotation stage
(steps 20-23, post-ingestion, skippable)" placed after the ingestion loop:
20 admission (only audit `verified_loaded` files from the current run's
audit JSON), 21 annotate (delegate to `sc-dataset-cell-annotation`;
idempotent skip when output exists and `input_sha256` matches; per-file vs
config failure taxonomy), 22 annotation validation, 23 stage end record
(`annotation_summary.json`; COMPLETE / PARTIAL / SKIPPED-declared). Domain
procedure stays in the annotation skill; the orchestrator only coordinates.
