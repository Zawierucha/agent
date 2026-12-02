from __future__ import annotations

import gzip
import io
import json
import sys
import tarfile
from collections import Counter
from pathlib import Path

import numpy as np
import pytest

TOOL_DIR = Path(__file__).resolve().parents[1] / ".agents" / "tools" / "sc_dataset"
sys.path.insert(0, str(TOOL_DIR))

from adapters.base import AdapterContext
from adapters.tenx_mtx import TenxMatrixMarketAdapter

ADAPTER = TenxMatrixMarketAdapter()

ROOT = Path(__file__).resolve().parents[1]
_ALLOWED_FEATURES = ["Gene Expression", "Antibody Capture"]


def _context(
    root: Path,
    *,
    titles: dict[str, str],
    gsms: set[str] | None = None,
    gse_id: str = "GSE901",
    format_report: dict | None = None,
) -> AdapterContext:
    schema = json.loads((ROOT / "data/anndata_schema.json").read_text())
    return AdapterContext(
        gse_id=gse_id,
        supplementary_dir=root,
        include_gsms=gsms or set(titles),
        sample_metadata={gsm: {"title": title} for gsm, title in titles.items()},
        manifest={"files": []},
        format_report=format_report or {"10x_candidate_groups": [{"complete_standard_10x_triplet": True}]},
        canonical_schema=schema,
        schema_sha256="schema-hash",
    )


def _write_triplet(
    root: Path,
    stem: str,
    *,
    feature_types: list[str] | None = None,
    include_feature_types: bool = True,
) -> dict[str, Path]:
    prefix = f"GSE901_{stem}"
    components = {
        "matrix": root / f"{prefix}_matrix.mtx.gz",
        "barcodes": root / f"{prefix}_barcodes.tsv.gz",
        "features": root / f"{prefix}_features.tsv.gz",
    }
    feature_types = feature_types or _ALLOWED_FEATURES
    feature_rows = [
        "GENE1\tGene one" + (f"\t{feature_types[0]}" if include_feature_types else ""),
        "ADT1\tProtein one" + (f"\t{feature_types[1]}" if include_feature_types else ""),
    ]
    for key, payload in {
        "matrix": "%%MatrixMarket matrix coordinate integer general\n% tiny fixture\n2 2 2\n1 1 3\n2 2 7\n",
        "barcodes": "AA-1\nBB-1\n",
        "features": "\n".join(feature_rows) + "\n",
    }.items():
        with gzip.open(components[key], "wt", encoding="utf-8") as stream:
            stream.write(payload)
    return components


def _typed(candidates):
    return [candidate for candidate in candidates if candidate.format_guess == "typed_matrix_market_partition"]


def test_typed_partition_discovers_from_title_tokens(tmp_path: Path) -> None:
    _write_triplet(tmp_path, "0832_P11")
    _write_triplet(tmp_path, "C9")
    context = _context(
        tmp_path,
        titles={
            "GSM101": "VEO-IBD colonoids from 0832, passage 11, GEX",
            "GSM102": "VEO-IBD colonoids from 0832, passage 11, HTO",
            "GSM103": "Control colonoids from C9, GEX",
            "GSM104": "Control colonoids from C9, HTO",
        },
    )

    candidates = _typed(ADAPTER.discover(context))

    assert len(candidates) == 4
    by_gsm = {candidate.gsm_id: candidate for candidate in candidates}
    assert set(by_gsm) == {"GSM101", "GSM102", "GSM103", "GSM104"}
    assert by_gsm["GSM101"].components["partition"] == "Gene Expression"
    assert by_gsm["GSM102"].components["partition"] == "Antibody Capture"
    assert by_gsm["GSM103"].components["partition"] == "Gene Expression"
    assert by_gsm["GSM104"].components["partition"] == "Antibody Capture"
    assert all("cells are shared across modality GSMs of the same library" in c.warnings[0] for c in candidates)


def test_typed_partition_refuses_range_titles(tmp_path: Path) -> None:
    for token in ("A01", "A02", "A03", "A04", "A05"):
        _write_triplet(tmp_path, f"Line_{token}")
    titles = {
        **{f"GSM{200 + index}": "Multiplexed fibroblast Line A01 to A05, GEX" for index in range(1, 6)},
        "GSM206": "Multiplexed fibroblast Line A01 to A05, HTO",
        "GSM207": "Multiplexed fibroblast Line A01 to A05, scRNAseq",
    }
    context = _context(tmp_path, titles=titles)

    assert _typed(ADAPTER.discover(context)) == []

    roleless_root = tmp_path / "roleless"
    roleless_root.mkdir()
    _write_triplet(roleless_root, "Line_A01")
    roleless_context = _context(
        roleless_root,
        titles={"GSM204": "Multiplexed fibroblast Line A01, scRNAseq"},
    )
    assert _typed(ADAPTER.discover(roleless_context)) == []


def test_typed_partition_refuses_partial_role_coverage(tmp_path: Path) -> None:
    _write_triplet(tmp_path, "CloneA")
    _write_triplet(tmp_path, "CloneB")
    context = _context(
        tmp_path,
        titles={
            "GSM301": "Culture from CloneA, GEX",
            "GSM302": "Culture from CloneB, GEX",
            "GSM303": "Culture from CloneB, GEX replicate",
            "GSM304": "Culture from CloneB, HTO",
        },
    )

    candidates = _typed(ADAPTER.discover(context))

    assert [(c.gsm_id, c.components["partition"]) for c in candidates] == [
        ("GSM301", "Gene Expression")
    ]


def test_typed_partition_refuses_missing_feature_kinds(tmp_path: Path) -> None:
    _write_triplet(tmp_path, "CloneA", feature_types=["", "Antibody Capture"])
    _write_triplet(tmp_path, "CloneB", feature_types=["Unknown", "Antibody Capture"])
    _write_triplet(tmp_path, "CloneC", include_feature_types=False)
    context = _context(
        tmp_path,
        titles={
            "GSM401": "Culture from CloneA, GEX",
            "GSM402": "Culture from CloneA, HTO",
            "GSM403": "Culture from CloneB, GEX",
            "GSM404": "Culture from CloneB, HTO",
            "GSM405": "Culture from CloneC, GEX",
            "GSM406": "Culture from CloneC, HTO",
        },
    )

    assert _typed(ADAPTER.discover(context)) == []


def test_typed_partition_load_filters_features_by_kind(tmp_path: Path) -> None:
    _write_triplet(tmp_path, "CloneA")
    context = _context(
        tmp_path,
        titles={"GSM501": "Culture from CloneA, GEX", "GSM502": "Culture from CloneA, HTO"},
    )
    candidates = {c.gsm_id: c for c in _typed(ADAPTER.discover(context))}

    gene = ADAPTER.load(context, candidates["GSM501"])
    antibody = ADAPTER.load(context, candidates["GSM502"])

    assert gene.shape == antibody.shape == (2, 1)
    assert gene.var.index.tolist() == ["GENE1"]
    assert antibody.var.index.tolist() == ["ADT1"]
    assert gene.obs["source_barcode"].tolist() == antibody.obs["source_barcode"].tolist() == ["AA-1", "BB-1"]
    assert gene.obs.index.tolist() == ["GSM501:AA-1", "GSM501:BB-1"]
    assert antibody.obs.index.tolist() == ["GSM501:AA-1", "GSM501:BB-1"]
    assert gene.n_vars + antibody.n_vars == 2
    np.testing.assert_array_equal(gene.X.toarray(), [[3], [0]])
    np.testing.assert_array_equal(antibody.X.toarray(), [[0], [7]])
    for adata, partition in ((gene, "Gene Expression"), (antibody, "Antibody Capture")):
        assert adata.uns["source_format"]["feature_partition"] == partition
        assert "typed partition" in adata.uns["harmonization_notes"].lower()
        assert "cells are shared across modality GSMs of the same library" in adata.uns["harmonization_notes"]


def test_typed_partition_does_not_disturb_gsm_token_path(tmp_path: Path) -> None:
    _write_triplet(tmp_path, "GSM601_library")
    context = _context(tmp_path, titles={"GSM601": "Library, GEX"}, gsms={"GSM601"})

    candidates = ADAPTER.discover(context)

    assert len(candidates) == 1
    candidate = candidates[0]
    assert candidate.gsm_id == "GSM601"
    assert candidate.format_guess == "matrix_market_expression_matrix"
    assert "partition" not in candidate.components
    assert ADAPTER.load(context, candidate).shape == (2, 2)


def _write_bare_archive(root: Path, archive_name: str) -> Path:
    archive_path = root / archive_name
    payloads = {
        "matrix.mtx.gz": gzip.compress(
            b"%%MatrixMarket matrix coordinate integer general\n% fixture\n2 2 2\n1 1 3\n2 2 7\n"
        ),
        "barcodes.tsv.gz": gzip.compress(b"AA-1\nBB-1\n"),
        "features.tsv.gz": gzip.compress(
            b"GENE1\tGene one\tGene Expression\nADT1\tProtein one\tAntibody Capture\n"
        ),
    }
    with tarfile.open(archive_path, "w:gz") as archive:
        for name, payload in payloads.items():
            info = tarfile.TarInfo(name)
            info.size = len(payload)
            archive.addfile(info, io.BytesIO(payload))
    return archive_path


def _bare_report(archive: Path) -> dict:
    return {"10x_candidate_groups": [{
        "directory_or_archive_prefix": str(archive),
        "sample_or_bundle_prefix": archive.stem,
        "complete_standard_10x_triplet": True,
        "bare_member_names": True,
    }]}


def test_bare_archive_triplet_discovered_by_gsm_token_name(tmp_path: Path) -> None:
    archive = _write_bare_archive(tmp_path, "GSE_901_GSM901_bundle.tar.gz")
    context = _context(tmp_path, titles={"GSM901": "unrelated title"},
                       format_report=_bare_report(archive))

    candidates = ADAPTER.discover(context)

    assert len(candidates) == 1
    assert candidates[0].gsm_id == "GSM901"
    assert candidates[0].format_guess == "matrix_market_expression_matrix"
    assert candidates[0].archive_member_map is True
    assert set(candidates[0].components) == {"matrix", "barcodes", "features"}


def test_bare_archive_triplet_discovered_by_typed_title_stem(tmp_path: Path) -> None:
    archive = _write_bare_archive(tmp_path, "FibA_A01.tar.gz")
    context = _context(tmp_path, titles={
        "GSM911": "Fibroblast FibA A01, GEX",
        "GSM912": "Fibroblast FibA A01, HTO",
    }, format_report=_bare_report(archive))

    candidates = _typed(ADAPTER.discover(context))

    assert {(candidate.gsm_id, candidate.components["partition"]) for candidate in candidates} == {
        ("GSM911", "Gene Expression"), ("GSM912", "Antibody Capture")
    }
    assert all(candidate.source_path == archive and candidate.archive_member_map for candidate in candidates)


def test_bare_archive_without_gsm_evidence_refused(tmp_path: Path) -> None:
    archive = _write_bare_archive(tmp_path, "FibA_A01.tar.gz")
    titles = {f"GSM{920 + index}": "FibA, Line A01 to A05, GEX" for index in range(5)}
    context = _context(tmp_path, titles=titles, format_report=_bare_report(archive))

    assert ADAPTER.discover(context) == []


def test_prefixed_group_behavior_unchanged(tmp_path: Path) -> None:
    components = _write_triplet(tmp_path, "GSM930_library")
    context = _context(tmp_path, titles={"GSM930": "Library, GEX"}, gsms={"GSM930"})

    candidates = ADAPTER.discover(context)

    assert len(candidates) == 1
    assert candidates[0].gsm_id == "GSM930"
    assert candidates[0].format_guess == "matrix_market_expression_matrix"
    assert candidates[0].components["matrix"] == str(components["matrix"])


_SOFT_DIR = ROOT / "data" / "reports" / "anndata_trial_20261127" / "gsm_soft"


def _soft_title(gsm: str) -> str:
    for line in (_SOFT_DIR / f"{gsm}.txt").read_text().splitlines():
        if line.startswith("!Sample_title"):
            return line.split("=", 1)[1].strip().strip('"\r')
    raise AssertionError(f"no !Sample_title found for {gsm}")


def _real_context(gse_id: str, gsms: set[str]) -> AdapterContext:
    data_dir = ROOT / "data" / "downloads" / gse_id
    if not (data_dir / "supplementary").is_dir() or not _SOFT_DIR.is_dir():
        pytest.skip("ingestion trial data not present in this checkout")
    schema = json.loads((ROOT / "data" / "anndata_schema.json").read_text())
    metadata = {gsm: {"title": _soft_title(gsm)} for gsm in sorted(gsms)}
    return AdapterContext(
        gse_id=gse_id,
        supplementary_dir=data_dir / "supplementary",
        include_gsms=set(metadata),
        sample_metadata=metadata,
        manifest={"files": []},
        format_report={"10x_candidate_groups": [{"complete_standard_10x_triplet": True}]},
        canonical_schema=schema,
        schema_sha256="read-only-proof",
    )


def test_gse237034_bare_groups_are_visible_but_mapping_still_refused() -> None:
    from tools.sc_dataset import geo_format_inspect as inspector

    data_dir = ROOT / "data" / "downloads" / "GSE237034" / "supplementary"
    if not data_dir.is_dir() or not _SOFT_DIR.is_dir():
        pytest.skip("GSE237034 real download or metadata is unavailable")
    archives = sorted(path for path in data_dir.rglob("*") if path.is_file() and
                      path.name.lower().endswith((".tar", ".tar.gz", ".tgz")))
    if not archives:
        pytest.skip("GSE237034 archive files are unavailable")
    inventory = []
    for archive_path in archives:
        inspected = inspector.inspect_file(archive_path, data_dir, True)
        inventory.extend({
            "name": f"{inspected['relative_path']}::{member['name']}",
            "relative_path": f"{inspected['relative_path']}::{member['name']}",
            "format_guess": member["format_guess"],
        } for member in inspected.get("archive_inspection", {}).get("members", []))
    groups = inspector.group_10x_candidates(inventory)
    assert sum(group["complete_standard_10x_triplet"] for group in groups) > 0

    context = _real_context("GSE237034", {f"GSM{number}" for number in range(7593306, 7593322)})
    context.format_report = {"10x_candidate_groups": groups}
    assert ADAPTER.discover(context) == []


def test_typed_partition_real_family_discovery_proof() -> None:
    context = _real_context("GSE243443", {f"GSM{n}" for n in range(7785727, 7785741)})
    candidates = _typed(ADAPTER.discover(context))
    expected = {f"GSM{number}" for number in range(7785727, 7785741)}

    assert len(candidates) == 14
    assert Counter(candidate.gsm_id for candidate in candidates) == Counter({gsm: 1 for gsm in expected})
    assert {candidate.gsm_id for candidate in candidates} == expected
    by_gsm = {candidate.gsm_id: candidate for candidate in candidates}
    assert {candidate.components["partition"] for candidate in candidates} == set(_ALLOWED_FEATURES)
    assert sum(candidate.components["partition"] == "Gene Expression" for candidate in candidates) == 7
    assert sum(candidate.components["partition"] == "Antibody Capture" for candidate in candidates) == 7
    for gsm, candidate in by_gsm.items():
        title = context.sample_metadata[gsm]["title"]
        expected_partition = "Gene Expression" if title.endswith("GEX") else "Antibody Capture"
        assert candidate.components["partition"] == expected_partition

    range_context = _real_context("GSE237034", {f"GSM{n}" for n in range(7593306, 7593322)})
    range_context.sample_metadata = {
        gsm: {"title": metadata["title"].replace("scRNAseq", "GEX")}
        for gsm, metadata in range_context.sample_metadata.items()
    }
    range_candidates = _typed(ADAPTER.discover(range_context))
    assert range_candidates == []
    assert not range_candidates
