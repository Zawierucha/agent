"""Read XLSX dense matrices only when the header row ties every column back to a catalogued sample.

Input contract: loose ``.xlsx`` workbooks holding a dense, feature-by-column
table per worksheet. The first non-empty row provides string column labels in
all cells after the optional feature-label cell. Labels map by exact GSM/title
match first, then by exact title tokens separated by underscore, slash, hyphen,
period, or whitespace. Token mapping permits multiple columns per GSM
only when every label maps to one GSM and the included GSM set is covered.
Recognition criteria: row labels are non-empty, unique feature identifiers
and every data cell is a finite number. A header may have a blank leading
feature-label cell; the column labels establish orientation, never shape.
Supported variants: single or multiple worksheets (first fully evidenced
worksheet wins). For identical mapped labels, a unique raw-counts filename
(``counts`` or ``raw`` token) takes precedence over normalized filename
(``tpm``, ``fpkm``, ``cpm``, or ``log`` token); otherwise existing integer
value preference and ambiguity refusal apply. Alternatives are disclosed in
``uns.harmonization_notes`` and are never merged or averaged.
Output mapping: AnnData v1.1 canonical contract; orientation evidence is the
header-to-GSM mapping itself (columns are cells, rows are features; no
shape-based transposition).  Semantics evidence: all loaded values are
non-negative integers -> raw counts with ``layers['counts']`` and
``counts_confirmed``; otherwise unknown with no layer.
Ambiguity behavior: refuse (no candidates) rather than guess -- a file with
unmapped, duplicated, or incompletely covering columns, non-string headers,
non-numeric or blank data cells (including uncached formula results), a
missing title field in the catalog metadata, or an unresolved multi-file
preference (zero or several all-integer files) yields no candidate.
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import anndata as ad
import numpy as np
import pandas as pd
from openpyxl import load_workbook
from scipy import sparse

from .base import AdapterContext, LoadCandidate

SUPPORTED_SUFFIX = ".xlsx"
TEMP_PREFIX = "~$"


def _text(value: Any) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if np.isfinite(number) else None


def _integer_evidence(values: list[float]) -> bool:
    return bool(values) and all(number.is_integer() and number >= 0 for number in values)


def _mapped_columns(context: AdapterContext, labels: list[str]) -> dict[str, str] | None:
    """Return {label: gsm} only when the exact-label tie-back is complete and one-to-one."""
    mapping: dict[str, str] = {}
    for label in labels:
        matches: set[str] = set()
        for gsm in sorted(context.include_gsms):
            if label.casefold() == gsm.strip().casefold():
                matches.add(gsm)
            title = context.sample_metadata.get(gsm, {}).get("title")
            if isinstance(title, str) and title.strip() and label.casefold() == title.strip().casefold():
                matches.add(gsm)
        if len(matches) != 1:
            return None
        (gsm,) = matches
        if gsm in mapping.values():
            return None
        mapping[label] = gsm
    if not mapping or set(mapping.values()) != set(context.include_gsms):
        return None
    return mapping


def _token_mapped_columns(context: AdapterContext, labels: list[str]) -> dict[str, str] | None:
    """Map composite labels by delimiter-separated exact title tokens."""
    mapping: dict[str, str] = {}
    for label in labels:
        matches: set[str] = set()
        for token in re.split(r"[_/.\-\s]+", label):
            for gsm in context.include_gsms:
                title = context.sample_metadata.get(gsm, {}).get("title")
                if isinstance(title, str) and title.strip() and token.casefold() == title.strip().casefold():
                    matches.add(gsm)
        if len(matches) != 1:
            return None
        (gsm,) = matches
        mapping[label] = gsm
    if not mapping or set(mapping.values()) != set(context.include_gsms):
        return None
    return mapping


def _complete_mapping(context: AdapterContext, labels: list[str]) -> dict[str, str] | None:
    """Use the unchanged exact path first, then accept only a complete token mapping."""
    exact = _mapped_columns(context, labels)
    return exact if exact is not None else _token_mapped_columns(context, labels)


def _filename_semantics(path: Path) -> str | None:
    """Return explicit raw/normalized filename evidence, or None if ambiguous."""
    tokens = {token.casefold() for token in re.split(r"[_/.\-\s]+", path.stem) if token}
    raw = bool(tokens & {"counts", "raw"})
    normalized = bool(tokens & {"tpm", "fpkm", "cpm", "log"})
    if raw == normalized:
        return None
    return "raw" if raw else "normalized"


def _probe_header(path: Path, context: AdapterContext) -> dict[str, Any] | None:
    """Return complete header mapping evidence without interpreting matrix values."""
    try:
        workbook = load_workbook(path, data_only=True, read_only=True)
    except Exception:  # noqa: BLE001 - an unreadable workbook is refused, not a crash
        return None
    try:
        for sheet in workbook.worksheets:
            rows = sheet.iter_rows(values_only=True)
            header: list[Any] | None = None
            for row in rows:
                cells = list(row)
                if any(_text(cell) is not None or _number(cell) is not None for cell in cells):
                    header = cells
                    break
            if header is None:
                continue
            while header and _text(header[-1]) is None:
                header.pop()
            labels = [_text(cell) for cell in header[1:]]
            if not labels or any(label is None for label in labels) or len(set(labels)) != len(labels):
                continue
            mapping = _complete_mapping(context, labels)
            if mapping is not None:
                return {"sheet": sheet.title, "labels": labels, "mapping": mapping, "path": path}
    finally:
        workbook.close()
    return None


def _probe(path: Path, context: AdapterContext) -> dict[str, Any] | None:
    """Read a workbook values-only and return the first fully evidenced worksheet."""
    try:
        workbook = load_workbook(path, data_only=True, read_only=True)
    except Exception:  # noqa: BLE001 - an unreadable workbook is refused, not a crash
        return None
    try:
        for sheet in workbook.worksheets:
            rows = sheet.iter_rows(values_only=True)
            header: list[Any] | None = None
            for row in rows:
                cells = list(row)
                if any(_text(cell) is not None or _number(cell) is not None for cell in cells):
                    header = cells
                    break
            if header is None:
                continue
            while header and _text(header[-1]) is None:
                header.pop()
            labels = [_text(cell) for cell in header[1:]]
            if not labels or any(label is None for label in labels) or len(set(labels)) != len(labels):
                continue
            mapping = _complete_mapping(context, labels)
            if mapping is None:
                continue
            features: list[str] = []
            columns: dict[str, list[float]] = {label: [] for label in labels}
            for row in rows:
                cells = list(row)
                if all(_text(cell) is None and _number(cell) is None for cell in cells):
                    continue
                feature = _text(cells[0]) if cells else None
                if feature is None or len(cells) < len(header) or feature in features:
                    return None
                values: list[float] = []
                for label in labels:
                    number = _number(cells[labels.index(label) + 1])
                    if number is None:
                        return None
                    values.append(number)
                features.append(feature)
                for label, number in zip(labels, values):
                    columns[label].append(number)
            if not features:
                continue
            return {"sheet": sheet.title, "labels": labels, "mapping": mapping, "features": features,
                    "columns": columns, "all_integer": all(_integer_evidence(values) for values in columns.values()),
                    "path": path}
    finally:
        workbook.close()
    return None


class XlsxDenseMatrixAdapter:
    name = "xlsx_dense_matrix"

    def discover(self, context: AdapterContext) -> list[LoadCandidate]:
        probed: list[dict[str, Any]] = []
        header_probed: list[dict[str, Any]] = []
        for path in sorted(context.supplementary_dir.rglob("*")):
            if not path.is_file() or path.suffix.lower() != SUPPORTED_SUFFIX or path.name.startswith(TEMP_PREFIX):
                continue
            header_evidence = _probe_header(path, context)
            if header_evidence is not None:
                header_probed.append(header_evidence)
            evidence = _probe(path, context)
            if evidence is not None:
                probed.append(evidence)
        if not probed and len(header_probed) < 2:
            return []
        chosen_by_name = None
        precedence_reason = None
        precedence_pool = header_probed if len(header_probed) > 1 else probed
        if len(precedence_pool) > 1 and all(item["mapping"] == precedence_pool[0]["mapping"] for item in precedence_pool):
            semantic_files = [(item, _filename_semantics(item["path"])) for item in precedence_pool]
            raw_files = [item for item, semantic in semantic_files if semantic == "raw"]
            normalized_files = [item for item, semantic in semantic_files if semantic == "normalized"]
            if (len(raw_files) == 1 and normalized_files
                    and len(raw_files) + len(normalized_files) == len(precedence_pool)):
                chosen_by_name = next(
                    (item for item in probed if item["path"] == raw_files[0]["path"]), raw_files[0]
                )
                precedence_reason = (
                    f"Selected {chosen_by_name['path'].name} over "
                    f"{', '.join(item['path'].name for item in normalized_files)} "
                    "by raw-counts filename evidence"
                )
        integer_files = [item for item in probed if item["all_integer"]]
        if chosen_by_name is not None:
            chosen = chosen_by_name
            alternatives = [item for item in precedence_pool if item["path"] != chosen["path"]]
        elif len(probed) == 1:
            chosen, alternatives = probed[0], []
        elif len(integer_files) == 1:
            chosen = integer_files[0]
            alternatives = [item for item in probed if item is not chosen]
        else:
            return []
        chosen.setdefault("all_integer", False)
        labels_by_gsm: dict[str, list[str]] = {}
        for label, gsm in chosen["mapping"].items():
            labels_by_gsm.setdefault(gsm, []).append(label)
        candidates = []
        for gsm, gsm_labels in labels_by_gsm.items():
            components = {"sheet": chosen["sheet"], "column_label": gsm_labels[0],
                          "column_labels": json.dumps(gsm_labels), "n_columns": len(chosen["labels"]),
                          "gsm_n_columns": len(gsm_labels),
                          "alternatives": sorted(str(item["path"].name) for item in alternatives)}
            warnings = [precedence_reason] if precedence_reason else []
            candidates.append(LoadCandidate(
                gsm, chosen["path"], str(chosen["path"].relative_to(context.supplementary_dir)),
                "dense_matrix_xlsx_workbook", components, warnings=warnings,
            ))
        return candidates

    @staticmethod
    def _frame(length: int, values: dict[str, list[Any]], specs: dict[str, Any]) -> pd.DataFrame:
        frame = pd.DataFrame(index=range(length))
        for column, spec in specs.items():
            if column != "index":
                frame[column] = pd.Series(values.get(column, [pd.NA] * length), dtype=spec["dtype"])
        return frame

    def load(self, context: AdapterContext, candidate: LoadCandidate) -> ad.AnnData:
        evidence = _probe(candidate.source_path, context)
        labels = json.loads(candidate.components.get(
            "column_labels", json.dumps([candidate.components["column_label"]])
        ))
        if evidence is not None:
            if (evidence["sheet"] != candidate.components["sheet"]
                    or any(evidence["mapping"].get(label) != candidate.gsm_id for label in labels)):
                raise ValueError("XLSX header no longer ties the candidate columns to this sample record")
            features = evidence["features"]
            values_by_label = [evidence["columns"][label] for label in labels]
            integer_counts = all(_integer_evidence(values) for values in values_by_label)
            array = np.asarray(values_by_label, dtype=np.float32)
            x = sparse.csr_matrix(array, dtype=np.float32)
        else:
            header_evidence = _probe_header(candidate.source_path, context)
            if (header_evidence is None or header_evidence["sheet"] != candidate.components["sheet"]
                    or any(header_evidence["mapping"].get(label) != candidate.gsm_id for label in labels)):
                raise ValueError("XLSX header no longer ties the candidate columns to this sample record")
            raise ValueError("XLSX matrix values do not satisfy the dense matrix contract")
        sample = context.sample_metadata.get(candidate.gsm_id, {})
        contract = context.canonical_schema["anndata_contract"]
        source_barcodes = [f"{candidate.gsm_id}:{item}" for item in labels]
        n_cells = len(labels)
        obs_values = {
            "sample_id": [candidate.gsm_id] * n_cells, "source_barcode": source_barcodes,
            "donor_id": [sample.get("patient_id") or pd.NA] * n_cells,
            "organism": [sample.get("organism") or pd.NA] * n_cells,
            "tissue": [sample.get("tissue") or sample.get("tissue_source") or pd.NA] * n_cells,
            "cell_type": [pd.NA] * n_cells,
            "disease": [sample.get("disease") or sample.get("disease_status") or pd.NA] * n_cells,
            "condition": [sample.get("disease_status") or pd.NA] * n_cells, "assay": [pd.NA] * n_cells,
            "modality": [pd.NA] * n_cells,
            "timepoint": [sample.get("timepoint") or sample.get("timepoint_value") or pd.NA] * n_cells,
            "source_accession": [context.gse_id] * n_cells, "n_counts": [pd.NA] * n_cells,
            "n_features": [pd.NA] * n_cells, "percent_mito": [pd.NA] * n_cells,
        }
        obs = self._frame(n_cells, obs_values, contract["obs"])
        obs.index = pd.Index(source_barcodes, name="cell_id")
        var = self._frame(len(features), {"feature_name": features,
                                          "feature_type": [pd.NA] * len(features),
                                          "genome_build": [pd.NA] * len(features)}, contract["var"])
        var.index = pd.Index(features, name="feature_id")
        result = ad.AnnData(X=x, obs=obs, var=var)
        notes = ["orientation taken from header-to-GSM mapping; matrix columns are cells, row labels are features"]
        if integer_counts:
            result.layers["counts"] = x.copy()
            result.uns["counts_confirmed"] = True
        alternatives = candidate.components.get("alternatives") or []
        if alternatives:
            notes.append("NOT-loaded alternative representations for the same GSM coverage: "
                         + ", ".join(alternatives) + " (never merged or averaged)")
        result.uns.update({
            "schema_version": context.canonical_schema["schema_version"], "schema_id": context.canonical_schema["schema_id"],
            "schema_sha256": context.schema_sha256, "source_gse": context.gse_id,
            "source_format": {"format": "dense matrix in XLSX workbook", "file": candidate.source_path.name,
                              "sheet": candidate.components["sheet"], "n_columns": candidate.components["n_columns"]},
            "matrix_semantics": "raw counts" if integer_counts else "unknown", "feature_id_namespace": "unknown",
            "harmonization_notes": "; ".join(notes),
        })
        record = next((item for item in context.manifest.get("files", []) if item.get("filename") == candidate.source_path.name), None)
        if record and record.get("sha256"):
            result.uns["source_format"]["source_sha256"] = record["sha256"]
        return result


ADAPTER = XlsxDenseMatrixAdapter()
