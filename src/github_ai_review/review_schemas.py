"""JSON schemas for structured LLM review outputs."""

PR_LIGHTWEIGHT_REVIEW_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "pr_number": {"type": "integer"},
        "summary": {"type": "string"},
        "score": {"type": "number", "minimum": 0, "maximum": 1},
        "risk_level": {"type": "string", "enum": ["low", "medium", "high"]},
        "reason": {"type": "string"},
        "key_files": {"type": "array", "items": {"type": "string"}},
        "recommended_focus": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["pr_number", "summary", "score", "risk_level", "reason", "key_files", "recommended_focus"],
}

CHUNK_LIGHTWEIGHT_REVIEW_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "chunk_id": {"type": "string"},
        "summary": {"type": "string"},
        "score": {"type": "number", "minimum": 0, "maximum": 1},
        "risk_level": {"type": "string", "enum": ["low", "medium", "high"]},
        "reason": {"type": "string"},
        "focus_areas": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["chunk_id", "summary", "score", "risk_level", "reason", "focus_areas"],
}

TRIAGE_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "risk_summary": {"type": "string"},
        "chunk_scores": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "chunk_id": {"type": "string"},
                    "score": {"type": "number", "minimum": 0, "maximum": 1},
                    "risk_level": {"type": "string", "enum": ["low", "medium", "high"]},
                    "reason": {"type": "string"},
                },
                "required": ["chunk_id", "score", "risk_level", "reason"],
            },
        },
        "selected_chunk_ids": {"type": "array", "items": {"type": "string"}},
        "selected_files": {"type": "array", "items": {"type": "string"}},
        "priority_reasons": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "file": {"type": "string"},
                    "reason": {"type": "string"},
                    "risk_level": {"type": "string", "enum": ["low", "medium", "high"]},
                },
                "required": ["file", "reason", "risk_level"],
            },
        },
        "skipped_files": {"type": "array", "items": {"type": "string"}},
        "budget_note": {"type": "string"},
    },
    "required": ["risk_summary", "chunk_scores", "selected_chunk_ids", "selected_files", "priority_reasons", "skipped_files", "budget_note"],
}

CHUNK_REVIEW_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "chunk_id": {"type": "string"},
        "summary": {"type": "string"},
        "findings": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "severity": {"type": "string", "enum": ["low", "medium", "high"]},
                    "type": {"type": "string", "enum": ["bug", "security", "test_gap", "maintainability", "performance", "other"]},
                    "file": {"type": "string"},
                    "evidence": {"type": "string"},
                    "recommendation": {"type": "string"},
                },
                "required": ["severity", "type", "file", "evidence", "recommendation"],
            },
        },
        "test_notes": {"type": "string"},
        "confidence": {"type": "string", "enum": ["low", "medium", "high"]},
    },
    "required": ["chunk_id", "summary", "findings", "test_notes", "confidence"],
}

PR_REVIEW_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "pr_number": {"type": "integer"},
        "title": {"type": "string"},
        "summary": {"type": "string"},
        "risk_level": {"type": "string", "enum": ["low", "medium", "high"]},
        "risk_rationale": {"type": "string"},
        "module_impact": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "module": {"type": "string"},
                    "impact": {"type": "string"},
                    "risk": {"type": "string", "enum": ["low", "medium", "high"]},
                },
                "required": ["module", "impact", "risk"],
            },
        },
        "findings": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "severity": {"type": "string", "enum": ["low", "medium", "high"]},
                    "file": {"type": "string"},
                    "concern": {"type": "string"},
                    "recommendation": {"type": "string"},
                },
                "required": ["severity", "file", "concern", "recommendation"],
            },
        },
        "test_assessment": {"type": "string"},
        "review_coverage": {"type": "string"},
        "recommendation": {"type": "string", "enum": ["approve", "needs_human_review", "request_changes"]},
    },
    "required": [
        "pr_number",
        "title",
        "summary",
        "risk_level",
        "risk_rationale",
        "module_impact",
        "findings",
        "test_assessment",
        "review_coverage",
        "recommendation",
    ],
}

USER_REPORT_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "overall_summary": {"type": "string"},
        "project_context": {"type": "string"},
        "change_intent": {"type": "string"},
        "risk_level": {"type": "string", "enum": ["low", "medium", "high"]},
        "risk_rationale": {"type": "string"},
        "reviewed_prs": {"type": "array", "items": {"type": "integer"}},
        "key_changes": {"type": "array", "items": {"type": "string"}},
        "module_impact": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "module": {"type": "string"},
                    "impact": {"type": "string"},
                    "risk": {"type": "string", "enum": ["low", "medium", "high"]},
                },
                "required": ["module", "impact", "risk"],
            },
        },
        "findings": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "severity": {"type": "string", "enum": ["low", "medium", "high"]},
                    "file": {"type": "string"},
                    "concern": {"type": "string"},
                    "recommendation": {"type": "string"},
                },
                "required": ["severity", "file", "concern", "recommendation"],
            },
        },
        "test_assessment": {"type": "string"},
        "reviewed_evidence": {"type": "array", "items": {"type": "string"}},
        "open_questions": {"type": "array", "items": {"type": "string"}},
        "contribution_summary": {"type": "string"},
        "recommendation": {"type": "string", "enum": ["approve", "needs_human_review", "request_changes"]},
    },
    "required": [
        "overall_summary",
        "project_context",
        "change_intent",
        "risk_level",
        "risk_rationale",
        "reviewed_prs",
        "key_changes",
        "module_impact",
        "findings",
        "test_assessment",
        "reviewed_evidence",
        "open_questions",
        "contribution_summary",
        "recommendation",
    ],
}
