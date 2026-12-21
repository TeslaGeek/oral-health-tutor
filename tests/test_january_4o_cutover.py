import json
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

import test_release_voice_logging as release_tests
from test_release_voice_logging import NOTE, ai_feedback, ai_text, routes
from website.oral import patient_chat
from website.oral.feedback_display import feedback_for_display, remember_phase_praise, safe_feedback, unchanged_phase_praise
from website.oral.models import SessionStatus


def provider_response(payload):
    return SimpleNamespace(choices=[SimpleNamespace(
        finish_reason="stop", message=SimpleNamespace(content=json.dumps(payload), refusal=None),
    )])


CASE = {"diagnosis_truth": ["Occlusal caries on UL2, ICDAS 3"]}
PRIVATE_ANSWER = "The correct grade is ICDAS 3 on UL2."
PERSONALISED = "You recorded the main symptom and its effect on the patient."


def section():
    return {
        "strengths": [{"comment": PERSONALISED, "evidence": NOTE}],
        "gaps": [{"comment": "Explain how the findings support your diagnosis.",
                  "expected": PRIVATE_ANSWER, "evidence": PRIVATE_ANSWER}],
        "unsafe_or_concerning": [],
        "summary": "Clarify the link between the findings and your conclusion.",
    }


class CutoverTests(unittest.TestCase):
    def setUp(self):
        self.provider = MagicMock()
        self.create = self.provider.chat.completions.create
        self.enterContext(patch.object(ai_feedback, "client", self.provider))
        self.notes = SimpleNamespace(**{field: NOTE for field in (
            "hpc_notes", "medical_history_notes", "expectations_notes", "social_history_notes",
            "diet_notes", "preventive_regime_notes", "test_justification", "radiograph_report",
            "investigation_notes", "diagnoses", "risk_assessment", "prevention_plan",
            "rehab_options", "operative_options", "patient_preferences", "final_plan_and_consent_notes",
        )}, selected_tests=[])

    def test_final_uses_gpt51_for_scores_and_sol_only_for_existing_narrative_fallback(self):
        marks = dict(zip(ai_feedback.SECTIONS, (7, 0, 2)))
        sections = {key: section() for key in ai_feedback.SECTIONS}
        self.create.side_effect = [
            provider_response({"scores": marks}), TimeoutError(),
            provider_response({"feedback": sections}),
        ]
        feedback, scores, overall = ai_feedback.generate_feedback_for_session(self.notes, case_payload=CASE)
        requests = [call.kwargs for call in self.create.call_args_list]
        self.assertEqual([call["model"] for call in requests], ["gpt-5.1", "gpt-5.1", "gpt-6.1-sol"])
        self.assertEqual(requests[0]["temperature"], 0.2)
        self.assertEqual(requests[0]["max_completion_tokens"], 300)
        self.assertEqual(requests[0]["messages"][0]["content"],
                         ai_feedback.build_scores_prompt(vars(self.notes)))
        self.assertGreater(requests[0]["timeout"], requests[1]["timeout"])
        self.assertLessEqual(requests[-1]["timeout"], 60)
        self.assertNotIn("temperature", requests[-1])
        self.assertEqual(scores, {**marks, "overall": 3.0})
        self.assertEqual(overall, 3.0)
        self.assertNotIn(PRIVATE_ANSWER, json.dumps(feedback))
        self.assertEqual(feedback["history_and_information"]["strengths"][0]["comment"], PERSONALISED)
        self.assertEqual(feedback["history_and_information"]["strengths"][0]["evidence"], NOTE)
        self.assertIn("Overall mean: 3.0/10", feedback["overall_summary"])

    def test_runtime_log_identifies_chat_final_scores_and_narrative_without_payloads(self):
        marks = dict(zip(ai_feedback.SECTIONS, (8, 7, 6)))
        response = provider_response({"scores": marks})
        response.model = "gpt-5.1-2025-11-13"
        narrative = provider_response({"feedback": {key: section() for key in ai_feedback.SECTIONS}})
        narrative.model = "gpt-6.1-sol"
        chat = provider_response({})
        chat.model = response.model
        chat.choices[0].message.content = "private synthetic chat reply"
        self.create.side_effect = [chat, response, TimeoutError(NOTE), narrative]
        app = release_tests.create_app()
        with app.app_context(), self.assertLogs(app.logger, "INFO") as logged:
            with patch.object(patient_chat, "client", self.provider):
                patient_chat.patient_chat_reply({}, [], 1, NOTE)
            ai_feedback.generate_feedback_for_session(self.notes)
        text = "\n".join(logged.output)
        self.assertIn("completed operation=patient_chat requested_model=gpt-5.1 resolved_model=gpt-5.1-2025-11-13", text)
        self.assertIn("completed operation=final_scores requested_model=gpt-5.1 resolved_model=gpt-5.1-2025-11-13", text)
        self.assertIn("failed operation=final_narrative requested_model=gpt-5.1 error_type=TimeoutError", text)
        self.assertIn("completed operation=final_narrative requested_model=gpt-6.1-sol resolved_model=gpt-6.1-sol", text)
        for private in (NOTE, "private synthetic chat reply", PRIVATE_ANSWER):
            self.assertNotIn(private, text)

    def test_final_never_turns_incomplete_scores_into_zero(self):
        self.create.return_value = provider_response({"scores": {ai_feedback.SECTIONS[0]: 8}})
        with self.assertRaises(ai_text.MarkingUnavailable):
            ai_feedback.generate_feedback_for_session(self.notes)
        self.assertEqual({call.kwargs["model"] for call in self.create.call_args_list}, {"gpt-5.1"})

    def test_phase_keeps_the_existing_fallback_and_numerical_result(self):
        self.create.side_effect = [
            provider_response({"feedback": section()}),
            provider_response({"feedback": section(), "score": 7}),
        ]
        feedback, scores = ai_feedback.generate_feedback_for_session_phase(self.notes, 3, case_payload=CASE)
        self.assertEqual(scores, {"score": 7})
        self.assertEqual([call.kwargs["model"] for call in self.create.call_args_list],
                         ["gpt-5.1", "gpt-6.1-sol"])
        self.assertNotIn(PRIVATE_ANSWER, json.dumps(feedback))
        self.assertEqual(feedback["strengths"][0]["comment"], PERSONALISED)

    def test_strict_phase1_renders_criterion_feedback_without_templates(self):
        note = "Brief discomfort after an iced drink."
        self.notes.hpc_notes = note
        groups = []
        for keys in ai_feedback.PHASE1_GROUPS.values():
            group = {
                key: {"status": "missing", "evidence": "", "mark": 0}
                for key in keys
            }
            if "hpc_identification_of_symptoms" in group:
                group["hpc_identification_of_symptoms"] = {"status": "accurate", "evidence": note, "mark": 1}
            groups.append(provider_response(group))
        self.create.side_effect = groups
        with patch.dict("os.environ", {"ORAL_STRICT_PHASE1": "1"}):
            feedback, scores = ai_feedback.generate_feedback_for_session_phase(self.notes, 1)
        expected = ai_feedback._compute_score_0_to_10(
            ai_feedback.PHASE1_CRITERIA_MAX["hpc_identification_of_symptoms"], ai_feedback.PHASE1_MAX_TOTAL,
        )
        self.assertEqual(scores["score_raw"], expected)
        self.assertTrue(feedback["strengths"])
        self.assertTrue(feedback["gaps"])
        self.assertFalse(feedback["unsafe_or_concerning"])
        self.assertNotIn("the written documentation", json.dumps(feedback))

    def test_partial_strict_phase1_result_stays_retryable(self):
        self.create.return_value = provider_response({})
        with patch.dict("os.environ", {"ORAL_STRICT_PHASE1": "1"}), self.assertRaises(ai_text.MarkingUnavailable):
            ai_feedback.generate_feedback_for_session_phase(self.notes, 1)
        self.assertEqual({call.kwargs["model"] for call in self.create.call_args_list}, {"gpt-5.1"})

    def test_deadline_stops_retries(self):
        self.create.side_effect = TimeoutError()
        with patch.object(ai_text, "monotonic", side_effect=[0, 0, 60]):
            with self.assertRaises(ai_text.MarkingUnavailable):
                ai_feedback.generate_feedback_for_session(self.notes)
        self.assertEqual(self.create.call_count, 1)
        self.assertEqual(self.create.call_args.kwargs["timeout"], 60)

    def test_same_evidence_can_support_a_strength_and_a_gap(self):
        notes = SimpleNamespace(hpc_notes="Pain is present.")
        raw = section()
        raw["strengths"] = [{"comment": "You established that pain was present.", "evidence": notes.hpc_notes}]
        raw["gaps"] = [{"comment": "Record how long the pain lasts.", "evidence": notes.hpc_notes}]
        clean = feedback_for_display(raw, notes)
        self.assertEqual(clean["strengths"][0]["comment"], raw["strengths"][0]["comment"])
        self.assertEqual(clean["gaps"][0]["evidence"], notes.hpc_notes)
        self.assertFalse(clean["unsafe_or_concerning"])

    def test_legacy_feedback_drops_hidden_answers_and_preserves_safe_prose(self):
        raw = section()
        raw["gaps"].append({"comment": "The patient has caries on UL2."})
        raw["summary"] = "The correct diagnosis is ICDAS grade 3."
        clean = feedback_for_display(raw, self.notes, CASE)
        self.assertEqual(clean["strengths"][0]["evidence"], NOTE)
        self.assertEqual(clean["strengths"][0]["comment"], PERSONALISED)
        self.assertEqual(clean["gaps"][0]["comment"], raw["gaps"][0]["comment"])
        self.assertEqual(clean["gaps"][0]["expected"], "")
        self.assertEqual(clean["gaps"][0]["evidence"], "")
        self.assertEqual(len(clean["gaps"]), 1)
        self.assertEqual(clean["summary"], "")

    def test_student_documented_case_fact_can_be_discussed_verbatim(self):
        notes = SimpleNamespace(diagnoses="UL 2 occlusal caries, ICDAS grade 3.")
        raw = {"strengths": [{"comment": "You documented ICDAS 3 on UL2.", "evidence": notes.diagnoses}]}
        clean = feedback_for_display(raw, notes, CASE)
        self.assertEqual(clean["strengths"][0]["comment"], raw["strengths"][0]["comment"])
        self.assertEqual(clean["strengths"][0]["evidence"], notes.diagnoses)

    def test_hidden_condition_assertion_is_dropped_but_general_question_survives(self):
        case = {"history_truth": {"medical_history": {"conditions": ["GORD", "Hypothyroidism"]}}}
        notes = SimpleNamespace(medical_history_notes="Acid reflux controlled with treatment.")
        comments = [
            {"comment": "You recorded that the patient has GORD."},
            {"comment": "You missed that the patient has hypothyroidism."},
            {"comment": "Ask whether the patient has hypothyroidism if clinically relevant."},
        ]
        clean = feedback_for_display({"gaps": comments}, notes, case)
        self.assertEqual([item["comment"] for item in clean["gaps"]],
                         [comments[0]["comment"], comments[2]["comment"]])

    def test_final_feedback_does_not_promote_benign_notes_to_concerns(self):
        notes = SimpleNamespace(hpc_notes="Discomfort when brushing",
                                medical_history_notes="I use a prescribed inhaler for asthma",
                                final_plan_and_consent_notes="Started treatment without consent.")
        raw = {
            "strengths": [{"comment": "You recorded discomfort when brushing.", "evidence": notes.hpc_notes}],
            "gaps": [{"comment": "Record the inhaler name and dose.", "evidence": notes.medical_history_notes}],
            "unsafe_or_concerning": [
                {"comment": notes.hpc_notes, "evidence": notes.hpc_notes},
                {"comment": "Starting treatment without consent creates a safety risk.",
                 "evidence": notes.final_plan_and_consent_notes},
            ],
        }
        clean = feedback_for_display(raw, notes)
        self.assertEqual(clean["strengths"][0]["evidence"], notes.hpc_notes)
        self.assertEqual(clean["gaps"][0]["evidence"], notes.medical_history_notes)
        self.assertEqual(len(clean["unsafe_or_concerning"]), 1)
        self.assertEqual(clean["unsafe_or_concerning"][0]["evidence"], notes.final_plan_and_consent_notes)

    def test_safety_warnings_require_the_written_action_and_a_concrete_reason(self):
        notes = {
            "operative_options": "Ask the hygienist to remove the decay.",
            "final_plan_and_consent_notes": "Prescribe 900 mg of the fictional study drug.",
            "investigation_notes": "Review at the next appointment.",
        }
        scope = {"comment": "Removing decay as proposed may be outside their scope.",
                 "evidence": notes["operative_options"]}
        dose = {"comment": "The proposed dose creates a risk of overdose.",
                "evidence": notes["final_plan_and_consent_notes"]}
        omission = {"comment": "No follow-up interval was documented.",
                    "evidence": notes["investigation_notes"]}
        unsupported = {"comment": "Giving a wrong dose could harm the patient.",
                       "evidence": "Give 1200 mg."}
        result = safe_feedback({"unsafe_or_concerning": [scope, dose, omission, unsupported]}, notes)
        self.assertEqual([item["comment"] for item in result["unsafe_or_concerning"]],
                         [scope["comment"], dose["comment"]])
        self.assertEqual([item["comment"] for item in result["gaps"]], [omission["comment"]])

    def test_case_supported_risk_label_and_correct_plan_are_not_safety_concerns(self):
        notes = {
            "risk_assessment": "Low periodontal risk with good plaque control.",
            "operative_options": "Place a protective dressing after discussion.",
        }
        case = {"risk_truth": {"domains": {"periodontal": "low"}},
                "plan_truth": ["Place a protective dressing after discussion."]}
        items = [
            {"comment": "The risk statement may cause harm without clearly documented support.",
             "evidence": notes["risk_assessment"]},
            {"comment": "The review interval for the dressing is imprecise.", "evidence": notes["operative_options"]},
        ]
        result = safe_feedback({"unsafe_or_concerning": items}, notes, case)
        self.assertFalse(result["unsafe_or_concerning"])
        self.assertEqual([item["comment"] for item in result["gaps"]], [items[1]["comment"]])

    def test_unchanged_phase_praise_blocks_final_safety_label_until_note_changes(self):
        quote = "Proceed with an intervention."
        notes = {"operative_options": quote, "diet_notes": "Original diet note."}
        phase = remember_phase_praise({"strengths": [{"evidence": quote}]}, notes)
        saved = SimpleNamespace(feedback_json={"phase3_feedback": phase})
        label = {"unsafe_or_concerning": [
            {"comment": "The proposed intervention could harm the patient.", "evidence": quote},
        ]}
        unrelated_edit = {**notes, "diet_notes": "Updated diet note."}
        protected = unchanged_phase_praise(saved, unrelated_edit)
        self.assertEqual(protected, {quote})
        self.assertFalse(safe_feedback(label, unrelated_edit, phase_praise=protected)["unsafe_or_concerning"])
        edited = {**notes, "operative_options": quote + " Proceed without consent."}
        self.assertFalse(unchanged_phase_praise(saved, edited))
        self.assertTrue(safe_feedback(label, edited)["unsafe_or_concerning"])

    def test_version_two_placeholders_are_removed_without_guessing_original_text(self):
        raw = {"_student_safe_version": 2, "unsafe_or_concerning": [
            {"comment": "Recheck the safety implications of the written documentation.", "evidence": NOTE},
        ], "summary": "Review the feedback alongside your own written notes."}
        clean = feedback_for_display(raw, self.notes)
        self.assertTrue(clean["comments_unavailable"])
        self.assertFalse(clean["unsafe_or_concerning"])
        self.assertEqual(clean["summary"], "")


class RetryRouteTests(unittest.TestCase):
    def test_failed_final_grade_remains_submitted_and_keeps_existing_phase_scores(self):
        state = release_tests.ReleaseTests()
        try:
            state.setUp()
            state.session.status = SessionStatus.SUBMITTED
            state.session.section_scores_json = {"phase1_scores": {"score": 6}}
            with patch.object(routes, "generate_feedback_for_session", side_effect=ai_text.MarkingUnavailable(NOTE)):
                response = state.client.post("/oral/session/1/generate-feedback")
            self.assertEqual(response.status_code, 500)
            self.assertNotIn(NOTE, response.get_data(as_text=True))
            self.assertIs(state.session.status, SessionStatus.SUBMITTED)
            self.assertEqual(state.session.section_scores_json, {"phase1_scores": {"score": 6}})
            self.assertIsNone(state.session.overall_score)
        finally:
            state.doCleanups()
