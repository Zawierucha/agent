"""Adapter for standard 10x Matrix Market matrix/barcode/feature triplets."""
from __future__ import annotations

import gzip
import io
import itertools
import re
import tarfile
import zipfile
from collections import defaultdict
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import anndata as ad
import numpy as np
import pandas as pd
from scipy import io as scipy_io
from scipy import sparse

from .base import AdapterContext, LoadCandidate

GSM_RE = re.compile(r"GSM\d+", re.IGNORECASE)
PART_RE = re.compile(
    r"^(?P<prefix>.+?)[._-](?P<kind>matrix\.mtx(?:\.gz)?|barcodes\.tsv(?:\.gz)?|features\.tsv(?:\.gz)?|genes\.tsv(?:\.gz)?)$",
    re.IGNORECASE,
)


class TenxMatrixMarketAdapter:
    name = "tenx_matrix_market"

    @staticmethod
    def _safe_member(name: str) -> bool:
        normalized = name.replace("\\", "/")
        return not (normalized.startswith("/") or re.match(r"^[A-Za-z]:/", normalized)
                    or ".." in Path(normalized).parts)

    @staticmethod
    def _kind(match: re.Match[str]) -> str:
        kind_text = match.group("kind").lower()
        return "matrix" if kind_text.startswith("matrix.") else "barcodes" if kind_text.startswith("barcodes.") else "features"

    @staticmethod
    def _typed_role(descriptor: str) -> str | None:
        gene_expression = re.search(
            r"(?i)\b(mrna|messenger rna|gex|transcriptome)\b", descriptor
        )
        antibody = re.search(
            r"(?i)\b(adt|hto|surface protein|antibody|cite)\b", descriptor
        )
        if bool(gene_expression) == bool(antibody):
            return None
        return "gene_expression" if gene_expression else "antibody"

    @staticmethod
    def _typed_stem(prefix: str) -> str:
        return re.sub(r"^GSE\d+_", "", prefix, flags=re.IGNORECASE)

    @staticmethod
    def _typed_title_matches(stem: str, title: str) -> bool:
        stem_tokens = re.findall(r"[A-Za-z0-9]+", stem)
        identity_title = re.sub(
            r"(?i)\b(?:mrna|messenger\s+rna|gex|transcriptome|adt|hto|"
            r"surface\s+protein|antibody|cite)\b",
            " ",
            title,
        )
        title_tokens = re.findall(r"[A-Za-z0-9]+", identity_title)
        normalized_title = [token.casefold() for token in title_tokens]
        ranges: list[tuple[str, int, int]] = []
        for match in re.finditer(
            r"(?i)\b([a-z]+)(\d+)\s+(?:to|through|[-–])\s*([a-z]+)(\d+)\b",
            identity_title,
        ):
            first_prefix, first_number, last_prefix, last_number = match.groups()
            if first_prefix.casefold() == last_prefix.casefold():
                low, high = sorted((int(first_number), int(last_number)))
                ranges.append((first_prefix.casefold(), low, high))

        for token in stem_tokens:
            folded = token.casefold()
            if not any(character.isdigit() for character in token):
                if folded not in normalized_title:
                    return False
                continue
            if folded in normalized_title:
                continue
            # Permit stems such as P11 to match the documented phrase "passage 11".
            expanded = re.fullmatch(r"([a-z])(\d+)", token, flags=re.IGNORECASE)
            if expanded and any(
                word.startswith(expanded.group(1).casefold())
                and number == expanded.group(2)
                for word, number in itertools.pairwise(normalized_title)
            ):
                continue
            # A declared range is evidence for every member, not an individual
            # sample mapping; matching all members makes the bijection reject it.
            range_token = re.fullmatch(r"([a-z]+)(\d+)", token, flags=re.IGNORECASE)
            if range_token and any(
                prefix == range_token.group(1).casefold()
                and low <= int(range_token.group(2)) <= high
                for prefix, low, high in ranges
            ):
                continue
            return False
        return bool(stem_tokens)

    def _typed_feature_kinds(
        self, candidate: LoadCandidate, required_kinds: set[str]
    ) -> bool:
        allowed = {"Gene Expression", "Antibody Capture"}
        try:
            with self._component_stream(candidate, "features") as stream:
                lines = self._read_lines(stream)
        except (OSError, EOFError, tarfile.TarError, zipfile.BadZipFile, ValueError):
            return False
        found: set[str] = set()
        for line in lines:
            columns = line.split("\t")
            if len(columns) < 3 or not columns[2].strip():
                return False
            kind = columns[2].strip()
            if kind not in allowed:
                return False
            found.add(kind)
        return bool(lines) and required_kinds.issubset(found)

    @staticmethod
    def _bare_kind(name: str) -> str | None:
        return {
            "matrix.mtx": "matrix", "matrix.mtx.gz": "matrix",
            "barcodes.tsv": "barcodes", "barcodes.tsv.gz": "barcodes",
            "features.tsv": "features", "features.tsv.gz": "features",
        }.get(name.casefold())

    @staticmethod
    def _archive_stem(name: str) -> str:
        stem = re.sub(r"(?i)\.(?:tar\.gz|tgz|tar|zip)$", "", name)
        return re.sub(r"(?i)^GSE_\d+_", "", stem)

    def discover(self, context: AdapterContext) -> list[LoadCandidate]:
        if not any(group.get("complete_standard_10x_triplet")
                   for group in context.format_report.get("10x_candidate_groups", [])):
            return []
        groups: dict[tuple[str, str, str], dict[str, str]] = defaultdict(dict)
        origins: dict[tuple[str, str, str], tuple[Path, bool, str]] = {}
        typed_groups: dict[
            tuple[str, str, str], dict[str, list[tuple[str, Path, bool, str]]]
        ] = defaultdict(lambda: defaultdict(list))
        typed_stems: dict[tuple[str, str, str], str] = {}
        bare_archive_keys: set[tuple[str, str, str]] = set()
        bare_components: dict[tuple[str, str, str], dict[str, str]] = defaultdict(dict)
        bare_origins: dict[tuple[str, str, str], tuple[Path, str]] = {}
        bare_loose: dict[tuple[str, str], dict[str, str]] = defaultdict(dict)
        report_groups = context.format_report.get("10x_candidate_groups", [])

        for archive_path in sorted(context.supplementary_dir.rglob("*")):
            if not archive_path.is_file():
                continue
            is_tar = archive_path.name.lower().endswith((".tar", ".tar.gz", ".tgz")) and tarfile.is_tarfile(archive_path)
            is_zip = archive_path.suffix.lower() == ".zip" and zipfile.is_zipfile(archive_path)
            if not is_tar and not is_zip:
                continue
            try:
                if is_tar:
                    with tarfile.open(archive_path, "r:*") as archive:
                        entries = [(member.name, member.isfile()) for member in archive]
                else:
                    with zipfile.ZipFile(archive_path) as archive:
                        entries = [(member.filename, not member.is_dir()) for member in archive.infolist()]
                for member_name, is_file in entries:
                    if not is_file or not self._safe_member(member_name):
                        continue
                    parent, _, base = member_name.replace("\\", "/").rpartition("/")
                    match = PART_RE.match(base)
                    if not match:
                        bare_kind = self._bare_kind(base)
                        if bare_kind is None:
                            continue
                        group_key = (str(archive_path), parent, "bare")
                        bare_archive_keys.add(group_key)
                        bare_components[group_key][bare_kind] = member_name
                        bare_origins[group_key] = (archive_path, parent)
                        continue
                    prefix = match.group("prefix")
                    gsm_match = GSM_RE.search(prefix)
                    if gsm_match:
                        if gsm_match.group(0).upper() not in context.include_gsms:
                            continue
                        key = (str(archive_path), parent, prefix)
                        groups[key][self._kind(match)] = member_name
                        origins[key] = (archive_path, True, str(archive_path.relative_to(context.supplementary_dir)))
                    else:
                        stem = self._typed_stem(prefix)
                        key = (str(archive_path), parent, stem.casefold())
                        typed_groups[key][self._kind(match)].append((member_name, archive_path, True, str(archive_path.relative_to(context.supplementary_dir))))
                        typed_stems[key] = stem
            except (OSError, tarfile.TarError, zipfile.BadZipFile, EOFError):
                continue

        archive_suffixes = (".tar", ".tar.gz", ".tgz", ".zip")
        for key in sorted(bare_archive_keys):
            components = bare_components[key]
            if set(components) != {"matrix", "barcodes", "features"}:
                continue
            archive_path, parent = bare_origins[key]
            prefixed_complete = any(
                candidate_key[0] == str(archive_path) and candidate_key[1] == parent
                and set(candidate_components) == {"matrix", "barcodes", "features"}
                for candidate_key, candidate_components in groups.items()
            ) or any(
                candidate_key[0] == str(archive_path) and candidate_key[1] == parent
                and set(candidate_components) == {"matrix", "barcodes", "features"}
                for candidate_key, candidate_components in typed_groups.items()
            )
            if prefixed_complete:
                continue
            report_bare = any(
                group.get("complete_standard_10x_triplet")
                and group.get("bare_member_names") is True
                and str(group.get("directory_or_archive_prefix", "")).endswith(str(archive_path))
                for group in report_groups
            )
            archive_bare = all(self._bare_kind(name.rsplit("/", 1)[-1]) is not None
                               for name in components.values())
            if not (report_bare or archive_bare):
                continue
            gsm_match = GSM_RE.search(archive_path.name)
            relative = str(archive_path.relative_to(context.supplementary_dir))
            if gsm_match:
                gsm = gsm_match.group(0).upper()
                if gsm in context.include_gsms:
                    candidate_key = (str(archive_path), parent, gsm)
                    groups[candidate_key].update(components)
                    origins[candidate_key] = (archive_path, True, relative)
                continue
            stem = self._archive_stem(archive_path.name)
            candidate_key = (str(archive_path), parent, stem.casefold())
            for kind, member_name in components.items():
                typed_groups[candidate_key][kind].append((member_name, archive_path, True, relative))
            typed_stems[candidate_key] = stem

        for path in sorted(context.supplementary_dir.rglob("*")):
            if not path.is_file() or path.name.lower().endswith(archive_suffixes):
                continue
            match = PART_RE.match(path.name)
            if not match:
                bare_kind = self._bare_kind(path.name)
                if bare_kind:
                    loose_key = (str(path.parent), "bare")
                    bare_loose[loose_key][bare_kind] = str(path)
                continue
            prefix = match.group("prefix")
            gsm_match = GSM_RE.search(prefix)
            relative_parent = str(path.parent.relative_to(context.supplementary_dir))
            if gsm_match:
                if gsm_match.group(0).upper() not in context.include_gsms:
                    continue
                key = ("directory", relative_parent, prefix)
                groups[key][self._kind(match)] = str(path)
                origins[key] = (path, False, str(path.relative_to(context.supplementary_dir)))
            else:
                stem = self._typed_stem(prefix)
                key = ("directory", relative_parent, stem.casefold())
                typed_groups[key][self._kind(match)].append((str(path), path, False, str(path.relative_to(context.supplementary_dir))))
                typed_stems[key] = stem

        for key, components in sorted(bare_loose.items()):
            if set(components) != {"matrix", "barcodes", "features"}:
                continue
            directory = Path(key[0])
            stem = self._typed_stem(Path(components["matrix"]).name)
            typed_key = ("directory", str(directory.relative_to(context.supplementary_dir)), stem.casefold())
            for kind, member_name in components.items():
                typed_groups[typed_key][kind].append((member_name, Path(member_name), False,
                    str(Path(member_name).relative_to(context.supplementary_dir))))
            typed_stems[typed_key] = stem

        candidates = []
        # Keep the original GSM-token mapping path and candidate shape unchanged.
        for key, components in sorted(groups.items()):
            if set(components) != {"matrix", "barcodes", "features"}:
                continue
            gsm_match = GSM_RE.search(key[2])
            if not gsm_match:
                continue
            source_path, is_archive, relative = origins[key]
            candidates.append(LoadCandidate(
                gsm_id=gsm_match.group(0).upper(), source_path=source_path,
                source_relative_path=relative, format_guess="matrix_market_expression_matrix",
                components=components, archive_member_map=is_archive,
            ))

        title_matches: dict[str, list[tuple[tuple[str, str, str], str]]] = defaultdict(list)
        for gsm in context.include_gsms:
            title = context.sample_metadata.get(gsm, {}).get("title")
            if not isinstance(title, str):
                continue
            for key, stem in typed_stems.items():
                if self._typed_title_matches(stem, title):
                    title_matches[gsm].append((key, title))

        for key, by_kind in sorted(typed_groups.items()):
            if any(len(by_kind.get(kind, [])) != 1 for kind in ("matrix", "barcodes", "features")):
                continue
            if set(by_kind) != {"matrix", "barcodes", "features"}:
                continue
            stem = typed_stems[key]
            matched = [
                (gsm, title)
                for gsm, matches in title_matches.items()
                for matched_key, title in matches
                if matched_key == key
            ]
            if not matched or any(len(title_matches[gsm]) != 1 for gsm, _ in matched):
                continue
            roles: dict[str, list[str]] = {"gene_expression": [], "antibody": []}
            for gsm, title in matched:
                title_segments = title.split(",")
                role_descriptor = ",".join(title_segments[1:]) if len(title_segments) > 1 else ""
                role = self._typed_role(role_descriptor)
                if role is not None:
                    roles[role].append(gsm)
            filled = {role: samples for role, samples in roles.items() if samples}
            if not filled or any(len(samples) != 1 for samples in filled.values()):
                continue

            entries = {kind: values[0] for kind, values in by_kind.items()}
            components = {kind: entry[0] for kind, entry in entries.items()}
            matrix_entry = entries["matrix"]
            source_path, is_archive, relative = matrix_entry[1:]
            partitions = {
                role: "Gene Expression" if role == "gene_expression" else "Antibody Capture"
                for role in filled
            }
            probe = LoadCandidate(
                gsm_id=next(iter(filled.values()))[0], source_path=source_path,
                source_relative_path=relative, format_guess="typed_matrix_market_partition",
                components=components, archive_member_map=is_archive,
            )
            if not self._typed_feature_kinds(probe, set(partitions.values())):
                continue
            shared_cell_gsm = filled.get("gene_expression", next(iter(filled.values())))[0]
            for role, samples in filled.items():
                partition = partitions[role]
                candidates.append(LoadCandidate(
                    gsm_id=samples[0], source_path=source_path,
                    source_relative_path=relative,
                    format_guess="typed_matrix_market_partition",
                    components={**components, "role": role, "partition": partition,
                               "cell_id_gsm": shared_cell_gsm},
                    archive_member_map=is_archive,
                    warnings=[
                        f"Applied typed partition {partition}; cells are shared across modality GSMs of the same library."
                    ],
                ))
        return candidates

    @contextmanager
    def _component_stream(self, candidate: LoadCandidate, key: str) -> Iterator[Any]:
        value = candidate.components[key]
        archive_stream = None
        archive = None
        try:
            if candidate.archive_member_map:
                if candidate.source_path.suffix.lower() == ".zip":
                    archive = zipfile.ZipFile(candidate.source_path)
                    archive_stream = archive.open(value)
                else:
                    archive = tarfile.open(candidate.source_path, "r:*")  # noqa: SIM115
                    member = archive.getmember(value)
                    archive_stream = archive.extractfile(member)
                    if archive_stream is None:
                        raise ValueError(f"Cannot open archive member {value}")
                raw = io.BufferedReader(archive_stream)
            else:
                raw = candidate.source_path if isinstance(candidate.source_path, io.BufferedReader) else Path(value).open("rb")  # noqa: SIM115
            try:
                if raw.peek(2)[:2] == b"\x1f\x8b":
                    with gzip.GzipFile(fileobj=raw, mode="rb") as stream:
                        yield stream
                else:
                    yield raw
            finally:
                raw.close()
        finally:
            if archive is not None:
                archive.close()

    @staticmethod
    def _read_lines(stream: Any) -> list[str]:
        wrapper = io.TextIOWrapper(stream, encoding="utf-8-sig")
        try:
            return [line.rstrip("\r\n") for line in wrapper if line.strip()]
        finally:
            wrapper.detach()

    @staticmethod
    def _typed_frame(values: dict[str, list[Any]], specs: dict[str, Any]) -> pd.DataFrame:
        frame = pd.DataFrame(index=range(len(next(iter(values.values()), []))))
        dtype_map = {"string": "string", "Int64": "Int64", "Int32": "Int32", "Float32": "Float32"}
        for column, spec in specs.items():
            if column == "index":
                continue
            dtype = dtype_map[spec["dtype"]]
            column_values = values.get(column)
            if column_values is None:
                column_values = [pd.NA] * len(frame)
            frame[column] = pd.Series(column_values, dtype=dtype)
        return frame

    def load(self, context: AdapterContext, candidate: LoadCandidate) -> ad.AnnData:
        with self._component_stream(candidate, "matrix") as stream:
            feature_by_cell = scipy_io.mmread(stream)
        if not sparse.issparse(feature_by_cell):
            feature_by_cell = sparse.coo_matrix(feature_by_cell)
        feature_by_cell = feature_by_cell.tocsr()

        with self._component_stream(candidate, "barcodes") as stream:
            barcodes = self._read_lines(stream)
        with self._component_stream(candidate, "features") as stream:
            feature_lines = self._read_lines(stream)

        feature_ids: list[str] = []
        feature_names: list[str | None] = []
        feature_types: list[str | None] = []
        for line in feature_lines:
            parts = line.split("\t")
            if not parts or not parts[0].strip():
                raise ValueError("Feature annotation has an empty feature ID")
            feature_ids.append(parts[0].strip())
            feature_names.append(parts[1].strip() if len(parts) > 1 and parts[1].strip() else None)
            feature_types.append(parts[2].strip() if len(parts) > 2 and parts[2].strip() else None)

        if feature_by_cell.shape != (len(feature_ids), len(barcodes)):
            raise ValueError(
                f"Matrix dimensions {feature_by_cell.shape} do not match "
                f"features/barcodes ({len(feature_ids)}, {len(barcodes)})"
            )
        if len(set(feature_ids)) != len(feature_ids):
            raise ValueError("Feature IDs are not unique; refusing to alter the source identifiers")
        if len(set(barcodes)) != len(barcodes):
            raise ValueError("Barcodes are not unique within this GSM")
        if not np.isfinite(feature_by_cell.data).all():
            raise ValueError("Matrix contains non-finite values")

        partition = candidate.components.get("partition")
        if partition is not None:
            keep_features = np.asarray(feature_types, dtype=object) == partition
            feature_by_cell = feature_by_cell[keep_features, :].tocsr()
            feature_ids = [value for value, keep in zip(feature_ids, keep_features) if keep]
            feature_names = [value for value, keep in zip(feature_names, keep_features) if keep]
            feature_types = [value for value, keep in zip(feature_types, keep_features) if keep]
        x = feature_by_cell.transpose().tocsr().astype(np.float32)
        contract = context.canonical_schema["anndata_contract"]
        sample = context.sample_metadata.get(candidate.gsm_id, {})
        obs_values: dict[str, list[Any]] = {
            "sample_id": [candidate.gsm_id] * len(barcodes),
            "source_barcode": barcodes,
            "donor_id": [sample.get("patient_id") or pd.NA] * len(barcodes),
            "organism": [sample.get("organism") or pd.NA] * len(barcodes),
            "tissue": [sample.get("tissue") or sample.get("tissue_source") or pd.NA] * len(barcodes),
            "cell_type": [pd.NA] * len(barcodes),
            "disease": [sample.get("disease") or sample.get("disease_status") or pd.NA] * len(barcodes),
            "condition": [sample.get("disease_status") or pd.NA] * len(barcodes),
            "assay": [pd.NA] * len(barcodes),
            "modality": [pd.NA] * len(barcodes),
            "timepoint": [sample.get("timepoint") or sample.get("timepoint_value") or pd.NA] * len(barcodes),
            "source_accession": [context.gse_id] * len(barcodes),
            "n_counts": [pd.NA] * len(barcodes),
            "n_features": [pd.NA] * len(barcodes),
            "percent_mito": [pd.NA] * len(barcodes),
        }
        obs = self._typed_frame(obs_values, contract["obs"])
        cell_id_gsm = candidate.components.get("cell_id_gsm", candidate.gsm_id)
        obs.index = pd.Index([f"{cell_id_gsm}:{barcode}" for barcode in barcodes], name="cell_id")

        var_values = {
            "feature_name": feature_names,
            "feature_type": feature_types,
            "genome_build": [pd.NA] * len(feature_ids),
        }
        var = self._typed_frame(var_values, contract["var"])
        var.index = pd.Index(feature_ids, name="feature_id")

        adata = ad.AnnData(X=x, obs=obs, var=var)
        adata.uns["schema_version"] = context.canonical_schema["schema_version"]
        adata.uns["schema_id"] = context.canonical_schema["schema_id"]
        adata.uns["schema_sha256"] = context.schema_sha256
        adata.uns["source_gse"] = context.gse_id
        adata.uns["source_format"] = {
            "format": "10x Matrix Market",
            "file": candidate.source_relative_path,
            "components": candidate.components,
        }
        source_record = next((item for item in context.manifest.get("files", [])
                              if item.get("filename") == candidate.source_path.name), None)
        if source_record and source_record.get("sha256"):
            adata.uns["source_format"]["source_sha256"] = source_record["sha256"]
        adata.uns["matrix_semantics"] = "unknown"
        adata.uns["feature_id_namespace"] = "unknown"
        harmonization_notes = "Loaded without normalization; matrix semantics and feature namespace were not confirmed by source documentation."
        if partition is not None:
            adata.uns["source_format"]["feature_partition"] = partition
            harmonization_notes += (
                f" Applied typed partition {partition}; cells are shared across modality GSMs of the same library."
            )
        adata.uns["harmonization_notes"] = harmonization_notes
        return adata
