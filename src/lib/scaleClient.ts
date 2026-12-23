import {
  Region,
  ScaleActivity,
  ScaleAnalysisStatus,
  ScaleFeatureCollection,
  ScaleLearningTasks,
  ScaleSeason,
  ScaleTargetHistory,
  TripTwinResult,
  SiteSceneOperation,
  SiteSceneResult,
  TwinCameraMode,
  TwinScenario,
} from '@/types';

const SCALE_API_BASE =
  process.env.NEXT_PUBLIC_SCALE_API_BASE ??
  'https://api-shanghai217.re8ch.com/anysite/scale';

export function scaleTileUrl(id: string, layer: string, season: string): string {
  return `${SCALE_API_BASE}/v1/analyses/${id}/tiles/${layer}/${season}/{z}/{x}/{y}.png`;
}

export function scaleAssetUrl(path: string): string {
  return path.startsWith('http') ? path : `${SCALE_API_BASE}${path}`;
}

export interface SiteSceneCredentials {
  sceneId: string;
  viewToken: string;
  editToken: string;
}

export async function startSiteScene(
  bbox: Region,
  seed = 8,
  season: ScaleSeason = 'summer',
): Promise<SiteSceneCredentials> {
  const payload = await parseResponse<{ scene_id: string; view_token: string; edit_token: string }>(
    await fetch(`${SCALE_API_BASE}/v1/scenes`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ bbox, seed, season, quality: 'standard', archetype: 'south_china_rural' }),
    }),
  );
  return { sceneId: payload.scene_id, viewToken: payload.view_token, editToken: payload.edit_token };
}

export async function getSiteScene(sceneId: string, viewToken: string): Promise<{
  status: ScaleAnalysisStatus; stage: string; progress: number; current_revision: number;
  error?: ScaleAnalysis['error'];
}> {
  return parseResponse(await fetch(
    `${SCALE_API_BASE}/v1/scenes/${sceneId}?view_token=${encodeURIComponent(viewToken)}`,
  ));
}

export async function getSiteSceneResult(sceneId: string, viewToken: string): Promise<SiteSceneResult> {
  return parseResponse(await fetch(
    `${SCALE_API_BASE}/v1/scenes/${sceneId}/result?view_token=${encodeURIComponent(viewToken)}`,
  ));
}

export function siteSceneAssetUrl(path: string, viewToken: string): string {
  const base = scaleAssetUrl(path);
  return `${base}${base.includes('?') ? '&' : '?'}view_token=${encodeURIComponent(viewToken)}`;
}

export async function saveSiteSceneRevision(sceneId: string, editToken: string,
  baseRevision: number, operations: SiteSceneOperation[]): Promise<{
    revision: number; manifest: SiteSceneResult['manifest'];
  }> {
  return parseResponse(await fetch(`${SCALE_API_BASE}/v1/scenes/${sceneId}/revisions`, {
    method: 'POST', headers: { 'Content-Type': 'application/json', 'X-Scene-Edit-Token': editToken },
    body: JSON.stringify({ base_revision: baseRevision, operations }),
  }));
}

export async function startTripTwin(analysisId: string, routeId: string,
  scenario: TwinScenario = 'clear'): Promise<{ twin_id: string; status: ScaleAnalysisStatus; stage: string }> {
  return parseResponse(await fetch(`${SCALE_API_BASE}/v1/twins`, {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ analysis_id: analysisId, route_id: routeId, scenario,
      average_speed_kmh: 14, camera_modes: ['aerial', 'follow'] satisfies TwinCameraMode[],
      export_1080p: true }),
  }));
}

export interface TripTwinStatus {
  twin_id: string;
  status: ScaleAnalysisStatus;
  stage: string;
  progress: number;
  created_at: string;
  updated_at: string;
  error?: ScaleAnalysis['error'];
  result?: TripTwinResult | null;
}

export async function getTripTwin(id: string): Promise<TripTwinStatus> {
  return parseResponse(await fetch(`${SCALE_API_BASE}/v1/twins/${id}`));
}

export async function getTripTwinResult(id: string): Promise<TripTwinResult> {
  return parseResponse(await fetch(`${SCALE_API_BASE}/v1/twins/${id}/result`));
}

export interface ScaleAnalysis {
  analysis_id: string;
  status: ScaleAnalysisStatus;
  stage: string;
  progress: number;
  created_at: string;
  updated_at: string;
  error?: {
    code: string;
    message: string;
    retryable: boolean;
    details: Record<string, unknown>;
  } | null;
}

export class ScaleApiError extends Error {
  constructor(message: string, public readonly code?: string, public readonly status?: number) {
    super(message);
    this.name = 'ScaleApiError';
  }
}

async function parseResponse<T>(response: Response): Promise<T> {
  const payload = await response.json().catch(() => null);
  if (!response.ok) {
    const error = payload?.detail ?? payload;
    throw new ScaleApiError(error?.message ?? `Scale API returned ${response.status}`,
      error?.code, response.status);
  }
  return payload as T;
}

export async function startScaleAnalysis(
  bbox: Region,
  activities: ScaleActivity[],
): Promise<{ analysis_id: string; status: ScaleAnalysisStatus; stage: string }> {
  const end = new Date();
  const start = new Date(end);
  start.setMonth(start.getMonth() - 6);
  const response = await fetch(`${SCALE_API_BASE}/v1/analyses`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      bbox: {
        west: bbox.west,
        south: bbox.south,
        east: bbox.east,
        north: bbox.north,
      },
      activities,
      products: ['road_scores', 'candidate_corridors', 'scenic_loops'],
      candidate_mode: 'exploratory',
      route_preferences: {
        activities: ['hiking', 'gravel_bike'],
        min_distance_km: 8,
        max_distance_km: 25,
        max_slope: 0.35,
        allow_inferred: true,
      },
      time_window: {
        start: start.toISOString().slice(0, 10),
        end: end.toISOString().slice(0, 10),
      },
    }),
  });
  return parseResponse(response);
}

export async function getScaleAnalysis(id: string): Promise<ScaleAnalysis> {
  return parseResponse(await fetch(`${SCALE_API_BASE}/v1/analyses/${id}`));
}

export async function getScaleResult(id: string): Promise<ScaleFeatureCollection> {
  return parseResponse(await fetch(`${SCALE_API_BASE}/v1/analyses/${id}/result`));
}

export async function getLearningTasks(id: string, activity: ScaleActivity,
  limit = 50): Promise<ScaleLearningTasks> {
  return parseResponse(await fetch(`${SCALE_API_BASE}/v1/analyses/${id}/learning-tasks?activity=${
    encodeURIComponent(activity)}&limit=${limit}`, { cache: 'no-store' }));
}

export async function getTargetHistory(id: string,
  targetType: 'road_segment' | 'candidate_corridor' | 'scenic_loop',
  targetId: string): Promise<ScaleTargetHistory> {
  return parseResponse(await fetch(`${SCALE_API_BASE}/v1/analyses/${id}/targets/${
    encodeURIComponent(targetType)}/${encodeURIComponent(targetId)}/history`, { cache: 'no-store' }));
}

export async function downloadFieldMission(id: string, activity: ScaleActivity): Promise<void> {
  const response = await fetch(`${SCALE_API_BASE}/v1/analyses/${id}/field-mission.geojson?activity=${
    encodeURIComponent(activity)}`, { cache: 'no-store' });
  if (!response.ok) await parseResponse(response);
  const blob = await response.blob();
  const url = URL.createObjectURL(blob);
  const link = document.createElement('a');
  link.href = url;
  link.download = `yangshi-${activity}-field-mission.geojson`;
  link.click();
  URL.revokeObjectURL(url);
}

export interface FieldMissionImportResult {
  analysis_id: string;
  mission_id: string;
  accepted_count: number;
  duplicate_count: number;
  skipped_count: number;
  failed_count: number;
  results: Array<{ index: number; status: string; message?: unknown }>;
}

export async function importFieldMission(file: File): Promise<FieldMissionImportResult> {
  let payload: unknown;
  try {
    payload = JSON.parse(await file.text());
  } catch {
    throw new Error('任务包不是有效的 GeoJSON 文件');
  }
  return parseResponse(await fetch(`${SCALE_API_BASE}/v1/field-missions/import`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  }));
}

export async function submitGpsTrace(
  analysisId: string,
  targetType: 'road_segment' | 'candidate_corridor' | 'scenic_loop',
  targetId: string,
  geometry: GeoJSON.LineString,
  observerId?: string,
): Promise<{ trace_id: string; verification_state: string; mean_distance_m: number; coverage: number }> {
  return parseResponse(await fetch(`${SCALE_API_BASE}/v1/gps-traces`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      analysis_id: analysisId,
      target_type: targetType,
      target_id: targetId,
      geometry,
      observer_id: observerId?.trim() || undefined,
      visibility: 'private',
    }),
  }));
}

export interface MapFeedbackInput {
  targetType: 'road_segment' | 'candidate_corridor' | 'scenic_loop';
  targetId: string;
  exists?: boolean;
  surfaceClass?: string;
  passableBy?: ScaleActivity[];
  notPassableBy?: ScaleActivity[];
  obstacle?: string;
  note?: string;
  evidenceUrls?: string[];
  correctionGeometry?: GeoJSON.LineString;
  fieldLocation?: GeoJSON.Point;
  locationAccuracyM?: number;
  visibility?: 'private' | 'public';
}

export async function submitMapFeedback(
  analysisId: string,
  feedback: MapFeedbackInput,
): Promise<{ feedback_id: string; target_id: string; revision: number; verification_state: string;
  learning_state: 'pending_independent_review' | 'not_eligible';
  evidence_review_state: 'pending_independent_review' }> {
  return parseResponse(await fetch(`${SCALE_API_BASE}/v1/feedback`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      analysis_id: analysisId,
      target_type: feedback.targetType,
      target_id: feedback.targetId,
      exists: feedback.exists,
      surface_class: feedback.surfaceClass || undefined,
      passable_by: feedback.passableBy ?? [],
      not_passable_by: feedback.notPassableBy ?? [],
      obstacle: feedback.obstacle || undefined,
      note: feedback.note || undefined,
      evidence_urls: feedback.evidenceUrls ?? [],
      correction_geometry: feedback.correctionGeometry,
      field_location: feedback.fieldLocation,
      location_accuracy_m: feedback.locationAccuracyM,
      visibility: feedback.visibility ?? 'private',
    }),
  }));
}

export interface LearningReviewItem {
  feedback_id: string;
  analysis_id: string;
  target_type: string;
  target_id: string;
  observed_at: string;
  surface_class?: string;
  passable_by: ScaleActivity[];
  not_passable_by: ScaleActivity[];
  note?: string;
  evidence_urls: string[];
  field_location?: GeoJSON.Point;
  location_accuracy_m?: number;
  mission_id?: string;
  observer_id?: string;
  source_model_version?: string;
  mission_stale?: boolean;
  learning_sample?: Record<string, string | number | null>;
}

export async function getLearningReviewQueue(token: string): Promise<{
  count: number; items: LearningReviewItem[];
}> {
  return parseResponse(await fetch(`${SCALE_API_BASE}/v1/evidence/review-queue`, {
    headers: { 'X-Scale-Review-Token': token }, cache: 'no-store',
  }));
}

export interface LearningReadiness {
  approved_sample_count: number;
  pending_evidence_count: number;
  rejected_evidence_count: number;
  production_training_ready: boolean;
  frozen_test_macro_f1_required: number;
  overall_splits: Record<'train' | 'validation' | 'test', {
    current: number; required: number; met: boolean;
  }>;
  targets: Record<ScaleActivity, {
    splits: Record<'train' | 'validation' | 'test', { current: number; required: number; met: boolean }>;
    classes: Record<'train' | 'validation' | 'test', {
      passable: number; not_passable: number;
    }>;
    class_balance_met: boolean;
    ready: boolean;
  }>;
}

export async function getLearningReadiness(token: string): Promise<LearningReadiness> {
  return parseResponse(await fetch(`${SCALE_API_BASE}/v1/learning/readiness`, {
    headers: { 'X-Scale-Review-Token': token }, cache: 'no-store',
  }));
}

export interface TrainingJob {
  training_job_id: string;
  version: string;
  requested_by: string;
  operation: 'train' | 'activate';
  reason?: string;
  previous_version?: string;
  status: 'queued' | 'processing' | 'completed' | 'failed';
  stage: string;
  progress: number;
  created_at: string;
  updated_at: string;
  metrics?: Record<string, number | boolean>;
  error?: { code: string; message: string };
}

export async function createTrainingJob(token: string, version: string,
  requestedBy: string): Promise<TrainingJob> {
  return parseResponse(await fetch(`${SCALE_API_BASE}/v1/learning/training-jobs`, {
    method: 'POST', headers: { 'Content-Type': 'application/json',
      'X-Scale-Review-Token': token },
    body: JSON.stringify({ version, requested_by: requestedBy }),
  }));
}

export async function getTrainingJob(token: string, jobId: string): Promise<TrainingJob> {
  return parseResponse(await fetch(`${SCALE_API_BASE}/v1/learning/training-jobs/${jobId}`, {
    headers: { 'X-Scale-Review-Token': token }, cache: 'no-store',
  }));
}

export async function getTrainingJobs(token: string, limit = 20): Promise<TrainingJob[]> {
  return parseResponse(await fetch(`${SCALE_API_BASE}/v1/learning/training-jobs?limit=${limit}`, {
    headers: { 'X-Scale-Review-Token': token }, cache: 'no-store',
  }));
}

export interface LearningModelCandidate {
  version: string;
  active: boolean;
  trained_at?: string;
  metrics: Record<string, number | boolean>;
  training_data_sha256?: string;
}

export async function getLearningModels(token: string): Promise<LearningModelCandidate[]> {
  return parseResponse(await fetch(`${SCALE_API_BASE}/v1/learning/models`, {
    headers: { 'X-Scale-Review-Token': token }, cache: 'no-store',
  }));
}

export async function activateLearningModel(token: string, version: string,
  requestedBy: string, reason: string): Promise<TrainingJob> {
  return parseResponse(await fetch(`${SCALE_API_BASE}/v1/learning/models/${encodeURIComponent(version)}/activate`, {
    method: 'POST', headers: { 'Content-Type': 'application/json',
      'X-Scale-Review-Token': token },
    body: JSON.stringify({ requested_by: requestedBy, reason }),
  }));
}

export async function reviewLearningFeedback(token: string, feedbackId: string,
  decision: 'approve' | 'reject', reviewerId: string): Promise<void> {
  await parseResponse(await fetch(`${SCALE_API_BASE}/v1/evidence/reviews/${feedbackId}`, {
    method: 'POST', headers: { 'Content-Type': 'application/json', 'X-Scale-Review-Token': token },
    body: JSON.stringify({ decision, reviewer_id: reviewerId }),
  }));
}

export async function resolveEvidenceConflict(token: string, feedbackId: string,
  decision: 'keep_canonical' | 'accept_new', reviewerId: string, note: string): Promise<void> {
  await parseResponse(await fetch(`${SCALE_API_BASE}/v1/evidence/conflicts/${feedbackId}`, {
    method: 'POST', headers: { 'Content-Type': 'application/json', 'X-Scale-Review-Token': token },
    body: JSON.stringify({ decision, reviewer_id: reviewerId, note }),
  }));
}

export async function downloadLearningLabels(token: string): Promise<void> {
  const response = await fetch(`${SCALE_API_BASE}/v1/learning/labels.csv`, {
    headers: { 'X-Scale-Review-Token': token }, cache: 'no-store',
  });
  if (!response.ok) await parseResponse(response);
  const url = URL.createObjectURL(await response.blob());
  const link = document.createElement('a');
  link.href = url; link.download = 'yangshi-reviewed-labels.csv'; link.click();
  URL.revokeObjectURL(url);
}
