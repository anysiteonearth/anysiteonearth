'use client';

import dynamic from 'next/dynamic';
import { FormEvent, useEffect, useMemo, useState } from 'react';
import { Activity, AlertTriangle, Check, Download, Loader2, Map, Pencil, RotateCcw, Satellite, ShieldCheck, Upload, Waves, X } from 'lucide-react';
import {
  downloadFieldMission, getLearningTasks, getScaleAnalysis, getScaleResult, getTargetHistory, getTripTwin,
  getTripTwinResult, importFieldMission, startScaleAnalysis, startTripTwin, submitGpsTrace,
  submitMapFeedback, MapFeedbackInput,
} from '@/lib/scaleClient';
import TripTwinPlayer from '@/components/TripTwinPlayer';
import LearningReviewConsole from '@/components/LearningReviewConsole';
import {
  Region,
  ScaleActivity,
  ScaleAnyFeature,
  ScaleCandidateProperties,
  ScaleFeatureCollection,
  ScaleLearningTasks,
  ScaleRouteProperties,
  ScaleRoadProperties,
  ScaleSeason,
  ScaleTargetHistory,
  TripTwinResult,
  TwinScenario,
} from '@/types';

const ScaleMap = dynamic(() => import('@/components/ScaleMap'), { ssr: false });

const YANGSHI_BBOX: Region = {
  west: 111.705,
  south: 27.489,
  east: 111.947,
  north: 27.705,
};

const activityOptions: Array<{ value: ScaleActivity; label: string }> = [
  { value: 'hiking', label: '徒步' },
  { value: 'gravel_bike', label: 'Gravel Bike' },
  { value: 'passenger_car', label: '普通汽车' },
  { value: 'four_wheel_drive', label: '四驱车' },
];

const scoreKey: Record<ScaleActivity, keyof ScaleRoadProperties> = {
  hiking: 'hiking_score',
  gravel_bike: 'gravel_bike_score',
  passenger_car: 'passenger_car_score',
  four_wheel_drive: 'four_wheel_drive_score',
};

export default function ScaleWorkspace() {
  const [activity, setActivity] = useState<ScaleActivity>('gravel_bike');
  const [analysisId, setAnalysisId] = useState<string | null>(null);
  const [stage, setStage] = useState('尚未分析');
  const [progress, setProgress] = useState(0);
  const [result, setResult] = useState<ScaleFeatureCollection | null>(null);
  const [learningTasks, setLearningTasks] = useState<ScaleLearningTasks | null>(null);
  const [targetHistory, setTargetHistory] = useState<ScaleTargetHistory | null>(null);
  const [selected, setSelected] = useState<ScaleAnyFeature | null>(null);
  const [season, setSeason] = useState<ScaleSeason>('summer');
  const [showExploration, setShowExploration] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [gpsMessage, setGpsMessage] = useState<string | null>(null);
  const [feedbackMessage, setFeedbackMessage] = useState<string | null>(null);
  const [missionMessage, setMissionMessage] = useState<string | null>(null);
  const [editCoordinates, setEditCoordinates] = useState<number[][] | null>(null);
  const [mapRevision, setMapRevision] = useState(0);
  const [showLearningReview, setShowLearningReview] = useState(false);
  const [twinId, setTwinId] = useState<string | null>(null);
  const [twinStage, setTwinStage] = useState<string | null>(null);
  const [twinResult, setTwinResult] = useState<TripTwinResult | null>(null);
  const [twinScenario, setTwinScenario] = useState<TwinScenario>('clear');
  const running = Boolean(analysisId) && !result && !error;
  const progressCopy = describeStage(stage, progress);

  useEffect(() => {
    const sharedTwinId = new URLSearchParams(window.location.search).get('twin');
    if (sharedTwinId) {
      setTwinId(sharedTwinId);
      setTwinStage('正在加载共享路线孪生…');
    }
  }, []);

  useEffect(() => {
    if (!analysisId || result || error) return;
    const timer = window.setInterval(async () => {
      try {
        const analysis = await getScaleAnalysis(analysisId);
        setStage(analysis.stage);
        setProgress(analysis.progress);
        if (analysis.status === 'completed') {
          const payload = await getScaleResult(analysisId);
          setResult(payload);
          setStage('completed');
          window.clearInterval(timer);
        } else if (analysis.status === 'failed') {
          setError(analysis.error?.message ?? 'Scale analysis failed');
          window.clearInterval(timer);
        }
      } catch (requestError) {
        setError(requestError instanceof Error ? requestError.message : 'Scale API unavailable');
        window.clearInterval(timer);
      }
    }, 1600);
    return () => window.clearInterval(timer);
  }, [analysisId, error, result]);

  useEffect(() => {
    if (!twinId || twinResult) return;
    const timer = window.setInterval(async () => {
      try {
        const twin = await getTripTwin(twinId);
        setTwinStage(`${twin.stage} · ${twin.progress}%`);
        if (twin.status === 'completed') {
          setTwinResult(await getTripTwinResult(twinId));
          setTwinStage('completed');
          window.clearInterval(timer);
        } else if (twin.status === 'failed') {
          setTwinStage(twin.error?.message ?? '路线孪生生成失败');
          window.clearInterval(timer);
        }
      } catch (requestError) {
        setTwinStage(requestError instanceof Error ? requestError.message : '路线孪生服务不可用');
        window.clearInterval(timer);
      }
    }, 1600);
    return () => window.clearInterval(timer);
  }, [twinId, twinResult]);

  useEffect(() => {
    if (!analysisId || !result) { setLearningTasks(null); return; }
    let cancelled = false;
    void getLearningTasks(analysisId, activity).then((tasks) => {
      if (!cancelled) setLearningTasks(tasks);
    }).catch(() => { if (!cancelled) setLearningTasks(null); });
    return () => { cancelled = true; };
  }, [activity, analysisId, mapRevision, result]);

  useEffect(() => {
    if (!analysisId || !selected) { setTargetHistory(null); return; }
    let cancelled = false;
    const targetType = targetTypeForFeature(selected);
    void getTargetHistory(analysisId, targetType, String(selected.id)).then((history) => {
      if (!cancelled) setTargetHistory(history);
    }).catch(() => { if (!cancelled) setTargetHistory(null); });
    return () => { cancelled = true; };
  }, [analysisId, mapRevision, selected]);

  const selectedScore = useMemo(() => {
    if (!selected) return null;
    if (!('source_highway' in selected.properties)) return null;
    const value = selected.properties[scoreKey[activity]];
    return typeof value === 'number' ? value : null;
  }, [activity, selected]);

  const start = async () => {
    setError(null);
    setResult(null);
    setSelected(null);
    setProgress(0);
    setStage('submitting');
    try {
      const accepted = await startScaleAnalysis(
        YANGSHI_BBOX,
        activityOptions.map((option) => option.value),
      );
      setAnalysisId(accepted.analysis_id);
      setStage(accepted.stage);
    } catch (requestError) {
      setError(requestError instanceof Error ? requestError.message : 'Scale API unavailable');
    }
  };

  const exportMission = async () => {
    if (!analysisId) return;
    setMissionMessage('正在生成离线任务包…');
    try {
      await downloadFieldMission(analysisId, activity);
      setMissionMessage('GeoJSON 任务包已下载，可在 QGIS/QField 离线填写。');
    } catch (requestError) {
      setMissionMessage(requestError instanceof Error ? requestError.message : '任务包导出失败');
    }
  };

  const uploadMission = async (file: File) => {
    setMissionMessage('正在同步现场任务包…');
    try {
      const outcome = await importFieldMission(file);
      setMissionMessage(`已接收 ${outcome.accepted_count} 条；重复 ${outcome.duplicate_count} 条；` +
        `未填写 ${outcome.skipped_count} 条；失败 ${outcome.failed_count} 条。`);
      if (analysisId === outcome.analysis_id && outcome.accepted_count > 0) {
        const refreshed = await getScaleResult(analysisId);
        setResult(refreshed); setMapRevision((value) => value + 1);
      }
    } catch (requestError) {
      setMissionMessage(requestError instanceof Error ? requestError.message : '任务包同步失败');
    }
  };

  const uploadGps = async (file: File, targetId: string,
    targetType: MapFeedbackInput['targetType'], observerId: string) => {
    if (!analysisId) return;
    setGpsMessage('正在匹配私有 GPS 轨迹…');
    try {
      const geometry = await parseGpsFile(file);
      const accepted = await submitGpsTrace(analysisId, targetType, targetId, geometry, observerId);
      setGpsMessage(`轨迹覆盖 ${Math.round(accepted.coverage * 100)}%，状态：${accepted.verification_state}`);
      const refreshed = await getScaleResult(analysisId);
      setResult(refreshed); setMapRevision((value) => value + 1);
      const updated = findFeature(refreshed, targetType, targetId);
      if (updated) setSelected(updated);
    } catch (requestError) {
      setGpsMessage(requestError instanceof Error ? requestError.message : 'GPS 轨迹提交失败');
    }
  };

  const createTwin = async (routeId: string) => {
    if (!analysisId) return;
    setTwinId(null);
    setTwinResult(null);
    setTwinStage('正在提交路线孪生…');
    try {
      const accepted = await startTripTwin(analysisId, routeId, twinScenario);
      setTwinId(accepted.twin_id);
      setTwinStage(accepted.stage);
    } catch (requestError) {
      setTwinStage(requestError instanceof Error ? requestError.message : '路线孪生提交失败');
    }
  };

  const saveFeedback = async (feedback: MapFeedbackInput) => {
    if (!analysisId) return;
    setFeedbackMessage('正在保存现场修订…');
    try {
      const accepted = await submitMapFeedback(analysisId, feedback);
      const refreshed = await getScaleResult(analysisId);
      setResult(refreshed);
      setMapRevision((value) => value + 1);
      setEditCoordinates(null);
      const updated = findFeature(refreshed, feedback.targetType, feedback.targetId);
      if (updated) setSelected(updated);
      setFeedbackMessage(`修订 r${accepted.revision} 已保存 · ${accepted.verification_state}` +
        ` · 已进入独立证据复核${accepted.learning_state === 'pending_independent_review'
          ? '，批准后可用于学习' : ''}`);
    } catch (requestError) {
      setFeedbackMessage(requestError instanceof Error ? requestError.message : '现场修订保存失败');
      throw requestError;
    }
  };

  const refreshReviewedEvidence = async (reviewedAnalysisId: string) => {
    if (!analysisId || reviewedAnalysisId !== analysisId) return;
    const refreshed = await getScaleResult(analysisId);
    setResult(refreshed); setMapRevision((value) => value + 1);
    if (selected) {
      const targetType = 'source_highway' in selected.properties ? 'road_segment'
        : 'candidate_type' in selected.properties ? 'candidate_corridor' : 'scenic_loop';
      const updated = findFeature(refreshed, targetType, selected.id);
      if (updated) setSelected(updated);
    }
  };

  return (
    <main className="scale-shell">
      <header className="scale-header">
        <div>
          <span className="scale-kicker">Scale v1 · RoveMap pilot</span>
          <h1>杨市镇乡间道路尺度分析</h1>
          <p>以 OSM 路网为骨架，用 Sentinel‑2 10 米光谱环境判断植被、水体与湿润背景。</p>
        </div>
        <div className="scale-header-actions"><button type="button" onClick={() => setShowLearningReview(true)}>
          <ShieldCheck size={16} />学习复核</button>
          <button type="button" className="scale-run" onClick={start} disabled={running}>
            {running ? <Loader2 className="is-spinning" size={17} /> : <Satellite size={17} />}
            {running ? `分析中 ${progress}%` : '运行免费数据分析'}
          </button></div>
      </header>

      {showLearningReview && <LearningReviewConsole onClose={() => setShowLearningReview(false)}
        onEvidenceChanged={refreshReviewedEvidence} />}

      {(running || result) && <section className={`scale-progress-card ${result ? 'is-complete' : ''}`}>
        <div><span>{result ? '分析完成' : progressCopy.title}</span><strong>{progress}%</strong></div>
        <div className="scale-progress-track"><i style={{ width: `${progress}%` }} /></div>
        <p>{result ? '现在可以切换地图表达和分析叠加层。' : progressCopy.detail}</p>
      </section>}

      <section className="scale-control-deck" aria-label="分析条件">
        <div className="scale-control-group">
          <span>① 出行方式</span>
          <div>{activityOptions.map((option) => (
            <button type="button" key={option.value}
              className={activity === option.value ? 'is-active' : ''}
              onClick={() => setActivity(option.value)}>{option.label}</button>
          ))}</div>
        </div>
        <div className="scale-control-group">
          <span>② 遥感季节</span>
          <div>{([['winter', '冬'], ['spring', '春'], ['summer', '夏'], ['autumn', '秋']] as const)
            .map(([value, label]) => <button type="button" key={value}
              className={season === value ? 'is-active' : ''}
              onClick={() => setSeason(value)}>{label}</button>)}</div>
        </div>
        <div className="scale-control-group scale-discovery-control">
          <span>③ 路线范围</span>
          <div><button type="button" className={showExploration ? 'is-active is-caution' : ''}
            onClick={() => setShowExploration((value) => !value)}>
            {showExploration ? '含未验证探索路线' : '仅显示已知道路'}
          </button></div>
        </div>
        <div className="scale-control-group scale-field-control">
          <span>④ 现场任务</span>
          <div>
            <button type="button" disabled={!result} onClick={exportMission}>
              <Download size={14} />导出离线包
            </button>
            <label className={!result ? 'is-disabled' : ''}>
              <Upload size={14} />回传 GeoJSON
              <input type="file" accept=".geojson,application/geo+json,application/json" disabled={!result}
                onChange={(event) => {
                  const file = event.target.files?.[0];
                  if (file) void uploadMission(file);
                  event.currentTarget.value = '';
                }} />
            </label>
          </div>
          {missionMessage && <small>{missionMessage}</small>}
        </div>
      </section>

      {error && (
        <div className="scale-error" role="alert">
          <AlertTriangle size={17} />
          <span>{error}</span>
        </div>
      )}

      <section className="scale-main">
        <div className="scale-map-wrap">
          <ScaleMap result={result} activity={activity} analysisId={analysisId} season={season}
            showExploration={showExploration} onSelect={(feature) => {
              setSelected(feature); setEditCoordinates(null); setFeedbackMessage(null);
            }} editCoordinates={editCoordinates} onEditCoordinates={setEditCoordinates}
            revision={mapRevision} learningTasks={learningTasks} />
          <div className="scale-legend">
            <span><i className="excellent" />推荐</span>
            <span><i className="moderate" />谨慎</span>
            <span><i className="poor" />不建议</span>
          </div>
        </div>

        <aside className="scale-inspector">
          {selected && 'source_highway' in selected.properties ? (
            <>
              <span className="scale-kicker">Road evidence</span>
              <h2>{selected.properties.source_highway} · {selected.properties.surface_class}</h2>
              <div className="scale-score">
                <strong>{selectedScore === null ? '—' : Math.round(selectedScore * 100)}</strong>
                <span>{activityOptions.find((item) => item.value === activity)?.label} 适应性</span>
              </div>
              <dl>
                <div><dt><Waves size={14} />湿润风险</dt><dd>{Math.round(selected.properties.wetness_risk * 100)}</dd></div>
                <div><dt><Activity size={14} />置信度</dt><dd>{Math.round(selected.properties.confidence * 100)}</dd></div>
                <div><dt><Map size={14} />观测状态</dt><dd>{selected.properties.observation_state}</dd></div>
                {selected.properties.evidence_ledger_summary && <div><dt>证据账本</dt><dd>{
                  `${selected.properties.evidence_ledger_summary.approved_count} 已批准 · ${
                    selected.properties.evidence_ledger_summary.pending_count} 待复核 · ${
                    selected.properties.evidence_ledger_summary.rejected_count} 已拒绝 · ${
                    selected.properties.evidence_ledger_summary.conflict_count ?? 0} 冲突`}</dd></div>}
                <div><dt>NDVI</dt><dd>{selected.properties.ndvi?.toFixed(2) ?? '无数据'}</dd></div>
                <div><dt>NDWI</dt><dd>{selected.properties.ndwi?.toFixed(2) ?? '无数据'}</dd></div>
              </dl>
              <div className="scale-evidence">
                <h3>判断依据</h3>
                {'learning_priority' in selected.properties && 'learning_reasons' in selected.properties && <p><strong>现场采样优先级 {
                  Math.round(Number(selected.properties.learning_priority) * 100)}</strong><br />{
                  (selected.properties.learning_reasons as string[]).join('；')}</p>}
                {selected.properties.explanations.map((text) => <p key={text}>{text}</p>)}
                {selected.properties.evidence.map((item) => (
                  <p key={item.source}><strong>{item.source}</strong> · {item.native_resolution_m ? `${item.native_resolution_m} m` : 'vector'} · quality {Math.round(item.quality * 100)}</p>
                ))}
              </div>
              <EvidenceTimeline history={targetHistory} />
              <ObservationEditor feature={selected} targetType="road_segment" analysisReady={Boolean(analysisId)}
                editCoordinates={editCoordinates} message={feedbackMessage}
                gpsMessage={gpsMessage} onEditCoordinates={setEditCoordinates} onSubmit={saveFeedback}
                onUploadGps={uploadGps} />
            </>
          ) : selected && 'candidate_type' in selected.properties ? (
            <>
              <CandidateInspector properties={selected.properties as ScaleCandidateProperties} />
              <EvidenceTimeline history={targetHistory} />
              <ObservationEditor feature={selected} targetType="candidate_corridor"
                analysisReady={Boolean(analysisId)} editCoordinates={editCoordinates}
                message={feedbackMessage} gpsMessage={gpsMessage}
                onEditCoordinates={setEditCoordinates} onSubmit={saveFeedback} onUploadGps={uploadGps} />
            </>
          ) : selected && 'route_type' in selected.properties ? (
            <>
              <RouteInspector properties={selected.properties as ScaleRouteProperties}
                routeId={String(selected.id)} scenario={twinScenario} twinStage={twinStage}
                onScenario={setTwinScenario} onCreate={createTwin} />
              <EvidenceTimeline history={targetHistory} />
              <ObservationEditor feature={selected} targetType="scenic_loop"
                analysisReady={Boolean(analysisId)} editCoordinates={editCoordinates}
                message={feedbackMessage} gpsMessage={gpsMessage}
                onEditCoordinates={setEditCoordinates} onSubmit={saveFeedback} onUploadGps={uploadGps} />
            </>
          ) : (
            <div className="scale-empty">
              <Map size={24} />
              <h2>选择一条道路</h2>
              <p>运行分析后点击彩色路段，查看活动评分、Sentinel‑2 指数和证据来源。</p>
            </div>
          )}
          {result && (
            <footer>
              {result.features.length} 个路段 · {result.metadata.analysis_scale_m} m 分析尺度
              {result.metadata.warnings.map((warning) => <p key={warning.code}>{warning.message}</p>)}
            </footer>
          )}
        </aside>
      </section>
      {twinResult && <TripTwinPlayer result={twinResult} />}
    </main>
  );
}

function findFeature(result: ScaleFeatureCollection, targetType: MapFeedbackInput['targetType'],
  targetId: string): ScaleAnyFeature | null {
  if (targetType === 'road_segment') {
    return result.features.find((feature) => String(feature.id) === targetId) ?? null;
  }
  const layer = targetType === 'candidate_corridor'
    ? result.layers?.candidate_corridors : result.layers?.scenic_loops;
  return (layer?.features.find((feature) => String(feature.id) === targetId) as ScaleAnyFeature | undefined) ?? null;
}

function targetTypeForFeature(feature: ScaleAnyFeature): MapFeedbackInput['targetType'] {
  return 'source_highway' in feature.properties ? 'road_segment'
    : 'candidate_type' in feature.properties ? 'candidate_corridor' : 'scenic_loop';
}

function ObservationEditor({ feature, targetType, analysisReady, editCoordinates, message, gpsMessage,
  onEditCoordinates, onSubmit, onUploadGps }: {
  feature: ScaleAnyFeature;
  targetType: MapFeedbackInput['targetType'];
  analysisReady: boolean;
  editCoordinates: number[][] | null;
  message: string | null;
  gpsMessage: string | null;
  onEditCoordinates: (coordinates: number[][] | null) => void;
  onSubmit: (feedback: MapFeedbackInput) => Promise<void>;
  onUploadGps: (file: File, targetId: string, targetType: MapFeedbackInput['targetType'],
    observerId: string) => Promise<void>;
}) {
  const [exists, setExists] = useState<'unchanged' | 'yes' | 'no'>('unchanged');
  const [surfaceClass, setSurfaceClass] = useState('');
  const [obstacle, setObstacle] = useState('');
  const [note, setNote] = useState('');
  const [evidenceUrl, setEvidenceUrl] = useState('');
  const [passableBy, setPassableBy] = useState<ScaleActivity[]>([]);
  const [notPassableBy, setNotPassableBy] = useState<ScaleActivity[]>([]);
  const [visibility, setVisibility] = useState<'private' | 'public'>('private');
  const [fieldLocation, setFieldLocation] = useState<{ point: GeoJSON.Point; accuracy: number } | null>(null);
  const [locationMessage, setLocationMessage] = useState('');
  const [gpsObserverId, setGpsObserverId] = useState('');
  const [saving, setSaving] = useState(false);

  useEffect(() => {
    setExists('unchanged'); setSurfaceClass(''); setObstacle(''); setNote('');
    setEvidenceUrl(''); setPassableBy([]); setNotPassableBy([]); setVisibility('private');
    setFieldLocation(null); setLocationMessage('');
  }, [feature.id]);

  const geometryReady = Boolean(editCoordinates && editCoordinates.length >= 2);
  const hasChanges = exists !== 'unchanged' || surfaceClass || obstacle || note || evidenceUrl ||
    passableBy.length > 0 || notPassableBy.length > 0 || geometryReady || Boolean(fieldLocation);
  const toggleActivity = (value: ScaleActivity) => {
    if (passableBy.includes(value)) {
      setPassableBy((items) => items.filter((item) => item !== value));
      setNotPassableBy((items) => [...items, value]);
    } else if (notPassableBy.includes(value)) {
      setNotPassableBy((items) => items.filter((item) => item !== value));
    } else {
      setPassableBy((items) => [...items, value]);
    }
  };

  const submit = async (event: FormEvent) => {
    event.preventDefault();
    if (!hasChanges) return;
    setSaving(true);
    try {
      await onSubmit({
        targetType,
        targetId: String(feature.id),
        exists: exists === 'unchanged' ? undefined : exists === 'yes',
        surfaceClass,
        passableBy,
        notPassableBy,
        obstacle,
        note,
        evidenceUrls: evidenceUrl ? [evidenceUrl] : [],
        correctionGeometry: geometryReady
          ? { type: 'LineString', coordinates: editCoordinates! } : undefined,
        fieldLocation: fieldLocation?.point,
        locationAccuracyM: fieldLocation?.accuracy,
        visibility,
      });
      setExists('unchanged'); setSurfaceClass(''); setObstacle(''); setNote('');
      setEvidenceUrl(''); setPassableBy([]); setNotPassableBy([]); setFieldLocation(null);
    } finally { setSaving(false); }
  };

  return <form className="scale-observation-editor" onSubmit={submit}>
    <div className="scale-observation-head">
      <div><span className="scale-kicker">Human correction</span><h3>现场校正</h3></div>
      <span>r{Number((feature.properties as unknown as Record<string, unknown>).human_revision ?? 0)}</span>
    </div>
    <label>对象是否真实存在</label>
    <div className="scale-confirm-row">
      <button type="button" className={exists === 'yes' ? 'is-positive' : ''}
        onClick={() => setExists(exists === 'yes' ? 'unchanged' : 'yes')}><Check size={14} />确认存在</button>
      <button type="button" className={exists === 'no' ? 'is-negative' : ''}
        onClick={() => setExists(exists === 'no' ? 'unchanged' : 'no')}><X size={14} />现场不存在</button>
    </div>
    <label>校正线形</label>
    {editCoordinates === null ?
      <button type="button" className="scale-editor-button" onClick={() => onEditCoordinates([])}>
        <Pencil size={14} />在地图上重新描线</button> :
      <div className="scale-drawing-actions">
        <span>{editCoordinates.length < 2 ? '请在地图上点至少两个位置' : `${editCoordinates.length} 个节点待保存`}</span>
        <button type="button" disabled={!editCoordinates.length}
          onClick={() => onEditCoordinates(editCoordinates.slice(0, -1))}><RotateCcw size={13} />撤销点</button>
        <button type="button" onClick={() => onEditCoordinates(null)}><X size={13} />取消</button>
      </div>}
    <label htmlFor="field-surface">路面/地表</label>
    <select id="field-surface" value={surfaceClass} onChange={(event) => setSurfaceClass(event.target.value)}>
      <option value="">保持模型判断</option><option value="paved">铺装</option>
      <option value="gravel">碎石</option><option value="dirt">泥土</option>
      <option value="grass">草地</option><option value="impassable">不可通行</option>
    </select>
    <label>现场通行判断（点击循环：未知 → 可通行 → 不可通行）</label>
    <div className="scale-passable-grid">{activityOptions.map((option) =>
      <button type="button" key={option.value} className={passableBy.includes(option.value) ? 'is-active'
        : notPassableBy.includes(option.value) ? 'is-blocked' : ''}
        onClick={() => toggleActivity(option.value)}>
        {passableBy.includes(option.value) ? '✓ ' : notPassableBy.includes(option.value) ? '× ' : '— '}
        {option.label}</button>)}</div>
    <label htmlFor="field-obstacle">障碍</label>
    <input id="field-obstacle" value={obstacle} maxLength={500} placeholder="闸门、塌方、积水、施工…"
      onChange={(event) => setObstacle(event.target.value)} />
    <label htmlFor="field-note">现场备注</label>
    <textarea id="field-note" value={note} maxLength={1000} placeholder="记录季节、天气与判断依据"
      onChange={(event) => setNote(event.target.value)} />
    <label htmlFor="field-evidence">照片或证据链接</label>
    <input id="field-evidence" type="url" value={evidenceUrl} placeholder="https://…"
      onChange={(event) => setEvidenceUrl(event.target.value)} />
    <label>现场位置</label>
    <button type="button" className="scale-editor-button" onClick={() => {
      if (!navigator.geolocation) { setLocationMessage('当前设备不支持定位'); return; }
      setLocationMessage('正在读取设备定位…');
      navigator.geolocation.getCurrentPosition((position) => {
        setFieldLocation({ point: { type: 'Point', coordinates: [
          position.coords.longitude, position.coords.latitude,
        ] }, accuracy: position.coords.accuracy });
        setLocationMessage(`已记录现场位置，精度约 ${Math.round(position.coords.accuracy)} m`);
      }, (error) => setLocationMessage(`定位失败：${error.message}`), {
        enableHighAccuracy: true, timeout: 15_000, maximumAge: 30_000,
      });
    }}><Map size={14} />{fieldLocation ? '重新获取现场位置' : '使用当前设备定位'}</button>
    {locationMessage && <p className="scale-feedback-message">{locationMessage}</p>}
    <label htmlFor="gps-observer-id">GPS 采集人标识</label>
    <input id="gps-observer-id" value={gpsObserverId} maxLength={200}
      placeholder="用于独立支持计数；留空则为匿名"
      onChange={(event) => setGpsObserverId(event.target.value)} />
    <small className="scale-private-hint">标识保持私有；所有匿名轨迹合计最多只算一个支持。</small>
    <label className="scale-editor-button">上传 GPS/GPX 轨迹
      <input type="file" accept=".geojson,.json,.gpx,application/geo+json" hidden disabled={!analysisReady}
        onChange={(event) => {
          const file = event.target.files?.[0];
          if (file) void onUploadGps(file, String(feature.id), targetType, gpsObserverId);
          event.currentTarget.value = '';
        }} />
    </label>
    {gpsMessage && <p className="scale-feedback-message">{gpsMessage}</p>}
    <label className="scale-visibility"><input type="checkbox" checked={visibility === 'public'}
      onChange={(event) => setVisibility(event.target.checked ? 'public' : 'private')} />
      允许公开聚合此条现场证据</label>
    <button className="scale-run" type="submit" disabled={!analysisReady || !hasChanges || saving}>
      {saving ? <Loader2 className="is-spinning" size={15} /> : <Check size={15} />}
      {saving ? '保存中…' : '保存现场修订'}</button>
    {message && <p className="scale-feedback-message">{message}</p>}
  </form>;
}

function describeStage(stage: string, progress: number): { title: string; detail: string } {
  const sentinelScene = stage.match(/^acquiring_sentinel_2_(\d+)_of_(\d+)$/);
  if (sentinelScene) {
    return {
      title: `正在合成 Sentinel‑2（${sentinelScene[1]}/${sentinelScene[2]}）`,
      detail: '读取季节影像的云掩膜与光谱波段；场景完成后进度会继续推进。',
    };
  }
  const radarScene = stage.match(/^acquiring_sentinel_1_rtc_(\d+)_of_(\d+)$/);
  if (radarScene) {
    return {
      title: `正在分析雷达湿度（${radarScene[1]}/${radarScene[2]}）`,
      detail: '读取 VV/VH 时序，补充多云条件下的地表湿润与粗糙度。',
    };
  }
  const stages: Record<string, { title: string; detail: string }> = {
    submitting: { title: '正在创建分析任务', detail: '正在校验范围和数据需求。' },
    waiting_for_worker: { title: '任务正在排队', detail: '工作节点空闲后会自动开始，无需停留在页面。' },
    recovering_interrupted_analysis: { title: '正在恢复中断任务', detail: '工作节点已接管上次未完成的分析，将从数据缓存继续。' },
    acquiring_osm: { title: '正在读取道路网络', detail: '获取 OSM 道路、步道和连接关系。' },
    acquiring_osm_context: { title: '正在读取地理环境', detail: '获取村庄、建筑、水系与道路障碍。' },
    acquiring_sentinel_2: { title: '正在准备 Sentinel‑2', detail: '首次运行需读取最多四期季节影像；这一步通常最耗时。' },
    acquiring_sentinel_1_rtc: { title: '正在分析雷达湿度', detail: '使用 Sentinel‑1 补充多云条件下的地表湿润信息。' },
    acquiring_weather_context: { title: '正在读取降雨背景', detail: '汇总近期降雨和土壤湿度。' },
    acquiring_copernicus_dem: { title: '正在读取真实地形', detail: '提取高程、坡度和地形起伏。' },
    deriving_dem_hydrology: { title: '正在推断排水风险', detail: '计算汇流、低点与涉水风险。' },
    extracting_landscape_structure: { title: '正在发现景观廊道', detail: '组合耕地、林地、水体和季节稳定性。' },
    extracting_segment_features: { title: '正在生成路段特征', detail: '把多源数据对齐到每段道路。' },
    running_baseline_rules_v1_1: { title: '正在计算通行评分', detail: '生成活动适应性、风险和解释。' },
    applying_reviewed_learning_model: { title: '正在应用现场学习模型', detail: '用通过独立复核的现场标签校正基线评分。' },
    serializing_geojson: { title: '正在整理地图结果', detail: '生成可交互道路、候选廊道和环线图层。' },
    result_cache_hit: { title: '正在读取缓存结果', detail: '相同分析已完成，正在快速载入。' },
  };
  return stages[stage] ?? {
    title: `分析进行中 · ${progress}%`,
    detail: '后台任务仍在运行，可以离开页面后稍后返回。',
  };
}

function EvidenceTimeline({ history }: { history: ScaleTargetHistory | null }) {
  if (!history) return null;
  const stateLabels: Record<string, string> = {
    model_baseline: '模型基线', pending: '待独立复核', approved: '已批准', rejected: '已拒绝',
    superseded: '已被新证据取代', verified: '已验证', evidence_conflict: '证据冲突',
    human_supported: '人工支持', gps_supported: 'GPS 支持',
  };
  return <section className="scale-evidence-timeline">
    <header><div><span className="scale-kicker">Evidence ledger</span><h3>世界版本</h3></div>
      <code title={history.world_revision}>{history.world_revision.slice(7, 19)}</code></header>
    <p>{history.summary.approved_count} 已批准 · {history.summary.pending_count} 待复核 · {
      history.summary.conflict_count ?? 0} 冲突</p>
    <ol>{history.events.slice(-6).map((event) => <li key={`${event.kind}:${event.event_id}`}>
      <i className={`is-${event.state}`} />
      <div><strong>{event.kind === 'model' ? '卫星与规则模型' : event.kind === 'gps_aggregate'
        ? `GPS 聚合 · ${event.independent_support_count ?? 0} 个独立支持` : event.surface_class
          ? `现场观察 · ${event.surface_class}` : '现场观察'}</strong>
        <span>{stateLabels[event.state] ?? event.state}{event.geometry_corrected ? ' · 修正线形' : ''}{
          event.location_recorded ? ' · 已记录私有定位' : ''}</span></div>
      <time>{event.observed_at ? new Date(event.observed_at).toLocaleDateString('zh-CN') : '初始生成'}</time>
    </li>)}</ol>
  </section>;
}

function CandidateInspector({ properties }: {
  properties: ScaleCandidateProperties;
}) {
  return <>
    <span className="scale-kicker">Inferred corridor</span>
    <h2>{properties.candidate_type}</h2>
    <div className="scale-score"><strong>{Math.round(properties.confidence * 100)}</strong><span>候选置信度</span></div>
    <dl>
      <div><dt>验证状态</dt><dd>{properties.verification_state}</dd></div>
      {properties.evidence_ledger_summary && <div><dt>证据账本</dt><dd>{
        `${properties.evidence_ledger_summary.approved_count} / ${properties.evidence_ledger_summary.pending_count} / ${
          properties.evidence_ledger_summary.rejected_count} · 冲突 ${
          properties.evidence_ledger_summary.conflict_count ?? 0}`}</dd></div>}
      <div><dt>长度</dt><dd>{Math.round(properties.length_m)} m</dd></div>
      <div><dt>季节稳定性</dt><dd>{Math.round(properties.seasonal_stability * 100)}</dd></div>
      <div><dt>连接道路</dt><dd>{properties.connected_to.length}</dd></div>
      <div><dt>导航</dt><dd>{properties.navigable ? '可用' : '禁止'}</dd></div>
    </dl>
    <div className="scale-evidence"><h3>生成与限制</h3><p>{properties.generation_method}</p>
      {properties.limitations.map((value) => <p key={value}>{value}</p>)}</div>
  </>;
}

async function parseGpsFile(file: File): Promise<GeoJSON.LineString> {
  if (file.size > 5 * 1024 * 1024) throw new Error('轨迹文件不能超过 5 MB');
  const text = await file.text();
  if (file.name.toLowerCase().endsWith('.gpx')) {
    const xml = new DOMParser().parseFromString(text, 'application/xml');
    if (xml.querySelector('parsererror')) throw new Error('GPX 文件格式无效');
    const coordinates = Array.from(xml.querySelectorAll('trkpt, rtept')).map((point) => [
      Number(point.getAttribute('lon')), Number(point.getAttribute('lat')),
    ]);
    if (coordinates.some(([lon, lat]) => !Number.isFinite(lon) || !Number.isFinite(lat))) {
      throw new Error('GPX 坐标无效');
    }
    return { type: 'LineString', coordinates };
  }
  const value = JSON.parse(text);
  const geometry = value.type === 'Feature' ? value.geometry
    : value.type === 'FeatureCollection' ? value.features?.[0]?.geometry : value;
  if (geometry?.type !== 'LineString') throw new Error('请选择 LineString GeoJSON 或 GPX 轨迹');
  return geometry as GeoJSON.LineString;
}

function RouteInspector({ properties, routeId, scenario, twinStage, onScenario, onCreate }: {
  properties: ScaleRouteProperties;
  routeId: string;
  scenario: TwinScenario;
  twinStage: string | null;
  onScenario: (value: TwinScenario) => void;
  onCreate: (routeId: string) => Promise<void>;
}) {
  return <>
    <span className="scale-kicker">Scenic route</span>
    <h2>{properties.route_type} · {properties.route_shape}</h2>
    <div className="scale-score"><strong>{Math.round(properties.scenic_score * 100)}</strong><span>风景评分</span></div>
    <dl>
      <div><dt>距离</dt><dd>{properties.distance_km.toFixed(1)} km</dd></div>
      <div><dt>预计时间</dt><dd>{properties.estimated_minutes} min</dd></div>
      <div><dt>风险</dt><dd>{Math.round(properties.risk_score * 100)}</dd></div>
      <div><dt>未验证占比</dt><dd>{Math.round(properties.inferred_share * 100)}%</dd></div>
      <div><dt>导航</dt><dd>{properties.navigable ? '可用' : '探索预览'}</dd></div>
      {properties.evidence_ledger_summary && <div><dt>证据账本</dt><dd>{
        `${properties.evidence_ledger_summary.approved_count} 已批准 · ${
          properties.evidence_ledger_summary.pending_count} 待复核`}</dd></div>}
    </dl>
    <div className="scale-evidence"><h3>推荐依据</h3>
      {properties.explanations.map((value) => <p key={value}>{value}</p>)}</div>
    <div className="twin-create">
      <h3>路线数字孪生</h3>
      <div className="twin-scenarios">
        {([['clear', '晴朗'], ['after_rain', '雨后'], ['mist', '雾天']] as const).map(([value, label]) =>
          <button type="button" key={value} className={scenario === value ? 'is-active' : ''}
            onClick={() => onScenario(value)}>{label}</button>)}
      </div>
      <button type="button" className="scale-run" onClick={() => void onCreate(routeId)}
        disabled={Boolean(twinStage && twinStage !== 'completed' && !twinStage.includes('失败'))}>
        <Satellite size={16} />生成鸟瞰 + 伴随路线孪生
      </button>
      {twinStage && <p className="twin-stage">{twinStage}</p>}
    </div>
  </>;
}
