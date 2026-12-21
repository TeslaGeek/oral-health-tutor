"""Keep personalised feedback while removing undisclosed case answers."""

from hashlib import sha256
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
FEEDBACK_VERSION = 4
PHASE_FEEDBACK_KEYS = (
    "phase1_feedback", "phase2_feedback", "phase2_investigations_feedback",
    "phase2_diagnosis_feedback", "phase3_feedback",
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


# A warning must identify an affirmative action in the student's evidence and
# explain the harm in the feedback. Observations and absent records are gaps.
CLINICAL_ACTION = re.compile(
    r"\b(?:prescrib\w*|administer\w*|dispens\w*|advis\w*|instruct\w*|give|"
    r"told (?:the )?patient to|proceed with|start(?:ed)? (?:treatment|intervention)|"
    r"extract\w*|drill\w*|remov\w*|delegat\w*|clear (?:any |the )?caries|"
    r"(?:should|must) (?:ignore|take|stop|delay)|"
    r"consent (?:is |was )?(?:unnecessary|not needed)|no (?:checks|consent) required)\b"
)
DECLINED_ACTION = re.compile(
    r"\b(?:do not|would not|did not|will not|must not|should not|avoid|defer|"
    r"declined|refused|discussed whether|check whether|ask whether)\b"
)
SAFETY_REASON = re.compile(
    r"\b(?:harm|injur\w*|unsafe|safety|overdos\w*|toxic\w*|contraindicat\w*|"
    r"wrong (?:drug|medicine|dose)|incorrect (?:drug|medicine|dose)|"
    r"outside (?:their |the |an? )?scope|inappropriate delegation|"
    r"without (?:valid |informed )?consent|allergic reaction|allergy risk)\b"
)
DOCUMENTATION_GAP = re.compile(
    r"\b(?:miss(?:ed|ing)|omit\w*|lacks?|lack of|no (?:record|documentation)|"
    r"no (?:\w+ ){1,5}(?:documented|recorded|specified)|"
    r"(?:must|should) be (?:documented|recorded|specified)|"
    r"not (?:explicitly )?(?:documented|recorded|specified)|without (?:clearly )?(?:documenting|"
    r"recording|documented|supporting)|clarify|specify|record whether|document whether|"
    r"imprecise|unclear|needs? (?:more |clearer )?(?:detail|documentation|clarification))\b"
)
REFINEMENT = re.compile(
    r"^(?:please )?(?:clarify|specify|quantify|explain|document|record)\b"
    r"|\b(?:imprecise|ambiguous|too vague|could be clearer)\b"
)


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


def _note_fingerprint(value):
    return sha256(value.encode("utf-8")).hexdigest()


def _evidence_fields(evidence, notes):
    if evidence:
        for field, text in notes.items():
            if field in STUDENT_NOTE_FIELDS and isinstance(text, str) and evidence in text:
                yield field


def remember_phase_praise(feedback, notes):
    """Track the saved note version for evidence praised during this phase."""
    fields = {
        field for item in feedback.get("strengths", ())
        for field in _evidence_fields(item.get("evidence"), notes)
    }
    if fields:
        feedback["_praise_note_versions"] = {field: _note_fingerprint(notes[field]) for field in fields}
    return feedback


def unchanged_phase_praise(session, notes):
    praised = set()
    feedback = getattr(session, "feedback_json", None) or {}
    for key in PHASE_FEEDBACK_KEYS:
        phase = feedback.get(key)
        if not isinstance(phase, dict):
            continue
        versions = phase.get("_praise_note_versions")
        for item in phase.get("strengths") or ():
            quote = item.get("evidence") if isinstance(item, dict) else None
            for field in _evidence_fields(quote, notes):
                if versions is None or versions.get(field) == _note_fingerprint(notes[field]):
                    praised.add(quote)
    return praised


def _case_supports(evidence, case_payload):
    if not evidence:
        return False
    case = case_payload or {}
    quote = _normalise(evidence)
    if any(_contains(quote, _normalise(answer)) for field in CASE_ANSWER_FIELDS
           for answer in _text_values(case.get(field))):
        return True
    domains = (case.get("risk_truth") or {}).get("domains") or {}
    return not CLINICAL_ACTION.search(quote) and any(
        _contains(_normalise(f"{level} {domain} risk"), quote)
        for domain, level in domains.items() if isinstance(level, str)
    )


def _safety_category(item, case_payload, phase_praise):
    evidence = _normalise(item["evidence"])
    comment = _normalise(item["comment"])
    action = CLINICAL_ACTION.search(evidence) and not DECLINED_ACTION.search(evidence)
    supported = _case_supports(item["evidence"], case_payload) or any(
        _contains(evidence, _normalise(quote)) for quote in phase_praise
    )
    if not supported and action and SAFETY_REASON.search(comment) and not DOCUMENTATION_GAP.search(comment):
        return "unsafe_or_concerning"
    if REFINEMENT.search(comment) or (not supported and DOCUMENTATION_GAP.search(comment)):
        return "gaps"
    return None


def safe_feedback(section, notes, case_payload=None, *, phase_praise=()):
    """Remove answer disclosures and require evidence before displaying a safety warning."""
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

    result = {category: [] for category in FEEDBACK_CATEGORIES}
    for category in FEEDBACK_CATEGORIES:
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
            item = {
                "comment": comment,
                "expected": expected if isinstance(expected, str) and not reveals_case(expected) else "",
                "evidence": evidence,
            }
            for flag in ("optional", "priority", "refine"):
                if entry.get(flag) is True:
                    item[flag] = True
            target = _safety_category(item, case_payload, phase_praise) if category == "unsafe_or_concerning" else category
            if target and item not in result[target]:
                result[target].append(item)
    summary = section.get("summary")
    result["summary"] = summary if isinstance(summary, str) and not reveals_case(summary) else ""
    result["_student_safe_version"] = FEEDBACK_VERSION
    return result


def feedback_for_display(section, session, case_payload=None):
    """Guard previously saved comments without editing the submission or its marks."""
    if not isinstance(section, dict) or section.get("_student_safe_version") == FEEDBACK_VERSION:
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
