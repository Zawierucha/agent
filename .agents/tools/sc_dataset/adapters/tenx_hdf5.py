"""Read Cell Ranger 10x HDF5 matrices using explicit feature-by-cell axes."""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import anndata as ad
import h5py
import numpy as np
import pandas as pd
from scipy import sparse

from .base import AdapterContext, LoadCandidate

GSM_RE = re.compile(r"GSM\d+", re.IGNORECASE)
GROUP_PRIORITY = ("matrix", "counts", "filtered_matrix")


def _decode(value: Any) -> str:
    return value.decode("utf-8") if isinstance(value, bytes) else str(value)


def _mapped_gsm(context: AdapterContext, path: Path) -> str | None:
    relative = str(path.relative_to(context.supplementary_dir))
    match = GSM_RE.search(relative)
    if match and match.group(0).upper() in context.include_gsms:
        return match.group(0).upper()
    for listing in (context.manifest.get("files", []), context.format_report.get("files", [])):
        for item in listing:
            listed = item.get("relative_path") or item.get("filename") or item.get("name")
            gsm = item.get("gsm_id") or item.get("sample_id") or item.get("gsm")
            explicit = GSM_RE.fullmatch(str(gsm or ""))
            if (listed and (str(listed) == relative or Path(str(listed)).name == path.name)
                    and explicit and explicit.group(0).upper() in context.include_gsms):
                return explicit.group(0).upper()
    return None


def _typed_stem(path: Path) -> str:
    stem = re.sub(r"^GSE\d+_", "", path.stem, flags=re.IGNORECASE)
    return re.sub(r"_(?:filtered_|raw_)?feature_bc_matrix$", "", stem, flags=re.IGNORECASE)


def _typed_role(descriptor: str) -> str | None:
    gene_expression = re.search(r"(?i)\b(mrna|messenger rna|gex|transcriptome)\b", descriptor)
    antibody = re.search(r"(?i)\b(adt|hto|surface protein|antibody|cite)\b", descriptor)
    if bool(gene_expression) == bool(antibody):
        return None
    return "gene_expression" if gene_expression else "antibody"


def _typed_samples(context: AdapterContext, stem: str) -> dict[str, str] | None:
    roles: dict[str, list[str]] = {"gene_expression": [], "antibody": []}
    for gsm in context.include_gsms:
        title = context.sample_metadata.get(gsm, {}).get("title")
        if not isinstance(title, str):
            continue
        prefix = re.match(r"^(.+?),\s*(.*)$", title)
        if not prefix or prefix.group(1).casefold() != stem.casefold():
            continue
        role = _typed_role(prefix.group(2))
        if role is None:
            # A neither-role GSM of the same stem (e.g. a library with its own
            # non-expression files) simply takes no typed candidate; it does
            # not void the roles that ARE documented by the vocabulary.
            continue
        roles[role].append(gsm)
    filled = {role: samples for role, samples in roles.items() if samples}
    if not filled or any(len(samples) != 1 for samples in filled.values()):
        return None
    return {role: samples[0] for role, samples in filled.items()}


def _typed_feature_types(group: h5py.Group) -> list[str] | None:
    paths = _feature_paths(group)
    if paths is None or paths[2] is None:
        return None
    try:
        values = [_decode(value) for value in paths[2][...]]
    except (OSError, TypeError, ValueError):
        return None
    allowed = {"Gene Expression", "Antibody Capture"}
    return values if values and set(values).issubset(allowed) and len(values) == len(paths[0]) else None


def _feature_paths(group: h5py.Group):
    if "features" in group and isinstance(group["features"], h5py.Group):
        features = group["features"]
        ids, names, types = features.get("id"), features.get("name"), features.get("feature_type")
    else:
        ids, names, types = group.get("gene_ids"), group.get("gene_names"), None
    if not isinstance(ids, h5py.Dataset) or (names is not None and not isinstance(names, h5py.Dataset)):
        return None
    if types is not None and not isinstance(types, h5py.Dataset):
        return None
    return ids, names, types


def _complete_group(group: h5py.Group) -> bool:
    required = ("data", "indices", "indptr", "shape", "barcodes")
    if not all(name in group and isinstance(group[name], h5py.Dataset) for name in required):
        return False
    try:
        shape = tuple(int(value) for value in group["shape"][...])
        barcodes = group["barcodes"][...]
        features = _feature_paths(group)
        return (len(shape) == 2 and features is not None and len(barcodes) == shape[1]
                and len(features[0]) == shape[0] and barcodes.dtype.kind in {"S", "U", "O"})
    except (OSError, TypeError, ValueError, IndexError):
        return False


class TenxHdf5Adapter:
    name = "tenx_hdf5"

    @staticmethod
    def _first_complete_group(handle: h5py.File) -> str | None:
        complete = [name for name in GROUP_PRIORITY if name in handle and isinstance(handle[name], h5py.Group) and _complete_group(handle[name])]
        if complete:
            return complete[0]
        if "raw" in handle and isinstance(handle["raw"], h5py.Group) and _complete_group(handle["raw"]):
            return "raw"
        return None

    def discover(self, context: AdapterContext) -> list[LoadCandidate]:
        result = []
        typed_by_stem: dict[str, list[Path]] = {}
        for path in sorted(context.supplementary_dir.rglob("*")):
            if not path.is_file() or path.suffix.lower() not in {".h5", ".hdf5"}:
                continue
            gsm = _mapped_gsm(context, path)
            if gsm is None:
                typed_by_stem.setdefault(_typed_stem(path), []).append(path)
                continue
            try:
                with h5py.File(path, "r") as handle:
                    group_name = self._first_complete_group(handle)
                    if group_name is None:
                        continue
            except (OSError, ValueError):
                continue
            result.append(LoadCandidate(gsm, path, str(path.relative_to(context.supplementary_dir)), "10x_hdf5", {"group": group_name}))
        for stem, paths in sorted(typed_by_stem.items()):
            roles = _typed_samples(context, stem)
            if roles is None:
                continue
            ordered = sorted(paths, key=lambda item: (0 if "filtered" in item.name.casefold() else 1, str(item)))
            chosen: tuple[Path, str] | None = None
            for path in ordered:
                try:
                    with h5py.File(path, "r") as handle:
                        group_name = self._first_complete_group(handle)
                        if group_name is None or _typed_feature_types(handle[group_name]) is None:
                            continue
                        chosen = (path, group_name)
                        break
                except (OSError, ValueError):
                    continue
            if chosen is None:
                continue
            path, group_name = chosen
            relative_path = str(path.relative_to(context.supplementary_dir))
            shared_cell_gsm = roles.get("gene_expression") or next(iter(roles.values()))
            for role, typed_gsm in roles.items():
                partition = "Gene Expression" if role == "gene_expression" else "Antibody Capture"
                result.append(LoadCandidate(
                    typed_gsm, path, relative_path, "typed_10x_hdf5_partition",
                    {"group": group_name, "role": role, "partition": partition,
                     "cell_id_gsm": shared_cell_gsm},
                ))
        return result

    @staticmethod
    def _frame(length: int, values: dict[str, list[Any]], specs: dict[str, Any]) -> pd.DataFrame:
        frame = pd.DataFrame(index=range(length))
        for column, spec in specs.items():
            if column != "index":
                frame[column] = pd.Series(values.get(column, [pd.NA] * length), dtype=spec["dtype"])
        return frame

    def load(self, context: AdapterContext, candidate: LoadCandidate) -> ad.AnnData:
        group_name = candidate.components["group"]
        with h5py.File(candidate.source_path, "r") as handle:
            group = handle[group_name]
            shape = tuple(int(value) for value in group["shape"][...])
            feature_by_cell = sparse.csc_matrix((group["data"][...], group["indices"][...], group["indptr"][...]), shape=shape)
            barcodes = [_decode(value) for value in group["barcodes"][...]]
            paths = _feature_paths(group)
            if paths is None:
                raise ValueError("10x HDF5 matrix has no supported feature identifiers")
            ids_dataset, names_dataset, types_dataset = paths
            feature_ids = [_decode(value) for value in ids_dataset[...]]
            feature_names = [_decode(value) or None for value in names_dataset[...]] if names_dataset is not None else [None] * len(feature_ids)
            feature_types = [_decode(value) or None for value in types_dataset[...]] if types_dataset is not None else [None] * len(feature_ids)
        if feature_by_cell.shape != (len(feature_ids), len(barcodes)):
            raise ValueError("10x HDF5 shape does not match its feature and barcode dimensions")
        if len(set(feature_ids)) != len(feature_ids) or any(not value for value in feature_ids):
            raise ValueError("Feature IDs are empty or duplicated; refusing to alter source identifiers")
        if len(set(barcodes)) != len(barcodes) or any(not value for value in barcodes):
            raise ValueError("Barcodes are empty or duplicated")
        if not np.isfinite(feature_by_cell.data).all() or (feature_by_cell.data < 0).any():
            raise ValueError("10x HDF5 matrix contains negative or non-finite values")
        x = feature_by_cell.transpose().tocsr().astype(np.float32)
        partition = candidate.components.get("partition")
        if partition is not None:
            keep_features = np.asarray(feature_types, dtype=object) == partition
            x = x[:, keep_features].tocsr()
            feature_ids = [value for value, keep in zip(feature_ids, keep_features) if keep]
            feature_names = [value for value, keep in zip(feature_names, keep_features) if keep]
            feature_types = [value for value, keep in zip(feature_types, keep_features) if keep]
        integer_counts = bool(np.equal(feature_by_cell.data, np.floor(feature_by_cell.data)).all())
        sample = context.sample_metadata.get(candidate.gsm_id, {})
        contract = context.canonical_schema["anndata_contract"]
        n = len(barcodes)
        obs_values = {
            "sample_id": [candidate.gsm_id] * n, "source_barcode": barcodes,
            "donor_id": [sample.get("patient_id") or pd.NA] * n,
            "organism": [sample.get("organism") or pd.NA] * n,
            "tissue": [sample.get("tissue") or sample.get("tissue_source") or pd.NA] * n,
            "cell_type": [pd.NA] * n,
            "disease": [sample.get("disease") or sample.get("disease_status") or pd.NA] * n,
            "condition": [sample.get("disease_status") or pd.NA] * n, "assay": [pd.NA] * n,
            "modality": [pd.NA] * n,
            "timepoint": [sample.get("timepoint") or sample.get("timepoint_value") or pd.NA] * n,
            "source_accession": [context.gse_id] * n, "n_counts": [pd.NA] * n,
            "n_features": [pd.NA] * n, "percent_mito": [pd.NA] * n,
        }
        obs = self._frame(n, obs_values, contract["obs"])
        cell_id_gsm = candidate.components.get("cell_id_gsm", candidate.gsm_id)
        obs.index = pd.Index([f"{cell_id_gsm}:{barcode}" for barcode in barcodes], name="cell_id")
        var = self._frame(len(feature_ids), {"feature_name": feature_names, "feature_type": feature_types,
                            "genome_build": [pd.NA] * len(feature_ids)}, contract["var"])
        var.index = pd.Index(feature_ids, name="feature_id")
        result = ad.AnnData(X=x, obs=obs, var=var)
        if integer_counts:
            result.layers["counts"] = x.copy()
            result.uns["counts_confirmed"] = True
        source_format = {"format": "10x HDF5", "file": candidate.source_path.name, "internal_group": group_name}
        harmonization_notes = "Loaded without normalization; feature-by-cell orientation was transposed to the canonical cells-by-features contract."
        if partition is not None:
            source_format["feature_partition"] = partition
            harmonization_notes += (
                f" Applied typed partition {partition}; cells are shared across modality GSMs of the same library."
            )
        result.uns.update({
            "schema_version": context.canonical_schema["schema_version"],
            "schema_id": context.canonical_schema["schema_id"], "schema_sha256": context.schema_sha256,
            "source_gse": context.gse_id,
            "source_format": source_format,
            "matrix_semantics": "raw counts" if integer_counts else "unknown",
            "feature_id_namespace": "Ensembl/10x",
            "harmonization_notes": harmonization_notes,
        })
        record = next((item for item in context.manifest.get("files", []) if item.get("filename") == candidate.source_path.name), None)
        if record and record.get("sha256"):
            result.uns["source_format"]["source_sha256"] = record["sha256"]
        return result


ADAPTER = TenxHdf5Adapter()
