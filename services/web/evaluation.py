"""General-purpose prediction evaluation and probability calibration over stored records."""
from __future__ import annotations

import math
from typing import Any

from selflearn_core.scoring.calibration import fit_calibrator
from selflearn_core.scoring.metrics import _is_hit, wilson_ci
from selflearn_core.types import Outcome, Prediction, ResolvedPrediction

READY_MIN_SAMPLES = 20
PRELIMINARY_MIN_SAMPLES = 5
CALIBRATION_MIN_SAMPLES = 15
ALLOWED_METHODS = frozenset(("auto", "isotonic", "platt"))
_EPS = 1e-6


def extract_domain(record: dict[str, Any]) -> str:
    meta = record.get("meta")
    if isinstance(meta, dict):
        dom = meta.get("domain")
        if isinstance(dom, str) and dom.strip():
            return dom.strip().lower()
    task = record.get("task")
    if isinstance(task, str) and task.strip():
        return task.strip().split(".", 1)[0].lower()
    return "unknown"


def extract_probability(record: dict[str, Any]) -> float | None:
    conf = record.get("confidence")
    if isinstance(conf, (int, float)) and not isinstance(conf, bool) and math.isfinite(conf):
        if 0.0 <= float(conf) <= 1.0:
            return float(conf)
    pred = record.get("prediction")
    if isinstance(pred, dict):
        for key in ("probability", "prob", "p"):
            val = pred.get(key)
            if isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(val):
                if 0.0 <= float(val) <= 1.0:
                    return float(val)
    return None


def _single_outcome(record: dict[str, Any]) -> dict[str, Any] | None:
    raw = record.get("outcomes")
    if isinstance(raw, list):
        return raw[0] if raw and isinstance(raw[0], dict) else None
    if isinstance(raw, dict):
        return raw
    return None


def extract_hit(outcome: dict[str, Any]) -> bool | None:
    realized = outcome.get("realized")
    if not isinstance(realized, dict):
        return None
    if "hit" in realized and isinstance(realized["hit"], bool):
        return realized["hit"]
    if "outcome" in realized:
        val = realized["outcome"]
        if isinstance(val, bool):
            return val
        if isinstance(val, int) and val in (0, 1):
            return bool(val)
    if "signed_return" in realized:
        val = realized["signed_return"]
        if isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(val):
            return float(val) > 0.0
    return None


def _to_resolved_prediction(record: dict[str, Any], prob: float, hit: bool) -> ResolvedPrediction:
    outcome = _single_outcome(record) or {}
    pred = Prediction(
        id=str(record.get("id", "")),
        ts=int(record.get("ts", 0)),
        model_version=str(record.get("model_version", "unknown")),
        task=str(record.get("task", "general")),
        features=record.get("features") if isinstance(record.get("features"), dict) else {},
        prediction=record.get("prediction") if isinstance(record.get("prediction"), dict) else {},
        confidence=prob,
        horizon_s=int(record.get("horizon_s", 1)),
        cohort=record.get("cohort"),
        meta=record.get("meta") if isinstance(record.get("meta"), dict) else {},
    )
    realized = dict(outcome.get("realized") or {})
    realized.setdefault("hit", hit)
    out = Outcome(
        prediction_id=pred.id,
        resolved_ts=int(outcome.get("resolved_ts", pred.ts + pred.horizon_s)),
        realized=realized,
        meta=outcome.get("meta") if isinstance(outcome.get("meta"), dict) else {},
    )
    resolved = ResolvedPrediction(prediction=pred, outcome=out)
    # Sanity check alignment with core _is_hit helper
    assert _is_hit(resolved) is hit
    return resolved


def _brier(pairs: list[tuple[float, float]]) -> float:
    return sum((p - y) ** 2 for p, y in pairs) / len(pairs)


def _log_loss(pairs: list[tuple[float, float]]) -> float:
    total = 0.0
    for p, y in pairs:
        pc = min(max(p, _EPS), 1.0 - _EPS)
        total += -(y * math.log(pc) + (1.0 - y) * math.log(1.0 - pc))
    return total / len(pairs)


def compute_binary_metrics(records: list[dict[str, Any]]) -> dict[str, Any]:
    n_total = len(records)
    n_resolved = 0
    pairs: list[tuple[float, float]] = []

    for rec in records:
        outcome = _single_outcome(rec)
        if outcome is None:
            continue
        n_resolved += 1
        prob = extract_probability(rec)
        hit = extract_hit(outcome)
        if prob is not None and hit is not None:
            pairs.append((prob, 1.0 if hit else 0.0))

    n_unresolved = n_total - n_resolved
    n_scorable = len(pairs)
    hits = int(sum(y for _, y in pairs))
    misses = n_scorable - hits
    both_classes = hits > 0 and misses > 0

    if n_scorable == 0:
        return {
            "n_total": n_total,
            "n_resolved": n_resolved,
            "n_unresolved": n_unresolved,
            "n_scorable": 0,
            "hits": 0,
            "hit_rate": None,
            "wilson_95_ci": None,
            "brier_score": None,
            "log_loss": None,
            "accuracy": None,
            "ece": None,
            "baseline_brier": None,
            "brier_skill_score": None,
            "calibration_bins": [],
            "readiness": "insufficient_data",
            "readiness_reason": "No resolved binary predictions with probabilities yet.",
        }

    brier = _brier(pairs)
    ll = _log_loss(pairs)
    correct = sum(1 for p, y in pairs if (p >= 0.5) == (y >= 0.5))
    accuracy = correct / n_scorable
    hit_rate = hits / n_scorable
    ci_low, ci_high = wilson_ci(hits, n_scorable)
    baseline_brier = hit_rate * (1.0 - hit_rate)
    bss = (1.0 - brier / baseline_brier) if baseline_brier > 0.0 else None

    bins_raw: dict[int, list[tuple[float, float]]] = {}
    for p, y in pairs:
        idx = min(9, max(0, int(math.floor(p * 10.0))))
        bins_raw.setdefault(idx, []).append((p, y))

    calibration_bins = []
    ece = 0.0
    for idx in sorted(bins_raw):
        bucket = bins_raw[idx]
        cnt = len(bucket)
        avg_p = sum(p for p, _ in bucket) / cnt
        avg_y = sum(y for _, y in bucket) / cnt
        gap = abs(avg_p - avg_y)
        ece += (cnt / n_scorable) * gap
        calibration_bins.append({
            "bin_low": round(idx * 0.1, 1),
            "bin_high": round((idx + 1) * 0.1, 1),
            "count": cnt,
            "avg_predicted": round(avg_p, 4),
            "avg_observed": round(avg_y, 4),
            "gap": round(gap, 4),
        })

    if n_scorable >= READY_MIN_SAMPLES and both_classes:
        readiness = "ready"
        readiness_reason = f"{n_scorable} resolved predictions with both outcomes represented."
    elif n_scorable >= PRELIMINARY_MIN_SAMPLES and both_classes:
        readiness = "preliminary"
        readiness_reason = f"{n_scorable} resolved predictions; collect at least {READY_MIN_SAMPLES} for stable evaluation."
    elif not both_classes:
        readiness = "insufficient_data"
        readiness_reason = f"Only one outcome class observed across {n_scorable} resolved predictions."
    else:
        readiness = "insufficient_data"
        readiness_reason = f"Only {n_scorable} resolved predictions; need at least {PRELIMINARY_MIN_SAMPLES} for preliminary metrics."

    return {
        "n_total": n_total,
        "n_resolved": n_resolved,
        "n_unresolved": n_unresolved,
        "n_scorable": n_scorable,
        "hits": hits,
        "hit_rate": round(hit_rate, 6),
        "wilson_95_ci": [round(ci_low, 6), round(ci_high, 6)],
        "brier_score": round(brier, 6),
        "log_loss": round(ll, 6),
        "accuracy": round(accuracy, 6),
        "ece": round(ece, 6),
        "baseline_brier": round(baseline_brier, 6),
        "brier_skill_score": round(bss, 6) if bss is not None else None,
        "calibration_bins": calibration_bins,
        "readiness": readiness,
        "readiness_reason": readiness_reason,
    }


def _filter_records(records: list[dict[str, Any]], *, domain: str | None = None,
                    task: str | None = None) -> list[dict[str, Any]]:
    dom_norm = domain.strip().lower() if isinstance(domain, str) and domain.strip() else None
    task_norm = task.strip() if isinstance(task, str) and task.strip() else None
    filtered = []
    for rec in records:
        if task_norm and rec.get("task") != task_norm:
            continue
        if dom_norm and extract_domain(rec) != dom_norm:
            continue
        filtered.append(rec)
    return filtered


def evaluate_store(store, *, domain: str | None = None, task: str | None = None,
                   limit: int = 1000) -> dict[str, Any]:
    task_query = task.strip() if isinstance(task, str) and task.strip() else None
    raw_records = store.list_with_outcomes(task=task_query, limit=limit)
    records = _filter_records(raw_records, domain=domain, task=task_query)

    by_domain_groups: dict[str, list[dict[str, Any]]] = {}
    by_task_groups: dict[str, list[dict[str, Any]]] = {}
    for rec in records:
        by_domain_groups.setdefault(extract_domain(rec), []).append(rec)
        t_name = str(rec.get("task") or "unknown")
        by_task_groups.setdefault(t_name, []).append(rec)

    return {
        "filter": {
            "domain": domain.strip().lower() if isinstance(domain, str) and domain.strip() else None,
            "task": task_query,
            "limit": limit,
        },
        "overall": compute_binary_metrics(records),
        "by_domain": {k: compute_binary_metrics(v) for k, v in sorted(by_domain_groups.items())},
        "by_task": {k: compute_binary_metrics(v) for k, v in sorted(by_task_groups.items())},
        "provenance": "unverified_import",
    }


def _cv_brier(resolved: list[ResolvedPrediction], method: str, folds: int = 5) -> float | None:
    if len(resolved) < folds * 2:
        return None
    preds: list[tuple[float, float]] = []
    for fold in range(folds):
        train = [r for i, r in enumerate(resolved) if i % folds != fold]
        test = [r for i, r in enumerate(resolved) if i % folds == fold]
        if not train or not test:
            continue
        try:
            cal = fit_calibrator(train, method=method)
        except ValueError:
            return None
        for item in test:
            y = 1.0 if _is_hit(item) else 0.0
            preds.append((cal.apply(float(item.prediction.confidence)), y))
    return _brier(preds) if preds else None


def calibrate_from_store(store, *, probability: float, domain: str | None = None,
                         task: str | None = None, method: str = "auto",
                         limit: int = 5000) -> dict[str, Any]:
    if isinstance(probability, bool) or not isinstance(probability, (int, float)) or not math.isfinite(probability):
        raise ValueError("probability must be a finite number between 0 and 1")
    raw_prob = float(probability)
    if not 0.0 <= raw_prob <= 1.0:
        raise ValueError("probability must be between 0 and 1")
    if not isinstance(method, str) or method not in ALLOWED_METHODS:
        raise ValueError("method must be one of: auto, isotonic, platt")

    task_query = task.strip() if isinstance(task, str) and task.strip() else None
    raw_records = store.list_with_outcomes(task=task_query, limit=limit)
    records = _filter_records(raw_records, domain=domain, task=task_query)

    resolved_items: list[ResolvedPrediction] = []
    raw_pairs: list[tuple[float, float]] = []
    for rec in records:
        outcome = _single_outcome(rec)
        if outcome is None:
            continue
        prob = extract_probability(rec)
        hit = extract_hit(outcome)
        if prob is not None and hit is not None:
            resolved_items.append(_to_resolved_prediction(rec, prob, hit))
            raw_pairs.append((prob, 1.0 if hit else 0.0))

    n = len(resolved_items)
    brier_before = round(_brier(raw_pairs), 6) if n > 0 else None
    hits = int(sum(y for _, y in raw_pairs))
    misses = n - hits

    if n < CALIBRATION_MIN_SAMPLES:
        return {
            "raw_probability": round(raw_prob, 6),
            "calibrated_probability": round(raw_prob, 6),
            "method_requested": method,
            "method_used": "none",
            "sample_size": n,
            "applied": False,
            "reason": f"Insufficient resolved samples ({n} < {CALIBRATION_MIN_SAMPLES}); returning raw probability unchanged.",
            "brier_before": brier_before,
            "brier_after": brier_before,
        }

    if hits == 0 or misses == 0:
        return {
            "raw_probability": round(raw_prob, 6),
            "calibrated_probability": round(raw_prob, 6),
            "method_requested": method,
            "method_used": "none",
            "sample_size": n,
            "applied": False,
            "reason": "Both positive and negative resolved outcomes are required to fit calibration.",
            "brier_before": brier_before,
            "brier_after": brier_before,
        }

    chosen_method = method
    selection_note = f"Fit {method} calibrator on {n} resolved predictions."
    if method == "auto":
        platt_cv = _cv_brier(resolved_items, "platt")
        iso_cv = _cv_brier(resolved_items, "isotonic")
        if platt_cv is not None and iso_cv is not None:
            if iso_cv < platt_cv:
                chosen_method = "isotonic"
                selection_note = f"Auto-selected isotonic via 5-fold CV Brier ({iso_cv:.4f} vs platt {platt_cv:.4f}) on {n} samples."
            else:
                chosen_method = "platt"
                selection_note = f"Auto-selected platt via 5-fold CV Brier ({platt_cv:.4f} vs isotonic {iso_cv:.4f}) on {n} samples."
        else:
            chosen_method = "platt"
            selection_note = f"Auto-selected platt (smooth default for n={n} samples)."

    calibrator = fit_calibrator(resolved_items, method=chosen_method)
    calibrated_prob = min(max(float(calibrator.apply(raw_prob)), 0.0), 1.0)
    cal_pairs = [(calibrator.apply(p), y) for p, y in raw_pairs]
    brier_after = round(_brier(cal_pairs), 6)

    return {
        "raw_probability": round(raw_prob, 6),
        "calibrated_probability": round(calibrated_prob, 6),
        "method_requested": method,
        "method_used": chosen_method,
        "sample_size": n,
        "applied": True,
        "reason": selection_note,
        "brier_before": brier_before,
        "brier_after": brier_after,
    }
