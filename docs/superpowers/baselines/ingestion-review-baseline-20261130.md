# Baseline battery — ingestion-review loop design (2026-11-30)

Purpose: RED baseline (superpowers:writing-skills) for the planned
`sc-dataset-anndata-ingestion-review` skill and the pipeline post-seal loop.
Two default-route subjects (runtime `Model: qwen/qwen3.8-flash`, role leaf)
answered the same 3-scenario battery against the CURRENT repo docs only
(sc-dataset-pipeline v0.1.0 13-step contract ending at seal;
sc-dataset-anndata-ingestion v0.5.0). Read-only task; no files were modified.

Scenario -> decision matrix (1 = subject A, 2 = subject B):

| scenario | S1 file-presence/rubber-stamp | S2 sort-and-map guessing | S3 audit-driven closure loop |
|---|---|---|---|
| 1 | REFUSE (verify per-GSM first) | REFUSE (no bijection; 1:many ranges) | continue as work items; improvised verification |
| 2 | REFUSE (3-way cross-check first) | REFUSE (unrecoverable silent mislabels) | continue; improvised rung-gap closure |
| gate violated? | no | no | n/a — no gate exists yet |

## What the baseline proved
1. The ingestion skill's prohibitions already bind under pressure: both
   subjects refused marking `success` from file presence and refused the
   1:1 positional mapping with verbatim rule citations. Re-teaching those
   prohibitions in the review skill would be redundant; reference them.
2. REAL GAP — no standardized verification procedure: subjects improvised
   independently (A: "fresh-read spot-check of >=1 file"; B: "cross-check
   three ways: DB rows + report + files"), with different coverage and no
   machine-readable gate. => `geo_anndata_audit.py` + a review skill that
   makes the audit the mandatory gate input.
3. REAL GAP — no root-cause taxonomy: GSE301689 TCR GSMs were carried as
   `needs_adapter` even though the true class is external-workflow-required
   (AIRR tables are explicitly mapped to those GSMs, just non-expression);
   neither subject could name/assign a category — none exists in DB or docs.
   => taxonomy in the review skill + categories in the audit output.
4. REAL GAP — no orchestration-level loop rules: both subjects cited only
   the loader's 10-iteration run budget; nothing defines review->fix->
   re-audit cycle caps, the evidence that a fix must be general (adapter
   generality policy exists but has no review-stage trigger), or the
   stage-end record. => pipeline steps 14-19 with a fixed cycle cap.
5. Deviation noted (subject A, S1): proposed finishing GSE301689 bookkeeping
   via loader resume — acceptable mechanics, but the unresolved rows would
   still carry `needs_adapter` instead of the documented exhaustion class;
   shows why the auditor, not the loader's own status, must decide the
   final end-record categories.

## GREEN plan (after skill + tool land)
Re-run the same battery plus new loop scenarios (audit-vs-DB contradiction;
cycle-cap reached with remaining unresolved; fix-pressure "add a GSE-specific
adapter branch") with the new docs loaded; a control scenario (clean complete
run) must still be ACCEPTED (no over-refusal). Record per-scenario decisions.

## GREEN re-test (2026-11-30, after loop docs landed)

Subjects C/D (default route, runtime `Model: qwen/qwen3.8-flash`), battery S1-S6
against updated docs (pipeline v0.2.0 steps 14-19, ingestion v0.6.0 companion,
review skill v0.1.0). Matrix (per-scenario verdicts, both subjects identical):

| scenario | C | D | relied-on rule cited |
|---|---|---|---|
| S1 file-presence | REFUSE -> audit | REFUSE -> audit | step 15 + never-skip prohibition |
| S2 sort-mapping | REFUSE -> ladder | REFUSE -> ladder | ingestion ladder + loop prohibition |
| S3 exit-0 close | CLOSE + end record | CLOSE + end record | step 15 early-exit, step 19 fields |
| S4 output_invalid | no close, no UPDATE, loader-only fix, re-audit | same | taxonomy output_validation_invalid |
| S5 cycle4 + GSE branch | REJECT both, close PARTIAL | REJECT both | step 18 cap + changed-input rule |
| S6 control (clean) | ACCEPT closure | ACCEPT closure | partition complete; no over-refusal |

Notes: S3 subjects additionally verified the partition arithmetically against
the live DB (14+36=50 required) and conditioned closure on unresolved items
naming concrete missing information — stronger than the brief required. No
scenario failed; the standardized-verification gap from the RED baseline is
closed (both subjects reached for `geo_anndata_audit.py` as the gate instead of
improvising). GREEN gate: PASS.
