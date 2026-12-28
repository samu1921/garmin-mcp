"""Save a workout from Garmin Connect as test fixture (run locally, read-only).

    uv run python scripts/capture_workout.py --token-dir ./garmin-tokens            # list
    uv run python scripts/capture_workout.py --token-dir ./garmin-tokens --id 123   # save

Only the fields that define the workout are kept: no owner, author, ids or timestamps. The
result (tests/fixtures/workout_reference.json) can therefore be committed.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from garminconnect import Garmin

TARGET = Path(__file__).resolve().parents[1] / "tests" / "fixtures" / "workout_reference.json"

KEEP = {
    "workoutSegments", "segmentOrder", "sportType", "sportTypeId", "sportTypeKey", "workoutSteps",
    "estimatedDurationInSecs", "type", "stepOrder", "childStepId", "stepType", "stepTypeId",
    "stepTypeKey", "displayOrder", "displayable", "endCondition", "endConditionValue",
    "conditionTypeId", "conditionTypeKey", "targetType", "workoutTargetTypeId",
    "workoutTargetTypeKey", "targetValueOne", "targetValueTwo", "zoneNumber",
    "numberOfIterations", "smartRepeat", "skipLastRestStep",
}  # fmt: skip


def strip(node: Any) -> Any:
    if isinstance(node, dict):
        return {k: strip(v) for k, v in node.items() if k in KEEP}
    if isinstance(node, list):
        return [strip(v) for v in node]
    return node


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--token-dir", default="./garmin-tokens")
    parser.add_argument("--id", type=int, help="workout id; without it the workouts are listed")
    args = parser.parse_args()

    client = Garmin()
    client.login(tokenstore=args.token_dir)
    if args.id is None:
        for w in client.get_workouts(0, 20):
            print(w.get("workoutId"), w.get("workoutName"))
        return
    data = {"workoutName": "Reference", **strip(client.get_workout_by_id(args.id))}
    TARGET.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    print(f"Saved {TARGET}")


if __name__ == "__main__":
    main()
