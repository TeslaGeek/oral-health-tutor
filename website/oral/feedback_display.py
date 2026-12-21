"""Allow only predefined feedback language and excerpts of the learner’s own notes."""

FEEDBACK_TOPICS = {
    "history": "the presenting complaint and symptom history",
    "medical": "the medical history, medicines and allergies",
    "preferences": "the patient's concerns and preferences",
    "social": "the social history",
    "diet": "diet and preventive habits",
    "tests": "test selection and justification",
    "findings": "the recorded findings and their interpretation",
    "diagnosis": "diagnostic reasoning",
    "risk": "risk factors and their implications",
    "prevention": "the prevention plan",
    "options": "options, benefits and risks",
    "consent": "the agreed plan, consent and follow-up",
    "documentation": "the written documentation",
}


def safe_feedback(section, notes, score=None):
    """Render judgement categories and the student's own exact words only."""
    source = [text for key, text in notes.items()
              if key != "selected_tests" and isinstance(text, str)]
    result = {}
    for key, prefix in (
        ("strengths", "You documented relevant information about"),
        ("gaps", "Review your documentation of"),
        ("unsafe_or_concerning", "Recheck the safety implications of"),
    ):
        items = []
        entries = section.get(key) if key != "strengths" or score != 0 else None
        for entry in entries if isinstance(entries, list) else ():
            if not isinstance(entry, dict):
                continue
            topic_key = entry.get("topic")
            topic = FEEDBACK_TOPICS.get(topic_key, FEEDBACK_TOPICS["documentation"]) if isinstance(topic_key, str) else FEEDBACK_TOPICS["documentation"]
            evidence = entry.get("evidence")
            quote = evidence.strip() if isinstance(evidence, str) else ""
            quote = quote[:240] if quote and any(quote in text for text in source) else ""
            if key == "strengths" and not quote:
                continue
            item = {"comment": f"{prefix} {topic}.", "evidence": quote, "expected": ""}
            if item not in items:
                items.append(item)
        result[key] = items
    result["summary"] = "Review the feedback alongside your own written notes."
    result["_student_safe_version"] = 2
    return result


STUDENT_NOTE_FIELDS = (
    "hpc_notes", "medical_history_notes", "expectations_notes", "social_history_notes",
    "diet_notes", "preventive_regime_notes", "test_justification", "radiograph_report",
    "investigation_notes", "diagnoses", "risk_assessment", "prevention_plan",
    "rehab_options", "operative_options", "patient_preferences", "final_plan_and_consent_notes",
)


def feedback_for_display(section, session):
    """Apply the display policy to legacy feedback without changing stored grades."""
    if not isinstance(section, dict) or section.get("_student_safe_version") == 2:
        return section
    return safe_feedback(section, {field: getattr(session, field, "") for field in STUDENT_NOTE_FIELDS})
