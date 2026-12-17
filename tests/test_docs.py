"""Slice 8.7: the documents the project is submitted with exist, link to each other and name real things."""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DOCS = ("SYSTEM_AND_TECH_STACK", "VIVA_STUDY_GUIDE", "DEMO", "FINAL_REPORT", "FUTURE_WORK")


def test_every_document_exists_and_is_not_empty():
    for name in DOCS:
        text = (ROOT / "docs" / f"{name}.md").read_text()
        assert len(text) > 1500, name


def test_relative_links_in_the_documents_resolve():
    for path in [ROOT / "README.md", *(ROOT / "docs").glob("*.md")]:
        for target in re.findall(r"\]\(([^)#\s]+)\)", path.read_text()):
            if target.startswith(("http://", "https://", "mailto:")):
                continue
            assert (path.parent / target).resolve().exists(), f"{path.name} links to missing {target}"


def test_the_demo_covers_every_fault_in_the_owners_priority_order():
    text = (ROOT / "docs" / "DEMO.md").read_text()
    order = [text.index(f"### 2.{i} {name}") for i, name in enumerate(
        ["Crash", "Error burst", "Latency", "Dependency failure", "CPU saturation", "Memory pressure"], start=1)]
    assert order == sorted(order)


def test_the_study_guide_and_system_document_name_the_real_modules():
    for name in ("services/recovery_controller", "recovery_agent", "strategy", "calibration", "ml"):
        assert (ROOT / name).exists(), name
    guide = (ROOT / "docs" / "VIVA_STUDY_GUIDE.md").read_text()
    for needle in ("Isolation Forest", "dry-run", "kill switch", "held-out", "cause_code"):
        assert needle.lower() in guide.lower(), needle
