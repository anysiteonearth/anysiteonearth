"""Train the optional Yangshi LightGBM models once verified labels exist."""

from __future__ import annotations

import argparse
import hashlib
import json
import warnings
from datetime import datetime, timezone
from pathlib import Path
from collections.abc import Callable

from .learning import FEATURES, SPLIT_MINIMUMS, TARGET_SPLIT_MINIMUMS

TARGETS = [
    "hiking_label",
    "gravel_bike_label",
    "passenger_car_label",
    "four_wheel_drive_label",
]


def train(labels: Path, output: Path, version: str,
          progress: Callable[[str, int], None] | None = None) -> None:
    try:
        import joblib
        import lightgbm as lgb
        import pandas as pd
        from sklearn.metrics import f1_score
    except ImportError as error:
        raise SystemExit("Install Scale with the ml extra before training") from error

    frame = pd.read_csv(labels)
    required = {"split", *FEATURES, *TARGETS}
    missing = required - set(frame.columns)
    if missing:
        raise SystemExit(f"Label file is missing columns: {sorted(missing)}")
    counts = {str(key): int(value) for key, value in frame["split"].value_counts().to_dict().items()}
    if any(counts.get(split, 0) < minimum for split, minimum in SPLIT_MINIMUMS.items()):
        raise SystemExit("Need at least 300 train, 100 validation, and 100 frozen test rows")

    output.mkdir(parents=True, exist_ok=True)
    metrics = {}
    for index, target in enumerate(TARGETS):
        if progress:
            progress(f"training_{target.removesuffix('_label')}", 30 + index * 12)
        known = frame[target] != "unknown"
        train_rows = frame[(frame["split"] == "train") & known]
        validation_rows = frame[(frame["split"] == "validation") & known]
        test_rows = frame[(frame["split"] == "test") & known]
        target_counts = {"train": len(train_rows), "validation": len(validation_rows),
                         "test": len(test_rows)}
        if any(target_counts[split] < minimum
               for split, minimum in TARGET_SPLIT_MINIMUMS.items()):
            raise SystemExit(f"{target} needs at least 100 train, 30 validation and 30 test labels")
        if train_rows[target].nunique() < 2 or test_rows[target].nunique() < 2:
            raise SystemExit(f"{target} requires both passable and not_passable classes")
        model = lgb.LGBMClassifier(n_estimators=500, max_depth=6, learning_rate=0.04,
                                   random_state=42, verbosity=-1)
        validation_x = validation_rows[FEATURES].to_numpy()
        with warnings.catch_warnings():
            warnings.filterwarnings("ignore", message="The argument 'eval_set' is deprecated")
            model.fit(train_rows[FEATURES].to_numpy(), train_rows[target],
                      eval_set=[(validation_x, validation_rows[target])],
                      callbacks=[lgb.early_stopping(30, verbose=False)])
        score = f1_score(test_rows[target], model.predict(test_rows[FEATURES].to_numpy()),
                         average="macro")
        metrics[target] = float(score)
        joblib.dump(model, output / f"{target}.joblib")
    if progress:
        progress("evaluating_frozen_test", 82)
    metrics["production_eligible"] = min(metrics.values()) >= 0.70
    (output / "metrics.json").write_text(json.dumps(metrics, indent=2), encoding="utf-8")
    if not metrics["production_eligible"]:
        raise SystemExit("Frozen-test macro F1 is below 0.70; keep baseline_rules_v1 in production")
    manifest = {
        "version": version,
        "production_eligible": True,
        "trained_at": datetime.now(timezone.utc).isoformat(),
        "features": FEATURES,
        "targets": TARGETS,
        "row_counts": counts,
        "training_data_sha256": hashlib.sha256(labels.read_bytes()).hexdigest(),
        "metrics": metrics,
        "blend": {"baseline": 0.3, "learned": 0.7},
    }
    (output / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("labels", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--version", required=True)
    arguments = parser.parse_args()
    train(arguments.labels, arguments.output, arguments.version)
