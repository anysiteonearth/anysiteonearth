from datetime import date, datetime, timedelta, timezone
from enum import Enum
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, Field, model_validator


class AnalysisStatus(str, Enum):
    queued = "queued"
    acquiring = "acquiring"
    processing = "processing"
    inferencing = "inferencing"
    completed = "completed"
    failed = "failed"


class Activity(str, Enum):
    hiking = "hiking"
    gravel_bike = "gravel_bike"
    passenger_car = "passenger_car"
    four_wheel_drive = "four_wheel_drive"


class AnalysisProduct(str, Enum):
    road_scores = "road_scores"
    candidate_corridors = "candidate_corridors"
    scenic_loops = "scenic_loops"


class CandidateMode(str, Enum):
    conservative = "conservative"
    exploratory = "exploratory"


class RoutePreferences(BaseModel):
    activities: list[Activity] = Field(
        default_factory=lambda: [Activity.hiking, Activity.gravel_bike], min_length=1
    )
    min_distance_km: float = Field(default=8, ge=1, le=100)
    max_distance_km: float = Field(default=25, ge=1, le=150)
    max_slope: float = Field(default=0.35, ge=0.02, le=1)
    allow_inferred: bool = True

    @model_validator(mode="after")
    def ordered(self) -> "RoutePreferences":
        if self.min_distance_km >= self.max_distance_km:
            raise ValueError("route_preferences min_distance_km must be below max_distance_km")
        return self


class BBox(BaseModel):
    west: float = Field(ge=-180, le=180)
    south: float = Field(ge=-90, le=90)
    east: float = Field(ge=-180, le=180)
    north: float = Field(ge=-90, le=90)

    @model_validator(mode="after")
    def ordered(self) -> "BBox":
        if self.west >= self.east or self.south >= self.north:
            raise ValueError("bbox must satisfy west < east and south < north")
        return self


class TimeWindow(BaseModel):
    start: date = Field(default_factory=lambda: date.today() - timedelta(days=180))
    end: date = Field(default_factory=date.today)

    @model_validator(mode="after")
    def ordered(self) -> "TimeWindow":
        if self.start >= self.end:
            raise ValueError("time_window.start must be before end")
        if (self.end - self.start).days > 730:
            raise ValueError("time window cannot exceed 730 days")
        return self


class AnalysisCreate(BaseModel):
    bbox: BBox
    activities: list[Activity] = Field(default_factory=lambda: list(Activity), min_length=1)
    time_window: TimeWindow = Field(default_factory=TimeWindow)
    model_version: str | None = None
    products: list[AnalysisProduct] = Field(default_factory=lambda: list(AnalysisProduct))
    candidate_mode: CandidateMode = CandidateMode.exploratory
    route_preferences: RoutePreferences = Field(default_factory=RoutePreferences)


class AnalysisAccepted(BaseModel):
    analysis_id: UUID
    status: AnalysisStatus
    stage: str


class ErrorBody(BaseModel):
    code: str
    message: str
    retryable: bool = False
    details: dict[str, Any] = Field(default_factory=dict)


class AnalysisView(AnalysisAccepted):
    progress: int = Field(ge=0, le=100)
    created_at: datetime
    updated_at: datetime
    error: ErrorBody | None = None


class Evidence(BaseModel):
    source: str
    observed_at: str | None = None
    native_resolution_m: float | None = None
    license: str
    quality: float = Field(ge=0, le=1)


class FeedbackCreate(BaseModel):
    analysis_id: UUID
    segment_id: str | None = None
    target_type: Literal["road_segment", "candidate_corridor", "scenic_loop"] = "road_segment"
    target_id: str | None = None
    exists: bool | None = None
    surface_class: str | None = None
    passable_by: list[Activity] = Field(default_factory=list)
    not_passable_by: list[Activity] = Field(default_factory=list)
    obstacle: str | None = Field(default=None, max_length=500)
    correction_geometry: dict[str, Any] | None = None
    note: str | None = Field(default=None, max_length=1000)
    evidence_urls: list[str] = Field(default_factory=list, max_length=8)
    field_location: dict[str, Any] | None = None
    location_accuracy_m: float | None = Field(default=None, ge=0, le=10_000)
    observed_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    gps_trace_summary: dict[str, Any] | None = None
    visibility: Literal["private", "public"] = "private"

    @model_validator(mode="after")
    def target_present(self) -> "FeedbackCreate":
        if not (self.target_id or self.segment_id):
            raise ValueError("target_id or segment_id is required")
        if self.target_id is None:
            self.target_id = self.segment_id
        if set(self.passable_by) & set(self.not_passable_by):
            raise ValueError("an activity cannot be both passable and not passable")
        if self.field_location is not None:
            if self.field_location.get("type") != "Point":
                raise ValueError("field_location must be a GeoJSON Point")
            coordinates = self.field_location.get("coordinates") or []
            if len(coordinates) < 2 or not (-180 <= float(coordinates[0]) <= 180) or not (
                -90 <= float(coordinates[1]) <= 90
            ):
                raise ValueError("field_location coordinates are invalid")
        if self.correction_geometry is not None:
            if self.correction_geometry.get("type") != "LineString":
                raise ValueError("correction_geometry must be a GeoJSON LineString")
            coordinates = self.correction_geometry.get("coordinates") or []
            if not 2 <= len(coordinates) <= 20_000:
                raise ValueError("corrected geometry must contain 2 to 20,000 points")
            if any(not isinstance(point, list) or len(point) < 2 for point in coordinates):
                raise ValueError("corrected geometry coordinates are invalid")
        return self


class FieldMissionImport(BaseModel):
    type: Literal["FeatureCollection"]
    features: list[dict[str, Any]] = Field(min_length=1, max_length=250)
    metadata: dict[str, Any]


class FieldMissionImportResult(BaseModel):
    analysis_id: UUID
    mission_id: UUID
    accepted_count: int
    duplicate_count: int
    skipped_count: int
    failed_count: int
    results: list[dict[str, Any]]


class GpsTraceCreate(BaseModel):
    analysis_id: UUID
    target_type: Literal["road_segment", "candidate_corridor", "scenic_loop"] = "candidate_corridor"
    target_id: str
    geometry: dict[str, Any]
    observed_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    observer_id: str | None = Field(default=None, max_length=200)
    visibility: Literal["private", "public"] = "private"

    @model_validator(mode="after")
    def valid_geometry(self) -> "GpsTraceCreate":
        if self.geometry.get("type") != "LineString":
            raise ValueError("GPS geometry must be a GeoJSON LineString")
        coordinates = self.geometry.get("coordinates") or []
        if not 2 <= len(coordinates) <= 20_000:
            raise ValueError("GPS trace must contain 2 to 20,000 points")
        if any(not isinstance(point, list) or len(point) < 2 for point in coordinates):
            raise ValueError("GPS coordinates are invalid")
        return self


class GpsTraceAccepted(BaseModel):
    trace_id: UUID
    verification_state: Literal["unmatched", "gps_supported", "verified"]
    mean_distance_m: float | None = None
    coverage: float = 0


class FeedbackAccepted(BaseModel):
    feedback_id: UUID
    visibility: Literal["private", "public"]
    target_id: str
    revision: int
    verification_state: str
    learning_state: Literal["pending_independent_review", "not_eligible"]
    evidence_review_state: Literal["pending_independent_review"] = "pending_independent_review"


class LearningReviewCreate(BaseModel):
    decision: Literal["approve", "reject"]
    reviewer_id: str = Field(min_length=2, max_length=200)
    note: str | None = Field(default=None, max_length=1000)


class LearningReviewAccepted(BaseModel):
    feedback_id: UUID
    review_state: Literal["approved", "rejected"]
    reviewed_by: str


class TrainingJobCreate(BaseModel):
    version: str = Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9._-]{1,79}$")
    requested_by: str = Field(min_length=2, max_length=200)


class ModelActivationCreate(BaseModel):
    requested_by: str = Field(min_length=2, max_length=200)
    reason: str = Field(min_length=3, max_length=1000)


class TrainingJobView(BaseModel):
    training_job_id: UUID
    version: str
    requested_by: str
    operation: Literal["train", "activate"] = "train"
    reason: str | None = None
    previous_version: str | None = None
    status: AnalysisStatus
    stage: str
    progress: int = Field(ge=0, le=100)
    created_at: datetime
    updated_at: datetime
    metrics: dict[str, Any] | None = None
    error: ErrorBody | None = None


class EvidenceConflictResolutionCreate(BaseModel):
    decision: Literal["keep_canonical", "accept_new"]
    reviewer_id: str = Field(min_length=2, max_length=200)
    note: str = Field(min_length=3, max_length=1000)


class EvidenceConflictResolutionAccepted(BaseModel):
    feedback_id: UUID
    resolution: Literal["kept_canonical", "accepted_new"]
    review_state: Literal["approved", "rejected"]
    reviewed_by: str


class ModelInfo(BaseModel):
    version: str
    production: bool
    kind: str
    training_data_version: str
    applicable_region: str
    limitations: list[str]


class TwinScenario(str, Enum):
    clear = "clear"
    after_rain = "after_rain"
    mist = "mist"


class TwinCamera(str, Enum):
    aerial = "aerial"
    follow = "follow"


class TwinCreate(BaseModel):
    analysis_id: UUID
    route_id: str | None = None
    route_geometry: dict[str, Any] | None = None
    departure_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    average_speed_kmh: float = Field(default=14, ge=4, le=45)
    scenario: TwinScenario = TwinScenario.clear
    camera_modes: list[TwinCamera] = Field(
        default_factory=lambda: [TwinCamera.aerial, TwinCamera.follow], min_length=1
    )
    export_1080p: bool = True

    @model_validator(mode="after")
    def route_source(self) -> "TwinCreate":
        if bool(self.route_id) == bool(self.route_geometry):
            raise ValueError("exactly one of route_id or route_geometry is required")
        if self.route_geometry:
            if self.route_geometry.get("type") != "LineString":
                raise ValueError("route_geometry must be a GeoJSON LineString")
            coordinates = self.route_geometry.get("coordinates") or []
            if not 2 <= len(coordinates) <= 20_000:
                raise ValueError("route_geometry must contain 2 to 20,000 points")
        return self


class TwinAccepted(BaseModel):
    twin_id: UUID
    status: AnalysisStatus
    stage: str


class TwinView(TwinAccepted):
    progress: int = Field(ge=0, le=100)
    created_at: datetime
    updated_at: datetime
    error: ErrorBody | None = None
    result: dict[str, Any] | None = None


class SceneQuality(str, Enum):
    draft = "draft"
    standard = "standard"
    high = "high"


class SceneCreate(BaseModel):
    bbox: BBox
    seed: int = Field(default=8, ge=0, le=2_147_483_647)
    season: Literal["winter", "spring", "summer", "autumn"] = "summer"
    quality: SceneQuality = SceneQuality.standard
    archetype: Literal["south_china_rural"] = "south_china_rural"


class SceneAccepted(BaseModel):
    scene_id: UUID
    status: AnalysisStatus
    stage: str
    view_token: str
    edit_token: str


class SceneView(BaseModel):
    scene_id: UUID
    status: AnalysisStatus
    stage: str
    progress: int = Field(ge=0, le=100)
    current_revision: int = Field(ge=0)
    created_at: datetime
    updated_at: datetime
    error: ErrorBody | None = None


class SceneOperation(BaseModel):
    type: Literal[
        "transform_group", "set_visibility", "delete_selection",
        "set_splat_properties", "replace_archetype", "set_environment",
    ]
    target_ids: list[str] = Field(default_factory=list, max_length=5000)
    payload: dict[str, Any] = Field(default_factory=dict)


class SceneRevisionCreate(BaseModel):
    base_revision: int = Field(ge=0)
    operations: list[SceneOperation] = Field(min_length=1, max_length=250)


class SceneRevisionAccepted(BaseModel):
    scene_id: UUID
    revision: int
    manifest: dict[str, Any]


class SceneAiEditCreate(BaseModel):
    base_revision: int = Field(ge=0)
    prompt: str = Field(min_length=3, max_length=1000)
    edit_type: Literal[
        "repaint_appearance", "replace_vegetation", "replace_building_style", "change_season"
    ]
    target_ids: list[str] = Field(min_length=1, max_length=1000)


class Coordinates(BaseModel):
    lat: float = Field(ge=-90, le=90)
    lng: float = Field(ge=-180, le=180)


class SceneCaptureCreate(BaseModel):
    filename: str = Field(min_length=1, max_length=240)
    content_type: Literal["video/mp4", "application/zip"]
    size_bytes: int = Field(gt=0, le=5_000_000_000)
    gps_hint: Coordinates | None = None


class SceneJobAccepted(BaseModel):
    job_id: UUID
    scene_id: UUID
    status: AnalysisStatus
    stage: str
    upload_url: str | None = None
