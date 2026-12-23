from contextlib import asynccontextmanager
import gzip
import logging
import json
import re
from threading import Event, Thread
from typing import Any, Literal
from uuid import UUID

import httpx
from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, Response

from .config import settings
from .exports import FORMATS, SiteExport
from .geo import validate_bbox_size
from .plan import SitePlan
from .schemas import (
    AnalysisAccepted,
    AnalysisCreate,
    AnalysisStatus,
    AnalysisView,
    FeedbackAccepted,
    FeedbackCreate,
    GpsTraceAccepted,
    GpsTraceCreate,
    ModelInfo,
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
)
from .tiles import TileRenderer
from .verification import (
    find_target, independent_support_count, layer_for_target, match_trace, recalculate_target,
    verification_state,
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
app = FastAPI(title="Anysite Scale", version="1.7.0", lifespan=lifespan)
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
    return JSONResponse(
        status_code=422,
        content={
            "code": "VALIDATION_ERROR",
            "message": "Request validation failed",
            "retryable": False,
            "details": {"errors": [{key: value for key, value in item.items() if key != "ctx"}
                                   for item in error.errors()]},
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
    return {"status": "ok", "version": "1.7.0"}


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
    if any(operation["target_ids"] for operation in operations):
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
def get_scene_asset(scene_id: UUID, asset_name: str, request: Request,
                    view_token: str = Query(min_length=16),
                    storage: Repository = Depends(get_repository)) -> Response:
    require_scene(scene_id, storage)
    require_scene_token(scene_id, view_token, storage)
    allowed = asset_name in {
        "scene.json", "scene.ply", "site.json", "imagery.png"} or (
        asset_name.startswith("scene-r") and asset_name.endswith((".json", ".ply")) and
        asset_name[7:asset_name.rfind(".")].isdigit())
    if not allowed:
        raise HTTPException(404, detail={"code": "SCENE_ASSET_NOT_FOUND",
            "message": "Scene asset does not exist", "retryable": False, "details": {}})
    path = settings.scene_asset_dir / str(scene_id) / asset_name
    if not path.exists():
        raise HTTPException(404, detail={"code": "SCENE_ASSET_NOT_FOUND",
            "message": "Scene asset is not available", "retryable": False, "details": {}})
    if asset_name.endswith(".png"):
        return FileResponse(path, media_type="image/png")
    media_type = "application/json" if asset_name.endswith(".json") else "application/octet-stream"
    # A standard scene shrinks to about a sixth of its size.
    if accepts_gzip(request.headers.get("accept-encoding", "")):
        return Response(gzip.compress(path.read_bytes(), compresslevel=6), media_type=media_type,
                        headers={"Content-Encoding": "gzip", "Vary": "Accept-Encoding",
                                 "Content-Disposition": f'inline; filename="{asset_name}"'})
    return FileResponse(path, media_type=media_type, filename=asset_name,
                        content_disposition_type="inline", headers={"Vary": "Accept-Encoding"})


@app.get("/v1/scenes/{scene_id}/exports/{format_name}")
def export_scene(scene_id: UUID, format_name: Literal["geojson", "glb", "dxf"],
                 view_token: str = Query(min_length=16),
                 scheme: str | None = Query(default=None, max_length=120),
                 storage: Repository = Depends(get_repository)) -> Response:
    """Site geometry with the saved height corrections and, on request, one massing scheme."""
    item = require_scene(scene_id, storage)
    require_scene_token(scene_id, view_token, storage)
    path = settings.scene_asset_dir / str(scene_id) / "site.json"
    if item["status"] != AnalysisStatus.completed.value or not path.exists():
        raise HTTPException(409, detail={"code": "SCENE_EXPORT_UNAVAILABLE",
            "message": "This scene has no site file; generate it again to export",
            "retryable": False, "details": {}})
    plan = SitePlan.model_validate(item["result"]["manifest"].get("plan") or {})
    if scheme and scheme not in {entry.id for entry in plan.schemes}:
        raise HTTPException(404, detail={"code": "SCHEME_NOT_FOUND",
            "message": "The scheme is not part of the saved plan", "retryable": False, "details": {}})
    media_type, render = FORMATS[format_name]
    content = render(SiteExport(json.loads(path.read_text(encoding="utf-8")), plan, scheme))
    return Response(content, media_type=media_type, headers={
        "Content-Disposition": f'attachment; filename="site-{str(scene_id)[:8]}.{format_name}"'})


def accepts_gzip(header: str) -> bool:
    for item in header.lower().split(","):
        name, *params = (part.strip() for part in item.split(";"))
        if name == "gzip":
            return not any(re.fullmatch(r"q=0(\.0*)?", param) for param in params)
    return False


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
    return [
        ModelInfo(
            version="scale_v1.2",
            production=True,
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


@app.post("/v1/feedback", response_model=FeedbackAccepted, status_code=202)
def create_feedback(
    feedback: FeedbackCreate, storage: Repository = Depends(get_repository)
) -> FeedbackAccepted:
    item = require_analysis(feedback.analysis_id, storage)
    feedback_id = storage.save_feedback(feedback.model_dump(mode="json"))
    if feedback.target_type == "candidate_corridor" and feedback.exists is not None:
        result = item.get("result") or {}
        result["layers"] = storage.get_layers(feedback.analysis_id)
        target = find_target(result, feedback.target_type, str(feedback.target_id))
        if target:
            properties = target["properties"]
            if feedback.exists:
                properties["verification_state"] = "verified"
                properties["observation_state"] = "verified"
                properties["navigable"] = True
                properties["confidence"] = max(0.9, float(properties.get("confidence", 0)))
            else:
                properties["verification_state"] = "rejected"
                properties["navigable"] = False
                properties["confidence"] = 0
            storage.save_layers(feedback.analysis_id, {"candidate_corridors": result["layers"]["candidate_corridors"]})
    return FeedbackAccepted(feedback_id=feedback_id, visibility=feedback.visibility)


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
    existing = storage.list_gps_traces(trace.analysis_id, trace.target_id)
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
    traces = storage.list_gps_traces(analysis_id, revoked["target_id"])
    state = recalculate_target(result, revoked["target_type"], revoked["target_id"], traces)
    layer_name = layer_for_target(revoked["target_type"])
    storage.save_layers(analysis_id, {layer_name: result["layers"][layer_name]})
    return {"trace_id": str(trace_id), "revoked": True, "verification_state": state}
