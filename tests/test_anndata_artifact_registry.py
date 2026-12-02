"""Schema, loader and reconciliation tests for the AnnData artifact registry."""
from __future__ import annotations

import gzip
import hashlib
import importlib.util
import json
import re
import sys
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

import anndata as ad
import duckdb
import h5py
import numpy as np
import pandas as pd
import pytest
from scipy import sparse

ROOT = Path(__file__).resolve().parents[1]
TOOL_DIR = ROOT / ".agents" / "tools" / "sc_dataset"
AGENTS_DIR = ROOT / ".agents"
SCHEMA = ROOT / "data" / "schema.sql"
ANN_SCHEMA = ROOT / "data" / "anndata_schema.json"
MIGRATION = TOOL_DIR / "migrations" / "2026-12-01-anndata-artifact-registry.sql"
sys.path.insert(0, str(TOOL_DIR))
sys.path.insert(0, str(AGENTS_DIR))
spec = importlib.util.spec_from_file_location("geo_anndata_load_registry", TOOL_DIR / "geo_anndata_load.py")
loader = importlib.util.module_from_spec(spec)
assert spec.loader is not None
spec.loader.exec_module(loader)

GSE = "GSE990001"
GSM = "GSM990001"
MATRIX = "%%MatrixMarket matrix coordinate integer general\n3 2 3\n1 1 1\n2 1 2\n3 2 5\n"


def _artifact(con: duckdb.DuckDBPyConnection, path: str, *, run_id: str = "r1", gsm: str = GSM,
              kind: str = "expression", adapter: str = "tenx_mtx", version: str | None = "digest",
              status: str = "valid", artifact_id: str | None = None) -> None:
    now = datetime.now()
    con.execute("""INSERT INTO geo_anndata_artifacts
        (artifact_id,run_id,gsm_id,output_path,artifact_kind,adapter_name,adapter_version,
         validation_status,schema_version,schema_sha256,checksum_sha256,n_obs,n_vars,created_at,validated_at)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        [artifact_id or str(uuid.uuid4()), run_id, gsm, path, kind, adapter, version, status,
         "1.1", "schema-hash", "file-hash", 2, 3, now, now if status == "valid" else None])


@pytest.fixture()
def db(tmp_path: Path) -> duckdb.DuckDBPyConnection:
    path = tmp_path / "artifacts.duckdb"
    con = duckdb.connect(str(path))
    con.execute(SCHEMA.read_text())
    con.execute("INSERT INTO geo_datasets (gse_id) VALUES (?)", [GSE])
    con.execute("INSERT INTO geo_samples (gsm_id,gse_id) VALUES (?,?)", [GSM, GSE])
    _seed_run(con)
    yield con
    con.close()


def _seed_run(con: duckdb.DuckDBPyConnection, run_id: str = "r1", gsm: str = GSM,
              output_path: str | None = None, status: str = "success", adapter: str = "tenx_mtx") -> None:
    con.execute("""INSERT INTO geo_anndata_import_runs
        (run_id,gse_id,schema_id,schema_version,schema_sha256,status,iteration_count,max_iterations,output_directory,started_at)
        VALUES (?,?,'hermes.geo.anndata','1.1','schema-hash','success',1,10,'data/anndata',now())""", [run_id, GSE])
    con.execute("""INSERT INTO geo_anndata_import_samples
        (run_id,gsm_id,status,adapter_name,output_path,n_obs,n_vars,updated_at)
        VALUES (?,?,?,?,?,2,3,now())""", [run_id, gsm, status, adapter, output_path,])


def _ddl(text: str) -> str:
    match = re.search(r"CREATE TABLE IF NOT EXISTS geo_anndata_artifacts\s*\(.*?\);", text, re.DOTALL)
    assert match, "artifact DDL is missing"
    return match.group(0)


def _triplet(root: Path, gsm: str = GSM) -> None:
    root.mkdir(parents=True, exist_ok=True)
    (root / f"{gsm}_P1_matrix.mtx.gz").write_bytes(gzip.compress(MATRIX.encode()))
    (root / f"{gsm}_P1_barcodes.tsv.gz").write_bytes(gzip.compress(b"AAAC-1\nTTTG-1\n"))
    (root / f"{gsm}_P1_features.tsv.gz").write_bytes(gzip.compress(
        b"ENSG000001\tGene A\tGene Expression\nENSG000002\tGene B\tGene Expression\nENSG000003\tGene C\tGene Expression\n"))


def _loader_setup(tmp_path: Path, *, drop_artifact_table: bool = False):
    db_path = tmp_path / "data" / "geo.duckdb"
    db_path.parent.mkdir(parents=True)
    with duckdb.connect(str(db_path)) as con:
        con.execute(SCHEMA.read_text())
        con.execute("INSERT INTO geo_datasets (gse_id) VALUES (?)", [GSE])
        con.execute("INSERT INTO geo_qualification (gse_id,qualification) VALUES (?,'include')", [GSE])
        con.execute("INSERT INTO geo_samples (gsm_id,gse_id,organism) VALUES (?,?, 'Homo sapiens')", [GSM, GSE])
        con.execute("INSERT INTO geo_sample_qualification (gsm_id,qualification) VALUES (?,'include')", [GSM])
        if drop_artifact_table:
            con.execute("DROP TABLE geo_anndata_artifacts")
    downloads = tmp_path / "downloads"
    dataset = downloads / GSE
    supp = dataset / "supplementary"
    _triplet(supp)
    paths = sorted(supp.iterdir())
    files = [{"relative_path": p.name, "format_guess": "matrix_market", "sha256": hashlib.sha256(p.read_bytes()).hexdigest()} for p in paths]
    (dataset / "manifest.json").write_text(json.dumps({"gse_id": GSE, "files": []}))
    (dataset / "format_report.json").write_text(json.dumps({"gse_id": GSE, "files": files,
        "10x_candidate_groups": [{"complete_standard_10x_triplet": True}]}))
    args = type("Args", (), {"gse": GSE, "db": db_path, "download_root": downloads,
        "output_root": tmp_path / "data" / "anndata", "schema": ANN_SCHEMA, "run_id": None,
        "max_iterations": 10, "adapter": None, "pretty": False})()
    return db_path, args


def _frame(schema: dict[str, Any], gse: str = GSE) -> ad.AnnData:
    contract = schema["anndata_contract"]
    obs = pd.DataFrame(index=pd.Index([f"{GSM}:cell1"], name="cell_id"))
    for name, field in contract["obs"].items():
        if name != "index":
            value = [GSM] if name == "sample_id" else [gse] if name == "source_accession" else [pd.NA]
            obs[name] = pd.Series(value, index=obs.index, dtype=field["dtype"])
    var = pd.DataFrame(index=pd.Index(["gene1"], name="feature_id"))
    for name, field in contract["var"].items():
        if name != "index":
            var[name] = pd.Series([pd.NA], index=var.index, dtype=field["dtype"])
    result = ad.AnnData(X=sparse.csr_matrix(np.array([[1]], dtype=np.float32)), obs=obs, var=var)
    result.uns.update(schema_version=schema["schema_version"], schema_id=schema["schema_id"],
        schema_sha256=hashlib.sha256(ANN_SCHEMA.read_bytes()).hexdigest(), source_gse=gse,
        source_format="test", matrix_semantics="unknown", feature_id_namespace="unknown",
        harmonization_notes="test")
    return result


def _seed_backfill_db(tmp_path: Path, files: dict[str, str | None], adapters: dict[str, str] | None = None):
    db_path = tmp_path / "data" / "geo.duckdb"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with duckdb.connect(str(db_path)) as con:
        con.execute(SCHEMA.read_text())
        con.execute("INSERT INTO geo_datasets (gse_id) VALUES (?)", [GSE])
        for gsm, rel_path in files.items():
            con.execute("INSERT INTO geo_samples (gsm_id,gse_id) VALUES (?,?)", [gsm, GSE])
            run_id = "run-" + gsm
            con.execute("""INSERT INTO geo_anndata_import_runs
                (run_id,gse_id,schema_id,schema_version,schema_sha256,status,iteration_count,max_iterations,output_directory,started_at)
                VALUES (?,?,'hermes.geo.anndata','1.1','registry-sha','success',1,10,'data/anndata',now())""", [run_id, GSE])
            con.execute("""INSERT INTO geo_anndata_import_samples
                (run_id,gsm_id,status,adapter_name,output_path,n_obs,n_vars,updated_at)
                VALUES (?,?,'success',?,?,1,1,now())""", [run_id, gsm, (adapters or {}).get(gsm, "adapter_x"), rel_path])
    return db_path


def _h5ad(path: Path, *, gse: str = GSE) -> None:
    schema, _ = loader.load_schema(ANN_SCHEMA)
    path.parent.mkdir(parents=True, exist_ok=True)
    loader._write_sample(_frame(schema, gse), path, schema)


def test_multiple_artifacts_per_gsm_are_distinct_rows(db) -> None:
    _artifact(db, "data/anndata/GSE990001/GSM990001.h5ad")
    _artifact(db, "data/anndata/GSE990001/GSM990001_hto.h5ad", kind="hto_partition")
    rows = db.execute("SELECT output_path,adapter_name,artifact_kind,validation_status FROM geo_anndata_artifacts ORDER BY output_path").fetchall()
    assert len(rows) == 2 and all(row[0].startswith("data/") for row in rows)


def test_duplicate_run_gsm_path_is_refused(db) -> None:
    path = "data/anndata/GSE990001/GSM990001.h5ad"
    _artifact(db, path)
    with pytest.raises(duckdb.ConstraintException):
        _artifact(db, path)


def test_validation_status_vocabulary_is_enforced(db) -> None:
    with pytest.raises(duckdb.ConstraintException, match="CHECK"):
        _artifact(db, "data/anndata/invalid.h5ad", status="probably-fine")


def test_foreign_keys_reference_runs_and_samples(db) -> None:
    with pytest.raises(duckdb.ConstraintException):
        _artifact(db, "bad-run.h5ad", run_id="r-ghost")
    with pytest.raises(duckdb.ConstraintException):
        _artifact(db, "bad-gsm.h5ad", gsm="GSM-ghost")


def test_same_path_across_runs_allowed(db) -> None:
    _seed_run(db, run_id="r2")
    path = "data/anndata/GSE990001/GSM990001.h5ad"
    _artifact(db, path)
    _artifact(db, path, run_id="r2")
    assert db.execute("SELECT COUNT(*) FROM geo_anndata_artifacts").fetchone()[0] == 2


def test_schema_artifact_ddl_matches_migration() -> None:
    assert _ddl(SCHEMA.read_text()) == _ddl(MIGRATION.read_text())


def test_loader_registers_artifact_on_success(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db_path, args = _loader_setup(tmp_path, drop_artifact_table=True)
    monkeypatch.chdir(tmp_path)
    args.output_root = Path("data/anndata")
    result = loader.run(args)
    assert result["status"] == "success"
    with duckdb.connect(str(db_path), read_only=True) as con:
        row = con.execute("""SELECT artifact_id,run_id,gsm_id,output_path,artifact_kind,adapter_name,
            adapter_version,validation_status,schema_version,schema_sha256,checksum_sha256,n_obs,n_vars,validated_at
            FROM geo_anndata_artifacts""").fetchone()
    path = tmp_path / row[3]
    assert row[0] and row[1] == result["run_id"] and row[2] == GSM
    assert row[3] == f"data/anndata/{GSE}/{GSM}.h5ad"
    assert row[4] == "expression" and row[5] == "tenx_matrix_market"
    attempt = result["attempts"][0]
    assert row[6] == loader._adapter_digest(attempt["adapter_path"])
    assert row[7] == "valid" and row[8] == "1.1" and row[9]
    assert row[10] == hashlib.sha256(path.read_bytes()).hexdigest()
    assert row[11:13] == (2, 3) and row[13] is not None


def test_one_gsm_many_artifacts(db) -> None:
    _artifact(db, "data/anndata/GSE990001/GSM990001.h5ad", kind="gex_partition")
    _artifact(db, "data/anndata/GSE990001/GSM990001_hto.h5ad", kind="hto_partition")
    assert db.execute("SELECT COUNT(*) FROM geo_anndata_artifacts WHERE run_id='r1' AND gsm_id=?", [GSM]).fetchone()[0] == 2


def test_different_adapters_tracked(db) -> None:
    _artifact(db, "a.h5ad", adapter="dense_gene_cell", version="dense-digest")
    _artifact(db, "b.h5ad", adapter="tenx_matrix_market", version="tenx-digest")
    rows = db.execute("SELECT adapter_name,adapter_version FROM geo_anndata_artifacts ORDER BY adapter_name").fetchall()
    assert rows == [("dense_gene_cell", "dense-digest"), ("tenx_matrix_market", "tenx-digest")]


def test_artifact_kind_uses_format_and_partition_evidence() -> None:
    assert loader._artifact_kind("typed_10x_hdf5_partition", "Gene Expression", "tenx_hdf5") == "gex_partition"
    assert loader._artifact_kind("typed_matrix_market_partition", "Antibody Capture", "tenx_matrix_market") == "hto_partition"
    assert loader._artifact_kind("h5ad", None, "h5ad_passthrough") == "passthrough"
    assert loader._artifact_kind("dense_gene_by_cell_delimited", None, "dense_gene_cell") == "dense"
    assert loader._artifact_kind("matrix_market_expression_matrix", None, "tenx_matrix_market") == "expression"
    assert loader._artifact_kind("unsubstantiated", None, "other") == "unknown"


def test_backfill_validates_and_marks_only_true_files(tmp_path: Path) -> None:
    valid, invalid = "GSM990011", "GSM990012"
    db_path = _seed_backfill_db(tmp_path, {valid: f"data/anndata/{GSE}/{valid}.h5ad", invalid: f"data/anndata/{GSE}/{invalid}.h5ad"})
    root = tmp_path / "data" / "anndata" / GSE
    _h5ad(root / f"{valid}.h5ad")
    _h5ad(root / f"{invalid}.h5ad")
    with h5py.File(root / f"{invalid}.h5ad", "a") as handle:
        del handle["obs"]["assay"]
    result = loader.backfill_artifacts(db_path, None, ANN_SCHEMA)
    with duckdb.connect(str(db_path), read_only=True) as con:
        rows = con.execute("SELECT gsm_id,validation_status,checksum_sha256,validated_at FROM geo_anndata_artifacts ORDER BY gsm_id").fetchall()
    assert result["valid"] == 1 and result["invalid"] == 1
    with duckdb.connect(str(db_path), read_only=True) as con:
        adapter_version = con.execute("SELECT adapter_version FROM geo_anndata_artifacts WHERE gsm_id=?", [valid]).fetchone()[0]
    assert adapter_version is None, "current adapter source cannot establish historical run version"
    assert rows[0][1] == "valid" and rows[0][2] == hashlib.sha256((root / f"{valid}.h5ad").read_bytes()).hexdigest() and rows[0][3]
    assert rows[1][1] == "invalid" and rows[1][2] and rows[1][3] is None


def test_backfill_missing_file_no_row(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    gsm = "GSM990021"
    db_path = _seed_backfill_db(tmp_path, {gsm: f"data/anndata/{GSE}/{gsm}.h5ad"})
    result = loader.backfill_artifacts(db_path, None, ANN_SCHEMA)
    with duckdb.connect(str(db_path), read_only=True) as con:
        count = con.execute("SELECT COUNT(*) FROM geo_anndata_artifacts WHERE gsm_id=?", [gsm]).fetchone()[0]
    assert count == 0 and result["missing"] == 1
    assert any(issue["code"] == "missing_file" and issue["gsm_id"] == gsm for issue in result["issues"])
    assert result["exit_code"] == 1
    exit_code = loader.main(["--backfill-artifacts", "--db", str(db_path), "--schema", str(ANN_SCHEMA)])
    payload = json.loads(capsys.readouterr().out)
    assert exit_code == 1 and payload["tool"] == "geo_anndata_load"
    assert payload["backfill"]["missing"] == 1 and payload["backfill"]["issues"]


def test_backfill_idempotent(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    gsm = "GSM990031"
    db_path = _seed_backfill_db(tmp_path, {gsm: f"data/anndata/{GSE}/{gsm}.h5ad"})
    _h5ad(tmp_path / "data" / "anndata" / GSE / f"{gsm}.h5ad")
    first_result = loader.backfill_artifacts(db_path, None, ANN_SCHEMA)
    assert first_result["exit_code"] == 0
    cli_code = loader.main(["--backfill-artifacts", "--db", str(db_path), "--schema", str(ANN_SCHEMA)])
    payload = json.loads(capsys.readouterr().out)
    assert cli_code == 0 and payload["backfill"]["exit_code"] == 0
    with duckdb.connect(str(db_path), read_only=True) as con:
        original = con.execute("SELECT COUNT(*),MIN(artifact_id) FROM geo_anndata_artifacts WHERE gsm_id=?", [gsm]).fetchone()
    loader.backfill_artifacts(db_path, None, ANN_SCHEMA)
    with duckdb.connect(str(db_path), read_only=True) as con:
        repeated = con.execute("SELECT COUNT(*),MIN(artifact_id) FROM geo_anndata_artifacts WHERE gsm_id=?", [gsm]).fetchone()
    assert repeated == original == (1, original[1])


def test_reimport_same_artifact_upserts_no_dup(db) -> None:
    register = loader._upsert_artifact
    path = "data/anndata/GSE990001/GSM990001.h5ad"
    row = {"artifact_id": str(uuid.uuid4()), "run_id": "r1", "gsm_id": GSM, "output_path": path,
        "artifact_kind": "expression", "adapter_name": "adapter_a", "adapter_version": "v1",
        "validation_status": "valid", "schema_version": "1.1", "schema_sha256": "sha",
        "checksum_sha256": "first", "n_obs": 2, "n_vars": 3,
        "created_at": datetime(2026, 1, 1), "validated_at": datetime(2026, 1, 1)}
    register(db, row)
    first_id = db.execute("SELECT artifact_id FROM geo_anndata_artifacts").fetchone()[0]
    row.update(artifact_id=str(uuid.uuid4()), checksum_sha256="second", validated_at=datetime(2026, 2, 1), created_at=datetime(2026, 2, 1))
    register(db, row)
    result = db.execute("SELECT artifact_id,checksum_sha256,validated_at FROM geo_anndata_artifacts").fetchone()
    count = db.execute("SELECT COUNT(*) FROM geo_anndata_artifacts").fetchone()[0]
    assert count == 1 and result[0] == first_id and result[1] == "second" and result[2] == datetime(2026, 2, 1)


def test_artifact_fk_integrity(db) -> None:
    with pytest.raises(duckdb.ConstraintException):
        _artifact(db, "unknown-run.h5ad", run_id="no-such-run")
    with pytest.raises(duckdb.ConstraintException):
        _artifact(db, "unknown-gsm.h5ad", gsm="GSM-no-such-sample")


def _partitioned_h5ad(path: Path, partition: str, gsm: str = GSM) -> None:
    schema, _ = loader.load_schema(ANN_SCHEMA)
    frame = _frame(schema)
    frame.uns["harmonization_notes"] = (
        f"Loaded without normalization. Applied typed partition {partition}; cells are shared.")
    frame.uns["source_format"] = {"file": "lib_1_matrix.mtx.gz", "format": "10x Matrix Market",
                                  "feature_partition": partition}
    path.parent.mkdir(parents=True, exist_ok=True)
    loader._write_sample(frame, path, schema)


def test_backfill_derives_kind_and_version_from_file_evidence(tmp_path) -> None:
    """FILE-embedded evidence (uns.source_format.feature_partition) proves the
    partition; an attempts.adapter_path whose mtime is not newer than the sample
    row proves the adapter revision -> artifact_kind + adapter_version are set."""
    import os
    import time
    rel = f"data/anndata/{GSE}/{GSM}.h5ad"
    db_path = _seed_backfill_db(tmp_path, {GSM: rel}, adapters={GSM: "tenx_matrix_market"})
    _partitioned_h5ad(tmp_path / "data" / "anndata" / GSE / f"{GSM}.h5ad", "Gene Expression")
    adapter_file = tmp_path / "tenx_module.py"
    adapter_file.write_text("ADAPTER = None\n", encoding="utf-8")
    old = time.time() - 3600
    os.utime(adapter_file, (old, old))
    with duckdb.connect(str(db_path)) as con:
        con.execute(f"""INSERT INTO geo_anndata_import_attempts
            (run_id,iteration_number,source_relative_path,gsm_id,adapter_name,status,adapter_path,started_at)
            VALUES ('run-{GSM}',1,'lib_1_matrix.mtx.gz','{GSM}','tenx_matrix_market','success',?,now())"""
            , [str(adapter_file)])
    result = loader.backfill_artifacts(db_path, [GSE], ANN_SCHEMA)
    assert result["valid"] == 1, result
    with duckdb.connect(str(db_path), read_only=True) as con:
        kind, version = con.execute(
            "SELECT artifact_kind, adapter_version FROM geo_anndata_artifacts").fetchone()
    expected = hashlib.sha256(adapter_file.read_bytes()).hexdigest()
    assert kind == "gex_partition", (kind,)
    assert version == expected, (version, expected)


def test_backfill_keeps_evidence_fields_conservative(tmp_path) -> None:
    """No partition evidence in the file -> kind stays 'unknown'; adapter file
    newer than the sample row -> adapter_version must remain NULL (never assume
    the current revision was the one that ran)."""
    import os
    import time
    rel = f"data/anndata/{GSE}/{GSM}.h5ad"
    db_path = _seed_backfill_db(tmp_path, {GSM: rel}, adapters={GSM: "tenx_matrix_market"})
    _h5ad(tmp_path / "data" / "anndata" / GSE / f"{GSM}.h5ad")  # plain fixture, no partition uns
    adapter_file = tmp_path / "tenx_module.py"
    adapter_file.write_text("ADAPTER = None\n", encoding="utf-8")
    with duckdb.connect(str(db_path)) as con:
        con.execute("""INSERT INTO geo_samples (gsm_id,gse_id) SELECT ? , ? WHERE NOT EXISTS
            (SELECT 1 FROM geo_samples WHERE gsm_id=?)""", [GSM, GSE, GSM])
    with duckdb.connect(str(db_path)) as con:
        con.execute(f"""INSERT INTO geo_anndata_import_attempts
            (run_id,iteration_number,source_relative_path,gsm_id,adapter_name,status,adapter_path,started_at)
            VALUES ('run-{GSM}',1,'lib_1_matrix.mtx.gz','{GSM}','tenx_matrix_market','success',?,now())"""
            , [str(adapter_file)])
    newer = time.time() + 7200
    os.utime(adapter_file, (newer, newer))
    result = loader.backfill_artifacts(db_path, [GSE], ANN_SCHEMA)
    assert result["valid"] == 1, result
    with duckdb.connect(str(db_path), read_only=True) as con:
        kind, version = con.execute(
            "SELECT artifact_kind, adapter_version FROM geo_anndata_artifacts").fetchone()
    assert kind == "unknown", (kind,)
    assert version is None, (version,)
