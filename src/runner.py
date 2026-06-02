"""
QuantMap — runner.py

Campaign orchestrator. Runs one campaign YAML from start to finish:
  1. Loads baseline.yaml + campaign YAML, validates purity (one variable only)
  2. Performs telemetry startup check (ABORT if ABORT-tier metrics missing)
  3. Records campaign start snapshot
  4. For each config:
       a. Enforces inter-config cooldown (min 300s + temperature gate)
       b. For each cycle (1–5):
            - Starts llama-server via server.py context manager
            - Runs requests_per_cycle requests per cycle.
              Non-final cycles: all speed_short (1 cold + N−1 warm).
              Final cycle only: last request is speed_medium instead of speed_short.
              Quick mode (1 cycle): the only cycle IS the final cycle — it runs
              1 cold speed_short + 4 warm speed_short + 1 warm speed_medium.
            - Telemetry runs in background throughout
            - Writes results to raw.jsonl + lab.sqlite
            - Marks cycle invalid on any crash; resumes from cycle boundary
       c. Checks speed_medium degradation flag (>5% relative)
  5. On completion: writes campaign summary and calls analyze/score/report

CRASH RECOVERY:
    state/progress.json is updated before each cycle starts and after each
    config completes. On restart, completed configs are skipped and the runner
    resumes at cycle boundary. Partial cycles always restart from request 1
    (never mid-cycle).

CAMPAIGN PURITY:
    runner.py raises CampaignPurityViolationError if the campaign YAML changes
    more than one field from baseline.yaml. One variable per campaign — always.

LOGGING:
    Every significant event is logged at INFO level. Full request records,
    all server stdout/stderr, and all telemetry data are written to disk.
    Nothing is discarded.

USAGE:
    python -m src.runner --campaign C01_threads_batch [--dry-run] [--resume]
    python -m src.runner --campaign NGL_sweep --mode quick      # Quick mode (all values, 1 cycle)
    python -m src.runner --campaign NGL_sweep --mode standard   # Standard mode (all values, reduced repetition)
    python -m src.runner --campaign NGL_sweep --values 30,80    # Custom mode (isolated)
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import logging
import hashlib
import os
import statistics
import sqlite3
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, cast

from dotenv import load_dotenv  # type: ignore[import]
from src import ui

load_dotenv()

# Internal modules. src.config reads environment variables at import time.
from src import campaign_definition as _campaign_definition  # noqa: E402
from src.config import LAB_ROOT  # noqa: E402
from src.measure import load_request_payload, measure_request_sync, RequestOutcome  # noqa: E402
from src import telemetry as tele  # noqa: E402
from src.db import init_db, get_connection, write_request, write_raw_jsonl  # noqa: E402
from src.run_plan import (  # noqa: E402
    QUICK_CYCLES_PER_CONFIG,
    STANDARD_CYCLES_PER_CONFIG,
    RunPlan,
    resolve_run_mode,
    resolve_scope_authority,
)
from src.score import ELIMINATION_FILTERS  # noqa: E402 — used in dry-run summary
from src.artifact_paths import (  # noqa: E402
    ARTIFACT_CAMPAIGN_SUMMARY,
    ARTIFACT_LEGACY_REPORT,
    ARTIFACT_METADATA,
    ARTIFACT_RAW_TELEMETRY,
    ARTIFACT_RUN_REPORTS,
    FILENAME_RAW_TELEMETRY,
    FILENAME_RUN_REPORTS,
    artifact_dir,
    get_campaign_artifact_paths,
    infer_model_identity,
    report_paths,
)
from src.artifact_registry import register_artifact  # noqa: E402
from src.campaign_outcome import (  # noqa: E402
    CampaignEvidenceSummary,
    CampaignOutcomeInputs,
    evaluate_campaign_outcome,
    project_final_review,
)
from src.campaign_outcome.contracts import (  # noqa: E402
    CampaignOutcome,
    FinalReviewMetricsSnapshot,
    FinalReviewReadModel,
)

# Rich components
from rich.console import Console  # type: ignore[import]  # noqa: E402
from rich.progress import Progress, SpinnerColumn, TextColumn, TimeElapsedColumn  # type: ignore[import]  # noqa: E402
from rich.table import Table  # type: ignore[import]  # noqa: E402

console = ui.get_console()
logger = logging.getLogger(__name__)


_INTERRUPT_FINAL_REVIEW_REMEDIATION = (
    "Resume the interrupted campaign with --resume when you are ready."
)


def _exit_code_for_campaign_outcome(outcome: CampaignOutcome) -> int:
    """Return the process exit code after campaign finalization (not UI rendering).

    Slice 1 contract: ``0`` only when ``outcome.allows_success_style_review``;
    otherwise ``1``. Kept as a single helper so exit semantics can evolve without
    mixing the process boundary with Rich/console details.
    """
    return 0 if outcome.allows_success_style_review else 1


BASELINE_YAML = _campaign_definition.BASELINE_YAML
CAMPAIGNS_DIR = _campaign_definition.CAMPAIGNS_DIR
CampaignPurityViolationError = _campaign_definition.CampaignPurityViolationError
load_baseline = _campaign_definition.load_baseline
load_campaign = _campaign_definition.load_campaign
validate_campaign_purity = _campaign_definition.validate_campaign_purity
build_config_list = _campaign_definition.build_config_list

# Repository root — src/runner.py is one level below the repo root.
# Used to resolve request file paths relative to the repo (not LAB_ROOT).
_REPO_ROOT: Path = Path(__file__).parent.parent

# Runtime outputs always go into LAB_ROOT.
# These module-level constants are the DEFAULT (used when no --baseline override is
# active). Inside run_campaign / _validate_campaign, the effective lab root is
# derived by _derive_lab_root() and local variables shadow these names.
RESULTS_DIR = LAB_ROOT / "results"
LOGS_DIR = LAB_ROOT / "logs"
DB_DIR = LAB_ROOT / "db"
STATE_DIR = LAB_ROOT / "state"
LAB_SQLITE_FILENAME = "lab.sqlite"
DB_PATH = DB_DIR / LAB_SQLITE_FILENAME
STATE_FILE = STATE_DIR / "progress.json"


# ---------------------------------------------------------------------------
# Artifact registration helpers
# ---------------------------------------------------------------------------


def _register_raw_telemetry_artifact(
    db_path: Path,
    campaign_id: str,
    raw_telemetry_jsonl_path: Path,
) -> dict[str, Any]:
    """Register the finalized raw telemetry artifact with deterministic status."""
    raw_tel_sha: str | None = None
    raw_tel_status = "missing"
    raw_tel_error: str | None = "raw-telemetry.jsonl not found after finalize"

    if raw_telemetry_jsonl_path.exists():
        try:
            digest = hashlib.sha256()
            with raw_telemetry_jsonl_path.open("rb") as handle:
                while chunk := handle.read(8192 * 1024):  # 8MB chunks
                    digest.update(chunk)
            raw_tel_sha = digest.hexdigest()
            raw_tel_status = "complete"
            raw_tel_error = None
        except OSError as exc:
            raw_tel_status = "failed"
            raw_tel_error = f"raw-telemetry.jsonl unreadable after finalize: {exc}"
            logger.exception(
                "Could not hash finalized raw_telemetry_jsonl artifact at %s",
                raw_telemetry_jsonl_path,
            )

    row = register_artifact(
        db_path,
        campaign_id=campaign_id,
        artifact_type=ARTIFACT_RAW_TELEMETRY,
        path=raw_telemetry_jsonl_path,
        producer="src.runner.run_campaign",
        created_at=datetime.now(timezone.utc).isoformat(),
        status=raw_tel_status,
        error_message=raw_tel_error,
        verification_source="runner",
        precomputed_sha256=raw_tel_sha,
    )

    if raw_tel_status == "complete" and raw_tel_sha:
        logger.info(
            "Registered raw_telemetry_jsonl artifact (hash: %s)", raw_tel_sha[:16]
        )
    elif raw_tel_status == "missing":
        logger.error("raw_telemetry_jsonl file completely missing at registration!")
    else:
        logger.error(
            "Registered raw_telemetry_jsonl artifact as failed: %s",
            raw_tel_error,
        )

    return row


def _register_run_reports_failure_artifact(
    db_path: Path,
    campaign_id: str,
    report_path: Path,
    render_exc: BaseException,
) -> None:
    """Record a run-reports render failure without claiming the file was missing."""
    error_message = (
        f"run-reports render exception ({type(render_exc).__name__}): {render_exc}"
    )
    register_artifact(
        db_path,
        campaign_id=campaign_id,
        artifact_type=ARTIFACT_RUN_REPORTS,
        path=report_path,
        producer="src.report_campaign.generate_campaign_report",
        created_at=datetime.now(timezone.utc).isoformat(),
        status="failed",
        error_message=error_message,
    )


# ---------------------------------------------------------------------------
# Per-baseline lab root derivation
# ---------------------------------------------------------------------------


def _derive_lab_root(baseline_path: Path) -> Path:
    """
    Derive the effective lab root for a given baseline file.

    Rules:
      - Default baseline (configs/baseline.yaml): use LAB_ROOT unchanged.
        This is the zero-change path for existing users.
      - Any other --baseline <path>: return
        LAB_ROOT / "profiles" / <baseline_stem>
        e.g. configs/baselines/devstral_small_2507_q5_k_m.yaml
             -> <LAB_ROOT>/profiles/devstral_small_2507_q5_k_m/

    The stem of the baseline filename becomes the namespace so each model
    gets fully isolated DB, logs, results, and state without any manual
    .env edits.
    """
    if baseline_path.resolve() == BASELINE_YAML.resolve():
        return LAB_ROOT
    return LAB_ROOT / "profiles" / baseline_path.stem


# ---------------------------------------------------------------------------
# Effective run identity for targeted executions
# ---------------------------------------------------------------------------


def _derive_effective_campaign_id(
    campaign_id: str,
    values_override: list | None,
    mode_flag: str | None = None,
) -> str:
    """
    Return the stable, scoped run identity for this execution.

    Standard runs get a __standard suffix so their DB rows, progress state,
    and reports are isolated from any Full run of the same campaign.

    When --values is active (Custom mode) a targeted run must be fully
    isolated from the broader parent campaign's DB rows.  Appending the
    canonically-sorted value list creates a deterministic, human-readable key
    that never collides with a real campaign (real IDs never contain
    double-underscore).

    Full runs (no mode_flag, no values_override) return campaign_id unchanged —
    zero behaviour change for all existing callers.

    Examples:
      mode_flag="quick"     values_override=None   → "NGL_sweep__quick"
      mode_flag="standard"  values_override=None   → "NGL_sweep__standard"
      mode_flag=None        values_override=[30]   → "NGL_sweep__v30"
      mode_flag=None        values_override=[30, 80, 999] → "NGL_sweep__v30_80_999"
      mode_flag=None        values_override=None   → "NGL_sweep"
    """
    if mode_flag == "quick":
        return f"{campaign_id}__quick"
    if mode_flag == "standard":
        return f"{campaign_id}__standard"
    if values_override is not None:
        # Sort for canonical order so --values 30,80 ≡ --values 80,30
        val_str = "_".join(str(v) for v in sorted(values_override, key=str))
        return f"{campaign_id}__v{val_str}"
    return campaign_id


def _hash_file(path: Path) -> str:
    """Return SHA256 hex digest of a file for provenance tracking."""
    if not path.is_file():
        return "missing"
    sha = hashlib.sha256()
    with open(path, "rb") as f:
        # Read in 64kb chunks
        for chunk in iter(lambda: f.read(65536), b""):
            sha.update(chunk)
    return sha.hexdigest()


class CampaignAbortError(RuntimeError):
    """Raised when a campaign must be aborted (thermal, telemetry, or fatal error)."""


# ---------------------------------------------------------------------------
# Campaign listing
# ---------------------------------------------------------------------------


def list_campaigns() -> None:
    """
    Print a summary table of all campaigns in CONFIGS_DIR/campaigns/.
    Exposed for unified CLI use (quantmap list).
    """
    db_path = DB_PATH
    if not db_path.exists():
        console.print("[yellow]No database found.[/yellow] Run a campaign first.")
        return
    init_db(db_path)

    with get_connection(db_path) as conn:
        rows = conn.execute(
            """
            SELECT
                c.id,
                c.run_mode,
                c.status,
                c.analysis_status,
                c.report_status,
                (SELECT COUNT(*) FROM configs cf WHERE cf.campaign_id = c.id) AS cfg_count,
                (SELECT s.config_id FROM scores s
                 WHERE s.campaign_id = c.id AND s.is_score_winner = 1
                 LIMIT 1) AS winner,
                (SELECT ROUND(s.warm_tg_median, 2) FROM scores s
                 WHERE s.campaign_id = c.id AND s.is_score_winner = 1
                 LIMIT 1) AS winner_tg,
                COALESCE(c.completed_at, c.started_at, c.created_at) AS ts,
                -- Prefer new canonical type; fall back to legacy type for pre-migration campaigns
                (SELECT a.path FROM artifacts a
                 WHERE a.campaign_id = c.id AND a.artifact_type = ?
                 LIMIT 1) AS report_path_new,
                (SELECT a.path FROM artifacts a
                 WHERE a.campaign_id = c.id AND a.artifact_type = ?
                 LIMIT 1) AS report_path_legacy,
                (SELECT css.execution_environment_json FROM campaign_start_snapshot css
                 WHERE css.campaign_id = c.id
                 LIMIT 1) AS execution_environment_json
            FROM campaigns c
            ORDER BY ts DESC
            """,
            (ARTIFACT_CAMPAIGN_SUMMARY, ARTIFACT_LEGACY_REPORT),
        ).fetchall()

    if not rows:
        console.print("[yellow]No campaigns in database yet.[/yellow]")
        return

    from src.run_plan import MODE_LABELS as _ML  # noqa: PLC0415

    tbl = Table(
        show_header=True, header_style="bold", box=None, pad_edge=False, min_width=80
    )
    tbl.add_column("Campaign", style="cyan", no_wrap=True)
    tbl.add_column("Mode", no_wrap=True)
    tbl.add_column("Measurement", no_wrap=True)
    tbl.add_column("Support", no_wrap=True)
    tbl.add_column("Post-run", no_wrap=True)
    tbl.add_column("Cfgs", justify="right")
    tbl.add_column("Winner", no_wrap=True)
    tbl.add_column("TG (t/s)", justify="right")
    tbl.add_column("Timestamp (UTC)", no_wrap=True)
    tbl.add_column("Report", min_width=20)

    status_styles = {
        "complete": "green",
        "running": "yellow",
        "failed": "red",
        "aborted": "red",
        "pending": "dim",
    }

    for (
        campaign_id,
        run_mode,
        status,
        analysis_status,
        report_status,
        cfg_count,
        winner,
        winner_tg,
        ts,
        report_path_new,
        report_path_legacy,
        execution_environment_json,
    ) in rows:
        style = status_styles.get(status, "")
        post_status = f"a:{analysis_status or 'legacy'} r:{report_status or 'legacy'}"
        ts_short = (ts or "")[:16].replace("T", " ")  # "2026-03-31 14:22"
        # Prefer canonical new type (campaign_summary_md); fall back to legacy (report_md)
        report_path = report_path_new or report_path_legacy
        # Show only the filename — full paths overflow the table column width and are
        # unhelpful at a glance; the filename alone identifies the artifact type.
        report_display = Path(report_path).name if report_path else "—"
        mode_label = _ML.get(run_mode, run_mode.title()) if run_mode else "—"
        support_tier = "legacy"
        if execution_environment_json:
            try:
                execution_environment = json.loads(str(execution_environment_json))
                support_tier = str(
                    execution_environment.get("support_tier") or "unknown"
                )
            except Exception:
                support_tier = "unreadable"
        tbl.add_row(
            campaign_id,
            mode_label,
            f"[{style}]{status}[/{style}]" if style else status,
            support_tier,
            post_status,
            str(cfg_count),
            winner or "—",
            f"{winner_tg:.2f}" if winner_tg is not None else "—",
            ts_short,
            report_display,
        )

    console.print()
    console.print(tbl)
    console.print()

    from src import ui  # noqa: PLC0415

    ui.print_next_actions(
        [
            "quantmap explain <campaign-id> --evidence",
            "quantmap compare <campaign-a> <campaign-b>",
            "quantmap artifacts <campaign-id>",
        ],
        target_console=console,
    )


# ---------------------------------------------------------------------------
# Request scheduling
# ---------------------------------------------------------------------------


def _build_request_schedule(
    cycle_number: int,
    lab_config: dict[str, Any],
    request_files: dict[str, Path],
) -> list[tuple[int, str, Path]]:
    """
    Return the ordered list of (request_index, request_type, payload_path)
    for a given cycle.

    Cycles 1–4: 6 × speed_short (1 cold + 5 warm)
    Cycle 5:    5 × speed_short (1 cold + 4 warm) + 1 × speed_medium (warm)
    """
    schedule = []
    requests_per_cycle = lab_config.get("requests_per_cycle", 6)
    cycles_per_config = lab_config.get("cycles_per_config", 5)

    for req_idx in range(1, requests_per_cycle + 1):
        if cycle_number == cycles_per_config and req_idx == requests_per_cycle:
            # Last request of last cycle: speed_medium
            req_type = "speed_medium"
        else:
            req_type = "speed_short"

        path = request_files.get(req_type)
        if path is None:
            raise ValueError(
                f"Request file for '{req_type}' not found in request_files map"
            )

        schedule.append((req_idx, req_type, path))

    return schedule


# ---------------------------------------------------------------------------
# Crash recovery state
# ---------------------------------------------------------------------------


def _read_progress(state_file: Path) -> dict[str, Any]:
    """Read crash recovery state. Returns empty dict if none exists."""
    if state_file.is_file():
        try:
            with open(state_file, encoding="utf-8") as f:
                return json.load(f)
        except Exception as exc:
            logger.warning("Could not read progress.json: %s — starting fresh", exc)
    return {}


def _write_progress(state: dict[str, Any], state_dir: Path, state_file: Path) -> None:
    """Write crash recovery state atomically.

    Writes to a sibling .tmp file then renames it over state_file.  This
    guarantees that a KeyboardInterrupt or power loss mid-write cannot leave
    progress.json in a truncated or partially-valid state.  The previous good
    state is preserved until the new write is fully committed.
    """
    import os  # noqa: PLC0415 — already imported at module level but safe to re-import

    state_dir.mkdir(parents=True, exist_ok=True)
    tmp_file = state_file.with_suffix(".tmp")
    with open(tmp_file, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2)
    os.replace(tmp_file, state_file)


def _clear_progress(state_file: Path) -> None:
    """Clear crash recovery state on clean campaign completion.

    Overwrites with an empty object rather than deleting (per MDD §11.3).
    Uses the same atomic temp-rename pattern as _write_progress to prevent
    a partial write from making the file unreadable on the next run.
    """
    import os  # noqa: PLC0415

    if state_file.is_file():
        tmp_file = state_file.with_suffix(".tmp")
        with open(tmp_file, "w", encoding="utf-8") as f:
            json.dump({}, f)
        os.replace(tmp_file, state_file)


# ---------------------------------------------------------------------------
# Cooldown
# ---------------------------------------------------------------------------


def _enforce_cooldown(
    lab_config: dict[str, Any],
    config_label: str,
    console: Console,
) -> None:
    """
    Wait for inter-config cooldown:
      - Minimum: lab_config.cooldown_between_configs_s (300s)
      - Temperature gate: both CPU and GPU below cooldown_temp_target_c
      - Hard cap: lab_config.cooldown_max_s (600s)

    Shows a live Progress spinner with current CPU/GPU temps.
    Logs temperature readings every 30s. (U4 fix)
    """
    min_wait = lab_config.get("cooldown_between_configs_s", 300)
    max_wait = lab_config.get("cooldown_max_s", 600)
    temp_target = lab_config.get("cooldown_temp_target_c", 55.0)

    start_mono = time.monotonic()
    deadline = start_mono + max_wait
    min_deadline = start_mono + min_wait

    logger.info(
        "Cooldown started before %s (min=%ds, max=%ds, temp_target=%.0f°C)",
        config_label,
        min_wait,
        max_wait,
        temp_target,
    )

    check_interval = 10
    last_log = start_mono

    # transient=True — spinner disappears on completion; elapsed time and final
    # temperature are captured in the log.  Using the passed-in console so all
    # output stays on the same Rich console instance. (U4 fix)
    with Progress(
        SpinnerColumn(),
        TextColumn("[dim]{task.description}"),
        TimeElapsedColumn(),
        console=console,
        transient=True,
    ) as progress:
        task = progress.add_task(
            f"Cooldown before {config_label}: waiting {min_wait}s minimum...",
            total=None,
        )

        while time.monotonic() < deadline:
            now = time.monotonic()
            past_minimum = now >= min_deadline

            # Take a quick telemetry sample for live temp display
            sample = tele.collect_sample("cooldown", config_label, server_pid=None)
            cpu_t = sample.cpu_temp_c or 0.0
            gpu_t = sample.gpu_temp_c or 0.0

            machine_cool = (
                tele.is_machine_cool(target_temp_c=temp_target)
                if past_minimum
                else False
            )

            if past_minimum and machine_cool:
                elapsed = now - start_mono
                logger.info(
                    "Cooldown complete after %.0fs — CPU %.1f°C GPU %.1f°C (both below %.0f°C)",
                    elapsed,
                    cpu_t,
                    gpu_t,
                    temp_target,
                )
                break

            # Update spinner description with live temperatures
            min_remaining = max(0.0, min_deadline - now)
            if not past_minimum:
                status = f"min {min_remaining:.0f}s remaining"
            else:
                status = f"waiting for <{temp_target:.0f}°C"
            progress.update(
                task,
                description=(
                    f"Cooldown before {config_label}: "
                    f"CPU {cpu_t:.1f}°C  GPU {gpu_t:.1f}°C  ({status})"
                ),
            )

            # DEBUG: every sample (10s) — captured in log file but not console.
            # INFO: every 30s — less noise for long cooldowns.
            logger.debug(
                "Cooldown sample: cpu=%.1f°C gpu=%.1f°C elapsed=%.0fs",
                cpu_t,
                gpu_t,
                now - start_mono,
            )
            if now - last_log >= 30:
                logger.info(
                    "Cooldown: cpu=%.1f°C gpu=%.1f°C elapsed=%.0fs remaining=%.0fs",
                    cpu_t,
                    gpu_t,
                    now - start_mono,
                    deadline - now,
                )
                last_log = now

            time.sleep(check_interval)
        else:
            logger.warning(
                "Cooldown hit max_wait (%ds) without reaching temp target (%.0f°C). Proceeding.",
                max_wait,
                temp_target,
            )


# ---------------------------------------------------------------------------
# Apply CPU affinity
# ---------------------------------------------------------------------------


def _apply_cpu_affinity(pid: int, mask: str | None) -> bool:
    """
    Set CPU affinity on the given process.
    mask: None = no change (OS default); "0-15" = P-cores only
    Returns True if set successfully.
    """
    if mask is None:
        return True

    try:
        import psutil

        proc = psutil.Process(pid)
        # Parse mask like "0-15" into a list of CPU IDs
        cpus: list[int] = []
        for part in mask.split(","):
            part = part.strip()
            if "-" in part:
                start, end = part.split("-", 1)
                cpus.extend(range(int(start), int(end) + 1))
            else:
                cpus.append(int(part))

        proc.cpu_affinity(cpus)
        logger.info("CPU affinity set: pid=%d mask='%s' cpus=%s", pid, mask, cpus)
        return True
    except Exception as exc:
        logger.error("Failed to set CPU affinity pid=%d mask='%s': %s", pid, mask, exc)
        return False


# ---------------------------------------------------------------------------
# Campaign validation flows
# ---------------------------------------------------------------------------


def validate_campaign(
    campaign_id: str,
    values_override: list | None = None,
    baseline_path: Path = BASELINE_YAML,
    mode_flag: str | None = None,
) -> bool:
    """
    Perform pre-flight checks: files, purity, environment.
    Exposed for unified CLI use (quantmap run --validate).
    """
    console.print(f"\n[bold]QuantMap validation: {campaign_id}[/bold]")
    console.print("=" * 60)
    # Derive effective lab root FIRST — _setup_logging must receive the
    # correct logs_dir or the runner log file lands in the wrong directory.
    _eff_lab_root_val = _derive_lab_root(baseline_path)
    _eff_logs_dir_val = _eff_lab_root_val / "logs"

    # Effective campaign identity — same logic as run_campaign.
    # values_override is not yet validated here (check 3.5 does that), but the
    # helper is safe to call with any list; it only formats the string.
    _eff_cid_val = _derive_effective_campaign_id(
        campaign_id, values_override, mode_flag
    )

    _setup_logging(_eff_cid_val, logs_dir=_eff_logs_dir_val, log_prefix="validate")
    logger.info("Validating campaign: %s  (baseline=%s)", _eff_cid_val, baseline_path)
    if baseline_path != BASELINE_YAML:
        logger.info("INFO: --baseline override active: %s", baseline_path)
        from rich.markup import escape

        console.print(f"[dim]Active baseline: {escape(str(baseline_path))}[/dim]")

    if _eff_cid_val != campaign_id:
        if mode_flag == "quick":
            _val_scope_reason = "--mode quick"
        elif mode_flag == "standard":
            _val_scope_reason = "--mode standard"
        else:
            _val_scope_reason = "--values scope"
        logger.info(
            "Effective run ID (%s): %s  (parent campaign: %s)",
            _val_scope_reason,
            _eff_cid_val,
            campaign_id,
        )
        console.print(
            f"[yellow]Effective run ID:[/yellow] {_eff_cid_val}  "
            f"[dim](parent campaign: {campaign_id})[/dim]"
        )
    if _eff_lab_root_val != LAB_ROOT:
        logger.info("Lab root (namespaced): %s", _eff_lab_root_val)
        console.print(f"[dim]Lab root (namespaced): {_eff_lab_root_val}[/dim]")
    else:
        logger.info("Lab root (default): %s", _eff_lab_root_val)

    ok = True

    def _check(label: str, passed: bool, detail: str = "") -> bool:
        """Print a pass/fail check line and return the boolean result."""
        status = "[green]PASS[/green]" if passed else "[bold red]FAIL[/bold red]"
        msg = f"  {status}  {label}" + (f"  — {detail}" if detail else "")
        console.print(msg)
        log_msg = f"  {'PASS' if passed else 'FAIL'}  {label}" + (
            f"  — {detail}" if detail else ""
        )
        (logger.info if passed else logger.error)(log_msg)
        return passed

    console.print(f"\n[bold]Validating campaign: {campaign_id}[/bold]")

    # 1. baseline.yaml
    try:
        baseline = load_baseline(baseline_path)
        ok = _check(f"baseline YAML loads: {baseline_path}", True) and ok
    except Exception as exc:
        _check(f"baseline YAML loads: {baseline_path}", False, str(exc))
        return False  # can't continue without baseline

    # 2. campaign YAML
    try:
        campaign = load_campaign(campaign_id)
        ok = (
            _check(
                "campaign YAML loads", True, str(CAMPAIGNS_DIR / f"{campaign_id}.yaml")
            )
            and ok
        )
    except Exception as exc:
        _check("campaign YAML loads", False, str(exc))
        return False  # can't continue without campaign

    # 3. Purity check
    try:
        variable = validate_campaign_purity(baseline, campaign)
        values = campaign.get("values", [])
        ok = (
            _check(
                "campaign purity (one variable)",
                True,
                f"variable={variable!r}, {len(values)} values: {values}",
            )
            and ok
        )
    except CampaignPurityViolationError as exc:
        ok = _check("campaign purity (one variable)", False, str(exc)) and ok

    # 3.5 Values override validation (if --values used)
    if values_override is not None:
        campaign_values_all = campaign.get("values", [])
        bad_vals = [v for v in values_override if v not in campaign_values_all]
        ok = (
            _check(
                "--values override: all values present in campaign",
                len(bad_vals) == 0,
                (
                    f"using {len(values_override)} of {len(campaign_values_all)} values: {values_override}"
                    if not bad_vals
                    else f"invalid: {bad_vals}; campaign has: {campaign_values_all}"
                ),
            )
            and ok
        )
        _check(
            "effective run ID",
            True,
            f"{_eff_cid_val}",
        )

    # 3.6 Mode identity checks (if --mode quick or --mode standard used)
    if mode_flag == "quick":
        _check(
            "effective run ID (--mode quick)",
            True,
            f"{_eff_cid_val}  (isolated from Full/Standard run of same campaign)",
        )
        _check(
            "--mode quick cycles",
            True,
            f"{QUICK_CYCLES_PER_CONFIG} cycle per config (broad but shallow — lowest-confidence full-coverage)",
        )
    elif mode_flag == "standard":
        _check(
            "effective run ID (--mode standard)",
            True,
            f"{_eff_cid_val}  (isolated from Full run of same campaign)",
        )
        _check(
            "--mode standard cycles",
            True,
            f"{STANDARD_CYCLES_PER_CONFIG} cycles per config (reduced repetition — development-grade)",
        )

    # 4. Request files
    req_cfg = baseline.get("requests", {})
    if not req_cfg:
        ok = (
            _check(
                "request files defined in baseline.yaml",
                False,
                "baseline.yaml has no 'requests:' section",
            )
            and ok
        )
    else:
        for req_name, rel_path in req_cfg.items():
            full_path = _REPO_ROOT / rel_path
            ok = (
                _check(
                    f"request file: {req_name}",
                    full_path.is_file(),
                    str(full_path),
                )
                and ok
            )

    # 5. Runtime binaries — server binary and first model shard
    #
    # These are the two most common silent-failure points:
    #   a) SERVER_BIN: stale path after rebuilding llama.cpp in a new directory
    #   b) MODEL_PATH: incomplete shard download or wrong first-shard filename
    #
    # Import here (not at module top) to avoid import-time side effects when
    # src.server is loaded — it reads env vars and resolves paths at import.
    from src.server import SERVER_BIN as _server_bin, MODEL_PATH as _model_path  # noqa: PLC0415

    # Server binary: exists, is a file, non-zero (zero-byte = failed/incomplete build)
    bin_exists = _server_bin.is_file()
    bin_size = _server_bin.stat().st_size if bin_exists else 0
    bin_nonempty = bin_size > 0
    bin_executable = bin_exists and os.access(_server_bin, os.X_OK)

    # Path goes in the label — not the detail — so the resolved path is the
    # first thing the user reads on both PASS and FAIL.  This makes it
    # immediately obvious whether the env var was picked up or not.
    if bin_exists:
        bin_detail = f"{bin_size / 1024:.0f} KB"
        bin_detail += (
            ", executable" if bin_executable else ", NOT executable — missing chmod +x?"
        )
    else:
        bin_detail = f"QUANTMAP_SERVER_BIN env = {os.environ.get('QUANTMAP_SERVER_BIN', '<not set>')}"

    ok = (
        _check(
            f"server binary: {_server_bin}",
            bin_exists and bin_nonempty,
            bin_detail,
        )
        and ok
    )
    if bin_exists and bin_nonempty and not bin_executable:
        # Non-fatal on Windows (X_OK is extension-based and always true for .exe),
        # but a genuine warning on Linux/macOS where chmod +x may have been forgotten.
        _check(f"server binary executable: {_server_bin}", bin_executable, "")

    # Model path: first shard exists and the model set is plausibly real.
    #
    # Some multi-shard models (e.g. unsloth/MiniMax-M2.5-GGUF UD-Q3_K_XL) use
    # a small header/index file as shard 1 (~8 MB) with the actual weights in
    # shards 2-4 (~49 GB each).  Requiring shard 1 to be >100 MB incorrectly
    # rejects these layouts.
    #
    # Acceptance rule:
    #   (a) shard 1 is >100 MB  (single-file or standard multi-shard layout), OR
    #   (b) shard 1 is small AND shard 2 (00002-of-NNNNN) exists and is >100 MB
    #       (header-shard layout — confirms weight files are present)
    model_exists = _model_path.is_file()
    model_size_bytes = _model_path.stat().st_size if model_exists else 0
    model_size_gb = model_size_bytes / (1024**3)
    model_plausible = model_size_gb > 0.1  # >100 MB — standard layout

    shard2_detail = ""
    if model_exists and not model_plausible:
        # Check for header-shard layout: look for 00002-of-NNNNN adjacent shard.
        shard2_name = _model_path.name.replace("00001-of-", "00002-of-", 1)
        if shard2_name != _model_path.name:
            shard2_path = _model_path.parent / shard2_name
            if shard2_path.is_file():
                shard2_bytes = shard2_path.stat().st_size
                if shard2_bytes > 100 * 1024 * 1024:  # >100 MB
                    model_plausible = True
                    shard2_gb = shard2_bytes / (1024**3)
                    shard2_detail = (
                        f"; shard 2 present ({shard2_gb:.1f} GB) — header-shard layout"
                    )

    # Same pattern as the binary check: path in the label so it leads the line.
    if model_exists:
        if model_size_bytes < 1024**2:
            size_str = f"{model_size_bytes / 1024:.0f} KB"
        elif model_size_bytes < 1024**3:
            size_str = f"{model_size_bytes / 1024**2:.1f} MB"
        else:
            size_str = f"{model_size_gb:.1f} GB"
        model_detail = size_str + shard2_detail
        if not model_plausible:
            model_detail += (
                " — expected >100 MB for a real GGUF shard; set QUANTMAP_MODEL_PATH"
            )
    else:
        model_detail = f"QUANTMAP_MODEL_PATH env = {os.environ.get('QUANTMAP_MODEL_PATH', '<not set>')}"

    ok = (
        _check(
            f"model shard 1: {_model_path}",
            model_exists and model_plausible,
            model_detail,
        )
        and ok
    )

    # 6. Baseline completeness
    lab = baseline.get("lab", {})
    for key in (
        "cycles_per_config",
        "requests_per_cycle",
        "cooldown_between_configs_s",
    ):
        ok = (
            _check(
                f"baseline.yaml lab.{key} present",
                key in lab,
                f"value={lab.get(key, '<MISSING>')!r}",
            )
            and ok
        )

    ref = baseline.get("reference", {})
    for key in ("warm_tg_median_ts", "warm_ttft_median_ms", "cold_ttft_ms"):
        ok = (
            _check(
                f"baseline.yaml reference.{key} present",
                key in ref,
                f"value={ref.get(key, '<MISSING>')!r}",
            )
            and ok
        )

    # 7. elimination_overrides keys (if present)
    overrides = campaign.get("elimination_overrides", {})
    if overrides:
        valid_keys = set(ELIMINATION_FILTERS.keys())
        for key in overrides:
            ok = (
                _check(
                    f"elimination_overrides.{key} is a known filter",
                    key in valid_keys,
                    f"valid keys: {sorted(valid_keys)}"
                    if key not in valid_keys
                    else "",
                )
                and ok
            )

    # 8. oom_boundary_sweep: values must be ascending
    if campaign.get("oom_boundary_sweep", False):
        values = campaign.get("values", [])
        is_sorted = values == sorted(values)
        ok = (
            _check(
                "oom_boundary_sweep: values ascending",
                is_sorted,
                f"values must be in ascending order for early termination to be correct; "
                f"got {values}"
                if not is_sorted
                else f"{values}",
            )
            and ok
        )

    # 9. Environment checks
    _run_preflight_checks(_server_bin, _model_path, _eff_lab_root_val, is_dry_run=True)

    # Summary
    console.print()
    if ok:
        configs = build_config_list(baseline, campaign)
        if values_override is not None:
            all_count = len(configs)
            configs = [c for c in configs if c["variable_value"] in values_override]
            console.print(
                f"[dim]--values override: {len(configs)} of {all_count} campaign configs "
                f"(values={values_override})[/dim]"
            )
        # Resolve effective cycles/requests using the same layer ordering as run_campaign:
        # baseline → campaign YAML → mode-specific default → (CLI --cycles not available here)
        cycles = campaign.get("cycles_per_config", lab.get("cycles_per_config", 5))
        reqs = campaign.get("requests_per_cycle", lab.get("requests_per_cycle", 6))
        source_parts: list[str] = []
        if "cycles_per_config" in campaign:
            source_parts.append(f"cycles from campaign YAML ({cycles})")
        if mode_flag == "quick":
            # Quick mode override applied here to match run_campaign Layer 2.5 behavior.
            # CLI --cycles is not available in validate; if user passes --cycles it will
            # take precedence at actual run time.
            cycles = QUICK_CYCLES_PER_CONFIG
            source_parts.append(f"cycles from Quick mode default ({cycles})")
        elif mode_flag == "standard":
            cycles = STANDARD_CYCLES_PER_CONFIG
            source_parts.append(f"cycles from Standard mode default ({cycles})")
        if "requests_per_cycle" in campaign:
            source_parts.append(f"requests from campaign YAML ({reqs})")
        source_note = (
            f"  [dim]({'; '.join(source_parts)})[/dim]" if source_parts else ""
        )

        warm_per_cycle = reqs - 1  # first request each cycle is cold
        warm_samples = len(configs) and (cycles * warm_per_cycle)

        console.print(
            f"[bold green]All checks passed.[/bold green]  "
            f"{len(configs)} configs × {cycles} cycles × {reqs} requests = "
            f"{len(configs) * cycles * reqs} total requests.{source_note}"
        )
        _validate_run_mode = resolve_run_mode(values_override, mode_flag)
        if warm_samples < 20:
            if _validate_run_mode == "custom":
                console.print(
                    f"  [dim]Note: {warm_samples} warm samples per config — "
                    f"Custom run, sparse data is intentional. "
                    f"Results are valid for comparison within the tested subset only.[/dim]"
                )
            elif _validate_run_mode == "quick":
                console.print(
                    f"  [dim]Note: {warm_samples} warm samples per config — "
                    f"Quick run (1 cycle, complete coverage). Broad but shallow. "
                    f"Lowest-confidence full-coverage result. "
                    f"Use Standard or Full for deeper confirmation.[/dim]"
                )
            elif _validate_run_mode == "standard":
                console.print(
                    f"  [dim]Note: {warm_samples} warm samples per config — "
                    f"Standard run (reduced repetition). Development-grade result. "
                    f"Run Full for higher-confidence statistics.[/dim]"
                )
            else:
                console.print(
                    f"  [dim]Note: {warm_samples} warm samples per config — "
                    f"detectable difference ~0.4 t/s at 95% confidence. "
                    f"Use --cycles {max(cycles + 1, 4)} for narrower confidence interval.[/dim]"
                )
        logger.info("Validation passed: %s", campaign_id)
    else:
        console.print(
            "[bold red]Validation FAILED — fix errors above before running.[/bold red]"
        )
        logger.error("Validation failed: %s", campaign_id)

    return ok


# ---------------------------------------------------------------------------
# Campaign evidence (runner-side; feeds campaign_outcome inputs)
# ---------------------------------------------------------------------------


def _fetch_campaign_evidence_summary(
    conn: sqlite3.Connection,
    campaign_id: str,
) -> CampaignEvidenceSummary:
    """Aggregate measurement-truth counters from the lab DB for the evaluator.

    SQL-only: sums config/cycle status rows and counts successful requests tied to
    completed cycles. Does not interpret campaign outcome — ``evaluate_campaign_outcome``
    consumes the resulting ``CampaignEvidenceSummary``.
    """
    row_cfg = conn.execute(
        """
        SELECT
            COUNT(*) AS total,
            COALESCE(SUM(CASE WHEN status = 'complete' THEN 1 ELSE 0 END), 0) AS completed,
            COALESCE(SUM(CASE WHEN status = 'oom' THEN 1 ELSE 0 END), 0) AS oom,
            COALESCE(SUM(CASE WHEN status = 'skipped_oom' THEN 1 ELSE 0 END), 0) AS skipped_oom,
            COALESCE(SUM(CASE WHEN status = 'degraded' THEN 1 ELSE 0 END), 0) AS degraded
        FROM configs
        WHERE campaign_id=?
        """,
        (campaign_id,),
    ).fetchone()

    row_cyc = conn.execute(
        """
        SELECT
            COUNT(*) AS attempted,
            COALESCE(SUM(CASE WHEN status = 'complete' THEN 1 ELSE 0 END), 0) AS complete,
            COALESCE(SUM(CASE WHEN status = 'invalid' THEN 1 ELSE 0 END), 0) AS invalid
        FROM cycles
        WHERE campaign_id=?
        """,
        (campaign_id,),
    ).fetchone()

    row_req = conn.execute(
        """
        SELECT COUNT(*) FROM requests
        WHERE campaign_id=? AND outcome='success' AND cycle_status='complete'
        """,
        (campaign_id,),
    ).fetchone()

    has_success = int(row_req[0] if row_req else 0) > 0

    return CampaignEvidenceSummary(
        configs_total=int(row_cfg[0] if row_cfg else 0),
        configs_completed=int(row_cfg[1] if row_cfg else 0),
        configs_oom=int(row_cfg[2] if row_cfg else 0),
        configs_skipped_oom=int(row_cfg[3] if row_cfg else 0),
        configs_degraded=int(row_cfg[4] if row_cfg else 0),
        cycles_attempted=int(row_cyc[0] if row_cyc else 0),
        cycles_complete=int(row_cyc[1] if row_cyc else 0),
        cycles_invalid=int(row_cyc[2] if row_cyc else 0),
        has_any_success_request=has_success,
    )


def _build_campaign_outcome_inputs(  # NOSONAR
    *,
    campaign_id: str,
    effective_campaign_id: str,
    db_path: Path,
    measurement_evidence: CampaignEvidenceSummary,
    measurement_hints: dict[str, Any],
    user_interrupted: bool = False,
    post_measurement_interrupted: bool = False,
    telemetry_aborted_before_db: bool = False,
    backend_policy_blocked: bool = False,
    fatal_exception_during_measurement: bool = False,
    fatal_exception_message: str | None = None,
    scoring_completed: bool = False,
    passing_count: int = 0,
    eliminated_count: int = 0,
    unrankable_count: int = 0,
    winner_config_id: str | None = None,
    unrankable_reason: str | None = None,
    report_ok: bool | None = None,
    run_reports_ok: bool | None = None,
    metadata_ok: bool | None = None,
) -> CampaignOutcomeInputs:
    """Assemble runner-side inputs for ``evaluate_campaign_outcome``.

    Reads the four campaign status columns once and coerces
    ``measurement_hints["last_backend_failure_reason"]`` to ``str | None``.
    Does not evaluate, project, render, exit, write to the DB, or mark a
    campaign complete — caller-supplied path-specific flags (interrupt, abort,
    scoring, report) own those concerns. Truth still flows through
    ``evaluate_campaign_outcome``; this helper only normalizes inputs.
    """
    _last_br_raw = measurement_hints.get("last_backend_failure_reason")
    _last_br_val = _last_br_raw if isinstance(_last_br_raw, str) else None
    with get_connection(db_path) as _camp_conn:
        _camp_row = _camp_conn.execute(
            "SELECT status, analysis_status, report_status, failure_reason FROM campaigns WHERE id=?",
            (effective_campaign_id,),
        ).fetchone()
    _camp_status = (
        str(_camp_row["status"])
        if _camp_row and _camp_row["status"] is not None
        else None
    )
    _camp_analysis = (
        str(_camp_row["analysis_status"])
        if _camp_row and _camp_row["analysis_status"] is not None
        else None
    )
    _camp_report = (
        str(_camp_row["report_status"])
        if _camp_row and _camp_row["report_status"] is not None
        else None
    )
    _camp_failure_reason = (
        str(_camp_row["failure_reason"])
        if _camp_row and _camp_row["failure_reason"] is not None
        else None
    )
    return CampaignOutcomeInputs(
        campaign_id=campaign_id,
        effective_campaign_id=effective_campaign_id,
        campaign_db_status=_camp_status,
        analysis_status=_camp_analysis,
        report_status=_camp_report,
        failure_reason=_camp_failure_reason,
        user_interrupted=user_interrupted,
        post_measurement_interrupted=post_measurement_interrupted,
        telemetry_aborted_before_db=telemetry_aborted_before_db,
        backend_policy_blocked=backend_policy_blocked,
        fatal_exception_during_measurement=fatal_exception_during_measurement,
        fatal_exception_message=fatal_exception_message,
        evidence=measurement_evidence,
        scoring_completed=scoring_completed,
        passing_count=passing_count,
        eliminated_count=eliminated_count,
        unrankable_count=unrankable_count,
        winner_config_id=winner_config_id,
        unrankable_reason=unrankable_reason,
        report_ok=report_ok,
        run_reports_ok=run_reports_ok,
        metadata_ok=metadata_ok,
        last_backend_failure_reason=_last_br_val,
    )


def _render_campaign_post_run_review_screen(
    *,
    effective_campaign_id: str,
    read_model: FinalReviewReadModel,
    lab_root: Path,
    model_identity: str,
    db_path: Path,
    yolo_mode: bool,
    artifact_ok_map: dict[str, bool | None],
) -> None:
    """Diagnostics path + artifact presentation + post-run review UI (shared seam).

    DB-backed statuses belong on ``CampaignOutcomeInputs``; ``artifact_ok_map``
    only adjusts review-screen labels for known artifact types.
    """
    _diagnostics_path: str | None = None
    try:
        _eff_diagnostics_folder = artifact_dir(
            lab_root,
            "logs",
            model_identity,
            effective_campaign_id,
            create=False,
        )
        _diagnostics_path = str(_eff_diagnostics_folder)
    except Exception as _diag_exc:
        logger.warning("Could not resolve diagnostics path: %s", _diag_exc)

    _artifact_list: list[dict] | None = None
    try:
        _artifact_list = get_campaign_artifact_paths(
            lab_root, effective_campaign_id, db_path=db_path
        )
        if _artifact_list is not None:
            for _art in _artifact_list:
                _mapped_ok = artifact_ok_map.get(_art["artifact_type"])
                if _mapped_ok is False:
                    _art["db_status"] = "failed"
                    _art["exists"] = False
    except Exception as _art_list_exc:
        logger.warning(
            "Could not retrieve artifact paths for review screen: %s", _art_list_exc
        )

    ui.render_post_run_review_from_read_model(
        campaign_id=effective_campaign_id,
        read_model=read_model,
        artifacts=_artifact_list,
        diagnostics_path=_diagnostics_path,
        yolo_mode=yolo_mode,
    )


def _finalize_interrupt_post_run_review(
    *,
    campaign_id: str,
    effective_campaign_id: str,
    measurement_evidence: CampaignEvidenceSummary,
    measurement_hints: dict[str, Any],
    db_path: Path,
    lab_root: Path,
    model_identity: str,
    yolo_mode: bool,
    run_plan: RunPlan,
    run_start_time: float,
) -> None:
    """Evaluate + project + render for KeyboardInterrupt (no process exit).

    Caller must immediately terminate the process with interrupt exit code 130.
    Caller must not run analysis/report/export — this path skips those stages.
    """
    failure_cause = None
    failure_remediation = _INTERRUPT_FINAL_REVIEW_REMEDIATION
    _outcome_inputs = _build_campaign_outcome_inputs(
        campaign_id=campaign_id,
        effective_campaign_id=effective_campaign_id,
        db_path=db_path,
        measurement_evidence=measurement_evidence,
        measurement_hints=measurement_hints,
        user_interrupted=True,
    )
    _campaign_outcome = evaluate_campaign_outcome(_outcome_inputs)
    _review_read_model = project_final_review(
        _campaign_outcome,
        metrics=FinalReviewMetricsSnapshot(
            elapsed_seconds=time.monotonic() - run_start_time,
            run_mode=run_plan.run_mode,
        ),
        runner_failure_cause=failure_cause,
        runner_failure_remediation=failure_remediation,
    )
    _render_campaign_post_run_review_screen(
        effective_campaign_id=effective_campaign_id,
        read_model=_review_read_model,
        lab_root=lab_root,
        model_identity=model_identity,
        db_path=db_path,
        yolo_mode=yolo_mode,
        artifact_ok_map={
            ARTIFACT_CAMPAIGN_SUMMARY: False,
            ARTIFACT_RUN_REPORTS: False,
            ARTIFACT_METADATA: False,
        },
    )


def _finalize_pre_measurement_abort_review(
    *,
    campaign_id: str,
    effective_campaign_id: str,
    lab_root: Path,
    run_start_time: float,
    run_plan: "RunPlan | None" = None,
    telemetry_aborted_before_db: bool = False,
    backend_policy_blocked: bool = False,
    db_path: Path | None = None,
    failure_detail: str | None = None,
) -> None:
    """Evaluate + project + render for pre-measurement aborts (no-op if both flags false).

    Handles two early-exit paths that previously called sys.exit(1) directly:
      - TelemetryStartupError: fired before DB is initialized; uses empty evidence.
      - BackendExecutionPolicyError: fired after DB init but before any cycles;
        reads the campaign row via db_path for structured status fields.

    Caller must immediately call sys.exit(1) after this function returns.
    This function must not call sys.exit itself — exit-code policy belongs to the caller.
    """
    if not telemetry_aborted_before_db and not backend_policy_blocked:
        return

    _model_identity = infer_model_identity()
    _empty_evidence = CampaignEvidenceSummary()
    _metrics = FinalReviewMetricsSnapshot(
        elapsed_seconds=time.monotonic() - run_start_time,
        run_mode=run_plan.run_mode if run_plan else None,
    )

    if telemetry_aborted_before_db:
        # DB does not exist yet — construct inputs directly without a DB read.
        _outcome_inputs = CampaignOutcomeInputs(
            campaign_id=campaign_id,
            effective_campaign_id=effective_campaign_id,
            telemetry_aborted_before_db=True,
            evidence=_empty_evidence,
        )
    else:
        # DB exists with a campaign row written before the policy check.
        if db_path is None:
            raise RuntimeError(
                "_finalize_pre_measurement_abort_review: db_path is required "
                "when backend_policy_blocked=True (DB must exist before policy check)"
            )
        _outcome_inputs = _build_campaign_outcome_inputs(
            campaign_id=campaign_id,
            effective_campaign_id=effective_campaign_id,
            db_path=db_path,
            measurement_evidence=_empty_evidence,
            measurement_hints={},
            backend_policy_blocked=True,
        )

    _campaign_outcome = evaluate_campaign_outcome(_outcome_inputs)
    _review_read_model = project_final_review(
        _campaign_outcome,
        metrics=_metrics,
        runner_failure_cause=failure_detail,
        runner_failure_remediation=None,
    )
    _render_campaign_post_run_review_screen(
        effective_campaign_id=effective_campaign_id,
        read_model=_review_read_model,
        lab_root=lab_root,
        model_identity=_model_identity,
        db_path=db_path or lab_root / "db" / LAB_SQLITE_FILENAME,
        yolo_mode=False,
        artifact_ok_map={},
    )


# ---------------------------------------------------------------------------
# Single cycle execution
# ---------------------------------------------------------------------------


def _run_cycle(
    conn: sqlite3.Connection,
    config: dict[str, Any],
    cycle_number: int,
    cycle_id: int,
    campaign_id: str,
    lab_config: dict[str, Any],
    request_files: dict[str, Path],
    collector: tele.TelemetryCollector,
    console: Console,
    logs_dir: Path | None = None,
    raw_telemetry_jsonl_path: Path | None = None,
    measurement_hints: dict[str, Any] | None = None,
) -> tuple[bool, list[dict]]:
    """
    Run one cycle (server start + N requests).
    Returns (thermal_event_occurred, list_of_result_dicts).

    On any crash:
      - Marks all started-but-incomplete requests as cycle_status=invalid
      - Marks cycle as invalid in the database
      - Returns (False, [])

    Thermal event:
      - If detected mid-cycle, returns (True, [])
      - Cycle marked invalid reason=thermal_event
    """
    config_id = config["config_id"]
    server_args = config["server_args"]
    cpu_affinity_mask = config.get("cpu_affinity_mask")

    schedule = _build_request_schedule(cycle_number, lab_config, request_files)
    inter_request_delay = lab_config.get("inter_request_delay_s", 20)
    ready_timeout = lab_config.get("server_ready_timeout_s", 120)
    bind_timeout = lab_config.get("server_bind_timeout_s", 300)

    results: list[dict] = []
    thermal_event = False

    from src.backends import (  # noqa: PLC0415 — lazy: avoids EnvironmentError on --list/--validate
        BackendFailureReason,
        BackendStartupError,
        BackendKind,
        BackendLaunchRequest,
        start_backend_session,
    )

    try:
        request = BackendLaunchRequest(
            backend_kind=BackendKind.LLAMACPP,
            campaign_id=campaign_id,
            config_id=config_id,
            cycle_number=cycle_number,
            extra_args=server_args,
            ready_timeout_s=ready_timeout,
            bind_timeout_s=bind_timeout,
            logs_dir=logs_dir,
        )
        with start_backend_session(request) as session:
            base_url = session.base_url
            server_pid = session.pid
            server_log = session.log_file
            resolved_cmd = session.resolved_cmd_str

            # Apply CPU affinity if specified (L4: check return value)
            if cpu_affinity_mask:
                affinity_ok = _apply_cpu_affinity(server_pid, cpu_affinity_mask)
                if not affinity_ok:
                    logger.warning(
                        "CPU affinity NOT applied for config %s (pid=%d mask='%s') — "
                        "proceeding without affinity; results may show more variability.",
                        config_id,
                        server_pid,
                        cpu_affinity_mask,
                    )

            # Update telemetry with the new server PID and cycle_id
            collector.start(
                campaign_id, config_id, server_pid=server_pid, cycle_id=cycle_id
            )

            # Update cycle record with server details (Phase 2 Scoped)
            try:
                conn.execute(
                    """UPDATE cycles SET status='started', server_pid=?, server_log_path=?,
                       started_at=?, no_warmup=?, attempt_count=?, startup_duration_s=?
                       WHERE id=?""",
                    (
                        server_pid,
                        str(server_log),
                        datetime.now(timezone.utc).isoformat(),
                        int(session.no_warmup),
                        session.attempt_count,
                        session.startup_duration_s,
                        cycle_id,
                    ),
                )
                conn.commit()
            except Exception as exc:
                raise RuntimeError(
                    f"FATAL: Failed to update cycle {cycle_id} startup details: {exc}"
                ) from exc

            logger.info(
                "Cycle %d/%s started — server pid=%d port=%s no_warmup=%s",
                cycle_number,
                config_id,
                server_pid,
                session.port,
                session.no_warmup,
            )

            # --- Execute requests -------------------------------------------
            for req_idx, req_type, payload_path in schedule:
                # Check for thermal event before each request
                # (telemetry has been running since server start)
                with collector._lock:
                    recent_samples = list(collector._samples)[-3:]  # last 6s
                for s in recent_samples:
                    if tele.check_thermal_event(s):
                        thermal_event = True
                        logger.error(
                            "THERMAL EVENT before req %d in cycle %d/%s — aborting cycle",
                            req_idx,
                            cycle_number,
                            config_id,
                        )
                        break

                if thermal_event:
                    break

                # Load payload
                payload = load_request_payload(payload_path)

                console.print(
                    f"  [dim]Cycle {cycle_number}/{lab_config.get('cycles_per_config', 5)}"
                    f"  req {req_idx}/{len(schedule)}"
                    f"  {req_type}  {'(cold)' if req_idx == 1 else '(warm)'}[/dim]"
                )

                result = measure_request_sync(
                    base_url=base_url,
                    payload=payload,
                    request_type=req_type,
                    campaign_id=campaign_id,
                    config_id=config_id,
                    cycle_number=cycle_number,
                    request_index=req_idx,
                    timeout_s=300.0,
                )

                result_dict = result.to_dict()
                result_dict["server_pid"] = server_pid
                result_dict["resolved_command"] = resolved_cmd
                result_dict["resolved_cmd_argv"] = session.resolved_cmd_argv

                # Write to raw-telemetry.jsonl (canonical merged stream)
                if raw_telemetry_jsonl_path:
                    write_raw_jsonl(
                        raw_telemetry_jsonl_path,
                        result_dict,
                        stream="requests",
                    )

                # Write to SQLite (Phase 2 Scoped)
                try:
                    write_request(conn, cycle_id, result_dict)
                    conn.commit()
                except Exception as exc:
                    raise RuntimeError(
                        f"FATAL: Failed to write request result to DB: {exc}"
                    ) from exc

                results.append(result_dict)

                logger.info(
                    "req %d/%d %s outcome=%s ttft=%.1fms tg=%.2ft/s",
                    req_idx,
                    len(schedule),
                    req_type,
                    result.outcome.value,
                    result.ttft_ms or 0,
                    result.predicted_per_second or 0,
                )

                # Inter-request delay (except after last request)
                if req_idx < len(schedule):
                    time.sleep(inter_request_delay)

    except Exception as exc:
        from src.settings_env import SettingsEnvError  # noqa: PLC0415
        from src.server import ServerOOMError

        if isinstance(exc, SettingsEnvError):
            # Configuration/env contract failure must remain a clear setup failure.
            raise

        if isinstance(exc, BackendStartupError):
            startup_failure = exc.failure
            if startup_failure.reason is BackendFailureReason.GPU_OOM:
                logger.error(
                    "Cycle %d/%s backend startup OOM: %s",
                    cycle_number,
                    config_id,
                    startup_failure.message,
                )
                _mark_cycle_invalid(conn, cycle_id, "crash: OOM")
                raise ServerOOMError(
                    log_snippet=startup_failure.message,
                    log_path=startup_failure.log_path or Path(),
                    exit_code=startup_failure.exit_code,
                ) from exc

            logger.error(
                "Cycle %d/%s backend startup failed (%s): %s",
                cycle_number,
                config_id,
                startup_failure.reason.value,
                startup_failure.message,
            )
            _mark_cycle_invalid(
                conn,
                cycle_id,
                f"startup_failure: {startup_failure.reason.value}",
            )
            if measurement_hints is not None:
                measurement_hints["last_backend_failure_reason"] = (
                    startup_failure.reason.value
                )
            return False, []

        # Determine if this was an OOM
        is_oom = isinstance(exc, ServerOOMError)
        log_snippet = str(exc)

        # Check if the server crashed mid-cycle due to memory (i.e. KV cache exhaustion)
        if not is_oom:
            try:
                speed_short_path = request_files.get("speed_short")
                if speed_short_path is not None:
                    server_log = (
                        speed_short_path.parent.parent.parent / "logs"
                    )  # approximation or we can just use the config's last srv log
                # actually srv["log_file"] was defined inside the `with` block, we might not have it.
                # let's just accept the local `server_log` is possibly unbound if `start_server` failed.
            except Exception:
                pass

            # Use `server_log` if it is in locals and exists
            try:
                if "server_log" in locals() and server_log and server_log.is_file():
                    tail = server_log.read_text(encoding="utf-8", errors="replace")[
                        -3000:
                    ].lower()
                    if "out of memory" in tail:
                        is_oom = True
                        log_snippet = tail[-500:]
            except Exception:
                pass

        if is_oom:
            logger.error("Cycle %d/%s OOM detected: %s", cycle_number, config_id, exc)
            _mark_cycle_invalid(conn, cycle_id, "crash: OOM")
            raise ServerOOMError(
                log_snippet=log_snippet,
                log_path=server_log if "server_log" in locals() else Path(),
                exit_code=getattr(exc, "exit_code", -1),
            )

        logger.error(
            "Cycle %d/%s crashed: %s", cycle_number, config_id, exc, exc_info=True
        )
        # Mark existing results as invalid
        _mark_cycle_invalid(conn, cycle_id, f"crash: {exc}")
        return False, []

    finally:
        # Stop telemetry regardless of outcome
        samples, snapshots = collector.stop()
        logger.debug(
            "Cycle %d/%s telemetry: %d samples, %d snapshots",
            cycle_number,
            config_id,
            len(samples),
            len(snapshots),
        )

    # --- Post-cycle outcome -------------------------------------------------
    if thermal_event:
        _mark_cycle_invalid(conn, cycle_id, "thermal_event")
        return True, []

    # Mark cycle complete (Phase 2 Scoped)
    try:
        conn.execute(
            "UPDATE cycles SET status='complete', completed_at=? WHERE id=?",
            (datetime.now(timezone.utc).isoformat(), cycle_id),
        )
        conn.commit()
    except Exception as exc:
        raise RuntimeError(
            f"FATAL: Failed to mark cycle {cycle_id} complete: {exc}"
        ) from exc

    return False, results


def _mark_cycle_invalid(conn: sqlite3.Connection, cycle_id: int, reason: str) -> None:
    """Mark a cycle as invalid and update all its request records (Phase 2 Scoped)."""
    try:
        conn.execute(
            "UPDATE cycles SET status='invalid', invalid_reason=? WHERE id=?",
            (reason, cycle_id),
        )
        conn.execute(
            "UPDATE requests SET cycle_status='invalid' WHERE cycle_id=?",
            (cycle_id,),
        )
        conn.commit()
    except Exception as exc:
        # Severity A (Fatal) — truth-bearing state write failed
        raise RuntimeError(
            f"FATAL: Failed to mark cycle {cycle_id} invalid in DB: {exc}"
        ) from exc
    logger.warning("Cycle id=%d marked invalid: %s", cycle_id, reason)


# ---------------------------------------------------------------------------
# Single config execution
# ---------------------------------------------------------------------------


def _run_config(
    conn: sqlite3.Connection,
    config: dict[str, Any],
    campaign_id: str,
    lab_config: dict[str, Any],
    request_files: dict[str, Path],
    collector: tele.TelemetryCollector,
    progress_state: dict[str, Any],
    console: Console,
    oom_boundary_sweep: bool = False,
    state_dir: Path | None = None,
    state_file: Path | None = None,
    logs_dir: Path | None = None,
    environment_dir: Path | None = None,
    raw_telemetry_jsonl_path: Path | None = None,
    measurement_hints: dict[str, Any] | None = None,
) -> bool | str:
    """
    Run all cycles for one config. Returns True if config completed without
    thermal abort.

    When oom_boundary_sweep=True: returns "oom" if the server startup fails
    with a confirmed CUDA OOM on any cycle. Returns True on clean completion.
    When oom_boundary_sweep=False: behavior is unchanged; returns True/False.

    Updates progress.json before each cycle and after config completion.
    state_dir / state_file: effective locations for crash recovery state
    (derived from the active lab root; fall back to module-level defaults).
    logs_dir: effective server log directory (namespaced when --baseline used).
    """
    _eff_state_dir = state_dir if state_dir is not None else STATE_DIR
    _eff_state_file = state_file if state_file is not None else STATE_FILE
    _eff_logs_dir = logs_dir if logs_dir is not None else LOGS_DIR
    if environment_dir is not None:
        _eff_environment_dir = environment_dir
    elif raw_telemetry_jsonl_path is not None:
        measurement_campaign_dir = raw_telemetry_jsonl_path.parent
        model_dir = measurement_campaign_dir.parent
        artifacts_root_dir = model_dir.parent.parent
        _eff_environment_dir = (
            artifacts_root_dir
            / "environment"
            / model_dir.name
            / measurement_campaign_dir.name
        )
    else:
        _eff_environment_dir = STATE_DIR
    config_id = config["config_id"]
    cycles_per_config = lab_config.get("cycles_per_config", 5)

    try:
        thermal_events_total = conn.execute(
            "SELECT COUNT(*) FROM telemetry WHERE config_id=? AND campaign_id=? AND (power_limit_throttling=1 OR cpu_temp_c >= 100.0)",
            (config_id, campaign_id),
        ).fetchone()[0]
    except Exception:
        thermal_events_total = 0

    all_results: list[dict] = []

    console.print(
        f"\n[bold cyan]Config:[/bold cyan] {config_id}  "
        f"[dim]({config['variable_name']}={config['variable_value']})[/dim]"
    )
    logger.info(
        "=== Starting config %s (%s=%s) ===",
        config_id,
        config["variable_name"],
        config["variable_value"],
    )

    # Register config in DB (Phase 2 Scoped)
    try:
        full_config_json = json.dumps(config["full_config"])
        from src.server import get_production_command, get_runtime_env_summary  # noqa: PLC0415

        resolved_cmd = get_production_command(config["server_args"])
        runtime_env_json = json.dumps(get_runtime_env_summary())
        conn.execute(
            """INSERT OR IGNORE INTO configs
               (id, campaign_id, variable_name, variable_value, config_values_json,
                resolved_command, runtime_env_json, cpu_affinity_mask, status, started_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'running', ?)""",
            (
                config_id,
                campaign_id,
                config["variable_name"],
                json.dumps(config["variable_value"]),
                full_config_json,
                resolved_cmd,
                runtime_env_json,
                config.get("cpu_affinity_mask"),
                datetime.now(timezone.utc).isoformat(),
            ),
        )
        conn.commit()
    except Exception as exc:
        raise RuntimeError(
            f"FATAL: Failed to register config {config_id} in DB: {exc}"
        ) from exc

    def _run_cycles() -> None:
        """Inner loop shared by both OOM-boundary and standard paths."""
        nonlocal thermal_events_total
        for cycle_number in range(1, cycles_per_config + 1):
            # Update crash recovery state
            progress_state["current_config"] = config_id
            progress_state["current_cycle"] = cycle_number
            progress_state["last_update"] = datetime.now(timezone.utc).isoformat()
            _write_progress(progress_state, _eff_state_dir, _eff_state_file)

            console.print(f"  [bold]Cycle {cycle_number}/{cycles_per_config}[/bold]")
            logger.info(
                "--- Cycle %d/%d for %s ---", cycle_number, cycles_per_config, config_id
            )

            # Register cycle in DB (Phase 2 Scoped)
            existing = conn.execute(
                """SELECT id, status FROM cycles
                   WHERE config_id=? AND campaign_id=? AND cycle_number=?""",
                (config_id, campaign_id, cycle_number),
            ).fetchone()

            if existing is not None:
                existing_status = existing["status"]
                if existing_status in ("complete", "invalid"):
                    logger.info(
                        "Cycle %d/%s already %s — skipping",
                        cycle_number,
                        config_id,
                        existing_status,
                    )
                    console.print(
                        f"  [dim]Cycle {cycle_number}/{cycles_per_config} "
                        f"already {existing_status} — skipping[/dim]"
                    )
                    continue
                # Non-terminal: interrupted mid-run. Discard and restart.
                logger.info(
                    "Cycle %d/%s found in state '%s' — discarding partial data and restarting",
                    cycle_number,
                    config_id,
                    existing_status,
                )
                from src.db import write_jsonl_marker  # noqa: PLC0415

                if raw_telemetry_jsonl_path:
                    write_jsonl_marker(
                        raw_telemetry_jsonl_path,
                        "RESTART_CYCLE",
                        {
                            "config_id": config_id,
                            "cycle_number": cycle_number,
                            "reason": "resume_recovery",
                        },
                    )

                # Rule B: Surgical cleanup using cycle_id only. (Phase 2 Scoped)
                try:
                    _cid = existing["id"]
                    conn.execute("DELETE FROM requests WHERE cycle_id=?", (_cid,))
                    conn.execute("DELETE FROM telemetry WHERE cycle_id=?", (_cid,))
                    conn.execute(
                        "DELETE FROM background_snapshots WHERE cycle_id=?", (_cid,)
                    )
                    conn.execute("DELETE FROM cycles WHERE id=?", (_cid,))
                    conn.commit()
                except Exception as exc:
                    raise RuntimeError(
                        f"FATAL: Failed to clean up partial cycle data: {exc}"
                    ) from exc

            try:
                cur = conn.execute(
                    """INSERT INTO cycles (config_id, campaign_id, cycle_number, status)
                       VALUES (?, ?, ?, 'pending')""",
                    (config_id, campaign_id, cycle_number),
                )
                cycle_id = cast(int, cur.lastrowid)
                conn.commit()
            except Exception as exc:
                raise RuntimeError(
                    f"FATAL: Failed to insert pending cycle in DB: {exc}"
                ) from exc

            # Capture run context before cycle execution begins (one per cycle).
            # Failure is non-fatal: log it and let the cycle proceed.
            _ctx_path = (
                _eff_environment_dir
                / f"{config_id}_cycle{cycle_number:02d}_run_context.json"
            )
            try:
                from src.run_context import create_run_context  # noqa: PLC0415
                from src.server import MODEL_PATH as _ctx_model_path  # noqa: PLC0415

                logger.info(
                    "Capturing run context for cycle %d/%s ...",
                    cycle_number,
                    config_id,
                )
                _ctx = create_run_context(model_path=str(_ctx_model_path))
                _ctx_path.write_text(json.dumps(_ctx, indent=2), encoding="utf-8")
                logger.info("Run context persisted: %s", _ctx_path)
            except Exception as _ctx_exc:
                logger.warning(
                    "Run context capture failed — cycle %d/%s will proceed without it: %s",
                    cycle_number,
                    config_id,
                    _ctx_exc,
                )

            thermal_event, results = _run_cycle(
                conn=conn,
                config=config,
                cycle_number=cycle_number,
                cycle_id=cycle_id,
                campaign_id=campaign_id,
                lab_config=lab_config,
                request_files=request_files,
                collector=collector,
                console=console,
                logs_dir=_eff_logs_dir,
                raw_telemetry_jsonl_path=raw_telemetry_jsonl_path,
                measurement_hints=measurement_hints,
            )

            if thermal_event:
                thermal_events_total += 1
                logger.warning(
                    "Thermal event in cycle %d/%s (total events this config: %d)",
                    cycle_number,
                    config_id,
                    thermal_events_total,
                )
                # Continue to next cycle — thermal events are recorded but don't abort
                # the config (they disqualify the cycle and affect scoring)

            all_results.extend(results)

    from src.server import ServerOOMError  # noqa: PLC0415

    try:
        _run_cycles()
    except ServerOOMError as exc:
        logger.error("Config %s: OOM during server startup — %s", config_id, exc)
        if measurement_hints is not None:
            from src.backends.contracts import BackendFailureReason  # noqa: PLC0415

            measurement_hints["last_backend_failure_reason"] = (
                BackendFailureReason.GPU_OOM.value
            )
        try:
            conn.execute(
                "UPDATE configs SET status='oom', failure_detail=? "
                "WHERE id=? AND campaign_id=?",
                (exc.log_snippet[:500], config_id, campaign_id),
            )
            conn.commit()
        except Exception as db_exc:
            raise RuntimeError(
                f"FATAL: Failed to update config {config_id} status to 'oom': {db_exc}"
            ) from db_exc
        console.print(
            f"  [bold red]OOM:[/bold red] {config_id} — server ran out of GPU memory\n"
            f"  [dim]{exc.log_snippet.splitlines()[0][:120]}[/dim]"
        )
        completed = progress_state.get("completed_configs", [])
        if config_id not in completed:
            completed.append(config_id)
        progress_state["completed_configs"] = completed
        _write_progress(progress_state, _eff_state_dir, _eff_state_file)
        if oom_boundary_sweep:
            return "oom"
        return True

    # Mark config complete (Phase 2 Scoped)
    try:
        conn.execute(
            "UPDATE configs SET status='complete', completed_at=? WHERE id=? AND campaign_id=?",
            (datetime.now(timezone.utc).isoformat(), config_id, campaign_id),
        )
        conn.commit()
    except Exception as exc:
        raise RuntimeError(
            f"FATAL: Failed to mark config {config_id} complete: {exc}"
        ) from exc

    # Update progress state
    completed = progress_state.get("completed_configs", [])
    if config_id not in completed:
        completed.append(config_id)
    progress_state["completed_configs"] = completed
    progress_state["current_config"] = None
    progress_state["current_cycle"] = None
    _write_progress(progress_state, _eff_state_dir, _eff_state_file)

    # Summary log
    warm_tgs = [
        r["predicted_per_second"]
        for r in all_results
        if r.get("is_cold") is False
        and r.get("outcome") == RequestOutcome.SUCCESS.value
        and r.get("predicted_per_second") is not None
        and r.get("request_type") == "speed_short"
        and r.get("cycle_status") == "complete"
    ]
    if warm_tgs:
        # statistics.median() averages the two middle values for even N.
        # The previous floor-index formula returned the lower-middle element
        # for even-length lists (e.g. N=4 → index 2, not avg of [1],[2]). (LOW-3 fix)
        median_tg = statistics.median(warm_tgs)
        logger.info(
            "Config %s complete: %d warm speed_short results, median TG=%.2f t/s, "
            "thermal_events=%d",
            config_id,
            len(warm_tgs),
            median_tg,
            thermal_events_total,
        )
        console.print(
            f"  [green]Done:[/green] {len(warm_tgs)} warm results, "
            f"median TG=[bold]{median_tg:.2f}[/bold] t/s, "
            f"thermal_events={thermal_events_total}"
        )
    else:
        logger.warning("Config %s: no valid warm speed_short results", config_id)
        console.print(
            f"  [yellow]Warning:[/yellow] No valid warm results for {config_id}"
        )

    return True


# ---------------------------------------------------------------------------
# Main campaign runner
# ---------------------------------------------------------------------------


def run_campaign(
    campaign_id: str,
    dry_run: bool = False,
    resume: bool = True,
    cycles_override: int | None = None,
    requests_per_cycle_override: int | None = None,
    values_override: list | None = None,
    baseline_path: Path = BASELINE_YAML,
    mode_flag: str | None = None,
    scope_authority: str | None = None,
    acpm_planning_metadata: dict[str, Any] | None = None,
    yolo_mode: bool = False,
) -> None:
    """
    Run a complete campaign from start to finish (or resume if interrupted).

    This is the main entry point. Call from CLI or directly.

    Override resolution order (highest priority wins):
      1. CLI flags (--cycles, --requests-per-cycle)
      2. Mode-specific default (QUICK/STANDARD_CYCLES_PER_CONFIG) — only if no --cycles
      3. Campaign YAML (cycles_per_config, requests_per_cycle keys)
      4. baseline.yaml lab section (global defaults)
    """
    _effective_lab_root = _derive_lab_root(baseline_path)
    _eff_results_dir = _effective_lab_root / "results"
    _eff_logs_dir = _effective_lab_root / "logs"
    _eff_db_dir = _effective_lab_root / "db"
    _eff_state_dir = _effective_lab_root / "state"
    _eff_db_path = _eff_db_dir / LAB_SQLITE_FILENAME
    _eff_state_file = _eff_state_dir / "progress.json"

    effective_campaign_id = _derive_effective_campaign_id(
        campaign_id, values_override, mode_flag
    )

    _run_start_time = time.monotonic()

    _setup_logging(effective_campaign_id, logs_dir=_eff_logs_dir)
    logger.info("=" * 70)
    logger.info(
        "QuantMap campaign starting: %s  dry_run=%s  baseline=%s",
        effective_campaign_id,
        dry_run,
        baseline_path,
    )
    if effective_campaign_id != campaign_id:
        if mode_flag == "quick":
            _scope_reason = "--mode quick"
        elif mode_flag == "standard":
            _scope_reason = "--mode standard"
        else:
            _scope_reason = "--values scope"
        logger.info(
            "Effective run ID (%s): %s  (parent campaign: %s)",
            _scope_reason,
            effective_campaign_id,
            campaign_id,
        )
        console.print(
            f"[yellow]Effective run ID:[/yellow] {effective_campaign_id}  "
            f"[dim](parent campaign: {campaign_id})[/dim]"
        )
    if _effective_lab_root != LAB_ROOT:
        logger.info(
            "Lab root (namespaced): %s",
            _effective_lab_root,
        )
        console.print(f"[dim]Lab root (namespaced): {_effective_lab_root}[/dim]")
    else:
        logger.info("Lab root (default): %s", _effective_lab_root)
    logger.info("=" * 70)

    # -------------------------------------------------------------------------
    # Load configuration
    # -------------------------------------------------------------------------
    if baseline_path != BASELINE_YAML:
        logger.info("INFO: --baseline override active: %s", baseline_path)
    baseline = load_baseline(baseline_path)
    campaign = load_campaign(campaign_id)

    # Validate purity
    variable = validate_campaign_purity(baseline, campaign)

    # Build config list
    configs = build_config_list(baseline, campaign)

    # Apply values override (Custom mode — targeted subset run)
    if values_override is not None:
        if not values_override:
            raise ValueError("--values is empty — provide at least one value")
        campaign_values = campaign.get("values", [])
        bad = [v for v in values_override if v not in campaign_values]
        if bad:
            raise ValueError(
                f"--values contains values not present in campaign '{campaign_id}':\n"
                f"  invalid: {bad}\n"
                f"  valid:   {campaign_values}"
            )
        original_count = len(configs)
        configs = [c for c in configs if c["variable_value"] in values_override]
        logger.info(
            "--values override: using %d/%d configs (values=%s)",
            len(configs),
            original_count,
            values_override,
        )
        console.print(
            f"[yellow]--values override:[/yellow] {len(configs)} of "
            f"{original_count} configs  [dim](values={values_override})[/dim]"
        )

    # Build request file map
    req_cfg = baseline.get("requests", {})
    request_files: dict[str, Path] = {}
    for req_name, rel_path in req_cfg.items():
        full_path = _REPO_ROOT / rel_path
        if not full_path.is_file():
            raise FileNotFoundError(f"Request file not found: {full_path}")
        request_files[req_name] = full_path

    lab_config = baseline.get("lab", {})

    # -------------------------------------------------------------------------
    # Apply cycles / requests overrides (campaign YAML → CLI flags)
    # -------------------------------------------------------------------------
    # Layer 2: campaign YAML overrides baseline defaults
    if "cycles_per_config" in campaign:
        logger.info(
            "Campaign YAML overrides cycles_per_config: %d → %d",
            lab_config.get("cycles_per_config", 3),
            campaign["cycles_per_config"],
        )
        lab_config["cycles_per_config"] = campaign["cycles_per_config"]
    if "requests_per_cycle" in campaign:
        logger.info(
            "Campaign YAML overrides requests_per_cycle: %d → %d",
            lab_config.get("requests_per_cycle", 6),
            campaign["requests_per_cycle"],
        )
        lab_config["requests_per_cycle"] = campaign["requests_per_cycle"]

    # Layer 2.5: Mode-specific cycle defaults — applied after campaign YAML,
    # before CLI --cycles so the explicit override always wins.
    if mode_flag == "standard" and cycles_override is None:
        _before = lab_config.get("cycles_per_config", 5)
        lab_config["cycles_per_config"] = STANDARD_CYCLES_PER_CONFIG
        logger.info(
            "--mode standard: overriding cycles_per_config %d → %d (STANDARD_CYCLES_PER_CONFIG)",
            _before,
            STANDARD_CYCLES_PER_CONFIG,
        )
    elif mode_flag == "quick" and cycles_override is None:
        _before = lab_config.get("cycles_per_config", 5)
        lab_config["cycles_per_config"] = QUICK_CYCLES_PER_CONFIG
        logger.info(
            "--mode quick: overriding cycles_per_config %d -> %d (QUICK_CYCLES_PER_CONFIG)",
            _before,
            QUICK_CYCLES_PER_CONFIG,
        )

    # Layer 3: CLI flags override everything
    if cycles_override is not None:
        logger.info(
            "CLI --cycles overrides cycles_per_config: %d → %d",
            lab_config.get("cycles_per_config", 3),
            cycles_override,
        )
        lab_config["cycles_per_config"] = cycles_override
    if requests_per_cycle_override is not None:
        logger.info(
            "CLI --requests-per-cycle overrides requests_per_cycle: %d → %d",
            lab_config.get("requests_per_cycle", 6),
            requests_per_cycle_override,
        )
        lab_config["requests_per_cycle"] = requests_per_cycle_override

    # -------------------------------------------------------------------------
    # Resolve run mode and build execution plan
    # -------------------------------------------------------------------------
    # RunPlan is the single authoritative description of this execution:
    # what mode, which identity, which values, what schedule, which paths.
    # Validate / dry-run / execution / reporting all read from it.
    _run_mode = resolve_run_mode(values_override, mode_flag)
    _scope_authority = resolve_scope_authority(values_override, scope_authority)

    # Mode-specific filter overrides:
    # - Custom: relax min_valid_warm_count to 1 (intentionally sparse targeted run)
    # - Quick: relax min_valid_warm_count to 3.
    #          Why 3: Quick's only cycle uses requests [cold, warm×4, warm speed_medium].
    #          analyze.py counts warm speed_short only → 4 valid warm samples per config.
    #          min=3 allows exactly 1 request failure (4−3=1) before eliminating a config.
    #          The default of 10 would eliminate every Quick config (4 < 10).
    # - Standard and Full: use ELIMINATION_FILTERS defaults unchanged
    # Campaign-level elimination_overrides (from YAML) are merged at call time.
    _mode_filter_overrides: dict | None = None
    if _run_mode == "custom":
        _mode_filter_overrides = {"min_valid_warm_count": 1}
    elif _run_mode == "quick":
        _mode_filter_overrides = {"min_valid_warm_count": 3}

    run_plan = RunPlan(
        parent_campaign_id=campaign_id,
        effective_campaign_id=effective_campaign_id,
        run_mode=_run_mode,
        scope_authority=_scope_authority,
        variable=variable,
        all_campaign_values=campaign.get("values", []),
        selected_values=[c["variable_value"] for c in configs],
        selected_configs=configs,
        cycles_per_config=lab_config.get("cycles_per_config", 5),
        requests_per_cycle=lab_config.get("requests_per_cycle", 6),
        baseline_path=baseline_path,
        effective_lab_root=_effective_lab_root,
        db_path=_eff_db_path,
        state_file=_eff_state_file,
        results_dir=_eff_results_dir / effective_campaign_id,
        filter_overrides=_mode_filter_overrides,
        mode_flag=mode_flag,
        values_override=values_override,
        cycles_override=cycles_override,
        requests_per_cycle_override=requests_per_cycle_override,
    )
    logger.info(
        "Run plan: mode=%s  effective_id=%s  configs=%d  cycles=%d  reqs=%d",
        run_plan.run_mode,
        run_plan.effective_campaign_id,
        len(run_plan.selected_configs),
        run_plan.cycles_per_config,
        run_plan.requests_per_cycle,
    )

    if dry_run:
        # Log and print so the dry-run output survives in the campaign log file.
        # Any validation failures above (FileNotFoundError, purity violation) would
        # have already raised — reaching here means the campaign is structurally
        # valid. (U2 fix)
        cycles = lab_config.get("cycles_per_config", 3)
        reqs_per_cycle = lab_config.get("requests_per_cycle", 6)
        total_requests = len(configs) * cycles * reqs_per_cycle
        warm_per_cycle = reqs_per_cycle - 1
        warm_samples = cycles * warm_per_cycle

        # Annotate override sources
        cycles_src = ""
        if cycles_override is not None:
            cycles_src = " (CLI override)"
        elif run_plan.is_quick and cycles_override is None:
            cycles_src = " (Quick mode default — 1 cycle, fastest complete-pass)"
        elif run_plan.is_standard and cycles_override is None:
            cycles_src = " (Standard mode default — reduced repetition)"
        elif "cycles_per_config" in campaign:
            cycles_src = " (campaign YAML)"
        reqs_src = ""
        if requests_per_cycle_override is not None:
            reqs_src = " (CLI override)"
        elif "requests_per_cycle" in campaign:
            reqs_src = " (campaign YAML)"

        try:
            elimination_filter_summary = dict(ELIMINATION_FILTERS)
        except Exception as exc:
            msg = (
                "DRY RUN BLOCKED: current methodology could not be loaded. "
                "Dry-run validates current run intent and needs the active "
                f"Registry/Profile to display scoring filters. {exc}"
            )
            console.print(f"[bold red]{msg}[/bold red]")
            console.print(
                "  Fix configs/metrics.yaml or configs/profiles/default_throughput_v1.yaml, "
                "then run 'quantmap doctor'."
            )
            logger.error(msg)
            sys.exit(1)

        _mode_label = run_plan.mode_label
        _mode_desc = run_plan.mode_description
        summary_lines = [
            f"DRY RUN — {campaign_id}",
            "  Readiness scope:  structural validation only — telemetry/runtime readiness is not proven",
            "  Next readiness:   run 'quantmap doctor' or 'quantmap status' before measurement",
            f"  Mode:              {_mode_label} — {_mode_desc}",
            f"  Baseline:          {baseline_path}",
            f"  Lab root:          {_effective_lab_root}"
            + ("  [namespaced]" if _effective_lab_root != LAB_ROOT else "  [default]"),
        ]
        if effective_campaign_id != campaign_id:
            summary_lines.append(f"  Effective run ID:  {effective_campaign_id}")
            summary_lines.append(f"  Parent campaign:   {campaign_id}")
        _all_vals = run_plan.all_campaign_values
        _sel_vals = run_plan.selected_values
        _untested = run_plan.untested_values
        summary_lines += [
            f"  Variable:          {variable}",
            f"  Tested values:     {_sel_vals}  ({len(_sel_vals)} of {len(_all_vals)} total)",
        ]
        if _untested:
            summary_lines.append(f"  Skipped values:    {_untested}  (not in this run)")
        if run_plan.filter_overrides:
            summary_lines.append(
                f"  Filter overrides:  {run_plan.filter_overrides}  [{_mode_label} mode]"
            )
        summary_lines += [
            f"  Configs to test:   {len(configs)}",
            f"  Cycles per config: {cycles}{cycles_src}",
            f"  Requests per cycle:{reqs_per_cycle} (1 cold + {warm_per_cycle} warm){reqs_src}",
            f"  Warm samples/cfg:  {warm_samples}",
            f"  Total requests:    {total_requests}",
            f"  First value:      {configs[0].get('variable_value') if configs else 'N/A'}",
            f"  Request types:     {', '.join(sorted(request_files.keys()))}",
            f"  Elimination filters: {elimination_filter_summary}",
            "",
            "  Duration:  estimate unavailable until first request completes.",
            "  Timing will display after config 1 finishes.",
        ]
        if warm_samples < 20:
            if run_plan.is_custom:
                summary_lines.append(
                    f"  Note: {warm_samples} warm samples — Custom run, sparse data is intentional. "
                    f"Results are valid for comparison within the tested subset only."
                )
            elif run_plan.is_quick:
                summary_lines.append(
                    f"  Note: {warm_samples} warm samples — Quick run (1 cycle, complete coverage). "
                    f"Broad but shallow. Lowest-confidence full-coverage result. "
                    f"Use Standard or Full for deeper confirmation."
                )
            elif run_plan.is_standard:
                summary_lines.append(
                    f"  Note: {warm_samples} warm samples — Standard run (reduced repetition). "
                    f"Development-grade result. Run Full for higher-confidence results."
                )
            else:
                summary_lines.append(
                    f"  Note: {warm_samples} warm samples — detectable difference ~0.4 t/s "
                    f"at 95% confidence"
                )
        if campaign.get("oom_boundary_sweep", False):
            summary_lines.append(
                "  OOM boundary detection: enabled (early termination after 2 consecutive OOMs)"
            )
        for cfg in configs:
            summary_lines.append(
                f"  Config: {cfg['config_id']:<35}  args: {cfg['server_args']}"
            )

        for line in summary_lines:
            console.print(line)
            logger.info(line)
        return

    # -------------------------------------------------------------------------
    # Telemetry startup check (ABORT if ABORT-tier metrics unavailable)
    # -------------------------------------------------------------------------
    console.print("[bold]Running telemetry startup check...[/bold]")
    try:
        from src.telemetry_policy import enforce_current_run_readiness  # noqa: PLC0415

        enforce_current_run_readiness()
        console.print("[green]OK Telemetry startup check passed[/green]")
    except tele.TelemetryStartupError as exc:
        console.print(
            f"[bold red]CAMPAIGN ABORTED — Telemetry startup check failed:[/bold red]\n{exc}"
        )
        logger.critical("Campaign aborted: %s", exc)
        try:
            _finalize_pre_measurement_abort_review(
                campaign_id=campaign_id,
                effective_campaign_id=effective_campaign_id,
                lab_root=_effective_lab_root,
                run_start_time=_run_start_time,
                run_plan=run_plan,
                telemetry_aborted_before_db=True,
                failure_detail=str(exc),
            )
        except Exception as _rev_exc:
            logger.warning(
                "Pre-measurement abort review render failed (non-fatal): %s", _rev_exc
            )
        sys.exit(1)

    # -------------------------------------------------------------------------
    # Defender pre-flight (warning only — never aborts)
    # -------------------------------------------------------------------------
    # Import the resolved paths from server.py so we check the same binary and
    # model that will actually be used, respecting .env overrides.
    from src.server import SERVER_BIN as _sb_pre, MODEL_PATH as _mp_pre  # noqa: PLC0415

    _run_preflight_checks(_sb_pre, _mp_pre, _effective_lab_root)

    # -------------------------------------------------------------------------
    # Initialize filesystem and database
    # -------------------------------------------------------------------------
    for d in [_eff_results_dir, _eff_logs_dir, _eff_db_dir, _eff_state_dir]:
        d.mkdir(parents=True, exist_ok=True)

    model_cfg = (
        baseline.get("model", {}) if isinstance(baseline.get("model", {}), dict) else {}
    )
    model_identity = infer_model_identity(
        model_name=model_cfg.get("name"),
        model_path=model_cfg.get("path"),
    )
    campaign_measurements_dir = artifact_dir(
        _effective_lab_root,
        "measurements",
        model_identity,
        effective_campaign_id,
        create=True,
    )
    campaign_environment_dir = artifact_dir(
        _effective_lab_root,
        "environment",
        model_identity,
        effective_campaign_id,
        create=True,
    )

    # Phase 6: only the canonical merged stream is written for new campaigns.
    # raw.jsonl and telemetry.jsonl are no longer created.
    raw_telemetry_jsonl_path = campaign_measurements_dir / FILENAME_RAW_TELEMETRY
    telemetry_stream_started = False
    campaign_exit_state = "FAILED"
    campaign_exit_detail = "Campaign terminated before config execution started."

    init_db(_eff_db_path)

    # Phase 2: Scoped Runner Connection
    # Maintains a single, long-lived connection for the duration of the campaign orchestrator's
    # active measurement phase. Sub-functions (_run_config, _run_cycle) reuse this connection.
    _user_interrupted = False
    _fatal_exception: Exception | None = None
    measurement_hints: dict[str, Any] = {}
    conn = get_connection(_eff_db_path)
    try:
        # -------------------------------------------------------------------------
        # Register or resume campaign in DB (Phase 2 Scoped)
        # -------------------------------------------------------------------------
        now_iso = datetime.now(timezone.utc).isoformat()
        # Scoped connection used directly here
        existing = conn.execute(
            "SELECT status FROM campaigns WHERE id=?", (effective_campaign_id,)
        ).fetchone()

        if existing is None:
            # Calculate hashes for provenance
            baseline_sha = _hash_file(baseline_path)
            campaign_sha = _hash_file(CAMPAIGNS_DIR / f"{campaign_id}.yaml")
            try:
                conn.execute(
                    """INSERT INTO campaigns
                       (id, name, variable, campaign_type, run_mode, status, created_at, started_at,
                        baseline_sha256, campaign_sha256, rationale,
                        analysis_status, report_status, status_model_version)
                       VALUES (?, ?, ?, ?, ?, 'running', ?, ?, ?, ?, ?, 'pending', 'pending', 1)""",
                    (
                        effective_campaign_id,
                        campaign_id,  # human-readable name = parent campaign YAML id
                        variable,
                        campaign.get("type", "primary_sweep"),
                        run_plan.run_mode,
                        now_iso,
                        now_iso,
                        baseline_sha,
                        campaign_sha,
                        campaign.get("rationale", ""),
                    ),
                )
                conn.commit()
            except Exception as exc:
                raise RuntimeError(
                    f"FATAL: Failed to register campaign {effective_campaign_id} in DB: {exc}"
                ) from exc
            logger.info("Campaign %s registered in database", effective_campaign_id)
        elif existing["status"] == "complete" and not resume:
            # U7: clarify what --resume actually does (skips completed configs,
            # does NOT re-run them) so operators aren't confused about data integrity.
            console.print(
                f"[yellow]Campaign {effective_campaign_id} is already marked complete in the "
                f"database. Pass --resume to continue in re-entry mode — completed configs will "
                f"be skipped; only configs not yet marked complete will run.[/yellow]"
            )
            return

        # Write the run-separator sentinel only after confirming this invocation
        # will proceed. Early exits must not mutate the append-only evidence stream.
        _run_start_iso = datetime.now(timezone.utc).isoformat()
        _sentinel = {
            "_run_separator": True,
            "_stream": "separator",
            "campaign_id": effective_campaign_id,
            "run_started_at": _run_start_iso,
        }
        write_raw_jsonl(raw_telemetry_jsonl_path, _sentinel)
        telemetry_stream_started = True

        # Forensics: Mark the start of a resumed run in the logs.
        if resume and existing is not None:
            from src.db import write_jsonl_marker  # noqa: PLC0415

            write_jsonl_marker(
                raw_telemetry_jsonl_path,
                "RESUME_CAMPAIGN",
                {"campaign_id": effective_campaign_id},
            )
            logger.info("Resume marker recorded in JSONL log")

        # -------------------------------------------------------------------------
        # Campaign start snapshot
        # -------------------------------------------------------------------------
        # Use SERVER_BIN and MODEL_PATH from server.py — they are the llama.cpp
        # backend constants and the authoritative source for these paths.
        from src.server import SERVER_BIN as _server_bin, MODEL_PATH as _model_path  # noqa: PLC0415

        campaign_yaml_path = CAMPAIGNS_DIR / f"{campaign_id}.yaml"
        sampling_params = baseline.get("sampling", {})
        from src.code_identity import capture_quantmap_identity  # noqa: PLC0415

        snap = tele.collect_campaign_start_snapshot(
            campaign_id=effective_campaign_id,
            server_bin=_server_bin,
            model_path=_model_path,
            build_commit=baseline.get("runtime", {}).get("build_commit", "unknown"),
            request_files=request_files,
            campaign_yaml_path=campaign_yaml_path,
            baseline_yaml_path=baseline_path,
            sampling_params=sampling_params,
            cpu_affinity_policy=campaign.get("cpu_affinity_details", {}).get(
                "default", "all_cores"
            ),
            baseline=baseline,
            quantmap_identity=capture_quantmap_identity(),
            run_plan_snapshot=run_plan.to_snapshot_dict(),
            acpm_planning_metadata=acpm_planning_metadata,
        )

        # Add gpu_vram_total_mb for NGL sweep VRAM headroom reporting.
        # Provider-specific NVML access lives behind the Phase 3 helper.
        try:
            from src.telemetry_nvml import get_gpu_vram_total_mb  # noqa: PLC0415

            snap["gpu_vram_total_mb"] = get_gpu_vram_total_mb()
            if snap["gpu_vram_total_mb"] is not None:
                logger.info(
                    "gpu_vram_total_mb captured: %.0f MB", snap["gpu_vram_total_mb"]
                )
        except Exception as _exc:  # noqa: BLE001
            snap["gpu_vram_total_mb"] = None
            logger.warning("Could not capture gpu_vram_total_mb: %s", _exc)

        # campaign_start_snapshot (Phase 2 Scoped)
        _existing_snap = conn.execute(
            "SELECT id, campaign_yaml_content FROM campaign_start_snapshot WHERE campaign_id=?",
            (effective_campaign_id,),
        ).fetchone()
        if _existing_snap is None:
            cols = ", ".join(snap.keys())
            placeholders = ", ".join("?" for _ in snap)
            try:
                conn.execute(
                    f"INSERT INTO campaign_start_snapshot ({cols}) VALUES ({placeholders})",
                    list(snap.values()),
                )
                conn.commit()
            except Exception as exc:
                raise RuntimeError(
                    f"FATAL: Failed to write campaign start snapshot: {exc}"
                ) from exc
        else:
            logger.debug(
                "campaign_start_snapshot already exists for %s — preserving original",
                effective_campaign_id,
            )

        # Write a parallel human-readable YAML snapshot alongside the report.
        # The DB row is the authoritative record; this file is a convenience copy
        # that can be inspected or diffed without opening SQLite. (L1/U6 fix)
        canonical_campaign_yaml = (
            _existing_snap["campaign_yaml_content"]
            if _existing_snap is not None
            and _existing_snap["campaign_yaml_content"] is not None
            else snap.get("campaign_yaml_content") or ""
        )
        yaml_snapshot_path = campaign_environment_dir / "campaign_yaml_snapshot.yaml"
        try:
            yaml_snapshot_path.parent.mkdir(parents=True, exist_ok=True)
            yaml_snapshot_path.write_text(
                canonical_campaign_yaml,
                encoding="utf-8",
            )
            logger.info("Campaign YAML snapshot written: %s", yaml_snapshot_path)
        except Exception as exc:
            logger.warning("Could not write campaign YAML snapshot file: %s", exc)

        # Phase 3 WSL backend boundary: reject known cross-boundary backend
        # targets before any config/cycle/server launch. The run-start snapshot
        # above is already persisted, so the failure has durable context.
        try:
            from src.backend_execution_policy import assert_backend_execution_allowed  # noqa: PLC0415

            execution_environment = {}
            try:
                execution_environment = json.loads(
                    str(snap.get("execution_environment_json") or "{}")
                )
            except Exception:
                execution_environment = {}
            assert_backend_execution_allowed(
                _server_bin, execution_environment=execution_environment
            )
        except Exception as exc:
            from src.backend_execution_policy import BackendExecutionPolicyError  # noqa: PLC0415

            if not isinstance(exc, BackendExecutionPolicyError):
                raise

            reason = exc.assessment.reason_code or "backend_execution_policy_blocked"
            marker = {
                "campaign_id": effective_campaign_id,
                "reason_code": reason,
                "backend_path": exc.assessment.backend_path,
                "backend_target_kind": exc.assessment.backend_target_kind,
                "execution_support_tier": exc.assessment.execution_support_tier,
                "diagnostic": exc.assessment.diagnostic,
            }
            try:
                write_raw_jsonl(
                    raw_telemetry_jsonl_path,
                    {
                        "_backend_execution_policy_block": True,
                        "_stream": "marker",
                        **marker,
                    },
                )
            except Exception as marker_exc:
                logger.warning(
                    "Could not write backend execution policy marker: %s", marker_exc
                )

            now_fail = datetime.now(timezone.utc).isoformat()
            conn.execute(
                """
                UPDATE campaigns
                SET status='failed',
                    failed_at=?,
                    failure_reason=?,
                    analysis_status='skipped',
                    analysis_failure_reason=?,
                    report_status='skipped',
                    report_failure_reason=?,
                    status_model_version=1
                WHERE id=?
                """,
                (
                    now_fail,
                    f"{reason}: {exc.assessment.diagnostic}",
                    "backend execution policy blocked measurement startup",
                    "backend execution policy blocked measurement startup",
                    effective_campaign_id,
                ),
            )
            conn.commit()
            logger.critical("Campaign aborted by backend execution policy: %s", exc)
            console.print(
                "[bold red]CAMPAIGN ABORTED — Backend execution policy blocked measurement startup:[/bold red]\n"
                f"{exc}"
            )
            try:
                _finalize_pre_measurement_abort_review(
                    campaign_id=campaign_id,
                    effective_campaign_id=effective_campaign_id,
                    lab_root=_effective_lab_root,
                    run_start_time=_run_start_time,
                    run_plan=run_plan,
                    backend_policy_blocked=True,
                    db_path=_eff_db_path,
                    failure_detail=f"{reason}: {exc.assessment.diagnostic}",
                )
            except Exception as _rev_exc:
                logger.warning(
                    "Pre-measurement abort review render failed (non-fatal): %s", _rev_exc
                )
            sys.exit(1)

        # Log campaign structure so the log file alone is sufficient to reconstruct
        # what was tested. If the YAML is later modified, the log proves what ran.
        logger.info(
            "Campaign %s loaded: variable=%s, values=%s, cycles_per_config=%d, "
            "requests_per_cycle=%d, yaml_sha256=%s",
            effective_campaign_id,
            variable,
            [c.get("variable_value") for c in configs],
            lab_config.get("cycles_per_config", 5),
            lab_config.get("requests_per_cycle", 6),
            str(snap.get("campaign_yaml_sha256") or "unknown")[:12],
        )

        console.print(
            f"[bold]Campaign:[/bold] {effective_campaign_id}  "
            f"[dim]variable={variable}  configs={len(configs)}[/dim]"
        )
        logger.info(
            "Campaign %s: variable=%s, %d configs, %d cycles each",
            effective_campaign_id,
            variable,
            len(configs),
            lab_config.get("cycles_per_config", 5),
        )

        # -------------------------------------------------------------------------
        # Load crash recovery state
        # -------------------------------------------------------------------------
        progress_state = _read_progress(_eff_state_file) if resume else {}
        if (
            progress_state.get("campaign_id")
            and progress_state["campaign_id"] != effective_campaign_id
        ):
            logger.warning(
                "progress.json is for a different campaign (%s vs %s) — starting fresh",
                progress_state["campaign_id"],
                effective_campaign_id,
            )
            progress_state = {}

        progress_state["campaign_id"] = effective_campaign_id
        progress_state.setdefault("completed_configs", [])
        completed_config_ids = set(progress_state["completed_configs"])

        if completed_config_ids:
            remaining = [
                c["config_id"]
                for c in configs
                if c["config_id"] not in completed_config_ids
            ]
            console.print(
                f"[yellow]Resuming campaign {effective_campaign_id}: "
                f"{len(completed_config_ids)}/{len(configs)} configs already complete, "
                f"{len(remaining)} remaining[/yellow]"
            )
            # Log completed and remaining explicitly so the log alone can prove
            # which configs ran in a prior session vs this one. (L3 fix)
            logger.info(
                "Resuming campaign %s: completed=%s remaining=%s",
                effective_campaign_id,
                sorted(completed_config_ids),
                remaining,
            )
        else:
            logger.info(
                "Starting campaign %s fresh (no prior progress state found)",
                effective_campaign_id,
            )

        # -------------------------------------------------------------------------
        # Initialize telemetry collector
        # -------------------------------------------------------------------------
        collector = tele.TelemetryCollector(
            db_path=_eff_db_path,
            raw_telemetry_jsonl_path=raw_telemetry_jsonl_path,
        )

        # -------------------------------------------------------------------------
        # Run configs
        # -------------------------------------------------------------------------
        oom_boundary_sweep = campaign.get("oom_boundary_sweep", False)
        if oom_boundary_sweep:
            # Belt-and-suspenders sort check (--validate should have caught this).
            raw_values = campaign.get("values", [])
            if raw_values != sorted(raw_values):
                logger.warning(
                    "oom_boundary_sweep: values not sorted ascending in campaign YAML — "
                    "auto-sorting. Run --validate to catch this before next run."
                )
            consecutive_ooms = 0

        first_config = True
        campaign_exit_state = "COMPLETED"
        campaign_exit_detail = "Normal execution complete."
        try:
            for i, config in enumerate(configs):
                config_id = config["config_id"]

                if config_id in completed_config_ids:
                    console.print(f"[dim]Skipping {config_id} (already complete)[/dim]")
                    continue

                # U3: show overall campaign progress so the operator can track
                # time-to-completion at a glance.  Printed before cooldown so the
                # "Config X/Y" header anchors each section of the log.
                console.print(
                    f"\n[bold cyan]Config {i + 1}/{len(configs)}: {config_id}[/bold cyan]"
                )
                logger.info(
                    "Starting config %d/%d: %s (variable=%s, value=%s)",
                    i + 1,
                    len(configs),
                    config_id,
                    config.get("variable_name"),
                    config.get("variable_value"),
                )

                # Cooldown between configs (skip before very first)
                if not first_config:
                    _enforce_cooldown(lab_config, config_id, console)
                first_config = False

                result = _run_config(
                    conn=conn,
                    config=config,
                    campaign_id=effective_campaign_id,
                    lab_config=lab_config,
                    request_files=request_files,
                    raw_telemetry_jsonl_path=raw_telemetry_jsonl_path,
                    collector=collector,
                    progress_state=progress_state,
                    console=console,
                    oom_boundary_sweep=oom_boundary_sweep,
                    state_dir=_eff_state_dir,
                    state_file=_eff_state_file,
                    logs_dir=_eff_logs_dir,
                    environment_dir=campaign_environment_dir,
                    measurement_hints=measurement_hints,
                )

                if oom_boundary_sweep:
                    if result == "oom":
                        consecutive_ooms += 1
                        if consecutive_ooms == 1:
                            logger.warning(
                                "OOM on config %s (consecutive=%d) — "
                                "continuing to next config to confirm boundary",
                                config_id,
                                consecutive_ooms,
                            )
                            console.print(
                                f"  [yellow]OOM ({consecutive_ooms}/2) — "
                                f"continuing to confirm boundary[/yellow]"
                            )
                        elif consecutive_ooms >= 2:
                            logger.error(
                                "OOM confirmed on config %s (consecutive=%d) — "
                                "VRAM ceiling established; terminating sweep",
                                config_id,
                                consecutive_ooms,
                            )
                            console.print(
                                "\n[bold red]OOM boundary confirmed[/bold red] "
                                "(2 consecutive OOM failures). Terminating sweep.\n"
                                "All remaining configs will be marked skipped_oom."
                            )
                            # Mark all remaining configs skipped_oom in DB + progress
                            # BEFORE break, so crash recovery skips them on resume.
                            remaining_configs = configs[i + 1 :]
                            if remaining_configs:
                                detail = (
                                    "boundary confirmed by 2 consecutive OOM failures"
                                )
                                try:
                                    for rc in remaining_configs:
                                        conn.execute(
                                            """INSERT OR IGNORE INTO configs
                                               (id, campaign_id, variable_name, variable_value,
                                                config_values_json, status, failure_detail, started_at)
                                               VALUES (?, ?, ?, ?, ?, 'skipped_oom', ?, ?)""",
                                            (
                                                rc["config_id"],
                                                effective_campaign_id,
                                                rc["variable_name"],
                                                json.dumps(rc["variable_value"]),
                                                json.dumps(rc["full_config"]),
                                                detail,
                                                datetime.now(timezone.utc).isoformat(),
                                            ),
                                        )
                                    conn.commit()
                                except Exception as exc:
                                    raise RuntimeError(
                                        f"FATAL: Failed to mark OOM-skipped configs in DB: {exc}"
                                    ) from exc
                                skipped_ids = [
                                    rc["config_id"] for rc in remaining_configs
                                ]
                                completed = progress_state.get("completed_configs", [])
                                for sid in skipped_ids:
                                    if sid not in completed:
                                        completed.append(sid)
                                progress_state["completed_configs"] = completed
                                _write_progress(
                                    progress_state, _eff_state_dir, _eff_state_file
                                )
                                logger.info(
                                    "Marked %d configs as skipped_oom: %s",
                                    len(skipped_ids),
                                    skipped_ids,
                                )
                            break
                    else:
                        if oom_boundary_sweep and consecutive_ooms > 0:
                            logger.info(
                                "Config %s succeeded after %d OOM(s) — prior OOM was transient; "
                                "resetting consecutive_ooms counter",
                                config_id,
                                consecutive_ooms,
                            )
                        consecutive_ooms = 0

        except KeyboardInterrupt:
            campaign_exit_state = "INTERRUPTED"
            campaign_exit_detail = "Interrupted by user"
            logger.warning(
                "Campaign %s interrupted by user (KeyboardInterrupt)",
                effective_campaign_id,
            )
            console.print(
                "\n[yellow]Interrupted. Progress saved — resume with --resume[/yellow]"
            )
            _user_interrupted = True
        except Exception as exc:
            campaign_exit_state = "FAILED"
            campaign_exit_detail = str(exc)
            logger.critical(
                "Campaign %s fatal error: %s", effective_campaign_id, exc, exc_info=True
            )
            console.print(f"[bold red]Fatal error: {exc}[/bold red]")
            try:
                conn.execute(
                    "UPDATE campaigns SET status='failed', failed_at=?, failure_reason=? WHERE id=?",
                    (
                        datetime.now(timezone.utc).isoformat(),
                        str(exc),
                        effective_campaign_id,
                    ),
                )
                conn.commit()
            except Exception as db_exc:
                logger.error("Failed to update campaign failure status: %s", db_exc)
            _fatal_exception = exc

    finally:
        tele.shutdown()
        # Phase 2: Close scoped connection safely
        import contextlib

        with contextlib.suppress(Exception):
            conn.close()

        # Phase 6: Write terminal marker, hash the final complete stream, and lock the artifact
        if raw_telemetry_jsonl_path and telemetry_stream_started:
            try:
                from src.db import write_jsonl_marker  # noqa: PLC0415

                write_jsonl_marker(
                    raw_telemetry_jsonl_path,
                    f"RUN_{campaign_exit_state}",
                    {"details": campaign_exit_detail},
                )
            except Exception as m_exc:
                logger.warning("Could not append terminal marker: %s", m_exc)

            try:
                _register_raw_telemetry_artifact(
                    _eff_db_path,
                    effective_campaign_id,
                    raw_telemetry_jsonl_path,
                )
            except Exception as _art_exc:
                logger.warning(
                    "Could not register raw_telemetry_jsonl artifact: %s", _art_exc
                )
    if _fatal_exception:
        try:
            with get_connection(_eff_db_path) as _fatal_conn:
                _me_fatal = _fetch_campaign_evidence_summary(
                    _fatal_conn, effective_campaign_id
                )
            _outcome_inputs = _build_campaign_outcome_inputs(
                campaign_id=campaign_id,
                effective_campaign_id=effective_campaign_id,
                db_path=_eff_db_path,
                measurement_evidence=_me_fatal,
                measurement_hints=measurement_hints,
                fatal_exception_during_measurement=True,
                fatal_exception_message=str(_fatal_exception),
            )
            _campaign_outcome = evaluate_campaign_outcome(_outcome_inputs)
            _review_read_model = project_final_review(
                _campaign_outcome,
                metrics=FinalReviewMetricsSnapshot(
                    elapsed_seconds=time.monotonic() - _run_start_time,
                    run_mode=run_plan.run_mode if run_plan else None,
                ),
                runner_failure_cause=str(_fatal_exception),
                runner_failure_remediation=None,
            )
            _render_campaign_post_run_review_screen(
                effective_campaign_id=effective_campaign_id,
                read_model=_review_read_model,
                lab_root=_effective_lab_root,
                model_identity=model_identity,
                db_path=_eff_db_path,
                yolo_mode=yolo_mode,
                artifact_ok_map={},
            )
        except Exception as _render_exc:
            logger.exception("Fatal exception final-review rendering failed")

        # Finally re-raise the original exception
        raise _fatal_exception

    if _user_interrupted:
        try:
            with get_connection(_eff_db_path) as _intr_conn:
                _me_intr = _fetch_campaign_evidence_summary(
                    _intr_conn, effective_campaign_id
                )
            _finalize_interrupt_post_run_review(
                campaign_id=campaign_id,
                effective_campaign_id=effective_campaign_id,
                measurement_evidence=_me_intr,
                measurement_hints=measurement_hints,
                db_path=_eff_db_path,
                lab_root=_effective_lab_root,
                model_identity=model_identity,
                yolo_mode=yolo_mode,
                run_plan=run_plan,
                run_start_time=_run_start_time,
            )
        except Exception as exc:
            logger.exception(
                "Interrupted campaign closeout failed (best-effort final review)"
            )
            console.print(
                "[yellow]Interrupted — closeout or post-run review failed "
                f"({type(exc).__name__}); exiting with code 130.[/yellow]"
            )
            raise SystemExit(130) from exc
        raise SystemExit(130)

    # -------------------------------------------------------------------------
    # Campaign complete (Phase 2 - Need new connection for final status as measurement conn is closed)
    # -------------------------------------------------------------------------
    measurement_evidence: CampaignEvidenceSummary
    with get_connection(_eff_db_path) as conn_final:
        conn_final.execute(
            "UPDATE campaigns SET status='complete', completed_at=? WHERE id=?",
            (datetime.now(timezone.utc).isoformat(), effective_campaign_id),
        )
        conn_final.commit()
        measurement_evidence = _fetch_campaign_evidence_summary(
            conn_final, effective_campaign_id
        )

    _clear_progress(_eff_state_file)

    logger.info("Campaign %s complete.", effective_campaign_id)

    # Run analysis + scoring + report
    # Failure here does NOT mean data was lost — raw.jsonl and lab.sqlite are
    # intact and rescore.py can replay the pipeline at any time.
    # Process exit after final review follows CampaignOutcome.allows_success_style_review
    # (not raw report_ok alone); report_ok remains evidence for the evaluator only.
    failure_cause = None
    failure_remediation = None
    report_ok: bool | None = None
    v2_ok = False
    meta_ok = False
    analysis_ok = False
    primary_report_started = False
    _winner_config_id: str | None = None
    _winner_tg: float | None = None
    _configs_total: int | None = None
    _configs_valid: int | None = None
    _configs_eliminated: int | None = None
    scores: dict[str, Any] | None = None
    try:
        from src.score import score_campaign
        from src.report import generate_report

        # Build the effective filter_overrides for scoring:
        #   1. Start with mode-level overrides (from RunPlan — e.g. Custom relaxes
        #      min_valid_warm_count so sparse-but-intentional runs aren't rejected).
        #   2. Merge campaign YAML elimination_overrides on top (YAML wins on conflict
        #      so explicit campaign-level decisions always take precedence).
        yaml_filter_overrides = campaign.get("elimination_overrides") or {}
        effective_filter_overrides: dict | None = None
        if run_plan.filter_overrides or yaml_filter_overrides:
            effective_filter_overrides = {
                **(run_plan.filter_overrides or {}),
                **yaml_filter_overrides,
            }
            logger.info(
                "Effective filter overrides (mode=%s + campaign YAML): %s",
                run_plan.run_mode,
                effective_filter_overrides,
            )

        # effective_campaign_id is the DB key for this run.  For full runs it
        # equals campaign_id; for Custom runs it is the scoped identity
        # (e.g. "NGL_sweep__v30"), so analyze/score/report operate only on the
        # rows this run actually inserted — no cross-contamination from prior
        # broader runs.
        _analysis_started = datetime.now(timezone.utc).isoformat()
        with get_connection(_eff_db_path) as _status_conn:
            _status_conn.execute(
                """
                UPDATE campaigns
                SET analysis_status='running',
                    analysis_started_at=?,
                    analysis_failure_reason=NULL,
                    report_status='pending',
                    status_model_version=1
                WHERE id=?
                """,
                (_analysis_started, effective_campaign_id),
            )
            _status_conn.commit()

        scores = score_campaign(
            effective_campaign_id,
            _eff_db_path,
            baseline,
            campaign=campaign,
            filter_overrides=effective_filter_overrides,
            current_input=True,
            current_input_reason="initial_scoring",
        )
        stats = scores["stats"]
        analysis_ok = True

        _winner_config_id = scores.get("winner")
        _winner_tg = None
        if _winner_config_id is not None:
            _passing = scores.get("passing", {})
            _winner_stats = (
                _passing.get(_winner_config_id, {})
                if isinstance(_passing, dict)
                else {}
            )
            _winner_tg_raw = _winner_stats.get("warm_tg_median")
            if isinstance(_winner_tg_raw, (int, float)):
                _winner_tg = float(_winner_tg_raw)

        _configs_total = len(stats)
        _configs_valid = len(scores.get("passing", {}))
        _configs_eliminated = len(scores.get("eliminated", {}))
        with get_connection(_eff_db_path) as _status_conn:
            now_status = datetime.now(timezone.utc).isoformat()
            _status_conn.execute(
                """
                UPDATE campaigns
                SET analysis_status='complete',
                    analysis_completed_at=?,
                    report_status='running',
                    report_started_at=?,
                    report_failure_reason=NULL,
                    status_model_version=1
                WHERE id=?
                """,
                (now_status, now_status, effective_campaign_id),
            )
            _status_conn.commit()

        # ACPM Slice 2: persist effective filter policy after scoring.
        # Written before report/export so trust-bearing artifacts can use persisted truth.
        try:
            from src.effective_filter_policy import (  # noqa: PLC0415
                build_effective_filter_policy,
                build_override_layers,
            )

            _scoring_profile = scores.get("scoring_profile")
            _base_gates: dict = (
                dict(_scoring_profile.gate_overrides) if _scoring_profile else {}
            )
            _snap_id = scores.get("methodology_snapshot_id")
            _efp_base_source: dict = {
                "source": "methodology_snapshot" if _snap_id else "unknown",
                "snapshot_id": _snap_id,
                "profile_name": getattr(_scoring_profile, "name", None),
                "profile_version": getattr(_scoring_profile, "version", None),
                "methodology_version": None,
                "capture_quality": "complete",
                "capture_source": "score_campaign:initial_scoring",
            }
            _efp_layers = build_override_layers(
                run_plan.to_snapshot_dict(),
                campaign.get("elimination_overrides") or {},
            )
            _efp = build_effective_filter_policy(
                _base_gates,
                _efp_base_source,
                _efp_layers,
                score_effective_filters=scores.get("effective_filters"),
            )
            _efp_json = json.dumps(_efp, sort_keys=True)
            with get_connection(_eff_db_path) as _efp_conn:
                _efp_conn.execute(
                    "UPDATE campaign_start_snapshot"
                    " SET effective_filter_policy_json=?"
                    " WHERE campaign_id=?",
                    (_efp_json, effective_campaign_id),
                )
                _efp_conn.commit()
            if _efp.get("scoring_confirmation", {}).get("status") == "mismatch":
                logger.error(
                    "TRUST FAILURE: effective filter policy mismatch for %s — "
                    "runner-computed expected filters differ from scorer-applied filters. "
                    "expected=%s actual=%s",
                    effective_campaign_id,
                    _efp.get("effective_filters"),
                    scores.get("effective_filters"),
                )
        except Exception as _efp_exc:
            logger.warning(
                "Could not persist effective_filter_policy_json for %s (non-fatal): %s",
                effective_campaign_id,
                _efp_exc,
            )

        with console.status("Generating artifacts..."):
            primary_report_started = True
            generate_report(
                effective_campaign_id,
                _eff_db_path,
                baseline,
                scores,
                stats,
                campaign=campaign,
                lab_root=_effective_lab_root,
                run_plan=run_plan,
            )
        report_ok = True

        # Generate the evidence-first campaign report (new philosophy).
        # Failure here is non-fatal — the primary report above is the critical path.
        try:
            from src.report_campaign import generate_campaign_report  # noqa: PLC0415

            generate_campaign_report(
                effective_campaign_id,
                _eff_db_path,
                baseline,
                scores,
                stats,
                campaign=campaign,
                lab_root=_effective_lab_root,
            )
            v2_ok = True
        except Exception as _v2_exc:
            v2_ok = False
            logger.warning("run-reports.md generation failed (non-fatal): %s", _v2_exc)
            try:
                _v2_path = report_paths(
                    _effective_lab_root,
                    model_identity,
                    effective_campaign_id,
                    create=False,
                ).get(
                    ARTIFACT_RUN_REPORTS,
                    _effective_lab_root
                    / "results"
                    / effective_campaign_id
                    / FILENAME_RUN_REPORTS,
                )
                _register_run_reports_failure_artifact(
                    _eff_db_path,
                    effective_campaign_id,
                    _v2_path,
                    _v2_exc,
                )
            except Exception as _art_exc:
                logger.warning(
                    "Could not record run-reports.md failure artifact: %s", _art_exc
                )

        # Generate metadata.json (4th formal artifact).
        # Non-fatal — failures are logged and registered in DB as failed status.
        try:
            from src.export import generate_metadata_json  # noqa: PLC0415

            generate_metadata_json(
                effective_campaign_id,
                _eff_db_path,
                scores_result=scores,
                stats=stats,
                lab_root=_effective_lab_root,
            )
            meta_ok = True
        except Exception as _meta_exc:
            logger.warning("metadata.json generation failed (non-fatal): %s", _meta_exc)

        with get_connection(_eff_db_path) as _status_conn:
            from src.trust_identity import summarize_report_artifact_status  # noqa: PLC0415

            report_status = (
                summarize_report_artifact_status(effective_campaign_id, _eff_db_path)
                if v2_ok
                else "partial"
            )
            _status_conn.execute(
                """
                UPDATE campaigns
                SET report_status=?,
                    report_completed_at=?,
                    status_model_version=1
                WHERE id=?
                """,
                (
                    report_status,
                    datetime.now(timezone.utc).isoformat(),
                    effective_campaign_id,
                ),
            )
            _status_conn.commit()

    except KeyboardInterrupt as exc:
        logger.warning(
            "Campaign %s interrupted during post-measurement finalization",
            effective_campaign_id,
        )
        console.print(
            "\n[yellow]Interrupted during post-measurement finalization. "
            "Measurement data is saved; retry analysis/reporting with rescore.[/yellow]"
        )
        failure_cause = "Interrupted by user during post-measurement finalization."
        failure_remediation = (
            f"Run 'quantmap rescore {effective_campaign_id}' to retry analysis/reporting."
        )
        try:
            with get_connection(_eff_db_path) as _status_conn:
                now_status = datetime.now(timezone.utc).isoformat()
                if analysis_ok:
                    _status_conn.execute(
                        """
                        UPDATE campaigns
                        SET status='aborted',
                            failed_at=?,
                            failure_reason=?,
                            report_status=?,
                            report_failed_at=?,
                            report_failure_reason=?,
                            status_model_version=1
                        WHERE id=?
                        """,
                        (
                            now_status,
                            failure_cause,
                            "partial" if report_ok is True else "skipped",
                            now_status,
                            failure_cause,
                            effective_campaign_id,
                        ),
                    )
                else:
                    _status_conn.execute(
                        """
                        UPDATE campaigns
                        SET status='aborted',
                            failed_at=?,
                            failure_reason=?,
                            analysis_status='skipped',
                            analysis_failed_at=?,
                            analysis_failure_reason=?,
                            report_status='skipped',
                            report_failed_at=?,
                            report_failure_reason=?,
                            status_model_version=1
                        WHERE id=?
                        """,
                        (
                            now_status,
                            failure_cause,
                            now_status,
                            failure_cause,
                            now_status,
                            failure_cause,
                            effective_campaign_id,
                        ),
                    )
                _status_conn.commit()
        except Exception as _recovery_exc:
            logger.error(
                "Could not persist post-measurement interrupt status "
                "(non-fatal recovery write failed): %s",
                _recovery_exc,
                exc_info=True,
            )

        try:
            _evidence_for_outcome = dataclasses.replace(
                measurement_evidence,
                rankable_config_count=(_configs_valid if analysis_ok else None),
                winner_present=_winner_config_id is not None,
            )
            _outcome_inputs = _build_campaign_outcome_inputs(
                campaign_id=campaign_id,
                effective_campaign_id=effective_campaign_id,
                db_path=_eff_db_path,
                measurement_evidence=_evidence_for_outcome,
                measurement_hints=measurement_hints,
                post_measurement_interrupted=True,
                scoring_completed=analysis_ok,
                passing_count=_configs_valid if _configs_valid is not None else 0,
                eliminated_count=(
                    _configs_eliminated if _configs_eliminated is not None else 0
                ),
                unrankable_count=0,
                winner_config_id=_winner_config_id,
                report_ok=None,
                run_reports_ok=v2_ok,
                metadata_ok=meta_ok,
            )
            _campaign_outcome = evaluate_campaign_outcome(_outcome_inputs)
            _review_read_model = project_final_review(
                _campaign_outcome,
                metrics=FinalReviewMetricsSnapshot(
                    winner_config_id=_winner_config_id,
                    winner_tg=_winner_tg,
                    configs_total=_configs_total,
                    configs_valid=_configs_valid,
                    configs_eliminated=_configs_eliminated,
                    run_mode=run_plan.run_mode if run_plan else None,
                    elapsed_seconds=time.monotonic() - _run_start_time,
                ),
                runner_failure_cause=failure_cause,
                runner_failure_remediation=failure_remediation,
            )
            _render_campaign_post_run_review_screen(
                effective_campaign_id=effective_campaign_id,
                read_model=_review_read_model,
                lab_root=_effective_lab_root,
                model_identity=model_identity,
                db_path=_eff_db_path,
                yolo_mode=yolo_mode,
                artifact_ok_map={
                    ARTIFACT_CAMPAIGN_SUMMARY: report_ok,
                    ARTIFACT_RUN_REPORTS: v2_ok,
                    ARTIFACT_METADATA: meta_ok,
                },
            )
        except Exception as _render_exc:
            logger.exception(
                "Post-measurement interrupt final-review rendering failed"
            )
            raise SystemExit(130) from _render_exc
        raise SystemExit(130) from exc

    except Exception as exc:
        if report_ok is True:
            # Primary report was generated successfully; the exception came
            # from post-report finalization (DB status update, artifact
            # registration, etc.). Do not claim the report failed.
            logger.error(
                "Post-report finalization failed (primary report OK): %s",
                exc,
                exc_info=True,
            )
            failure_cause = "Post-report finalization failed; primary report was generated successfully."
            failure_remediation = "Review logs and lab artifacts; measurement data and the primary report remain valid."
        elif analysis_ok:
            report_ok = False if primary_report_started else None
            logger.error("Report/export generation failed: %s", exc, exc_info=True)
            failure_cause = "Report/export generation failed."
            failure_remediation = "Review logs and lab artifacts; measurement data may remain valid in the database."
        else:
            logger.error("Post-campaign analysis failed: %s", exc, exc_info=True)
            failure_cause = "Post-campaign analysis failed."
            failure_remediation = "Run 'quantmap rescore' to retry analysis."
        try:
            with get_connection(_eff_db_path) as _status_conn:
                now_status = datetime.now(timezone.utc).isoformat()
                if report_ok is True:
                    # Primary report succeeded; post-report finalization failed.
                    # Write partial so the evaluator sees honest status, not
                    # a false primary-report-failed signal.
                    _status_conn.execute(
                        """
                        UPDATE campaigns
                        SET report_status='partial',
                            report_failed_at=?,
                            report_failure_reason=?,
                            status_model_version=1
                        WHERE id=?
                        """,
                        (now_status, str(exc), effective_campaign_id),
                    )
                elif analysis_ok:
                    if report_ok is False:
                        _status_conn.execute(
                            """
                            UPDATE campaigns
                            SET report_status='failed',
                                report_failed_at=?,
                                report_failure_reason=?,
                                status_model_version=1
                            WHERE id=?
                            """,
                            (now_status, str(exc), effective_campaign_id),
                        )
                    else:
                        _status_conn.execute(
                            """
                            UPDATE campaigns
                            SET report_status='skipped',
                                report_failed_at=?,
                                report_failure_reason=?,
                                status_model_version=1
                            WHERE id=?
                            """,
                            (now_status, str(exc), effective_campaign_id),
                        )
                else:
                    _status_conn.execute(
                        """
                        UPDATE campaigns
                        SET analysis_status='failed',
                            analysis_failed_at=?,
                            analysis_failure_reason=?,
                            report_status='skipped',
                            status_model_version=1
                        WHERE id=?
                        """,
                        (now_status, str(exc), effective_campaign_id),
                    )
                _status_conn.commit()
        except Exception as _recovery_exc:
            # Recovery DB write is best-effort. If it also fails (disk full,
            # persistent DB lock, etc.), log and continue so the outcome/
            # review/rendering code runs with the correct failure_cause.
            logger.error(
                "Could not persist failure status after inner-try exception "
                "(non-fatal recovery write failed): %s",
                _recovery_exc,
                exc_info=True,
            )

    _unrankable_count = (
        len(scores["unrankable"])
        if scores and isinstance(scores.get("unrankable"), dict)
        else 0
    )
    # Status lanes live on CampaignOutcomeInputs; evidence carries measurement-derived
    # counters plus scoring-phase enrichments only (rankable count / winner flag).
    _evidence_for_outcome = dataclasses.replace(
        measurement_evidence,
        rankable_config_count=(_configs_valid if analysis_ok else None),
        winner_present=_winner_config_id is not None,
    )
    _outcome_inputs = _build_campaign_outcome_inputs(
        campaign_id=campaign_id,
        effective_campaign_id=effective_campaign_id,
        db_path=_eff_db_path,
        measurement_evidence=_evidence_for_outcome,
        measurement_hints=measurement_hints,
        scoring_completed=analysis_ok,
        passing_count=_configs_valid if _configs_valid is not None else 0,
        eliminated_count=_configs_eliminated if _configs_eliminated is not None else 0,
        unrankable_count=_unrankable_count,
        winner_config_id=_winner_config_id,
        report_ok=report_ok,
        run_reports_ok=v2_ok,
        metadata_ok=meta_ok,
    )
    _campaign_outcome = evaluate_campaign_outcome(_outcome_inputs)
    _review_read_model = project_final_review(
        _campaign_outcome,
        metrics=FinalReviewMetricsSnapshot(
            winner_config_id=_winner_config_id,
            winner_tg=_winner_tg,
            configs_total=_configs_total,
            configs_valid=_configs_valid,
            configs_eliminated=_configs_eliminated,
            run_mode=run_plan.run_mode if run_plan else None,
            elapsed_seconds=time.monotonic() - _run_start_time,
        ),
        runner_failure_cause=failure_cause,
        runner_failure_remediation=failure_remediation,
    )

    _render_campaign_post_run_review_screen(
        effective_campaign_id=effective_campaign_id,
        read_model=_review_read_model,
        lab_root=_effective_lab_root,
        model_identity=model_identity,
        db_path=_eff_db_path,
        yolo_mode=yolo_mode,
        artifact_ok_map={
            ARTIFACT_CAMPAIGN_SUMMARY: report_ok,
            ARTIFACT_RUN_REPORTS: v2_ok,
            ARTIFACT_METADATA: meta_ok,
        },
    )

    _final_exit = _exit_code_for_campaign_outcome(_campaign_outcome)
    if _final_exit != 0:
        sys.exit(_final_exit)


# ---------------------------------------------------------------------------
# Logging setup
# ---------------------------------------------------------------------------


def _setup_logging(
    campaign_id: str,
    logs_dir: Path | None = None,
    log_prefix: str = "runner",
    console_logging: bool = True,
) -> None:
    """Configure logging to both console and file.

    log_prefix controls the filename prefix:
      'runner'   — a live campaign run (default)
      'validate' — a --validate-only invocation

    This makes validate calls distinguishable from real runs by filename
    pattern alone without deleting or collapsing any log files.

    console_logging: when False, the console (StreamHandler) is omitted.
    Useful for test contexts that want file-only logging.
    """
    # Compatibility: existing callers pass <lab_root>/logs. Derive lab_root from
    # that shape and route to canonical artifacts/logs/... structure.
    if logs_dir is None:
        effective_lab_root = LAB_ROOT
    elif logs_dir.name.lower() == "logs":
        effective_lab_root = logs_dir.parent
    else:
        effective_lab_root = logs_dir

    model_identity = infer_model_identity()
    log_dir = artifact_dir(
        effective_lab_root,
        "logs",
        model_identity,
        campaign_id,
        create=True,
    )
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H-%M-%SZ")
    log_file = log_dir / f"{log_prefix}_{ts}.log"

    fmt = "%(asctime)s %(levelname)-8s %(name)s %(message)s"
    datefmt = "%Y-%m-%dT%H:%M:%SZ"

    # Root logger — captures everything from all modules
    root = logging.getLogger()
    root.setLevel(logging.DEBUG)

    # Idempotency: Remove existing handlers to avoid duplication in re-entry.
    # While targeted naming is preferred, clearing all root handlers is the
    # most robust way for this CLI tool to ensure a clean terminal/file state.
    for h in root.handlers[:]:
        root.removeHandler(h)

    # File handler — full DEBUG detail
    fh = logging.FileHandler(log_file, encoding="utf-8")
    fh.set_name("QuantMap_File")
    fh.setLevel(logging.DEBUG)
    fh.setFormatter(logging.Formatter(fmt, datefmt))
    root.addHandler(fh)

    if console_logging:
        # Console handler — INFO and above only
        ch = logging.StreamHandler()
        ch.set_name("QuantMap_Console")
        ch.setLevel(logging.INFO)
        ch.setFormatter(logging.Formatter(fmt, datefmt))
        root.addHandler(ch)

    logger.info("Log file: %s", log_file)


def _run_preflight_checks(
    server_bin: Path, model_path: Path, lab_root: Path, is_dry_run: bool = False
) -> None:
    """Run environment checks and print a compact summary if issues are found."""
    from src import doctor
    from src.diagnostics import Status

    results = []
    # 0. Backend execution boundary
    results.append(doctor.check_backend_execution_policy(server_bin))
    # 1. Defender
    results.extend(doctor.check_defender_exclusions(server_bin, model_path, lab_root))
    # 2. Windows Search
    results.append(doctor.check_windows_search())

    # Aggregate result status
    has_issues = any(r.status in (Status.WARN, Status.FAIL) for r in results)

    if not has_issues:
        console.print("[green]Pre-flight checks: OK[/green]")
        return

    # If issues exist, print them in a compact format
    _title = "Pre-flight Inspection" if is_dry_run else "Pre-flight Issues Found"
    console.print(f"\n[bold yellow]{_title}[/bold yellow]")
    for r in results:
        # Dry-run shows a bit more context if it's not a pass
        if r.status in (Status.WARN, Status.FAIL):
            console.print(r.to_rich_line())
            if r.why_it_matters:
                console.print(f"    [dim]Why it matters: {r.why_it_matters}[/dim]")
            if r.recommendation:
                console.print(f"    [blue]Recommendation: {r.recommendation}[/blue]")
        elif is_dry_run and r.status == Status.PASS:
            # Only show passes in dry-run/validate if specifically useful,
            # but user requested it stay sharp. Skipping passes for now.
            pass
    console.print()


def _parse_values_arg(raw: str) -> list[int | str]:
    """
    Parse the --values string into a typed list.

    Tries int conversion first; keeps original string on failure.
    Example: "30,80,999" → [30, 80, 999]
    """
    result: list[int | str] = []
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        try:
            result.append(int(part))
        except ValueError:
            result.append(part)
    return result


def _parse_args() -> argparse.Namespace:
    """Parse CLI arguments for the runner module entry point."""
    parser = argparse.ArgumentParser(
        description="QuantMap campaign runner",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  python -m src.runner --campaign C01_threads_batch
  python -m src.runner --campaign C01_threads_batch --resume
  python -m src.runner --campaign C01_threads_batch --dry-run
  python -m src.runner --campaign C01_threads_batch --validate
  python -m src.runner --campaign C01_threads_batch --baseline configs/minimax_baseline.yaml
  python -m src.runner --campaign NGL_sweep --mode standard     (Standard mode — all values, reduced repetition)
  python -m src.runner --campaign NGL_sweep --mode quick        (Quick mode — all values, 1 cycle, fastest complete-pass)
  python -m src.runner --campaign NGL_sweep --values 30         (Custom mode — single value)
  python -m src.runner --campaign NGL_sweep --values 30,80,999  (Custom mode — subset)
        """,
    )
    parser.add_argument(
        "--campaign",
        help="Campaign ID (matches configs/campaigns/{id}.yaml); required unless --list is used",
    )
    parser.add_argument(
        "--baseline",
        default=None,
        metavar="PATH",
        help=(
            "Path to a baseline YAML file (default: configs/baseline.yaml). "
            "Overrides the default for this run only — useful when benchmarking "
            "multiple models without touching the committed baseline."
        ),
    )
    parser.add_argument(
        "--list",
        action="store_true",
        help="Show all campaigns in the lab database (completed, running, pending) and exit",
    )
    parser.add_argument(
        "--validate",
        action="store_true",
        help="Check campaign YAML, request files, and baseline completeness without running",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Show what would be run without executing measurements",
    )
    parser.add_argument(
        "--resume",
        action="store_true",
        default=True,
        help="Resume from crash recovery state (default: True)",
    )
    parser.add_argument(
        "--no-resume",
        action="store_false",
        dest="resume",
        help="Start fresh, ignoring crash recovery state",
    )
    parser.add_argument(
        "--cycles",
        type=int,
        default=None,
        metavar="N",
        help="Override cycles_per_config (baseline.yaml and campaign YAML) for this run",
    )
    parser.add_argument(
        "--requests-per-cycle",
        type=int,
        default=None,
        metavar="N",
        help="Override requests_per_cycle (baseline.yaml and campaign YAML) for this run",
    )
    parser.add_argument(
        "--mode",
        default=None,
        choices=["full", "standard", "quick"],
        metavar="MODE",
        help=(
            "Run mode: 'full' (default), 'standard', or 'quick'. "
            "full: complete campaign, all values, full schedule — highest-confidence, recommendation-grade. "
            "standard: complete campaign, all values, reduced repetition (3 cycles) — development-grade. "
            "quick: complete campaign, all values, 1 cycle — fastest complete-pass, broad but shallow. "
            "Each non-full mode gets its own DB identity (e.g. NGL_sweep__quick, NGL_sweep__standard) "
            "and report, isolated from any Full run of the same campaign. "
            "Cannot be combined with --values."
        ),
    )
    parser.add_argument(
        "--values",
        default=None,
        metavar="VALUE_LIST",
        help=(
            "Comma-separated list of campaign variable values to test (e.g. 30 or 30,80,999). "
            "Triggers Custom mode: an isolated run scoped to exactly these values. "
            "The run gets its own DB identity (e.g. NGL_sweep__v30), results directory, "
            "and report — fully isolated from any Full run of the same campaign. "
            "Values must exist in the campaign's values list. "
            "Cannot be combined with --mode. "
            "If omitted and --mode is not set, all campaign values are used (Full mode)."
        ),
    )
    return parser.parse_args()


if __name__ == "__main__":
    args = _parse_args()

    # Resolve --baseline to an absolute Path, defaulting to the repo's
    # configs/baseline.yaml.  Validated here so the error is reported before
    # any logging is set up (cleaner UX than a FileNotFoundError from deep inside).
    if args.baseline is not None:
        _active_baseline = Path(args.baseline)
        if not _active_baseline.is_absolute():
            _active_baseline = (_REPO_ROOT / _active_baseline).resolve()
        if not _active_baseline.is_file():
            console.print(
                f"[bold red]error:[/bold red] --baseline path not found: {_active_baseline}"
            )
            sys.exit(2)
        console.print(f"[dim]Active baseline: {_active_baseline}[/dim]")
    else:
        _active_baseline = BASELINE_YAML

    # Parse --values override (if supplied)
    _values_override: list | None = None
    if args.values is not None:
        _values_override = _parse_values_arg(args.values)
        if not _values_override:
            console.print(
                "[bold red]error:[/bold red] --values is empty — provide at least one value"
            )
            sys.exit(2)

    # Resolve mode flag — None means Full (default); "full" is explicitly the default
    # and normalized to None so existing callers are unaffected.
    _mode_flag: str | None = args.mode if args.mode not in (None, "full") else None

    # --mode and --values are mutually exclusive regardless of the mode value.
    # "full" is the default, so --mode full --values 30 is ambiguous: the user said
    # "full mode" but --values would trigger Custom isolation. Reject explicitly.
    if args.mode is not None and _values_override is not None:
        console.print(
            "[bold red]error:[/bold red] --mode and --values cannot be combined. "
            "--mode selects a run mode for the full campaign value list; "
            "--values triggers Custom mode for a specific value subset. "
            "Omit --mode to let --values alone trigger Custom mode."
        )
        sys.exit(2)

    if args.list:
        list_campaigns()
        sys.exit(0)
    if not args.campaign:
        console.print(
            f"[bold red]{ui.SYM_FAIL} error:[/bold red] --campaign is required (or use --list to see campaigns)"
        )
        sys.exit(2)
    if args.validate:
        ok = validate_campaign(
            args.campaign,
            values_override=_values_override,
            baseline_path=_active_baseline,
            mode_flag=_mode_flag,
        )
        sys.exit(0 if ok else 1)
    run_campaign(
        campaign_id=args.campaign,
        dry_run=args.dry_run,
        resume=args.resume,
        cycles_override=args.cycles,
        requests_per_cycle_override=args.requests_per_cycle,
        values_override=_values_override,
        baseline_path=_active_baseline,
        mode_flag=_mode_flag,
    )
