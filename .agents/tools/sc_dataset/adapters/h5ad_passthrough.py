"""Map GSM-labelled H5AD objects into canonical AnnData columns."""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import anndata as ad
import numpy as np
import pandas as pd
from scipy import sparse

from .base import AdapterContext, LoadCandidate

GSM_RE = re.compile(r"GSM\d+", re.IGNORECASE)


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


def _integer_counts(matrix: Any) -> bool:
    values = matrix.data if sparse.issparse(matrix) else np.asarray(matrix).ravel()
    return bool(np.isfinite(values).all() and (values >= 0).all() and np.equal(values, np.floor(values)).all())


class H5adPassthroughAdapter:
    name = "h5ad_passthrough"

    def discover(self, context: AdapterContext) -> list[LoadCandidate]:
        found = []
        for path in sorted(context.supplementary_dir.rglob("*")):
            if path.is_file() and path.suffix.lower() == ".h5ad":
                gsm = _gsm_for_path(context, path)
                if gsm:
                    found.append(LoadCandidate(gsm, path, str(path.relative_to(context.supplementary_dir)), "h5ad", {}))
        return found

    @staticmethod
    def _frame(source: pd.DataFrame, length: int, specs: dict[str, Any], null_columns: set[str] | None = None) -> pd.DataFrame:
        result = pd.DataFrame(index=range(length))
        null_columns = null_columns or set()
        for column, spec in specs.items():
            if column == "index":
                continue
            values = [pd.NA] * length if column in null_columns or column not in source.columns else source[column].tolist()
            result[column] = pd.Series(values, dtype=spec["dtype"])
        return result

    def load(self, context: AdapterContext, candidate: LoadCandidate) -> ad.AnnData:
        source = ad.read_h5ad(candidate.source_path)
        if source.n_obs == 0 or source.n_vars == 0:
            raise ValueError("H5AD source has an empty cell or feature axis")
        labels = [str(value) for value in source.obs_names]
        if any(not value for value in labels):
            raise ValueError("H5AD source has empty cell identifiers")
        matrix = source.X
        x = matrix.tocsr().astype(np.float32) if sparse.issparse(matrix) else sparse.csr_matrix(np.asarray(matrix, dtype=np.float32))
        if not np.isfinite(x.data).all():
            raise ValueError("H5AD X contains non-finite values")
        contract = context.canonical_schema["anndata_contract"]
        obs = self._frame(source.obs, source.n_obs, contract["obs"], {"cell_type", "source_barcode"})
        if source.obs.index.name is None:
            obs["source_barcode"] = pd.Series(labels, dtype="string")
        obs.index = pd.Index([f"{candidate.gsm_id}:{label}" for label in labels], name="cell_id")
        var = self._frame(source.var, source.n_vars, contract["var"])
        alias_used = "genome_build" not in source.var.columns and "assembly" in source.var.columns
        if alias_used:
            var["genome_build"] = pd.Series(source.var["assembly"].tolist(), dtype="string")
        var.index = pd.Index([str(value) for value in source.var_names], name="feature_id")
        integer = _integer_counts(matrix)
        result = ad.AnnData(X=x, obs=obs, var=var)
        if integer:
            result.layers["counts"] = x.copy()
            result.uns["counts_confirmed"] = True
        result.uns.update({
            "schema_version": context.canonical_schema["schema_version"],
            "schema_id": context.canonical_schema["schema_id"], "schema_sha256": context.schema_sha256,
            "source_gse": context.gse_id, "source_format": {"format": "H5AD", "file": candidate.source_path.name},
            "matrix_semantics": "raw counts" if integer else "unknown", "feature_id_namespace": "unknown",
            "harmonization_notes": "Source contract columns were mapped by exact name; unavailable values remain null.",
        })
        extra_obs = [str(column) for column in source.obs.columns
                     if column not in contract["obs"] or column == "source_barcode"]
        extra_var = [str(column) for column in source.var.columns if column not in contract["var"]]
        notes = result.uns["harmonization_notes"]
        if extra_obs or extra_var:
            notes = "Mapped columns by name; missing values remain null."
            parts = (["obs: " + ", ".join(extra_obs)] if extra_obs else []) + (["var: " + ", ".join(extra_var)] if extra_var else [])
            notes += " Other fields omitted (" + "; ".join(parts) + ")."
        if "cell_type" in source.obs and source.obs["cell_type"].notna().any():
            notes += " cell_type annotations; not copied."
        source_layers = sorted(str(key) for key in source.layers if key is not None)
        if source_layers and not integer:
            notes += " source expression layers were not copied: " + ", ".join(source_layers)
        if alias_used:
            notes += "; var column genome_build mapped from source alias assembly"
        result.uns["harmonization_notes"] = notes
        record = next((item for item in context.manifest.get("files", []) if item.get("filename") == candidate.source_path.name), None)
        if record and record.get("sha256"):
            result.uns["source_format"]["source_sha256"] = record["sha256"]
        return result


ADAPTER = H5adPassthroughAdapter()
