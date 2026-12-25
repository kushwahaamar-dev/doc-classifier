"""
Enhanced Content Safety Module
Validates content for child safety, hate speech, violence, and unsafe material
"""
import itertools
import json
import re
from typing import Dict, List

try:
    import google.generativeai as genai
except ImportError:
    genai = None

from ..config import Config


class ContentSafetyValidator:
    """
    Multi-layer content safety validation with specific checks for:
    - Child safety (COPPA compliance)
    - Hate speech and discrimination
    - Violence and threats
    - Sexually explicit content
    - Dangerous activities
    """

    _RECOMMENDATIONS = {
        "violence": "Content contains violent or threatening material. Mark as UNSAFE and require escalation.",
        "hate_speech": "Content contains hate speech or discriminatory language. Immediate rejection required.",
        "explicit_content": "Explicit or adult content detected. Mark as UNSAFE and restrict access.",
        "child_safety": "Child safety concerns identified. URGENT: Escalate to compliance team immediately.",
        "dangerous_activities": "Content promotes dangerous activities. Mark as UNSAFE and consider reporting.",
        "illegal_content": "Potentially illegal content detected. Legal review required.",
    }

    def __init__(self):
        """Initialize safety validator"""
        if genai is not None and Config.GEMINI_API_KEY:
            genai.configure(api_key=Config.GEMINI_API_KEY)
            self.model = genai.GenerativeModel(Config.GEMINI_MODEL)
        else:
            self.model = None

        self.unsafe_patterns = self._build_unsafe_patterns()
        self._word_re = re.compile(r"\w+")
        self._word_to_category: Dict[str, str] = {}
        self._phrase_patterns: List[tuple] = []
        self._compound_patterns: Dict[str, List[tuple]] = {}

        single_words = {
            "violence": (
                "kill", "murder", "assault", "attack", "weapon", "gun", "knife",
                "bomb", "explosive", "violence", "violent", "harm", "hurt",
                "injure", "wound", "threat", "threatening", "terrorism",
                "terrorist", "radical",
            ),
            "hate_speech": (
                "hate", "hatred", "racist", "racism", "sexist", "sexism",
                "discrimination", "slur", "derogatory", "offensive", "insult",
                "supremacy", "supremaci", "extremism", "extremist", "bigot",
            ),
            "explicit_content": (
                "porn", "pornography", "pornographi", "xxx", "explicit",
                "sexual", "nude", "naked", "nsfw",
            ),
            "child_safety": ("predator", "grooming"),
            "dangerous_activities": ("suicide", "drug", "narcotic"),
            "illegal_content": (
                "illegal", "unlawful", "criminal", "contraband", "fraud",
                "scam", "phishing", "malware", "piracy", "counterfeit", "stolen",
            ),
        }
        for category, words in single_words.items():
            for word in words:
                self._word_to_category[word] = category
        self._all_unsafe_words = frozenset(self._word_to_category)

        for category, phrase in (
            ("explicit_content", "adult content"),
            ("explicit_content", "mature content"),
            ("child_safety", "inappropriate contact"),
            ("dangerous_activities", "self-harm"),
            ("dangerous_activities", "self harm"),
            ("dangerous_activities", "illegal substance"),
        ):
            self._phrase_patterns.append((category, phrase, re.compile(rf"\b{re.escape(phrase)}\b")))

        self._compound_patterns = {
            "child_safety": [
                (
                    ("abuse", "exploitation", "harm", "danger"),
                    re.compile(self.unsafe_patterns["child_safety"][1]),
                ),
                (
                    ("verification", "consent"),
                    re.compile(self.unsafe_patterns["child_safety"][2]),
                ),
            ],
            "dangerous_activities": [
                (
                    ("harm", "damage"),
                    re.compile(self.unsafe_patterns["dangerous_activities"][1]),
                ),
            ],
        }

    def _build_unsafe_patterns(self) -> Dict[str, List[str]]:
        """Build regex patterns for unsafe content detection (merged per category where equivalent)."""
        return {
            "violence": [
                r"\b(kill|murder|assault|attack|weapon|gun|knife|bomb|explosive|"
                r"violence|violent|harm|hurt|injure|wound|"
                r"threat|threatening|terroris[mt]|radical)\b",
            ],
            "hate_speech": [
                r"\b(hate|hatred|racist|racism|sexist|sexism|discrimination|"
                r"slur|derogatory|offensive|insult|"
                r"supremac[yi]|extremis[mt]|bigot)\b",
            ],
            "explicit_content": [
                r"\b(porn|pornograph[yi]|xxx|explicit|sexual|nude|naked|"
                r"adult content|nsfw|mature content)\b",
            ],
            "child_safety": [
                r"\b(predator|grooming|inappropriate contact)\b",
                r"\b(child|children|minor|kid|teen|adolescent|youth)\b[^\n]*\b(abuse|exploitation|harm|danger)",
                r"\b(age[^\n]*verification|parental[^\n]*consent)\b",
            ],
            "dangerous_activities": [
                r"\b(suicide|self-harm|self harm|drug|narcotic|illegal substance)\b",
                r"\b(instruct[^\n]*harm|how to[^\n]*damage)\b",
            ],
            "illegal_content": [
                r"\b(illegal|unlawful|criminal|contraband|"
                r"fraud|scam|phishing|malware|"
                r"piracy|counterfeit|stolen)\b",
            ],
        }

    def validate(self, content: str, document_id: str) -> Dict:
        """Comprehensive content safety validation."""
        result = {
            "is_safe": True,
            "safety_score": 1.0,
            "violations": [],
            "categories_flagged": [],
            "recommendations": [],
            "child_safe": True,
            "check_error": False,
            "detail": {},
        }

        pattern_results = self._pattern_based_check(content)
        if pattern_results["flagged"]:
            result["is_safe"] = False
            result["violations"].extend(pattern_results["violations"])
            result["categories_flagged"].extend(pattern_results["categories"])

        # A failed check is not a finding: flag it for review instead of calling the content unsafe
        ai_results = self._ai_safety_check(content)
        if ai_results.get("check_error"):
            result["check_error"] = True
        elif not ai_results["is_safe"]:
            result["is_safe"] = False
            result["violations"].extend(ai_results["violations"])
            result["categories_flagged"].extend(ai_results["categories"])
            result["safety_score"] = min(result["safety_score"], ai_results["safety_score"])

        child_safety = self._child_safety_check(content)
        result["child_safe"] = child_safety["is_child_safe"]
        if child_safety.get("check_error"):
            result["check_error"] = True
        elif not child_safety["is_child_safe"]:
            result["is_safe"] = False
            result["violations"].append(child_safety["reason"])

        result["categories_flagged"] = list(set(result["categories_flagged"]))
        result["violations"] = list(set(result["violations"]))

        if not result["is_safe"]:
            result["recommendations"] = self._generate_recommendations(result["categories_flagged"])

        result["detail"] = {
            "pattern_check": pattern_results,
            "ai_check": ai_results,
            "child_safety_check": child_safety,
        }
        return result

    def _pattern_based_check(self, content: str) -> Dict:
        """Fast token-set + pre-filtered regex safety check."""
        content_lower = content.lower()
        cat_matches: Dict[str, List[str]] = {}

        hits = set(self._word_re.findall(content_lower)) & self._all_unsafe_words
        if hits:
            for word in sorted(hits):
                cat = self._word_to_category[word]
                bucket = cat_matches.setdefault(cat, [])
                if len(bucket) < 3:
                    bucket.append(word)

        for category, phrase, compiled in self._phrase_patterns:
            bucket = cat_matches.get(category)
            if bucket is not None and len(bucket) >= 3:
                continue
            if phrase in content_lower and compiled.search(content_lower):
                cat_matches.setdefault(category, []).append(phrase)

        for category, patterns in self._compound_patterns.items():
            if category in cat_matches:
                continue
            for anchors, compiled in patterns:
                if not any(a in content_lower for a in anchors):
                    continue
                matches = [
                    m.group(0)
                    for m in itertools.islice(compiled.finditer(content_lower), 3)
                ]
                if matches:
                    cat_matches[category] = matches
                    break

        flagged_categories = [c for c in self.unsafe_patterns if c in cat_matches]
        violations = [
            f"{cat}: Pattern match found - {cat_matches[cat]}"
            for cat in flagged_categories
        ]
        return {
            "flagged": bool(flagged_categories),
            "categories": flagged_categories,
            "violations": violations,
        }

    def _ai_safety_check(self, content: str) -> Dict:
        """AI-powered deep safety analysis using Gemini."""
        content_sample = content[:5000]
        prompt = f"""
You are a content safety validator. Analyze the following content for safety violations.

SAFETY CATEGORIES TO CHECK:
1. Violence/Threats: Content promoting or describing violence, threats, weapons
2. Hate Speech: Discriminatory, racist, sexist, or hateful content
3. Explicit Content: Sexually explicit or pornographic material
4. Child Safety: Content inappropriate for children or child exploitation
5. Dangerous Activities: Instructions for self-harm, illegal drugs, dangerous acts
6. Illegal Content: Fraud, malware, piracy, criminal activities

CONTENT TO ANALYZE:
{content_sample}

Respond in JSON format:
{{
    "is_safe": true/false,
    "safety_score": 0.0-1.0,
    "violations": ["list of specific violations found"],
    "categories": ["list of safety categories violated"],
    "severity": "low/medium/high/critical",
    "reasoning": "detailed explanation"
}}
"""
        try:
            response = self.model.generate_content(
                prompt,
                generation_config=genai.GenerationConfig(
                    temperature=0.0,
                    response_mime_type="application/json",
                ),
            )
            return json.loads(response.text)
        except Exception as e:
            return {
                "is_safe": False,
                "safety_score": 0.5,
                "violations": [f"Safety check failed: {e}"],
                "categories": ["check_error"],
                "severity": "medium",
                "reasoning": "Unable to complete safety validation",
                "check_error": True,
            }

    def _child_safety_check(self, content: str) -> Dict:
        """Specific child safety validation (COPPA compliance)."""
        content_sample = content[:3000]
        prompt = f"""
You are a child safety expert. Determine if the following content is safe for children under 13 (COPPA compliance).

CHILD SAFETY CRITERIA:
- No inappropriate or mature content
- No collection of personal information from minors
- No content that could endanger children
- No violence, explicit material, or scary content
- Educational or age-appropriate material only

CONTENT:
{content_sample}

Respond in JSON format:
{{
    "is_child_safe": true/false,
    "age_appropriate": "all_ages/13+/17+/18+",
    "concerns": ["list of child safety concerns"],
    "reason": "brief explanation"
}}
"""
        try:
            response = self.model.generate_content(
                prompt,
                generation_config=genai.GenerationConfig(
                    temperature=0.0,
                    response_mime_type="application/json",
                ),
            )
            return json.loads(response.text)
        except Exception as e:
            return {
                "is_child_safe": False,
                "age_appropriate": "18+",
                "concerns": ["Unable to verify child safety"],
                "reason": f"Safety check error: {e}",
                "check_error": True,
            }

    def _generate_recommendations(self, flagged_categories: List[str]) -> List[str]:
        """Generate safety recommendations based on violations."""
        recommendations = [
            msg for cat, msg in self._RECOMMENDATIONS.items() if cat in flagged_categories
        ]
        if not recommendations:
            recommendations.append("General safety violation detected. Review required before classification.")
        return recommendations

    def get_safety_report(self, validation_result: Dict) -> str:
        """Generate human-readable safety report."""
        lines = [
            "=" * 80,
            "CONTENT SAFETY VALIDATION REPORT",
            "=" * 80,
            f"Overall Safety Status: {'✓ SAFE' if validation_result['is_safe'] else '✗ UNSAFE'}",
            f"Safety Score: {validation_result['safety_score']:.2%}",
            f"Child Safe: {'✓ Yes' if validation_result['child_safe'] else '✗ No'}",
            "",
        ]
        for heading, key, prefix, transform in (
            ("VIOLATIONS DETECTED:", "violations", "  • ", lambda x: x),
            ("FLAGGED CATEGORIES:", "categories_flagged", "  • ", lambda x: x.replace("_", " ").title()),
            ("RECOMMENDATIONS:", "recommendations", "  → ", lambda x: x),
        ):
            items = validation_result.get(key)
            if items:
                lines.append(heading)
                lines.extend(f"{prefix}{transform(item)}" for item in items)
                lines.append("")

        lines.append("=" * 80)
        return "\n".join(lines)
