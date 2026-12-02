---
name: sc-dataset-anndata-ingestion
version: 0.6.3
description: Actively convert downloaded GEO supplementary files into validated AnnData .h5ad objects; build or extend generic adapters and resolve GSM mappings until every included GSM is loaded or exhausted with recorded evidence.
author: Piotr Zawierucha, Hermes Agent
license: MIT
platforms: [linux]
metadata:
  hermes:
    tags: [geo, anndata, data-ingestion, sc-rna-seq, adapters, h5ad]
---

# sc-dataset-anndata-ingestion

## Purpose

Actively drive downloaded, biologically qualified GEO sample data into AnnData objects that comply with the fixed contract in `data/anndata_schema.json`. This skill's default mode is completion, not triage: missing adapters and missing GSM mappings are steps to work through, not stopping conditions. Use `manifest.json` and the format inventory as input clues. The inventory is preliminary; adapter reads and canonical validation determine whether the data were actually loaded.

## Definition of Done (mandatory)

An ingestion run is complete only when every included GSM has either (a) a written `.h5ad` that passed reopen validation against the canonical contract, or (b) an unresolved record in the import report backed by an exhausted adapter procedure and an exhausted GSM-mapping evidence search. Recognizing a format, creating an adapter, writing tests, or generating a report does not by itself constitute ingestion. A run that stops at `needs_adapter` or `needs_manual_review` without having executed those procedures is incomplete and must be continued, not filed.

This skill does not search GEO, qualify datasets, download files, modify qualification decisions, infer undocumented matrix semantics, or normalize expression values. It creates one validated `.h5ad` per included GSM at `data/anndata/<GSE>/<GSM>.h5ad`. Samples are kept separate so features from incompatible sample matrices are not silently combined.

## Inputs and tools

Require:

- `data/downloads/<GSE>/manifest.json`
- `data/downloads/<GSE>/format_report.json`
- the live catalog `data/geo.duckdb`, including dataset and sample decisions
- the canonical contract `data/anndata_schema.json`

Use `.agents/tools/sc_dataset/geo_anndata_load.py` and adapters under `.agents/tools/sc_dataset/adapters/`. The loader uses the format report for initial routing, then reads and validates the source contents. It writes run, file, attempt, and GSM statuses to DuckDB and reports to `data/anndata/<GSE>/anndata_import_report.json`.

## Adapter generality (mandatory policy)

An adapter is defined by the source's structure and format family, never by
a GEO accession. No adapter module, class, name, path list, sample name, or
branching logic may reference a specific GSE/GSM or one dataset's directory
layout. Two datasets that share a source format must load through the same
adapter; one dataset whose files span several formats may use several
existing adapters. A new dataset ID is never, by itself, a reason to add an
adapter. Prefer extending an existing adapter when the extension stays
general (evidence-gated and regression-tested) over adding a sibling class.
Keep adapters simple: small classes, minimal code, no speculative
abstractions. A new adapter must be demonstrated on more than one example —
two datasets of the same family when the corpus provides them, otherwise two
synthetic non-accession fixtures — before it is claimed to cover the family.

## Before creating an adapter (mandatory order)

1. Recognize the source structure from the format report and the raw file
   evidence (headers, member names, internal groups).
2. Review every registered adapter in `adapters/` and its discovery contract.
3. Determine whether an existing adapter already covers the structure.
4. If yes, use the existing adapter.
5. If an existing adapter covers the format class but misses a structural
   variant, generalize that adapter (evidence-gated, regression-tested)
   rather than adding a sibling.
6. Add a new adapter only for a genuinely new format/structure class. A new
   adapter must state: input contract, recognition criteria, supported
   variants, AnnData v1.1 output mapping, ambiguity behavior (refuse, never
   guess), and generality tests on synthetic non-accession fixtures.
7. No new dataset-specific adapters may be created. Facts about a single
   accession that are not derivable from the format (e.g. semantics or
   genome build confirmed only from that series' documentation) belong in the
   import report or the catalog as evidence notes, not in adapter code.
   `dense_dge_tar` is a frozen legacy exception that predates this policy:
   it stays registered for reproducibility, must not be extended, cloned, or
   used as a template, and must not be referenced when evaluating new
   accessions.

## Adapter registry

`.agents/tools/sc_dataset/adapters/` auto-registers every module exporting
`ADAPTER`; do not edit the loader to add a format. Currently available:

- `tenx_matrix_market`: matrix/barcodes/features triplets, loose or inside
  `.tar`, `.tar.gz`, `.tgz`, and `.zip` archives, read as streaming members
  without extracting to disk; unsafe member paths are skipped.
- `tenx_hdf5`: Cell Ranger HDF5 (`matrix`/`counts`/`filtered_matrix` group,
  `raw` fallback only when it is the sole complete matrix group).
- `h5ad_passthrough`: GSM-labelled `.h5ad` objects; contract columns are
  mapped by exact name, source-extra columns and skipped cell labels are
  disclosed in `uns.harmonization_notes`, and `cell_type` is never copied.
- `nested_tar_expression`: GSM-labelled archives inside an outer archive;
  inner members larger than 2 GiB are skipped for manual review.
- `dense_gene_cell`: loose gene-by-cell TSV/CSV/TXT (optionally gzipped);
  admitted only with header evidence, never transposed by shape guess.
- `dense_dge_tar`: frozen legacy dataset-specific readers for GSE150115 and
  GSE162335 (predate the generality policy); do not extend, clone, or reuse
  for other accessions. Every other registered adapter is format-family
  generic and accession-blind.

Formats outside expression ingestion stay out of scope but never end the
run: FASTQ requires a declared upstream quantification workflow; RDS/RData
requires a declared R conversion workflow; AIRR-rearrangement/clonotype
tables (TCR/BCR repertoire outputs, e.g. `*_airr_rearrangement.tsv.gz`,
`*_clonotypes.csv.gz`) are non-expression by format and require a declared
immune-profiling workflow. Record such files and their GSMs once as
`external_workflow_required` in the end record; do NOT route them through the
missing-adapter procedure or any expression conversion attempt, while the
remaining files of the dataset continue. Unknown HDF5 internals and
multimodal files without clear feature typing go through the
missing-adapter procedure and the mapping-evidence search first. Office
containers (XLSX), Loom, and similar documented container formats are
adapter work items: analyze the structure, evaluate a maintained reader
library (e.g. openpyxl, loompy) against project dependency rules —
declared in `pyproject.toml` and synced through `uv.lock`, never ad-hoc pip
installs — then add a generic container adapter with tests. Do not hand-scan
container internals with throwaway per-dataset code, and do not stop merely
because a dependency is not yet installed.

## GSM-to-source mapping: active evidence search (mandatory before any
unresolved verdict)

A source maps to a GSM only through explicit, verifiable evidence. When the
catalog or file names carry no direct mapping, search for one — in this
order — before leaving any sample unresolved:

1. Download manifests and format reports (`gsm_ids`, member paths with
   `GSM<digits>` tokens).
2. GEO metadata already in the catalog: GSM titles, source_name,
   characteristics, organism, platform.
3. Re-queried GEO SOFT `Sample` sections (`!Sample_title`,
   `!Sample_characteristics`, `!Sample_supplementary_file`) through existing
   metadata tooling — GSM-level supplementary links are an explicit mapping
   source even when the download stored only series-level files.
4. Documentation inside the download: README, filelist, de-multiplexing or
   sample-information tables. An internal sample code counts as mapped only
   when a GEO record ties that code to the GSM.
5. Structure in the data itself: for files containing several GSMs, split
   only on identifiers the source explicitly carries (per-GSM barcode
   namespaces, labelled groups, documented feature typing such as RNA vs HTO
   vs ADT). Splitting on inferred groupings is guessing.

Record every searched source and its outcome in the import report. A sample
may remain unresolved only after this ladder is exhausted, and its record
must name the concrete missing information. GSM titles implying a group of
files ("Line A01 to A05") or one multimodal library file referenced by
several GSM rows are not 1:1 mappings until the ladder produces a tie-back
record. Never guess or arbitrarily assign data to a GSM, never
split/merge/subset/transpose a matrix to force a mapping, and never
synthesize barcodes, gene IDs, or per-cell metadata the source does not
carry.

## Missing-adapter procedure (mandatory before concluding a format is
unsupported)

When no registered adapter recognizes a source, do not stop. Work through:

1. Inspect the real structure (members, headers, internal groups, magic).
2. Review every registered adapter's discovery contract and test any near
   miss.
3. Decide whether an existing adapter can be generalized to the variant
   (preferred when the format class matches).
4. If not, create one adapter for the format family — never GSE/GSM-specific.
5. Add tests for it (discovery, load, ambiguity refusal, contract mapping) on
   synthetic non-accession fixtures.
6. Let the registry auto-register it (module exporting `ADAPTER`); never edit
   the loader for a format.
7. Run it on the real data and attempt the AnnData build in the same session.
8. Only a format that remains ambiguous after these steps becomes an
   unresolved record.

If the family needs an external dependency, evaluate it against project
rules (declared in `pyproject.toml`, installed through the project package
flow, minimal and maintained) and apply the decision; a missing dependency
alone is not a reason to stop the run.

## Default workflow (active conversion)

1. Locate the downloaded files for the GSE and its catalogued GSMs:
   `data/downloads/<GSE>/supplementary/` plus `manifest.json`, and the
   include-decided GSM rows in `data/geo.duckdb` (both dataset- and
   sample-level decisions). Verify each file against the download manifest
   (present, non-empty, size and SHA-256 match); never re-download — report a
   manifest mismatch and stop that file instead.
2. Inventory every source, including archives and nested archives: enumerate
   members and read their headers/streamed contents (trio names, internal HDF5
   groups, table headers, README/filelist documents, exotic magic bytes).
   Prefer streaming readers; extract to disk only when a reader cannot stream,
   never overwrite or delete source files, and refresh `format_report.json`
   via `geo_format_inspect.py` when stale.
3. Determine the real format and structure of each file from contents, not
   file-name extensions.
4. Consult the adapter registry and run the loader (commands below).
5. Where no adapter fits, execute the missing-adapter procedure before
   concluding anything.
6. Where files do not map to GSMs, execute the mapping-evidence search before
   concluding anything.
7. Read the data for real: produce AnnData objects through adapters, let the
   loader enforce the contract, write each `.h5ad` to
   `data/anndata/<GSE>/<GSM>.h5ad`.
8. Reopen and validate every written file (the loader double-validates;
   spot-check outputs with a fresh read afterwards).
9. Record the outcome and provenance: import report, DuckDB import tables,
   per-GSM adapter/source/format evidence, and any unresolved samples with
   the concrete missing information.

The run mechanics below operate inside this active model and never replace
it.

## Run mechanics

1. Confirm the dataset decision is `include`. Only GSM rows with a stored sample decision of `include` may be loaded. Keep excluded and uncertain GSMs out of AnnData and preserve their status in the import report/database.
2. Check that the manifest and format report refer to the requested GSE. Review the format inventory, archive members, candidate triplets, and candidate-to-GSM mapping. Do not treat a format guess or complete filename triplet as validation.
3. Start an import run. A nonzero exit code is expected while samples remain unresolved; read its JSON output and continue based on the reported status:

   ```bash
   uv run python .agents/tools/sc_dataset/geo_anndata_load.py \
     --gse GSE_ID --db data/geo.duckdb \
     --download-root data/downloads --output-root data/anndata \
     --schema data/anndata_schema.json --max-iterations 10 --pretty
   ```

4. If a registered adapter succeeds, review the validation summary and output files. The loader validates in memory, writes to a temporary H5AD, reopens it, validates it again, and atomically renames it only after both validations pass.
5. If the report returns `needs_adapter`, `partial`, or a recoverable adapter error, that is a work item, not a conclusion: run the missing-adapter procedure, then retry the unresolved input with the returned `run_id` and the new or extended adapter name. The stored `needs_adapter` row is the loader's own claim, never closure evidence: only `geo_anndata_audit.py` accepting a review artifact with the executed procedure (schema in `sc-dataset-anndata-ingestion-review`) may close such a case:

   ```bash
   uv run python .agents/tools/sc_dataset/geo_anndata_load.py \
     --gse GSE_ID --run-id RUN_ID --adapter ADAPTER_NAME --pretty
   ```

6. A custom module must export `ADAPTER`, an instance implementing `discover(context)` and `load(context, candidate)`. Reuse the `AdapterContext` and `LoadCandidate` types from `adapters.base`. Discovery must map a source to a GSM only when the mapping is explicit and unambiguous. The loader imports project adapter modules; never execute code from downloaded files or archives.
7. Stage order after the sealed registration is fixed: download -> `geo_format_inspect.py` -> `geo_anndata_prepare.py` -> `geo_anndata_load.py`. Continue only while the recorded run has iterations remaining, up to ten total. Inspect each new error before changing code. Do not repeat an unchanged failed attempt. Preserve successful GSM outputs while resolving other samples.
8. When the run reaches `success`, report the `.h5ad` paths and schema version/hash. `needs_manual_review` is admissible only after the missing-adapter procedure and the mapping-evidence search are exhausted for that sample; retain diagnostics and attempt history and name the exact evidence still missing. Do not call a whole dataset intrinsically impossible to load.

## Adapter requirements

- Prefer existing format-specific readers and parsers. Extend the adapter registry only for a real input format not handled by a registered adapter.
- Keep adapters focused on source decoding and mapping. The common loader enforces the AnnData contract after adapter output.
- Never invent feature IDs, GSM mappings, donor metadata, or matrix semantics. Leave unknown metadata null and preserve unresolved information in provenance notes.
- Keep `obs.cell_type` null until a separate per-cell annotation step.
- `X` must be cells × features, CSR, `float32`, with `obs` and `var` in matching order.
- The exact `obs` and `var` columns and dtypes come from `data/anndata_schema.json`. Do not add source-specific columns; retain extra source fields in provenance or the catalog.
- Set `uns.matrix_semantics` to `raw counts`, `normalized`, or `unknown` only from evidence. Do not normalize during import. Populate `layers['counts']` only if raw counts are confirmed and the matrix aligns exactly with `X`.
- Use unique `cell_id` and `feature_id` indices. Prefix source barcodes with GSM when needed. Do not silently deduplicate repeated feature IDs or barcodes; record the failure for review.
- Preserve source files. Read archives without unsafe path extraction; avoid extracting downloaded members when a streaming reader is possible.

## Interpretation of statuses

- `success`: all included GSMs were mapped, loaded, validated against the canonical schema, written, and reopened successfully.
- `partial`: at least one included GSM succeeded and at least one remains unresolved.
- `needs_adapter`: no available adapter could load an eligible source yet; the bounded workflow may continue.
- `failed`: the run itself could not proceed, for example because required inputs or the catalog were unavailable.
- `needs_manual_review`: permitted only after the missing-adapter procedure and the mapping-evidence ladder were exhausted for the sample and recorded; the unresolved record names the concrete missing information. Also used when the iteration limit is reached.
- Individual files and GSMs have separate statuses. A failure for one source must not erase successful outputs or decisions for other samples.
- Per-file status aggregates the whole run's attempt history: a path that failed then succeeded across resumed iterations is `partial`, and earlier `success` file rows must survive later iterations untouched.

## Companion stages (pipeline loop)

`sc-dataset-pipeline` steps 15-19 make ingestion a reviewed loop: the
independent read-only auditor `.agents/tools/sc_dataset/geo_anndata_audit.py`
(h5py-structural per-GSM verification against `data/anndata_schema.json`,
manifest integrity, report cross-check, fail-closed partition) gates stage
closure, and `sc-dataset-anndata-ingestion-review` adjudicates every
unresolved item with a root-cause taxonomy before any controlled fix is
attempted. This skill's DoD is unchanged; the audit defines when it is met.

## Boundaries

- Do not change the canonical schema while building a dataset. A contract change requires an explicit project-wide revision.
- Do not classify a parseable file as valid expression data until dimensions, axes, sample mapping, and identifiers pass checks.
- Unknown matrix semantics are acceptable for ingestion when values can be faithfully represented; retain `unknown` and do not run normalization.
- FASTQ and non-expression inputs cannot be converted into expression matrices without a declared upstream quantification workflow. Record them as requiring that workflow or manual review.
- Never alter matrix semantics, transpose by guess, or reshape identifiers to force a successful conversion; a faithful unresolved record beats a plausible file.
- A source that maps cleanly but breaks the value admission rules (non-numeric or empty cells inside the expression block, label overflow into value cells, non-integer values in a file claiming counts) is recorded unresolved with per-file content-violation counts; never zero-fill, truncate corrupt rows, or retype values to push it through (GSE140123 counts workbook: 16 overflow rows, 1.43% empty cells, 6.37% non-integers -> source_content_invalid).
- This skill records technical importability, not biological qualification or readiness for downstream comparative analysis.
