"""Explicit test double. Never loaded by the production entrypoint."""
from copy import deepcopy
from dataclasses import asdict
from datetime import datetime, timezone
from selflearn_core.store.supabase_store import StoreConflict

TEST_KEY = "fixture-only-owner-key-not-for-production-0001"


class FakeStore:
    def __init__(self):
        self.predictions = {}
        self.outcomes = {}
        self.objects = {}
        self.private_bucket = {"id": "selflearn-intake", "public": False}

    def status(self):
        return {"schema_version": 1, "predictions": len(self.predictions), "outcomes": len(self.outcomes), "models": 0}

    def get_prediction(self, id):
        return self.predictions.get(id)

    def append_prediction(self, prediction):
        if prediction.id in self.predictions and self.predictions[prediction.id] != prediction:
            raise StoreConflict()
        self.predictions[prediction.id] = deepcopy(prediction)
        return prediction.id

    def attach_outcome(self, outcome):
        if outcome.prediction_id in self.outcomes and self.outcomes[outcome.prediction_id] != outcome:
            raise StoreConflict()
        self.outcomes[outcome.prediction_id] = deepcopy(outcome)

    def recent(self, limit=25):
        return [{**asdict(p), "received_at": datetime.now(timezone.utc).isoformat(),
                 "outcomes": asdict(self.outcomes[p.id]) if p.id in self.outcomes else None}
                for p in list(self.predictions.values())[-limit:][::-1]]


    def list_with_outcomes(self, *, task=None, limit=1000):
        if not 1 <= limit <= 5000:
            raise ValueError("limit must be between 1 and 5000")
        items = []
        for p in sorted(self.predictions.values(), key=lambda x: x.id):
            if task is not None and p.task != task:
                continue
            items.append({
                **asdict(p),
                "received_at": datetime.now(timezone.utc).isoformat(),
                "outcomes": asdict(self.outcomes[p.id]) if p.id in self.outcomes else None,
            })
            if len(items) >= limit:
                break
        return items

    def nfl_evaluation_summary(self):
        if hasattr(self, "nfl_eval_summary") and self.nfl_eval_summary is not None:
            return deepcopy(self.nfl_eval_summary)
        return {
            "version": 1,
            "overall": {
                "total_receipts": 0, "total_games_with_receipts": 0,
                "n_final": 0, "n_void": 0, "hits": 0, "n_scorable": 0,
                "sum_brier": 0.0, "sum_log_loss": 0.0, "n_correct": 0,
            },
            "calibration_bins": [],
            "by_week": [],
            "applications": {
                "total_applications": 0, "distinct_games": 0,
                "complete_success_apps": 0, "games_complete_success": 0,
                "no_supported_membership_apps": 0, "games_no_supported_membership": 0,
                "pending_apps": 0,
            },
            "timestamps": {
                "latest_receipt_utc": None, "latest_revision_utc": None,
                "latest_application_utc": None, "latest_application_result_utc": None,
            },
        }

    def request(self, method, path, *, data=None, raw=None, content_type=None, binary=False):
        if path == "/storage/v1/bucket/selflearn-intake":
            return self.private_bucket
        if path.startswith("/storage/v1/object/list/"):
            return [{"name": name, "created_at": "2026-09-20T00:00:00Z"} for name in self.objects]
        name = path.rsplit("/", 1)[-1]
        if method == "POST":
            if name in self.objects:
                raise StoreConflict()
            self.objects[name] = raw
            return {}
        return self.objects[name]
