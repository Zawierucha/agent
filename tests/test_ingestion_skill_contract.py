"""Contract tests for the sc-dataset-anndata-ingestion skill file.

These assert the skill mandates an ACTIVE conversion workflow (not triage):
real .h5ad output, reopen validation, the missing-adapter procedure, the
GSM-mapping evidence ladder, adapter generality, and tool paths that exist.
"""
from __future__ import annotations

import re
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
SKILL_PATH = REPO_ROOT / ".agents" / "skills" / "sc-dataset-anndata-ingestion" / "SKILL.md"


def _skill() -> tuple[dict, str]:
    text = SKILL_PATH.read_text()
    fm = re.match(r"^---\n(.*?)\n---\n", text, re.S)
    assert fm, "skill must start with YAML frontmatter"
    return yaml.safe_load(fm.group(1)), text


def test_frontmatter_version_and_triggers() -> None:
    fm, _ = _skill()
    assert fm["name"] == "sc-dataset-anndata-ingestion"
    assert tuple(int(x) for x in fm["version"].split(".")) >= (0, 5, 0), "must be >= 0.5.0"
    desc = fm["description"].lower()
    for token in ("convert", "h5ad", "adapter", "gsm"):
        assert token in desc, f"description must mention {token} for auto-discovery"
    tags = fm.get("metadata", {}).get("hermes", {}).get("tags", [])
    assert "anndata" in tags and "data-ingestion" in tags


def test_skill_requires_real_conversion_not_audit_only() -> None:
    _, text = _skill()
    body = text.lower()
    assert "definition of done" in body
    assert "does not by itself constitute ingestion" in body,         "skill must state that recognizing/adapters/tests/reports alone are not completion"
    assert "must be continued, not filed" in body


def test_missing_adapter_triggers_procedure_not_stop() -> None:
    _, text = _skill()
    body = text.lower()
    assert "missing-adapter procedure" in body
    for step in ("inspect the real structure", "review every registered adapter",
                 "generalized", "never gse/gsm-specific", "tests", "auto-register",
                 "run it on the real data"):
        assert step in body, f"missing-adapter procedure must include: {step}"
    assert "missing dependency\nalone is not a reason to stop" in body or \
        "missing dependency alone is not a reason to stop" in body


def test_missing_gsm_mapping_triggers_evidence_search() -> None:
    _, text = _skill()
    body = text.lower()
    assert "active evidence search" in body and "mandatory before any" in body
    for rung in ("manifest", "catalog", "sample_supplementary_file",
                 "readme", "only on identifiers the source explicitly carries".lower()):
        assert rung in body, f"mapping ladder must reference: {rung}"
    assert "never\nguess or arbitrarily assign" in body or "never guess or arbitrarily assign" in body
    assert "concrete missing information" in body


def test_reopen_validation_required_after_write() -> None:
    _, text = _skill()
    body = text.lower()
    assert "reopen and validate" in body
    assert "double-validates" in body and "fresh read" in body


def test_adapter_generality_policy_retained() -> None:
    _, text = _skill()
    body = text.lower()
    assert "adapter generality" in body
    assert "never by\na geo accession" in body or "never by a geo accession" in body
    assert "same\nadapter" in body or "same adapter" in body


def test_referenced_tools_and_paths_exist() -> None:
    _, text = _skill()
    tools = {"geo_anndata_load.py": ".agents/tools/sc_dataset/geo_anndata_load.py",
             "geo_format_inspect.py": ".agents/tools/sc_dataset/geo_format_inspect.py",
             "anndata_schema.json": "data/anndata_schema.json",
             "geo.duckdb": "data/geo.duckdb"}
    for ref, rel in tools.items():
        assert ref in text, f"skill must reference {ref}"
        assert (REPO_ROOT / rel).exists(), f"referenced path missing: {rel}"


def test_frozen_boundaries_stated() -> None:
    _, text = _skill()
    body = text.lower()
    assert "do not change qualification" in body or "not biological qualification" in body
    assert "never alter matrix semantics" in body, "no semantic forcing allowed"
    assert "contract" in body and "anndata_schema.json" in text


def test_skill_airr_external_workflow_rule() -> None:
    """Contract: AIRR/clonotype files must be classified external_workflow_required,
    never re-run through the missing-adapter procedure (GSE301689 TCR precedent)."""
    fm, text = _skill()
    body = text.lower()
    assert "airr" in body, "skill must name the AIRR/clonotype non-expression class"
    assert "external_workflow_required" in body
    assert "do not route them through the" in body.replace("\u2019", "'"), (
        "skill must forbid missing-adapter retries for external-workflow files")
