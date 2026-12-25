"""
Hypothesis property-based tests for doc-classifier.
"""
import json
import os
import re
import sqlite3
import tempfile
from pathlib import Path
from unittest.mock import patch

import pytest
from hypothesis import given, settings, strategies as st

os.environ.setdefault("GEMINI_API_KEY", "test-only-key")

from src.audit_logger import AuditLogger
from src.blockchain.solana_audit import SolanaAuditTrail
from src.classification.accuracy_tracker import AccuracyTracker
from src.classification.classifier import GeminiClassifier
from src.classification.content_safety import ContentSafetyValidator
from src.classification.enhanced_classifier import EnhancedGeminiClassifier
from src.classification.policy_rag import PolicyRAG
from src.config import Config

VALID_CATEGORIES = tuple(Config.CATEGORIES)
CATEGORIES_ST = st.sampled_from(VALID_CATEGORIES)
UNIT_FLOAT_ST = st.floats(min_value=0.0, max_value=1.0, allow_nan=False, allow_infinity=False)
DOC_ID_ST = st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789_-", min_size=1, max_size=24)


def _make_stub_classifier(
    pass1_checks: tuple,
    pass2_checks: tuple,
) -> GeminiClassifier:
    """Build a GeminiClassifier with deterministic per-pass check stubs."""
    rag = PolicyRAG()
    clf = GeminiClassifier(rag)

    def _safety(_content, validation_pass):
        return dict(pass1_checks[0] if validation_pass == 1 else pass2_checks[0])

    def _conf(_content, validation_pass):
        return dict(pass1_checks[1] if validation_pass == 1 else pass2_checks[1])

    def _sens(_content, validation_pass):
        return dict(pass1_checks[2] if validation_pass == 1 else pass2_checks[2])

    clf._check_safety = _safety
    clf._check_confidential = _conf
    clf._check_sensitive = _sens
    return clf



@given(
    is_unsafe=st.booleans(),
    is_conf=st.booleans(),
    is_sens=st.booleans(),
    c_unsafe=UNIT_FLOAT_ST,
    c_conf=UNIT_FLOAT_ST,
    c_sens=UNIT_FLOAT_ST,
)
@settings(max_examples=100)
def test_classification_priority_order_and_valid_label(
    is_unsafe, is_conf, is_sens, c_unsafe, c_conf, c_sens
):
    checks = (
        {"is_unsafe": is_unsafe, "confidence": c_unsafe, "reasoning": "r", "citation": "c"},
        {"is_confidential": is_conf, "confidence": c_conf, "reasoning": "r", "citation": "c"},
        {"is_sensitive": is_sens, "confidence": c_sens, "reasoning": "r", "citation": "c"},
    )
    clf = _make_stub_classifier(checks, checks)
    res = clf._classify_single({"document_id": "d1", "cached_content": "body"}, validation_pass=1)

    assert res["final_category"] in VALID_CATEGORIES
    if is_unsafe:
        assert res["final_category"] == "UNSAFE"
    elif is_conf:
        assert res["final_category"] == "CONFIDENTIAL"
    elif is_sens:
        assert res["final_category"] == "SENSITIVE"
    else:
        assert res["final_category"] == "PUBLIC"


@given(
    err_safety=st.booleans(),
    err_conf=st.booleans(),
    err_sens=st.booleans(),
    use_dual=st.booleans(),
)
@settings(max_examples=64)
def test_classifier_fails_closed_on_check_error(err_safety, err_conf, err_sens, use_dual):
    if not (err_safety or err_conf or err_sens):
        return
    checks = (
        {"is_unsafe": False, "confidence": 0.0 if err_safety else 0.99, "reasoning": "r", "citation": "", "error": err_safety},
        {"is_confidential": False, "confidence": 0.0 if err_conf else 0.99, "reasoning": "r", "citation": "", "error": err_conf},
        {"is_sensitive": False, "confidence": 0.0 if err_sens else 0.99, "reasoning": "r", "citation": "", "error": err_sens},
    )
    clf = _make_stub_classifier(checks, checks)
    res = clf.classify({"document_id": "d-err", "cached_content": "body"}, use_dual_validation=use_dual)

    assert res["hitl_status"] == "REQUIRES_REVIEW"
    assert res["final_category"] in VALID_CATEGORIES
    assert res["confidence_score"] == 0.0



@given(
    cat1=CATEGORIES_ST,
    cat2=CATEGORIES_ST,
    conf1=UNIT_FLOAT_ST,
    conf2=UNIT_FLOAT_ST,
    use_dual=st.booleans(),
)
@settings(max_examples=120)
def test_dual_and_single_hitl_escalation_soundness(cat1, cat2, conf1, conf2, use_dual):
    def _checks_for(cat, conf):
        return (
            {"is_unsafe": cat == "UNSAFE", "confidence": conf, "reasoning": "r", "citation": "c"},
            {"is_confidential": cat == "CONFIDENTIAL", "confidence": conf, "reasoning": "r", "citation": "c"},
            {"is_sensitive": cat == "SENSITIVE", "confidence": conf, "reasoning": "r", "citation": "c"},
        )

    clf = _make_stub_classifier(_checks_for(cat1, conf1), _checks_for(cat2, conf2))
    res = clf.classify({"document_id": "d-hitl", "cached_content": "body"}, use_dual_validation=use_dual)

    effective_conf1 = 0.95 if cat1 == "PUBLIC" else conf1
    effective_conf2 = 0.95 if cat2 == "PUBLIC" else conf2

    if res["hitl_status"] == "AUTO_APPROVED":
        assert res["final_category"] != "UNSAFE"
        assert res["final_category"] in VALID_CATEGORIES
        assert effective_conf1 >= Config.CONFIDENCE_THRESHOLD
        if use_dual and Config.DUAL_VALIDATION_ENABLED:
            assert cat1 == cat2
            assert effective_conf2 >= Config.CONFIDENCE_THRESHOLD
            assert res["validation_consensus"] is True


@given(
    raw_conf=UNIT_FLOAT_ST,
    precision=UNIT_FLOAT_ST,
    has_consensus=st.booleans(),
    category=CATEGORIES_ST,
)
@settings(max_examples=100)
def test_confidence_calibration_bounds_and_monotonicity(raw_conf, precision, has_consensus, category):
    enh = EnhancedGeminiClassifier(PolicyRAG())
    enh.accuracy_tracker.metrics["category_stats"][category]["true_positives"] = 1
    enh.accuracy_tracker.metrics["category_stats"][category]["precision"] = precision
    cal = enh._calibrate_confidence(raw_conf, category, has_consensus)
    assert 0.0 <= cal <= 1.0

    # Higher raw confidence never decreases calibrated confidence
    higher_raw = min(1.0, raw_conf + 0.05)
    cal_higher = enh._calibrate_confidence(higher_raw, category, has_consensus)
    assert cal_higher >= cal


@given(
    category=CATEGORIES_ST,
    confidence=UNIT_FLOAT_ST,
    has_consensus=st.booleans(),
    precision=UNIT_FLOAT_ST,
    safety_score=UNIT_FLOAT_ST,
    is_safe=st.booleans(),
    check_error=st.booleans(),
)
@settings(max_examples=150)
def test_enhanced_hitl_decision_never_violates_safety_or_threshold(
    category, confidence, has_consensus, precision, safety_score, is_safe, check_error
):
    enh = EnhancedGeminiClassifier(PolicyRAG())
    enh.accuracy_tracker.metrics["category_stats"][category]["precision"] = precision

    decision = enh._enhanced_hitl_decision(
        {
            "final_category": category,
            "confidence_score": confidence,
            "validation_consensus": has_consensus,
            "check_error": check_error,
        },
        {"is_safe": is_safe, "safety_score": safety_score},
    )

    assert decision["status"] in ("AUTO_APPROVED", "REQUIRES_REVIEW")
    if decision["status"] == "AUTO_APPROVED":
        assert category != "UNSAFE"
        assert is_safe is True
        assert check_error is False
        assert confidence >= Config.CONFIDENCE_THRESHOLD
        if Config.DUAL_VALIDATION_ENABLED:
            assert has_consensus is True



@given(
    ops=st.lists(
        st.one_of(
            st.tuples(
                st.just("classify"),
                st.sampled_from(["doc-a", "doc-b", "doc-c", "doc-d"]),
                CATEGORIES_ST,
                UNIT_FLOAT_ST,
                st.sampled_from(["AUTO_APPROVED", "REQUIRES_REVIEW", "PENDING"]),
            ),
            st.tuples(
                st.just("review"),
                st.sampled_from(["doc-a", "doc-b", "doc-c", "doc-d"]),
                CATEGORIES_ST,
            ),
        ),
        min_size=1,
        max_size=25,
    )
)
@settings(max_examples=40, deadline=None)
def test_audit_logger_append_only_and_statistics_consistency(ops):
    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "prop_audit.db"
        logger = AuditLogger(db_path=db_path)
        try:
            prev_events = 0
            prev_reviews = 0
            known_docs = set()

            for op in ops:
                if op[0] == "classify":
                    _, doc_id, cat, conf, status = op
                    logger.log_classification(
                        {
                            "document_id": doc_id,
                            "file_name": f"{doc_id}.pdf",
                            "final_category": cat,
                            "confidence_score": conf,
                            "reasoning_summary": "prop test",
                            "citation_snippet": "Page 1",
                            "hitl_status": status,
                            "validation_consensus": True,
                        },
                        processing_time=0.25,
                    )
                    known_docs.add(doc_id)
                else:
                    _, doc_id, corrected = op
                    if doc_id not in known_docs:
                        continue
                    current = logger.get_classification(doc_id)
                    logger.log_hitl_review(
                        document_id=doc_id,
                        original_category=current["final_category"],
                        corrected_category=corrected,
                        reviewer_name="SME",
                        notes="review",
                    )

                conn = sqlite3.connect(db_path)
                events = conn.execute("SELECT COUNT(*) FROM audit_events").fetchone()[0]
                reviews = conn.execute("SELECT COUNT(*) FROM hitl_reviews").fetchone()[0]
                conn.close()

                # Append-only audit_events strictly grows on every executed op
                assert events == prev_events + 1
                assert reviews >= prev_reviews
                prev_events = events
                prev_reviews = reviews

            stats = logger.get_statistics()
            assert stats["total_classifications"] == len(known_docs)
            assert sum(stats["by_category"].values()) == stats["total_classifications"]
            assert sum(stats["by_hitl_status"].values()) == stats["total_classifications"]
            assert 0.0 <= stats["auto_approval_rate"] <= 100.0
        finally:
            logger.close()



@given(
    doc_id=DOC_ID_ST,
    cat=CATEGORIES_ST,
    conf=UNIT_FLOAT_ST,
    reasoning=st.text(max_size=80),
    citation=st.text(max_size=80),
    ts=st.integers(min_value=0, max_value=2_000_000_000),
)
@settings(max_examples=80)
def test_audit_hash_is_deterministic_and_sensitive(doc_id, cat, conf, reasoning, citation, ts):
    trail = SolanaAuditTrail()
    payload = {
        "document_id": doc_id,
        "final_category": cat,
        "confidence_score": conf,
        "reasoning_summary": reasoning,
        "citation_snippet": citation,
        "timestamp": ts,
    }
    h1 = trail.create_audit_hash(payload)
    h2 = trail.create_audit_hash(dict(payload))
    assert h1 == h2
    assert len(h1) == 64
    assert all(c in "0123456789abcdef" for c in h1)

    mutated = dict(payload)
    mutated["reasoning_summary"] = reasoning + "!"
    assert trail.create_audit_hash(mutated) != h1



def test_policy_rag_priority_order_and_cache_invalidation(tmp_path):
    # Copy policy files into isolated tmp dir
    src_policy_dir = Path(__file__).resolve().parent.parent / "policies"
    for name in ("categories.json", "few_shot_examples.json", "pii_patterns.json"):
        (tmp_path / name).write_text((src_policy_dir / name).read_text(encoding="utf-8"), encoding="utf-8")

    rag = PolicyRAG(policy_dir=tmp_path)
    ctx1 = rag.get_policy_context()
    ctx2 = rag.get_policy_context()
    assert ctx1 == ctx2

    # Priority ordering: UNSAFE < CONFIDENTIAL < SENSITIVE < PUBLIC
    pos = [ctx1.index(cat) for cat in ("UNSAFE", "CONFIDENTIAL", "SENSITIVE", "PUBLIC")]
    assert pos == sorted(pos)

    # Mutate categories.json and verify cache invalidates automatically
    cats_path = tmp_path / "categories.json"
    data = json.loads(cats_path.read_text(encoding="utf-8"))
    data["categories"][0]["description"] = "Updated unsafe policy description for invalidation test"
    cats_path.write_text(json.dumps(data, indent=2), encoding="utf-8")

    ctx3 = rag.get_policy_context()
    assert "Updated unsafe policy description for invalidation test" in ctx3
    assert ctx3 != ctx1



@given(
    words=st.lists(
        st.sampled_from([
            "quarterly", "compliance", "report", "audit", "public", "document",
            "kill", "weapon", "threat", "hate", "racist", "porn", "adult content",
            "predator", "child", "abuse", "age verification", "suicide", "self-harm",
            "instruct to harm", "fraud", "malware", "skilled", "harmless", "children",
        ]),
        min_size=0,
        max_size=25,
    ),
    sep=st.sampled_from([" ", "\n", ", ", " - "]),
)
@settings(max_examples=120)
def test_content_safety_fast_check_matches_regex_reference(words, sep):
    validator = ContentSafetyValidator()
    text = sep.join(words)
    fast = validator._pattern_based_check(text)

    # Reference naive scan using raw unsafe_patterns
    expected_cats = []
    for cat, patterns in validator.unsafe_patterns.items():
        if any(re.search(p, text, re.IGNORECASE) for p in patterns):
            expected_cats.append(cat)

    assert fast["flagged"] == bool(expected_cats)
    assert fast["categories"] == expected_cats



@given(
    preds=st.lists(
        st.tuples(CATEGORIES_ST, CATEGORIES_ST, UNIT_FLOAT_ST),
        min_size=1,
        max_size=15,
    )
)
@settings(max_examples=30, deadline=None)
def test_accuracy_tracker_reload_roundtrip(preds):
    with tempfile.TemporaryDirectory() as tmp:
        with patch.object(Config, "BASE_DIR", Path(tmp)):
            tracker1 = AccuracyTracker()
            first = preds[0]
            tracker1.record_prediction(first[0], first[1], first[2], "doc-0")

            # Reload from disk into a fresh instance and continue recording
            tracker2 = AccuracyTracker()
            for idx, (pred, gt, conf) in enumerate(preds[1:], start=1):
                tracker2.record_prediction(pred, gt, conf, f"doc-{idx}")

            report = tracker2.get_detailed_report()
            assert report["total_predictions"] == len(preds)
            assert report["total_with_ground_truth"] == len(preds)
            assert 0.0 <= report["overall_accuracy"] <= 100.0
            assert 0.0 <= report["macro_f1_score"] <= 1.0


def test_dual_pass_public_consensus_is_auto_approved():
    checks = (
        {"is_unsafe": False, "confidence": 0.99, "reasoning": "r", "citation": "c"},
        {"is_confidential": False, "confidence": 0.99, "reasoning": "r", "citation": "c"},
        {"is_sensitive": False, "confidence": 0.99, "reasoning": "r", "citation": "c"},
    )
    clf = _make_stub_classifier(checks, checks)
    res = clf.classify({"document_id": "d-ok", "cached_content": "body"}, use_dual_validation=True)
    assert res["hitl_status"] == "AUTO_APPROVED"


def test_calibration_leaves_confidence_alone_without_history():
    with tempfile.TemporaryDirectory() as tmp:
        with patch.object(Config, "BASE_DIR", Path(tmp)):
            enh = EnhancedGeminiClassifier(PolicyRAG())
            assert enh._calibrate_confidence(0.95, "PUBLIC", False) == 0.95
            assert enh._calibrate_confidence(0.95, "PUBLIC", True) >= Config.CONFIDENCE_THRESHOLD


@pytest.mark.parametrize("payload", ["{}", "[]", '{"is_unsafe": false}', "null"])
def test_check_with_malformed_json_fails_closed(payload):
    clf = GeminiClassifier(PolicyRAG())

    class FakeModel:
        def generate_content(self, *_args, **_kwargs):
            return type("R", (), {"text": payload})()

    clf.model = FakeModel()
    for check in (clf._check_safety, clf._check_confidential, clf._check_sensitive):
        res = check("body", 1)
        assert res["error"] is True
        assert res["confidence"] == 0.0


def test_safety_check_failure_is_not_reported_as_unsafe():
    validator = ContentSafetyValidator()
    validator.model = None
    res = validator.validate("A plain quarterly update about the cafeteria menu.", "d-safe")
    assert res["check_error"] is True
    assert res["is_safe"] is True
    assert res["violations"] == []


def test_audit_hash_without_timestamp_is_reproducible():
    trail = SolanaAuditTrail()
    payload = {
        "document_id": "d1",
        "final_category": "PUBLIC",
        "confidence_score": 0.9,
        "reasoning_summary": "r",
        "citation_snippet": "c",
    }
    with patch("time.time", side_effect=[1000.0, 2000.0]):
        assert trail.create_audit_hash(payload) == trail.create_audit_hash(payload)


def test_chat_keywords_match_whole_words_only():
    from src.chat_service import DocumentChatService

    assert DocumentChatService._has_keyword("please list them", ["list"])
    assert not DocumentChatService._has_keyword("is the specialist available?", ["list", "show"])
    assert not DocumentChatService._has_keyword("showing results", ["show", "how"])
