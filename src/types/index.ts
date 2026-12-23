export interface Coordinates {
  lat: number;
  lng: number;
}

export interface Region {
  north: number;
  south: number;
  east: number;
  west: number;
}

export interface SatelliteImageData {
  url: string;
  date: string;
  cloudCoverage: number;
  bounds: Region;
}

/** One OSM building footprint, already projected into Three.js local space. */
export interface BuildingFeature {
  id: string;
  /** Polygon vertices in scene coords. Scene is 10×10 units = extentKm×extentKm km. */
  footprint: Array<{ x: number; z: number }>;
  /** Height in Three.js units. */
  height: number;
  floors: number;
}

export interface Scene3DData {
  heightMap: number[][];
  textureUrl: string;
  dimensions: {
    width: number;
    height: number;
  };
  buildings?: BuildingFeature[];
  /** Side length of the scene in km (default 1). 1 Three.js unit = extentKm/10 km. */
  extentKm?: number;
}

export type ScaleActivity =
  | 'hiking'
  | 'gravel_bike'
  | 'passenger_car'
  | 'four_wheel_drive';

export type ScaleAnalysisStatus =
  | 'queued'
  | 'acquiring'
  | 'processing'
  | 'inferencing'
  | 'completed'
  | 'failed';

export interface ScaleEvidence {
  source: string;
  observed_at?: string | null;
  native_resolution_m?: number | null;
  license: string;
  quality: number;
  feedback_id?: string;
}

export interface ScaleHumanObservation {
  feedback_id: string;
  revision: number;
  observed_at: string;
  visibility: 'private' | 'public';
  exists?: boolean | null;
  surface_class?: string | null;
  passable_by: ScaleActivity[];
  not_passable_by: ScaleActivity[];
  obstacle?: string | null;
  note?: string | null;
  evidence_urls: string[];
  geometry_corrected: boolean;
  privacy: string;
  field_location?: GeoJSON.Point | null;
  location_accuracy_m?: number | null;
  location_recorded: boolean;
  review_state?: 'pending' | 'approved' | 'rejected';
  reviewed_by?: string | null;
}

export interface ScaleEvidenceLedgerSummary {
  approved_count: number;
  pending_count: number;
  rejected_count: number;
  conflict_count?: number;
  canonical_source: 'model' | 'pending_human_evidence' | 'approved_human_evidence';
}

export interface ScaleTargetHistoryEvent {
  kind: 'model' | 'human_observation' | 'gps_aggregate';
  event_id: string;
  observed_at?: string | null;
  state: string;
  source: string;
  exists?: boolean | null;
  surface_class?: string | null;
  passable_by?: ScaleActivity[];
  not_passable_by?: ScaleActivity[];
  geometry_corrected?: boolean;
  location_recorded?: boolean;
  obstacle_recorded?: boolean;
  attachment_count?: number;
  learning_eligible?: boolean;
  independently_reviewed?: boolean;
  independent_support_count?: number;
  mean_distance_m?: number | null;
  mean_coverage?: number;
  privacy?: string;
}

export interface ScaleTargetHistory {
  target_id: string;
  world_revision: string;
  ledger_version: string;
  verification_state: string;
  canonical_source: string;
  summary: ScaleEvidenceLedgerSummary;
  events: ScaleTargetHistoryEvent[];
}

export interface ScaleRoadProperties {
  segment_id: string;
  source_highway: string;
  surface_class: string;
  grade_mean: number | null;
  grade_max: number | null;
  ruggedness: number | null;
  dem_sample_fraction?: number | null;
  ndvi: number | null;
  ndwi: number | null;
  bare_soil_index: number | null;
  wetness_risk: number;
  continuity_score: number;
  hiking_score: number;
  gravel_bike_score: number;
  passenger_car_score: number;
  four_wheel_drive_score: number;
  confidence: number;
  observation_state: 'observed' | 'inferred_unverified' | 'human_supported' | 'human_disputed' |
    'evidence_conflict' | 'verified' | 'rejected';
  model_version: string;
  navigable: boolean;
  explanations: string[];
  evidence: ScaleEvidence[];
  human_revision?: number;
  human_observations?: ScaleHumanObservation[];
  human_passable_by?: ScaleActivity[];
  human_not_passable_by?: ScaleActivity[];
  human_obstacle?: string | null;
  model_geometry?: GeoJSON.Geometry;
  human_verification_state?: string | null;
  evidence_ledger_summary?: ScaleEvidenceLedgerSummary;
  pending_evidence_count?: number;
  rejected_evidence_count?: number;
}

export interface ScaleContextFeature {
  type: 'Feature';
  id: string;
  geometry: GeoJSON.Geometry;
  properties: {
    feature_kind: 'aoi' | 'place' | 'building' | 'water' | 'waterway';
    name?: string | null;
    osm_tags?: Record<string, string>;
  };
}

export interface ScaleFeature {
  type: 'Feature';
  id: string;
  geometry: {
    type: 'LineString';
    coordinates: number[][];
  };
  properties: ScaleRoadProperties;
}

export interface ScaleFeatureCollection {
  type: 'FeatureCollection';
  features: ScaleFeature[];
  metadata: {
    generated_at: string;
    model_version: string;
    crs: string;
    analysis_scale_m: number;
    activities: ScaleActivity[];
    warnings: Array<{ code: string; message: string; retryable: boolean }>;
    context_features?: ScaleContextFeature[];
    data_coverage?: {
      road_segments: number;
      sentinel_valid_segments: number;
      dem_valid_segments: number;
      sentinel_scene_dates: string[];
    };
    limitations: string[];
  };
  layers?: {
    roads?: ScaleGeoJsonLayer<ScaleRoadProperties>;
    candidate_corridors?: ScaleGeoJsonLayer<ScaleCandidateProperties>;
    scenic_loops?: ScaleGeoJsonLayer<ScaleRouteProperties>;
    places?: ScaleGeoJsonLayer<Record<string, unknown>>;
    contours?: ScaleGeoJsonLayer<Record<string, unknown>>;
    landcover?: ScaleGeoJsonLayer<Record<string, unknown>>;
    seasonal_spectral?: {
      type: 'RasterLayerDescriptor';
      seasons: ScaleSeason[];
      indices: string[];
      tile_template: string;
    };
  };
}

export type ScaleLearningTasks = ScaleGeoJsonLayer<ScaleRoadProperties & {
  learning_priority: number;
  learning_reasons: string[];
  learning_activity: ScaleActivity;
}> & { metadata: { activity: ScaleActivity; strategy: string; eligible_count: number;
  selected_count: number } };

export type ScaleSeason = 'winter' | 'spring' | 'summer' | 'autumn';

export interface ScaleCandidateProperties {
  candidate_type: 'field_edge' | 'riparian' | 'forest_gap';
  confidence: number;
  verification_state: 'inferred_unverified' | 'human_supported' | 'human_disputed' |
    'evidence_conflict' | 'gps_supported' | 'verified' | 'rejected';
  observation_state: 'inferred_unverified' | 'human_supported' | 'human_disputed' |
    'evidence_conflict' | 'verified' | 'rejected';
  navigable: boolean;
  seasonal_stability: number;
  slope_max: number | null;
  length_m: number;
  generation_method: string;
  connected_to: string[];
  gap_distance_m?: number | null;
  limitations: string[];
  evidence: ScaleEvidence[];
  human_revision?: number;
  human_observations?: ScaleHumanObservation[];
  human_passable_by?: ScaleActivity[];
  human_not_passable_by?: ScaleActivity[];
  human_obstacle?: string | null;
  model_geometry?: GeoJSON.Geometry;
  human_verification_state?: string | null;
  evidence_ledger_summary?: ScaleEvidenceLedgerSummary;
  pending_evidence_count?: number;
  rejected_evidence_count?: number;
}

export interface ScaleRouteProperties {
  route_type: 'verified_route' | 'exploratory_route';
  route_shape: 'loop' | 'out_and_back';
  activity: ScaleActivity;
  distance_km: number;
  ascent_m: number | null;
  estimated_minutes: number;
  scenic_score: number;
  risk_score: number;
  inferred_share: number;
  inferred_distance_m: number;
  navigable: boolean;
  observation_state: 'observed' | 'inferred_unverified' | 'human_supported' | 'human_disputed' |
    'evidence_conflict' | 'verified' | 'rejected';
  explanations: string[];
  evidence: ScaleEvidence[];
  human_revision?: number;
  human_observations?: ScaleHumanObservation[];
  human_verification_state?: string | null;
  evidence_ledger_summary?: ScaleEvidenceLedgerSummary;
  pending_evidence_count?: number;
  rejected_evidence_count?: number;
}

export interface ScaleGeoJsonLayer<T> {
  type: 'FeatureCollection';
  features: Array<{
    type: 'Feature';
    id: string;
    geometry: GeoJSON.Geometry;
    properties: T;
  }>;
}

export type ScaleAnyFeature =
  | ScaleFeature
  | ScaleGeoJsonLayer<ScaleCandidateProperties>['features'][number]
  | ScaleGeoJsonLayer<ScaleRouteProperties>['features'][number];

export type TwinScenario = 'clear' | 'after_rain' | 'mist';
export type TwinCameraMode = 'aerial' | 'follow';

export interface TripTwinKeyframe {
  index: number;
  fraction: number;
  position: [number, number, number];
  eta: string;
  speed_kmh: number;
  surface: string;
  landcover: string;
  wetness: number;
  drainage_risk: number;
  atmosphere: { cloud: number; fog: number; rain: number };
  provenance: Record<string, string>;
}

export interface TripTwinResult {
  manifest: {
    type: 'TripTwin';
    version: string;
    twin_id: string;
    scenario: TwinScenario;
    duration_seconds: number;
    extent: { west: number; south: number; east: number; north: number };
    keyframes: TripTwinKeyframe[];
    camera_tracks: Record<TwinCameraMode, Array<Record<string, unknown>>>;
    objects: Array<{ id: string; kind: string; provenance: string;
      geometry?: GeoJSON.Geometry; source_class?: string }>;
  };
  assets: {
    scene: string;
    preview_720p: Partial<Record<TwinCameraMode, string>>;
    export_1080p: Partial<Record<TwinCameraMode, string>>;
  };
}

export type SiteSceneStatus = ScaleAnalysisStatus;

export interface SiteSceneObject {
  id: string;
  kind: 'building' | 'vegetation' | string;
  group_id: string;
  transform: {
    position: [number, number, number];
    rotation: [number, number, number];
    scale: [number, number, number];
  };
  visible: boolean;
  appearance?: { opacity?: number };
  height_m?: number;
  provenance: {
    geometry: string;
    height?: 'osm_height' | 'osm_levels' | 'assumed_default';
    appearance: string;
    state: 'observed' | 'inferred' | 'simulated' | string;
    confidence: number;
  };
}

export interface SiteSceneManifest {
  type: 'SiteScene';
  version: string;
  scene_id: string;
  revision: number;
  extent: Region;
  extent_m: { width: number; height: number };
  seed: number;
  season: ScaleSeason;
  archetype: string;
  gaussian: {
    primary_visual: boolean;
    format: string;
    asset: string;
    count: number;
    groups: Array<{ id: string; kind: string; range: [number, number];
      provenance: string; confidence: number; visible: boolean }>;
  };
  objects: SiteSceneObject[];
  environment: { season: string; weather: string; time_of_day: number };
  capabilities: { manual_gaussian_edit: boolean; ai_gaussian_edit: boolean;
    capture_reconstruction: boolean };
  sources: Array<{ name: string; state: string; quality?: number;
    captured_at?: string | null; native_resolution_m?: number; display_resolution_m?: number;
    observed_fraction?: number; mapped_count?: number; shown_count?: number;
    visible_by_default?: boolean }>;
  warnings?: Array<{ code: string; message: string; retryable: boolean }>;
}

export interface SiteSceneResult {
  manifest: SiteSceneManifest;
  assets: { scene: string; gaussian: string };
}

export interface SiteSceneOperation {
  type: 'transform_group' | 'set_visibility' | 'delete_selection' |
    'set_splat_properties' | 'replace_archetype' | 'set_environment';
  target_ids: string[];
  payload: Record<string, unknown>;
}
