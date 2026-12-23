from contextlib import asynccontextmanager
import logging
import json
import secrets
from threading import Event, Thread
from typing import Any
from uuid import UUID

import httpx
from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, Response

from .config import settings
from .active_learning import ACTIVITY_SCORES, learning_tasks
from .field_missions import (
    build_field_mission, feedback_from_mission_feature, validate_mission_metadata,
)
from .evidence_history import public_target_history
from .geo import validate_bbox_size
from .learning import approved_learning_csv, build_learning_sample, learning_readiness
from .model_promotion import active_version, inspect_activation_target, list_candidates
from .model_runtime import LearnedRoadModel
from .schemas import (
    AnalysisAccepted,
    AnalysisCreate,
    AnalysisStatus,
    AnalysisView,
    FeedbackAccepted,
    FeedbackCreate,
    EvidenceConflictResolutionAccepted,
    EvidenceConflictResolutionCreate,
    FieldMissionImport,
    FieldMissionImportResult,
    GpsTraceAccepted,
    GpsTraceCreate,
    LearningReviewAccepted,
    LearningReviewCreate,
    ModelInfo,
    ModelActivationCreate,
    SceneAccepted,
    SceneAiEditCreate,
    SceneCaptureCreate,
    SceneCreate,
    SceneRevisionAccepted,
    SceneRevisionCreate,
    SceneView,
    TwinAccepted,
    TwinCreate,
    TwinView,
    TrainingJobCreate,
    TrainingJobView,
)
from .tiles import TileRenderer
from .verification import (
    feedback_conflicts_with_target, find_target, independent_support_count, layer_for_target,
    match_trace, rebuild_target_from_feedback, recalculate_target, verification_state,
)
from .storage import Repository, create_repository
from .worker import run_worker
from .scene import apply_operations, rewrite_gaussian_ply


class StripPublicPrefixMiddleware:
    """Keep the API reachable when Traefik's CRD middleware provider is unavailable."""

    def __init__(self, app: Any, prefix: str = "/anysite/scale") -> None:
        self.app = app
        self.prefix = prefix.rstrip("/")

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] in {"http", "websocket"}:
            path = scope.get("path", "")
            if path == self.prefix or path.startswith(f"{self.prefix}/"):
                scope = dict(scope)
                scope["path"] = path[len(self.prefix):] or "/"
                raw_path = scope.get("raw_path")
                if raw_path:
                    prefix = self.prefix.encode()
                    scope["raw_path"] = raw_path[len(prefix):] or b"/"
        await self.app(scope, receive, send)


repository = create_repository(
    settings.database_url, settings.postgrest_jwt_secret, settings.postgrest_role
)
stop_worker = Event()
worker_thread: Thread | None = None
tile_renderer = TileRenderer(settings.stac_url, settings.cache_dir)
learned_model_catalog = LearnedRoadModel(settings.learned_model_dir)


@asynccontextmanager
async def lifespan(_: FastAPI):
    global worker_thread
    if settings.embedded_worker:
        worker_thread = Thread(
            target=run_worker, args=(repository, settings, stop_worker), daemon=True
        )
        worker_thread.start()
    yield
    stop_worker.set()


logger = logging.getLogger(__name__)
app = FastAPI(title="Anysite Scale", version="1.6.0", lifespan=lifespan)
app.add_middleware(StripPublicPrefixMiddleware)
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.allowed_origins,
    allow_credentials=True,
    allow_methods=["GET", "POST", "DELETE", "PATCH"],
    allow_headers=["*"],
)


def get_repository() -> Repository:
    return repository


def require_learning_reviewer(token: str | None) -> None:
    configured = settings.learning_review_token
    if not configured:
        raise HTTPException(503, detail={"code": "LEARNING_REVIEW_DISABLED", "message":
                            "Learning review requires SCALE_LEARNING_REVIEW_TOKEN",
                            "retryable": False, "details": {}})
    if not token or not secrets.compare_digest(configured, token):
        raise HTTPException(401, detail={"code": "LEARNING_REVIEW_UNAUTHORIZED", "message":
                            "A valid learning review token is required",
                            "retryable": False, "details": {}})


@app.exception_handler(ValueError)
async def value_error_handler(_: Request, error: ValueError) -> JSONResponse:
    return JSONResponse(
        status_code=422,
        content={
            "code": "INVALID_REQUEST",
            "message": str(error),
            "retryable": False,
            "details": {},
        },
    )


@app.exception_handler(HTTPException)
async def http_error_handler(_: Request, error: HTTPException) -> JSONResponse:
    body = error.detail if isinstance(error.detail, dict) else {
        "code": "HTTP_ERROR",
        "message": str(error.detail),
        "retryable": False,
        "details": {},
    }
    return JSONResponse(status_code=error.status_code, content=body)


@app.exception_handler(RequestValidationError)
async def validation_error_handler(_: Request, error: RequestValidationError) -> JSONResponse:
    errors = []
    for item in error.errors():
        sanitized = dict(item)
        if sanitized.get("ctx"):
            sanitized["ctx"] = {key: str(value) for key, value in sanitized["ctx"].items()}
        errors.append(sanitized)
    return JSONResponse(
        status_code=422,
        content={
            "code": "VALIDATION_ERROR",
            "message": "Request validation failed",
            "retryable": False,
            "details": {"errors": errors},
        },
    )


@app.exception_handler(httpx.HTTPError)
async def upstream_storage_error_handler(_: Request, error: httpx.HTTPError) -> JSONResponse:
    return JSONResponse(
        status_code=503,
        content={
            "code": "STORAGE_TEMPORARILY_UNAVAILABLE",
            "message": str(error),
            "retryable": True,
            "details": {},
        },
    )


@app.get("/healthz")
def health() -> dict[str, str]:
    return {"status": "ok", "version": "1.6.0"}


@app.get("/readyz")
def ready(storage: Repository = Depends(get_repository)) -> dict[str, str]:
    try:
        storage.check()
    except Exception as error:
        logger.warning("Database readiness check failed: %s", type(error).__name__)
        raise HTTPException(503, detail={"code": "DATABASE_UNAVAILABLE",
            "message": "The scene database is unavailable", "retryable": True,
            "details": {}}) from error
    return {"status": "ready"}


@app.post("/v1/analyses", response_model=AnalysisAccepted, status_code=202)
def create_analysis(
    request: AnalysisCreate, storage: Repository = Depends(get_repository)
) -> AnalysisAccepted:
    validate_bbox_size(request.bbox, settings.max_aoi_side_km)
    item = storage.create_analysis(request)
    return AnalysisAccepted(
        analysis_id=item["analysis_id"],
        status=AnalysisStatus(item["status"]),
        stage=item["stage"],
    )


def require_analysis(analysis_id: UUID, storage: Repository) -> dict[str, Any]:
    item = storage.get_analysis(analysis_id)
    if item is None:
        raise HTTPException(
            404,
            detail={
                "code": "ANALYSIS_NOT_FOUND",
                "message": "Analysis does not exist",
                "retryable": False,
                "details": {},
            },
        )
    return item


def require_twin(twin_id: UUID, storage: Repository) -> dict[str, Any]:
    item = storage.get_twin(twin_id)
    if item is None:
        raise HTTPException(404, detail={"code": "TWIN_NOT_FOUND",
            "message": "Trip twin does not exist", "retryable": False, "details": {}})
    return item


def require_scene(scene_id: UUID, storage: Repository) -> dict[str, Any]:
    item = storage.get_scene(scene_id)
    if item is None:
        raise HTTPException(404, detail={"code": "SCENE_NOT_FOUND",
            "message": "Site scene does not exist", "retryable": False, "details": {}})
    return item


def require_scene_token(scene_id: UUID, token: str, storage: Repository, edit: bool = False) -> None:
    if not storage.authorize_scene(scene_id, token, edit=edit):
        raise HTTPException(403, detail={"code": "SCENE_TOKEN_INVALID",
            "message": "The scene link or edit token is invalid", "retryable": False, "details": {}})


@app.post("/v1/scenes", response_model=SceneAccepted, status_code=202)
def create_scene(request: SceneCreate,
                 storage: Repository = Depends(get_repository)) -> SceneAccepted:
    validate_bbox_size(request.bbox, settings.scene_max_side_km)
    item = storage.create_scene(request)
    return SceneAccepted(scene_id=item["scene_id"], status=AnalysisStatus(item["status"]),
                         stage=item["stage"], view_token=item["view_token"],
                         edit_token=item["edit_token"])


@app.get("/v1/scenes/{scene_id}", response_model=SceneView)
def get_scene(scene_id: UUID, view_token: str = Query(min_length=16),
              storage: Repository = Depends(get_repository)) -> SceneView:
    item = require_scene(scene_id, storage)
    require_scene_token(scene_id, view_token, storage)
    return SceneView.model_validate(item)


@app.get("/v1/scenes/{scene_id}/result")
def get_scene_result(scene_id: UUID, view_token: str = Query(min_length=16),
                     storage: Repository = Depends(get_repository)) -> dict[str, Any]:
    item = require_scene(scene_id, storage)
    require_scene_token(scene_id, view_token, storage)
    if item["status"] != AnalysisStatus.completed.value:
        raise HTTPException(409, detail={"code": "SCENE_NOT_READY",
            "message": f"Site scene is {item['status']}",
            "retryable": item["status"] != AnalysisStatus.failed.value,
            "details": {"status": item["status"]}})
    return item["result"]


@app.post("/v1/scenes/{scene_id}/revisions", response_model=SceneRevisionAccepted)
def create_scene_revision(scene_id: UUID, request: SceneRevisionCreate,
                          x_scene_edit_token: str = Header(min_length=16),
                          storage: Repository = Depends(get_repository)) -> SceneRevisionAccepted:
    item = require_scene(scene_id, storage)
    require_scene_token(scene_id, x_scene_edit_token, storage, edit=True)
    if item["status"] != AnalysisStatus.completed.value or not item.get("result"):
        raise HTTPException(409, detail={"code": "SCENE_NOT_READY", "message": "Scene is not editable yet",
                            "retryable": True, "details": {}})
    if item["current_revision"] != request.base_revision:
        raise HTTPException(409, detail={"code": "SCENE_REVISION_CONFLICT",
            "message": "The scene changed since it was loaded", "retryable": True,
            "details": {"current_revision": item["current_revision"]}})
    operations = [operation.model_dump(mode="json") for operation in request.operations]
    revision = request.base_revision + 1
    previous_manifest = item["result"]["manifest"]
    manifest = apply_operations(previous_manifest, operations, revision)
    asset_dir = settings.scene_asset_dir / str(scene_id)
    asset_dir.mkdir(parents=True, exist_ok=True)
    source_name = previous_manifest["gaussian"]["asset"].rsplit("/", 1)[-1]
    rewrite_gaussian_ply(asset_dir / source_name, asset_dir / f"scene-r{revision}.ply",
                         previous_manifest, manifest, operations)
    try:
        saved = storage.create_scene_revision(scene_id, request.base_revision, operations, manifest)
    except ValueError as error:
        raise HTTPException(409, detail={"code": "SCENE_REVISION_CONFLICT",
            "message": str(error), "retryable": True, "details": {}}) from error
    (asset_dir / f"scene-r{saved}.json").write_text(
        json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
    return SceneRevisionAccepted(scene_id=scene_id, revision=saved, manifest=manifest)


@app.post("/v1/scenes/{scene_id}/ai-edits", status_code=202)
def create_scene_ai_edit(scene_id: UUID, request: SceneAiEditCreate,
                         x_scene_edit_token: str = Header(min_length=16),
                         storage: Repository = Depends(get_repository)) -> dict[str, Any]:
    require_scene(scene_id, storage)
    require_scene_token(scene_id, x_scene_edit_token, storage, edit=True)
    if not settings.scene_gpu_enabled:
        raise HTTPException(503, detail={"code": "SCENE_GPU_NOT_CONFIGURED",
            "message": "Gaussian AI editing requires a configured GPU worker",
            "retryable": True, "details": {"capability": "gaussian_ai_edit"}})
    raise HTTPException(501, detail={"code": "SCENE_GPU_ADAPTER_REQUIRED",
        "message": "Configure the deployment-specific Gaussian edit adapter",
        "retryable": False, "details": {"request": request.model_dump(mode="json")}})


@app.post("/v1/scenes/{scene_id}/captures", status_code=202)
def create_scene_capture(scene_id: UUID, request: SceneCaptureCreate,
                         x_scene_edit_token: str = Header(min_length=16),
                         storage: Repository = Depends(get_repository)) -> dict[str, Any]:
    require_scene(scene_id, storage)
    require_scene_token(scene_id, x_scene_edit_token, storage, edit=True)
    if not settings.scene_gpu_enabled:
        raise HTTPException(503, detail={"code": "SCENE_GPU_NOT_CONFIGURED",
            "message": "Capture reconstruction requires a configured GPU worker",
            "retryable": True, "details": {"capability": "capture_reconstruction"}})
    raise HTTPException(501, detail={"code": "SCENE_OBJECT_STORAGE_REQUIRED",
        "message": "Configure signed object-storage uploads before capture reconstruction",
        "retryable": False, "details": {"request": request.model_dump(mode="json")}})


@app.get("/v1/scenes/{scene_id}/assets/{asset_name}")
def get_scene_asset(scene_id: UUID, asset_name: str, view_token: str = Query(min_length=16),
                    storage: Repository = Depends(get_repository)) -> FileResponse:
    require_scene(scene_id, storage)
    require_scene_token(scene_id, view_token, storage)
    allowed = asset_name in {"scene.json", "scene.ply"} or (
        asset_name.startswith("scene-r") and asset_name.endswith((".json", ".ply")) and
        asset_name[7:asset_name.rfind(".")].isdigit())
    if not allowed:
        raise HTTPException(404, detail={"code": "SCENE_ASSET_NOT_FOUND",
            "message": "Scene asset does not exist", "retryable": False, "details": {}})
    path = settings.scene_asset_dir / str(scene_id) / asset_name
    if not path.exists():
        raise HTTPException(404, detail={"code": "SCENE_ASSET_NOT_FOUND",
            "message": "Scene asset is not available", "retryable": False, "details": {}})
    media_type = "application/json" if asset_name.endswith(".json") else "application/octet-stream"
    return FileResponse(path, media_type=media_type, filename=asset_name,
                        content_disposition_type="inline")


@app.post("/v1/twins", response_model=TwinAccepted, status_code=202)
def create_twin(request: TwinCreate,
                storage: Repository = Depends(get_repository)) -> TwinAccepted:
    analysis = require_analysis(request.analysis_id, storage)
    if analysis["status"] != AnalysisStatus.completed.value:
        raise HTTPException(409, detail={"code": "TWIN_ANALYSIS_NOT_READY",
            "message": f"Source analysis is {analysis['status']}", "retryable": True,
            "details": {"analysis_id": str(request.analysis_id)}})
    item = storage.create_twin(request)
    return TwinAccepted(twin_id=item["twin_id"], status=AnalysisStatus(item["status"]),
                        stage=item["stage"])


@app.get("/v1/twins/{twin_id}", response_model=TwinView)
def get_twin(twin_id: UUID, storage: Repository = Depends(get_repository)) -> TwinView:
    item = require_twin(twin_id, storage)
    # Polling stays small; the scene manifest has its own result endpoint.
    return TwinView.model_validate({**item, "result": None})


@app.get("/v1/twins/{twin_id}/result")
def get_twin_result(twin_id: UUID,
                    storage: Repository = Depends(get_repository)) -> dict[str, Any]:
    item = require_twin(twin_id, storage)
    if item["status"] != AnalysisStatus.completed.value:
        raise HTTPException(409, detail={"code": "TWIN_NOT_READY",
            "message": f"Trip twin is {item['status']}",
            "retryable": item["status"] != AnalysisStatus.failed.value,
            "details": {"status": item["status"]}})
    return item["result"]


@app.get("/v1/twins/{twin_id}/assets/{asset_name}")
def get_twin_asset(twin_id: UUID, asset_name: str,
                   storage: Repository = Depends(get_repository)) -> FileResponse:
    item = require_twin(twin_id, storage)
    if item["status"] != AnalysisStatus.completed.value:
        raise HTTPException(409, detail={"code": "TWIN_NOT_READY",
            "message": f"Trip twin is {item['status']}", "retryable": True, "details": {}})
    allowed = asset_name in {"scene.json", "backdrop.png"} or (
        asset_name.startswith(("preview-720p-", "export-1080p-"))
        and asset_name.endswith(".mp4")
        and asset_name.removesuffix(".mp4").rsplit("-", 1)[-1] in {"aerial", "follow"})
    if not allowed:
        raise HTTPException(404, detail={"code": "TWIN_ASSET_NOT_FOUND",
            "message": "Twin asset does not exist", "retryable": False, "details": {}})
    path = settings.twin_asset_dir / str(twin_id) / asset_name
    if not path.exists():
        raise HTTPException(404, detail={"code": "TWIN_ASSET_NOT_FOUND",
            "message": "Twin asset is not available", "retryable": False, "details": {}})
    media_type = ("application/json" if asset_name == "scene.json" else
                  "image/png" if asset_name == "backdrop.png" else "video/mp4")
    return FileResponse(path, media_type=media_type, filename=asset_name,
                        content_disposition_type=("attachment" if asset_name == "scene.json"
                                                  else "inline"))


@app.get("/v1/analyses/{analysis_id}", response_model=AnalysisView)
def get_analysis(
    analysis_id: UUID, storage: Repository = Depends(get_repository)
) -> AnalysisView:
    return AnalysisView.model_validate(require_analysis(analysis_id, storage))


@app.get("/v1/analyses/{analysis_id}/result")
def get_result(
    analysis_id: UUID, storage: Repository = Depends(get_repository)
) -> dict[str, Any]:
    item = require_analysis(analysis_id, storage)
    if item["status"] != AnalysisStatus.completed.value:
        raise HTTPException(
            409,
            detail={
                "code": "ANALYSIS_NOT_READY",
                "message": f"Analysis is {item['status']}",
                "retryable": item["status"] != AnalysisStatus.failed.value,
                "details": {"status": item["status"]},
            },
        )
    result = dict(item["result"])
    result["layers"] = storage.get_layers(analysis_id)
    if result["layers"].get("roads"):
        result["features"] = result["layers"]["roads"].get("features", result.get("features", []))
    return result


@app.get("/v1/analyses/{analysis_id}/layers/{layer}")
def get_layer(
    analysis_id: UUID, layer: str, storage: Repository = Depends(get_repository)
) -> dict[str, Any]:
    item = require_analysis(analysis_id, storage)
    if item["status"] != AnalysisStatus.completed.value:
        raise HTTPException(409, detail={"code": "ANALYSIS_NOT_READY", "message":
                            f"Analysis is {item['status']}", "retryable": True, "details": {}})
    value = storage.get_layer(analysis_id, layer)
    if not value or value.get("type") != "FeatureCollection":
        raise HTTPException(404, detail={"code": "LAYER_NOT_FOUND", "message":
                            f"Vector layer {layer} does not exist", "retryable": False, "details": {}})
    return value


@app.get("/v1/analyses/{analysis_id}/learning-tasks")
def get_learning_tasks(
    analysis_id: UUID,
    activity: str = Query(default="gravel_bike"),
    limit: int = Query(default=50, ge=1, le=250),
    storage: Repository = Depends(get_repository),
) -> dict[str, Any]:
    if activity not in ACTIVITY_SCORES:
        raise HTTPException(422, detail={"code": "INVALID_ACTIVITY", "message":
                            "Unsupported learning-task activity", "retryable": False, "details": {}})
    item = require_analysis(analysis_id, storage)
    if item["status"] != AnalysisStatus.completed.value:
        raise HTTPException(409, detail={"code": "ANALYSIS_NOT_READY", "message":
                            f"Analysis is {item['status']}", "retryable": True, "details": {}})
    result = dict(item.get("result") or {})
    result["layers"] = storage.get_layers(analysis_id)
    return learning_tasks(result, activity, limit)


@app.get("/v1/analyses/{analysis_id}/field-mission.geojson")
def export_field_mission(
    analysis_id: UUID,
    activity: str = Query(default="gravel_bike"),
    limit: int = Query(default=50, ge=1, le=250),
    storage: Repository = Depends(get_repository),
) -> Response:
    if activity not in ACTIVITY_SCORES:
        raise HTTPException(422, detail={"code": "INVALID_ACTIVITY", "message":
                            "Unsupported field-mission activity", "retryable": False, "details": {}})
    item = require_analysis(analysis_id, storage)
    if item["status"] != AnalysisStatus.completed.value:
        raise HTTPException(409, detail={"code": "ANALYSIS_NOT_READY", "message":
                            f"Analysis is {item['status']}", "retryable": True, "details": {}})
    result = dict(item.get("result") or {})
    result["layers"] = storage.get_layers(analysis_id)
    payload = build_field_mission(result, analysis_id, activity, limit)
    return Response(json.dumps(payload, ensure_ascii=False), media_type="application/geo+json",
                    headers={"Content-Disposition":
                             f"attachment; filename=scale-field-mission-{analysis_id}.geojson",
                             "Cache-Control": "private, no-store"})


@app.get("/v1/analyses/{analysis_id}/targets/{target_type}/{target_id}/history")
def get_target_history(
    analysis_id: UUID, target_type: str, target_id: str,
    storage: Repository = Depends(get_repository),
) -> dict[str, Any]:
    try:
        layer_for_target(target_type)
    except KeyError as error:
        raise HTTPException(422, detail={"code": "INVALID_TARGET_TYPE", "message":
                            "Unsupported history target type", "retryable": False,
                            "details": {}}) from error
    item = require_analysis(analysis_id, storage)
    result = dict(item.get("result") or {})
    result["layers"] = storage.get_layers(analysis_id)
    target = find_target(result, target_type, target_id)
    if target is None:
        raise HTTPException(404, detail={"code": "TARGET_NOT_FOUND", "message":
                            "History target does not exist", "retryable": False, "details": {}})
    feedbacks = storage.list_target_feedback(analysis_id, target_type, target_id)
    traces = storage.list_gps_traces(analysis_id, target_id, target_type)
    return public_target_history(target, feedbacks, traces)


@app.get("/v1/analyses/{analysis_id}/tiles/{layer}/{season}/{z}/{x}/{y}.png")
def get_tile(
    analysis_id: UUID, layer: str, season: str, z: int, x: int, y: int,
    storage: Repository = Depends(get_repository),
) -> Response:
    item = require_analysis(analysis_id, storage)
    request = AnalysisCreate.model_validate(item["request"])
    try:
        payload = tile_renderer.render(str(analysis_id), layer, season, z, x, y,
                                       request.bbox, request.time_window.start, request.time_window.end)
    except ValueError as error:
        raise HTTPException(422, detail={"code": "INVALID_TILE", "message": str(error),
                            "retryable": False, "details": {}}) from error
    except Exception as error:
        raise HTTPException(503, detail={"code": "TILE_SOURCE_UNAVAILABLE", "message": str(error),
                            "retryable": True, "details": {}}) from error
    return Response(payload, media_type="image/png", headers={"Cache-Control": "public, max-age=86400"})


@app.get("/v1/models", response_model=list[ModelInfo])
def list_models() -> list[ModelInfo]:
    learned_model_catalog.refresh()
    models = [
        ModelInfo(
            version="scale_v1.2",
            production=not learned_model_catalog.active,
            kind="interpretable_multisource_discovery",
            training_data_version="multisource_radar_weather_hydrology_rules_v1.2",
            applicable_region="Yangshi Town pilot; 25 km maximum AOI",
            limitations=[
                "Candidate corridors are landscape inference, not observed paths",
                "Sentinel-2 cannot resolve trail width or surface",
                "ERA5/GPM precipitation is regional context, not a local rain gauge",
                "DEM hydrology cannot resolve small culverts or roadside drains",
                "Not a navigation safety guarantee",
            ],
        )
    ]
    if learned_model_catalog.active:
        models.append(ModelInfo(
            version=learned_model_catalog.version,
            production=True,
            kind="reviewed_field_label_overlay",
            training_data_version=learned_model_catalog.version,
            applicable_region="Yangshi Town pilot; field-label distribution only",
            limitations=[
                "Blends learned passability probabilities with the interpretable baseline",
                "Only independently reviewed labels are eligible for training",
                "Not a navigation safety guarantee",
            ],
        ))
    return models


@app.post("/v1/feedback", response_model=FeedbackAccepted, status_code=202)
def create_feedback(
    feedback: FeedbackCreate, storage: Repository = Depends(get_repository)
) -> FeedbackAccepted:
    return persist_feedback(feedback, storage)


def persist_feedback(
    feedback: FeedbackCreate, storage: Repository, provenance: dict[str, Any] | None = None,
) -> FeedbackAccepted:
    item = require_analysis(feedback.analysis_id, storage)
    payload = feedback.model_dump(mode="json") | (provenance or {})
    result = item.get("result") or {}
    result["layers"] = storage.get_layers(feedback.analysis_id)
    target = find_target(result, feedback.target_type, str(feedback.target_id))
    if target is None:
        raise HTTPException(404, detail={"code": "TARGET_NOT_FOUND", "message":
                            "Feedback target does not exist", "retryable": False, "details": {}})
    if payload.get("mission_id"):
        payload["mission_stale"] = int(payload.get("field_base_revision") or 0) != int(
            target.get("properties", {}).get("human_revision", 0))
    prior_feedback = storage.list_target_feedback(
        feedback.analysis_id, feedback.target_type, str(feedback.target_id))
    if not prior_feedback:
        payload["baseline_target_snapshot"] = json.loads(json.dumps(target))
    payload["learning_sample"] = build_learning_sample(target, payload)
    feedback_id = storage.save_feedback(payload)
    all_feedback = storage.list_target_feedback(
        feedback.analysis_id, feedback.target_type, str(feedback.target_id))
    revision, state = rebuild_target_from_feedback(target, all_feedback)
    traces = storage.list_gps_traces(
        feedback.analysis_id, str(feedback.target_id), feedback.target_type)
    if traces:
        state = recalculate_target(result, feedback.target_type, str(feedback.target_id), traces)
    layer_name = layer_for_target(feedback.target_type)
    storage.save_layers(feedback.analysis_id, {layer_name: result["layers"][layer_name]})
    return FeedbackAccepted(feedback_id=feedback_id, visibility=feedback.visibility,
                            target_id=str(feedback.target_id), revision=revision,
                            verification_state=state, learning_state=(
                                "pending_independent_review" if payload["learning_sample"]
                                else "not_eligible"),
                            evidence_review_state="pending_independent_review")


def rebuild_reviewed_target(reviewed: dict[str, Any], storage: Repository) -> None:
    analysis_id = UUID(str(reviewed["analysis_id"]))
    analysis = require_analysis(analysis_id, storage)
    result = dict(analysis.get("result") or {})
    result["layers"] = storage.get_layers(analysis_id)
    target_type, target_id = str(reviewed["target_type"]), str(reviewed["target_id"])
    target = find_target(result, target_type, target_id)
    if target is None:
        raise HTTPException(409, detail={"code": "REVIEW_TARGET_MISSING", "message":
                            "Reviewed evidence target no longer exists",
                            "retryable": False, "details": {}})
    feedbacks = storage.list_target_feedback(analysis_id, target_type, target_id)
    rebuild_target_from_feedback(target, feedbacks)
    traces = storage.list_gps_traces(analysis_id, target_id, target_type)
    if traces:
        recalculate_target(result, target_type, target_id, traces)
    layer_name = layer_for_target(target_type)
    storage.save_layers(analysis_id, {layer_name: result["layers"][layer_name]})


@app.post("/v1/field-missions/import", response_model=FieldMissionImportResult)
def import_field_mission(
    mission: FieldMissionImport, storage: Repository = Depends(get_repository),
) -> FieldMissionImportResult:
    try:
        analysis_id, mission_id, mission_metadata = validate_mission_metadata(
            mission.model_dump(mode="python"))
    except (TypeError, ValueError) as error:
        raise HTTPException(422, detail={"code": "INVALID_FIELD_MISSION", "message": str(error),
                            "retryable": False, "details": {}}) from error
    require_analysis(analysis_id, storage)
    results, accepted, duplicates, skipped, failed = [], 0, 0, 0, 0
    for index, feature in enumerate(mission.features):
        try:
            parsed = feedback_from_mission_feature(feature, analysis_id, mission_id)
            if parsed is None:
                skipped += 1
                results.append({"index": index, "status": "skipped_unobserved"})
                continue
            feedback, event_id, observer_id = parsed
            existing = storage.find_feedback_by_client_event(UUID(event_id))
            if existing:
                duplicates += 1
                results.append({"index": index, "client_event_id": event_id, "status": "duplicate",
                                "feedback_id": str(existing["feedback_id"])})
                continue
            outcome = persist_feedback(feedback, storage, {
                "client_event_id": event_id, "mission_id": mission_id, "observer_id": observer_id,
                "source_model_version": mission_metadata.get("source_model_version"),
                "source_processing_version": mission_metadata.get("source_processing_version"),
                "mission_generated_at": mission_metadata.get("generated_at"),
                "field_base_revision": (feature.get("properties") or {}).get("field_base_revision", 0),
            })
            saved = storage.find_feedback_by_client_event(UUID(event_id)) or {}
            accepted += 1
            results.append({"index": index, "client_event_id": event_id, "status": "accepted",
                            "feedback_id": str(outcome.feedback_id), "revision": outcome.revision,
                            "verification_state": outcome.verification_state,
                            "mission_stale": bool(saved.get("mission_stale"))})
        except (HTTPException, TypeError, ValueError) as error:
            failed += 1
            message = error.detail if isinstance(error, HTTPException) else str(error)
            results.append({"index": index, "status": "failed", "message": message})
    return FieldMissionImportResult(
        analysis_id=analysis_id, mission_id=UUID(mission_id), accepted_count=accepted,
        duplicate_count=duplicates, skipped_count=skipped, failed_count=failed, results=results,
    )


@app.get("/v1/learning/review-queue")
@app.get("/v1/evidence/review-queue")
def get_learning_review_queue(
    limit: int = Query(default=100, ge=1, le=500),
    x_scale_review_token: str | None = Header(default=None),
    storage: Repository = Depends(get_repository),
) -> dict[str, Any]:
    require_learning_reviewer(x_scale_review_token)
    items = storage.list_feedback("pending", limit)
    return {"count": len(items), "items": [{
        "feedback_id": item["feedback_id"], "analysis_id": item["analysis_id"],
        "target_type": item["target_type"], "target_id": item["target_id"],
        "observed_at": item.get("observed_at"), "surface_class": item.get("surface_class"),
        "passable_by": item.get("passable_by", []),
        "not_passable_by": item.get("not_passable_by", []),
        "note": item.get("note"), "evidence_urls": item.get("evidence_urls", []),
        "field_location": item.get("field_location"),
        "location_accuracy_m": item.get("location_accuracy_m"),
        "mission_id": item.get("mission_id"), "observer_id": item.get("observer_id"),
        "source_model_version": item.get("source_model_version"),
        "mission_stale": bool(item.get("mission_stale")),
        "learning_sample": item.get("learning_sample"),
    } for item in items]}


@app.post("/v1/learning/reviews/{feedback_id}", response_model=LearningReviewAccepted)
@app.post("/v1/evidence/reviews/{feedback_id}", response_model=LearningReviewAccepted)
def review_learning_feedback(
    feedback_id: UUID, request: LearningReviewCreate,
    x_scale_review_token: str | None = Header(default=None),
    storage: Repository = Depends(get_repository),
) -> LearningReviewAccepted:
    require_learning_reviewer(x_scale_review_token)
    source = storage.get_feedback(feedback_id)
    if source and source.get("observer_id") and (
        str(source["observer_id"]).strip().casefold() == request.reviewer_id.strip().casefold()
    ):
        raise HTTPException(409, detail={"code": "REVIEWER_NOT_INDEPENDENT", "message":
                            "The field observer cannot independently review the same observation",
                            "retryable": False, "details": {}})
    if request.decision == "approve" and source:
        source_analysis_id = UUID(str(source["analysis_id"]))
        source_analysis = require_analysis(source_analysis_id, storage)
        source_result = dict(source_analysis.get("result") or {})
        source_result["layers"] = storage.get_layers(source_analysis_id)
        current_target = find_target(source_result, str(source["target_type"]), str(source["target_id"]))
        if current_target and feedback_conflicts_with_target(current_target, source):
            raise HTTPException(409, detail={"code": "EVIDENCE_CONFLICT_REQUIRES_ADJUDICATION",
                                "message": "Conflicting evidence cannot replace an approved canonical state",
                                "retryable": False, "details": {}})
    item = storage.review_feedback(feedback_id, request.decision, request.reviewer_id, request.note)
    if item is None:
        raise HTTPException(409, detail={"code": "LEARNING_REVIEW_CONFLICT", "message":
                            "Feedback is missing or has already been reviewed",
                            "retryable": False, "details": {}})
    reviewed = storage.get_feedback(feedback_id) or item
    rebuild_reviewed_target(reviewed, storage)
    return LearningReviewAccepted(feedback_id=feedback_id, review_state=item["review_state"],
                                  reviewed_by=request.reviewer_id)


@app.post("/v1/evidence/conflicts/{feedback_id}",
          response_model=EvidenceConflictResolutionAccepted)
def resolve_evidence_conflict(
    feedback_id: UUID, request: EvidenceConflictResolutionCreate,
    x_scale_review_token: str | None = Header(default=None),
    storage: Repository = Depends(get_repository),
) -> EvidenceConflictResolutionAccepted:
    require_learning_reviewer(x_scale_review_token)
    source = storage.get_feedback(feedback_id)
    if not source or source.get("review_state") != "pending":
        raise HTTPException(409, detail={"code": "EVIDENCE_CONFLICT_NOT_PENDING", "message":
                            "Evidence is missing or no longer pending",
                            "retryable": False, "details": {}})
    if source.get("observer_id") and (
        str(source["observer_id"]).strip().casefold() == request.reviewer_id.strip().casefold()
    ):
        raise HTTPException(409, detail={"code": "REVIEWER_NOT_INDEPENDENT", "message":
                            "The field observer cannot adjudicate the same observation",
                            "retryable": False, "details": {}})
    analysis_id = UUID(str(source["analysis_id"]))
    analysis = require_analysis(analysis_id, storage)
    result = dict(analysis.get("result") or {})
    result["layers"] = storage.get_layers(analysis_id)
    target = find_target(result, str(source["target_type"]), str(source["target_id"]))
    if not target or not feedback_conflicts_with_target(target, source):
        raise HTTPException(409, detail={"code": "EVIDENCE_CONFLICT_NOT_FOUND", "message":
                            "The pending evidence does not conflict with the canonical state",
                            "retryable": False, "details": {}})
    accepted_new = request.decision == "accept_new"
    resolved = storage.resolve_evidence_conflict(
        feedback_id, accepted_new, request.reviewer_id, request.note)
    if not resolved:
        raise HTTPException(409, detail={"code": "EVIDENCE_ADJUDICATION_CONFLICT", "message":
                            "Evidence changed while it was being adjudicated",
                            "retryable": True, "details": {}})
    reviewed = storage.get_feedback(feedback_id) or source
    rebuild_reviewed_target(reviewed, storage)
    return EvidenceConflictResolutionAccepted(
        feedback_id=feedback_id,
        resolution="accepted_new" if accepted_new else "kept_canonical",
        review_state="approved" if accepted_new else "rejected",
        reviewed_by=request.reviewer_id,
    )


@app.get("/v1/learning/labels.csv")
def export_learning_labels(
    x_scale_review_token: str | None = Header(default=None),
    storage: Repository = Depends(get_repository),
) -> Response:
    require_learning_reviewer(x_scale_review_token)
    items = storage.list_feedback("approved", 100_000)
    return Response(approved_learning_csv(items), media_type="text/csv", headers={
        "Content-Disposition": "attachment; filename=yangshi-reviewed-labels.csv",
        "Cache-Control": "private, no-store",
    })


@app.get("/v1/learning/readiness")
def get_learning_readiness(
    x_scale_review_token: str | None = Header(default=None),
    storage: Repository = Depends(get_repository),
) -> dict[str, Any]:
    require_learning_reviewer(x_scale_review_token)
    approved = storage.list_feedback("approved", 100_000)
    readiness = learning_readiness(approved)
    readiness["pending_evidence_count"] = len(storage.list_feedback("pending", 100_000))
    readiness["rejected_evidence_count"] = len(storage.list_feedback("rejected", 100_000))
    return readiness


@app.post("/v1/learning/training-jobs", response_model=TrainingJobView, status_code=202)
def create_training_job(
    request: TrainingJobCreate,
    x_scale_review_token: str | None = Header(default=None),
    storage: Repository = Depends(get_repository),
) -> dict[str, Any]:
    require_learning_reviewer(x_scale_review_token)
    readiness = learning_readiness(storage.list_feedback("approved", 100_000))
    if not readiness["production_training_ready"]:
        raise HTTPException(409, detail={"code": "TRAINING_DATA_NOT_READY", "message":
                            "Approved labels do not satisfy production training gates",
                            "retryable": False, "details": readiness})
    return storage.create_training_job(request.version, request.requested_by)


@app.get("/v1/learning/models")
def list_learning_models(
    x_scale_review_token: str | None = Header(default=None),
) -> list[dict[str, Any]]:
    require_learning_reviewer(x_scale_review_token)
    return [{"version": item["version"], "active": item["active"],
             "trained_at": item.get("trained_at"), "metrics": item.get("metrics", {}),
             "training_data_sha256": item.get("training_data_sha256")}
            for item in list_candidates(settings.learning_model_registry)]


@app.post("/v1/learning/models/{version}/activate",
          response_model=TrainingJobView, status_code=202)
def activate_learning_model(
    version: str,
    request: ModelActivationCreate,
    x_scale_review_token: str | None = Header(default=None),
    storage: Repository = Depends(get_repository),
) -> dict[str, Any]:
    require_learning_reviewer(x_scale_review_token)
    try:
        inspect_activation_target(settings.learning_model_registry, version)
    except ValueError as error:
        raise HTTPException(404, detail={"code": "MODEL_CANDIDATE_NOT_FOUND", "message":
                            str(error), "retryable": False, "details": {}}) from error
    active = active_version(settings.learning_model_registry) or "baseline_rules_v1.1"
    if active == version:
        raise HTTPException(409, detail={"code": "MODEL_ALREADY_ACTIVE", "message":
                            "The requested model is already active", "retryable": False,
                            "details": {}})
    return storage.create_model_activation(version, request.requested_by, request.reason)


@app.get("/v1/learning/training-jobs", response_model=list[TrainingJobView])
def list_training_jobs(
    limit: int = Query(default=20, ge=1, le=100),
    x_scale_review_token: str | None = Header(default=None),
    storage: Repository = Depends(get_repository),
) -> list[dict[str, Any]]:
    require_learning_reviewer(x_scale_review_token)
    return storage.list_training_jobs(limit)


@app.get("/v1/learning/training-jobs/{training_job_id}", response_model=TrainingJobView)
def get_training_job(
    training_job_id: UUID,
    x_scale_review_token: str | None = Header(default=None),
    storage: Repository = Depends(get_repository),
) -> dict[str, Any]:
    require_learning_reviewer(x_scale_review_token)
    item = storage.get_training_job(training_job_id)
    if item is None:
        raise HTTPException(404, detail={"code": "TRAINING_JOB_NOT_FOUND", "message":
                            "Model training job does not exist", "retryable": False,
                            "details": {}})
    return item


@app.post("/v1/gps-traces", response_model=GpsTraceAccepted, status_code=202)
def create_gps_trace(
    trace: GpsTraceCreate, storage: Repository = Depends(get_repository)
) -> GpsTraceAccepted:
    item = require_analysis(trace.analysis_id, storage)
    result = item.get("result") or {}
    result["layers"] = storage.get_layers(trace.analysis_id)
    target = find_target(result, trace.target_type, trace.target_id)
    if target is None:
        raise HTTPException(404, detail={"code": "TARGET_NOT_FOUND", "message":
                            "GPS verification target does not exist", "retryable": False, "details": {}})
    mean_distance, coverage = match_trace(trace.geometry, target["geometry"])
    existing = storage.list_gps_traces(trace.analysis_id, trace.target_id, trace.target_type)
    payload = trace.model_dump(mode="python") | {
        "mean_distance_m": mean_distance, "coverage": coverage,
    }
    support_count = independent_support_count(existing + [payload])
    state = verification_state(mean_distance, coverage, support_count)
    payload["verification_state"] = state
    trace_id = storage.save_gps_trace(payload)
    traces = existing + [payload]
    recalculate_target(result, trace.target_type, trace.target_id, traces)
    layer_name = layer_for_target(trace.target_type)
    storage.save_layers(trace.analysis_id, {layer_name: result["layers"][layer_name]})
    return GpsTraceAccepted(trace_id=trace_id, verification_state=state,
                            mean_distance_m=round(mean_distance, 2), coverage=round(coverage, 3))


@app.delete("/v1/gps-traces/{trace_id}")
def revoke_gps_trace(
    trace_id: UUID, storage: Repository = Depends(get_repository)
) -> dict[str, Any]:
    revoked = storage.revoke_gps_trace(trace_id)
    if revoked is None:
        raise HTTPException(404, detail={"code": "TRACE_NOT_FOUND", "message":
                            "GPS trace does not exist or is already revoked", "retryable": False, "details": {}})
    analysis_id = UUID(str(revoked["analysis_id"]))
    item = require_analysis(analysis_id, storage)
    result = item.get("result") or {}
    result["layers"] = storage.get_layers(analysis_id)
    traces = storage.list_gps_traces(
        analysis_id, revoked["target_id"], revoked["target_type"])
    state = recalculate_target(result, revoked["target_type"], revoked["target_id"], traces)
    layer_name = layer_for_target(revoked["target_type"])
    storage.save_layers(analysis_id, {layer_name: result["layers"][layer_name]})
    return {"trace_id": str(trace_id), "revoked": True, "verification_state": state}
