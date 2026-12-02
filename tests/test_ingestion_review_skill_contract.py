"""Contract tests for the ingestion-review loop integration.

Asserts the review skill exists with its root-cause taxonomy, the pipeline
skill wires the post-seal ingestion loop (steps 14-19, cycle cap, gates),
the ingestion skill names its companion stages, and every audit CLI flag
embedded in the SKILL.md prose actually exists on the tool (CLI parity).
"""
from __future__ import annotations

import re
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
REVIEW_SKILL = REPO_ROOT / ".agents" / "skills" / "sc-dataset-anndata-ingestion-review" / "SKILL.md"
PIPELINE_SKILL = REPO_ROOT / ".agents" / "skills" / "sc-dataset-pipeline" / "SKILL.md"
INGESTION_SKILL = REPO_ROOT / ".agents" / "skills" / "sc-dataset-anndata-ingestion" / "SKILL.md"
TOOL_PATH = REPO_ROOT / ".agents" / "tools" / "sc_dataset" / "geo_anndata_audit.py"

TAXONOMY = (
    "mapping_evidence_missing", "geo_metadata_ambiguous", "format_unsupported",
    "adapter_gap", "external_workflow_required", "loader_or_prepare_bug",
    "output_validation_invalid", "integrity_mismatch", "source_content_invalid",
)
AUDIT_CATEGORIES = (
    "verified_loaded", "claimed_success_missing_on_disk", "output_invalid",
    "mapping_unproven", "unresolved_recorded", "procedure_not_recorded", "never_attempted",
)


def _fm(path: Path) -> tuple[dict, str]:
    text = path.read_text()
    fm = re.match(r"^---\n(.*?)\n---\n", text, re.DOTALL)
    assert fm, f"{path.name} must start with YAML frontmatter"
    return yaml.safe_load(fm.group(1)), text


def test_review_skill_frontmatter_and_sections() -> None:
    fm, text = _fm(REVIEW_SKILL)
    assert fm["name"] == "sc-dataset-anndata-ingestion-review"
    assert fm["description"].lower().startswith("use when")
    for section in ("Position in the pipeline", "Root-cause taxonomy", "Procedure per case",
                    "Controlled improvement rules", "Loop and termination",
                    "Outputs (append-only, per review pass)", "Prohibitions"):
        assert section in text, f"review skill missing section: {section}"


def test_review_skill_taxonomy_complete() -> None:
    text = REVIEW_SKILL.read_text()
    for cause in TAXONOMY:
        assert cause in text, f"taxonomy label missing from review skill: {cause}"
    for verdict in ("resolvable_by_general_fix", "unresolved_after_exhaustion",
                    "external_workflow_required", "resolvable_by_existing_capability"):
        assert verdict in text


def test_review_skill_forbids_guessing_and_db_writes() -> None:
    text = REVIEW_SKILL.read_text().lower()
    assert "no guessing gsm<->file mappings" in text
    assert "read-only" in text and "never direct updates" in text.replace("'", "")
    assert "dataset-specific adapter branches" in text


def test_pipeline_wires_ingestion_loop_steps() -> None:
    _, text = _fm(PIPELINE_SKILL)
    assert "Post-seal AnnData ingestion loop (steps 14-19" in text
    for marker in ("14. **ingestion**", "15. **audit**", "16. **ingestion review**",
                   "17. **controlled fix**", "18. **loop**", "19. **stage end record**"):
        assert marker in text, f"pipeline missing loop step: {marker}"
    assert "at most 3 cycles per stage run" in text
    assert "unchanged inputs is a violation" in text
    assert "geo_anndata_audit.py" in text
    assert "File presence and loader self-status NEVER prove" in text
    for category in AUDIT_CATEGORIES:
        assert category in text, f"pipeline must use real audit category names: {category}"


def test_pipeline_prohibitions_cover_ingestion_loop() -> None:
    text = PIPELINE_SKILL.read_text()
    assert "Never hand-edit `geo_anndata_import_*` rows" in text
    assert "never a manually invoked add-on" in text


def test_ingestion_skill_names_companions() -> None:
    _, text = _fm(INGESTION_SKILL)
    assert tuple(int(x) for x in _fm(INGESTION_SKILL)[0]["version"].split(".")) >= (0, 6, 0)
    assert "sc-dataset-anndata-ingestion-review" in text
    assert "geo_anndata_audit.py" in text
    assert "sc-dataset-pipeline` steps 15-19" in text


def _tool_flags() -> set[str]:
    import sys
    sys.path.insert(0, str(REPO_ROOT / ".agents"))
    from tools.sc_dataset.geo_anndata_audit import build_parser

    parser = build_parser()
    return {a for action in parser._actions for a in action.option_strings}


def test_audit_cli_parity_in_skill_prose() -> None:
    flags = _tool_flags()
    for path in (PIPELINE_SKILL, REVIEW_SKILL, INGESTION_SKILL):
        text = path.read_text()
        for match in re.finditer(r"geo_anndata_audit\.py((?:[ \t]+--[a-z0-9-]+(?:[ =][^\s`]+)?)*)", text):
            for token in re.findall(r"--[a-z0-9-]+", match.group(1)):
                assert token in flags, f"{path.name} references non-existent flag {token}"


def test_audit_categories_match_tool_source() -> None:
    source = TOOL_PATH.read_text()
    declared = re.search(r"CATEGORIES = \((.*?)\)", source, re.DOTALL).group(1)
    names = re.findall(r'"([a-z_]+)"', declared)
    assert tuple(names) == AUDIT_CATEGORIES, "audit categories drifted from contract"


def test_source_content_invalid_rule_present() -> None:
    """GSE140123 lesson: proven mapping + corrupt values => source_content_invalid;
    review skill must define it, ingestion skill must forbid imputing values."""
    review = REVIEW_SKILL.read_text()
    assert "source_content_invalid" in review
    assert "imputing" in review and "never allowed" in review.lower()
    ingestion = INGESTION_SKILL.read_text().lower()
    assert "never zero-fill" in ingestion, "ingestion skill must forbid value imputation"
    assert "content-violation counts" in ingestion


def test_procedure_proof_machine_contract_in_docs() -> None:
    """The audit-enforced procedure proof must be documented verbatim in the
    review skill and mirrored in pipeline + ingestion closure rules."""
    review = REVIEW_SKILL.read_text()
    for token in ("discovery_contracts_reviewed", "generalization_assessment",
                  "format_supported_mapping_missing", "external_workflow_required",
                  "procedure_not_recorded", "NEVER proof"):
        assert token in review, f"review skill missing machine-contract token: {token}"
    pipeline = PIPELINE_SKILL.read_text()
    assert "procedure_not_recorded" in pipeline
    assert "never closure evidence" in pipeline
    assert "needs_adapter" in pipeline and "stays open" in pipeline
    ingestion = INGESTION_SKILL.read_text().lower()
    assert "never closure evidence" in ingestion
