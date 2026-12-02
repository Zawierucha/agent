#!/usr/bin/env python3
"""Read-only reconciliation of GEO AnnData imports, outputs, and evidence."""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import duckdb
import h5py
import numpy as np

_TOOL_IMPORT_ROOT = Path(__file__).resolve().parents[2]
if not any((_candidate / "tools").is_dir() for _candidate in map(Path, sys.path)):
    sys.path.insert(0, str(_TOOL_IMPORT_ROOT))

VERSION = "1.1"
DEFAULT_DB = Path("data/geo.duckdb")
DEFAULT_DOWNLOAD_ROOT = Path("data/downloads")
DEFAULT_ANN_DATA_ROOT = Path("data/anndata")
DEFAULT_SCHEMA = Path("data/anndata_schema.json")
DEFAULT_REPORT_ROOT = Path("data/reports")
CATEGORIES = ("verified_loaded", "claimed_success_missing_on_disk", "output_invalid",
              "mapping_unproven", "unresolved_recorded", "procedure_not_recorded", "never_attempted")
UNRESOLVED_STATUSES = {"needs_adapter", "needs_manual_review", "partial", "failed"}


def build_parser() -> argparse.ArgumentParser:
    """Build the audit CLI parser."""
    parser = argparse.ArgumentParser(description="Read-only GEO AnnData ingestion audit.")
    parser.add_argument("--gse", action="append", default=[])
    parser.add_argument("--all", action="store_true")
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    parser.add_argument("--download-root", type=Path, default=DEFAULT_DOWNLOAD_ROOT)
    parser.add_argument("--anndata-root", type=Path, default=DEFAULT_ANN_DATA_ROOT)
    parser.add_argument("--schema", type=Path, default=DEFAULT_SCHEMA)
    parser.add_argument("--report-root", type=Path, default=DEFAULT_REPORT_ROOT)
    parser.add_argument("--review-root", type=Path)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--pretty", action="store_true")
    parser.add_argument("--verify-sha256", action="store_true")
    return parser


def _decode(value: Any) -> str:
    if isinstance(value, np.ndarray):
        value = value.item()
    if isinstance(value, bytes):
        return value.decode("utf-8")
    return str(value)


def _scalar(group: h5py.Group, name: str) -> Any:
    value = group[name][()]
    if isinstance(value, bytes):
        return value.decode("utf-8")
    if isinstance(value, np.ndarray) and value.shape == ():
        value = value.item()
        return value.decode("utf-8") if isinstance(value, bytes) else value
    return value


def _check(checks: list[dict[str, Any]], name: str, ok: bool, detail: str) -> None:
    checks.append({"check": name, "ok": bool(ok), "detail": detail})


def verify_h5ad(path: Path, schema: dict[str, Any], schema_hash: str, gse: str,
                n_obs_db: int | None, n_vars_db: int | None) -> tuple[list[dict[str, Any]], int | None, int | None]:
    """Validate H5AD layout using bounded h5py metadata reads only."""
    checks: list[dict[str, Any]] = []
    try:
        with h5py.File(path, "r") as handle:
            contract = schema["anndata_contract"]
            x = handle["X"]
            enc = _decode(x.attrs.get("encoding-type", ""))
            shape = x.attrs.get("shape")
            _check(checks, "X_encoding", enc in {"csr_matrix", "csc_matrix"}, f"encoding-type={enc!r}; expected sparse CSR/CSC")
            _check(checks, "X_shape", isinstance(shape, np.ndarray) and len(shape) == 2,
                   f"shape attr={shape!r}")
            if not isinstance(shape, np.ndarray) or len(shape) != 2:
                return checks, None, None
            n_obs, n_vars = int(shape[0]), int(shape[1])
            indptr_len = len(x["indptr"])
            matrix_rows = indptr_len - 1 if enc == "csr_matrix" else n_obs
            _check(checks, "X_data_dtype", x["data"].dtype == np.dtype("float32"), str(x["data"].dtype))
            _check(checks, "X_sparse_lengths",
                   len(x["indices"]) == len(x["data"]),
                   f"data={len(x['data'])}; indices={len(x['indices'])}")
            if enc == "csr_matrix":
                _check(checks, "X_indptr_length", indptr_len == n_obs + 1,
                       f"indptr={indptr_len}; expected={n_obs + 1}")
            else:
                _check(checks, "X_indptr_length", indptr_len == n_vars + 1,
                       f"indptr={indptr_len}; expected={n_vars + 1}")
            _check(checks, "X_csr_components", all(key in x for key in ("data", "indices", "indptr")),
                   f"keys={sorted(x.keys())}")
            _check(checks, "X_rows", n_obs == matrix_rows,
                   f"shape rows={n_obs}; encoded rows={matrix_rows}")
            for group_name, fields, expected_dim in (
                ("obs", contract["obs"], n_obs), ("var", contract["var"], n_vars)):
                if group_name not in handle:
                    _check(checks, f"{group_name}_group", False, "group is missing")
                    continue
                group = handle[group_name]
                index_name = _decode(group.attrs["_index"])
                expected = set(fields) - {"index"}
                actual = set(group.keys()) - {index_name}
                _check(checks, f"{group_name}_columns", actual == expected,
                       f"actual={sorted(actual)}; expected={sorted(expected)}; index={index_name}")
                index_node = group[index_name]
                index_len = len(index_node["values"]) if isinstance(index_node, h5py.Group) and "values" in index_node else len(index_node)
                _check(checks, f"{group_name}_dimension", expected_dim == index_len,
                       f"X dimension={expected_dim}; index length={index_len}")
                for column in actual & expected:
                    node = group[column]
                    _check(checks, f"{group_name}.{column}_storage", isinstance(node, (h5py.Group, h5py.Dataset)),
                           f"node_type={type(node).__name__}")
                    if isinstance(node, h5py.Group):
                        _check(checks, f"{group_name}.{column}_values", "values" in node,
                               f"members={sorted(node.keys())}")
                        if "values" in node and len(node["values"]):
                            _ = node["values"][0]
            _check(checks, "database_n_obs", n_obs_db is None or int(n_obs_db) == n_obs,
                   f"database={n_obs_db}; output={n_obs}")
            _check(checks, "database_n_vars", n_vars_db is None or int(n_vars_db) == n_vars,
                   f"database={n_vars_db}; output={n_vars}")
            uns = handle.get("uns")
            if not isinstance(uns, h5py.Group):
                _check(checks, "uns_group", False, "uns group is missing")
                return checks
            required_uns = tuple(contract["uns"])
            for key in required_uns:
                _check(checks, f"uns_{key}_present", key in uns, f"present={key in uns}")
            for key, expected in (("schema_id", schema["schema_id"]),
                                  ("schema_version", schema["schema_version"])):
                value = _scalar(uns, key) if key in uns else None
                _check(checks, f"uns_{key}", value == expected, f"value={value!r}; expected={expected!r}")
            stored_hash = _scalar(uns, "schema_sha256") if "schema_sha256" in uns else None
            _check(checks, "schema_sha256", stored_hash == schema_hash,
                   "schema_sha_mismatch" if stored_hash != schema_hash else "matches current schema")
            semantics = _scalar(uns, "matrix_semantics") if "matrix_semantics" in uns else None
            _check(checks, "matrix_semantics", semantics in {"raw counts", "normalized", "unknown"},
                   f"value={semantics!r}")
            source_gse = _scalar(uns, "source_gse") if "source_gse" in uns else None
            _check(checks, "source_gse", source_gse == gse, f"value={source_gse!r}; expected={gse!r}")
            source_format = "source_format" in uns
            _check(checks, "source_format", source_format, f"present={source_format}")
            layers = handle.get("layers")
            _check(checks, "layers_group", isinstance(layers, h5py.Group),
                   f"present={'layers' in handle}; keys={sorted(layers.keys()) if isinstance(layers, h5py.Group) else []}")
    except (OSError, KeyError, TypeError, ValueError) as exc:
        _check(checks, "h5ad_readable", False, f"{type(exc).__name__}: {exc}")
    return checks, n_obs if "n_obs" in locals() else None, n_vars if "n_vars" in locals() else None


def _load_json(path: Path) -> dict[str, Any] | None:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else None
    except (OSError, json.JSONDecodeError):
        return None


def _evidence_for(gse: str, root: Path, anndata_root: Path, required: list[str]) -> dict[str, dict[str, Any]]:
    records: dict[str, dict[str, Any]] = {}
    candidates = [anndata_root / gse / "anndata_import_report.json"]
    candidates.extend(root.glob("anndata_trial_*/unresolved_mapping_evidence.json"))
    for path in candidates:
        data = _load_json(path)
        if not data:
            continue
        sample_results = data.get("sample_results", {})
        if isinstance(sample_results, dict):
            for gsm, item in sample_results.items():
                if isinstance(item, dict):
                    records[str(gsm)] = {"status": str(item.get("status", data.get("status", ""))),
                        "ref": str(path), "record": item, "run_id": data.get("run_id")}
        nested = data.get(gse)
        if isinstance(nested, dict):
            detail = json.dumps(nested, ensure_ascii=False)
            matched = re.findall(r"GSM\d+", detail)
            for gsm in matched:
                records[gsm] = {"status": "unresolved", "ref": str(path), "record": nested}
        verdicts = data.get("verdicts", {})
        if isinstance(verdicts, dict) and gse in verdicts:
            detail = str(verdicts[gse])
            matched = set(re.findall(r"GSM\d+", detail))
            for gsm in required:
                if not matched or gsm in matched:
                    records[gsm] = {"status": "unresolved", "ref": str(path),
                                    "record": {"detail": detail}}
        global_detail = data.get("rung3_gsm_soft_explicit_links", {})
        if isinstance(global_detail, dict):
            detail = str(global_detail.get("detail", ""))
            matched = set(re.findall(r"GSM\d+", detail))
            for gsm in required:
                if gsm in matched:
                    records[gsm] = {"status": "unresolved", "ref": str(path),
                                    "record": {"detail": detail}}
    return records


def _review_artifacts(root: Path) -> list[Path]:
    """List review artifacts deterministically without modifying them."""
    return sorted(root.rglob("review_results*.json"), key=lambda path: str(path)) if root.is_dir() else []


def _review_proof_by_gse(paths: list[Path]) -> dict[str, set[str]]:
    """Collect GSM-specific and GSE-wide valid missing-adapter procedure proofs."""
    proof: dict[str, set[str]] = {}
    for path in paths:
        data = _load_json(path)
        cases = data.get("cases", []) if data else []
        if not isinstance(cases, list):
            cases = []
        # Preserve the existing closure artifact's explicit external-workflow
        # verdict as GSE-wide proof while new artifacts use the cases contract.
        final_per_case = data.get("final_per_case", {}) if data else {}
        if isinstance(final_per_case, dict):
            cases.extend(
                {"gse_id": gse, "gsm_id": None, "verdict": detail.get("verdict")}
                for gse, detail in final_per_case.items()
                if isinstance(gse, str) and isinstance(detail, dict)
            )
        for entry in cases:
            if not isinstance(entry, dict):
                continue
            gse = entry.get("gse_id")
            gsm = entry.get("gsm_id")
            if not isinstance(gse, str) or not gse:
                continue
            procedure = entry.get("procedure")
            missing_adapter = procedure.get("missing_adapter") if isinstance(procedure, dict) else None
            contracts = missing_adapter.get("discovery_contracts_reviewed") if isinstance(missing_adapter, dict) else None
            valid_procedure = (
                isinstance(contracts, list) and len(contracts) >= 1
                and isinstance(missing_adapter.get("generalization_assessment"), str)
                and bool(missing_adapter["generalization_assessment"].strip())
                and isinstance(missing_adapter.get("outcome"), str)
                and bool(missing_adapter["outcome"].strip())
            )
            if entry.get("verdict") != "external_workflow_required" and not valid_procedure:
                continue
            if gsm is None:
                proof.setdefault(gse, set()).add("*")
            elif isinstance(gsm, str) and gsm:
                proof.setdefault(gse, set()).add(gsm)
    return proof


def _has_review_proof(proof: dict[str, set[str]], gse: str, gsm: str) -> bool:
    return "*" in proof.get(gse, set()) or gsm in proof.get(gse, set())


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _manifest(root: Path, gse: str, verify_sha256: bool) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    manifest = _load_json(root / gse / "manifest.json")
    files: list[dict[str, Any]] = []
    issues: list[dict[str, Any]] = []
    if not manifest:
        return files, issues
    for entry in manifest.get("files", []):
        relative = entry.get("local_relative_path") or entry.get("relative_path") or entry.get("filename") or entry.get("name")
        if not relative:
            continue
        relative_path = Path(str(relative))
        candidates = [root / gse / relative_path, root / gse / "supplementary" / relative_path]
        path = next((candidate for candidate in candidates if candidate.is_file()), candidates[0])
        present = path.is_file()
        expected_size = entry.get("size_bytes", entry.get("size"))
        size_ok = present and expected_size is not None and path.stat().st_size == int(expected_size)
        expected_sha = entry.get("sha256")
        sha_ok: bool | None = None
        if verify_sha256 and expected_sha:
            sha_ok = present and _file_sha256(path) == expected_sha
        files.append({"path": str(path), "present": present, "size_ok": size_ok, "sha_ok": sha_ok})
        if not present or not size_ok or sha_ok is False:
            issues.append({"code": "manifest_integrity_mismatch", "gsm_id": None,
                           "detail": f"{path}: present={present}, size_ok={size_ok}, sha_ok={sha_ok}"})
    return files, issues


def _latest_samples(con: duckdb.DuckDBPyConnection, gse: str) -> dict[str, tuple[Any, ...]]:
    rows = con.execute(
        """SELECT gsm_id,status,adapter_name,output_path,n_obs,n_vars,run_id,error_category,last_error
        FROM (SELECT s.gsm_id,s.status,s.adapter_name,s.output_path,s.n_obs,s.n_vars,s.run_id,
                     s.error_category,s.last_error,s.updated_at,
                     ROW_NUMBER() OVER(PARTITION BY s.gsm_id ORDER BY s.updated_at DESC,s.run_id DESC) AS rn
              FROM geo_anndata_import_samples s JOIN geo_anndata_import_runs r USING(run_id)
              WHERE r.gse_id=?) ranked WHERE rn=1 ORDER BY gsm_id""",
        [gse],
    ).fetchall()
    return {str(row[0]): row for row in rows}



def _attempt_evidence(con: duckdb.DuckDBPyConnection, gse: str) -> dict[str, list[dict[str, Any]]]:
    rows = con.execute("""SELECT a.gsm_id,a.run_id,a.status,a.adapter_name,a.error_category,a.error_message,
                               a.source_relative_path,f.status,f.error_category,f.last_error
        FROM geo_anndata_import_attempts a
        JOIN geo_anndata_import_runs r USING(run_id)
        LEFT JOIN geo_anndata_import_files f
          ON f.run_id=a.run_id AND f.source_relative_path=a.source_relative_path
        WHERE r.gse_id=? AND a.gsm_id<>'' ORDER BY a.started_at DESC,a.completed_at DESC""", [gse]).fetchall()
    result: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        result.setdefault(str(row[0]), []).append({
            "run_id":str(row[1]), "status":str(row[2]), "adapter_name":row[3],
            "error_category":row[4] or row[8], "error":row[5] or row[9],
            "source_relative_path":str(row[6]), "file_status":row[7],
        })
    return result

def _audit_dataset(con: duckdb.DuckDBPyConnection, gse: str, args: argparse.Namespace,
                   schema: dict[str, Any], schema_hash: str,
                   review_proof: dict[str, set[str]]) -> dict[str, Any]:
    decision_row = con.execute("SELECT qualification FROM geo_qualification WHERE gse_id=?", [gse]).fetchone()
    decision = str(decision_row[0]).lower() if decision_row and decision_row[0] else None
    issues: list[dict[str, Any]] = []
    required_rows = con.execute("""SELECT s.gsm_id FROM geo_samples s
        JOIN geo_sample_qualification sq USING(gsm_id)
        JOIN geo_qualification q ON q.gse_id=s.gse_id
        WHERE s.gse_id=? AND lower(sq.qualification)='include' AND lower(q.qualification)='include'
        ORDER BY s.gsm_id""", [gse]).fetchall()
    required = [str(row[0]) for row in required_rows]
    registered = con.execute("SELECT COUNT(*) FROM geo_samples WHERE gse_id=?", [gse]).fetchone()[0]
    dataset_exists = con.execute("SELECT 1 FROM geo_datasets WHERE gse_id=?", [gse]).fetchone() is not None
    not_required = int(registered) - len(required)
    latest = _latest_samples(con, gse)
    attempts = _attempt_evidence(con, gse)
    evidence = _evidence_for(gse, args.report_root, args.anndata_root, required)
    manifest_files, manifest_issues = _manifest(args.download_root, gse, args.verify_sha256)
    issues.extend(manifest_issues)
    gsms: list[dict[str, Any]] = []
    unresolved: list[dict[str, str]] = []
    counts = {category: 0 for category in CATEGORIES}
    for gsm in required:
        row = latest.get(gsm)
        canonical_path = args.anndata_root / gse / f"{gsm}.h5ad"
        path = canonical_path
        present = path.is_file()
        report = evidence.get(gsm, {})
        report_status = str(report.get("status", ""))
        report_ref = str(report.get("ref", ""))
        report_record = report.get("record", {})
        gsm_attempts = attempts.get(gsm, [])
        status = str(row[1]).lower() if row else ""
        if not row and report_status:
            row = (None, report_status, report_record.get("adapter_name"), report_record.get("output_path"),
                   report_record.get("n_obs"), report_record.get("n_vars"), report.get("run_id"),
                   report_record.get("error_category"), report_record.get("error"))
            status = report_status.lower()
        claims_success = status == "success" or report_status.lower() == "success"
        if present:
            h5_checks, n_obs, n_vars = verify_h5ad(path, schema, schema_hash, gse,
                int(row[4]) if row and row[4] is not None else None,
                int(row[5]) if row and row[5] is not None else None)
        else:
            h5_checks, n_obs, n_vars = [], None, None
        if present and row and status == "success" and n_obs is not None and row[4] is None and row[5] is None:
            _check(h5_checks, "report_or_db_dimensions", True, "dimensions read from H5AD")
        valid = present and bool(h5_checks) and all(item["ok"] for item in h5_checks)
        adapter_reasons = {"no_matching_adapter", "needs_adapter"}
        adapter_signals = {
            status, str(row[7] or "").lower() if row else "",
            str(row[8] or "").lower() if row else "",
            str(report_record.get("error_category", "")).lower(),
            str(report_record.get("detail", "")).lower(),
        }
        adapter_signals.update(str(item.get("error_category") or "").lower() for item in gsm_attempts)
        adapter_family = not claims_success and bool(adapter_signals & adapter_reasons)
        procedure_proven = _has_review_proof(review_proof, gse, gsm)
        if claims_success and not present:
            category = "claimed_success_missing_on_disk"
            issues.append({"code": category, "gsm_id": gsm, "detail": f"success claimed but file missing: {path}"})
        elif (((present and not row) or (not present and not row))
              and report_status == "unresolved"):
            category = "unresolved_recorded"
            reason = str(report_record.get("detail", "unresolved evidence"))
            unresolved.append({"gsm_id": gsm, "reason": reason, "detail": reason})
        elif valid and status in UNRESOLVED_STATUSES and row and (row[7] or row[8]) and not adapter_family:
            category = "unresolved_recorded"
            reason = str(row[7] or row[8])
            unresolved.append({"gsm_id": gsm, "reason": reason, "detail": str(row[8] or row[7])})
        elif present and not valid:
            category = "output_invalid"
            failed = [item for item in h5_checks if not item["ok"]]
            issues.append({"code": category, "gsm_id": gsm, "detail": "; ".join(f"{c['check']}: {c['detail']}" for c in failed)})
        elif adapter_family:
            category = "unresolved_recorded" if procedure_proven else "procedure_not_recorded"
            reason = str((row[7] or row[8]) if row else report_record.get("detail", report_status))
            detail = str((row[8] or row[7]) if row else report_record.get("detail", report_status))
            if procedure_proven:
                unresolved.append({"gsm_id": gsm, "reason": reason, "detail": detail})
            else:
                issues.append({"code": category, "gsm_id": gsm,
                               "detail": "Adapter-family unresolved evidence requires a review_results*.json case with verdict external_workflow_required or procedure.missing_adapter.discovery_contracts_reviewed, generalization_assessment, and outcome."})
        elif present and not row and not report_status:
            category = "mapping_unproven"
            issues.append({"code": category, "gsm_id": gsm, "detail": "H5AD exists without import sample row or report provenance"})
        elif valid and claims_success:
            category = "verified_loaded"
        elif ((status in UNRESOLVED_STATUSES and row and (row[7] or row[8]))
              or report_status.lower() in UNRESOLVED_STATUSES or report_status == "unresolved"
              or any(item["error_category"] or item["error"] for item in gsm_attempts)):
            category = "unresolved_recorded"
            attempt_cause = next((item for item in gsm_attempts if item["error_category"] or item["error"]), {})
            reason = (str(row[7] or row[8]) if row and (row[7] or row[8])
                      else str(report_record.get("detail", report_status)) if report_status
                      else str(attempt_cause.get("error_category") or attempt_cause.get("status")))
            detail = (str(row[8] or row[7]) if row and (row[7] or row[8])
                      else str(report_record.get("detail", report_status)) if report_status
                      else str(attempt_cause.get("error", attempt_cause)))
            unresolved.append({"gsm_id": gsm, "reason": reason, "detail": detail})
        elif ((not row and not report_status)
              or (status in UNRESOLVED_STATUSES and not (row[7] or row[8]))):
            category = "never_attempted"
            issues.append({"code": category, "gsm_id": gsm, "detail": "required GSM has no output, import status, or concrete cause evidence"})
        else:
            category = "unresolved_recorded"
            reason = str((row[7] or row[8]) if row else report_status or "report evidence")
            unresolved.append({"gsm_id": gsm, "reason": reason, "detail": str(row[8] if row else report_ref)})
        counts[category] += 1
        refs = [str(report_ref)] if report_ref else []
        if row:
            refs.append(f"db:run:{row[6]}:sample:{gsm}")
        refs.extend(f"db:run:{item['run_id']}:attempt:{item['adapter_name']}:{item['source_relative_path']}" for item in gsm_attempts)
        reported_path = (str(row[3]) if row and row[3] else
                         str(report_record.get("output_path")) if report_record.get("output_path") else None)
        gsms.append({"gsm_id": gsm, "category": category,
            "run_id": row[6] if row else None, "adapter_name": row[2] if row else None,
            "output_path": str(path) if present else reported_path or str(path),
            "n_obs_db": row[4] if row and row[4] is not None else n_obs,
            "n_vars_db": row[5] if row and row[5] is not None else n_vars,
            "h5ad_checks": h5_checks, "evidence_refs": refs})
    if sum(counts.values()) + not_required != registered or len({item["gsm_id"] for item in gsms}) != len(required):
        issues.append({"code": "unclassified_gsm", "gsm_id": None,
                       "detail": f"required + not-required partition mismatch: {sum(counts.values())}+{not_required}!={registered}"})
    qualification_note = None if decision == "include" else f"dataset qualification is {decision or 'missing'}; required GSM count is {len(required)}"
    if not dataset_exists or decision is None:
        issues.append({"code":"unknown_gse","gsm_id":None,
                       "detail":"requested GSE is absent from geo_datasets or geo_qualification"})
    for item in issues:
        item.setdefault("gse_id", gse)
    return {"gse_id":gse,"dataset_qualification":decision,"qualification_note":qualification_note,
        "required_gsm_count":len(required),"not_required_gsm_count":not_required,
        "category_counts":counts,"gsms":gsms,"unresolved":unresolved,
        "manifest_files":manifest_files,"issues":issues}


def audit(args: argparse.Namespace) -> dict[str, Any]:
    """Reconcile database claims, H5AD structure, manifests, and evidence read-only."""
    schema_bytes = args.schema.read_bytes()
    schema = json.loads(schema_bytes)
    if schema.get("status") != "canonical" or "anndata_contract" not in schema:
        raise ValueError("schema is not a canonical AnnData contract")
    schema_hash = hashlib.sha256(schema_bytes).hexdigest()
    review_root = args.review_root if args.review_root is not None else args.report_root
    review_artifacts = _review_artifacts(review_root)
    review_proof = _review_proof_by_gse(review_artifacts)
    with args.db.open("rb") as db_stream:
        db_md5 = hashlib.file_digest(db_stream, "md5").hexdigest()
    con = duckdb.connect(str(args.db), read_only=True)
    try:
        if args.all:
            db_gses = {str(row[0]) for row in con.execute("""SELECT DISTINCT s.gse_id FROM geo_samples s
                JOIN geo_sample_qualification sq USING(gsm_id) JOIN geo_qualification q ON q.gse_id=s.gse_id
                WHERE lower(sq.qualification)='include' AND lower(q.qualification)='include'""").fetchall()}
            for root in (args.anndata_root, args.download_root):
                if root.is_dir():
                    db_gses.update(path.name for path in root.iterdir() if path.is_dir() and re.fullmatch(r"GSE\d+", path.name))
            db_gses.update(str(gse).upper() for gse in args.gse)
            gses = sorted(db_gses)
        else:
            gses = sorted({str(gse).upper() for gse in args.gse})
        datasets = [_audit_dataset(con, gse, args, schema, schema_hash, review_proof) for gse in gses]
    finally:
        con.close()
    issues = [item for dataset in datasets for item in dataset["issues"]]
    totals = {
        category: sum(dataset["category_counts"][category] for dataset in datasets)
        for category in CATEGORIES
    }
    totals["not_required"] = sum(dataset["not_required_gsm_count"] for dataset in datasets)
    totals["issues"] = len(issues)
    return {"tool":"geo_anndata_audit","schema_version":VERSION,
        "generated_at_utc":datetime.now(UTC).isoformat(),"read_only":True,"db_path":str(args.db),
        "db_md5":db_md5,"anndata_root":str(args.anndata_root),
        "downloads_root":str(args.download_root),"schema_sha256":schema_hash,
        "review_artifacts":[str(path) for path in review_artifacts],"datasets":datasets,
        "totals":totals,"issues":issues,"exit_code":1 if issues else 0}


def main(argv: list[str] | None = None) -> int:
    """Run the read-only audit and emit its JSON envelope."""
    parser = build_parser()
    args = parser.parse_args(argv)
    if not args.gse and not args.all:
        parser.error("provide --gse or --all")
    try:
        payload = audit(args)
        rendered = json.dumps(payload, ensure_ascii=False, indent=2 if args.pretty else None)
        if args.output:
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_text(rendered + "\n", encoding="utf-8")
        else:
            print(rendered)
        return int(payload["exit_code"])
    except Exception as exc:  # noqa: BLE001 - CLI boundary must keep errors machine-readable.
        print(json.dumps({"tool":"geo_anndata_audit","error":"audit_failed","detail":str(exc)}, ensure_ascii=False))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
