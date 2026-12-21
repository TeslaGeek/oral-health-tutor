import json
import logging
import os
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

# Suppress the legacy import-time database inspection. All route DB calls are mocked.
with patch.dict(os.environ, {"DENTAL_DB_URL": "sqlite://", "OPENAI_API_KEY": "test-key"}):
    with patch("sqlalchemy.create_engine", return_value=MagicMock()), patch("dotenv.load_dotenv"):
        from oral_app import OralApp, create_app
        from website.oral import ai_feedback, ai_text, patient_voice, routes
        from website.oral.ai_text import MarkingUnavailable
        from website.oral.models import Case, Session


NOTE = "synthetic test student note marker"
OUTPUT = "synthetic raw provider output marker"
REPLY = "The synthetic patient reply."


class ReleaseTests(unittest.TestCase):
    def setUp(self):
        app = OralApp(__name__)
        app.register_blueprint(routes.oral_bp, url_prefix="/oral")
        app.config["SECRET_KEY"] = "synthetic-test-secret"
        self.client = app.test_client()
        self.session = Session(id=1, case_id=1, hpc_notes=NOTE, feedback_json={},
                               section_scores_json={}, chat_log=[{"role": "assistant", "content": REPLY}])
        self.db = MagicMock()
        self.db.query.side_effect = lambda model: SimpleNamespace(
            get=lambda _id: self.session if model is Session else Case(case_code="fixture")
        )
        self.enterContext(patch.object(routes, "SessionLocal", return_value=self.db))
        self.enterContext(patch.object(routes, "load_case", return_value={}))
        self.enterContext(patch.object(routes, "render_template", return_value="test feedback"))
        self.enterContext(patch.dict(os.environ, {"DISABLE_AI_FEEDBACK": "0"}))
        self.app_logger = app.logger

    def test_voice_stream_ignores_browser_model_voice_and_settings(self):
        socket = MagicMock()
        socket.__enter__.return_value = socket
        socket.recv.side_effect = ['{"audio":"AAE="}', '{"is_final":true}']
        with patch.object(patient_voice, "connect", return_value=socket) as connect:
            with patch.dict(os.environ, {
                "ELEVENLABS_API_KEY": "test-key", "ORAL_ELEVENLABS_VOICE_ID": "server-voice",
                "ORAL_ELEVENLABS_ZERO_RETENTION": "1",
            }):
                with self.assertLogs(self.app_logger, "INFO") as logs:
                    response = self.client.post("/oral/session/1/tts", json={
                        "text": REPLY, "model": "browser-model", "voice": "browser-voice",
                        "instructions": "browser-instructions", "voice_settings": {"stability": 1},
                    }, buffered=True)

        frames = [json.loads(line) for line in response.data.splitlines()]
        self.assertEqual(frames, [{"audio": "AAE="}, {"status": "complete"}])
        self.assertIn("model_id=eleven_v4_turbo", connect.call_args.args[0])
        self.assertIn("enable_logging=false", connect.call_args.args[0])
        calls = [json.loads(call.args[0]) for call in socket.send.call_args_list]
        self.assertEqual(calls, [
            {"voices": ["server-voice"], "voice_settings": patient_voice.TTS_SETTINGS},
            {"inputs": [{"text": REPLY, "voice_id": "server-voice"}]},
            {"close_socket": True},
        ])
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        self.assertIn(f"characters={len(REPLY)}", logs.output[0])
        self.assertNotIn(REPLY, str(logs.output))
        self.db.close.assert_called_once()

    def test_standard_retention_omits_zero_retention_and_uses_isla(self):
        socket = MagicMock()
        socket.__enter__.return_value = socket
        socket.recv.side_effect = ['{"audio":"AAE="}', '{"is_final":true}']
        with patch.object(patient_voice, "connect", return_value=socket) as connect:
            with patch.dict(os.environ, {
                "ELEVENLABS_API_KEY": "test-key", "ORAL_ELEVENLABS_ZERO_RETENTION": "0",
            }, clear=True):
                self.assertEqual(list(patient_voice.stream_patient_audio(REPLY)), ["AAE="])
        self.assertNotIn("enable_logging", connect.call_args.args[0])
        settings = json.loads(socket.send.call_args_list[0].args[0])
        self.assertEqual(settings["voices"], ["h8eW5xfRUGVJrZhAFxqK"])

    def test_missing_voice_configuration_reports_fallback_without_opening_a_socket(self):
        with patch.dict(os.environ, {"ELEVENLABS_API_KEY": "", "ORAL_ELEVENLABS_VOICE_ID": ""}):
            with patch.object(patient_voice, "connect") as connect:
                response = self.client.post("/oral/session/1/tts", json={"text": REPLY}, buffered=True)
        self.assertEqual(json.loads(response.data), {"status": "unavailable"})
        connect.assert_not_called()

    def test_voice_rejects_unrelated_text_before_opening_provider_connection(self):
        with patch.object(patient_voice, "connect") as connect:
            response = self.client.post("/oral/session/1/tts", json={"text": NOTE})
        self.assertEqual(response.status_code, 409)
        connect.assert_not_called()

    def test_voice_redacts_midstream_failure_and_marks_stream_unavailable(self):
        def broken_stream(_text):
            yield "AAE="
            raise TimeoutError(OUTPUT)

        with patch.object(routes, "stream_patient_audio", side_effect=broken_stream):
            with self.assertLogs(self.app_logger, "INFO") as logs:
                response = self.client.post("/oral/session/1/tts", json={"text": REPLY}, buffered=True)

        self.assertEqual([json.loads(line) for line in response.data.splitlines()],
                         [{"audio": "AAE="}, {"status": "unavailable"}])
        self.assertIn("error_type=TimeoutError", str(logs.output))
        self.assertNotIn(OUTPUT, str(logs.output))
        self.assertNotIn(REPLY, str(logs.output))

    def test_save_and_successful_phase_feedback_log_metadata(self):
        with self.assertLogs(self.app_logger, "INFO") as logs:
            saved = self.client.post("/oral/session/1/phase1", data={"hpc_notes": NOTE, "save_only": "1"})
            with patch.object(routes, "generate_feedback_for_session_phase", return_value=({"summary": OUTPUT}, {"score": 5})):
                result = self.client.post("/oral/session/1/phase-feedback/1", json={})

        self.assertEqual((saved.status_code, result.status_code), (200, 200), logs.output)
        self.assertIn("Phase 1 saved session_id=1", str(logs.output))
        self.assertIn("Phase feedback request phase=1", str(logs.output))
        self.assertNotIn(NOTE, str(logs.output))
        self.assertNotIn(OUTPUT, str(logs.output))

    def test_successful_chat_is_visible_as_metadata(self):
        self.assertTrue(create_app().logger.isEnabledFor(logging.INFO))
        with patch.object(routes, "patient_chat_reply", return_value=REPLY):
            with self.assertLogs(self.app_logger, "INFO") as logs:
                response = self.client.post("/oral/session/1/chat", json={"message": NOTE})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["reply"], REPLY)
        self.assertIn("Patient chat completed phase=1", str(logs.output))
        self.assertNotIn(NOTE, str(logs.output))
        self.assertNotIn(REPLY, str(logs.output))

    def test_failed_phase_and_chat_do_not_disclose_exception(self):
        failure = RuntimeError(f"{NOTE} {OUTPUT}")
        with self.assertLogs(self.app_logger, "INFO") as logs:
            with patch.object(routes, "generate_feedback_for_session_phase", side_effect=failure):
                marking = self.client.post("/oral/session/1/phase-feedback/1", json={})
            with patch.object(routes, "patient_chat_reply", side_effect=failure):
                chat = self.client.post("/oral/session/1/chat", json={"message": NOTE})

        self.assertEqual((marking.status_code, chat.status_code), (500, 502))
        for output in (marking.get_data(as_text=True), chat.get_data(as_text=True), str(logs.output)):
            self.assertNotIn(NOTE, output)
            self.assertNotIn(OUTPUT, output)
        self.assertIn("error_type=RuntimeError", str(logs.output))

    def test_unhandled_database_error_logs_only_endpoint_and_type(self):
        self.db.commit.side_effect = RuntimeError(NOTE)
        with self.assertLogs(self.app_logger, "ERROR") as logs:
            result = self.client.post("/oral/session/1/phase1", data={"hpc_notes": NOTE, "save_only": "1"})
        self.assertEqual(result.status_code, 500)
        self.assertIn("endpoint=oral.phase1 error_type=RuntimeError", str(logs.output))
        self.assertNotIn(NOTE, str(logs.output))

    def test_malformed_phase_and_final_model_output_is_redacted(self):
        malformed = SimpleNamespace(choices=[
            SimpleNamespace(message=SimpleNamespace(content=OUTPUT), finish_reason="stop")
        ])
        provider = MagicMock()
        provider.chat.completions.create.side_effect = [malformed, TimeoutError(NOTE)]
        self.session.prevention_plan = NOTE
        with patch.object(ai_feedback, "client", provider), self.assertLogs(ai_text.logger, "WARNING") as phase_logs:
            with self.assertRaises(MarkingUnavailable):
                ai_feedback.generate_feedback_for_session_phase(self.session, 3)
        provider.chat.completions.create.side_effect = [malformed, TimeoutError(NOTE), malformed]
        with patch.object(ai_feedback, "client", provider), self.assertLogs(ai_text.logger, "WARNING") as final_logs:
            with self.assertRaises(MarkingUnavailable):
                ai_feedback.generate_feedback_for_session(self.session)
        for output in (str(phase_logs.output), str(final_logs.output)):
            self.assertNotIn(NOTE, output)
            self.assertNotIn(OUTPUT, output)
