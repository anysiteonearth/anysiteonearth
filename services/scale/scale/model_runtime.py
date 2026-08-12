"""Optional reviewed-label model overlay for the interpretable road baseline."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .learning import ACTIVITIES, FEATURES


class LearnedRoadModel:
    def __init__(self, model_dir: Path | None) -> None:
        self.model_dir = model_dir
        self.version = "baseline_rules_v1.1"
        self.models: dict[str, Any] = {}
        self.load_error: str | None = None
        self._manifest_identity: tuple[str, int] | None = None
        self.refresh()

    def refresh(self) -> None:
        if self.model_dir is None:
            return
        manifest_path = self.model_dir / "manifest.json"
        if not manifest_path.exists():
            self.models, self.load_error = {}, None
            self.version, self._manifest_identity = "baseline_rules_v1.1", None
            return
        identity = (str(manifest_path.resolve()), manifest_path.stat().st_mtime_ns)
        if identity == self._manifest_identity:
            return
        try:
            import joblib
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            if not manifest.get("production_eligible"):
                raise ValueError("learned model manifest is not production eligible")
            self.version = str(manifest["version"])
            self.models = {
                activity: joblib.load(self.model_dir / f"{activity}_label.joblib")
                for activity in ACTIVITIES
            }
            self._manifest_identity = identity
            self.load_error = None
        except Exception as error:
            self.load_error = str(error)
            self.models = {}
            self.version = "baseline_rules_v1.1"
            self._manifest_identity = identity

    @property
    def active(self) -> bool:
        return len(self.models) == len(ACTIVITIES)

    def apply(self, feature: dict[str, Any]) -> dict[str, Any]:
        if not self.active:
            return feature
        properties = feature["properties"]
        row = [[properties.get(name) for name in FEATURES]]
        baseline_scores, probabilities = {}, {}
        for activity, model in self.models.items():
            classes = [str(value) for value in model.classes_]
            if "passable" not in classes:
                raise ValueError(f"{activity} model has no passable class")
            probability = float(model.predict_proba(row)[0][classes.index("passable")])
            score_key = f"{activity}_score"
            baseline = float(properties[score_key])
            baseline_scores[score_key] = baseline
            probabilities[activity] = round(probability, 3)
            properties[score_key] = round(0.3 * baseline + 0.7 * probability, 3)
        properties["baseline_scores"] = baseline_scores
        properties["learned_passability"] = probabilities
        properties["model_version"] = self.version
        properties.setdefault("explanations", []).append(
            f"reviewed field labels adjusted baseline scores with {self.version}"
        )
        return feature
