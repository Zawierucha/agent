from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

from openpyxl import Workbook

TOOL_DIR = Path(__file__).resolve().parents[1] / ".agents" / "tools" / "sc_dataset"
sys.path.insert(0, str(TOOL_DIR))

from adapters.base import AdapterContext
from adapters.xlsx_dense_matrix import ADAPTER

spec = importlib.util.spec_from_file_location("geo_anndata_load", TOOL_DIR / "geo_anndata_load.py")
loader = importlib.util.module_from_spec(spec)
assert spec.loader is not None
spec.loader.exec_module(loader)

SCHEMA = json.loads((Path(__file__).resolve().parents[1] / "data/anndata_schema.json").read_text())


def _context(root: Path, *, gsms=("GSM100", "GSM200"), metadata=None, manifest=None) -> AdapterContext:
    default = {
        "GSM100": {"title": "Sample Alpha", "organism": "Homo sapiens", "patient_id": "P1", "tissue": "colon", "disease": "UC"},
        "GSM200": {"title": "Sample Beta", "organism": "Homo sapiens", "patient_id": "P2", "tissue": "colon", "disease": "UC"},
    }
    return AdapterContext("GSE111", root, set(gsms), metadata if metadata is not None else default,
                          manifest or {"files": []}, {}, SCHEMA, "schema-hash")


def _write_xlsx(path: Path, header: list, rows: list[list], *, sheet="Sheet1") -> Path:
    book = Workbook()
    worksheet = book.active
    worksheet.title = sheet
    worksheet.append(header)
    for row in rows:
        worksheet.append(row)
    book.save(path)
    return path


def test_xlsx_happy_path_integer_values(tmp_path: Path) -> None:
    _write_xlsx(tmp_path / "counts_table.xlsx", ["Gene", "Sample Alpha", "Sample Beta"],
                [["ENSG1", 1, 0], ["ENSG2", 0, 3], ["ENSG3", 5, 2]])
    context = _context(tmp_path)
    candidates = ADAPTER.discover(context)
    assert len(candidates) == 2
    assert {c.gsm_id for c in candidates} == {"GSM100", "GSM200"}
    candidate = next(c for c in candidates if c.gsm_id == "GSM100")
    assert candidate.components["sheet"] == "Sheet1"
    assert candidate.components["n_columns"] == 2
    adata = ADAPTER.load(context, candidate)
    loader.validate_adata(adata, context.canonical_schema)
    assert adata.X.shape == (1, 3)
    assert adata.X.toarray().tolist() == [[1.0, 0.0, 5.0]]
    from scipy import sparse
    assert sparse.isspmatrix_csr(adata.X) and adata.X.dtype == "float32"
    assert "counts" in adata.layers and adata.uns["counts_confirmed"] is True
    assert adata.uns["matrix_semantics"] == "raw counts"
    assert adata.obs["source_barcode"].tolist() == ["GSM100:Sample Alpha"]
    assert adata.obs.index.tolist() == ["GSM100:Sample Alpha"]
    assert adata.var.index.tolist() == ["ENSG1", "ENSG2", "ENSG3"]
    assert adata.var["feature_name"].tolist() == ["ENSG1", "ENSG2", "ENSG3"]
    assert adata.uns["source_format"]["file"] == "counts_table.xlsx"
    assert adata.uns["source_format"]["sheet"] == "Sheet1"
    assert adata.uns["source_format"]["n_columns"] == 2
    assert adata.uns["feature_id_namespace"] == "unknown"
    other = next(c for c in candidates if c.gsm_id == "GSM200")
    second = ADAPTER.load(context, other)
    loader.validate_adata(second, context.canonical_schema)
    assert second.X.toarray().tolist() == [[0.0, 3.0, 2.0]]


def test_xlsx_partial_or_ambiguous_header_yields_no_candidates(tmp_path: Path) -> None:
    _write_xlsx(tmp_path / "one_unmapped.xlsx", ["Gene", "Sample Alpha", "Unknown Column"],
                [["ENSG1", 1, 0], ["ENSG2", 0, 3]])
    assert ADAPTER.discover(_context(tmp_path)) == []
    _write_xlsx(tmp_path / "coverage_gap.xlsx", ["Gene", "Sample Alpha"], [["ENSG1", 1], ["ENSG2", 0]])
    assert ADAPTER.discover(_context(tmp_path)) == []
    _write_xlsx(tmp_path / "duplicate.xlsx", ["Gene", "Sample Alpha", "sample alpha"],
                [["ENSG1", 1, 2], ["ENSG2", 0, 3]])
    assert ADAPTER.discover(_context(tmp_path)) == []
    no_titles = {g: {"organism": "Homo sapiens"} for g in ("GSM100", "GSM200")}
    _write_xlsx(tmp_path / "titles_only.xlsx", ["Gene", "Sample Alpha", "Sample Beta"],
                [["ENSG1", 1, 0], ["ENSG2", 0, 3]])
    assert ADAPTER.discover(_context(tmp_path, metadata=no_titles)) == []


def test_xlsx_float_values_unknown_semantics(tmp_path: Path) -> None:
    _write_xlsx(tmp_path / "lognorm.xlsx", ["Gene", "GSM100", "GSM200"],
                [["ENSG1", 1.25, 0.0], ["ENSG2", -0.5, 2.75]])
    context = _context(tmp_path)
    candidates = ADAPTER.discover(context)
    assert len(candidates) == 2
    candidate = next(c for c in candidates if c.gsm_id == "GSM100")
    adata = ADAPTER.load(context, candidate)
    loader.validate_adata(adata, context.canonical_schema)
    assert adata.uns["matrix_semantics"] == "unknown"
    assert "counts" not in adata.layers
    assert "counts_confirmed" not in adata.uns
    assert adata.X.toarray().tolist() == [[1.25, -0.5]]


def test_xlsx_integer_file_preferred_alternative_disclosed(tmp_path: Path) -> None:
    _write_xlsx(tmp_path / "counts.xlsx", ["Gene", "Sample Alpha", "Sample Beta"],
                [["ENSG1", 4, 0], ["ENSG2", 0, 7]])
    _write_xlsx(tmp_path / "lognorm.xlsx", ["Gene", "Sample Alpha", "Sample Beta"],
                [["ENSG1", 1.5, 0.0], ["ENSG2", 0.0, 2.5]])
    context = _context(tmp_path)
    candidates = ADAPTER.discover(context)
    assert len(candidates) == 2
    assert all(c.source_path.name == "counts.xlsx" for c in candidates)
    adata = ADAPTER.load(context, next(c for c in candidates if c.gsm_id == "GSM100"))
    loader.validate_adata(adata, context.canonical_schema)
    assert adata.uns["matrix_semantics"] == "raw counts"
    notes = adata.uns["harmonization_notes"]
    assert "NOT-loaded alternative representations" in notes and "lognorm.xlsx" in notes


def test_xlsx_formulas_and_garbage_refused(tmp_path: Path) -> None:
    formula = tmp_path / "formulas.xlsx"
    book = Workbook()
    sheet = book.active
    sheet.append(["Gene", "Sample Alpha", "Sample Beta"])
    sheet.append(["ENSG1", "=SUM(1,2)", 3])
    sheet.append(["ENSG2", 4, 5])
    book.save(formula)
    assert ADAPTER.discover(_context(tmp_path)) == []
    (tmp_path / "impostor.xlsx").write_bytes(b"this is not a zip container at all")
    assert ADAPTER.discover(_context(tmp_path)) == []


def test_token_label_tieback_maps_full_disjoint_partition(tmp_path: Path) -> None:
    labels = [
        "P1_Z_LPMC_S1", "P1_X_LPMC_S2", "P1_y-LPMC-S3",
        "P1.z.LPMC.S4", "P1_X_LPMC_S5", "P1_Y_LPMC_S6",
    ]
    _write_xlsx(tmp_path / "partition.xlsx", ["Gene", *labels], [["ENSG1", *range(len(labels))]])
    metadata = {
        "GSM100": {"title": "x"}, "GSM200": {"title": "Y"}, "GSM300": {"title": "z"},
    }
    context = _context(tmp_path, gsms=tuple(metadata), metadata=metadata)

    candidates = ADAPTER.discover(context)

    assert len(candidates) == 3
    assert {candidate.gsm_id for candidate in candidates} == set(metadata)
    assert {candidate.gsm_id: candidate.components["gsm_n_columns"] for candidate in candidates} == {
        "GSM100": 2, "GSM200": 2, "GSM300": 2,
    }
    x_candidate = next(candidate for candidate in candidates if candidate.gsm_id == "GSM100")
    loaded = ADAPTER.load(context, x_candidate)
    assert loaded.X.shape == (2, 1)
    assert loaded.obs.index.tolist() == ["GSM100:P1_X_LPMC_S2", "GSM100:P1_X_LPMC_S5"]


def test_real_dir_gse140123_discovery_proof() -> None:
    """The linked paper (PMID 30670762, from !Series_pubmed_id) states
    “56 cells from patient x, 128 cells from patient y, and 230 cells from
    patient z”; discovered partitions independently match those counts.
    """
    import pytest

    supplementary = Path(__file__).resolve().parents[1] / "data/downloads/GSE140123/supplementary"
    if not supplementary.is_dir():
        pytest.skip("real GSE140123 supplementary data are absent")
    gsms = ("GSM4154642", "GSM4154643", "GSM4154644")
    metadata = dict(zip(gsms, ({"title": "X"}, {"title": "Y"}, {"title": "Z"})))
    context = _context(supplementary, gsms=gsms, metadata=metadata)
    context.gse_id = "GSE140123"

    candidates = ADAPTER.discover(context)

    assert len(candidates) == 3
    assert {candidate.gsm_id: candidate.components["gsm_n_columns"] for candidate in candidates} == {
        "GSM4154642": 56, "GSM4154643": 128, "GSM4154644": 230,
    }
    assert {candidate.source_path.name for candidate in candidates} == {"GSE140123_counts_matrix.xlsx"}
    assert all("GSE140123_tpm_matrix.xlsx" in candidate.components["alternatives"] for candidate in candidates)


def test_token_label_tieback_refuses_range_titles(tmp_path: Path) -> None:
    gsms = tuple(f"GSM{index}" for index in range(5))
    metadata = {gsm: {"title": "Line A01 to A05"} for gsm in gsms}
    labels = [f"Line_A{index:02d}" for index in range(1, 6)]
    _write_xlsx(tmp_path / "range.xlsx", ["Gene", *labels], [["ENSG1", 1, 2, 3, 4, 5]])

    assert ADAPTER.discover(_context(tmp_path, gsms=gsms, metadata=metadata)) == []


def test_token_label_tieback_refuses_partial_coverage(tmp_path: Path) -> None:
    metadata = {"GSM100": {"title": "x"}, "GSM200": {"title": "y"}}
    _write_xlsx(tmp_path / "partial.xlsx", ["Gene", "P1_X_LPMC_S1", "P1_OTHER_LPMC_S2"],
                [["ENSG1", 1, 2]])

    assert ADAPTER.discover(_context(tmp_path, metadata=metadata)) == []


def test_token_label_tieback_refuses_multi_letter_label(tmp_path: Path) -> None:
    metadata = {"GSM100": {"title": "x"}, "GSM200": {"title": "y"}}
    _write_xlsx(tmp_path / "ambiguous.xlsx", ["Gene", "P1_X_Y_LPMC_S1", "P1_X_LPMC_S2"],
                [["ENSG1", 1, 2]])

    assert ADAPTER.discover(_context(tmp_path, metadata=metadata)) == []


def test_token_label_prefers_counts_over_tpm(tmp_path: Path) -> None:
    labels = ["P1_X_LPMC_S1", "P1_Y_LPMC_S2"]
    _write_xlsx(tmp_path / "GSE_counts_matrix.xlsx", ["Gene", *labels], [["ENSG1", 1.5, 2.5]])
    _write_xlsx(tmp_path / "GSE_tpm_matrix.xlsx", ["Gene", *labels], [["ENSG1", 0.1, 0.2]])
    metadata = {"GSM100": {"title": "x"}, "GSM200": {"title": "y"}}
    candidates = ADAPTER.discover(_context(tmp_path, metadata=metadata))

    assert len(candidates) == 2
    assert {candidate.source_path.name for candidate in candidates} == {"GSE_counts_matrix.xlsx"}
    assert all(any("raw-counts filename evidence" in warning for warning in candidate.warnings)
               for candidate in candidates)
    loaded = ADAPTER.load(_context(tmp_path, metadata=metadata), candidates[0])
    assert loaded.uns["matrix_semantics"] == "unknown"


def test_exact_label_tieback_unchanged(tmp_path: Path) -> None:
    _write_xlsx(tmp_path / "exact.xlsx", ["Gene", "Sample Alpha", "Sample Beta"],
                [["ENSG1", 1, 2]])

    candidates = ADAPTER.discover(_context(tmp_path))

    assert {candidate.gsm_id: candidate.components["column_label"] for candidate in candidates} == {
        "GSM100": "Sample Alpha", "GSM200": "Sample Beta",
    }
