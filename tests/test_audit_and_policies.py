import json
import os
import re
import sqlite3
from pathlib import Path

os.environ.setdefault("GEMINI_API_KEY", "test-only-key")

from src.audit_logger import AuditLogger

ROOT = Path(__file__).resolve().parent.parent
POLICIES_DIR = ROOT / "policies"


def test_policy_json_files_are_valid_and_non_empty():
    for name in ("categories.json", "few_shot_examples.json", "pii_patterns.json"):
        data = json.loads((POLICIES_DIR / name).read_text(encoding="utf-8"))
        assert data, f"{name} must not be empty"


def test_pii_patterns_compile_and_match_examples():
    raw = json.loads((POLICIES_DIR / "pii_patterns.json").read_text(encoding="utf-8"))

    entries = []
    for group in raw.get("pii_patterns", {}).values():
        if isinstance(group, dict):
            entries.extend(group.get("patterns", []))

    assert entries, "expected at least one PII pattern entry"
    for entry in entries:
        compiled = re.compile(entry["regex"], re.IGNORECASE)
        for example in entry.get("examples", []):
            assert compiled.search(example), f"{entry['name']} regex did not match example {example!r}"


def test_audit_logger_persists_classification_and_hitl_review(tmp_path):
    db_path = tmp_path / "audit.db"
    logger = AuditLogger(db_path=db_path)

    record_id = logger.log_classification(
        {
            "document_id": "doc-001",
            "file_name": "contract.pdf",
            "final_category": "Confidential",
            "confidence_score": 0.94,
            "reasoning_summary": "Contains non-disclosure terms and pricing.",
            "citation_snippet": "Confidential Information means...",
            "hitl_status": "PENDING",
            "validation_consensus": True,
            "dual_validation_results": {"pass1": 0.93, "pass2": 0.95},
        },
        processing_time=1.25,
        blockchain_record={"transaction_hash": "tx123", "audit_hash": "hash123"},
    )
    assert record_id is not None and record_id > 0

    review_id = logger.log_hitl_review(
        document_id="doc-001",
        original_category="Confidential",
        corrected_category="Highly Sensitive",
        reviewer_name="QA Reviewer",
        notes="Contains customer PII.",
    )
    assert review_id is not None and review_id > 0

    conn = sqlite3.connect(db_path)
    row = conn.execute(
        "SELECT file_name, final_category, blockchain_tx_hash FROM classifications WHERE document_id = ?",
        ("doc-001",),
    ).fetchone()
    review_count = conn.execute(
        "SELECT COUNT(*) FROM hitl_reviews WHERE document_id = ?", ("doc-001",)
    ).fetchone()[0]
    event_count = conn.execute(
        "SELECT COUNT(*) FROM audit_events WHERE document_id = ?", ("doc-001",)
    ).fetchone()[0]
    conn.close()

    assert row == ("contract.pdf", "Highly Sensitive", "tx123")
    assert review_count == 1
    assert event_count >= 1
