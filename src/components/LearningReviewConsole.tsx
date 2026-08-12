'use client';

import { useEffect, useState } from 'react';
import { BrainCircuit, Check, Download, Loader2, ShieldCheck, X } from 'lucide-react';
import {
  activateLearningModel, createTrainingJob, downloadLearningLabels, getLearningModels,
  getLearningReadiness, getLearningReviewQueue, getTrainingJob, getTrainingJobs,
  LearningModelCandidate, LearningReadiness, LearningReviewItem, resolveEvidenceConflict,
  reviewLearningFeedback, ScaleApiError, TrainingJob,
} from '@/lib/scaleClient';

export default function LearningReviewConsole({ onClose, onEvidenceChanged }: {
  onClose: () => void;
  onEvidenceChanged: (analysisId: string) => Promise<void>;
}) {
  const [token, setToken] = useState('');
  const [reviewerId, setReviewerId] = useState('');
  const [items, setItems] = useState<LearningReviewItem[]>([]);
  const [status, setStatus] = useState('输入独立复核凭据以读取私有证据队列');
  const [busy, setBusy] = useState(false);
  const [conflictItem, setConflictItem] = useState<LearningReviewItem | null>(null);
  const [adjudicationNote, setAdjudicationNote] = useState('');
  const [readiness, setReadiness] = useState<LearningReadiness | null>(null);
  const [modelVersion, setModelVersion] = useState('yangshi-field-v2');
  const [trainingJob, setTrainingJob] = useState<TrainingJob | null>(null);
  const [models, setModels] = useState<LearningModelCandidate[]>([]);
  const [activationReason, setActivationReason] = useState('现场验证发现偏差，回滚到上一可信版本');

  useEffect(() => {
    if (!trainingJob || !token || ['completed', 'failed'].includes(trainingJob.status)) return;
    const timer = window.setInterval(() => {
      void getTrainingJob(token, trainingJob.training_job_id).then((job) => {
        setTrainingJob(job);
        if (job.status === 'completed' && job.operation === 'activate') {
          void getLearningModels(token).then(setModels);
        }
        setStatus(job.status === 'completed' ? job.operation === 'activate'
          ? `模型已切换到 ${job.version}` : `模型 ${job.version} 已通过门槛并原子晋级`
          : job.status === 'failed' ? `训练未晋级：${job.error?.message ?? '未知错误'}`
            : `模型训练：${job.stage} · ${job.progress}%`);
      }).catch((error) => setStatus(error instanceof Error ? error.message : '训练状态读取失败'));
    }, 2000);
    return () => window.clearInterval(timer);
  }, [token, trainingJob]);

  const load = async () => {
    setBusy(true);
    try {
      const [queue, readinessValue, jobs, modelValues] = await Promise.all([
        getLearningReviewQueue(token), getLearningReadiness(token), getTrainingJobs(token, 1),
        getLearningModels(token),
      ]);
      setItems(queue.items); setReadiness(readinessValue); setTrainingJob(jobs[0] ?? null);
      setModels(modelValues);
      setStatus(`${queue.count} 条待复核现场证据`);
    } catch (error) {
      setStatus(error instanceof Error ? error.message : '无法读取复核队列');
    } finally { setBusy(false); }
  };

  const decide = async (item: LearningReviewItem, decision: 'approve' | 'reject') => {
    if (!reviewerId.trim()) { setStatus('请填写复核人标识'); return; }
    setBusy(true);
    try {
      await reviewLearningFeedback(token, item.feedback_id, decision, reviewerId.trim());
      await onEvidenceChanged(item.analysis_id);
      setReadiness(await getLearningReadiness(token));
      setItems((values) => values.filter((value) => value.feedback_id !== item.feedback_id));
      setStatus(decision === 'approve'
        ? item.learning_sample ? '证据已批准，地图已重算并可进入训练集' : '证据已批准，地图已重算'
        : '证据已拒绝，地图已从基线和剩余证据重算');
    } catch (error) {
      if (error instanceof ScaleApiError && error.code === 'EVIDENCE_CONFLICT_REQUIRES_ADJUDICATION') {
        setConflictItem(item);
        setStatus('该证据与已批准世界状态冲突，请填写理由并进行冲突裁决');
        return;
      }
      setStatus(error instanceof Error ? error.message : '复核提交失败');
    } finally { setBusy(false); }
  };

  const adjudicate = async (decision: 'keep_canonical' | 'accept_new') => {
    if (!conflictItem || adjudicationNote.trim().length < 3) {
      setStatus('冲突裁决必须填写至少 3 个字符的理由'); return;
    }
    setBusy(true);
    try {
      await resolveEvidenceConflict(token, conflictItem.feedback_id, decision, reviewerId.trim(),
        adjudicationNote.trim());
      await onEvidenceChanged(conflictItem.analysis_id);
      setReadiness(await getLearningReadiness(token));
      setItems((values) => values.filter((value) => value.feedback_id !== conflictItem.feedback_id));
      setConflictItem(null); setAdjudicationNote('');
      setStatus(decision === 'accept_new' ? '新证据已接受，旧批准证据已保留审计记录并被取代'
        : '已保留当前可信世界，新冲突证据被拒绝');
    } catch (error) {
      setStatus(error instanceof Error ? error.message : '冲突裁决失败');
    } finally { setBusy(false); }
  };

  const startTraining = async () => {
    if (!reviewerId.trim()) { setStatus('请填写训练发起人标识'); return; }
    setBusy(true);
    try {
      const job = await createTrainingJob(token, modelVersion.trim(), reviewerId.trim());
      setTrainingJob(job); setStatus(`候选模型 ${job.version} 已排队`);
    } catch (error) {
      setStatus(error instanceof Error ? error.message : '训练任务创建失败');
    } finally { setBusy(false); }
  };

  const activateModel = async (version: string) => {
    if (!reviewerId.trim()) { setStatus('请填写模型切换操作人'); return; }
    if (activationReason.trim().length < 3) { setStatus('请填写模型切换原因'); return; }
    setBusy(true);
    try {
      const job = await activateLearningModel(token, version, reviewerId.trim(),
        activationReason.trim());
      setTrainingJob(job); setStatus(`模型 ${version} 切换任务已排队`);
    } catch (error) {
      setStatus(error instanceof Error ? error.message : '模型切换失败');
    } finally { setBusy(false); }
  };

  return <section className="learning-review-console">
    <header><div><span className="scale-kicker">Trusted learning gate</span>
      <h2><ShieldCheck size={20} />独立复核台</h2><p>{status}</p></div>
      <button type="button" onClick={onClose}><X size={16} />关闭</button></header>
    <div className="learning-review-auth">
      <label>复核人<input value={reviewerId} placeholder="姓名或内部账号"
        onChange={(event) => setReviewerId(event.target.value)} /></label>
      <label>审核令牌<input type="password" value={token} autoComplete="off"
        onChange={(event) => setToken(event.target.value)} /></label>
      <button type="button" disabled={!token || busy} onClick={() => void load()}>
        {busy ? <Loader2 className="is-spinning" size={15} /> : <ShieldCheck size={15} />}读取队列</button>
      <button type="button" disabled={!token || busy} onClick={() => void downloadLearningLabels(token)}>
        <Download size={15} />下载已批准 CSV</button>
    </div>
    {readiness && <LearningReadinessPanel value={readiness} version={modelVersion}
      onVersionChange={setModelVersion} job={trainingJob} busy={busy}
      onStart={() => void startTraining()} models={models} activationReason={activationReason}
      onActivationReasonChange={setActivationReason}
      onActivate={(version) => void activateModel(version)} />}
    {conflictItem && <div className="learning-conflict-adjudication">
      <strong>冲突裁决 · {conflictItem.target_id}</strong>
      <p>“接受新证据”会取代该对象已有的批准证据；所有旧记录仍保留在审计账本中。</p>
      <textarea value={adjudicationNote} maxLength={1000} placeholder="说明现场时间、证据质量与裁决依据…"
        onChange={(event) => setAdjudicationNote(event.target.value)} />
      <div><button type="button" disabled={busy} onClick={() => void adjudicate('keep_canonical')}>
        保留当前世界</button><button type="button" className="is-approve" disabled={busy}
          onClick={() => void adjudicate('accept_new')}>接受新证据</button></div>
    </div>}
    <div className="learning-review-list">{items.map((item) => <article key={item.feedback_id}>
      <div><strong>{item.target_id}</strong><span>{item.observed_at}</span></div>
      <dl><div><dt>路面</dt><dd>{item.surface_class || '未填写'}</dd></div>
        <div><dt>采集人</dt><dd>{item.observer_id || '匿名地图反馈'}</dd></div>
        <div><dt>任务包</dt><dd>{item.mission_id ? item.mission_id.slice(0, 8) : '在线提交'}</dd></div>
        {item.mission_id && <div><dt>任务来源</dt><dd>{item.source_model_version || '未知模型'}{
          item.mission_stale ? ' · 已过期，需重点核验' : ' · 与导出修订一致'}</dd></div>}
        <div><dt>可通行</dt><dd>{item.passable_by.join('、') || '—'}</dd></div>
        <div><dt>不可通行</dt><dd>{item.not_passable_by.join('、') || '—'}</dd></div>
        <div><dt>现场定位</dt><dd>{item.field_location
          ? `${item.field_location.coordinates[1].toFixed(5)}, ${item.field_location.coordinates[0].toFixed(5)} · ±${Math.round(item.location_accuracy_m ?? 0)}m`
          : '未记录'}</dd></div>
        {item.learning_sample && <div><dt>数据分组</dt><dd>{String(item.learning_sample.split)} · {
          String(item.learning_sample.geometry_cell)}</dd></div>}</dl>
      {item.note && <p>{item.note}</p>}
      <footer><button type="button" className="is-reject" disabled={busy}
        onClick={() => void decide(item, 'reject')}><X size={14} />拒绝</button>
        <button type="button" className="is-approve" disabled={busy || Boolean(item.observer_id &&
          item.observer_id.trim().toLocaleLowerCase() === reviewerId.trim().toLocaleLowerCase())}
          title={item.observer_id === reviewerId.trim() ? '采集人不能复核自己的标签' : undefined}
          onClick={() => void decide(item, 'approve')}><Check size={14} />批准证据</button></footer>
    </article>)}</div>
  </section>;
}

function LearningReadinessPanel({ value, version, onVersionChange, job, busy, onStart, models,
  activationReason, onActivationReasonChange, onActivate }: {
  value: LearningReadiness; version: string; onVersionChange: (value: string) => void;
  job: TrainingJob | null; busy: boolean; onStart: () => void;
  models: LearningModelCandidate[]; activationReason: string;
  onActivationReasonChange: (value: string) => void; onActivate: (version: string) => void;
}) {
  const labels: Record<string, string> = { hiking: '徒步', gravel_bike: 'Gravel',
    passenger_car: '汽车', four_wheel_drive: '四驱' };
  return <section className="learning-readiness">
    <header><div><strong>训练就绪度</strong><span>{value.approved_sample_count} 条已批准样本</span></div>
      <b className={value.production_training_ready ? 'is-ready' : ''}>{
        value.production_training_ready ? '可启动候选模型训练' : '继续采集'}</b></header>
    <div className="learning-readiness-splits">{Object.entries(value.overall_splits).map(([split, item]) =>
      <div key={split}><span>{split}</span><strong>{item.current}/{item.required}</strong>
        <i><em style={{ width: `${Math.min(100, item.current / item.required * 100)}%` }} /></i></div>)}</div>
    <div className="learning-readiness-targets">{Object.entries(value.targets).map(([activity, item]) =>
      <div key={activity} className={item.ready ? 'is-ready' : ''}><strong>{labels[activity]}</strong>
        <span>{Object.entries(item.splits).map(([split, count]) => `${split[0].toUpperCase()} ${
          count.current}/${count.required}`).join(' · ')}</span>
        <small>{item.class_balance_met ? '正负类别齐全' : '训练/测试仍缺正或负类别'}</small></div>)}</div>
    <footer>模型训练后仍须满足冻结测试集 Macro‑F1 ≥ {
      value.frozen_test_macro_f1_required.toFixed(2)} 才能晋级生产。</footer>
    <div className="learning-training-controls"><input value={version} maxLength={80}
      aria-label="候选模型版本" onChange={(event) => onVersionChange(event.target.value)} />
      <button type="button" disabled={!value.production_training_ready || busy || !version.trim()
        || Boolean(job && !['completed', 'failed'].includes(job.status))} onClick={onStart}>
        {job && !['completed', 'failed'].includes(job.status)
          ? <Loader2 className="is-spinning" size={14} /> : <BrainCircuit size={14} />}训练并验证</button></div>
    {job && <div className={`learning-training-job is-${job.status}`}><span>{job.version}</span>
      <strong>{job.stage} · {job.progress}%</strong>
      {job.metrics && <small>{Object.entries(job.metrics).filter(([, score]) => typeof score === 'number')
        .map(([name, score]) => `${name.replace('_label', '')} ${Number(score).toFixed(3)}`).join(' · ')}</small>}
      {job.error && <small>{job.error.message}</small>}</div>}
    {models.length > 0 && <div className="learning-model-rollback"><strong>可信模型版本</strong>
      <input value={activationReason} maxLength={1000} aria-label="模型切换原因"
        onChange={(event) => onActivationReasonChange(event.target.value)} />
      <div>{models.map((model) => <article key={model.version}>
        <span>{model.version}{model.active ? ' · 当前' : ''}</span>
        <small>{Object.entries(model.metrics).filter(([, score]) => typeof score === 'number')
          .map(([name, score]) => `${name.replace('_label', '')} ${Number(score).toFixed(3)}`).join(' · ')}</small>
        <button type="button" disabled={model.active || busy || Boolean(job &&
          !['completed', 'failed'].includes(job.status))} onClick={() => onActivate(model.version)}>
          {model.active ? '已启用' : '切换到此版本'}</button>
      </article>)}</div></div>}
  </section>;
}
