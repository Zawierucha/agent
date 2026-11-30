"""Read XLSX dense matrices only when the header row ties every column back to a catalogued sample.

Input contract: loose ``.xlsx`` workbooks holding one dense, feature-by-column
table per worksheet.  The first non-empty row is the header: its first cell is
the feature-label column name and its remaining string cells are column
labels.  A column label maps to a GSM only through explicit catalog evidence:
the label equals the GSM record's ``title`` (case-insensitive, after
stripping surrounding whitespace) or equals the GSM identifier itself.
Recognition criteria: every matrix column maps to a DISTINCT include-listed
GSM and the file covers the whole include list; row labels are non-empty,
unique feature identifiers and every data cell is a finite number.
Supported variants: single or multiple worksheets (first fully evidenced
worksheet wins).  When several files in one series map to the same GSM set,
the all-integer-valued file is preferred for loading and the other files are
disclosed in ``uns.harmonization_notes`` as NOT-loaded alternative
representations; they are never merged or averaged.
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
    """Return {label: gsm} only when the tie-back is complete, exact, and one-to-one."""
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
            if header is None or _text(header[0]) is None:
                continue
            labels = [_text(cell) for cell in header[1:]]
            if not labels or any(label is None for label in labels) or len(set(labels)) != len(labels):
                continue
            mapping = _mapped_columns(context, labels)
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
        for path in sorted(context.supplementary_dir.rglob("*")):
            if not path.is_file() or path.suffix.lower() != SUPPORTED_SUFFIX or path.name.startswith(TEMP_PREFIX):
                continue
            evidence = _probe(path, context)
            if evidence is not None:
                probed.append(evidence)
        if not probed:
            return []
        integer_files = [item for item in probed if item["all_integer"]]
        if len(probed) == 1:
            chosen, alternatives = probed[0], []
        elif len(integer_files) == 1:
            chosen = integer_files[0]
            alternatives = [item for item in probed if item is not chosen]
        else:
            return []
        candidates = []
        for label, gsm in chosen["mapping"].items():
            components = {"sheet": chosen["sheet"], "column_label": label, "n_columns": len(chosen["labels"]),
                          "alternatives": sorted(str(item["path"].name) for item in alternatives)}
            candidates.append(LoadCandidate(gsm, chosen["path"], str(chosen["path"].relative_to(context.supplementary_dir)),
                                            "dense_matrix_xlsx_workbook", components))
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
        label = candidate.components["column_label"]
        if (evidence is None or evidence["sheet"] != candidate.components["sheet"]
                or evidence["mapping"].get(label) != candidate.gsm_id):
            raise ValueError("XLSX header no longer ties the candidate column to this sample record")
        features = evidence["features"]
        values = evidence["columns"][label]
        integer_counts = _integer_evidence(values)
        array = np.asarray(values, dtype=np.float64)
        nz = np.flatnonzero(array)
        if nz.size:
            x = sparse.coo_matrix((array[nz].astype(np.float32), (np.zeros(nz.size, dtype=np.int32), nz.astype(np.int32))),
                                  shape=(1, len(features))).tocsr().astype(np.float32)
        else:
            x = sparse.csr_matrix((1, len(features)), dtype=np.float32)
        sample = context.sample_metadata.get(candidate.gsm_id, {})
        contract = context.canonical_schema["anndata_contract"]
        source_barcode = f"{candidate.gsm_id}:{label}"
        obs_values = {
            "sample_id": [candidate.gsm_id], "source_barcode": [source_barcode],
            "donor_id": [sample.get("patient_id") or pd.NA],
            "organism": [sample.get("organism") or pd.NA],
            "tissue": [sample.get("tissue") or sample.get("tissue_source") or pd.NA],
            "cell_type": [pd.NA], "disease": [sample.get("disease") or sample.get("disease_status") or pd.NA],
            "condition": [sample.get("disease_status") or pd.NA], "assay": [pd.NA],
            "modality": [pd.NA],
            "timepoint": [sample.get("timepoint") or sample.get("timepoint_value") or pd.NA],
            "source_accession": [context.gse_id], "n_counts": [pd.NA],
            "n_features": [pd.NA], "percent_mito": [pd.NA],
        }
        obs = self._frame(1, obs_values, contract["obs"])
        obs.index = pd.Index([source_barcode], name="cell_id")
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
