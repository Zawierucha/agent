from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import anndata as ad
import numpy as np
import pandas as pd
import pytest
from scipy import sparse

ROOT = Path(__file__).resolve().parents[1]
TOOL = ROOT / ".agents" / "tools" / "sc_dataset" / "geo_anndata_annotate.py"
SCHEMA_PATH = ROOT / "data" / "anndata_schema.json"
CELL_N = 24
GENE_N = 18
SYMBOLS = [f"SYMBOL_{idx}" for idx in range(GENE_N)]
MODEL_FEATURES = set(SYMBOLS[:8])


def load_tool():
    import importlib.util

    spec = importlib.util.spec_from_file_location("geo_anndata_annotate_test", TOOL)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture()
def tool():
    return load_tool()


def make_adata(
    path: Path,
    *,
    semantics: str = "raw counts",
    filled_cell_type: bool = False,
    invalid_obs: bool = False,
    counts_layer: bool = True,
) -> ad.AnnData:
    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    contract = schema["anndata_contract"]
    obs_index = pd.Index([f"cell-{idx}" for idx in range(CELL_N)], name="cell_id")
    obs = pd.DataFrame(index=obs_index)
    for name, spec in contract["obs"].items():
        if name == "index":
            continue
        dtype = spec["dtype"]
        if name == "tissue":
            values = ["fixture tissue"] * CELL_N
        elif name == "sample_id":
            values = ["GSM123456"] * CELL_N
        else:
            values = [pd.NA] * CELL_N
        if dtype == "Float32":
            obs[name] = np.full(CELL_N, np.nan, dtype=np.float32)
        else:
            obs[name] = pd.Series(pd.array(values, dtype=dtype), index=obs_index)
    if filled_cell_type:
        obs.loc[obs_index[0], "cell_type"] = "already-filled"
    if invalid_obs:
        obs["unexpected"] = "breaks contract"

    var_index = pd.Index([f"ENSG000000000{idx:05d}" for idx in range(GENE_N)], name="feature_id")
    var = pd.DataFrame(index=var_index)
    for name, spec in contract["var"].items():
        if name == "index":
            continue
        values = SYMBOLS if name == "feature_name" else [pd.NA] * GENE_N
        var[name] = pd.Series(pd.array(values, dtype=spec["dtype"]), index=var_index)

    values = np.arange(1, CELL_N * GENE_N + 1, dtype=np.float32).reshape(CELL_N, GENE_N)
    values[:, ::4] = 0
    matrix = sparse.csr_matrix(values, dtype=np.float32)
    data = ad.AnnData(X=matrix, obs=obs, var=var)
    data.uns.update(
        schema_id=schema["schema_id"],
        schema_sha256=hashlib.sha256(SCHEMA_PATH.read_bytes()).hexdigest(),
        schema_version=schema["schema_version"],
        source_gse="GSE123456",
        source_format="deterministic test fixture",
        matrix_semantics=semantics,
        feature_id_namespace="Ensembl-like fixture IDs",
        harmonization_notes="fixture only",
        fixture_metadata={"retained_marker": "unchanged"},
    )
    if counts_layer:
        data.layers["counts"] = matrix.copy()
        data.uns["counts_confirmed"] = True
    path.parent.mkdir(parents=True, exist_ok=True)
    data.write_h5ad(path, convert_strings_to_categoricals=False)
    return data


def install_fake_celltypist(
    monkeypatch: pytest.MonkeyPatch,
    *,
    features: set[str] | None = None,
    confidences: tuple[float, ...] | None = None,
    labels: tuple[str | None, ...] | None = None,
    majority_labels: tuple[str | None, ...] | None = None,
):
    calls: list[dict[str, Any]] = []
    model_loads: list[str] = []
    model_features = set(features if features is not None else MODEL_FEATURES)
    confidence_values = confidences or tuple(0.9 if idx % 2 == 0 else 0.2 for idx in range(CELL_N))
    label_values = labels or tuple("Type A" if idx % 2 == 0 else "Type B" for idx in range(CELL_N))

    class FakeModel:
        @staticmethod
        def load(path: str):
            assert Path(path).is_file()
            model_loads.append(path)
            return SimpleNamespace(features=model_features)

    def annotate(filename, model=None, majority_voting=False, over_clustering=None,
                 min_prop=None, mode=None):
        calls.append({
            "adata": filename,
            "model": model,
            "majority_voting": majority_voting,
            "over_clustering": over_clustering,
            "min_prop": min_prop,
            "mode": mode,
        })
        label_frame = pd.DataFrame({"predicted_labels": label_values}, index=filename.obs_names)
        if majority_voting:
            label_frame["over_clustering"] = ["cluster"] * CELL_N
            label_frame["majority_voting"] = list(majority_labels or label_values)
        prob_values = np.zeros((CELL_N, 2), dtype=np.float32)
        for idx, (label, confidence) in enumerate(zip(label_values, confidence_values, strict=True)):
            if label == "Type B":
                prob_values[idx] = [1.0 - confidence, confidence]
            else:
                prob_values[idx] = [confidence, 1.0 - confidence]
        probabilities = pd.DataFrame(prob_values, index=filename.obs_names, columns=["Type A", "Type B"])
        return SimpleNamespace(predicted_labels=label_frame, probability_matrix=probabilities)

    fake = ModuleType("celltypist")
    fake.annotate = annotate
    fake.models = SimpleNamespace(Model=FakeModel)
    fake.__version__ = "1.7.1-test"
    monkeypatch.setitem(sys.modules, "celltypist", fake)
    return calls, model_loads


def make_model(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"mock CellTypist model; loading is faked")
    return path


def invoke(tool, input_path: Path, output_path: Path, model: str, *extra: str,
           capsys: pytest.CaptureFixture[str]):
    options = list(extra)
    if "--min-gene-overlap" not in options:
        options.extend(["--min-gene-overlap", "8"])
    code = tool.main([
        "--input", str(input_path), "--output", str(output_path), "--model", model, *options
    ])
    output = capsys.readouterr().out
    return code, json.loads(output)


def test_rejects_non_contract_input(tmp_path: Path, tool, monkeypatch: pytest.MonkeyPatch,
                                   capsys: pytest.CaptureFixture[str]) -> None:
    install_fake_celltypist(monkeypatch)
    input_path, output_path = tmp_path / "invalid.h5ad", tmp_path / "out.h5ad"
    make_model(tmp_path / "model.pkl")
    make_adata(input_path, invalid_obs=True)

    code, payload = invoke(tool, input_path, output_path, str(tmp_path / "model.pkl"), capsys=capsys)

    assert code == 1
    assert payload["error"]["code"] == "E_INPUT_INVALID"
    assert payload["error"]["details"]["issues"]
    assert not output_path.exists()


def test_rejects_filled_cell_type(tmp_path: Path, tool, monkeypatch: pytest.MonkeyPatch,
                                       capsys: pytest.CaptureFixture[str]) -> None:
    install_fake_celltypist(monkeypatch)
    input_path, output_path = tmp_path / "filled.h5ad", tmp_path / "out.h5ad"
    make_model(tmp_path / "model.pkl")
    make_adata(input_path, filled_cell_type=True)

    code, payload = invoke(tool, input_path, output_path, str(tmp_path / "model.pkl"), capsys=capsys)

    assert code == 1
    assert payload["error"]["code"] == "E_CELL_TYPE_FILLED"
    assert not output_path.exists()


@pytest.mark.parametrize("semantics", ["unknown", "normalized"])
def test_rejects_normalized_semantics(
    tmp_path: Path, tool, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str], semantics: str,
) -> None:
    calls, _ = install_fake_celltypist(monkeypatch)
    input_path, output_path = tmp_path / "semantics.h5ad", tmp_path / "out.h5ad"
    make_model(tmp_path / "model.pkl")
    make_adata(input_path, semantics=semantics)

    code, payload = invoke(tool, input_path, output_path, str(tmp_path / "model.pkl"), capsys=capsys)

    assert code == 1
    assert payload["error"]["code"] == "E_MATRIX_SEMANTICS"
    assert "raw-count evidence is required" in payload["error"]["message"]
    assert calls == []
    assert not output_path.exists()


def test_model_folder_precedence(tmp_path: Path, tool, monkeypatch: pytest.MonkeyPatch,
                              capsys: pytest.CaptureFixture[str]) -> None:
    calls, loads = install_fake_celltypist(monkeypatch)
    input_path = tmp_path / "input.h5ad"
    make_adata(input_path)
    direct_model = make_model(tmp_path / "explicit.pkl")
    model_root = tmp_path / "celltypist"
    env_folder = model_root / "data" / "models"
    named_model = make_model(env_folder / "fixture.pkl")
    monkeypatch.setenv("CELLTYPIST_FOLDER", str(model_root))

    code, payload = invoke(tool, input_path, tmp_path / "explicit-out.h5ad", str(direct_model), capsys=capsys)
    assert code == 0 and payload["model_path"] == str(direct_model.resolve())
    assert Path(loads[-1]) == direct_model.resolve()

    code, payload = invoke(tool, input_path, tmp_path / "named-out.h5ad", "fixture", capsys=capsys)
    assert code == 0 and payload["model_path"] == str(named_model.resolve())
    assert payload["model_folder_used"] == str(env_folder.resolve())

    override = make_model(tmp_path / "override" / "fixture.model.pkl")
    code, payload = invoke(tool, input_path, tmp_path / "override-out.h5ad", "fixture",
                           "--model-folder", str(override.parent), capsys=capsys)
    assert code == 0 and payload["model_path"] == str(override.resolve())

    code, payload = invoke(tool, input_path, tmp_path / "missing-out.h5ad", "missing-model", capsys=capsys)
    assert code == 1 and payload["error"]["code"] == "E_MODEL_MISSING"
    assert str(env_folder.resolve()) in payload["error"]["message"]
    assert calls and loads[-1] == str(override.resolve())


def test_output_annotation_columns_dtypes(tmp_path: Path, tool, monkeypatch: pytest.MonkeyPatch,
                                         capsys: pytest.CaptureFixture[str]) -> None:
    calls, _ = install_fake_celltypist(monkeypatch)
    input_path, output_path = tmp_path / "input.h5ad", tmp_path / "output.h5ad"
    make_model(tmp_path / "model.pkl")
    make_adata(input_path)

    code, payload = invoke(tool, input_path, output_path, str(tmp_path / "model.pkl"), capsys=capsys)

    assert code == 0 and payload["status"] == "success"
    output = ad.read_h5ad(output_path)
    source = ad.read_h5ad(input_path)
    assert list(output.obs.columns) == list(source.obs.columns) + [
        "cell_type_confidence", "cell_type_model", "cell_type_method", "cell_type_status"
    ]
    assert str(output.obs["cell_type"].dtype) == "string"
    assert str(output.obs["cell_type_confidence"].dtype) in {"Float32", "float32"}
    for col in ("cell_type_model", "cell_type_method", "cell_type_status"):
        assert str(output.obs[col].dtype) == "string"
    assert output.obs.index.name == "cell_id"
    assert output.obs["cell_type"].notna().all()
    assert list(calls[0]["adata"].var_names)[:GENE_N] == SYMBOLS
    assert output.obs["cell_type_status"].tolist() == [
        "annotated" if idx % 2 == 0 else "low_confidence" for idx in range(CELL_N)
    ]
    assert payload["n_cells"] == CELL_N and payload["n_annotated"] == CELL_N
    assert payload["n_low_confidence"] == CELL_N // 2


def test_preservation(tmp_path: Path, tool, monkeypatch: pytest.MonkeyPatch,
                     capsys: pytest.CaptureFixture[str]) -> None:
    install_fake_celltypist(monkeypatch)
    input_path, output_path = tmp_path / "input.h5ad", tmp_path / "output.h5ad"
    model = make_model(tmp_path / "model.pkl")
    make_adata(input_path)
    original = ad.read_h5ad(input_path)
    original_x = original.X.copy()
    original_counts = original.layers["counts"].copy()
    original_obs = original.obs.copy(deep=True)
    original_var = original.var.copy(deep=True)
    original_uns = dict(original.uns)
    input_hash = hashlib.sha256(input_path.read_bytes()).hexdigest()

    code, _payload = invoke(tool, input_path, output_path, str(model), capsys=capsys)

    output = ad.read_h5ad(output_path)
    assert code == 0
    np.testing.assert_array_equal(output.X.data, original_x.data)
    np.testing.assert_array_equal(output.layers["counts"].data, original_counts.data)
    pd.testing.assert_frame_equal(output.obs.loc[:, original_obs.columns.difference(["cell_type"])],
                                  original_obs.loc[:, original_obs.columns.difference(["cell_type"])])
    pd.testing.assert_frame_equal(output.var, original_var)
    for key, value in original_uns.items():
        assert output.uns[key] == value
    assert output.uns["cell_annotation"]["input_sha256"] == input_hash
    assert output.uns["cell_annotation"]["model_file"] == str(model.resolve())
    assert output.uns["cell_annotation"]["gene_overlap"] == 8
    assert output.uns["fixture_metadata"]["retained_marker"] == "unchanged"


def test_counts_layer_is_preferred_as_matrix_source(tmp_path: Path, tool, monkeypatch: pytest.MonkeyPatch,
                                                  capsys: pytest.CaptureFixture[str]) -> None:
    calls, _ = install_fake_celltypist(monkeypatch)
    input_path, output_path = tmp_path / "input.h5ad", tmp_path / "output.h5ad"
    make_model(tmp_path / "model.pkl")
    make_adata(input_path)
    loaded = ad.read_h5ad(input_path)
    loaded.X = sparse.csr_matrix(np.full((CELL_N, GENE_N), 2, dtype=np.float32))
    loaded.layers["counts"] = sparse.csr_matrix(np.full((CELL_N, GENE_N), 5, dtype=np.float32))
    loaded.write_h5ad(input_path, convert_strings_to_categoricals=False)

    code, _ = invoke(tool, input_path, output_path, str(tmp_path / "model.pkl"), capsys=capsys)

    assert code == 0
    row_sums = np.asarray(np.expm1(calls[0]["adata"].X).sum(axis=1)).ravel()
    np.testing.assert_allclose(row_sums, np.full(CELL_N, 10000), rtol=1e-5)
    np.testing.assert_allclose(calls[0]["adata"].X[0, 0], np.log1p(10000 / GENE_N), rtol=1e-5)


def test_output_validation_failure_cleans_temporary_file(
    tmp_path: Path, tool, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    install_fake_celltypist(monkeypatch)
    input_path, output_path = tmp_path / "input.h5ad", tmp_path / "output.h5ad"
    make_model(tmp_path / "model.pkl")
    make_adata(input_path)
    monkeypatch.setattr(tool, "_structural_issues", lambda *args, **kwargs: ["injected invalid output"] )

    code, payload = invoke(tool, input_path, output_path, str(tmp_path / "model.pkl"), capsys=capsys)

    assert code == 1 and payload["error"]["code"] == "E_OUTPUT_INVALID"
    assert payload["error"]["details"]["issues"] == ["injected invalid output"]
    assert not output_path.exists()
    assert list(tmp_path.glob("output.h5ad.tmp-*")) == []


def test_separate_output_file(tmp_path: Path, tool, monkeypatch: pytest.MonkeyPatch,
                             capsys: pytest.CaptureFixture[str]) -> None:
    install_fake_celltypist(monkeypatch)
    input_path, output_path = tmp_path / "input.h5ad", tmp_path / "output.h5ad"
    make_model(tmp_path / "model.pkl")
    make_adata(input_path)
    before = hashlib.sha256(input_path.read_bytes()).hexdigest()

    code, _ = invoke(tool, input_path, output_path, str(tmp_path / "model.pkl"), capsys=capsys)

    assert code == 0 and output_path != input_path
    assert hashlib.sha256(input_path.read_bytes()).hexdigest() == before
    assert list(tmp_path.glob("output.h5ad.tmp-*")) == []


def test_confidence_threshold(tmp_path: Path, tool, monkeypatch: pytest.MonkeyPatch,
                              capsys: pytest.CaptureFixture[str]) -> None:
    install_fake_celltypist(monkeypatch)
    input_path = tmp_path / "input.h5ad"
    make_model(tmp_path / "model.pkl")
    make_adata(input_path)

    code, payload = invoke(tool, input_path, tmp_path / "threshold.h5ad", str(tmp_path / "model.pkl"),
                           "--confidence-threshold", "0.5", capsys=capsys)
    assert code == 0 and payload["n_low_confidence"] == CELL_N // 2
    assert ad.read_h5ad(tmp_path / "threshold.h5ad").obs["cell_type"].notna().all()

    code, payload = invoke(tool, input_path, tmp_path / "zero.h5ad", str(tmp_path / "model.pkl"),
                           "--confidence-threshold", "0.0", capsys=capsys)
    assert code == 0 and payload["n_low_confidence"] == 0


def test_gene_overlap_gate(tmp_path: Path, tool, monkeypatch: pytest.MonkeyPatch,
                               capsys: pytest.CaptureFixture[str]) -> None:
    install_fake_celltypist(monkeypatch, features={"not-a-gene"})
    input_path, output_path = tmp_path / "input.h5ad", tmp_path / "output.h5ad"
    make_model(tmp_path / "model.pkl")
    make_adata(input_path)

    code, payload = invoke(tool, input_path, output_path, str(tmp_path / "model.pkl"),
                           "--min-gene-overlap", "2", capsys=capsys)

    assert code == 1 and payload["error"]["code"] == "E_GENE_OVERLAP"
    assert payload["error"]["details"]["n_model_features"] == 1
    assert payload["error"]["details"]["overlap"] == 0
    assert payload["error"]["details"]["gene_space"] == "symbols"
    assert payload["error"]["details"]["top_5_sample_symbols"] == SYMBOLS[:5]
    assert not output_path.exists()


def test_celltypist_unavailable(tmp_path: Path, tool, monkeypatch: pytest.MonkeyPatch,
                               capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setitem(sys.modules, "celltypist", None)
    input_path, output_path = tmp_path / "input.h5ad", tmp_path / "output.h5ad"
    make_model(tmp_path / "model.pkl")
    make_adata(input_path)

    code, payload = invoke(tool, input_path, output_path, str(tmp_path / "model.pkl"), capsys=capsys)

    assert code == 1 and payload["status"] == "error"
    assert payload["error"]["code"] == "E_CELLYPIST_MISSING"
    assert "uv sync --group annotation" in payload["error"]["message"]
    assert "model downloads are NOT performed" in payload["error"]["message"]
    assert not output_path.exists()


def test_output_exists_requires_force(tmp_path: Path, tool, monkeypatch: pytest.MonkeyPatch,
                                     capsys: pytest.CaptureFixture[str]) -> None:
    install_fake_celltypist(monkeypatch)
    input_path, output_path = tmp_path / "input.h5ad", tmp_path / "output.h5ad"
    make_model(tmp_path / "model.pkl")
    make_adata(input_path)
    output_path.write_bytes(b"existing output")

    code, payload = invoke(tool, input_path, output_path, str(tmp_path / "model.pkl"), capsys=capsys)
    assert code == 1 and payload["error"]["code"] == "E_OUTPUT_EXISTS"
    assert output_path.read_bytes() == b"existing output"

    code, payload = invoke(tool, input_path, output_path, str(tmp_path / "model.pkl"),
                           "--force", capsys=capsys)
    assert code == 0 and payload["status"] == "success"
    assert ad.read_h5ad(output_path).n_obs == CELL_N


def test_majority_voting_plumbing(tmp_path: Path, tool, monkeypatch: pytest.MonkeyPatch,
                                 capsys: pytest.CaptureFixture[str]) -> None:
    majority = tuple("Major A" if idx % 2 == 0 else "Major B" for idx in range(CELL_N))
    calls, _ = install_fake_celltypist(monkeypatch, majority_labels=majority)
    input_path, output_path = tmp_path / "input.h5ad", tmp_path / "output.h5ad"
    make_model(tmp_path / "model.pkl")
    make_adata(input_path)

    code, payload = invoke(tool, input_path, output_path, str(tmp_path / "model.pkl"),
                           "--majority-voting", "--over-clustering-column", "tissue", capsys=capsys)

    output = ad.read_h5ad(output_path)
    assert code == 0 and calls[0]["majority_voting"] is True
    assert calls[0]["mode"] == "best match" and calls[0]["min_prop"] == tool.MIN_PROP
    assert calls[0]["over_clustering"].tolist() == ["fixture tissue"] * CELL_N
    assert output.obs["cell_type"].tolist() == list(majority)
    assert set(output.obs["cell_type_method"]) == {"celltypist_majority_voting"}
    assert payload["majority_voting"] is True

    code, payload = invoke(tool, input_path, tmp_path / "missing-oc.h5ad", str(tmp_path / "model.pkl"),
                           "--majority-voting", "--over-clustering-column", "absent", capsys=capsys)
    assert code == 1 and payload["error"]["code"] == "E_OVER_CLUSTERING_COLUMN"


def test_annotation_missing_labels_are_counted(tmp_path: Path, tool, monkeypatch: pytest.MonkeyPatch,
                                              capsys: pytest.CaptureFixture[str]) -> None:
    labels = tuple(None if idx == 0 else ("Type A" if idx % 2 == 0 else "Type B") for idx in range(CELL_N))
    install_fake_celltypist(monkeypatch, labels=labels)
    input_path, output_path = tmp_path / "input.h5ad", tmp_path / "output.h5ad"
    make_model(tmp_path / "model.pkl")
    make_adata(input_path)

    code, payload = invoke(tool, input_path, output_path, str(tmp_path / "model.pkl"), capsys=capsys)

    output = ad.read_h5ad(output_path)
    assert code == 0 and payload["n_annotated"] == CELL_N - 1
    assert output.obs.iloc[0]["cell_type_status"] == "annotation_missing"
    assert pd.isna(output.obs.iloc[0]["cell_type"])


def test_over_clustering_column_requires_majority_usage_error(
    tmp_path: Path, tool, capsys: pytest.CaptureFixture[str]
) -> None:
    code = tool.main(["--input", str(tmp_path / "input.h5ad"), "--output",
                      str(tmp_path / "output.h5ad"), "--model", "model",
                      "--over-clustering-column", "tissue"])
    payload = json.loads(capsys.readouterr().out)
    assert code == 2 and payload["error"]["code"] == "E_USAGE"


def test_schema_flag(tmp_path: Path, tool, monkeypatch: pytest.MonkeyPatch,
                    capsys: pytest.CaptureFixture[str]) -> None:
    install_fake_celltypist(monkeypatch)
    input_path, output_path = tmp_path / "input.h5ad", tmp_path / "output.h5ad"
    make_model(tmp_path / "model.pkl")
    make_adata(input_path)

    code, payload = invoke(tool, input_path, output_path, str(tmp_path / "model.pkl"),
                           "--schema", str(SCHEMA_PATH), capsys=capsys)

    assert code == 0 and payload["status"] == "success"


def test_cli_help_parses_without_celltypist() -> None:
    result = subprocess.run(
        [str(ROOT / ".venv" / "bin" / "python"), str(TOOL), "--help"],
        cwd=ROOT, text=True, capture_output=True, check=False,
    )
    assert result.returncode == 0
    for flag in (
        "--input", "--output", "--model", "--model-folder", "--confidence-threshold",
        "--majority-voting", "--over-clustering-column", "--min-gene-overlap", "--force",
        "--schema", "--report", "--pretty", "--verbose", "--list-models",
        "--mask-low-confidence", "--overwrite",
    ):
        assert flag in result.stdout


def test_report_file_written(tmp_path: Path, tool, monkeypatch: pytest.MonkeyPatch,
                     capsys: pytest.CaptureFixture[str]) -> None:
    install_fake_celltypist(monkeypatch)
    input_path, output_path, report_path = (tmp_path / "input.h5ad", tmp_path / "output.h5ad",
                                           tmp_path / "reports" / "result.json")
    make_model(tmp_path / "model.pkl")
    make_adata(input_path)

    code, payload = invoke(tool, input_path, output_path, str(tmp_path / "model.pkl"),
                           "--report", str(report_path), capsys=capsys)

    assert code == 0
    assert json.loads(report_path.read_text(encoding="utf-8")) == payload


def test_mask_low_confidence_blanks_cells(tmp_path: Path, tool, monkeypatch: pytest.MonkeyPatch,
                                          capsys: pytest.CaptureFixture[str]) -> None:
    install_fake_celltypist(monkeypatch)
    input_path, output_path = tmp_path / "input.h5ad", tmp_path / "output.h5ad"
    make_model(tmp_path / "model.pkl")
    make_adata(input_path)

    code, payload = invoke(tool, input_path, output_path, str(tmp_path / "model.pkl"),
                           "--mask-low-confidence", capsys=capsys)

    output = ad.read_h5ad(output_path)
    assert code == 0 and payload["n_low_confidence"] == CELL_N // 2
    statuses = output.obs["cell_type_status"].tolist()
    assert output.obs["cell_type"].isna().tolist() == [st == "low_confidence" for st in statuses]
    annotated_ids = [f"cell-{i}" for i, st in enumerate(statuses) if st == "annotated"]
    assert output.obs.loc[annotated_ids, "cell_type"].notna().all()


def test_already_annotated_skips_repeat_work(tmp_path: Path, tool, monkeypatch: pytest.MonkeyPatch,
                                             capsys: pytest.CaptureFixture[str]) -> None:
    install_fake_celltypist(monkeypatch)
    input_path, output_path = tmp_path / "input.h5ad", tmp_path / "output.h5ad"
    make_model(tmp_path / "model.pkl")
    make_adata(input_path)

    code, payload = invoke(tool, input_path, output_path, str(tmp_path / "model.pkl"), capsys=capsys)
    assert code == 0 and payload["status"] == "success"
    output_hash = hashlib.sha256(output_path.read_bytes()).hexdigest()

    code, payload = invoke(tool, input_path, output_path, str(tmp_path / "model.pkl"), capsys=capsys)
    assert code == 0 and payload["status"] == "already_annotated"
    assert payload["input_sha256"]
    assert hashlib.sha256(output_path.read_bytes()).hexdigest() == output_hash

    # stale output (input bytes changed) must require --force
    second_input = tmp_path / "input2.h5ad"
    make_adata(second_input, counts_layer=False)
    code, payload = invoke(tool, second_input, output_path, str(tmp_path / "model.pkl"), capsys=capsys)
    assert code == 1 and payload["error"]["code"] == "E_OUTPUT_EXISTS"

    code, payload = invoke(tool, second_input, output_path, str(tmp_path / "model.pkl"),
                           "--force", capsys=capsys)
    assert code == 0 and payload["status"] == "success"


def test_garbage_output_requires_force(tmp_path: Path, tool, monkeypatch: pytest.MonkeyPatch,
                                       capsys: pytest.CaptureFixture[str]) -> None:
    install_fake_celltypist(monkeypatch)
    input_path, output_path = tmp_path / "input.h5ad", tmp_path / "out.h5ad"
    make_model(tmp_path / "model.pkl")
    make_adata(input_path)
    output_path.write_bytes(b"not an h5ad")

    code, payload = invoke(tool, input_path, output_path, str(tmp_path / "model.pkl"), capsys=capsys)
    assert code == 1 and payload["error"]["code"] == "E_OUTPUT_EXISTS"
    assert output_path.read_bytes() == b"not an h5ad"
