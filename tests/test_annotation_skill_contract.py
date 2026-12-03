"""Contract tests for the cell-type annotation stage and pipeline integration.

Asserts: the annotation skill mandates the full procedure and stays
dataset-independent; every documented flag and error code exists in the tool
(real --help, real source literals); the pipeline skill places annotation
after the ingestion loop, delegates the procedure, supports skip/independent
runs, and keeps existing stages intact.
"""
from __future__ import annotations

import re
import subprocess
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
ANNOTATION_SKILL = REPO_ROOT / ".agents" / "skills" / "sc-dataset-cell-annotation" / "SKILL.md"
PIPELINE_SKILL = REPO_ROOT / ".agents" / "skills" / "sc-dataset-pipeline" / "SKILL.md"
TOOL_PATH = REPO_ROOT / ".agents" / "tools" / "sc_dataset" / "geo_anndata_annotate.py"


def _parts(path: Path) -> tuple[dict, str]:
    text = path.read_text(encoding="utf-8")
    fm = re.match(r"^---\n(.*?)\n---\n", text, re.DOTALL)
    assert fm, f"{path.name} must start with YAML frontmatter"
    return yaml.safe_load(fm.group(1)), text


def _help_text() -> str:
    result = subprocess.run(
        [str(REPO_ROOT / ".venv" / "bin" / "python"), str(TOOL_PATH), "--help"],
        cwd=REPO_ROOT, text=True, capture_output=True, check=False,
    )
    assert result.returncode == 0, "annotation tool --help must run without celltypist installed"
    return result.stdout


def test_annotation_skill_frontmatter_and_triggers() -> None:
    fm, _ = _parts(ANNOTATION_SKILL)
    assert fm["name"] == "sc-dataset-cell-annotation"
    assert tuple(int(x) for x in fm["version"].split(".")) >= (0, 1, 0)
    desc = fm["description"].lower()
    for token in ("annotat", "h5ad", "celltypist"):
        assert token in desc
    tags = fm["metadata"]["hermes"]["tags"]
    assert "annotation" in tags and "celltypist" in tags


def test_annotation_skill_sections_and_procedure() -> None:
    _, text = _parts(ANNOTATION_SKILL)
    body = text.lower()
    for section in ("## purpose and scope", "## preconditions", "## inputs and outputs",
                    "## how to invoke the tool", "## model selection",
                    "## validating annotation results", "## low-confidence policy",
                    "## error handling and reporting", "## independence and rerun",
                    "## definition of done", "## known limitations"):
        assert section in body, f"annotation skill must define: {section}"


def test_annotation_skill_is_dataset_independent() -> None:
    _, text = _parts(ANNOTATION_SKILL)
    assert not re.search(r"\bGSE\d+\b|\bGSM\d+\b", text), "no accession-specific content allowed"
    assert not re.search(r"/home/|/Users/|[A-Za-z]:\\", text), "no machine-local paths allowed"


def test_documented_flags_exist_in_cli_help() -> None:
    _, text = _parts(ANNOTATION_SKILL)
    help_text = _help_text()
    documented = set(re.findall(r"`(--[a-z][a-z-]+)`", text))
    assert documented, "annotation skill must document CLI flags"
    for flag in documented:
        assert flag in help_text, f"skill documents {flag} but the tool does not offer it"
    offered = set(re.findall(r"(--[a-z][a-z-]+)", help_text)) - {"-h", "--help"}
    missing = {flag for flag in offered if flag not in documented and flag != "--overwrite"}
    # --force/--overwrite alias pair is documented; every other offered flag must be too
    assert not missing, f"tool offers undocumented flags: {sorted(missing)}"


def test_documented_error_codes_exist_in_tool_source() -> None:
    tool_src = TOOL_PATH.read_text(encoding="utf-8")
    for skill in (ANNOTATION_SKILL, PIPELINE_SKILL):
        _, text = _parts(skill)
        codes = set(re.findall(r"`(E_[A-Z_]+)`", text))
        assert codes, f"{skill.name} must document tool error codes"
        for code in codes:
            assert code in tool_src, f"{skill.name} cites {code} but the tool never emits it"


def test_pipeline_reference_and_stage_ordering() -> None:
    fm, text = _parts(PIPELINE_SKILL)
    assert fm["name"] == "sc-dataset-pipeline"
    assert tuple(int(x) for x in fm["version"].split(".")) >= (0, 3, 0)
    assert "sc-dataset-cell-annotation" in text
    ann = text.index("## Cell-type annotation stage")
    ingest = text.index("## Post-seal AnnData ingestion loop")
    prohib = text.index("## Hard prohibitions")
    assert ingest < ann < prohib, "annotation stage must sit between ingestion loop and prohibitions"
    assert ann < text.index("22. **annotation report**"), "annotation stage numbers must follow ingestion"


def test_pipeline_annotation_after_ingestion_validation() -> None:
    _, text = _parts(PIPELINE_SKILL)
    body = text.lower()
    assert "geo_anndata_annotate.py" in body, "pipeline must reference the annotation tool"
    assert "validation_status='valid'" in body, "admission must require validated artifacts"
    assert "never annotate an unvalidated" in body, "unvalidated files must be refused"
    assert "data/annotated/" in body, "annotated outputs must be separate files"


def test_pipeline_idempotency_and_skip_and_independence() -> None:
    _, text = _parts(PIPELINE_SKILL)
    body = text.lower()
    assert "input_sha256" in text and "already_annotated" in text, "idempotent skip must be defined"
    assert "skippable" in body and "skipped: annotation" in body, "stage must be skippable with reason"
    assert "or delegate to\n    `sc-dataset-cell-annotation`" in text, "stage must delegate to the skill"


def test_pipeline_existing_stages_unchanged() -> None:
    _, text = _parts(PIPELINE_SKILL)
    for anchor in ("## Required order (13 steps, never reorder — search to seal)",
                   "1. **init run**", "13. **seal**",
                   "## Post-seal AnnData ingestion loop (steps 14-19, never reorder)",
                   "14. **ingestion**", "19. **stage end record**",
                   "## Qualification classifier warning", "## GEO accession bucket rule",
                   "## Recovery and resume", "## Completeness gates before reporting"):
        assert anchor in text, f"existing pipeline stage anchor missing: {anchor}"


def test_pipeline_does_not_duplicate_annotation_procedure() -> None:
    _, text = _parts(PIPELINE_SKILL)
    body = text.lower()
    for implementation_detail in ("majority vote", "probability_matrix", "predicted_labels",
                                  "cp10k", "log1p"):
        assert implementation_detail not in body, (
            f"orchestration skill must not inline annotation internals: {implementation_detail}")
