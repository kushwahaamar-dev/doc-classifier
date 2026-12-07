#!/usr/bin/env python3
"""
Repeatable benchmark for doc-classifier hot paths:
1. AuditLogger SQLite write/review/lookup/statistics workload
2. AuditLogger.get_statistics() on a 500-row database
3. PolicyRAG.get_policy_context() repeated prompt-context assembly
4. ContentSafetyValidator._pattern_based_check() on multi-page documents

Run with:
    /Users/amar/Codes/ak/_overhaul/.venv/bin/python benchmarks/bench_hotpaths.py
"""
import os
import statistics
import sys
import tempfile
import time
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ.setdefault("GEMINI_API_KEY", "bench-only-key")

# Provide lightweight shims only when optional third-party packages are absent
# so we benchmark the exact production hot-path logic without external APIs.
try:
    import dotenv  # noqa: F401
except ModuleNotFoundError:
    mod = types.ModuleType("dotenv")
    mod.load_dotenv = lambda *a, **kw: False
    sys.modules["dotenv"] = mod

try:
    import google.generativeai  # noqa: F401
except ModuleNotFoundError:
    g = types.ModuleType("google")
    genai = types.ModuleType("google.generativeai")
    genai.configure = lambda **kw: None
    genai.GenerativeModel = lambda *a, **kw: object()
    genai_types = types.ModuleType("google.generativeai.types")
    genai_types.HarmCategory = types.SimpleNamespace(
        HARM_CATEGORY_HARASSMENT=1,
        HARM_CATEGORY_HATE_SPEECH=2,
        HARM_CATEGORY_SEXUALLY_EXPLICIT=3,
        HARM_CATEGORY_DANGEROUS_CONTENT=4,
    )
    genai_types.HarmBlockThreshold = types.SimpleNamespace(BLOCK_NONE=0)
    g.generativeai = genai
    ai = types.ModuleType("google.ai")
    gl = types.ModuleType("google.ai.generativelanguage_v1beta")
    gl_types = types.ModuleType("google.ai.generativelanguage_v1beta.types")
    gl_types.File = object
    sys.modules["google"] = g
    sys.modules["google.generativeai"] = genai
    sys.modules["google.generativeai.types"] = genai_types
    sys.modules["google.ai"] = ai
    sys.modules["google.ai.generativelanguage_v1beta"] = gl
    sys.modules["google.ai.generativelanguage_v1beta.types"] = gl_types

from src.audit_logger import AuditLogger
from src.classification.policy_rag import PolicyRAG
from src.classification.content_safety import ContentSafetyValidator

RUNS = 7


def _report(name: str, samples_ms: list[float]) -> None:
    med = statistics.median(samples_ms)
    mn = min(samples_ms)
    mx = max(samples_ms)
    stdev = statistics.stdev(samples_ms) if len(samples_ms) > 1 else 0.0
    print(f"{name:44s} | runs={len(samples_ms)} | median={med:8.2f} ms | min={mn:7.2f} | max={mx:7.2f} | stdev={stdev:6.2f}")


def bench_audit_logger_mixed() -> list[float]:
    categories = ["PUBLIC", "SENSITIVE", "CONFIDENTIAL", "UNSAFE"]
    statuses = ["AUTO_APPROVED", "REQUIRES_REVIEW"]
    samples = []
    for _ in range(RUNS):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "bench_audit.db"
            logger = AuditLogger(db_path=db_path)
            t0 = time.perf_counter()
            for i in range(150):
                logger.log_classification(
                    {
                        "document_id": f"doc-{i:04d}",
                        "file_name": f"file_{i}.pdf",
                        "final_category": categories[i % 4],
                        "confidence_score": 0.75 + (i % 25) * 0.01,
                        "reasoning_summary": "Benchmark classification summary",
                        "citation_snippet": f"Page {(i % 10) + 1}, Block {i % 5}",
                        "hitl_status": statuses[i % 2],
                        "validation_consensus": (i % 2 == 0),
                        "dual_validation_results": {"pass1": 0.92, "pass2": 0.91},
                    },
                    processing_time=0.45,
                    blockchain_record={"transaction_hash": f"tx_{i}", "audit_hash": f"ah_{i}"},
                )
            for i in range(0, 150, 3):
                logger.log_hitl_review(
                    document_id=f"doc-{i:04d}",
                    original_category=categories[i % 4],
                    corrected_category=categories[(i + 1) % 4],
                    reviewer_name="SME",
                    notes="Verified",
                )
            for i in range(50):
                logger.get_classification(f"doc-{i:04d}")
            for _ in range(20):
                logger.get_statistics()
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            if hasattr(logger, "close"):
                logger.close()
            samples.append(elapsed_ms)
    return samples


def bench_audit_statistics() -> list[float]:
    categories = ["PUBLIC", "SENSITIVE", "CONFIDENTIAL", "UNSAFE"]
    statuses = ["AUTO_APPROVED", "REQUIRES_REVIEW", "REVIEWED"]
    samples = []
    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "bench_stats.db"
        logger = AuditLogger(db_path=db_path)
        for i in range(500):
            logger.log_classification(
                {
                    "document_id": f"doc-{i:04d}",
                    "file_name": f"file_{i}.pdf",
                    "final_category": categories[i % 4],
                    "confidence_score": 0.7 + (i % 30) * 0.01,
                    "reasoning_summary": "Summary",
                    "citation_snippet": "Page 1",
                    "hitl_status": statuses[i % 3],
                    "validation_consensus": True,
                },
                processing_time=0.5,
            )
        # Warmup
        logger.get_statistics()
        for _ in range(RUNS):
            t0 = time.perf_counter()
            for _ in range(200):
                logger.get_statistics()
            samples.append((time.perf_counter() - t0) * 1000.0)
        if hasattr(logger, "close"):
            logger.close()
    return samples


def bench_policy_rag_context() -> list[float]:
    rag = PolicyRAG()
    rag.get_policy_context()  # warmup
    samples = []
    for _ in range(RUNS):
        t0 = time.perf_counter()
        for _ in range(200):
            rag.get_policy_context()
        samples.append((time.perf_counter() - t0) * 1000.0)
    return samples


def bench_content_safety_patterns() -> list[float]:
    validator = ContentSafetyValidator()
    clean_doc = (
        "Quarterly enterprise regulatory compliance report covering internal controls, "
        "data governance, financial disclosures, and archival retention schedules. " * 120
    )
    flagged_doc = clean_doc[:4000] + " malware phishing fraud weapon threat " + clean_doc[4000:]
    docs = [clean_doc if i % 2 == 0 else flagged_doc for i in range(200)]
    validator._pattern_based_check(docs[0])  # warmup
    samples = []
    for _ in range(RUNS):
        t0 = time.perf_counter()
        for doc in docs:
            validator._pattern_based_check(doc)
        samples.append((time.perf_counter() - t0) * 1000.0)
    return samples


def main() -> None:
    print("doc-classifier hot-path benchmark")
    print("-" * 106)
    _report("audit_logger_mixed (150w+50rev+50r+20st)", bench_audit_logger_mixed())
    _report("audit_logger_get_statistics (200x/500r)", bench_audit_statistics())
    _report("policy_rag_get_policy_context (200x)", bench_policy_rag_context())
    _report("content_safety_pattern_check (200x18KB)", bench_content_safety_patterns())


if __name__ == "__main__":
    main()
