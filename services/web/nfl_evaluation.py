"""Hosted NFL 2026 shadow evaluation and per-week coverage visibility (read-only)."""
from __future__ import annotations

import os
from typing import Any

from selflearn_core.scoring.metrics import wilson_ci


def _metrics_from_agg(*, n_scorable: int, hits: int, sum_brier: float,
                      sum_log_loss: float, n_correct: int) -> dict[str, Any]:
    if n_scorable <= 0:
        return {
            "n_scorable": 0,
            "hits": 0,
            "hit_rate": None,
            "wilson_95_ci": None,
            "brier_score": None,
            "log_loss": None,
            "accuracy": None,
            "baseline_brier": None,
            "brier_skill_score": None,
        }
    hit_rate = hits / n_scorable
    brier = sum_brier / n_scorable
    ll = sum_log_loss / n_scorable
    accuracy = n_correct / n_scorable
    ci_low, ci_high = wilson_ci(hits, n_scorable)
    baseline_brier = hit_rate * (1.0 - hit_rate)
    bss = (1.0 - brier / baseline_brier) if baseline_brier > 0.0 else None
    return {
        "n_scorable": n_scorable,
        "hits": hits,
        "hit_rate": round(hit_rate, 6),
        "wilson_95_ci": [round(ci_low, 6), round(ci_high, 6)],
        "brier_score": round(brier, 6),
        "log_loss": round(ll, 6),
        "accuracy": round(accuracy, 6),
        "baseline_brier": round(baseline_brier, 6),
        "brier_skill_score": round(bss, 6) if bss is not None else None,
    }


def build_nfl_evaluation(raw_summary: dict[str, Any], *, env=None) -> dict[str, Any]:
    env = os.environ if env is None else env
    mode = (env.get("SELFLEARN_CORRECTIONS_MODE") or "off").strip().lower()
    overall = raw_summary.get("overall") or {}
    bins_raw = raw_summary.get("calibration_bins") or []
    weeks_raw = raw_summary.get("by_week") or []
    apps = raw_summary.get("applications") or {}
    timestamps = raw_summary.get("timestamps") or {}

    n_scorable = int(overall.get("n_scorable") or 0)
    overall_metrics = _metrics_from_agg(
        n_scorable=n_scorable,
        hits=int(overall.get("hits") or 0),
        sum_brier=float(overall.get("sum_brier") or 0.0),
        sum_log_loss=float(overall.get("sum_log_loss") or 0.0),
        n_correct=int(overall.get("n_correct") or 0),
    )

    calibration_bins = []
    ece = 0.0
    for item in bins_raw:
        cnt = int(item.get("count") or 0)
        if cnt <= 0:
            continue
        idx = int(item.get("bin_idx") or 0)
        avg_p = float(item.get("sum_prob") or 0.0) / cnt
        avg_y = float(item.get("sum_hit") or 0.0) / cnt
        gap = abs(avg_p - avg_y)
        if n_scorable > 0:
            ece += (cnt / n_scorable) * gap
        calibration_bins.append({
            "bin_low": round(idx * 0.1, 1),
            "bin_high": round((idx + 1) * 0.1, 1),
            "count": cnt,
            "avg_predicted": round(avg_p, 4),
            "avg_observed": round(avg_y, 4),
            "gap": round(gap, 4),
        })

    week_map: dict[int, dict[str, Any]] = {}
    for w in weeks_raw:
        wk = int(w["nfl_week"])
        wk_scorable = int(w.get("n_scorable") or 0)
        wk_metrics = _metrics_from_agg(
            n_scorable=wk_scorable,
            hits=int(w.get("hits") or 0),
            sum_brier=float(w.get("sum_brier") or 0.0),
            sum_log_loss=float(w.get("sum_log_loss") or 0.0),
            n_correct=int(w.get("n_correct") or 0),
        )
        final_graded = int(w.get("final_graded") or 0)
        week_map[wk] = {
            "nfl_week": wk,
            "status": "graded" if final_graded > 0 else "awaiting_outcomes",
            "receipts_stored": int(w.get("receipts_stored") or 0),
            "games_with_receipts": int(w.get("games_with_receipts") or 0),
            "final_graded": final_graded,
            "void_graded": int(w.get("void_graded") or 0),
            "min_kickoff_utc": w.get("min_kickoff_utc"),
            "max_kickoff_utc": w.get("max_kickoff_utc"),
            **wk_metrics,
        }

    observed_weeks = sorted(week_map)
    missing_weeks: list[int] = []
    by_week: list[dict[str, Any]] = []
    if observed_weeks:
        for wk in range(observed_weeks[0], observed_weeks[-1] + 1):
            if wk in week_map:
                by_week.append(week_map[wk])
            else:
                missing_weeks.append(wk)
                by_week.append({
                    "nfl_week": wk,
                    "status": "missing_capture",
                    "receipts_stored": 0,
                    "games_with_receipts": 0,
                    "final_graded": 0,
                    "void_graded": 0,
                    "min_kickoff_utc": None,
                    "max_kickoff_utc": None,
                    **_metrics_from_agg(n_scorable=0, hits=0, sum_brier=0.0, sum_log_loss=0.0, n_correct=0),
                })

    return {
        "version": 1,
        "read_only": True,
        "mode": "shadow_only",
        "corrections_mode": mode,
        "notice": (
            "Shadow evaluation only; served NFL predictions are unchanged while corrections_mode is off."
            if mode == "off"
            else f"Corrections mode is {mode}; this endpoint remains read-only evaluation."
        ),
        "coverage": {
            "total_receipts": int(overall.get("total_receipts") or 0),
            "total_games_with_receipts": int(overall.get("total_games_with_receipts") or 0),
            "weeks_with_receipts": observed_weeks,
            "missing_weeks": missing_weeks,
            "by_week": by_week,
            "applications": {
                "total_applications": int(apps.get("total_applications") or 0),
                "distinct_games": int(apps.get("distinct_games") or 0),
                "complete_success_apps": int(apps.get("complete_success_apps") or 0),
                "games_complete_success": int(apps.get("games_complete_success") or 0),
                "no_supported_membership_apps": int(apps.get("no_supported_membership_apps") or 0),
                "games_no_supported_membership": int(apps.get("games_no_supported_membership") or 0),
                "pending_apps": int(apps.get("pending_apps") or 0),
            },
        },
        "shadow_metrics": {
            "n_final": int(overall.get("n_final") or 0),
            "n_void": int(overall.get("n_void") or 0),
            "ece": round(ece, 6) if n_scorable > 0 else None,
            "calibration_bins": calibration_bins,
            **overall_metrics,
        },
        "timestamps": {
            "latest_receipt_utc": timestamps.get("latest_receipt_utc"),
            "latest_revision_utc": timestamps.get("latest_revision_utc"),
            "latest_application_utc": timestamps.get("latest_application_utc"),
            "latest_application_result_utc": timestamps.get("latest_application_result_utc"),
        },
    }
