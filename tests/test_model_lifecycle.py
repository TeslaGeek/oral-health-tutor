from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from ops import model_lifecycle as lifecycle


class LifecycleTests(unittest.TestCase):
    def setUp(self):
        self.registry = lifecycle.load_registry(lifecycle.DEFAULT_REGISTRY)
        self.temp = self.enterContext(TemporaryDirectory())
        self.root = Path(self.temp)
        for check in self.registry["monitored_model_patterns"]:
            path = self.root / check["path"]
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch()
        self.as_of = date(2026, 12, 19)

    def check_models(self, models="", recent_usage=(), path="website/oral/ai_feedback.py"):
        (self.root / path).write_text(models)
        return lifecycle.evaluate_registry(
            self.registry, repo_root=self.root, as_of=self.as_of,
            fail_level="cutover", recent_usage=recent_usage,
        )

    def test_bold_dates_match_and_a_real_discrepancy_blocks(self):
        registry = {
            **self.registry,
            "models": [model for model in self.registry["models"] if model["model"] == "gpt-4o"],
        }
        markdown = "| **Jan 14, 2027** | <a id=\"models\"></a>`gpt-4o` | Deprecated | Terra | Oct 14, 2026 |"
        findings = lifecycle.verify_official_sources(registry, fetch_text=lambda _: markdown)
        self.assertEqual(findings, [])
        findings = lifecycle.verify_official_sources(
            registry, fetch_text=lambda _: markdown.replace("Jan 14", "Jan 15"),
        )
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0].severity, "ERROR")
        self.assertIn("official=2027-01-15", findings[0].message)

    def test_bare_hardcoded_model_blocks_within_30_days(self):
        report = self.check_models('call(model="gpt-4o-mini")')
        self.assertEqual(report.exit_code, 2)
        self.assertIn("26 day(s)", str(report.findings))

    def test_unregistered_models_fail_coverage(self):
        for model in ("gpt-future", "eleven_future", "o4-future"):
            with self.subTest(model=model):
                report = self.check_models(f'call(model="{model}")')
                self.assertEqual(report.exit_code, 2)
                self.assertIn("missing", str(report.findings))

    def test_typed_recent_usage_uses_exact_snapshot_deadline(self):
        seen = lifecycle.UsageModel("OpenAI", "gpt-4o-2024-08-06", "2026-12-18", 99)
        report = self.check_models(recent_usage=[seen])
        self.assertEqual(report.exit_code, 2)
        self.assertIn(seen.model, str(report.findings))

    def test_replacements_clear_the_gate(self):
        self.check_models('TTS_MODEL = "eleven_v4_turbo"', path="website/oral/patient_voice.py")
        report = self.check_models('models = ["gpt-6.1-terra", "gpt-6.1-sol"]')
        self.assertEqual(report.exit_code, 0)
        active = {result.model for result in report.results if result.active}
        self.assertEqual(active, {"eleven_v4_turbo", "gpt-6.1-terra", "gpt-6.1-sol"})
