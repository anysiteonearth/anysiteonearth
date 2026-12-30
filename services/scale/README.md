# Scale v1.6

Scale scores known rural roads and discovers evidence-labelled field-edge,
riparian and forest-gap corridors using OSM, Sentinel-2, ESA WorldCover and
Copernicus DEM. It also proposes 8–25 km verified and exploratory scenic routes.
The Yangshi pilot remains a 10 m landscape analysis: candidates are always
`inferred_unverified` until GPS or human evidence supports them.

v1.2 also fuses Sentinel-1 RTC wetness time series, ERA5-Land/GPM antecedent
rainfall, GLO-30 hydrology derivatives and OSM access/obstacle tags. GPS traces
can verify roads, candidate corridors and loops; raw traces remain private by
default and results expose aggregate evidence only.

Optional source settings:

```env
SCALE_SENTINEL1_COLLECTION=sentinel-1-rtc
SCALE_ERA5_URL=https://archive-api.open-meteo.com/v1/archive
# Optional normalized/authenticated GPM gateway; empty means ERA5-Land only.
SCALE_GPM_URL=
SCALE_WEATHER_CACHE_TTL_HOURS=24
```

Weather values are regional evidence, not segment-scale measurements.

## Local run

```bash
python3.12 -m venv .venv
source .venv/bin/activate
pip install -e '.[test]'
SCALE_EMBEDDED_WORKER=true uvicorn scale.api:app --reload
```

The default in-memory repository is for development only. Production requires:

```bash
SCALE_DATABASE_URL=postgresql://... \
python -m scale.worker
```

Apply all files in `scale/migrations/` in numeric order before starting the API
and worker. In K3s, API and worker should use the internal PostgREST service to
avoid sending large GeoJSON layers through the public gateway.

## Yangshi request

```bash
curl -X POST http://localhost:8000/v1/analyses \
  -H 'content-type: application/json' \
  -d '{
    "bbox": {"west":111.705,"south":27.489,"east":111.947,"north":27.705},
    "activities":["hiking","gravel_bike","passenger_car","four_wheel_drive"],
    "products":["road_scores","candidate_corridors","scenic_loops"],
    "candidate_mode":"exploratory",
    "route_preferences":{"activities":["hiking","gravel_bike"],"min_distance_km":8,
      "max_distance_km":25,"max_slope":0.35,"allow_inferred":true},
    "time_window":{"start":"2026-01-01","end":"2026-07-20"}
  }'
```

Vector layers are available at
`/v1/analyses/{id}/layers/{roads|candidate_corridors|scenic_loops|places|contours|landcover}`.
Raster tiles use `/v1/analyses/{id}/tiles/{seasonal_spectral|satellite|landcover|terrain}/{season}/{z}/{x}/{y}.png`.

## Route digital twins

Scale compiles a completed 8–25 km scenic route into a durable asynchronous
trip twin. The backend samples Copernicus DEM, nearby OSM roads and semantic
layers, simulates wetness/drainage and atmosphere over trip time, then renders
separate aerial and follow-camera H.264 previews. The scene manifest preserves
field-level provenance so directly observed, inferred and simulated values stay
distinguishable.

```bash
curl -X POST http://localhost:8000/v1/twins \
  -H 'content-type: application/json' \
  -d '{"analysis_id":"ANALYSIS_UUID","route_id":"ROUTE_ID","scenario":"after_rain","camera_modes":["aerial","follow"],"export_1080p":true}'
```

Poll `/v1/twins/{id}`, fetch its manifest from `/v1/twins/{id}/result`, and
stream generated MP4 files through `/v1/twins/{id}/assets/{asset_name}`. API and
worker must share `SCALE_TWIN_ASSET_DIR`; the K3s manifest mounts the existing
cache PVC in both deployments. Apply `006_trip_twins.sql` before rollout.
Private GeoJSON LineString or GPX traces are submitted through `/v1/gps-traces`;
two distinct non-empty observer identifiers are required for `verified`. Anonymous traces
collectively contribute at most one support, and cannot combine with one named trace to
impersonate a second observer. Observer identifiers and raw trace geometry remain private.

## Human correction and learning loop

The `/scale` inspector can confirm or reject a mapped object, redraw its LineString,
record surface, per-activity passability, obstacles, notes and evidence links. It sends
an auditable event to `POST /v1/feedback`; the original model geometry is retained as
`model_geometry`, while the current layer receives an incrementing `human_revision`.
One anonymous report is labelled `human_supported`, never `verified`. Private notes and
evidence URLs remain in the feedback store and are not copied into public result layers.

To avoid blind case-by-case checking, the editor requests
`GET /v1/analyses/{id}/learning-tasks?activity=gravel_bike`. The active-learning queue
ranks unobserved roads by decision-boundary uncertainty, evidence gaps, wetness or
obstacle risk, and learned-model disagreement, then diversifies the shortlist spatially.
The cyan dashed map layer is therefore a field sampling plan, not another prediction.

The editor can download that shortlist from
`GET /v1/analyses/{id}/field-mission.geojson` as a portable QGIS/QField task package.
Collectors set `field_observed=true`, provide `field_observer_id` and the actual
`field_observed_at`, answer each activity with `unknown`, `passable`, or
`not_passable`, and optionally record private location/accuracy fields. Upload the edited
FeatureCollection to `POST /v1/field-missions/import`. Each feature carries a deterministic
client event ID, so delayed retries are idempotent; unfilled tasks are skipped and malformed
observations are reported individually. Apply `010_field_missions.sql` before enabling this
workflow. A collector cannot approve their own offline observation in the learning console.
Mission metadata records the source model and processing version, while every task records
the target revision at export time. Import accepts a valid observation from an older package
but marks it `mission_stale=true` if that target changed meanwhile; the review console shows
the drift so old and current world states are never silently treated as identical.

Road feedback with explicit passable/not-passable answers also stores a
`learning_sample` alongside the private feedback payload. Samples use spatially grouped
train/validation/test splits and stay `pending_independent_review`; unanswered activities
remain `unknown` rather than being treated as negative labels. Only reviewed exports
should be supplied to `scale.training`, which keeps its frozen-test macro-F1 release gate.

Set `SCALE_LEARNING_REVIEW_TOKEN` only on the API deployment. A trusted reviewer can
read `GET /v1/evidence/review-queue`, decide with
`POST /v1/evidence/reviews/{feedback_id}`, and download approved rows from
`GET /v1/learning/labels.csv`; all three calls require `X-Scale-Review-Token`.
`GET /v1/learning/readiness` uses the same constants as the trainer to report approved
sample counts by spatial split, per-activity known-label counts, class balance, pending
evidence, and the remaining gap to candidate-model training. Reaching the count gate does
not authorize promotion: the frozen-test Macro-F1 gate of 0.70 still applies afterwards.

Every map correction—not only a trainable label—now enters that independent evidence
queue. The first contribution stores an immutable model-target snapshot. Pending evidence
may be shown provisionally, but once an approved canonical state exists, later pending
reports cannot overwrite it. Rejection rebuilds the target from its model snapshot and all
remaining evidence. Contradictions become `evidence_conflict`, disable navigation, appear
at the top of the active-learning sampling queue, and require an explicit adjudication at
`POST /v1/evidence/conflicts/{feedback_id}`. `keep_canonical` rejects the new report;
`accept_new` atomically supersedes older approved evidence while retaining its audit
history. Apply `011_evidence_ledger.sql` and `012_evidence_adjudication.sql` in order.

`GET /v1/analyses/{id}/targets/{target_type}/{target_id}/history` exposes the reasoned
history of one world object: model baseline, sanitized human events, GPS aggregates,
canonical source, and a deterministic `sha256:` world revision. The public response never
contains raw traces, field coordinates, notes, evidence URLs, collector/reviewer identities,
or private free-text obstacle descriptions. Private obstacle text remains in the evidence
store; the map exposes only that an obstacle was reported unless the contributor explicitly
selected public visibility.

Apply `013_training_jobs.sql` after the evidence-ledger migrations. Once the readiness
endpoint reports `production_training_ready=true`, an independent reviewer can enqueue a
candidate from the review console or API:

```bash
curl -X POST http://scale/v1/learning/training-jobs \
  -H "X-Scale-Review-Token: $SCALE_LEARNING_REVIEW_TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"version":"yangshi-field-v2","requested_by":"reviewer-account"}'
```

The worker snapshots approved labels into the candidate directory, trains all four
classifiers with a spatial validation split and early stopping, evaluates the frozen test
split, and only then atomically changes the `current` symlink. Configure
`SCALE_LEARNING_MODEL_REGISTRY=/var/cache/scale/models` and
`SCALE_LEARNED_MODEL_DIR=/var/cache/scale/models/current` on the shared model volume.
Failed sample, class-balance, or macro-F1 gates are retained as failed jobs and never move
the production pointer. The runtime reloads a changed manifest without restart, includes
the model version in the analysis cache key, and blends 70% learned probability with 30%
interpretable baseline.

Training writes into a job-specific hidden staging directory. Only a complete, eligible
candidate is atomically renamed into the version registry, so a worker crash cannot expose
partial model files. A `processing` lease with no heartbeat for 30 minutes is reclaimable;
if the complete candidate was already committed, the next worker validates and promotes it
idempotently instead of training it again.

Reviewers can inspect every complete candidate with `GET /v1/learning/models` and enqueue
an audited activation or rollback with
`POST /v1/learning/models/{version}/activate`. The request requires the review token,
operator identity, and a reason. Activations share the same single-active-job queue as
training, record the previous version, and atomically repoint `current`; the API runtime
detects the resolved candidate path and hot reloads in either direction without restart.

## Gaussian site scenes

`POST /v1/scenes` creates a private, asynchronous 1×1 km `SiteScene`. The response
contains a view token for share links and a separate edit token that is returned only
once. The compiler writes a genuine 3DGS PLY with stable Gaussian group ranges, which
`/studio` renders with the self-hosted SuperSplat Viewer. It keeps two layers apart:

- **Observed, visible by default.** Relief is interpolated from AWS Terrarium DEM tiles
  (about 30 m native), coloured from Esri imagery at about 5 m (`standard`) or 10 m
  (`draft`). Buildings follow OpenStreetMap footprints; `provenance.height` tells tagged
  heights from the 6 m default. At most `SCALE_SCENE_MAX_BUILDINGS` (1500) are drawn.
- **Inferred, hidden by default.** Regional-prior vegetation, plus random buildings only
  where OpenStreetMap returned none. Toggle it with a `set_visibility` operation.

Missing data is reported, not filled in: `no_records` and `unavailable` are different
building states, a scene without any elevation fails with the retryable
`DEM_UNAVAILABLE`, and an unknown imagery date is `null`. See `sources` and `warnings`
in the manifest.

`GET /readyz` returns 503 when the database is unreachable; `/healthz` stays a plain
liveness check. Point the readiness probe at `/readyz` once this version is deployed.

Poll `GET /v1/scenes/{id}?view_token=...`, then fetch
`GET /v1/scenes/{id}/result?view_token=...`. Save object transforms, visibility and
appearance changes through `POST /v1/scenes/{id}/revisions` with the
`X-Scene-Edit-Token` header. Each save produces an immutable manifest and revised PLY.

Set `SCALE_SCENE_ASSET_DIR` to durable shared storage. `SCALE_SCENE_GPU_ENABLED=false`
is the safe default: AI ROI editing and uploaded capture reconstruction return an
explicit capability error until deployment-specific GPU and object-storage adapters
are configured; they never return simulated success.

Source limitations and acquisition failures are returned in result metadata;
the engine never substitutes generated imagery or invented spectral values.
