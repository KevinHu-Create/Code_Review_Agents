"""JSON schemas for structured LLM review outputs."""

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
