#!/usr/bin/env python3
"""Annotate canonical GEO AnnData with a locally mounted CellTypist model."""
from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import sys
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import anndata as ad
import h5py
import numpy as np
import pandas as pd
from scipy import sparse

_TOOL_IMPORT_ROOT = Path(__file__).resolve().parents[2]
if str(_TOOL_IMPORT_ROOT) not in sys.path:
    sys.path.insert(0, str(_TOOL_IMPORT_ROOT))
from tools.sc_dataset.geo_anndata_audit import verify_h5ad

VERSION = "0.1.0"
DEFAULT_SCHEMA = Path("data/anndata_schema.json")
MIN_PROP = 0.0  # CellTypist majority-voting minimum cluster label proportion.
LOGGER = logging.getLogger("geo_anndata_annotate")
ANNOTATION_COLUMNS = (
    "cell_type_confidence", "cell_type_model", "cell_type_method", "cell_type_status"
)


class JsonArgumentParser(argparse.ArgumentParser):
    """Keep usage errors in the CLI's JSON-on-stdout contract."""

    def error(self, message: str) -> None:
        payload = {
            "status": "error", "version": VERSION,
            "error": {"code": "E_USAGE", "message": message}, "exit_code": 2,
        }
        print(json.dumps(payload, ensure_ascii=False))
        raise SystemExit(2)


def build_parser() -> argparse.ArgumentParser:
    """Construct the standalone annotation CLI parser."""
    parser = JsonArgumentParser(description="Annotate a canonical GEO AnnData H5AD file.")
    parser.add_argument("--input", type=Path)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--model")
    parser.add_argument(
        "--model-folder", type=Path,
        help="Local model directory; takes precedence over CELLTYPIST_FOLDER-derived defaults.",
    )
    parser.add_argument("--confidence-threshold", type=float, default=0.5)
    parser.add_argument("--majority-voting", action="store_true")
    parser.add_argument("--over-clustering-column")
    parser.add_argument("--min-gene-overlap", type=int, default=100)
    parser.add_argument("--force", "--overwrite", dest="force", action="store_true")
    parser.add_argument("--list-models", action="store_true", help="List local model files without downloading")
    parser.add_argument("--mask-low-confidence", action="store_true")
    parser.add_argument("--schema", type=Path, default=DEFAULT_SCHEMA)
    parser.add_argument("--report", type=Path)
    parser.add_argument("--pretty", action="store_true")
    parser.add_argument("--verbose", action="store_true")
    return parser


def _error(code: str, message: str, *, details: dict[str, Any] | None = None) -> dict[str, Any]:
    result: dict[str, Any] = {
        "status": "error", "version": VERSION,
        "error": {"code": code, "message": message}, "exit_code": 1,
    }
    if details is not None:
        result["error"]["details"] = details
    return result


def _read_schema(path: Path) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    try:
        schema = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return None, _error("E_SCHEMA_INVALID", f"Cannot load schema {path}: {exc}")
    if not isinstance(schema, dict) or schema.get("status") != "canonical":
        return None, _error("E_SCHEMA_INVALID", f"Schema {path} must have status='canonical'")
    if schema.get("schema_version") != "1.1":
        return None, _error("E_SCHEMA_INVALID", f"Schema {path} must be contract version 1.1")
    if not schema.get("schema_version") or not isinstance(schema.get("anndata_contract"), dict):
        return None, _error("E_SCHEMA_INVALID", f"Schema {path} is missing schema_version or anndata_contract")
    return schema, None


def _validate_adata(adata: ad.AnnData, schema: dict[str, Any]) -> list[str]:
    """Self-contained v1.1 contract validation; deliberately avoids loader imports."""
    issues: list[str] = []
    contract = schema["anndata_contract"]
    matrix = adata.X
    if not (sparse.isspmatrix_csr(matrix) or sparse.isspmatrix_csc(matrix)):
        issues.append("X must be CSR or CSC sparse")
    if getattr(matrix, "dtype", None) != np.dtype("float32"):
        issues.append(f"X must be float32; received {getattr(matrix, 'dtype', None)}")
    if getattr(matrix, "shape", None) != (adata.n_obs, adata.n_vars):
        issues.append("X dimensions do not agree with obs and var")

    obs_specs = contract.get("obs", {})
    expected_obs = [name for name in obs_specs if name != "index"]
    if list(adata.obs.columns) != expected_obs:
        issues.append(f"obs columns must exactly match canonical order: {expected_obs}")
    obs_index_name = obs_specs.get("index", {}).get("name")
    if adata.obs.index.name != obs_index_name or not adata.obs.index.is_unique:
        issues.append(f"obs index must be unique and named {obs_index_name}")
    if not all(isinstance(value, str) for value in adata.obs.index):
        issues.append("obs cell_id index values must be strings")

    var_specs = contract.get("var", {})
    expected_var = [name for name in var_specs if name != "index"]
    if list(adata.var.columns) != expected_var:
        issues.append(f"var columns must exactly match canonical order: {expected_var}")
    var_index_name = var_specs.get("index", {}).get("name")
    if adata.var.index.name != var_index_name or not adata.var.index.is_unique:
        issues.append(f"var index must be unique and named {var_index_name}")
    if not all(isinstance(value, str) for value in adata.var.index):
        issues.append("var feature_id index values must be strings")

    dtype_names = {"string": "string", "Int64": "Int64", "Int32": "Int32", "Float32": "Float32"}
    for name, spec in obs_specs.items():
        if name == "index" or name not in adata.obs:
            continue
        expected = dtype_names.get(spec.get("dtype"), spec.get("dtype"))
        actual = str(adata.obs[name].dtype)
        accepted = {expected, "float32"} if expected == "Float32" else {expected}
        if actual not in accepted:
            issues.append(f"obs.{name} dtype must be {expected}; got {actual}")
    for name, spec in var_specs.items():
        if name == "index" or name not in adata.var:
            continue
        expected = dtype_names.get(spec.get("dtype"), spec.get("dtype"))
        actual = str(adata.var[name].dtype)
        if actual != expected:
            issues.append(f"var.{name} dtype must be {expected}; got {actual}")

    for key in contract.get("uns", {}):
        if key not in adata.uns:
            issues.append(f"uns.{key} is required by the canonical contract")
    if adata.uns.get("schema_version") != schema.get("schema_version"):
        issues.append("uns.schema_version does not match canonical schema version")
    if adata.uns.get("matrix_semantics") not in {"raw counts", "normalized", "unknown"}:
        issues.append("uns.matrix_semantics must be raw counts, normalized, or unknown")
    if "counts" in adata.layers:
        counts = adata.layers["counts"]
        if not (sparse.isspmatrix_csr(counts) or sparse.isspmatrix_csc(counts)):
            issues.append("layers['counts'] must be CSR or CSC sparse")
        if counts.shape != matrix.shape:
            issues.append("layers['counts'] must have the same shape and order as X")
        if not adata.uns.get("counts_confirmed", False):
            issues.append("layers['counts'] requires truthy uns['counts_confirmed']")
    return issues


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _output_is_current(output_path: Path, input_hash: str) -> bool:
    """Idempotency probe: reads only the provenance block via h5py, never the full object."""
    try:
        with h5py.File(output_path, "r") as handle:
            block = handle.get("uns/cell_annotation")
            if not isinstance(block, h5py.Group) or "input_sha256" not in block:
                return False
            raw = block["input_sha256"][()]
            stored = raw.decode("utf-8") if isinstance(raw, bytes) else str(raw)
            obs_keys = set(handle["obs"].keys()) if "obs" in handle else set()
        return stored == input_hash and set(ANNOTATION_COLUMNS).issubset(obs_keys)
    except (OSError, KeyError, ValueError):
        return False


def _array_sha256(values: np.ndarray) -> str:
    return hashlib.sha256(np.ascontiguousarray(values).view(np.uint8)).hexdigest()


def _default_model_folder() -> Path:
    root = os.environ.get("CELLTYPIST_FOLDER")
    base = Path(root).expanduser() if root else Path.home() / ".celltypist"
    return (base / "data" / "models").resolve()


def resolve_model(value: str, model_folder: Path | None) -> tuple[Path | None, list[Path]]:
    """Resolve only existing local files; never invoke CellTypist's downloader."""
    requested = Path(value).expanduser()
    if requested.is_file():
        return requested.resolve(), [requested.resolve()]
    if "/" in value or "\\" in value:
        return None, [requested.resolve()]
    folder = (model_folder.expanduser() if model_folder is not None else _default_model_folder()).resolve()
    names = [value]
    if not value.endswith(".pkl"):
        names.extend((f"{value}.pkl", f"{value}.model.pkl"))
    searched = [folder / name for name in names]
    for candidate in searched:
        if candidate.is_file():
            return candidate.resolve(), searched
    return None, searched


def _symbols(adata: ad.AnnData) -> tuple[list[str], list[str]]:
    feature_names = adata.var["feature_name"]
    mapped = [str(name) if pd.notna(name) and str(name) else str(index)
              for name, index in zip(feature_names, adata.var_names, strict=True)]
    return mapped, [str(value) for value in adata.var_names]


def _make_expression(matrix: Any) -> Any:
    """Create new CP10k + log1p expression arrays from evidenced raw counts."""
    if sparse.issparse(matrix):
        source = matrix.tocsr(copy=True).astype(np.float64, copy=True)
        row_sums = np.asarray(source.sum(axis=1)).reshape(-1)
        factors = np.divide(10000.0, row_sums, out=np.zeros_like(row_sums), where=row_sums != 0)
        prepared = source.multiply(factors[:, None]).tocsr()
        prepared.data = np.log1p(prepared.data)
        return prepared.astype(np.float32)
    source = np.array(matrix, dtype=np.float64, copy=True)
    row_sums = source.sum(axis=1)
    factors = np.divide(10000.0, row_sums, out=np.zeros_like(row_sums), where=row_sums != 0)
    return np.log1p(source * factors[:, None]).astype(np.float32)


def _prediction_values(result: Any, cell_ids: list[str], majority: bool) -> tuple[list[Any], np.ndarray]:
    predicted = result.predicted_labels
    probabilities = result.probability_matrix
    if not isinstance(predicted, pd.DataFrame) or not isinstance(probabilities, pd.DataFrame):
        raise TypeError("CellTypist result labels and probabilities must be DataFrames")
    label_column = "majority_voting" if majority and "majority_voting" in predicted.columns else "predicted_labels"
    if label_column not in predicted.columns:
        raise ValueError("CellTypist result has no predicted_labels column")
    predicted = predicted.reindex(cell_ids)
    probabilities = probabilities.reindex(cell_ids)
    labels = predicted[label_column].tolist()
    prob_values = probabilities.to_numpy(dtype=np.float64, na_value=np.nan)
    confidence = np.full(len(cell_ids), np.nan, dtype=np.float32)
    for row, label in enumerate(labels):
        row_probs = prob_values[row]
        if isinstance(label, str) and label in probabilities.columns:
            value = probabilities.iloc[row][label]
        elif np.isfinite(row_probs).any():
            value = float(np.nanmax(row_probs))
        else:
            value = np.nan
        try:
            confidence[row] = float(value) if pd.notna(value) else np.nan
        except (TypeError, ValueError):
            confidence[row] = np.nan
    labels = [pd.NA if pd.isna(label) else str(label) for label in labels]
    return labels, confidence


def _structural_issues(
    path: Path,
    schema: dict[str, Any],
    original: ad.AnnData,
    original_obs_dtypes: dict[str, str],
    original_x_digest: str,
    original_obs_first_last: tuple[Any, Any],
    original_var_first_last: tuple[Any, Any],
) -> list[str]:
    issues: list[str] = []
    try:
        reopened = ad.read_h5ad(path)
    except Exception as exc:  # noqa: BLE001 - malformed output is reported as issues
        return [f"temporary H5AD cannot be reopened: {type(exc).__name__}: {exc}"]
    matrix = reopened.X
    if not sparse.issparse(matrix) or matrix.dtype != np.dtype("float32"):
        issues.append("output X must remain sparse float32")
    if matrix.shape != (original.n_obs, original.n_vars):
        issues.append("output X shape changed")
    contract = schema["anndata_contract"]
    base_obs = [name for name in contract["obs"] if name != "index"]
    expected_obs = base_obs + list(ANNOTATION_COLUMNS)
    if list(reopened.obs.columns) != expected_obs:
        issues.append("output obs columns must be the base ordered columns plus exactly four annotation-extension columns")
    expected_var = [name for name in contract["var"] if name != "index"]
    if list(reopened.var.columns) != expected_var:
        issues.append("output var columns changed")
    for name in expected_var:
        if str(reopened.var[name].dtype) != str(original.var[name].dtype):
            issues.append(f"output var dtype changed for {name}: {original.var[name].dtype} -> {reopened.var[name].dtype}")
    if list(reopened.var_names) != list(original.var_names):
        issues.append("output var index values or order changed")
    if not reopened.obs.index.equals(original.obs.index):
        issues.append("output obs index name or values changed")
    for name in original.obs.columns:
        if name in reopened.obs and not reopened.obs[name].equals(original.obs[name]) and name != "cell_type":
            issues.append(f"output base obs values changed for {name}")
    if list(reopened.obs_names) != list(original.obs_names):
        issues.append("output obs row order changed")
    if (reopened.obs_names[0], reopened.obs_names[-1]) != original_obs_first_last:
        issues.append("output first/last obs index values changed")
    if reopened.obs_names.name != original.obs_names.name:
        issues.append("output obs index name changed")
    if (reopened.var_names[0], reopened.var_names[-1]) != original_var_first_last:
        issues.append("output first/last var index values changed")
    for name, dtype in original_obs_dtypes.items():
        if (name in reopened.obs and str(reopened.obs[name].dtype) != dtype
                and not (dtype == "Float32" and str(reopened.obs[name].dtype) == "float32")):
            # anndata 0.13 currently stores nullable Float32 as float32 in H5AD.
            issues.append(f"output base obs dtype changed for {name}: {dtype} -> {reopened.obs[name].dtype}")
    expected_extension_dtypes = {
        "cell_type": {"string"},
        "cell_type_confidence": {"Float32", "float32"},
        "cell_type_model": {"string"},
        "cell_type_method": {"string"},
        "cell_type_status": {"string"},
    }
    for name, accepted in expected_extension_dtypes.items():
        if name not in reopened.obs or str(reopened.obs[name].dtype) not in accepted:
            actual = str(reopened.obs[name].dtype) if name in reopened.obs else "missing"
            issues.append(f"output obs.{name} dtype must be one of {sorted(accepted)}; got {actual}")
    if "cell_annotation" not in reopened.uns:
        issues.append("output uns.cell_annotation is missing")
    for key in contract["uns"]:
        if key not in reopened.uns:
            issues.append(f"output uns.{key} is missing")
    x_values = matrix.data if sparse.issparse(matrix) else np.asarray(matrix)
    if _array_sha256(x_values) != original_x_digest:
        issues.append("output X data-array sha256 changed")
    return issues


def run(args: argparse.Namespace) -> dict[str, Any]:
    """Run validation, local CellTypist inference and atomic output verification."""
    for flag, value in (("--input", args.input), ("--output", args.output), ("--model", args.model)):
        if value is None:
            return _error("E_USAGE", f"{flag} is required unless --list-models is used") | {"exit_code": 2}
    input_path = args.input.expanduser().resolve()
    output_path = args.output.expanduser().resolve()
    if not 0 <= args.confidence_threshold <= 1:
        return _error("E_USAGE", "--confidence-threshold must be between 0 and 1")
    if args.min_gene_overlap < 0:
        return _error("E_USAGE", "--min-gene-overlap must be non-negative")
    if not input_path.is_file():
        return _error("E_INPUT_MISSING", f"Input file does not exist: {input_path}")
    if not input_path.name.endswith(".h5ad"):
        return _error("E_INPUT_INVALID", f"Input file must end with .h5ad: {input_path}")
    if not args.output.name.endswith(".h5ad"):
        return _error("E_OUTPUT_INVALID", f"Output file must end with .h5ad: {output_path}")
    if input_path == output_path:
        return _error("E_OUTPUT_INVALID", "--output must be different from --input")
    try:
        input_hash = _sha256_file(input_path)
    except OSError as exc:
        return _error("E_INPUT_INVALID", f"Cannot hash original input {input_path}: {exc}")
    if output_path.exists() and not args.force:
        if _output_is_current(output_path, input_hash):
            return {
                "status": "already_annotated", "version": VERSION,
                "input": str(input_path), "output": str(output_path),
                "input_sha256": input_hash, "exit_code": 0,
            }
        return _error("E_OUTPUT_EXISTS", f"Output already exists; use --force to replace it: {output_path}")

    schema, schema_error = _read_schema(args.schema.expanduser())
    if schema_error:
        return schema_error
    assert schema is not None
    try:
        adata = ad.read_h5ad(input_path)
    except Exception as exc:  # noqa: BLE001 - h5ad backend exceptions vary
        return _error("E_INPUT_INVALID", f"Cannot read input H5AD {input_path}: {type(exc).__name__}: {exc}")
    try:
        schema_hash = hashlib.sha256(args.schema.expanduser().read_bytes()).hexdigest()
        audit_checks, _, _ = verify_h5ad(
            input_path, schema, schema_hash, str(adata.uns.get("source_gse", "")), None, None
        )
        issues = [
            f"{item.get('check')}: {item.get('detail')}"
            for item in audit_checks if item.get("ok") is not True
        ]
    except Exception as exc:  # noqa: BLE001 - malformed H5AD/schema checks remain structured
        issues = [f"Input audit failed: {type(exc).__name__}: {exc}"]
    issues.extend(_validate_adata(adata, schema))
    if issues:
        return _error("E_INPUT_INVALID", "Input failed canonical AnnData contract validation",
                      details={"issues": issues})
    if adata.obs["cell_type"].notna().any():
        return _error("E_CELL_TYPE_FILLED", "Input obs.cell_type must be all null before annotation")
    if adata.uns["matrix_semantics"] != "raw counts":
        return _error("E_MATRIX_SEMANTICS",
                      "raw-count evidence is required; matrix_semantics must be 'raw counts', never inferred")
    source = adata.layers.get("counts", adata.X)
    source_data = source.data if sparse.issparse(source) else np.asarray(source)
    if not np.isfinite(source_data).all() or (source_data < 0).any():
        return _error("E_MATRIX_INVALID", "Raw counts must be finite and non-negative")

    model_folder = args.model_folder.expanduser().resolve() if args.model_folder else _default_model_folder()
    resolved_model, searched_paths = resolve_model(args.model, args.model_folder)
    if resolved_model is None:
        searched = ", ".join(str(path) for path in searched_paths)
        return _error("E_MODEL_MISSING", f"Model {args.model!r} was not found. Searched: {searched}")
    if not resolved_model.is_file():
        return _error("E_MODEL_MISSING", f"Model file does not exist: {resolved_model}")

    try:
        import celltypist
    except ImportError as exc:
        return _error(
            "E_CELLYPIST_MISSING",
            f"CellTypist is required: run `uv sync --group annotation` or `pip install 'celltypist>=1.7.1,<2'`; model downloads are NOT performed by this tool. {exc}",
        )
    try:
        model = celltypist.models.Model.load(str(resolved_model))
    except Exception as exc:  # noqa: BLE001
        return _error("E_MODEL_INVALID", f"Cannot load local model {resolved_model}: {type(exc).__name__}: {exc}")

    symbols, identifiers = _symbols(adata)
    model_features = {str(value) for value in model.features}
    symbol_overlap = len(model_features.intersection(symbols))
    id_overlap = len(model_features.intersection(identifiers))
    gene_overlap = max(symbol_overlap, id_overlap)
    if symbol_overlap >= id_overlap:
        chosen = symbols
    else:
        chosen = identifiers
    gene_space = "symbols" if symbol_overlap >= id_overlap else "feature_ids"
    if gene_overlap < args.min_gene_overlap:
        sample = list(dict.fromkeys(symbols))[:5]
        return _error(
            "E_GENE_OVERLAP",
            f"Model overlap {gene_overlap} is below --min-gene-overlap {args.min_gene_overlap}",
            details={"n_model_features": len(model_features), "overlap": int(gene_overlap),
                     "gene_space": gene_space, "n_features": int(adata.n_vars),
                     "top_5_sample_symbols": sample},
        )

    if args.majority_voting and args.over_clustering_column:
        if args.over_clustering_column not in adata.obs.columns:
            return _error("E_OVER_CLUSTERING_COLUMN",
                          f"Over-clustering column does not exist in obs: {args.over_clustering_column}")
        over_clustering = adata.obs[args.over_clustering_column].copy()
    else:
        over_clustering = None

    original_x_values = adata.X.data if sparse.issparse(adata.X) else np.asarray(adata.X)
    original_x_digest = _array_sha256(original_x_values)
    original_obs_dtypes = {name: str(adata.obs[name].dtype) for name in adata.obs.columns}
    original_obs_first_last = (adata.obs_names[0], adata.obs_names[-1])
    original_var_first_last = (adata.var_names[0], adata.var_names[-1])
    try:
        temporary = ad.AnnData(
            X=_make_expression(source),
            obs=pd.DataFrame(index=pd.Index([str(value) for value in adata.obs_names], name=adata.obs_names.name)),
            var=pd.DataFrame(index=pd.Index(chosen, name=adata.var_names.name)),
        )
        temporary.var_names_make_unique()
        result = celltypist.annotate(
            temporary, model=model, majority_voting=args.majority_voting,
            over_clustering=over_clustering, min_prop=MIN_PROP, mode="best match",
        )
        labels, confidence = _prediction_values(result, [str(value) for value in adata.obs_names],
                                                args.majority_voting)
    except Exception as exc:  # noqa: BLE001 - all inference errors are structured
        return _error("E_ANNOTATION_FAILED", f"CellTypist annotation failed: {type(exc).__name__}: {exc}")

    method = "celltypist_majority_voting" if args.majority_voting and "majority_voting" in result.predicted_labels else "celltypist_best_match"
    model_name = resolved_model.name.removesuffix(".pkl")
    labels_series = pd.Series(pd.array(labels, dtype="string"), index=adata.obs_names)
    # AnnData 0.13 cannot serialize pandas nullable Float32Array; native float32
    # is the H5AD-supported storage equivalent and is accepted by the contract.
    confidence_series = pd.Series(np.asarray(confidence, dtype=np.float32), index=adata.obs_names)
    statuses: list[str] = []
    n_annotated = 0
    n_low_confidence = 0
    for label, value in zip(labels, confidence, strict=True):
        if pd.isna(label) or not np.isfinite(value):
            statuses.append("annotation_missing")
        else:
            n_annotated += 1
            if value >= args.confidence_threshold:
                statuses.append("annotated")
            else:
                statuses.append("low_confidence")
                n_low_confidence += 1
    output = adata.copy()
    output.obs["cell_type_confidence"] = confidence_series
    output.obs["cell_type_model"] = pd.array([model_name] * output.n_obs, dtype="string")
    output.obs["cell_type_method"] = pd.array([method] * output.n_obs, dtype="string")
    output.obs["cell_type_status"] = pd.array(statuses, dtype="string")
    cell_annotation = {
        "tool": "geo_anndata_annotate.py",
        "tool_version": VERSION,
        "model_file": str(resolved_model),
        "model_name": model_name,
        "celltypist_version": getattr(celltypist, "__version__", "unknown"),
        "mode": "best match",
        "majority_voting": bool(args.majority_voting),
        "over_clustering_column": args.over_clustering_column,
        "confidence_threshold": float(args.confidence_threshold),
        "min_gene_overlap": int(args.min_gene_overlap),
        "method": method,
        "input_file": str(input_path),
        "input_sha256": input_hash,
        "annotated_at_utc": datetime.now(UTC).isoformat(),
        "n_cells": int(adata.n_obs),
        "n_annotated": int(n_annotated),
        "n_low_confidence": int(n_low_confidence),
        "gene_overlap": int(gene_overlap),
        "gene_space": gene_space,
        "contract": "hermes.geo.anndata 1.1 + annotation-extension",
    }
    output.uns["cell_annotation"] = cell_annotation
    counts = dict(sorted(Counter(str(label) for label in labels if not pd.isna(label)).items()))
    if args.mask_low_confidence:
        for idx, status in enumerate(statuses):
            if status == "low_confidence":
                labels[idx] = pd.NA
        labels_series = pd.Series(pd.array(labels, dtype="string"), index=adata.obs_names)
    output.obs["cell_type"] = labels_series
    payload = {
        "status": "success", "version": VERSION, "input": str(input_path), "output": str(output_path),
        "model": model_name, "model_path": str(resolved_model), "model_folder_used": str(model_folder),
        "n_cells": int(adata.n_obs), "n_annotated": int(n_annotated),
        "n_low_confidence": int(n_low_confidence), "confidence_threshold": float(args.confidence_threshold),
        "low_confidence_cells": [str(adata.obs_names[idx]) for idx, status in enumerate(statuses)
                                 if status == "low_confidence"][:20],
        "gene_overlap": int(gene_overlap), "majority_voting": bool(args.majority_voting),
        "labels": counts, "exit_code": 0,
    }

    tmp_path = output_path.with_name(f"{output_path.name}.tmp-{os.getpid()}")
    try:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output.write_h5ad(tmp_path, convert_strings_to_categoricals=False)
        output_issues = _structural_issues(
            tmp_path, schema, adata, original_obs_dtypes, original_x_digest,
            original_obs_first_last, original_var_first_last,
        )
        if output_issues:
            tmp_path.unlink(missing_ok=True)
            return _error("E_OUTPUT_INVALID", "Output failed structural validation",
                          details={"issues": output_issues})
        os.replace(tmp_path, output_path)
    except Exception as exc:  # noqa: BLE001 - atomic output failures are reported without traceback
        tmp_path.unlink(missing_ok=True)
        return _error("E_OUTPUT_INVALID", f"Output write or structural validation failed: {exc}",
                      details={"issues": [str(exc)]})

    return payload


def main(argv: list[str] | None = None) -> int:
    """Parse options and emit exactly one JSON payload to stdout."""
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
        if args.over_clustering_column and not args.majority_voting:
            parser.error("--over-clustering-column requires --majority-voting")
        logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                            stream=sys.stderr, format="%(levelname)s %(message)s")
        if args.list_models:
            folder = args.model_folder.expanduser().resolve() if args.model_folder else _default_model_folder()
            result = {"status": "success", "version": VERSION,
                      "models": sorted(path.name for path in folder.glob("*.pkl") if path.is_file()),
                      "model_folder_used": str(folder), "exit_code": 0}
        else:
            LOGGER.info("Starting annotation: input=%s output=%s model=%s", args.input, args.output, args.model)
            if args.verbose:
                LOGGER.debug("Annotation options: %s", vars(args))
            result = run(args)
        if args.report:
            try:
                report_path = args.report.expanduser()
                report_path.parent.mkdir(parents=True, exist_ok=True)
                report_path.write_text(json.dumps(result, indent=2 if args.pretty else None,
                                                  ensure_ascii=False, default=str) + "\n",
                                       encoding="utf-8")
            except OSError as exc:
                result = _error("E_REPORT_WRITE", f"Cannot write report {args.report}: {exc}")
    except SystemExit as exc:
        return int(exc.code)
    except Exception as exc:
        LOGGER.exception("Unexpected annotation tool failure")
        result = _error("E_INTERNAL", f"Unexpected failure: {type(exc).__name__}: {exc}")
    print(json.dumps(result, indent=2 if args.pretty else None, ensure_ascii=False, default=str))
    return int(result["exit_code"])


if __name__ == "__main__":
    raise SystemExit(main())
