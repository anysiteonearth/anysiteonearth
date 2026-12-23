"""Portable GeoJSON field missions for weak-connectivity collection workflows."""

from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timezone
from typing import Any
from uuid import UUID, uuid4, uuid5

from .active_learning import learning_tasks
from .schemas import Activity, FeedbackCreate


MISSION_SCHEMA = "scale_field_mission_v1"


def build_field_mission(result: dict[str, Any], analysis_id: UUID, activity: str,
                        limit: int = 50) -> dict[str, Any]:
    """Create a self-contained task file that QGIS/QField can edit offline."""
    mission_id = uuid4()
    tasks = learning_tasks(result, activity, limit)
    features = []
    for task in tasks["features"]:
        item = deepcopy(task)
        target_id = str(item.get("id") or item.get("properties", {}).get("target_id"))
        event_id = uuid5(mission_id, target_id)
        item["properties"].update({
            "field_schema": MISSION_SCHEMA,
            "field_mission_id": str(mission_id),
            "field_client_event_id": str(event_id),
            "field_target_type": "road_segment",
            "field_target_id": target_id,
            "field_observed": False,
            "field_exists": None,
            "field_surface_class": "",
            "field_hiking": "unknown",
            "field_gravel_bike": "unknown",
            "field_passenger_car": "unknown",
            "field_four_wheel_drive": "unknown",
            "field_obstacle": "",
            "field_note": "",
            "field_evidence_urls": "",
            "field_observer_id": "",
            "field_observed_at": "",
            "field_location_lon": None,
            "field_location_lat": None,
            "field_location_accuracy_m": None,
            "field_geometry_corrected": False,
            "field_base_revision": int(item["properties"].get("human_revision", 0)),
        })
        features.append(item)
    return {"type": "FeatureCollection", "features": features, "metadata": {
        **tasks["metadata"], "schema": MISSION_SCHEMA, "mission_id": str(mission_id),
        "analysis_id": str(analysis_id), "generated_at": datetime.now(timezone.utc).isoformat(),
        "source_model_version": result.get("metadata", {}).get("model_version", "unknown"),
        "source_processing_version": result.get("metadata", {}).get("processing_version"),
        "instructions": (
            "Set field_observed=true, fill observation fields, preserve IDs, then import the GeoJSON. "
            "Set field_geometry_corrected=true only after editing the LineString geometry."
        ),
    }}


def feedback_from_mission_feature(feature: dict[str, Any], analysis_id: UUID,
                                  mission_id: str) -> tuple[FeedbackCreate, str, str] | None:
    """Convert one completed portable feature to normal validated feedback."""
    props = feature.get("properties") or {}
    if props.get("field_schema") != MISSION_SCHEMA:
        raise ValueError("feature field_schema is missing or unsupported")
    if str(props.get("field_mission_id")) != mission_id:
        raise ValueError("feature belongs to a different mission")
    if not _boolean(props.get("field_observed")):
        return None
    event_id = str(UUID(str(props.get("field_client_event_id"))))
    observer_id = str(props.get("field_observer_id") or "").strip()
    if len(observer_id) < 2:
        raise ValueError("field_observer_id is required for completed observations")
    passable, not_passable = [], []
    for activity in Activity:
        answer = str(props.get(f"field_{activity.value}") or "unknown").strip().lower()
        if answer == "passable":
            passable.append(activity)
        elif answer == "not_passable":
            not_passable.append(activity)
        elif answer != "unknown":
            raise ValueError(f"field_{activity.value} must be unknown, passable, or not_passable")
    lon, lat = props.get("field_location_lon"), props.get("field_location_lat")
    location = None
    if lon not in (None, "") or lat not in (None, ""):
        if lon in (None, "") or lat in (None, ""):
            raise ValueError("field location requires both longitude and latitude")
        location = {"type": "Point", "coordinates": [float(lon), float(lat)]}
    corrected = _boolean(props.get("field_geometry_corrected"))
    observed_at = str(props.get("field_observed_at") or "").strip()
    if not observed_at:
        raise ValueError("field_observed_at is required for completed observations")
    feedback = FeedbackCreate(
        analysis_id=analysis_id,
        target_type=str(props.get("field_target_type") or "road_segment"),
        target_id=str(props.get("field_target_id") or ""),
        exists=_optional_boolean(props.get("field_exists")),
        surface_class=str(props.get("field_surface_class") or "").strip() or None,
        passable_by=passable,
        not_passable_by=not_passable,
        obstacle=str(props.get("field_obstacle") or "").strip() or None,
        note=str(props.get("field_note") or "").strip() or None,
        evidence_urls=_delimited(props.get("field_evidence_urls")),
        field_location=location,
        location_accuracy_m=_optional_float(props.get("field_location_accuracy_m")),
        correction_geometry=feature.get("geometry") if corrected else None,
        observed_at=observed_at,
        visibility="private",
    )
    return feedback, event_id, observer_id


def validate_mission_metadata(payload: dict[str, Any]) -> tuple[UUID, str, dict[str, Any]]:
    metadata = payload.get("metadata") or {}
    if metadata.get("schema") != MISSION_SCHEMA:
        raise ValueError("mission schema is missing or unsupported")
    return (UUID(str(metadata.get("analysis_id"))), str(UUID(str(metadata.get("mission_id")))),
            metadata)


def _delimited(value: Any) -> list[str]:
    if isinstance(value, list):
        return [str(item).strip() for item in value if str(item).strip()]
    return [item.strip() for item in str(value or "").replace(",", "|").split("|") if item.strip()]


def _boolean(value: Any) -> bool:
    return value is True or str(value).strip().lower() in {"true", "1", "yes", "是"}


def _optional_boolean(value: Any) -> bool | None:
    if value in (None, ""):
        return None
    if _boolean(value):
        return True
    if value is False or str(value).strip().lower() in {"false", "0", "no", "否"}:
        return False
    raise ValueError("field_exists must be true or false")


def _optional_float(value: Any) -> float | None:
    return None if value in (None, "") else float(value)
