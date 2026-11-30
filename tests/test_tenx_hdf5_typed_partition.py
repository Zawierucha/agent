from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import h5py
import numpy as np
from scipy import sparse

TOOL_DIR = Path(__file__).resolve().parents[1] / ".agents" / "tools" / "sc_dataset"
sys.path.insert(0, str(TOOL_DIR))

from adapters.base import AdapterContext
from adapters.tenx_hdf5 import ADAPTER

spec = importlib.util.spec_from_file_location("geo_anndata_load", TOOL_DIR / "geo_anndata_load.py")
loader = importlib.util.module_from_spec(spec)
assert spec.loader is not None
spec.loader.exec_module(loader)


def _context(root: Path, *, titles: dict[str, str], gsms: set[str]) -> AdapterContext:
    schema = json.loads((Path(__file__).resolve().parents[1] / "data/anndata_schema.json").read_text())
    return AdapterContext(
        gse_id="GSE111",
        supplementary_dir=root,
        include_gsms=gsms,
        sample_metadata={gsm: {"title": title} for gsm, title in titles.items()},
        manifest={"files": []},
        format_report={},
        canonical_schema=schema,
        schema_sha256="schema-hash",
    )


_FT = [b"Gene Expression"] * 3 + [b"Antibody Capture"] * 2


def _write_matrix(path: Path, *, feature_types: list[bytes] | None = None) -> None:
    # Five features by two cells; sparse CSC cells preserve source barcode order.
    dense = np.asarray(
        [[1, 0], [2, 0], [3, 0], [0, 4], [0, 5]], dtype=np.int32
    )
    matrix = sparse.csc_matrix(dense)
    with h5py.File(path, "w") as handle:
        group = handle.create_group("matrix")
        group.create_dataset("data", data=matrix.data)
        group.create_dataset("indices", data=matrix.indices)
        group.create_dataset("indptr", data=matrix.indptr)
        group.create_dataset("shape", data=np.asarray(matrix.shape, dtype=np.int64))
        group.create_dataset("barcodes", data=np.asarray([b"AA-1", b"BB-1"]))
        features = group.create_group("features")
        features.create_dataset(
            "id", data=np.asarray([f"ENSG{i}".encode() for i in range(1, 4)] + [b"ADT1", b"HTO1"])
        )
        features.create_dataset(
            "name", data=np.asarray([b"Gene A", b"Gene B", b"Gene C", b"CD3", b"Hash1"])
        )
        if feature_types is not None:
            features.create_dataset("feature_type", data=np.asarray(feature_types))


def test_typed_partition_discovers_and_loads_shared_cells(tmp_path: Path) -> None:
    source = tmp_path / "GSE111_GRP1_CITE_filtered_feature_bc_matrix.h5"
    _write_matrix(
        source,
        feature_types=[b"Gene Expression"] * 3 + [b"Antibody Capture"] * 2,
    )
    context = _context(
        tmp_path,
        titles={
            "GSM100": "GRP1_CITE, mRNA-derived cDNA",
            "GSM200": "GRP1_CITE, ADT,HTO-derived cDNA",
        },
        gsms={"GSM100", "GSM200"},
    )

    candidates = ADAPTER.discover(context)
    assert {candidate.gsm_id for candidate in candidates} == {"GSM100", "GSM200"}
    assert all(candidate.format_guess == "typed_10x_hdf5_partition" for candidate in candidates)
    by_gsm = {candidate.gsm_id: candidate for candidate in candidates}
    assert by_gsm["GSM100"].components["role"] == "gene_expression"
    assert by_gsm["GSM100"].components["partition"] == "Gene Expression"
    assert by_gsm["GSM200"].components["role"] == "antibody"
    assert by_gsm["GSM200"].components["partition"] == "Antibody Capture"

    gene = ADAPTER.load(context, by_gsm["GSM100"])
    antibody = ADAPTER.load(context, by_gsm["GSM200"])
    assert gene.shape == (2, 3)
    assert antibody.shape == (2, 2)
    assert gene.obs.index.tolist() == antibody.obs.index.tolist() == [
        "GSM100:AA-1",
        "GSM100:BB-1",
    ]
    assert gene.X.dtype == antibody.X.dtype == np.dtype("float32")
    assert sparse.isspmatrix_csr(gene.X) and sparse.isspmatrix_csr(antibody.X)
    np.testing.assert_array_equal(gene.X.toarray(), [[1, 2, 3], [0, 0, 0]])
    np.testing.assert_array_equal(antibody.X.toarray(), [[0, 0], [4, 5]])
    assert gene.uns["source_format"]["feature_partition"] == "Gene Expression"
    assert antibody.uns["source_format"]["feature_partition"] == "Antibody Capture"
    for adata in (gene, antibody):
        assert adata.uns["matrix_semantics"] == "raw counts"
        assert "counts" in adata.layers and adata.uns["counts_confirmed"] is True
        assert "typed partition" in adata.uns["harmonization_notes"].lower()
        assert "cells are shared" in adata.uns["harmonization_notes"].lower()
        loader.validate_adata(adata, context.canonical_schema)


def test_unrecognized_title_descriptor_refuses_typed_candidate(tmp_path: Path) -> None:
    source = tmp_path / "GSE111_GRP1_CITE_filtered_feature_bc_matrix.h5"
    _write_matrix(
        source,
        feature_types=[b"Gene Expression"] * 3 + [b"Antibody Capture"] * 2,
    )
    context = _context(
        tmp_path,
        titles={"GSM100": "GRP1_CITE, chromatin accessibility"},
        gsms={"GSM100"},
    )

    assert ADAPTER.discover(context) == []


def test_duplicate_gsms_for_one_role_are_ambiguous(tmp_path: Path) -> None:
    source = tmp_path / "GSE111_GRP1_CITE_filtered_feature_bc_matrix.h5"
    _write_matrix(
        source,
        feature_types=[b"Gene Expression"] * 3 + [b"Antibody Capture"] * 2,
    )
    context = _context(
        tmp_path,
        titles={
            "GSM100": "GRP1_CITE, mRNA-derived cDNA",
            "GSM200": "GRP1_CITE, messenger RNA",
            "GSM300": "GRP1_CITE, ADT,HTO-derived cDNA",
        },
        gsms={"GSM100", "GSM200", "GSM300"},
    )

    assert ADAPTER.discover(context) == []


def test_missing_feature_type_keeps_only_legacy_gsm_token_behavior(tmp_path: Path) -> None:
    typed_source = tmp_path / "GSE111_GRP1_CITE_filtered_feature_bc_matrix.h5"
    _write_matrix(typed_source)
    typed_context = _context(
        tmp_path,
        titles={
            "GSM100": "GRP1_CITE, mRNA-derived cDNA",
            "GSM200": "GRP1_CITE, ADT,HTO-derived cDNA",
        },
        gsms={"GSM100", "GSM200"},
    )
    assert ADAPTER.discover(typed_context) == []

    source = tmp_path / "GSM100_matrix.h5"
    _write_matrix(source)
    context = _context(
        tmp_path,
        titles={"GSM100": "matrix, mRNA-derived cDNA"},
        gsms={"GSM100"},
    )

    candidates = ADAPTER.discover(context)
    assert len(candidates) == 1
    assert candidates[0].gsm_id == "GSM100"
    assert candidates[0].format_guess == "10x_hdf5"
    adata = ADAPTER.load(context, candidates[0])
    assert adata.shape == (2, 5)
    assert "feature_partition" not in adata.uns["source_format"]
    loader.validate_adata(adata, context.canonical_schema)

def test_roleless_third_gsm_does_not_poison_stem(tmp_path: Path) -> None:
    """A GSM titled with the same stem but a neither-role descriptor (e.g. a TCR
    library backed by its own non-expression files) must not void the typed
    candidates for the recognized roles."""
    _write_matrix(tmp_path / "GRP1_CITE_filtered_feature_bc_matrix.h5", feature_types=_FT)
    context = _context(
        tmp_path,
        titles={
            "GSM100": "GRP1_CITE, mRNA-derived cDNA",
            "GSM200": "GRP1_CITE, ADT,HTO-derived cDNA",
            "GSM300": "GRP1_CITE, TCR-derived cDNA",
        },
        gsms={"GSM100", "GSM200", "GSM300"},
    )
    candidates = ADAPTER.discover(context)
    assert {c.gsm_id for c in candidates} == {"GSM100", "GSM200"}
    assert all(c.source_path.name.startswith("GRP1_CITE_filtered") for c in candidates)


def test_filtered_preferred_over_raw_same_stem(tmp_path: Path) -> None:
    """filtered and raw variants of one library share a stem; the typed mode must
    yield exactly one candidate per role, from the filtered file (10x family
    precedence, mirroring the group-priority rule)."""
    for flavor in ("filtered", "raw"):
        _write_matrix(tmp_path / f"GRP1_CITE_{flavor}_feature_bc_matrix.h5", feature_types=_FT)
    context = _context(
        tmp_path,
        titles={"GSM100": "GRP1_CITE, mRNA-derived cDNA", "GSM200": "GRP1_CITE, ADT,HTO-derived cDNA"},
        gsms={"GSM100", "GSM200"},
    )
    candidates = ADAPTER.discover(context)
    assert len(candidates) == 2
    assert {c.gsm_id for c in candidates} == {"GSM100", "GSM200"}
    assert all("filtered" in c.source_path.name for c in candidates), [c.source_path.name for c in candidates]


def test_single_role_group_loads_that_role(tmp_path: Path) -> None:
    """A stem whose only role-matching GSM is gene-expression still yields that
    single typed candidate; other (role-less) GSMs of the stem stay unresolved."""
    _write_matrix(tmp_path / "GRP1_CITE_filtered_feature_bc_matrix.h5", feature_types=_FT)
    context = _context(
        tmp_path,
        titles={"GSM100": "GRP1_CITE, mRNA-derived cDNA", "GSM300": "GRP1_CITE, TCR-derived cDNA"},
        gsms={"GSM100", "GSM300"},
    )
    candidates = ADAPTER.discover(context)
    assert [c.gsm_id for c in candidates] == ["GSM100"]
    assert candidates[0].components["partition"] == "Gene Expression"
    loaded = ADAPTER.load(context, candidates[0])
    loader.validate_adata(loaded, context.canonical_schema)
    assert loaded.shape == (2, 3)
