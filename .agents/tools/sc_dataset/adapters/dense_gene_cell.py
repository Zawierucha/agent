"""Read delimited gene-by-cell tables only when headers prove matrix axes."""
from __future__ import annotations

import csv
import gzip
import re
from pathlib import Path
from typing import Any

import anndata as ad
import numpy as np
import pandas as pd
from scipy import sparse

from .base import AdapterContext, LoadCandidate

GSM_RE = re.compile(r"GSM\d+", re.IGNORECASE)
GENE_HEADERS = {"gene", "genes", "gene.name", "gene_name", "geneid", "gene_id", "feature", "feature_id", "featureid"}
SUPPORTED_SUFFIXES = {".tsv", ".csv", ".txt"}


def _gsm_for_path(context: AdapterContext, path: Path) -> str | None:
    relative = str(path.relative_to(context.supplementary_dir))
    match = GSM_RE.search(relative)
    if match and match.group(0).upper() in context.include_gsms:
        return match.group(0).upper()
    for listing in (context.manifest.get("files", []), context.format_report.get("files", [])):
        for item in listing:
            listed = item.get("relative_path") or item.get("filename") or item.get("name")
            gsm = GSM_RE.fullmatch(str(item.get("gsm_id") or item.get("sample_id") or item.get("gsm") or ""))
            if listed and (str(listed) == relative or Path(str(listed)).name == path.name) and gsm and gsm.group(0).upper() in context.include_gsms:
                return gsm.group(0).upper()
    return None


def _open_text(path: Path):
    return gzip.open(path, "rt", encoding="utf-8-sig", newline="") if path.name.lower().endswith(".gz") else path.open("rt", encoding="utf-8-sig", newline="")


class DenseGeneCellAdapter:
    name = "dense_gene_cell"

    def discover(self, context: AdapterContext) -> list[LoadCandidate]:
        found = []
        for path in sorted(context.supplementary_dir.rglob("*")):
            if not path.is_file():
                continue
            compressed = path.suffix.lower() == ".gz"
            suffix = path.with_suffix("").suffix.lower() if compressed else path.suffix.lower()
            if suffix not in SUPPORTED_SUFFIXES:
                continue
            gsm = _gsm_for_path(context, path)
            if gsm is None:
                continue
            try:
                with _open_text(path) as stream:
                    line = stream.readline()
                delimiter = "," if suffix == ".csv" else "\t"
                header = next(csv.reader([line], delimiter=delimiter))
                labels = [value.strip() for value in header[1:]]
                if len(header) < 2 or header[0].strip().lower() not in GENE_HEADERS or any(not value for value in labels) or len(labels) != len(set(labels)):
                    continue
                if any(value.lower() in {"barcode", "barcodes", "gene", "gene_id", "feature_id"} for value in labels):
                    continue
            except (OSError, UnicodeDecodeError, csv.Error, StopIteration):
                continue
            found.append(LoadCandidate(gsm, path, str(path.relative_to(context.supplementary_dir)),
                                       "dense_gene_by_cell_delimited", {"delimiter": delimiter}))
        return found

    @staticmethod
    def _frame(length: int, values: dict[str, list[Any]], specs: dict[str, Any]) -> pd.DataFrame:
        frame = pd.DataFrame(index=range(length))
        for column, spec in specs.items():
            if column != "index":
                frame[column] = pd.Series(values.get(column, [pd.NA] * length), dtype=spec["dtype"])
        return frame

    def load(self, context: AdapterContext, candidate: LoadCandidate) -> ad.AnnData:
        with _open_text(candidate.source_path) as stream:
            rows = csv.reader(stream, delimiter=candidate.components["delimiter"])
            header = next(rows, None)
            if not header or len(header) < 2 or header[0].strip().lower() not in GENE_HEADERS:
                raise ValueError("Dense matrix header lacks gene feature evidence")
            barcodes = [value.strip() for value in header[1:]]
            if any(not value for value in barcodes) or len(set(barcodes)) != len(barcodes):
                raise ValueError("Cell identifiers are empty or duplicated")
            feature_ids, row_parts, col_parts, data_parts = [], [], [], []
            integer_counts = True
            for row_number, row in enumerate(rows, start=2):
                if not row or all(not value.strip() for value in row):
                    continue
                if len(row) != len(barcodes) + 1:
                    raise ValueError(f"Dense matrix row {row_number} has the wrong number of values")
                feature = row[0].strip()
                if not feature:
                    raise ValueError(f"Dense matrix row {row_number} has an empty feature ID")
                try:
                    values = np.asarray([float(value) for value in row[1:]], dtype=np.float64)
                except ValueError as exc:
                    raise ValueError(f"Dense matrix row {row_number} contains non-numeric values") from exc
                if not np.isfinite(values).all() or (values < 0).any():
                    raise ValueError(f"Dense matrix row {row_number} contains negative or non-finite values")
                integer_counts = integer_counts and bool(np.equal(values, np.floor(values)).all())
                feature_ids.append(feature)
                nz = np.flatnonzero(values)
                if nz.size:
                    row_parts.append(np.full(nz.size, len(feature_ids) - 1, dtype=np.int32))
                    col_parts.append(nz.astype(np.int32, copy=False))
                    data_parts.append(values[nz].astype(np.float32))
        if not feature_ids:
            raise ValueError("Dense matrix contains no feature rows")
        if len(set(feature_ids)) != len(feature_ids):
            raise ValueError("Feature identifiers are duplicated; refusing to alter source identifiers")
        if data_parts:
            feature_by_cell = sparse.coo_matrix((np.concatenate(data_parts), (np.concatenate(row_parts), np.concatenate(col_parts))),
                                                shape=(len(feature_ids), len(barcodes)), dtype=np.float32)
        else:
            feature_by_cell = sparse.coo_matrix((len(feature_ids), len(barcodes)), dtype=np.float32)
        x = feature_by_cell.transpose().tocsr().astype(np.float32)
        sample = context.sample_metadata.get(candidate.gsm_id, {})
        contract = context.canonical_schema["anndata_contract"]
        n = len(barcodes)
        obs_values = {
            "sample_id": [candidate.gsm_id] * n, "source_barcode": barcodes,
            "donor_id": [sample.get("patient_id") or pd.NA] * n,
            "organism": [sample.get("organism") or pd.NA] * n,
            "tissue": [sample.get("tissue") or sample.get("tissue_source") or pd.NA] * n,
            "cell_type": [pd.NA] * n, "disease": [sample.get("disease") or sample.get("disease_status") or pd.NA] * n,
            "condition": [sample.get("disease_status") or pd.NA] * n, "assay": [pd.NA] * n,
            "modality": [pd.NA] * n,
            "timepoint": [sample.get("timepoint") or sample.get("timepoint_value") or pd.NA] * n,
            "source_accession": [context.gse_id] * n, "n_counts": [pd.NA] * n,
            "n_features": [pd.NA] * n, "percent_mito": [pd.NA] * n,
        }
        obs = self._frame(n, obs_values, contract["obs"])
        obs.index = pd.Index([f"{candidate.gsm_id}:{barcode}" for barcode in barcodes], name="cell_id")
        var = self._frame(len(feature_ids), {"feature_name": [pd.NA] * len(feature_ids),
                          "feature_type": [pd.NA] * len(feature_ids), "genome_build": [pd.NA] * len(feature_ids)}, contract["var"])
        var.index = pd.Index(feature_ids, name="feature_id")
        result = ad.AnnData(X=x, obs=obs, var=var)
        if integer_counts:
            result.layers["counts"] = x.copy()
            result.uns["counts_confirmed"] = True
        result.uns.update({
            "schema_version": context.canonical_schema["schema_version"], "schema_id": context.canonical_schema["schema_id"],
            "schema_sha256": context.schema_sha256, "source_gse": context.gse_id,
            "source_format": {"format": "dense gene-by-cell delimited table", "file": candidate.source_path.name},
            "matrix_semantics": "raw counts" if integer_counts else "unknown", "feature_id_namespace": "unknown",
            "harmonization_notes": "orientation taken from header evidence; cells are columns",
        })
        record = next((item for item in context.manifest.get("files", []) if item.get("filename") == candidate.source_path.name), None)
        if record and record.get("sha256"):
            result.uns["source_format"]["source_sha256"] = record["sha256"]
        return result


ADAPTER = DenseGeneCellAdapter()
