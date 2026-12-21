"""Keep personalised feedback while removing undisclosed case answers."""

import re


STUDENT_NOTE_FIELDS = (
    "hpc_notes", "medical_history_notes", "expectations_notes", "social_history_notes",
    "diet_notes", "preventive_regime_notes", "test_justification", "radiograph_report",
    "investigation_notes", "diagnoses", "risk_assessment", "prevention_plan",
    "rehab_options", "operative_options", "patient_preferences", "final_plan_and_consent_notes",
)
CASE_ANSWER_FIELDS = (
    "history_truth", "baseline_findings", "diagnosis_truth", "risk_truth",
    "plan_truth", "patient_preferences_truth",
)
FEEDBACK_CATEGORIES = ("strengths", "gaps", "unsafe_or_concerning")
LEGACY_TEMPLATE_PREFIXES = (
    "You documented relevant information about ",
    "Review your documentation of ",
    "Recheck the safety implications of ",
)
GENERAL_QUESTION = re.compile(r"\b(?:whether|if)\b")
CASE_FACT_SIGNAL = re.compile(
    r"\b(?:has|had|reports|takes|suffers from|history of|diagnosed with|due to|known)\s+(?:an?\s+)?$"
)
CLINICAL_CODES = re.compile(r"\b(?:icdas [0-6]|(?:ur|ul|lr|ll)[1-8])\b")


def student_notes(session):
    return {field: getattr(session, field, "") for field in STUDENT_NOTE_FIELDS}


def _normalise(text):
    text = text.casefold()
    text = re.sub(r"\b(?:gord|gerd)\b", "acid reflux", text)
    text = re.sub(r"\b(ur|ul|lr|ll)\s+([1-8])\b", r"\1\2", text)
    text = re.sub(r"\bicdas\s+(?:grade|score|code)\s+([0-6])\b", r"icdas \1", text)
    return " ".join(re.findall(r"\w+", text))


def _text_values(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for entry in value.values():
            yield from _text_values(entry)
    elif isinstance(value, list):
        for entry in value:
            yield from _text_values(entry)


def _case_phrases(case_payload):
    case = case_payload or {}
    for field in CASE_ANSWER_FIELDS:
        for answer in _text_values(case.get(field)):
            yield from CLINICAL_CODES.findall(_normalise(answer))
            for clause in re.split(r"[,;.!?\n]", answer):
                words = _normalise(clause).split()
                if len(words) >= 4:
                    yield " ".join(words)
    for rule in (case.get("guardrails") or {}).get("disclosure_rules", ()):
        if isinstance(rule, dict) and isinstance(rule.get("reveal_text"), str):
            for clause in re.split(r"[,;.!?\n]", rule["reveal_text"]):
                if len(_normalise(clause).split()) >= 4:
                    yield _normalise(clause)
    patient = case.get("patient") or {}
    for field in ("dob", "address", "nhs_number"):
        value = patient.get(field)
        if isinstance(value, str) and value.strip():
            yield _normalise(value)


def _condition_names(case_payload):
    history = (case_payload or {}).get("history_truth") or {}
    medical = history.get("medical_history") or {}
    for condition in _text_values(medical.get("conditions")):
        label = condition.split("(", 1)[0]
        for part in re.split(r"\s+(?:and|or)\s+|/", label, flags=re.IGNORECASE):
            if part.strip():
                yield _normalise(part)


def _contains(phrase, text):
    return bool(phrase) and f" {phrase} " in f" {text} "


def safe_feedback(section, notes, case_payload=None):
    """Remove answer disclosures without rewriting surviving comments or categories."""
    note_text = [text for key, text in notes.items()
                 if key in STUDENT_NOTE_FIELDS and isinstance(text, str)]
    normalised_notes = [_normalise(text) for text in note_text]
    hidden_phrases = {
        phrase for phrase in _case_phrases(case_payload)
        if not any(_contains(phrase, note) for note in normalised_notes)
    }

    hidden_conditions = {
        label for label in _condition_names(case_payload)
        if label and not any(_contains(label, note) for note in normalised_notes)
    }

    def reveals_case(text):
        normalised_text = _normalise(text)
        if any(_contains(phrase, normalised_text) for phrase in hidden_phrases):
            return True
        for sentence in re.split(r"[.!?;\n]", text):
            normalised = _normalise(sentence)
            for label in hidden_conditions:
                if normalised == label:
                    return True
                for match in re.finditer(rf"\b{re.escape(label)}\b", normalised):
                    prefix = normalised[:match.start()]
                    if CASE_FACT_SIGNAL.search(prefix) and not GENERAL_QUESTION.search(prefix):
                        return True
        return False

    result = {}
    for category in FEEDBACK_CATEGORIES:
        items = []
        for entry in section.get(category) or ():
            if not isinstance(entry, dict):
                continue
            comment = entry.get("comment")
            if not isinstance(comment, str) or not comment.strip() or reveals_case(comment):
                continue
            expected = entry.get("expected")
            evidence = entry.get("evidence")
            evidence = evidence.strip() if isinstance(evidence, str) else ""
            evidence = evidence if evidence and any(evidence in text for text in note_text) else ""
            if category == "unsafe_or_concerning" and evidence and _normalise(comment) == _normalise(evidence):
                # Quoting a symptom or medication alone gives no safety judgement.
                continue
            item = {
                "comment": comment,
                "expected": expected if isinstance(expected, str) and not reveals_case(expected) else "",
                "evidence": evidence,
            }
            for flag in ("optional", "priority", "refine"):
                if entry.get(flag) is True:
                    item[flag] = True
            items.append(item)
        result[category] = items
    summary = section.get("summary")
    result["summary"] = summary if isinstance(summary, str) and not reveals_case(summary) else ""
    result["_student_safe_version"] = 3
    return result


def feedback_for_display(section, session, case_payload=None):
    """Guard previously saved comments without editing the submission or its marks."""
    if not isinstance(section, dict) or section.get("_student_safe_version") == 3:
        return section
    if section.get("_student_safe_version") == 2:
        # The original model comments were replaced before these records were saved.
        section = {
            category: [item for item in section.get(category) or ()
                       if isinstance(item, dict) and not str(item.get("comment", "")).startswith(LEGACY_TEMPLATE_PREFIXES)]
            for category in FEEDBACK_CATEGORIES
        }
        return {**safe_feedback(section, student_notes(session), case_payload), "comments_unavailable": True}
    return safe_feedback(section, student_notes(session), case_payload)
