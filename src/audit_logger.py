"""
Audit Logging System
SQLite database for tracking all classification results and HITL activities
"""
import json
import sqlite3
import threading
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional

from .config import Config


class AuditLogger:
    """Manages audit logs in SQLite database"""

    def __init__(self, db_path: Optional[Path] = None):
        """Initialize audit logger with a persistent WAL-mode SQLite connection."""
        self.db_path = Path(db_path) if db_path is not None else Config.DATABASE_PATH
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._local = threading.local()
        self._connections: List[sqlite3.Connection] = []
        self._conn_lock = threading.Lock()
        self._init_database()

    def _get_conn(self) -> sqlite3.Connection:
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = sqlite3.connect(self.db_path)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA temp_store=MEMORY")
            self._local.conn = conn
            with self._conn_lock:
                self._connections.append(conn)
        return conn

    def close(self):
        """Close all open SQLite connections owned by this logger."""
        with self._conn_lock:
            for conn in self._connections:
                try:
                    conn.close()
                except sqlite3.Error:
                    pass
            self._connections.clear()
        self._local.conn = None

    def _init_database(self):
        """Initialize database schema and indexes."""
        conn = self._get_conn()
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS classifications (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                document_id TEXT NOT NULL UNIQUE,
                file_name TEXT NOT NULL,
                final_category TEXT NOT NULL,
                confidence_score REAL NOT NULL,
                reasoning_summary TEXT,
                citation_snippet TEXT,
                hitl_status TEXT,
                validation_consensus BOOLEAN,
                dual_validation_pass1 REAL,
                dual_validation_pass2 REAL,
                blockchain_tx_hash TEXT,
                blockchain_audit_hash TEXT,
                audio_summary_path TEXT,
                processing_time_seconds REAL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS hitl_reviews (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                document_id TEXT NOT NULL,
                reviewer_name TEXT,
                original_category TEXT NOT NULL,
                corrected_category TEXT NOT NULL,
                reviewer_notes TEXT,
                reviewed_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (document_id) REFERENCES classifications(document_id)
            );

            CREATE TABLE IF NOT EXISTS audit_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                document_id TEXT NOT NULL,
                event_type TEXT NOT NULL,
                event_data TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (document_id) REFERENCES classifications(document_id)
            );

            CREATE TABLE IF NOT EXISTS performance_metrics (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                metric_name TEXT NOT NULL,
                metric_value REAL NOT NULL,
                metadata TEXT,
                recorded_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS chat_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id TEXT NOT NULL,
                document_id TEXT,
                role TEXT NOT NULL,
                message TEXT NOT NULL,
                context_used TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (document_id) REFERENCES classifications(document_id)
            );

            CREATE INDEX IF NOT EXISTS idx_document_id ON classifications(document_id);
            CREATE INDEX IF NOT EXISTS idx_hitl_status ON classifications(hitl_status);
            CREATE INDEX IF NOT EXISTS idx_category ON classifications(final_category);
            CREATE INDEX IF NOT EXISTS idx_category_conf ON classifications(final_category, confidence_score);
            CREATE INDEX IF NOT EXISTS idx_created_at ON classifications(created_at);
            CREATE INDEX IF NOT EXISTS idx_hitl_document_id ON hitl_reviews(document_id);
            CREATE INDEX IF NOT EXISTS idx_audit_document_id ON audit_events(document_id);
            CREATE INDEX IF NOT EXISTS idx_session_id ON chat_history(session_id);
            CREATE INDEX IF NOT EXISTS idx_chat_document_id ON chat_history(document_id);
        """)
        conn.commit()

    @staticmethod
    def _extract_pass_confidence(dual_val_data: Dict, key: str) -> Optional[float]:
        if not isinstance(dual_val_data, dict) or key not in dual_val_data:
            return None
        val = dual_val_data[key]
        return val if isinstance(val, (int, float)) else val.get("confidence")

    def _upsert_classification_row(
        self,
        cursor: sqlite3.Cursor,
        classification_result: Dict,
        processing_time: float,
        blockchain_record: Optional[Dict] = None,
        audio_path: Optional[str] = None,
    ) -> int:
        document_id = classification_result["document_id"]
        dual_val = classification_result.get("dual_validation_results", {})
        pass1 = self._extract_pass_confidence(dual_val, "pass1")
        pass2 = self._extract_pass_confidence(dual_val, "pass2")

        cursor.execute(
            """
            INSERT INTO classifications (
                document_id, file_name, final_category, confidence_score,
                reasoning_summary, citation_snippet, hitl_status,
                validation_consensus, dual_validation_pass1, dual_validation_pass2,
                blockchain_tx_hash, blockchain_audit_hash, audio_summary_path,
                processing_time_seconds, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(document_id) DO UPDATE SET
                file_name = excluded.file_name,
                final_category = excluded.final_category,
                confidence_score = excluded.confidence_score,
                reasoning_summary = excluded.reasoning_summary,
                citation_snippet = excluded.citation_snippet,
                hitl_status = excluded.hitl_status,
                validation_consensus = excluded.validation_consensus,
                dual_validation_pass1 = excluded.dual_validation_pass1,
                dual_validation_pass2 = excluded.dual_validation_pass2,
                blockchain_tx_hash = excluded.blockchain_tx_hash,
                blockchain_audit_hash = excluded.blockchain_audit_hash,
                audio_summary_path = excluded.audio_summary_path,
                processing_time_seconds = excluded.processing_time_seconds,
                updated_at = CURRENT_TIMESTAMP
            RETURNING id
            """,
            (
                document_id,
                classification_result.get("file_name", "unknown"),
                classification_result["final_category"],
                classification_result["confidence_score"],
                classification_result["reasoning_summary"],
                classification_result["citation_snippet"],
                classification_result.get("hitl_status", "PENDING"),
                classification_result.get("validation_consensus"),
                pass1,
                pass2,
                blockchain_record.get("transaction_hash") if blockchain_record else None,
                blockchain_record.get("audit_hash") if blockchain_record else None,
                audio_path,
                processing_time,
            ),
        )
        record_id = cursor.fetchone()[0]

        # Append-only audit event: re-classification preserves prior audit_events and hitl_reviews
        self._log_event(
            cursor,
            document_id,
            "CLASSIFICATION_COMPLETED",
            {
                "category": classification_result["final_category"],
                "confidence": classification_result["confidence_score"],
                "hitl_status": classification_result.get("hitl_status"),
            },
        )
        return record_id

    def log_classification(
        self,
        classification_result: Dict,
        processing_time: float,
        blockchain_record: Optional[Dict] = None,
        audio_path: Optional[str] = None,
    ) -> int:
        """Log a classification result while preserving append-only audit history."""
        conn = self._get_conn()
        cursor = conn.cursor()
        record_id = self._upsert_classification_row(
            cursor, classification_result, processing_time, blockchain_record, audio_path
        )
        conn.commit()
        return record_id

    def log_classifications_batch(self, items: List[Dict]) -> List[int]:
        """Log multiple classifications in a single SQLite transaction."""
        conn = self._get_conn()
        cursor = conn.cursor()
        record_ids = [
            self._upsert_classification_row(
                cursor,
                item["classification_result"],
                item["processing_time"],
                item.get("blockchain_record"),
                item.get("audio_path"),
            )
            for item in items
        ]
        conn.commit()
        return record_ids

    def log_hitl_review(
        self,
        document_id: str,
        original_category: str,
        corrected_category: str,
        reviewer_name: str = "SME",
        notes: str = "",
    ) -> int:
        """Log a HITL review and update the classification record."""
        conn = self._get_conn()
        cursor = conn.cursor()
        cursor.execute(
            """
            INSERT INTO hitl_reviews (
                document_id, reviewer_name, original_category,
                corrected_category, reviewer_notes
            ) VALUES (?, ?, ?, ?, ?)
            """,
            (document_id, reviewer_name, original_category, corrected_category, notes),
        )
        review_id = cursor.lastrowid

        cursor.execute(
            """
            UPDATE classifications
            SET hitl_status = 'REVIEWED',
                final_category = ?,
                updated_at = CURRENT_TIMESTAMP
            WHERE document_id = ?
            """,
            (corrected_category, document_id),
        )

        self._log_event(
            cursor,
            document_id,
            "HITL_REVIEW_COMPLETED",
            {
                "original": original_category,
                "corrected": corrected_category,
                "reviewer": reviewer_name,
            },
        )
        conn.commit()
        return review_id

    def _log_event(self, cursor: sqlite3.Cursor, document_id: str, event_type: str, event_data: Dict):
        """Append an audit event."""
        cursor.execute(
            "INSERT INTO audit_events (document_id, event_type, event_data) VALUES (?, ?, ?)",
            (document_id, event_type, json.dumps(event_data)),
        )

    def get_classification(self, document_id: str) -> Optional[Dict]:
        """Get classification by document ID."""
        row = self._get_conn().execute(
            "SELECT * FROM classifications WHERE document_id = ?", (document_id,)
        ).fetchone()
        return dict(row) if row else None

    def get_pending_hitl_reviews(self) -> List[Dict]:
        """Get all classifications requiring HITL review."""
        rows = self._get_conn().execute(
            "SELECT * FROM classifications WHERE hitl_status = 'REQUIRES_REVIEW' ORDER BY created_at DESC"
        ).fetchall()
        return [dict(row) for row in rows]

    def get_all_classifications(self, limit: int = 100, offset: int = 0) -> List[Dict]:
        """Get all classifications with pagination."""
        rows = self._get_conn().execute(
            "SELECT * FROM classifications ORDER BY created_at DESC LIMIT ? OFFSET ?",
            (limit, offset),
        ).fetchall()
        return [dict(row) for row in rows]

    def get_statistics(self) -> Dict:
        """Get classification statistics using fused aggregate queries."""
        conn = self._get_conn()
        total, auto_approved, avg_time = conn.execute(
            """
            SELECT
                COUNT(*),
                COALESCE(SUM(CASE WHEN hitl_status = 'AUTO_APPROVED' THEN 1 ELSE 0 END), 0),
                AVG(processing_time_seconds)
            FROM classifications
            """
        ).fetchone()

        cat_rows = conn.execute(
            """
            SELECT final_category, COUNT(*), AVG(confidence_score)
            FROM classifications
            GROUP BY final_category
            """
        ).fetchall()

        status_rows = conn.execute(
            "SELECT hitl_status, COUNT(*) FROM classifications GROUP BY hitl_status"
        ).fetchall()

        return {
            "total_classifications": total,
            "by_category": {row[0]: row[1] for row in cat_rows},
            "by_hitl_status": {row[0]: row[1] for row in status_rows},
            "avg_confidence_by_category": {row[0]: round(row[2], 3) for row in cat_rows},
            "auto_approval_rate": round((auto_approved * 100.0 / total), 2) if total else 0.0,
            "avg_processing_time": round(avg_time or 0.0, 3),
        }

    def export_to_json(self, output_path: Path):
        """Export all data to JSON."""
        data = {
            "classifications": self.get_all_classifications(limit=10000),
            "statistics": self.get_statistics(),
            "exported_at": datetime.now().isoformat(),
        }
        with open(output_path, "w") as f:
            json.dump(data, f, indent=2, default=str)

    def log_chat_message(
        self,
        session_id: str,
        role: str,
        message: str,
        document_id: Optional[str] = None,
        context_used: Optional[str] = None,
    ) -> int:
        """Log a chat message."""
        conn = self._get_conn()
        cursor = conn.execute(
            """
            INSERT INTO chat_history (session_id, document_id, role, message, context_used)
            VALUES (?, ?, ?, ?, ?)
            """,
            (session_id, document_id, role, message, context_used),
        )
        conn.commit()
        return cursor.lastrowid

    def get_chat_history(self, session_id: str, limit: int = 50) -> List[Dict]:
        """Get chat history for a session."""
        rows = self._get_conn().execute(
            "SELECT * FROM chat_history WHERE session_id = ? ORDER BY created_at ASC LIMIT ?",
            (session_id, limit),
        ).fetchall()
        return [dict(row) for row in rows]

    def clear_all_logs(self):
        """Clear all data from all tables in the database."""
        conn = self._get_conn()
        conn.executescript("""
            DELETE FROM classifications;
            DELETE FROM hitl_reviews;
            DELETE FROM audit_events;
            DELETE FROM performance_metrics;
            DELETE FROM chat_history;
        """)
        conn.commit()
