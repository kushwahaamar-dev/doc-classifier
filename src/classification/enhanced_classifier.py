"""
Enhanced Classifier with Accuracy Tracking and Advanced Safety
Wrapper around GeminiClassifier that adds safety, calibration and accuracy tracking
"""
import time
from typing import Dict, Optional
import re

from .classifier import GeminiClassifier
from .accuracy_tracker import AccuracyTracker
from .content_safety import ContentSafetyValidator
from .policy_rag import PolicyRAG
from ..config import Config


class EnhancedGeminiClassifier:
    """Classifier with accuracy tracking, content safety and calibrated HITL routing"""

    def __init__(self, policy_rag: PolicyRAG):
        """Initialize enhanced classifier"""
        self.base_classifier = GeminiClassifier(policy_rag)
        self.accuracy_tracker = AccuracyTracker()
        self.safety_validator = ContentSafetyValidator()
        self.policy_rag = policy_rag

    def initialize_rag(self):
        """Initialize RAG"""
        self.base_classifier.initialize_rag()

    def classify(self, document_data: Dict, ground_truth: Optional[str] = None) -> Dict:
        """
        Enhanced classification with safety, calibration and accuracy tracking

        Args:
            document_data: Processed document data
            ground_truth: Optional ground truth for accuracy tracking

        Returns:
            Enhanced classification result
        """
        start_time = time.time()
        document_id = document_data['document_id']

        # Safety runs first so unsafe content never reaches the LLM
        safety_result = self.safety_validator.validate(
            document_data['full_text'],
            document_id
        )

        # If unsafe, immediately return UNSAFE classification
        if not safety_result['is_safe']:
            print(self.safety_validator.get_safety_report(safety_result))

            result = {
                'document_id': document_id,
                'final_category': 'UNSAFE',
                'confidence_score': 1.0,  # 100% confident it's unsafe
                'reasoning_summary': (
                    f"Content safety validation failed. "
                    f"Violations: {', '.join(safety_result['violations'])}. "
                    f"This content has been flagged for: {', '.join(safety_result['categories_flagged'])}."
                ),
                'citation_snippet': 'Multiple safety violations detected',
                'safety_details': safety_result,
                'child_safe': safety_result['child_safe'],
                'hitl_status': 'REQUIRES_REVIEW',  # Human review required for unsafe content
                'validation_consensus': True,
                'processing_time': time.time() - start_time,
                'enhanced_features': {
                    'safety_validated': True,
                    'accuracy_tracked': False
                }
            }

            # Track this prediction
            if ground_truth:
                self.accuracy_tracker.record_prediction(
                    'UNSAFE', ground_truth, 1.0, document_id
                )

            return result

        result = self.base_classifier.classify(document_data, use_dual_validation=True)

        enhanced_citations = self._extract_enhanced_citations(
            document_data,
            result['citation_snippet']
        )
        result['enhanced_citations'] = enhanced_citations

        calibrated_confidence = self._calibrate_confidence(
            result['confidence_score'],
            result['final_category'],
            result.get('validation_consensus', False)
        )
        result['check_error'] = bool(result.get('check_error') or safety_result.get('check_error'))
        result['original_confidence'] = result['confidence_score']
        result['confidence_score'] = calibrated_confidence

        hitl_decision = self._enhanced_hitl_decision(result, safety_result)
        result['hitl_status'] = hitl_decision['status']
        result['hitl_reasoning'] = hitl_decision['reasoning']
        result['auto_approval_probability'] = hitl_decision['auto_approval_probability']

        # Add safety and tracking metadata
        result['safety_details'] = safety_result
        result['child_safe'] = safety_result['child_safe']
        result['processing_time'] = time.time() - start_time

        result['enhanced_features'] = {
            'safety_validated': True,
            'accuracy_tracked': True,
            'confidence_calibrated': True,
            'enhanced_citations': True,
            'advanced_hitl_logic': True
        }

        # Track accuracy metrics
        if ground_truth:
            self.accuracy_tracker.record_prediction(
                result['final_category'],
                ground_truth,
                result['confidence_score'],
                document_id
            )

        # Print summary
        print(f"\n{'='*80}")
        print(f"CLASSIFICATION COMPLETE")
        print(f"{'='*80}")
        print(f"Category: {result['final_category']}")
        print(f"Confidence: {result['confidence_score']:.1%} (calibrated from {result['original_confidence']:.1%})")
        print(f"HITL Status: {result['hitl_status']}")
        print(f"Child Safe: {'Yes' if result['child_safe'] else 'No'}")
        print(f"Processing Time: {result['processing_time']:.2f}s")
        print(f"{'='*80}\n")

        return result

    def _extract_enhanced_citations(self, document_data: Dict, citation_text: str) -> Dict:
        """
        Extract enhanced citations with exact page, line, and region mapping

        Returns:
            Enhanced citation data with page/line/region info
        """
        citations = {
            'primary_citation': citation_text,
            'page_references': [],
            'exact_locations': [],
            'confidence': 0.0
        }

        # Extract page numbers from citation
        page_pattern = r'[Pp]age\s+(\d+)'
        pages = re.findall(page_pattern, citation_text)

        for page_num_str in pages:
            page_num = int(page_num_str)
            if 0 < page_num <= len(document_data['pages']):
                page_data = document_data['pages'][page_num - 1]

                # Find text blocks that might contain the citation
                for block in page_data['text_blocks']:
                    # Simple matching - could be enhanced with fuzzy matching
                    citations['exact_locations'].append({
                        'page': page_num,
                        'block_index': block['block_index'],
                        'bbox': block['bbox'],
                        'text_preview': block['text'][:200]
                    })

                citations['page_references'].append(page_num)

        citations['confidence'] = 1.0 if citations['page_references'] else 0.5

        return citations

    def _calibrate_confidence(self, raw_confidence: float, category: str,
                             has_consensus: bool) -> float:
        """
        Calibrate confidence score based on historical accuracy

        Args:
            raw_confidence: Raw confidence from model
            category: Predicted category
            has_consensus: Whether dual validation reached consensus

        Returns:
            Calibrated confidence score
        """
        # Get category-specific metrics
        category_stats = self.accuracy_tracker.metrics['category_stats'].get(category, {})
        calibrated = raw_confidence

        # Calibration formula, only once the category has scored predictions.
        # If model says 90% but category precision is only 70%, adjust down
        if category_stats.get('true_positives', 0) + category_stats.get('false_positives', 0) > 0:
            precision = category_stats.get('precision', 0.0)
            calibrated = raw_confidence * (0.7 + 0.3 * precision)

        # Bonus for consensus
        if has_consensus:
            calibrated = min(1.0, calibrated * 1.1)

        # Ensure bounds
        calibrated = max(0.0, min(1.0, calibrated))

        return round(calibrated, 4)

    def _enhanced_hitl_decision(self, classification_result: Dict,
                                safety_result: Dict) -> Dict:
        """
        Enhanced HITL decision logic to maximize auto-approval rate

        Returns:
            HITL decision with status and reasoning
        """
        confidence = classification_result['confidence_score']
        category = classification_result['final_category']
        has_consensus = classification_result.get('validation_consensus', False)

        # Decision criteria (optimized to reduce HITL involvement)
        auto_approval_score = 0.0

        # Factor 1: High confidence (40% weight)
        if confidence >= 0.95:
            auto_approval_score += 0.4
        elif confidence >= 0.90:
            auto_approval_score += 0.3
        elif confidence >= 0.85:
            auto_approval_score += 0.2

        # Factor 2: Dual validation consensus (30% weight)
        if has_consensus:
            auto_approval_score += 0.3

        # Factor 3: Category historical accuracy (20% weight)
        category_stats = self.accuracy_tracker.metrics['category_stats'].get(category, {})
        precision = category_stats.get('precision', 0.0)
        if precision >= 0.95:
            auto_approval_score += 0.2
        elif precision >= 0.90:
            auto_approval_score += 0.15

        # Factor 4: Safety confidence (10% weight)
        if safety_result['safety_score'] >= 0.95:
            auto_approval_score += 0.1

        # Decision threshold: 0.75 = 75% confidence in auto-approval
        auto_approval_threshold = 0.75

        # Fail-closed guardrails: never auto-approve UNSAFE, check errors, invalid labels,
        # sub-threshold confidence, or unsafe validation results.
        hard_escalation_reasons = []
        if category == 'UNSAFE' or not safety_result.get('is_safe', False):
            hard_escalation_reasons.append("unsafe content requires mandatory human escalation")
        if category not in Config.CATEGORIES:
            hard_escalation_reasons.append(f"invalid category {category!r}")
        if classification_result.get('check_error'):
            hard_escalation_reasons.append("upstream classification check error")
        if confidence < Config.CONFIDENCE_THRESHOLD:
            hard_escalation_reasons.append(
                f"confidence {confidence:.1%} below threshold {Config.CONFIDENCE_THRESHOLD:.1%}"
            )
        if Config.DUAL_VALIDATION_ENABLED and not has_consensus:
            hard_escalation_reasons.append("dual validation did not reach consensus")

        if not hard_escalation_reasons and auto_approval_score >= auto_approval_threshold:
            status = 'AUTO_APPROVED'
            reasoning = (
                f"High confidence classification ({confidence:.1%}) with "
                f"{'consensus validation' if has_consensus else 'strong single validation'}, "
                f"category precision {precision:.1%}, and safety score {safety_result['safety_score']:.1%}. "
                f"Auto-approval score: {auto_approval_score:.1%}"
            )
        else:
            status = 'REQUIRES_REVIEW'
            extra = f" Escalation reasons: {'; '.join(hard_escalation_reasons)}." if hard_escalation_reasons else ""
            reasoning = (
                f"Auto-approval score {auto_approval_score:.1%} below threshold {auto_approval_threshold:.1%}."
                f"{extra} Factors: confidence={confidence:.1%}, consensus={has_consensus}, "
                f"precision={precision:.1%}, safety={safety_result['safety_score']:.1%}"
            )

        return {
            'status': status,
            'reasoning': reasoning,
            'auto_approval_probability': auto_approval_score
        }
