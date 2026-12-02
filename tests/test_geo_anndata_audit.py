from __future__ import annotations

import hashlib
import json
from pathlib import Path

import anndata as ad
import duckdb
import numpy as np
import pandas as pd
from scipy import sparse
from tools.sc_dataset import geo_anndata_audit as audit

ROOT = Path(__file__).resolve().parents[1]
SCHEMA = ROOT / "data" / "anndata_schema.json"


def make_db(path: Path, gse: str = "GSE100001", gsms: tuple[str, ...] = ("GSM100001",)) -> None:
    con = duckdb.connect(str(path))
    try:
        con.execute((ROOT / "data" / "schema.sql").read_text())
        con.execute("INSERT INTO geo_datasets(gse_id,title) VALUES (?,?)", [gse, "fixture"])
        con.execute("INSERT INTO geo_qualification(gse_id,qualification) VALUES (?, 'include')", [gse])
        for gsm in gsms:
            con.execute("INSERT INTO geo_samples(gsm_id,gse_id,title) VALUES (?,?,?)", [gsm, gse, gsm])
            con.execute("INSERT INTO geo_sample_qualification(gsm_id,qualification) VALUES (?, 'include')", [gsm])
    finally:
        con.close()


def add_success(path: Path, gsm: str, output: Path, *, n_obs: int = 2, n_vars: int = 3) -> None:
    con = duckdb.connect(str(path))
    try:
        con.execute("""INSERT INTO geo_anndata_import_runs
            (run_id,gse_id,schema_id,schema_version,schema_sha256,status)
            VALUES ('run-1','GSE100001','hermes.geo.anndata','1.1','fixture','success')""")
        con.execute("""INSERT INTO geo_anndata_import_samples
            (run_id,gsm_id,status,adapter_name,output_path,n_obs,n_vars)
            VALUES ('run-1',?,'success','fixture',?,?,?)""", [gsm, str(output), n_obs, n_vars])
    finally:
        con.close()


def make_h5ad(path: Path, gse: str = "GSE100001", *, n_obs: int = 2, n_vars: int = 3) -> None:
    schema = json.loads(SCHEMA.read_text())
    contract = schema["anndata_contract"]
    obs = pd.DataFrame(index=pd.Index([f"{gse}:cell-{i}" for i in range(n_obs)], name="cell_id"))
    for name, spec in contract["obs"].items():
        if name != "index":
            obs[name] = pd.Series([pd.NA] * n_obs, index=obs.index, dtype=spec["dtype"])
    var = pd.DataFrame(index=pd.Index([f"gene-{i}" for i in range(n_vars)], name="feature_id"))
    for name, spec in contract["var"].items():
        if name != "index":
            var[name] = pd.Series([pd.NA] * n_vars, index=var.index, dtype=spec["dtype"])
    matrix = sparse.csr_matrix(np.ones((n_obs, n_vars), dtype=np.float32))
    data = ad.AnnData(X=matrix, obs=obs, var=var)
    data.uns.update(
        schema_id=schema["schema_id"], schema_version=schema["schema_version"],
        schema_sha256=hashlib.sha256(SCHEMA.read_bytes()).hexdigest(),
        matrix_semantics="raw counts", source_gse=gse, source_format="fixture",
        feature_id_namespace="fixture", harmonization_notes="fixture",
    )
    data.obs["percent_mito"] = data.obs["percent_mito"].array.to_numpy(dtype=np.float32, na_value=np.nan)
    path.parent.mkdir(parents=True, exist_ok=True)
    data.write_h5ad(path, convert_strings_to_categoricals=False)


def make_manifest(root: Path, gse: str, path: Path) -> None:
    local = root / gse / "supplementary" / "sample.txt"
    local.parent.mkdir(parents=True, exist_ok=True)
    local.write_bytes(b"fixture")
    manifest = {"gse_id": gse, "files": [{"local_relative_path": "supplementary/sample.txt",
                "size_bytes": local.stat().st_size, "sha256": hashlib.sha256(local.read_bytes()).hexdigest()}]}
    (root / gse / "manifest.json").write_text(json.dumps(manifest))


def run_audit(db: Path, tmp_path: Path, gse: str = "GSE100001", **kwargs: object) -> dict:
    extra: list[str] = []
    for key, value in kwargs.items():
        option = "--" + key.replace("_", "-")
        if isinstance(value, bool):
            if value:
                extra.append(option)
        else:
            extra.extend([option, str(value)])
    args = audit.build_parser().parse_args([
        "--gse", gse, "--db", str(db), "--download-root", str(tmp_path / "downloads"),
        "--anndata-root", str(tmp_path / "anndata"), "--schema", str(SCHEMA),
        "--report-root", str(tmp_path / "reports"), *extra,
    ])
    result = audit.audit(args)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(result), encoding="utf-8")
    return result


def test_audit_clean_run_zero_issues(tmp_path: Path) -> None:
    db = tmp_path / "geo.duckdb"
    make_db(db)
    output = tmp_path / "anndata" / "GSE100001" / "GSM100001.h5ad"
    make_h5ad(output)
    add_success(db, "GSM100001", output)
    make_manifest(tmp_path / "downloads", "GSE100001", tmp_path)

    result = run_audit(db, tmp_path)

    assert result["exit_code"] == 0
    gsm = result["datasets"][0]["gsms"][0]
    assert gsm["category"] == "verified_loaded"
    assert result["issues"] == []



def add_records(db: Path, records: list[tuple[str, str, Path | None, int | None, int | None, str | None]]) -> None:
    con = duckdb.connect(str(db))
    try:
        con.execute("""INSERT INTO geo_anndata_import_runs
            (run_id,gse_id,schema_id,schema_version,schema_sha256,status)
            VALUES ('run-1','GSE100001','hermes.geo.anndata','1.1','fixture','partial')""")
        for gsm, status, output, n_obs, n_vars, error in records:
            con.execute("""INSERT INTO geo_anndata_import_samples
                (run_id,gsm_id,status,adapter_name,output_path,n_obs,n_vars,error_category,last_error)
                VALUES ('run-1',?,?,?,?,?,?,?,?)""", [gsm, status, 'fixture', str(output) if output else None,
                    n_obs, n_vars, 'no_matching_adapter' if error else None, error])
    finally:
        con.close()


def test_audit_flags_db_success_without_output(tmp_path: Path) -> None:
    db = tmp_path / "geo.duckdb"
    make_db(db)
    add_records(db, [("GSM100001", "success", None, 2, 3, None)])

    result = run_audit(db, tmp_path)

    assert result["datasets"][0]["gsms"][0]["category"] == "claimed_success_missing_on_disk"
    assert result["exit_code"] == 1


def test_audit_requires_mapping_provenance(tmp_path: Path) -> None:
    db = tmp_path / "geo.duckdb"
    make_db(db)
    make_h5ad(tmp_path / "anndata" / "GSE100001" / "GSM100001.h5ad")

    result = run_audit(db, tmp_path)

    assert result["datasets"][0]["gsms"][0]["category"] == "mapping_unproven"
    assert result["exit_code"] == 1


def test_audit_flags_manifest_size_mismatch(tmp_path: Path) -> None:
    db = tmp_path / "geo.duckdb"
    make_db(db)
    make_manifest(tmp_path / "downloads", "GSE100001", tmp_path)
    manifest_path = tmp_path / "downloads" / "GSE100001" / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    manifest["files"][0]["size_bytes"] += 1
    manifest_path.write_text(json.dumps(manifest))

    result = run_audit(db, tmp_path)

    dataset = result["datasets"][0]
    assert dataset["manifest_files"][0]["size_ok"] is False
    assert any(issue["code"] == "manifest_integrity_mismatch" for issue in result["issues"])
    assert result["exit_code"] == 1


def test_audit_adapter_gap_without_procedure_proof_fails_closed(tmp_path: Path) -> None:
    db = tmp_path / "geo.duckdb"
    make_db(db)
    add_records(db, [("GSM100001", "needs_adapter", None, None, None, "no_matching_adapter")])

    result = run_audit(db, tmp_path)

    dataset = result["datasets"][0]
    assert dataset["gsms"][0]["category"] == "procedure_not_recorded"
    assert dataset["category_counts"]["procedure_not_recorded"] == 1
    assert dataset["issues"][0]["code"] == "procedure_not_recorded"
    assert "discovery_contracts_reviewed" in dataset["issues"][0]["detail"]
    assert result["exit_code"] == 1
    assert result["schema_version"] == "1.1"


def test_audit_adapter_gap_with_valid_existing_output_still_requires_procedure(tmp_path: Path) -> None:
    db = tmp_path / "geo.duckdb"
    make_db(db)
    output = tmp_path / "anndata" / "GSE100001" / "GSM100001.h5ad"
    make_h5ad(output)
    add_records(db, [("GSM100001", "needs_adapter", output, 2, 3, "no_matching_adapter")])

    result = run_audit(db, tmp_path)

    assert result["datasets"][0]["gsms"][0]["category"] == "procedure_not_recorded"
    assert result["exit_code"] == 1


def test_audit_review_root_defaults_to_report_root(tmp_path: Path) -> None:
    db = tmp_path / "geo.duckdb"
    make_db(db)
    add_records(db, [("GSM100001", "needs_adapter", None, None, None, "no_matching_adapter")])
    artifact = tmp_path / "reports" / "nested" / "review_results_fixture.json"
    artifact.parent.mkdir(parents=True)
    artifact.write_text(json.dumps({"cases": [{"gse_id": "GSE100001", "gsm_id": "GSM100001",
        "verdict": "external_workflow_required"}]}))

    result = run_audit(db, tmp_path)

    assert result["datasets"][0]["gsms"][0]["category"] == "unresolved_recorded"
    assert result["review_artifacts"] == [str(artifact)]


def test_audit_adapter_gap_accepts_specific_and_gse_wide_review_proof(tmp_path: Path) -> None:
    db = tmp_path / "geo.duckdb"
    make_db(db, gsms=("GSM100001", "GSM100002"))
    add_records(db, [
        ("GSM100001", "needs_adapter", None, None, None, "no_matching_adapter"),
        ("GSM100002", "needs_adapter", None, None, None, "no_matching_adapter"),
    ])
    artifact = tmp_path / "reviews" / "nested" / "review_results_fixture.json"
    artifact.parent.mkdir(parents=True)
    artifact.write_text(json.dumps({"cases": [
        {"gsm_id": "GSM100001", "gse_id": "GSE100001", "procedure": {"missing_adapter": {
            "discovery_contracts_reviewed": ["tenx_mtx"],
            "generalization_assessment": "Existing behavior is generic but lacks archive-member bare-name support.",
            "outcome": "Adapter candidate exists but GSM identity evidence is insufficient."}}},
        {"gsm_id": None, "gse_id": "GSE100001", "verdict": "external_workflow_required"},
    ]}))

    result = run_audit(db, tmp_path, review_root=tmp_path / "reviews")

    dataset = result["datasets"][0]
    assert [item["category"] for item in dataset["gsms"]] == ["unresolved_recorded", "unresolved_recorded"]
    assert dataset["category_counts"]["procedure_not_recorded"] == 0
    assert result["exit_code"] == 0
    assert result["review_artifacts"] == [str(artifact)]


def test_audit_partitions_all_required_gsms(tmp_path: Path) -> None:
    db = tmp_path / "geo.duckdb"
    gsms = ("GSM100001", "GSM100002", "GSM100003", "GSM100004")
    make_db(db, gsms=gsms)
    valid = tmp_path / "anndata" / "GSE100001" / "GSM100001.h5ad"
    make_h5ad(valid)
    invalid = tmp_path / "anndata" / "GSE100001" / "GSM100002.h5ad"
    make_h5ad(invalid)
    import h5py
    with h5py.File(invalid, "r+") as handle:
        del handle["var/feature_name"]
    add_records(db, [("GSM100001", "success", valid, 2, 3, None),
        ("GSM100002", "success", invalid, 2, 3, None),
        ("GSM100003", "needs_adapter", None, None, None, "no file-to-GSM mapping")])
    proof = tmp_path / "reports" / "review_results_fixture.json"
    proof.parent.mkdir(parents=True, exist_ok=True)
    proof.write_text(json.dumps({"cases": [{"gse_id": "GSE100001", "gsm_id": "GSM100003",
        "verdict": "external_workflow_required"}]}))

    result = run_audit(db, tmp_path)

    dataset = result["datasets"][0]
    assert [item["category"] for item in dataset["gsms"]] == [
        "verified_loaded", "output_invalid", "unresolved_recorded", "never_attempted"]
    assert sum(dataset["category_counts"].values()) == dataset["required_gsm_count"] == 4
    assert len({item["gsm_id"] for item in dataset["gsms"]}) == 4
    assert dataset["not_required_gsm_count"] == 0


def test_audit_unresolved_recorded_vs_unrecorded(tmp_path: Path) -> None:
    db = tmp_path / "geo.duckdb"
    gsms = ("GSM100001", "GSM100002")
    make_db(db, gsms=gsms)
    add_records(db, [("GSM100001", "needs_manual_review", None, None, None, "AIRR-only source"),
        ("GSM100002", "failed", None, None, None, None)])

    proof = tmp_path / "reports" / "review_results_fixture.json"
    proof.parent.mkdir(parents=True, exist_ok=True)
    proof.write_text(json.dumps({"cases": [{"gse_id": "GSE100001", "gsm_id": "GSM100001",
        "verdict": "external_workflow_required"}]}))
    result = run_audit(db, tmp_path)

    dataset = result["datasets"][0]
    assert [item["category"] for item in dataset["gsms"]] == ["unresolved_recorded", "never_attempted"]
    assert dataset["unresolved"][0]["gsm_id"] == "GSM100001"
    assert result["exit_code"] == 1


def test_audit_never_writes(tmp_path: Path) -> None:
    db = tmp_path / "geo.duckdb"
    make_db(db)
    before = db.read_bytes()
    output = tmp_path / "audit.json"
    cli_args = ["--gse", "GSE100001", "--db", str(db), "--download-root", str(tmp_path / "downloads"),
                "--anndata-root", str(tmp_path / "anndata"), "--schema", str(SCHEMA),
                "--report-root", str(tmp_path / "reports"), "--output", str(output)]
    assert audit.main(cli_args) == 1

    assert db.read_bytes() == before
    assert json.loads(output.read_text())["read_only"] is True


def test_audit_unknown_gse_fails_closed(tmp_path: Path) -> None:
    db = tmp_path / "geo.duckdb"
    make_db(db)

    result = run_audit(db, tmp_path, gse="GSE999999")

    assert result["datasets"][0]["gse_id"] == "GSE999999"
    assert any(issue["code"] == "unknown_gse" for issue in result["issues"])
    assert result["exit_code"] == 1


def test_audit_flags_file_present_but_contract_invalid(tmp_path: Path) -> None:
    import h5py

    db = tmp_path / "geo.duckdb"
    make_db(db)
    output = tmp_path / "anndata" / "GSE100001" / "GSM100001.h5ad"
    make_h5ad(output)
    with h5py.File(output, "r+") as handle:
        del handle["obs/tissue"]

    result = run_audit(db, tmp_path)

    gsm = result["datasets"][0]["gsms"][0]
    assert gsm["category"] == "output_invalid"
    assert any(not check["ok"] for check in gsm["h5ad_checks"])
    assert result["exit_code"] == 1


def test_audit_cli_exit_codes(tmp_path: Path, capsys: object) -> None:
    db = tmp_path / "geo.duckdb"
    make_db(db)
    base = ["--db", str(db), "--schema", str(SCHEMA), "--download-root", str(tmp_path / "downloads"),
            "--anndata-root", str(tmp_path / "anndata"), "--report-root", str(tmp_path / "reports")]

    output = tmp_path / "anndata" / "GSE100001" / "GSM100001.h5ad"
    make_h5ad(output)
    add_success(db, "GSM100001", output)
    assert audit.main([*base, "--gse", "GSE100001"]) == 0
    assert json.loads(capsys.readouterr().out)["exit_code"] == 0
    output.unlink()
    assert audit.main([*base, "--gse", "GSE100001"]) == 1
    assert json.loads(capsys.readouterr().out)["datasets"][0]["gsms"][0]["category"] == "claimed_success_missing_on_disk"
    try:
        audit.main(base)
    except SystemExit as error:
        assert error.code == 2
    else:
        raise AssertionError("missing target must be argparse usage error")


def test_audit_respects_sample_and_dataset_qualification(tmp_path: Path) -> None:
    db = tmp_path / "geo.duckdb"
    gsms = ("GSM100001", "GSM100002")
    make_db(db, gsms=gsms)
    con = duckdb.connect(str(db))
    try:
        con.execute("UPDATE geo_sample_qualification SET qualification='exclude' WHERE gsm_id='GSM100002'")
        con.execute("UPDATE geo_qualification SET qualification='exclude' WHERE gse_id='GSE100001'")
    finally:
        con.close()

    result = run_audit(db, tmp_path)

    dataset = result["datasets"][0]
    assert dataset["required_gsm_count"] == 0
    assert dataset["not_required_gsm_count"] == 2
    assert dataset["qualification_note"] == "dataset qualification is exclude; required GSM count is 0"
    assert sum(dataset["category_counts"].values()) + dataset["not_required_gsm_count"] == 2


def test_audit_validates_report_success_and_schema_hash(tmp_path: Path) -> None:
    db = tmp_path / "geo.duckdb"
    make_db(db)
    output = tmp_path / "anndata" / "GSE100001" / "GSM100001.h5ad"
    make_h5ad(output)
    report_dir = tmp_path / "anndata" / "GSE100001"
    (report_dir / "anndata_import_report.json").write_text(json.dumps({
        "run_id": "report-run", "status": "success", "sample_results": {
            "GSM100001": {"status": "success", "n_obs": 2, "n_vars": 3, "output_path": str(output)}}}))
    import h5py
    with h5py.File(output, "r+") as handle:
        del handle["uns/schema_sha256"]
        handle["uns"].create_dataset("schema_sha256", data=np.bytes_("stale-schema"))

    result = run_audit(db, tmp_path)

    gsm = result["datasets"][0]["gsms"][0]
    assert gsm["category"] == "output_invalid"
    assert gsm["run_id"] == "report-run"
    assert any(check["check"] == "schema_sha256" and not check["ok"] for check in gsm["h5ad_checks"])


def test_audit_manifest_hash_is_opt_in_and_streamed(tmp_path: Path) -> None:
    db = tmp_path / "geo.duckdb"
    make_db(db)
    make_manifest(tmp_path / "downloads", "GSE100001", tmp_path)
    manifest_path = tmp_path / "downloads" / "GSE100001" / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    manifest["files"][0]["sha256"] = "0" * 64
    manifest_path.write_text(json.dumps(manifest))

    baseline = run_audit(db, tmp_path)
    checked = run_audit(db, tmp_path, verify_sha256=True)

    assert baseline["datasets"][0]["manifest_files"][0]["sha_ok"] is None
    assert checked["datasets"][0]["manifest_files"][0]["sha_ok"] is False
    assert any(issue["code"] == "manifest_integrity_mismatch" for issue in checked["issues"])


def test_audit_report_evidence_names_required_gsms(tmp_path: Path) -> None:
    db = tmp_path / "geo.duckdb"
    gsms = ("GSM100001", "GSM100002")
    make_db(db, gsms=gsms)
    report = tmp_path / "reports" / "anndata_trial_fixture" / "unresolved_mapping_evidence.json"
    report.parent.mkdir(parents=True)
    report.write_text(json.dumps({"GSE100001": {"detail": "GSM100001 AIRR only"}}))

    result = run_audit(db, tmp_path)

    dataset = result["datasets"][0]
    assert [item["category"] for item in dataset["gsms"]] == ["unresolved_recorded", "never_attempted"]
    assert str(report) in dataset["gsms"][0]["evidence_refs"]


def test_audit_cli_plain_path_and_all_mode(tmp_path: Path) -> None:
    import subprocess
    import sys

    db = tmp_path / "geo.duckdb"
    make_db(db)
    command = [sys.executable, str(ROOT / ".agents" / "tools" / "sc_dataset" / "geo_anndata_audit.py"),
        "--all", "--db", str(db), "--download-root", str(tmp_path / "downloads"),
        "--anndata-root", str(tmp_path / "anndata"), "--schema", str(SCHEMA),
        "--report-root", str(tmp_path / "reports")]
    completed = subprocess.run(command, cwd=ROOT, text=True, capture_output=True, check=False)

    assert completed.returncode == 1
    payload = json.loads(completed.stdout)
    assert payload["datasets"][0]["gse_id"] == "GSE100001"
    assert "Traceback" not in completed.stdout


def test_audit_latest_sample_claim_wins_across_runs(tmp_path: Path) -> None:
    db = tmp_path / "geo.duckdb"
    make_db(db)
    output = tmp_path / "anndata" / "GSE100001" / "GSM100001.h5ad"
    make_h5ad(output)
    con = duckdb.connect(str(db))
    try:
        con.execute("""INSERT INTO geo_anndata_import_runs
            (run_id,gse_id,schema_id,schema_version,schema_sha256,status,started_at)
            VALUES ('old-run','GSE100001','hermes.geo.anndata','1.1','fixture','success','2020-01-01')""")
        con.execute("""INSERT INTO geo_anndata_import_runs
            (run_id,gse_id,schema_id,schema_version,schema_sha256,status,started_at)
            VALUES ('new-run','GSE100001','hermes.geo.anndata','1.1','fixture','partial','2021-01-01')""")
        con.execute("""INSERT INTO geo_anndata_import_samples
            (run_id,gsm_id,status,adapter_name,output_path,n_obs,n_vars,updated_at)
            VALUES ('old-run','GSM100001','success','old-adapter',?,2,3,'2020-01-01')""", [str(output)])
        con.execute("""INSERT INTO geo_anndata_import_samples
            (run_id,gsm_id,status,adapter_name,last_error,updated_at)
            VALUES ('new-run','GSM100001','needs_manual_review','new-adapter','mapping exhausted','2021-01-01')""")
    finally:
        con.close()

    result = run_audit(db, tmp_path)

    gsm = result["datasets"][0]["gsms"][0]
    assert gsm["run_id"] == "new-run"
    assert gsm["adapter_name"] == "new-adapter"
    assert gsm["category"] == "unresolved_recorded"


def test_audit_separates_claimed_path_from_canonical_output(tmp_path: Path) -> None:
    db = tmp_path / "geo.duckdb"
    make_db(db)
    misplaced = tmp_path / "elsewhere" / "GSM100001.h5ad"
    make_h5ad(misplaced)
    add_success(db, "GSM100001", misplaced)

    result = run_audit(db, tmp_path)

    gsm = result["datasets"][0]["gsms"][0]
    assert gsm["category"] == "claimed_success_missing_on_disk"
    assert gsm["output_path"] == str(misplaced)


def test_audit_unresolved_status_without_cause_is_not_exhaustion(tmp_path: Path) -> None:
    db = tmp_path / "geo.duckdb"
    make_db(db)
    add_records(db, [("GSM100001", "failed", None, None, None, None)])

    result = run_audit(db, tmp_path)

    assert result["datasets"][0]["gsms"][0]["category"] == "never_attempted"
    assert result["datasets"][0]["unresolved"] == []


def test_audit_preserves_not_required_count_in_partition(tmp_path: Path) -> None:
    db = tmp_path / "geo.duckdb"
    make_db(db, gsms=("GSM100001", "GSM100002"))
    con = duckdb.connect(str(db))
    try:
        con.execute("UPDATE geo_sample_qualification SET qualification='exclude' WHERE gsm_id='GSM100002'")
    finally:
        con.close()

    result = run_audit(db, tmp_path)

    dataset = result["datasets"][0]
    assert dataset["not_required_gsm_count"] == 1
    assert dataset["required_gsm_count"] == 1
    assert sum(dataset["category_counts"].values()) + dataset["not_required_gsm_count"] == 2


def test_audit_report_sample_success_is_valid_provenance(tmp_path: Path) -> None:
    db = tmp_path / "geo.duckdb"
    make_db(db)
    output = tmp_path / "anndata" / "GSE100001" / "GSM100001.h5ad"
    make_h5ad(output)
    (output.parent / "anndata_import_report.json").write_text(json.dumps({
        "run_id": "report-run", "status": "partial", "sample_results": {
            "GSM100001": {"status": "success", "n_obs": 2, "n_vars": 3, "output_path": str(output)}}}))

    result = run_audit(db, tmp_path)

    gsm = result["datasets"][0]["gsms"][0]
    assert gsm["category"] == "verified_loaded"
    assert gsm["run_id"] == "report-run"
    assert gsm["n_obs_db"] == 2
    assert str(output.parent / "anndata_import_report.json") in gsm["evidence_refs"]


def test_audit_reconciles_manifest_entry_paths_under_dataset_root(tmp_path: Path) -> None:
    db = tmp_path / "geo.duckdb"
    make_db(db)
    dataset_root = tmp_path / "downloads" / "GSE100001"
    dataset_root.mkdir(parents=True)
    source = dataset_root / "supplementary" / "sample.txt"
    source.parent.mkdir()
    source.write_bytes(b"fixture")
    (dataset_root / "manifest.json").write_text(json.dumps({"gse_id":"GSE100001", "files":[{
        "filename":"sample.txt", "local_relative_path":"supplementary/sample.txt", "size_bytes":7}]}))

    result = run_audit(db, tmp_path)

    manifest_file = result["datasets"][0]["manifest_files"][0]
    assert manifest_file["present"] is True
    assert manifest_file["size_ok"] is True
    assert manifest_file["path"] == str(source)


def test_audit_dataset_present_without_include_samples_has_zero_required(tmp_path: Path) -> None:
    db = tmp_path / "geo.duckdb"
    make_db(db, gsms=("GSM100001", "GSM100002"))
    con = duckdb.connect(str(db))
    try:
        con.execute("UPDATE geo_sample_qualification SET qualification='uncertain' WHERE gsm_id='GSM100001'")
        con.execute("UPDATE geo_sample_qualification SET qualification='exclude' WHERE gsm_id='GSM100002'")
    finally:
        con.close()

    result = run_audit(db, tmp_path)

    dataset = result["datasets"][0]
    assert dataset["dataset_qualification"] == "include"
    assert dataset["required_gsm_count"] == 0
    assert dataset["not_required_gsm_count"] == 2
    assert dataset["issues"] == []
    assert result["exit_code"] == 0


def test_audit_accepts_contract_permitted_csc_matrix(tmp_path: Path) -> None:
    db = tmp_path / "geo.duckdb"
    make_db(db)
    output = tmp_path / "anndata" / "GSE100001" / "GSM100001.h5ad"
    make_h5ad(output)
    import h5py
    from scipy import sparse

    with h5py.File(output, "r+") as handle:
        matrix = sparse.csc_matrix(np.ones((2, 3), dtype=np.float32))
        del handle["X"]
        x = handle.create_group("X")
        x.attrs["encoding-type"] = "csc_matrix"
        x.attrs["shape"] = np.array(matrix.shape, dtype=np.int64)
        x.create_dataset("data", data=matrix.data)
        x.create_dataset("indices", data=matrix.indices)
        x.create_dataset("indptr", data=matrix.indptr)
    add_success(db, "GSM100001", output)

    result = run_audit(db, tmp_path)

    gsm = result["datasets"][0]["gsms"][0]
    assert gsm["category"] == "verified_loaded", [check for check in gsm["h5ad_checks"] if not check["ok"]]


def test_audit_fail_closed_on_unknown_unqualified_dataset(tmp_path: Path) -> None:
    db = tmp_path / "geo.duckdb"
    make_db(db)
    con = duckdb.connect(str(db))
    try:
        con.execute("DELETE FROM geo_qualification WHERE gse_id='GSE100001'")
    finally:
        con.close()

    result = run_audit(db, tmp_path)

    dataset = result["datasets"][0]
    assert dataset["dataset_qualification"] is None
    assert dataset["qualification_note"] == "dataset qualification is missing; required GSM count is 0"
    assert dataset["category_counts"]["never_attempted"] == 0
    assert any(issue["code"] == "unknown_gse" for issue in result["issues"])
    assert result["exit_code"] == 1


def test_audit_flags_missing_manifest_entry_file(tmp_path: Path) -> None:
    db = tmp_path / "geo.duckdb"
    make_db(db)
    manifest = tmp_path / "downloads" / "GSE100001"
    manifest.mkdir(parents=True)
    (manifest / "manifest.json").write_text(json.dumps({"gse_id":"GSE100001", "files":[{
        "filename":"gone.txt", "local_relative_path":"supplementary/gone.txt", "size_bytes":1}]}))

    result = run_audit(db, tmp_path)

    assert result["datasets"][0]["manifest_files"][0]["present"] is False
    assert any(issue["code"] == "manifest_integrity_mismatch" for issue in result["issues"])


def test_audit_attempt_errors_are_unresolved_evidence(tmp_path: Path) -> None:
    db = tmp_path / "geo.duckdb"
    make_db(db)
    con = duckdb.connect(str(db))
    try:
        con.execute("""INSERT INTO geo_anndata_import_runs
            (run_id,gse_id,schema_id,schema_version,schema_sha256,status)
            VALUES ('run-errors','GSE100001','hermes.geo.anndata','1.1','fixture','failed')""")
        con.execute("""INSERT INTO geo_anndata_import_files
            (run_id,source_relative_path,status,error_category,last_error)
            VALUES ('run-errors','source.csv','failed','unmapped_source','no GSM mapping')""")
        con.execute("""INSERT INTO geo_anndata_import_attempts
            (run_id,iteration_number,source_relative_path,gsm_id,adapter_name,status,error_category,error_message)
            VALUES ('run-errors',1,'source.csv','GSM100001','fixture','failed','unmapped_source','no GSM mapping')""")
    finally:
        con.close()

    result = run_audit(db, tmp_path)

    dataset = result["datasets"][0]
    assert dataset["gsms"][0]["category"] == "unresolved_recorded"
    assert dataset["unresolved"][0]["reason"] == "unmapped_source"
    assert any("db:run:run-errors:attempt" in ref for ref in dataset["gsms"][0]["evidence_refs"])


def test_audit_all_lists_required_gse_directories_without_qualification(tmp_path: Path) -> None:
    db = tmp_path / "geo.duckdb"
    make_db(db)
    (tmp_path / "anndata" / "GSE200002").mkdir(parents=True)
    (tmp_path / "downloads" / "GSE300003").mkdir(parents=True)
    args = audit.build_parser().parse_args([
        "--all", "--db", str(db), "--download-root", str(tmp_path / "downloads"),
        "--anndata-root", str(tmp_path / "anndata"), "--schema", str(SCHEMA),
        "--report-root", str(tmp_path / "reports")])

    result = audit.audit(args)

    assert [dataset["gse_id"] for dataset in result["datasets"]] == [
        "GSE100001", "GSE200002", "GSE300003"]
    assert all(any(issue["code"] == "unknown_gse" for issue in dataset["issues"])
               for dataset in result["datasets"] if dataset["gse_id"] != "GSE100001")


def test_audit_db_claimed_output_path_must_not_replace_canonical_file(tmp_path: Path) -> None:
    db = tmp_path / "geo.duckdb"
    make_db(db)
    misplaced = tmp_path / "elsewhere" / "GSM100001.h5ad"
    make_h5ad(misplaced)
    add_success(db, "GSM100001", misplaced)

    result = run_audit(db, tmp_path)

    gsm = result["datasets"][0]["gsms"][0]
    assert gsm["category"] == "claimed_success_missing_on_disk"
    assert gsm["n_obs_db"] == 2
    assert any(issue["code"] == "claimed_success_missing_on_disk" for issue in result["issues"])


def test_audit_all_includes_explicit_gse_argument(tmp_path: Path) -> None:
    db = tmp_path / "geo.duckdb"
    make_db(db)
    args = audit.build_parser().parse_args([
        "--all", "--gse", "GSE900009", "--db", str(db), "--download-root", str(tmp_path / "downloads"),
        "--anndata-root", str(tmp_path / "anndata"), "--schema", str(SCHEMA),
        "--report-root", str(tmp_path / "reports")])

    result = audit.audit(args)

    assert [dataset["gse_id"] for dataset in result["datasets"]] == ["GSE100001", "GSE900009"]
    assert any(issue["code"] == "unknown_gse" for issue in result["datasets"][1]["issues"])


def test_audit_manifest_without_size_is_unverified_integrity(tmp_path: Path) -> None:
    db = tmp_path / "geo.duckdb"
    make_db(db)
    source = tmp_path / "downloads" / "GSE100001" / "file.txt"
    source.parent.mkdir(parents=True)
    source.write_bytes(b"not measured")
    (source.parent / "manifest.json").write_text(json.dumps({"files":[{"filename":"file.txt"}]}))

    result = run_audit(db, tmp_path)

    assert result["datasets"][0]["manifest_files"][0]["size_ok"] is False
    assert any(issue["code"] == "manifest_integrity_mismatch" for issue in result["issues"])


def test_audit_database_success_has_explicit_sample_evidence_ref(tmp_path: Path) -> None:
    db = tmp_path / "geo.duckdb"
    make_db(db)
    output = tmp_path / "anndata" / "GSE100001" / "GSM100001.h5ad"
    make_h5ad(output)
    add_success(db, "GSM100001", output)

    result = run_audit(db, tmp_path)

    refs = result["datasets"][0]["gsms"][0]["evidence_refs"]
    assert "db:run:run-1:sample:GSM100001" in refs


def test_audit_exits_one_for_dataset_qualification_note(tmp_path: Path) -> None:
    db = tmp_path / "geo.duckdb"
    make_db(db)
    con = duckdb.connect(str(db))
    try:
        con.execute("UPDATE geo_qualification SET qualification='uncertain' WHERE gse_id='GSE100001'")
    finally:
        con.close()

    result = run_audit(db, tmp_path)

    assert result["datasets"][0]["qualification_note"] == "dataset qualification is uncertain; required GSM count is 0"
    assert result["issues"] == []
    assert result["exit_code"] == 0


def test_audit_rejects_inconsistent_sparse_pointer_length(tmp_path: Path) -> None:
    db = tmp_path / "geo.duckdb"
    make_db(db)
    output = tmp_path / "anndata" / "GSE100001" / "GSM100001.h5ad"
    make_h5ad(output)
    import h5py
    with h5py.File(output, "r+") as handle:
        del handle["X/indptr"]
        handle["X"].create_dataset("indptr", data=np.array([0, 3], dtype=np.int32))

    result = run_audit(db, tmp_path)

    gsm = result["datasets"][0]["gsms"][0]
    assert gsm["category"] == "output_invalid"
    assert any(check["check"] == "X_indptr_length" and not check["ok"] for check in gsm["h5ad_checks"])


def test_audit_registry_without_manifest_is_not_integrity_failure(tmp_path: Path) -> None:
    db = tmp_path / "geo.duckdb"
    make_db(db)

    result = run_audit(db, tmp_path)

    dataset = result["datasets"][0]
    assert dataset["manifest_files"] == []
    assert not any(issue["code"] == "manifest_integrity_mismatch" for issue in result["issues"])
    assert result["exit_code"] == 1
