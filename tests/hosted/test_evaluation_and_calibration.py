"""Hosted API and MCP tests for general evaluation, calibration, and NFL shadow evaluation."""
from __future__ import annotations

import json
import time

from fastapi.testclient import TestClient

from selflearn_core.types import Outcome, Prediction
from services.web.application import create_app
from tests.hosted.fakes import FakeStore, TEST_KEY

AUTH = {"Authorization": f"Bearer {TEST_KEY}"}
JSON_AUTH = {**AUTH, "Content-Type": "application/json"}


def _make_app(store=None, env=None):
    store = store if store is not None else FakeStore()
    merged_env = {"SELFLEARN_OPERATOR_TOKEN": TEST_KEY, "SELFLEARN_CORRECTIONS_MODE": "off"}
    if env:
        merged_env.update(env)
    return create_app(store=store, env=merged_env), store


def _seed_binary(store: FakeStore, *, domain: str, task: str, samples: list[tuple[float, bool | None]], prefix: str):
    now = int(time.time()) - 7200
    for idx, (prob, hit) in enumerate(samples):
        pid = f"{prefix}-{idx:03d}"
        store.append_prediction(Prediction(
            id=pid,
            ts=now + idx,
            model_version="test-v1",
            task=task,
            features={"idx": idx},
            prediction={"probability": prob},
            confidence=prob,
            horizon_s=10,
            meta={"domain": domain},
        ))
        if hit is not None:
            store.attach_outcome(Outcome(
                prediction_id=pid,
                resolved_ts=now + idx + 20,
                realized={"hit": hit},
                meta={"source": "unit-test"},
            ))


def test_evaluate_requires_auth():
    app, _ = _make_app()
    with TestClient(app) as client:
        assert client.get("/api/evaluate").status_code == 401
        assert client.get("/api/evaluate", headers={"Authorization": "Bearer wrong"}).status_code == 401


def test_evaluate_empty_state():
    app, _ = _make_app()
    with TestClient(app) as client:
        res = client.get("/api/evaluate", headers=AUTH)
        assert res.status_code == 200
        data = res.json()
        assert data["overall"]["n_total"] == 0
        assert data["overall"]["n_resolved"] == 0
        assert data["overall"]["n_scorable"] == 0
        assert data["overall"]["brier_score"] is None
        assert data["overall"]["readiness"] == "insufficient_data"
        assert data["by_domain"] == {}
        assert data["by_task"] == {}


def test_evaluate_multi_domain_and_filters():
    app, store = _make_app()
    # 20 resolved soccer + 2 unresolved soccer + 6 resolved macro
    soccer_samples = [(0.8, True)] * 10 + [(0.2, False)] * 10 + [(0.6, None), (0.4, None)]
    macro_samples = [(0.7, True), (0.7, True), (0.7, False), (0.3, False), (0.3, False), (0.3, True)]
    _seed_binary(store, domain="soccer", task="soccer.relegation", samples=soccer_samples, prefix="soc")
    _seed_binary(store, domain="macro", task="macro.cpi", samples=macro_samples, prefix="mac")

    with TestClient(app) as client:
        res = client.get("/api/evaluate", headers=AUTH)
        assert res.status_code == 200
        body = res.json()
        ov = body["overall"]
        assert ov["n_total"] == 28
        assert ov["n_resolved"] == 26
        assert ov["n_unresolved"] == 2
        assert ov["n_scorable"] == 26
        assert ov["readiness"] == "ready"
        assert 0.0 < ov["brier_score"] < 0.25
        assert ov["log_loss"] > 0.0
        assert ov["accuracy"] > 0.8
        assert len(ov["wilson_95_ci"]) == 2
        assert ov["calibration_bins"]
        assert set(body["by_domain"]) == {"soccer", "macro"}
        assert body["by_domain"]["soccer"]["readiness"] == "ready"
        assert body["by_domain"]["macro"]["readiness"] == "preliminary"

        # Filter by domain
        dom_res = client.get("/api/evaluate?domain=macro", headers=AUTH)
        assert dom_res.status_code == 200
        assert dom_res.json()["overall"]["n_total"] == 6
        assert list(dom_res.json()["by_domain"]) == ["macro"]

        # Filter by task
        task_res = client.get("/api/evaluate?task=soccer.relegation", headers=AUTH)
        assert task_res.status_code == 200
        assert task_res.json()["overall"]["n_total"] == 22

        # Limit validation
        assert client.get("/api/evaluate?limit=0", headers=AUTH).status_code == 422
        assert client.get("/api/evaluate?limit=5001", headers=AUTH).status_code == 422


def test_calibrate_requires_auth_and_validates_inputs():
    app, _ = _make_app()
    with TestClient(app) as client:
        assert client.post("/api/calibrate", json={"probability": 0.6}).status_code == 401
        assert client.post("/api/calibrate", headers=JSON_AUTH, json={}).status_code == 422
        assert client.post("/api/calibrate", headers=JSON_AUTH, json={"probability": 1.2}).status_code == 422
        assert client.post("/api/calibrate", headers=JSON_AUTH, json={"probability": True}).status_code == 422
        assert client.post("/api/calibrate", headers=JSON_AUTH, json={"probability": 0.5, "method": "bogus"}).status_code == 422
        assert client.post("/api/calibrate", headers=JSON_AUTH, json={"probability": 0.5, "extra": 1}).status_code == 422


def test_calibrate_insufficient_and_single_class_fallbacks():
    app, store = _make_app()
    _seed_binary(store, domain="general", task="general.binary", samples=[(0.7, True), (0.3, False)], prefix="small")
    with TestClient(app) as client:
        res = client.post("/api/calibrate", headers=JSON_AUTH, json={"probability": 0.72, "domain": "general"})
        assert res.status_code == 200
        data = res.json()
        assert data["applied"] is False
        assert data["method_used"] == "none"
        assert data["calibrated_probability"] == 0.72
        assert data["sample_size"] == 2

        # Single-class >= 15 samples
        _seed_binary(store, domain="allhit", task="allhit.binary", samples=[(0.8, True)] * 16, prefix="onecls")
        res = client.post("/api/calibrate", headers=JSON_AUTH, json={"probability": 0.65, "domain": "allhit"})
        assert res.status_code == 200
        data = res.json()
        assert data["applied"] is False
        assert data["calibrated_probability"] == 0.65
        assert "Both positive and negative" in data["reason"]


def test_calibrate_fits_isotonic_platt_and_auto():
    app, store = _make_app()
    # Overconfident forecaster: predicts 0.90 when true rate is 0.60, predicts 0.10 when true rate is 0.30
    samples = (
        [(0.90, True)] * 9 + [(0.90, False)] * 6
        + [(0.10, True)] * 3 + [(0.10, False)] * 7
    )
    _seed_binary(store, domain="markets", task="markets.binary", samples=samples, prefix="mkt")

    with TestClient(app) as client:
        for method in ("auto", "platt", "isotonic"):
            res = client.post(
                "/api/calibrate",
                headers=JSON_AUTH,
                json={"probability": 0.90, "domain": "markets", "method": method},
            )
            assert res.status_code == 200
            data = res.json()
            assert data["applied"] is True
            assert data["sample_size"] == 25
            assert data["method_used"] in ("platt", "isotonic")
            assert 0.0 <= data["calibrated_probability"] <= 1.0
            # Calibrated probability for overconfident 0.90 should shrink toward ~0.60
            assert data["calibrated_probability"] < 0.85
            assert data["brier_after"] <= data["brier_before"] + 1e-6


def test_nfl_evaluation_coverage_gaps_and_shadow_metrics():
    app, store = _make_app()
    store.nfl_eval_summary = {
        "version": 1,
        "overall": {
            "total_receipts": 30118,
            "total_games_with_receipts": 25,
            "n_final": 24059,
            "n_void": 1022,
            "hits": 11365,
            "n_scorable": 24059,
            "sum_brier": 4917.5,
            "sum_log_loss": 14100.0,
            "n_correct": 16545,
        },
        "calibration_bins": [
            {"bin_idx": 2, "count": 4000, "sum_prob": 1000.0, "sum_hit": 980.0},
            {"bin_idx": 7, "count": 20059, "sum_prob": 14500.0, "sum_hit": 10385.0},
        ],
        "by_week": [
            {
                "nfl_week": 11, "receipts_stored": 28824, "games_with_receipts": 13,
                "final_graded": 23889, "void_graded": 996, "hits": 11271,
                "n_scorable": 23889, "sum_brier": 4887.0, "sum_log_loss": 14000.0, "n_correct": 16415,
                "min_kickoff_utc": "2026-11-20T01:15:00Z", "max_kickoff_utc": "2026-11-24T01:15:00Z",
            },
            {
                "nfl_week": 12, "receipts_stored": 808, "games_with_receipts": 11,
                "final_graded": 170, "void_graded": 26, "hits": 94,
                "n_scorable": 170, "sum_brier": 30.5, "sum_log_loss": 100.0, "n_correct": 130,
                "min_kickoff_utc": "2026-11-29T18:00:00Z", "max_kickoff_utc": "2026-12-01T01:15:00Z",
            },
            {
                "nfl_week": 15, "receipts_stored": 486, "games_with_receipts": 1,
                "final_graded": 0, "void_graded": 0, "hits": 0,
                "n_scorable": 0, "sum_brier": 0.0, "sum_log_loss": 0.0, "n_correct": 0,
                "min_kickoff_utc": "2026-12-22T01:15:00Z", "max_kickoff_utc": "2026-12-22T01:15:00Z",
            },
        ],
        "applications": {
            "total_applications": 87, "distinct_games": 66,
            "complete_success_apps": 5, "games_complete_success": 5,
            "no_supported_membership_apps": 61, "games_no_supported_membership": 50,
            "pending_apps": 7,
        },
        "timestamps": {
            "latest_receipt_utc": "2026-12-21T21:04:23Z",
            "latest_revision_utc": "2026-12-21T21:29:53Z",
            "latest_application_utc": "2026-12-21T21:29:40Z",
            "latest_application_result_utc": "2026-12-21T21:29:54Z",
        },
    }

    with TestClient(app) as client:
        assert client.get("/api/v1/nfl/evaluation").status_code == 401
        res = client.get("/api/v1/nfl/evaluation", headers=AUTH)
        assert res.status_code == 200
        body = res.json()
        assert body["mode"] == "shadow_only"
        assert body["corrections_mode"] == "off"
        assert body["coverage"]["missing_weeks"] == [13, 14]
        week_statuses = {w["nfl_week"]: w["status"] for w in body["coverage"]["by_week"]}
        assert week_statuses == {
            11: "graded",
            12: "graded",
            13: "missing_capture",
            14: "missing_capture",
            15: "awaiting_outcomes",
        }
        assert body["coverage"]["applications"]["games_no_supported_membership"] == 50
        sm = body["shadow_metrics"]
        assert sm["n_final"] == 24059
        assert sm["n_void"] == 1022
        assert 0.19 < sm["brier_score"] < 0.22
        assert sm["ece"] is not None
        assert len(sm["calibration_bins"]) == 2
        assert body["timestamps"]["latest_receipt_utc"] == "2026-12-21T21:04:23Z"


def test_mcp_evaluate_and_calibrate_tools_and_static_asset():
    app, store = _make_app()
    _seed_binary(store, domain="demo", task="demo.binary", samples=[(0.8, True)] * 10 + [(0.2, False)] * 10, prefix="mcp")

    with TestClient(app) as client:
        # Static asset check
        js = client.get("/eval-panels.js")
        assert js.status_code == 200
        assert "createEvalPanelsUI" in js.text

        # MCP tools/list includes new read-only tools
        mcp_headers = {**JSON_AUTH, "Accept": "application/json, text/event-stream"}
        init = client.post("/mcp", headers=mcp_headers, json={
            "jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "test", "version": "1.0"}},
        })
        assert init.status_code == 200

        listed = client.post("/mcp", headers=mcp_headers, json={
            "jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {},
        })
        assert listed.status_code == 200
        tool_names = {t["name"] for t in listed.json()["result"]["tools"]}
        assert "evaluate_predictions" in tool_names
        assert "calibrate_probability" in tool_names

        ev = client.post("/mcp", headers=mcp_headers, json={
            "jsonrpc": "2.0", "id": 3, "method": "tools/call",
            "params": {"name": "evaluate_predictions", "arguments": {"domain": "demo"}},
        })
        assert ev.status_code == 200
        ev_payload = json.loads(ev.json()["result"]["content"][0]["text"])
        assert ev_payload["overall"]["n_scorable"] == 20

        cal = client.post("/mcp", headers=mcp_headers, json={
            "jsonrpc": "2.0", "id": 4, "method": "tools/call",
            "params": {"name": "calibrate_probability", "arguments": {"probability": 0.8, "domain": "demo", "method": "platt"}},
        })
        assert cal.status_code == 200
        cal_payload = json.loads(cal.json()["result"]["content"][0]["text"])
        assert cal_payload["applied"] is True
        assert cal_payload["method_used"] == "platt"
