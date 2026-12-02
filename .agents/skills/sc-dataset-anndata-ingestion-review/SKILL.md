---
name: sc-dataset-anndata-ingestion-review
description: Use when auditing/reviewing AnnData ingestion results.
version: 0.3.0
author: Piotr Zawierucha, Hermes Agent
license: MIT
platforms: [linux]
metadata:
  hermes:
    tags: [bioinformatics, single-cell, GEO, anndata, ingestion, review, h5ad]
    category: research
---

# sc-dataset-anndata-ingestion-review

Second, independent opinion on an ingestion run. The reviewer judges the
ingestion work product — it must not mechanically replay the loader, and it
trusts no claim (file presence, DB status, report wording) that the audit
tool did not independently re-derive. The biological criteria and the AnnData
contract are fixed; this stage never edits them.

## Position in the pipeline

Runs after each `geo_anndata_load.py` pass and its mandatory `geo_anndata_audit.py`
gate (sc-dataset-pipeline steps 14-16). The audit's unresolved/issue list is
the reviewer's work queue; the reviewer's verdicts feed the controlled-fix
cycle (step 17) and the stage end record (step 19). Review is append-only:
loader/import tables keep their own history; review results are file artifacts
under the run dir, never direct UPDATEs.

## Inputs

- `geo_anndata_audit.py` JSON output (fresh, this pass): per-GSM categories,
  h5ad structural checks, manifest integrity, issues, partition invariant.
- DuckDB `data/geo.duckdb` **read-only**: `geo_anndata_import_{runs,files,attempts,samples}`,
  qualification rows, `geo_samples`.
- `data/downloads/<GSE>/manifest.json` + `format_report.json`;
  `data/anndata/<GSE>/anndata_import_report.json`; prior run dirs under
  `data/reports/` (frozen SOFT, trial evidence files).
- `data/anndata_schema.json` (canonical contract) and the discovery contracts
  of every module in `.agents/tools/sc_dataset/adapters/`.

## Root-cause taxonomy (mandatory labels)

Each unresolved GSM/file gets exactly one primary cause, with the evidence
that proves it and the owning component for the fix:

- `mapping_evidence_missing` — file/format fine, no explicit GSM<->file tie-back
  after the full ladder; owner: report evidence note (never adapter code);
  resolution requires a GEO/submitter record, not a fix here.
- `geo_metadata_ambiguous` — GEO fields exist but conflict or are 1:many
  (range titles, shared library); owner: report; stays unresolved with both
  sides cited.
- `format_unsupported` — no registered adapter recognizes a genuinely new
  format family after the missing-adapter procedure; owner: new generic
  adapter + generality tests.
- `adapter_gap` — format class covered but a structural variant is refused
  (near-miss discovery contract); owner: generalize the existing adapter,
  evidence-gated and regression-tested.
- `external_workflow_required` — explicit mapping exists to non-expression
  data (FASTQ, AIRR/TCR/BCR tables, protein-only); owner: end record; NOT
  `needs_adapter` — do not relabel or force conversion.
- `loader_or_prepare_bug` — reproducible defect in load/prepare code
  (wrong status transitions, lost successes on resume); owner: tool fix +
  regression test.
- `output_validation_invalid` — `.h5ad` present but fails audit structural
  checks, or DB claims success without a valid file; owner: loader/adapter
  investigation; file must not count toward completion.
- `integrity_mismatch` — on-disk source differs from manifest size/sha;
  owner: report + download provenance investigation, never silent re-download.
- `source_content_invalid` — the GSM<->file mapping is proven and the format
  family is supported, but the source CONTENT violates the dense/finite ingest
  admission (empty cells inside the expression block, string overflow from
  wrapped row labels into value cells, non-integer values in a file named
  counts); owner: end record quantifying the violations; imputing, truncating,
  or retyping values to force the file through is never allowed.

## Two independent verdicts per unresolved GSM (mandatory split)

Every unresolved GSM receives BOTH verdicts, recorded separately:
`format_verdict` (can the source structure be read by any adapter, after the
missing-adapter procedure) and `mapping_verdict` (is there explicit GSM<->file
evidence). A missing mapping NEVER excuses skipping the missing-adapter
procedure, and a working format NEVER proves the mapping. The only case where
the missing-adapter procedure is not run is a file explicitly identified as
non-expression (`external_workflow_required`).

## Procedure proof — machine contract (audit-enforced)

`geo_anndata_audit.py` refuses to close adapter-family unresolved cases
(`no_matching_adapter`/`needs_adapter` reasons) without recorded proof. Each
such case in `review_results*.json` must carry:

```json
"procedure": {"missing_adapter": {
  "discovery_contracts_reviewed": ["<adapter name>", "..."],
  "generalization_assessment": "<which adapter was examined for extension, what evidence supports or rejects a general change>",
  "outcome": "attempted_conversion | refused_generalization | format_supported_mapping_missing | external_workflow_required"
}}
```

A case with `verdict: "external_workflow_required"` is exempt without the
block. A `needs_adapter` row in the database is NEVER proof — only this
artifact is. The audit reports `procedure_not_recorded` issues and exits 1.

## Procedure per case (escalate only on need)

1. **T0 (free, local)**: re-derive from stored artifacts — audit row, DB
   attempt history, format report, adapter discovery code, frozen SOFT in the
   run dir. Most cases resolve here.
2. **T1 (cheap network)**: re-query GSM-level SOFT via `geo_metadata.py`
   (per-GSM `!Sample_supplementary_file`, characteristics, relations,
   BioSample links); record negative results explicitly.
3. **T2 (targeted)**: read only the needed supplementary members via existing
   inspection tooling (README/filelist/demux tables); sizes+sha recorded; no
   bulk archives, no mass downloads.
4. **T3 (reproduction)**: for suspected adapter/loader bugs, build a minimal
   synthetic non-accession fixture reproducing the refusal and run the real
   adapter/loader path against it in a temp DB.

## Controlled improvement rules

- A fix must name its component: skill wording, adapter (generalize or new
  family), loader/prepare tool, or audit tool. Prefer the narrowest component
  that removes the whole cause class.
- Adapter/loader changes follow the sc-dataset-anndata-ingestion policies
  verbatim: no GSE/GSM strings, discovery from format evidence, ambiguity
  refuses, TDD RED->GREEN, generality proven on a second example or synthetic
  fixtures, `data/schema.sql`-built test DBs, full suite green afterwards.
- Re-run ingestion for the affected cases under the SAME recorded run
  (resume) or a new run_id when the contract fingerprint changed, then
  RE-RUN the audit — a fix is verified only when the audit's category moves.
- Repeatable cause classes absent from the ingestion skill (a procedure step,
  a status meaning) are proposed as skill revisions with the evidence of at
  least two datasets exhibiting the gap; a single dataset never rewrites a
  whole skill.

## Loop and termination

- The review->fix->re-ingest->re-audit cycle runs at most **3 times per stage
  run**; every cycle must change inputs (new adapter capability, new evidence,
  fixed code) — a cycle with unchanged inputs is a violation, not a retry.
- The loader keeps its own `--max-iterations 10` budget per recorded run; the
  cycle cap is orchestration-level and does not multiply the two.
- The stage ends when the audit exits 0 (every required GSM `verified_loaded`
  or `unresolved_recorded` with named missing information) or the cycle cap
  is reached; then the stage closes PARTIAL with the reviewer's end record —
  never silently, never by relaxing a gate.

## Outputs (append-only, per review pass)

`data/reports/<stage-run-id>/ingestion_review/`:
- `audit_pass<N>.json` — verbatim audit tool output used for the pass.
- `review_results.json` — per case: accession, level, audit category,
  taxonomy cause, evidence chain (source + location + detail), verdict
  (`resolvable_by_general_fix` / `resolvable_by_existing_capability` /
  `unresolved_after_exhaustion` / `external_workflow_required`), proposed
  fix and owning component, cycle number.
- `REVIEW_REPORT.md` — counts by cause and verdict, before/after audit exit
  codes per cycle, DB read-only proof (md5 before/after), files changed by
  any fix + test results, remaining unresolved with concrete missing info,
  declared scope (all unresolved items covered; any narrowing stated).

## Prohibitions

- No guessing GSM<->file mappings, no synthesized barcodes/IDs/metadata, no
  matrix reshaping to force conversion (sc-dataset-anndata-ingestion rules
  apply verbatim to this stage).
- No production DB writes of any kind (the loader resumes, the audit reads);
  no direct UPDATE of import/qualification rows; no edits to the AnnData
  contract or qualification criteria without an explicit user decision.
- No treating audit exit or file presence as proof of completion — the
  per-GSM DoD is the only completion claim.
- No dataset-specific adapter branches as "fixes"; no weakening a validator,
  the audit categories, or the tests to close the stage.
- No silent scope narrowing: every unresolved item from the audit appears in
  `review_results.json`.
