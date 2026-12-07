"""
Policy RAG (Retrieval Augmented Generation) Setup
Manages Gemini File Search Store for policy knowledge base
"""
import json
import time
from pathlib import Path
from typing import Dict, Optional, Tuple

try:
    import google.generativeai as genai
except ImportError:
    genai = None

from ..config import Config


class PolicyRAG:
    """Manages the policy knowledge base using Gemini File Search"""

    _POLICY_FILES = (
        ("categories", "categories.json"),
        ("pii_patterns", "pii_patterns.json"),
        ("few_shot_examples", "few_shot_examples.json"),
    )

    def __init__(self, policy_dir: Optional[Path] = None):
        """Initialize Policy RAG system"""
        if genai is not None and Config.GEMINI_API_KEY:
            genai.configure(api_key=Config.GEMINI_API_KEY)
        self.policy_dir = Path(policy_dir) if policy_dir is not None else Config.POLICY_DIR
        self.uploaded_files = []
        self._policies_cache: Optional[Dict] = None
        self._policies_sig: Optional[Tuple] = None
        self._context_cache: Optional[str] = None
        self._context_sig: Optional[Tuple] = None

    def _file_signature(self) -> Tuple:
        sig = []
        for _, filename in self._POLICY_FILES:
            path = self.policy_dir / filename
            if path.exists():
                st = path.stat()
                sig.append((filename, st.st_mtime_ns, st.st_size))
            else:
                sig.append((filename, None, None))
        return tuple(sig)

    def load_policies(self) -> Dict:
        """Load all policy files with mtime/size cache invalidation."""
        sig = self._file_signature()
        if self._policies_cache is not None and self._policies_sig == sig:
            return self._policies_cache

        policies = {}
        for key, filename in self._POLICY_FILES:
            path = self.policy_dir / filename
            if path.exists():
                with open(path, "r", encoding="utf-8") as f:
                    policies[key] = json.load(f)

        self._policies_cache = policies
        self._policies_sig = sig
        return policies

    def create_policy_document(self) -> str:
        """Create a comprehensive policy document for RAG."""
        policies = self.load_policies()
        parts = [
            "=" * 80,
            "ENTERPRISE DOCUMENT CLASSIFICATION POLICY",
            "=" * 80,
            "",
            "This document contains the complete policy definitions, PII patterns,",
            "and validated examples for the document classification system.",
            "",
        ]

        if "categories" in policies:
            parts.extend(["\n" + "=" * 80, "SECTION 1: CATEGORY DEFINITIONS", "=" * 80 + "\n"])
            for category in policies["categories"]["categories"]:
                parts.append(f"\n### {category['name']} (Priority: {category['priority']})")
                parts.append(f"\nDescription: {category['description']}")
                parts.append("\nCriteria:")
                parts.extend(f"  - {c}" for c in category["criteria"])
                if "pii_indicators" in category:
                    parts.append("\nPII Indicators:")
                    parts.extend(f"  - {p}" for p in category["pii_indicators"])
                parts.append("\nExamples:")
                parts.extend(f"  - {ex}" for ex in category["examples"])
                if "action" in category:
                    parts.append(f"\nRequired Action: {category['action']}")
                parts.append("")

            if "decision_tree" in policies["categories"]:
                dt = policies["categories"]["decision_tree"]
                parts.extend(["\n" + "=" * 80, "CLASSIFICATION DECISION TREE", "=" * 80 + "\n", dt["description"], ""])
                for step in dt["steps"]:
                    parts.extend([
                        f"\nStep {step['step']}: Check for {step['check']}",
                        f"Question: {step['question']}",
                        f"If YES: {step['if_yes']}",
                        f"If NO: {step['if_no']}",
                    ])

        if "pii_patterns" in policies:
            parts.extend(["\n" + "=" * 80, "SECTION 2: PII DETECTION PATTERNS", "=" * 80 + "\n"])
            pii_data = policies["pii_patterns"]["pii_patterns"]
            for label, key in (
                ("HIGH RISK PII (CONFIDENTIAL)", "high_risk"),
                ("MEDIUM RISK PII (SENSITIVE)", "medium_risk"),
            ):
                parts.append(f"\n### {label}")
                parts.append(f"Description: {pii_data[key]['description']}\n")
                for pattern in pii_data[key]["patterns"]:
                    parts.append(f"- {pattern['name']}: {pattern['severity']}")
                    parts.append(f"  Examples: {', '.join(pattern['examples'])}")

            for label, key in (
                ("FINANCIAL/CONFIDENTIAL INDICATORS", "financial_indicators"),
                ("TECHNICAL/CONFIDENTIAL INDICATORS", "technical_indicators"),
            ):
                parts.append(f"\n### {label}")
                parts.extend(f"  - {kw}" for kw in pii_data[key]["keywords"])

        if "few_shot_examples" in policies:
            parts.extend([
                "\n" + "=" * 80,
                "SECTION 3: VALIDATED CLASSIFICATION EXAMPLES",
                "=" * 80 + "\n",
                "These are SME-validated examples demonstrating correct classification:\n",
            ])
            for idx, ex in enumerate(policies["few_shot_examples"]["few_shot_examples"], 1):
                parts.extend([
                    f"\n### Example {idx}: {ex['document_type']}",
                    f"Content: {ex['content_snippet']}",
                    f"Classification: {ex['classification']}",
                    f"Confidence: {ex['confidence']}",
                    f"Reasoning: {ex['reasoning']}",
                    f"Citations: {ex['citations']}",
                    "",
                ])

        policy_doc_path = self.policy_dir / "compiled_policy.txt"
        with open(policy_doc_path, "w", encoding="utf-8") as f:
            f.write("\n".join(parts))
        return str(policy_doc_path)

    def upload_policy_to_gemini(self) -> str:
        """Upload policy document to Gemini File API."""
        if genai is None:
            raise RuntimeError("google-generativeai is required to upload policies to Gemini")
        policy_path = self.create_policy_document()
        uploaded_file = genai.upload_file(
            path=policy_path,
            display_name="Enterprise Classification Policy",
        )
        while uploaded_file.state.name == "PROCESSING":
            time.sleep(2)
            uploaded_file = genai.get_file(uploaded_file.name)

        if uploaded_file.state.name == "FAILED":
            raise ValueError(f"File processing failed: {uploaded_file.state.name}")

        self.uploaded_files.append(uploaded_file)
        return uploaded_file.uri

    def get_policy_context(self) -> str:
        """Get cached formatted policy context for prompts."""
        sig = self._file_signature()
        if self._context_cache is not None and self._context_sig == sig:
            return self._context_cache

        policies = self.load_policies()
        context_parts = [
            "You have access to the Enterprise Classification Policy document via RAG.",
            "Use this policy to ground your classification decisions.",
            "",
            "Key Categories (in priority order):",
        ]
        if "categories" in policies:
            for cat in policies["categories"]["categories"]:
                context_parts.append(f"  {cat['priority']}. {cat['name']}: {cat['description']}")

        context_parts.extend([
            "",
            "IMPORTANT: Follow the decision tree in the policy document:",
            "  1. Check UNSAFE first (highest priority)",
            "  2. Then check CONFIDENTIAL",
            "  3. Then check SENSITIVE",
            "  4. Default to PUBLIC only if none of the above apply",
        ])
        context = "\n".join(context_parts)
        self._context_cache = context
        self._context_sig = sig
        return context

    def add_hitl_example(
        self,
        document_content: str,
        classification: str,
        reasoning: str,
        citations: str,
        document_type: str = "HITL Validated",
    ):
        """Add a new SME-validated example to the knowledge base."""
        examples_path = self.policy_dir / "few_shot_examples.json"
        with open(examples_path, "r", encoding="utf-8") as f:
            data = json.load(f)

        data["few_shot_examples"].append({
            "document_type": document_type,
            "content_snippet": document_content[:500],
            "classification": classification,
            "confidence": 1.0,
            "reasoning": reasoning,
            "citations": citations,
        })
        with open(examples_path, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)

        self._policies_cache = None
        self._context_cache = None
        self.upload_policy_to_gemini()

    def clear_ingested_documents(self):
        """Clear all HITL-validated examples from the knowledge base."""
        examples_path = self.policy_dir / "few_shot_examples.json"
        with open(examples_path, "r", encoding="utf-8") as f:
            data = json.load(f)

        data["few_shot_examples"] = []
        with open(examples_path, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)

        self._policies_cache = None
        self._context_cache = None
        self.upload_policy_to_gemini()
