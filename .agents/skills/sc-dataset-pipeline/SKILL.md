---
name: sc-dataset-pipeline
description: Run the gated GEO pipeline - search to sealed registration.
version: 0.3.0
author: Piotr Zawierucha, Hermes Agent
license: MIT
platforms: [linux]
metadata:
  hermes:
    tags: [bioinformatics, single-cell, GEO, orchestration, pipeline]
    category: research
---

# sc-dataset-pipeline

Authoritative, versioned orchestration contract for the GEO single-cell
pipeline in this repository. It is the source of truth for stage ORDER and
GATES; domain rules live in the component skills (`sc-dataset-search`,
`sc-dataset-qualification`, `sc-dataset-database`, `sc-dataset-audit`,
`sc-dataset-anndata-ingestion`, `sc-dataset-cell-annotation`).
The external profile skill `geo-dataset-production-pipeline` must mirror
this file, never contradict it.

## Required order (13 steps, never reorder — search to seal)

1. **init run** — `python .agents/tools/sc_dataset/geo_envelope.py init-run <dir>/envelope.json --run-id <id> --query <q> [--query <q> ...]`.
2. **search** — `python .agents/tools/sc_dataset/geo_search.py --query <q> --output-envelope <dir>/envelope.json --run-id <id>` (exit 0; per-query statuses recorded in the envelope).
3. **build handoff** — `python .agents/tools/sc_dataset/geo_envelope.py build-handoff <dir>/envelope.json <handoff.json>` (handoff JSON carries transferred/excluded/allowed_to_proceed/acceptance); every found GSE
   is transferred or excluded with a reason (V-1..V-7 enforced, exit 1). Check GEO `!Series_relation` SuperSeries/SubSeries links first: with the single-owner `gsm_id` catalog, transfer the SubSeries members and
   exclude the SuperSeries as `duplicate_superseries` (GEO semantics), unless coverage math forces the inverse — then state it.
4. **validate/admission** — `python .agents/tools/sc_dataset/geo_envelope.py validate <dir>/envelope.json --stage handoff`, then `python .agents/tools/sc_dataset/geo_envelope.py admit <dir>/envelope.json` (exit 0 only on ADMIT). Never proceed on
   BLOCKED_UPSTREAM or BLOCKED_INVALID_ENVELOPE.
5. **qualification** — per `sc-dataset-qualification` against transferred
   GSEs only; record via `python .agents/tools/sc_dataset/geo_envelope.py write-qualification <dir>/envelope.json <qualification.json> --skill-md <SKILL.md>` (requires
   ADMIT and a valid handoff; refuses sealed envelopes).
6. **metadata fetch** — `python .agents/tools/sc_dataset/geo_metadata.py <GSE> --run-dir <dir> --run-id <id> [--max-mb N]`; retries are
   internal (max 4, equal-jitter); deferred (Retry-After > 60 s) exits 75;
   permanent failures exit 1 and are recorded as events, never silently skipped.
7. **preflight** — `python .agents/tools/sc_dataset/geo_metadata.py preflight-registration <dir> <GSE> --db <db> --run-id <id>`; exit 0 = `ready` + `preflight/<GSE>.grant.json`;
   exit 2 = `ownership_conflict`; exit 1 = preflight_failed. No DB write may
   happen without the matching grant.
8. **registration** — `python .agents/tools/sc_dataset/geo_database.py --db <db> save-dataset <GSE> --preflight <grant>` (same for `save-sample <GSM> --gse-id <GSE>` and `save-characteristics <GSM> --gse-id <GSE> --characteristics '<json>'`); exit 0; exit 1 =
   preflight_required/grant_invalid/grant_stale_artifact/gse-mismatch;
   exit 2 = ownership_conflict (transaction rolled back, zero DB change).
   Writes without `--preflight` are refused BEFORE touching the DB.
9. **verify registration** — `python .agents/tools/sc_dataset/geo_metadata.py verify-registration <dir> <GSE> --db <db> --run-id <id>`; exit 0 only on full set/feature agreement;
   it appends the `registered` event (`registration-v1` payload).
10. **qualification review** — per `sc-dataset-qualification-review`: ensure-schema,
    DB backup, then `geo_review.py save-review` (dry-run first) against the persisted
    first-pass decisions; `validate` + `report`. Review is append-only; the first-pass
    rows are never modified. Runs only after step 8/9 `save-qualification` exists — the
    tool refuses `qualification_missing` otherwise. Seal does not depend on review
    presence, but a production run that skips review must state so in the report.
11. **registered** — assert every transferred GSE (in a run that declares
    `qualification.persistence`) has a latest-status `registered` event with
    matching run_id and GSM set; `failed`/`deferred` after `registered` is
    blocking.
12. **derive outcome** — exactly one of: SUCCESS, EMPTY_COMPLETE,
    NO_CANDIDATES, ALL_EXCLUDED, PARTIAL_SUCCESS, FAILURE (machine-derived,
    never declared).
13. **seal** — `python .agents/tools/sc_dataset/geo_envelope.py seal <dir>/envelope.json` (exit 0 = immutable envelope + derived outcome; any validation issue exits 1 and the file bytes stay unchanged). A run whose admission was BLOCKED never reaches seal: record `python .agents/tools/sc_dataset/geo_envelope.py refuse <dir>/envelope.json --stage qualification --status BLOCKED_UPSTREAM --reason <r>`, outcome FAILURE stays derived from the file, the envelope remains unsealed (seal fail-closes with E_HANDOFF_MISSING).

## Post-seal AnnData ingestion loop (steps 14-19, never reorder)

Steps 1-13 close with the sealed registration envelope. From there the
catalog feeds the AnnData ingestion loop; the loop is a standard stage of
this pipeline, never a manually invoked add-on. Domain rules live in
`sc-dataset-anndata-ingestion` (execution) and `sc-dataset-anndata-ingestion-review`
(unresolved adjudication); order and gates are here.

14. **ingestion** — per `sc-dataset-anndata-ingestion`: fixed internal order
    download -> `geo_format_inspect.py` -> `geo_anndata_prepare.py` ->
    `geo_anndata_load.py` (per recorded run `--max-iterations 10`), for every
    include-decided registered dataset (or the declared subset — state it).
15. **audit** — `uv run python .agents/tools/sc_dataset/geo_anndata_audit.py
    --gse <GSE> --output <run-dir>/audit_pass<N>.json` (or `--all`;
    `--pretty` for chat). Exit 0 with the partition complete (every required
    GSM `verified_loaded` or `unresolved_recorded`) closes the loop early;
    any `issues` (including `output_invalid`, `mapping_unproven`,
    `never_attempted`, `claimed_success_missing_on_disk`,
    `procedure_not_recorded`) or an incomplete partition -> step 16.
    Adapter-family unresolved cases require procedure proof: the audit
    validates the review artifact's `procedure.missing_adapter` block (or an
    `external_workflow_required` verdict) per
    `sc-dataset-anndata-ingestion-review`; a loader `needs_adapter` row alone
    is never closure evidence and `procedure_not_recorded` keeps exit != 0. File presence and loader self-status NEVER prove
    completion — only the audit's h5py-verified categories do.
16. **ingestion review** — per `sc-dataset-anndata-ingestion-review`: classify
    every unresolved/issue item by the root-cause taxonomy with an evidence
    chain and verdict; append-only artifacts under
    `<run-dir>/ingestion_review/`.
17. **controlled fix** — only for fixes the review justifies: adapter
    generalization/new family, loader/prepare/tool repair, or an ingestion-
    skill revision proposal (criteria/contract changes need user approval).
    Code fixes follow the adapter generality policy + TDD and must pass the
    full suite; then re-run step 14 for affected cases and step 15 again.
18. **loop** — steps 14-17 form one cycle; at most 3 cycles per stage run,
    and each cycle must change inputs (new evidence, new adapter capability,
    fixed code). A cycle with unchanged inputs is a violation: stop and
    close PARTIAL. The per-run loader iteration budget is separate and does
    not multiply with this cap.
19. **stage end record** — per GSE: the audit JSON (exit 0) or, on cap
    exhaustion, the reviewer end record naming for every remaining GSM the
    concrete missing information and the exhausted procedure. Report: cycle
    count, audit exit codes before/after each cycle, per-category totals,
    unresolved list, and proof the production DB stayed read-only (md5
    before/after). A stage never ends on "the loader said success".

## Cell-type annotation stage (steps 20-22, optional, skippable)

Downstream of the ingestion loop; consumes ONLY artifacts the ingestion audit
validated. The detailed procedure belongs to `sc-dataset-cell-annotation` —
this contract only orchestrates it, like every other component stage.

20. **annotation preconditions** — targets are rows in `geo_anndata_artifacts`
    with `validation_status='valid'` (never annotate an unvalidated or
    contract-drifted file; never re-run the ingestion loop's gates here).
    Models come exclusively from the user-mounted `CELLTYPIST_FOLDER`; the
    pipeline never downloads models and never installs dependencies. Skip
    rules: if annotation is disabled for the run (`annotation` dependency
    group not installed, or an explicit user directive), record
    `skipped: annotation` in the stage report with the reason and proceed —
    the ingestion stage results stand.
    Per file: an existing output whose recorded
    `uns.cell_annotation.input_sha256` matches the current artifact checksum
    counts as done (no repeated work; the tool refuses overwrite —
    `E_OUTPUT_EXISTS` without `--force` — and rejects inputs whose
    `cell_type` is already filled, so annotation runs once per canonical
    file).
21. **annotation** — per target file run (or delegate to
    `sc-dataset-cell-annotation`):
    `uv run python .agents/tools/sc_dataset/geo_anndata_annotate.py --input <validated.h5ad> --output data/annotated/<GSE>/<GSM>.annotated.h5ad --model <mounted-model-name> --confidence-threshold 0.5 --report data/reports/<stage>/annotation_<GSM>.json`
    (models come from `$CELLTYPIST_FOLDER/data/models` or `--model-folder`;
    `--list-models` inventories them offline).
    Annotated files are separate outputs; validated ingestion artifacts in
    `data/anndata/` are never modified in place. The tool re-validates its own
    output against the contract (base columns + exactly the four annotation
    columns, X byte-equal) before reporting `success`.
22. **annotation report** — aggregate the tool JSONs into the stage report:
    per file status (`success` / `already_annotated` / `skipped` / error
    code), model used, thresholds, `n_low_confidence`, contract recheck
    results. Errors (`E_CELLYPIST_MISSING`, `E_MODEL_MISSING`,
    `E_MODEL_INVALID`, `E_INPUT_INVALID`, `E_MATRIX_SEMANTICS`,
    `E_ANNOTATION_FAILED`, `E_OUTPUT_INVALID`) are reported to the
    orchestrator per file and never retro-block ingestion; remaining
    datasets' coverage is stated explicitly.

## Hard prohibitions
- Never rewrite first-pass qualification rows from the review stage; review is append-only (`geo_review_decisions`).
- Never hand-edit `geo_anndata_import_*` rows or fabricate GSM<->file mappings to close the ingestion loop; status changes happen only through a loader run.
- Never skip step 15 because the loader validated at write time; the audit is the independent gate.
- Never close an ingestion stage on a `needs_adapter`/`no_matching_adapter` row alone: without a review artifact recording the executed missing-adapter procedure (or an external-workflow verdict), the stage stays open.
- Never annotate an unvalidated or contract-drifted `.h5ad`, never modify a validated ingestion artifact in place, and never let the pipeline download CellTypist models or install dependencies.
- Never write `/workspace/data/geo.duckdb` outside an explicitly approved
  production run; tests use temp DBs only.
- Never reorder steps 7–9; the grant (not the preflight invocation) is the
  enforcement token at the DB boundary.
- Never translate a technical fetch failure into a biological decision, and
  never weaken a validator to make a run pass.
- Never resume a run whose scope or criteria fingerprints changed — issue a
  new run_id with `resumed_from_run_id`.
- Never treat an empty search result as proof of no data; account every
  query (status derived from per-query results).

## Qualification classifier warning

If dataset/GSM decisions are produced by a scripted classifier instead of
per-dataset assessment: the aggregate rule must not fall through to
`uncertain` when all GSMs are decisively `exclude`, and text gates (colon
keyword, sc/snRNA keyword, organoid-in-title) must not veto a dataset that
already has fully eligible GSMs. Rerun the classifier draft and check counts
against the summary before committing.

## GEO accession bucket rule

Strip the final three digits and append `nnn` (`GSE9686 → GSE9nnn`,
`GSE12 → GSEnnn`). Verify with one spaced HEAD per claim; a 403 after 200s
is throttling, not a wrong bucket.

## Recovery and resume

- Interrupted run: `python .agents/tools/sc_dataset/geo_metadata.py recover <dir>` republishes
  parsed artifacts from verified raw bytes without HTTP; then continue at
  step 7.
- `PARTIAL` search may proceed ONLY via an explicit acceptance block in the
  handoff policy (by/reason/accepted_at_utc).
- Deferred (exit 75): keep the run open; re-run step 6 for those GSEs later
  under the same run_id and fingerprints.

## Completeness gates before reporting

Report query-level counts and statuses, transferred vs excluded with
reasons, per-GSE fetch/retry/deferred history, DB deltas (datasets, GSMs,
characteristics, qualifications), registered-event agreement, envelope
outcome and seal hash, and pre/post database counts. Never declare the
pipeline complete on tool exit codes alone.
