"""Run the four existing final-feedback fixtures once and compare with the saved baseline."""

import argparse
import ast
from decimal import Decimal
from importlib import import_module
import json
import logging
import os
from pathlib import Path
import subprocess
import sys
from types import ModuleType, SimpleNamespace
from unittest.mock import patch

from dotenv.parser import parse_stream
from openai import OpenAI

from oht_eval_budget import BudgetStop, CallBudget


ROOT = Path(__file__).resolve().parents[1]
ORAL = ROOT / "website/oral"
FIXTURES = Path(__file__).with_name("fixtures") / "oht_model_comparison.json"
SCORING_PROMPTS = ("build_scores_prompt", "_build_phase1_marking_prompt")


def git(*args):
    return subprocess.check_output(["git", *args], cwd=ROOT, text=True).strip()


def prompts(source):
    functions = {node.name: node for node in ast.parse(source).body if isinstance(node, ast.FunctionDef)}
    result = {name: ast.dump(functions[name]) for name in SCORING_PROMPTS}
    phase = functions["generate_feedback_for_session_phase"]
    result["combined_phase_prompt"] = [
        ast.dump(node) for node in ast.walk(phase) if isinstance(node, ast.Assign)
        and any(isinstance(target, ast.Name) and target.id in {"prompt", "phase1_rules", "phase2_rules"}
                for target in node.targets)
    ]
    return result


def baseline_comparison(prior, sample, scores):
    runs = [entry["baseline"]["result"][1] for entry in prior["results"][sample]]
    baseline = runs[0]
    return {
        "baseline_trial_1": baseline,
        "candidate": scores,
        "exact_section_match": all(scores[name] == baseline[name] for name in scores),
        "historical_overall_range": [min(run["overall"] for run in runs),
                                     max(run["overall"] for run in runs)],
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--env-file", required=True, type=Path)
    parser.add_argument("--baseline-report", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    if args.output.exists():
        parser.error("Choose a new output path.")
    prior = json.loads(args.baseline_report.read_text())
    baseline = prior["baseline"]
    if prompts(git("show", f"{baseline}:website/oral/ai_feedback.py")) != prompts((ORAL / "ai_feedback.py").read_text()):
        parser.error("The Phase 1 or final scoring prompt differs from the baseline.")
    with args.env_file.open() as stream:
        key = next((entry.value for entry in parse_stream(stream)
                    if entry.key == "OHT_EVAL_OPENAI_API_KEY" and entry.value), None)
    if not key:
        parser.error("Dedicated OHT evaluation key is unavailable.")
    package = ModuleType("_oht_january_cutover")
    package.__path__ = [str(ORAL)]
    sys.modules[package.__name__] = package
    with patch.dict(os.environ, {"OPENAI_API_KEY": ""}):
        marking = import_module(package.__name__ + ".ai_feedback")
    fields = import_module(package.__name__ + ".feedback_display").STUDENT_NOTE_FIELDS
    fixtures = json.loads(FIXTURES.read_text())
    charlotte = json.loads((ROOT / "website/cases/charlotte.json").read_text())
    cases = {"charlotte": charlotte, "morgan": fixtures["synthetic_patient"]}
    budget = CallBudget(cap=Decimal("1.00"))
    recorded = {"baseline": baseline, "candidate": git("rev-parse", "HEAD"),
                "scoring_prompt_ast_equal": True, "results": {}}
    logging.disable(logging.CRITICAL)
    try:
        with OpenAI(api_key=key, base_url="https://api.openai.com/v1", max_retries=0) as client:
            for sample in fixtures["submissions"]:
                case_id = sample["id"]
                calls = []
                result = recorded["results"][case_id] = {"calls": calls}

                def request(**kwargs):
                    kwargs["service_tier"] = "default"
                    reservation = budget.reserve(kwargs)
                    event = {"requested_model": kwargs["model"], "reserved_usd": str(reservation[0])}
                    calls.append(event)
                    try:
                        response = client.chat.completions.create(**kwargs)
                    except Exception as exc:
                        event["error_type"] = type(exc).__name__
                        raise
                    event.update(resolved_model=response.model,
                                 finish_reason=response.choices[0].finish_reason if response.choices else None,
                                 accounted_usd=str(budget.settle(reservation, response.model, response.usage)))
                    return response

                marking.client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=request)))
                notes = {field: sample["notes"].get(field, "") for field in fields}
                notes["selected_tests"] = sample["notes"].get("selected_tests", [])
                try:
                    feedback, scores, _ = marking.generate_feedback_for_session(
                        SimpleNamespace(**notes), case_payload=cases[sample["case"]],
                    )
                except Exception as exc:
                    result["error_type"] = type(exc).__name__
                else:
                    result.update(baseline_comparison(prior, case_id, scores))
                    result["renderable_feedback"] = feedback
                print(f"{case_id}: {'returned' if 'candidate' in result else 'failed'}", flush=True)
    except BudgetStop as exc:
        recorded["budget_stop"] = str(exc)
    recorded["accounted_usd"] = str(budget.total)
    recorded["maximum_reserved_usd"] = str(budget.max_reserved)
    recorded["api_requests"] = budget.requests
    with args.output.open("x") as stream:
        json.dump(recorded, stream, indent=2)
        stream.write("\n")
    print(f"Requests={budget.requests} conservatively accounted USD={budget.total}", flush=True)


if __name__ == "__main__":
    main()
