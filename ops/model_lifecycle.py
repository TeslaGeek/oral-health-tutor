#!/usr/bin/env python3
"""Check configured and recently used AI models against lifecycle deadlines.

The default check reads repository files only. ``--verify-source`` compares
registered OpenAI dates with the official deprecation document.
``--check-usage-db`` optionally queries recent aggregate model usage through a
dedicated read-only database URL; it skips safely when that URL is unavailable.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from typing import Iterable, Mapping


DEFAULT_REGISTRY = Path(__file__).with_name("model_lifecycle.json")
DEFAULT_OVERRIDES = Path(__file__).with_name("model_lifecycle_overrides.json")
DEFAULT_REPO_ROOT = Path(__file__).resolve().parents[1]
USAGE_DB_ENV = "MODEL_LIFECYCLE_USAGE_DB_URL"
ATTENTION_DAYS = 120
FAIL_LEVEL_DAYS = {
    "overdue": -1,
    "critical": 14,
    "cutover": 30,
}
STAGE_ORDER = {
    "monitoring": -1,
    "not_started": 0,
    "evaluating": 0,
    "replacement_selected": 1,
    "integrated": 2,
    "cutover_complete": 3,
}
MILESTONE_REQUIREMENTS = (
    ("decision_by", "replacement_selected", "replacement decision"),
    ("integration_by", "integrated", "replacement integration"),
    ("cutover_by", "cutover_complete", "production cutover"),
)
OVERRIDE_SCOPE = "30_day_release_gate"


class RegistryError(ValueError):
    """Raised when lifecycle data is incomplete or unsafe to use."""


@dataclass(frozen=True)
class UsageModel:
    provider: str
    model: str
    last_seen_at: str
    event_count: int


@dataclass(frozen=True)
class ConfiguredModel:
    path: str
    setting: str | None
    model: str


@dataclass(frozen=True)
class ModelResult:
    model: str
    purpose: str
    active_sources: tuple[str, ...]
    lifecycle_status: str
    shutdown_on: date | None
    days_remaining: int | None
    migration_stage: str
    next_milestone: str
    next_milestone_on: date | None
    owner: str

    @property
    def active(self) -> bool:
        return bool(self.active_sources)


@dataclass(frozen=True)
class Finding:
    severity: str
    message: str


@dataclass(frozen=True)
class LifecycleReport:
    checked_on: date
    results: tuple[ModelResult, ...]
    findings: tuple[Finding, ...]

    @property
    def exit_code(self) -> int:
        if any(finding.severity == "ERROR" for finding in self.findings):
            return 2
        if any(finding.severity == "WARNING" for finding in self.findings):
            return 1
        return 0


def parse_iso_date(value: str, *, field: str) -> date:
    try:
        return date.fromisoformat(value)
    except (TypeError, ValueError) as exc:
        raise RegistryError(f"{field} must be an ISO date (YYYY-MM-DD)") from exc


def load_registry(path: Path) -> dict:
    try:
        registry = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise RegistryError(f"registry not found: {path}") from exc
    except json.JSONDecodeError as exc:
        raise RegistryError(f"registry is not valid JSON: {exc}") from exc

    if registry.get("schema_version") != 2:
        raise RegistryError("schema_version must be 2")
    models = registry.get("models")
    if not isinstance(models, list) or not models:
        raise RegistryError("models must be a non-empty list")

    review = registry.get("review")
    if not isinstance(review, dict) or not isinstance(review.get("official_sources"), list):
        raise RegistryError("review.official_sources must be a list")

    required = {
        "provider",
        "model",
        "purpose",
        "owner",
        "backup_owner",
        "lifecycle_status",
        "last_reviewed_on",
        "source_url",
        "shutdown_on",
        "recommended_replacements",
        "migration_stage",
        "milestones",
        "active_checks",
    }
    seen_models: set[str] = set()
    for index, entry in enumerate(models):
        missing = sorted(required - set(entry))
        if missing:
            raise RegistryError(f"models[{index}] is missing: {', '.join(missing)}")
        model = entry["model"]
        if not isinstance(model, str) or not model.strip():
            raise RegistryError(f"models[{index}].model must be a non-empty string")
        if model in seen_models:
            raise RegistryError(f"duplicate model entry: {model}")
        seen_models.add(model)
        parse_iso_date(entry["last_reviewed_on"], field=f"{model}.last_reviewed_on")
        if entry["migration_stage"] not in STAGE_ORDER:
            allowed = ", ".join(STAGE_ORDER)
            raise RegistryError(f"{model}.migration_stage must be one of: {allowed}")
        if not isinstance(entry["active_checks"], list):
            raise RegistryError(f"{model}.active_checks must be a list")
        official_model_ids = entry.get("official_model_ids", [])
        if not isinstance(official_model_ids, list) or any(
            not isinstance(item, str) or not item.strip() for item in official_model_ids
        ):
            raise RegistryError(f"{model}.official_model_ids must be a list of model IDs")

        status = entry["lifecycle_status"]
        if status == "no_announced_shutdown":
            if entry["shutdown_on"] is not None:
                raise RegistryError(f"{model} has no announced shutdown but defines shutdown_on")
            if entry["migration_stage"] != "monitoring":
                raise RegistryError(f"{model} without a shutdown must use migration_stage=monitoring")
            if entry["milestones"]:
                raise RegistryError(f"{model} without a shutdown must not define milestones")
        elif status == "deprecated":
            if not entry["source_url"]:
                raise RegistryError(f"{model}.source_url is required when deprecated")
            if not entry["recommended_replacements"]:
                raise RegistryError(f"{model}.recommended_replacements must not be empty")
            shutdown_on = parse_iso_date(entry["shutdown_on"], field=f"{model}.shutdown_on")
            milestone_dates = []
            for milestone_name, _, _ in MILESTONE_REQUIREMENTS:
                if milestone_name not in entry["milestones"]:
                    raise RegistryError(f"{model}.milestones is missing {milestone_name}")
                milestone_dates.append(
                    parse_iso_date(
                        entry["milestones"][milestone_name],
                        field=f"{model}.milestones.{milestone_name}",
                    )
                )
            if milestone_dates != sorted(milestone_dates) or milestone_dates[-1] >= shutdown_on:
                raise RegistryError(f"{model} milestones must be ordered before shutdown")
        else:
            raise RegistryError(f"{model}.lifecycle_status is not supported: {status}")
    allowlist = registry.get("configuration_allowlist", [])
    if not isinstance(allowlist, list):
        raise RegistryError("configuration_allowlist must be a list")
    seen_allowlist_names: set[str] = set()
    seen_allowlist_entries: set[tuple[str, str, str]] = set()
    required_allowlist = {"name", "path", "setting", "model", "reason"}
    for index, item in enumerate(allowlist):
        missing = sorted(required_allowlist - set(item))
        if missing:
            raise RegistryError(
                f"configuration_allowlist[{index}] is missing: {', '.join(missing)}"
            )
        name = str(item["name"]).strip()
        key = (str(item["path"]), str(item["setting"]), str(item["model"]))
        if not name or name in seen_allowlist_names:
            raise RegistryError("configuration allowlist names must be non-empty and unique")
        if key in seen_allowlist_entries:
            raise RegistryError(f"duplicate configuration allowlist entry: {key}")
        if not str(item["reason"]).strip():
            raise RegistryError(f"configuration allowlist {name} requires a reason")
        if item.get("expires_on") is not None:
            parse_iso_date(
                item["expires_on"], field=f"configuration_allowlist.{name}.expires_on"
            )
        seen_allowlist_names.add(name)
        seen_allowlist_entries.add(key)
    return registry


def load_overrides(path: Path, registry: dict) -> tuple[dict, ...]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise RegistryError(f"override register not found: {path}") from exc
    except json.JSONDecodeError as exc:
        raise RegistryError(f"override register is not valid JSON: {exc}") from exc
    if payload.get("schema_version") != 1:
        raise RegistryError("override schema_version must be 1")
    overrides = payload.get("overrides")
    if not isinstance(overrides, list):
        raise RegistryError("overrides must be a list")

    entries_by_model = {entry["model"]: entry for entry in registry["models"]}
    seen: set[tuple[str, str]] = set()
    required = {
        "model",
        "scope",
        "approved_by",
        "approved_on",
        "expires_on",
        "reason",
        "tracking_url",
    }
    for index, override in enumerate(overrides):
        missing = sorted(required - set(override))
        if missing:
            raise RegistryError(f"overrides[{index}] is missing: {', '.join(missing)}")
        model = override["model"]
        entry = entries_by_model.get(model)
        if entry is None or entry["lifecycle_status"] != "deprecated":
            raise RegistryError(f"override model must be a registered deprecated model: {model}")
        if override["scope"] != OVERRIDE_SCOPE:
            raise RegistryError(f"{model} override scope must be {OVERRIDE_SCOPE}")
        key = (model, override["scope"])
        if key in seen:
            raise RegistryError(f"duplicate active override scope for {model}")
        seen.add(key)
        approved_on = parse_iso_date(override["approved_on"], field=f"{model}.approved_on")
        expires_on = parse_iso_date(override["expires_on"], field=f"{model}.expires_on")
        shutdown_on = parse_iso_date(entry["shutdown_on"], field=f"{model}.shutdown_on")
        if approved_on > expires_on:
            raise RegistryError(f"{model} override approval must not be after expiry")
        if expires_on >= shutdown_on:
            raise RegistryError(f"{model} override must expire before shutdown")
        if not str(override["approved_by"]).strip():
            raise RegistryError(f"{model} override requires a named approver")
        if len(str(override["reason"]).strip()) < 20:
            raise RegistryError(f"{model} override reason must be at least 20 characters")
        if not str(override["tracking_url"]).startswith("https://"):
            raise RegistryError(f"{model} override requires an HTTPS tracking URL")
    return tuple(overrides)


def _safe_repo_file(repo_root: Path, relative_path: str) -> Path:
    root = repo_root.resolve()
    candidate = (root / relative_path).resolve()
    if candidate != root and root not in candidate.parents:
        raise RegistryError(f"path escapes repository root: {relative_path}")
    if not candidate.is_file():
        raise RegistryError(f"configured file does not exist: {relative_path}")
    return candidate


def _pattern_matches(repo_root: Path, check: dict) -> bool:
    if not isinstance(check, dict) or not check.get("path") or not check.get("pattern"):
        raise RegistryError("each configured model check needs path and pattern")
    path = _safe_repo_file(repo_root, check["path"])
    try:
        pattern = re.compile(check["pattern"])
    except re.error as exc:
        raise RegistryError(f"invalid pattern for {check['path']}: {exc}") from exc
    return pattern.search(path.read_text(encoding="utf-8")) is not None


def model_is_configured(entry: dict, repo_root: Path) -> bool:
    return any(_pattern_matches(repo_root, check) for check in entry["active_checks"])


def discover_monitored_models(registry: dict, repo_root: Path) -> set[str]:
    return {source.model for source in discover_configured_models(registry, repo_root)}


def discover_configured_models(
    registry: dict, repo_root: Path
) -> tuple[ConfiguredModel, ...]:
    discovered: list[ConfiguredModel] = []
    for check in registry.get("monitored_model_patterns", []):
        path = _safe_repo_file(repo_root, check["path"])
        try:
            pattern = re.compile(check["pattern"])
        except re.error as exc:
            raise RegistryError(f"invalid monitored model pattern: {exc}") from exc
        for match in pattern.finditer(path.read_text(encoding="utf-8")):
            try:
                model = match.group("model")
            except IndexError as exc:
                raise RegistryError("monitored model pattern must define a 'model' group") from exc
            if model:
                setting = match.groupdict().get("setting")
                discovered.append(ConfiguredModel(check["path"], setting, model))
    return tuple(discovered)


def _configuration_allowlisted(
    source: ConfiguredModel,
    *,
    registry: dict,
    as_of: date,
) -> bool:
    for item in registry.get("configuration_allowlist", []):
        if (
            item["path"] != source.path
            or item["setting"] != source.setting
            or item["model"] != source.model
        ):
            continue
        expires_on = item.get("expires_on")
        if expires_on is None or as_of <= parse_iso_date(
            expires_on, field=f"configuration_allowlist.{item['name']}.expires_on"
        ):
            return True
    return False


def registry_coverage_findings(
    registry: dict,
    *,
    repo_root: Path,
    recent_usage: Iterable[UsageModel],
) -> list[Finding]:
    registered = {entry["model"] for entry in registry["models"]}
    findings: list[Finding] = []
    for model in sorted(discover_monitored_models(registry, repo_root) - registered):
        findings.append(
            Finding("ERROR", f"configured model {model} is missing from the lifecycle registry")
        )
    for usage in recent_usage:
        if usage.model not in registered:
            findings.append(
                Finding(
                    "ERROR",
                    f"recent ai_usage_events model {usage.model} ({usage.provider}, "
                    f"last seen {usage.last_seen_at}, {usage.event_count} event(s)) is missing from the lifecycle registry",
                )
            )
    return findings


def _next_milestone(entry: dict) -> tuple[str, date | None]:
    if entry["lifecycle_status"] != "deprecated":
        return "monitoring", None
    stage_rank = STAGE_ORDER[entry["migration_stage"]]
    for milestone_name, required_stage, label in MILESTONE_REQUIREMENTS:
        if stage_rank < STAGE_ORDER[required_stage]:
            milestone_on = parse_iso_date(
                entry["milestones"][milestone_name],
                field=f"{entry['model']}.milestones.{milestone_name}",
            )
            return label, milestone_on
    return "migration complete", None


def _active_override(model: str, *, as_of: date, overrides: Iterable[dict]) -> dict | None:
    for override in overrides:
        if override["model"] != model or override["scope"] != OVERRIDE_SCOPE:
            continue
        approved_on = parse_iso_date(override["approved_on"], field=f"{model}.approved_on")
        expires_on = parse_iso_date(override["expires_on"], field=f"{model}.expires_on")
        if approved_on <= as_of <= expires_on:
            return override
    return None


def _deadline_result(
    entry: dict,
    *,
    as_of: date,
    active_sources: tuple[str, ...],
    fail_days: int,
    overrides: Iterable[dict],
) -> tuple[ModelResult, list[Finding]]:
    next_milestone, next_milestone_on = _next_milestone(entry)
    shutdown_on = None
    days_remaining = None
    if entry["shutdown_on"] is not None:
        shutdown_on = parse_iso_date(entry["shutdown_on"], field=f"{entry['model']}.shutdown_on")
        days_remaining = (shutdown_on - as_of).days
    result = ModelResult(
        model=entry["model"],
        purpose=entry["purpose"],
        active_sources=active_sources,
        lifecycle_status=entry["lifecycle_status"],
        shutdown_on=shutdown_on,
        days_remaining=days_remaining,
        migration_stage=entry["migration_stage"],
        next_milestone=next_milestone,
        next_milestone_on=next_milestone_on,
        owner=entry["owner"],
    )
    findings: list[Finding] = []
    if not active_sources or shutdown_on is None or days_remaining is None:
        return result, findings

    override = _active_override(entry["model"], as_of=as_of, overrides=overrides)
    if days_remaining < 0:
        findings.append(
            Finding(
                "ERROR",
                f"{entry['model']} passed its shutdown date {shutdown_on.isoformat()} while still active",
            )
        )
    elif days_remaining <= fail_days and override is not None:
        findings.append(
            Finding(
                "WARNING",
                f"AUDITED OVERRIDE: {entry['model']} remains active with {days_remaining} day(s) "
                f"until shutdown; approved by {override['approved_by']} through {override['expires_on']}; "
                f"tracking={override['tracking_url']}; reason={override['reason']}",
            )
        )
    elif days_remaining <= fail_days:
        findings.append(
            Finding(
                "ERROR",
                f"{entry['model']} remains active with {days_remaining} day(s) until shutdown on "
                f"{shutdown_on.isoformat()}",
            )
        )
    elif days_remaining <= ATTENTION_DAYS:
        findings.append(
            Finding(
                "WARNING",
                f"{entry['model']} remains active with {days_remaining} day(s) until shutdown on "
                f"{shutdown_on.isoformat()}",
            )
        )

    if next_milestone_on is not None:
        milestone_days = (next_milestone_on - as_of).days
        if milestone_days < 0:
            findings.append(
                Finding(
                    "WARNING",
                    f"{entry['model']} missed its {next_milestone} milestone on "
                    f"{next_milestone_on.isoformat()}",
                )
            )
        elif milestone_days <= ATTENTION_DAYS:
            findings.append(
                Finding(
                    "WARNING",
                    f"{entry['model']} requires {next_milestone} by "
                    f"{next_milestone_on.isoformat()} ({milestone_days} day(s))",
                )
            )
    return result, findings


def _parse_official_deprecations(markdown: str) -> dict[str, date]:
    entries: dict[str, date] = {}
    row_pattern = re.compile(
        r"^\|\s*(?P<bold>\*\*)?"
        r"(?P<date>[A-Z][a-z]+\s+\d{1,2},\s+\d{4}|\d{4}-\d{2}-\d{2})(?(bold)\*\*)\s*"
        r"\|\s*(?P<models>.*?)(?<!\\)\|",
        re.MULTILINE,
    )
    for match in row_pattern.finditer(markdown):
        raw_date = match.group("date")
        parsed = None
        for date_format in ("%b %d, %Y", "%B %d, %Y", "%Y-%m-%d"):
            try:
                parsed = datetime.strptime(raw_date, date_format).date()
                break
            except ValueError:
                continue
        if parsed is None:
            continue
        for model in re.findall(r"`([^`]+)`", match.group("models")):
            entries[model] = parsed
    return entries


def _fetch_text(url: str, *, timeout_seconds: float = 20.0) -> str:
    request = urllib.request.Request(
        url,
        headers={"User-Agent": "SightTestTutor-model-lifecycle/2"},
    )
    with urllib.request.urlopen(request, timeout=timeout_seconds) as response:
        return response.read().decode("utf-8")


def verify_official_sources(
    registry: dict,
    *,
    fetch_text=_fetch_text,
) -> list[Finding]:
    findings: list[Finding] = []
    entries_by_model = {entry["model"]: entry for entry in registry["models"]}
    for source in registry["review"]["official_sources"]:
        provider = source["provider"]
        url = source["url"]
        try:
            markdown = fetch_text(url)
        except (OSError, UnicodeError, urllib.error.URLError) as exc:
            findings.append(
                Finding(
                    "WARNING",
                    f"official deprecation fetch failed for {provider}; date comparisons skipped "
                    f"({type(exc).__name__})",
                )
            )
            continue

        official = _parse_official_deprecations(markdown)
        if not official:
            findings.append(
                Finding(
                    "WARNING",
                    f"official deprecation parse failed for {provider}; date comparisons skipped",
                )
            )
            continue

        provider_entries = {
            model: entry
            for model, entry in entries_by_model.items()
            if entry["provider"].casefold() == provider.casefold()
        }
        for model, entry in provider_entries.items():
            official_model_ids = entry.get("official_model_ids") or [model]
            official_dates = {
                official_model_id: official[official_model_id]
                for official_model_id in official_model_ids
                if official_model_id in official
            }
            missing_official_model_ids = [
                official_model_id
                for official_model_id in official_model_ids
                if official_model_id not in official
            ]
            if not official_dates:
                if entry["lifecycle_status"] == "deprecated":
                    expected = ", ".join(official_model_ids)
                    findings.append(Finding(
                        "WARNING",
                        f"{model} was not found in its official deprecation source "
                        f"(expected: {expected})",
                    ))
                continue
            if missing_official_model_ids:
                findings.append(Finding(
                    "WARNING",
                    f"{model} official source did not contain expected model ID(s): "
                    f"{', '.join(missing_official_model_ids)}; comparisons skipped for those IDs",
                ))
            if entry["lifecycle_status"] != "deprecated":
                official_date = min(official_dates.values())
                findings.append(Finding(
                    "ERROR",
                    f"{model} has an official shutdown on {official_date.isoformat()} but its registry status is not deprecated",
                ))
                continue
            registered_date = parse_iso_date(entry["shutdown_on"], field=f"{model}.shutdown_on")
            for official_model_id, official_date in official_dates.items():
                if official_date != registered_date:
                    findings.append(Finding(
                        "ERROR",
                        f"{model} shutdown date differs for official model {official_model_id}: "
                        f"registry={registered_date.isoformat()} official={official_date.isoformat()}",
                    ))
    return findings


def query_recent_usage_models(engine, *, as_of: date, days: int) -> tuple[UsageModel, ...]:
    from sqlalchemy import text

    cutoff = datetime.combine(as_of - timedelta(days=days), time.min)
    query = text(
        """
        SELECT provider, model, MAX(occurred_at) AS last_seen_at,
               COUNT(*) AS event_count
        FROM ai_usage_events
        WHERE occurred_at >= :cutoff
          AND model IS NOT NULL
          AND TRIM(model) <> ''
        GROUP BY provider, model
        """
    )
    with engine.connect() as connection:
        transaction = connection.begin()
        try:
            rows = connection.execute(query, {"cutoff": cutoff}).mappings().all()
        finally:
            transaction.rollback()
    results = []
    for row in rows:
        last_seen = row["last_seen_at"]
        results.append(
            UsageModel(
                provider=str(row["provider"] or "unknown"),
                model=str(row["model"]).strip(),
                last_seen_at=(last_seen.isoformat() if hasattr(last_seen, "isoformat") else str(last_seen)),
                event_count=int(row["event_count"]),
            )
        )
    return tuple(results)


def _build_usage_engine(database_url: str):
    import certifi
    from sqlalchemy import create_engine
    from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

    parts = urlsplit(database_url)
    query = dict(parse_qsl(parts.query))
    engine_kwargs = {"pool_pre_ping": True, "hide_parameters": True}
    if parts.scheme.startswith("mysql"):
        query.setdefault("charset", "utf8mb4")
        query.setdefault("ssl_ca", certifi.where())
        engine_kwargs["connect_args"] = {"ssl": {"ca": certifi.where()}}
    full_uri = urlunsplit(
        (parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment)
    )
    return create_engine(full_uri, **engine_kwargs)


def audit_recent_usage_from_environment(
    *,
    environ: Mapping[str, str],
    as_of: date,
    days: int,
    engine_factory=_build_usage_engine,
) -> tuple[tuple[UsageModel, ...], Finding]:
    database_url = str(environ.get(USAGE_DB_ENV) or "").strip()
    if not database_url:
        return (), Finding(
            "INFO",
            f"recent ai_usage_events audit skipped because {USAGE_DB_ENV} is not configured",
        )
    engine = None
    try:
        engine = engine_factory(database_url)
        usage = query_recent_usage_models(engine, as_of=as_of, days=days)
        return usage, Finding(
            "INFO",
            f"recent ai_usage_events audit checked {len(usage)} model(s) over {days} day(s)",
        )
    except Exception as exc:
        return (), Finding(
            "WARNING",
            f"recent ai_usage_events audit could not run; skipped safely ({type(exc).__name__})",
        )
    finally:
        if engine is not None:
            try:
                engine.dispose()
            except Exception:
                pass


def evaluate_registry(
    registry: dict,
    *,
    repo_root: Path,
    as_of: date,
    fail_level: str,
    overrides: Iterable[dict] = (),
    recent_usage: Iterable[UsageModel] = (),
    verify_source: bool = False,
    fetch_text=_fetch_text,
    additional_findings: Iterable[Finding] = (),
) -> LifecycleReport:
    recent_usage = tuple(recent_usage)
    usage_names = {usage.model for usage in recent_usage}
    fail_days = FAIL_LEVEL_DAYS[fail_level]
    configured_sources = discover_configured_models(registry, repo_root)
    # OHT also registers hardcoded model literals with no named setting.
    setting_aware = bool(registry.get("monitored_model_patterns"))
    results: list[ModelResult] = []
    findings = registry_coverage_findings(
        registry,
        repo_root=repo_root,
        recent_usage=recent_usage,
    )
    findings.extend(additional_findings)
    for entry in registry["models"]:
        active_sources = []
        if setting_aware:
            configured = any(
                source.model == entry["model"]
                and not _configuration_allowlisted(
                    source, registry=registry, as_of=as_of
                )
                for source in configured_sources
            )
        else:
            configured = model_is_configured(entry, repo_root)
        if configured:
            active_sources.append("configuration")
        if entry["model"] in usage_names:
            active_sources.append("recent usage")
        result, entry_findings = _deadline_result(
            entry,
            as_of=as_of,
            active_sources=tuple(active_sources),
            fail_days=fail_days,
            overrides=overrides,
        )
        results.append(result)
        findings.extend(entry_findings)
    if verify_source:
        findings.extend(verify_official_sources(registry, fetch_text=fetch_text))
    return LifecycleReport(as_of, tuple(results), tuple(findings))


def _display_days(days: int | None) -> str:
    if days is None:
        return "—"
    if days < 0:
        return f"overdue by {-days}"
    return str(days)


def render_markdown(report: LifecycleReport) -> str:
    lines = [
        "# Model lifecycle report",
        "",
        f"Checked: **{report.checked_on.isoformat()}** (UTC calendar date)",
        "",
        "| Model | Active source | Status | Shutdown | Days | Migration stage | Next milestone | Owner |",
        "|---|---|---|---:|---:|---|---|---|",
    ]
    for result in report.results:
        milestone = result.next_milestone
        if result.next_milestone_on is not None:
            milestone = f"{milestone} by {result.next_milestone_on.isoformat()}"
        lines.append(
            "| "
            + " | ".join(
                (
                    f"`{result.model}`",
                    ", ".join(result.active_sources) or "none",
                    result.lifecycle_status,
                    result.shutdown_on.isoformat() if result.shutdown_on else "—",
                    _display_days(result.days_remaining),
                    result.migration_stage,
                    milestone,
                    result.owner,
                )
            )
            + " |"
        )
    lines.extend(("", "## Findings", ""))
    if report.findings:
        for finding in report.findings:
            lines.append(f"- **{finding.severity}:** {finding.message}")
    else:
        lines.append("- No lifecycle deadlines currently require attention.")
    lines.extend(
        (
            "",
            "Exit code: " + str(report.exit_code) + " (`0` clear, `1` attention, `2` release-blocking)",
        )
    )
    return "\n".join(lines) + "\n"


def render_text(report: LifecycleReport) -> str:
    lines = [f"Model lifecycle check: {report.checked_on.isoformat()}"]
    for result in report.results:
        lines.append(
            f"- {result.model}: active={','.join(result.active_sources) or 'no'}; "
            f"shutdown={result.shutdown_on.isoformat() if result.shutdown_on else 'none'}; "
            f"days={_display_days(result.days_remaining)}; stage={result.migration_stage}"
        )
    for finding in report.findings:
        lines.append(f"{finding.severity}: {finding.message}")
    if not report.findings:
        lines.append("OK: no lifecycle deadlines currently require attention")
    return "\n".join(lines) + "\n"


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--registry", type=Path, default=DEFAULT_REGISTRY)
    parser.add_argument("--overrides", type=Path, default=DEFAULT_OVERRIDES)
    parser.add_argument("--repo-root", type=Path, default=DEFAULT_REPO_ROOT)
    parser.add_argument("--as-of", help="override today's UTC date (YYYY-MM-DD)")
    parser.add_argument("--verify-source", action="store_true")
    parser.add_argument("--check-usage-db", action="store_true")
    parser.add_argument("--usage-days", type=int)
    parser.add_argument("--fail-level", choices=tuple(FAIL_LEVEL_DAYS), default="cutover")
    parser.add_argument("--format", choices=("text", "markdown"), default="text")
    return parser


def main(argv: Iterable[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        checked_on = (
            parse_iso_date(args.as_of, field="--as-of")
            if args.as_of
            else datetime.now(timezone.utc).date()
        )
        registry = load_registry(args.registry)
        overrides = load_overrides(args.overrides, registry)
        usage_days = args.usage_days or int(registry["review"].get("recent_usage_days", 30))
        if usage_days < 1 or usage_days > 366:
            raise RegistryError("usage days must be between 1 and 366")
        recent_usage: tuple[UsageModel, ...] = ()
        additional_findings: list[Finding] = []
        if args.check_usage_db:
            recent_usage, usage_finding = audit_recent_usage_from_environment(
                environ=os.environ,
                as_of=checked_on,
                days=usage_days,
            )
            additional_findings.append(usage_finding)
        report = evaluate_registry(
            registry,
            repo_root=args.repo_root,
            as_of=checked_on,
            fail_level=args.fail_level,
            overrides=overrides,
            recent_usage=recent_usage,
            verify_source=args.verify_source,
            additional_findings=additional_findings,
        )
    except RegistryError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2

    renderer = render_markdown if args.format == "markdown" else render_text
    print(renderer(report), end="")
    return report.exit_code


if __name__ == "__main__":
    raise SystemExit(main())
