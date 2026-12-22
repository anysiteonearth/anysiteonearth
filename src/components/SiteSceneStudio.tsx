'use client';

import { useEffect, useMemo, useRef, useState } from 'react';
import { BoxSelect, Download, Eye, EyeOff, Loader2, Save, Share2, Sparkles } from 'lucide-react';
import {
  getSiteScene, getSiteSceneResult, saveSiteSceneRevision, siteSceneAssetUrl, startSiteScene,
} from '@/lib/scaleClient';
import { Region, ScaleSeason, SiteSceneManifest, SiteSceneObject, SiteSceneOperation } from '@/types';

type SceneSource = SiteSceneManifest['sources'][number];

const SOURCE_STATES: Record<string, string> = {
  observed: '观测', partially_observed: '部分观测', observed_satellite: '卫星观测',
  no_records: '此范围没有建筑记录，不代表现场没有建筑', unavailable: '来源不可用，已留空',
  inferred: '推断', simulated_visualization: '推断',
};

const HEIGHT_SOURCES: Record<string, string> = {
  osm_height: '标注高度', osm_levels: '按标注层数估算', assumed_default: '无标注，按 6 m 假定',
};

function sourceDetails(source: SceneSource): string[] {
  const details = [SOURCE_STATES[source.state] ?? source.state];
  if (source.shown_count) details.push(`${source.shown_count} / ${source.mapped_count} 栋`);
  if (source.observed_fraction !== undefined && source.observed_fraction < 1) {
    details.push(`有效采样 ${Math.floor(source.observed_fraction * 100)}%`);
  }
  if (source.native_resolution_m) details.push(`原始分辨率约 ${source.native_resolution_m} m`);
  if (source.display_resolution_m) details.push(`显示约 ${source.display_resolution_m} m 一格`);
  if (source.captured_at !== undefined && source.state !== 'unavailable' && source.state !== 'no_records') {
    details.push(`采集时间：${source.captured_at ?? '未知'}`);
  }
  return details;
}

function objectLabel(object: SiteSceneObject): string {
  return `${object.kind === 'building' ? '建筑' : '植被'} ${object.id.split(/[:/]/).slice(object.id.includes(':osm:') ? 3 : 1).join('/')}`;
}

const DEFAULT_CENTER = { lat: 27.596, lng: 111.826 };

function oneKilometreBounds(lat: number, lng: number): Region {
  const halfLat = .5 / 110.54;
  const halfLng = .5 / (111.32 * Math.cos(lat * Math.PI / 180));
  return { west: lng - halfLng, east: lng + halfLng, south: lat - halfLat, north: lat + halfLat };
}

export default function SiteSceneStudio() {
  const viewerRef = useRef<HTMLIFrameElement>(null);
  const [lat, setLat] = useState(DEFAULT_CENTER.lat);
  const [lng, setLng] = useState(DEFAULT_CENTER.lng);
  const [season, setSeason] = useState<ScaleSeason>('summer');
  const [sceneId, setSceneId] = useState('');
  const [viewToken, setViewToken] = useState('');
  const [editToken, setEditToken] = useState('');
  const [stage, setStage] = useState('选择坐标并生成一个 1×1 km Gaussian 世界');
  const [progress, setProgress] = useState(0);
  const [manifest, setManifest] = useState<SiteSceneManifest | null>(null);
  const [selectedId, setSelectedId] = useState('');
  const [pending, setPending] = useState<SiteSceneOperation[]>([]);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');

  useEffect(() => {
    const query = new URLSearchParams(window.location.search);
    const id = query.get('scene') ?? '';
    const view = query.get('view') ?? '';
    const requestedLat = Number(query.get('lat'));
    const requestedLng = Number(query.get('lng'));
    if (Number.isFinite(requestedLat) && requestedLat >= -90 && requestedLat <= 90) setLat(requestedLat);
    if (Number.isFinite(requestedLng) && requestedLng >= -180 && requestedLng <= 180) setLng(requestedLng);
    if (!id || !view) return;
    setSceneId(id); setViewToken(view);
    setEditToken(window.localStorage.getItem(`scene-edit:${id}`) ?? '');
    setStage('正在载入私密场景…');
  }, []);

  useEffect(() => {
    if (!sceneId || !viewToken || manifest) return;
    let cancelled = false;
    const poll = async () => {
      try {
        const status = await getSiteScene(sceneId, viewToken);
        if (cancelled) return;
        setStage(status.stage); setProgress(status.progress);
        if (status.status === 'completed') {
          const result = await getSiteSceneResult(sceneId, viewToken);
          if (!cancelled) { setManifest(result.manifest); setStage('场景已可编辑'); }
          return;
        }
        if (status.status === 'failed') {
          setError(status.error?.message ?? '场景生成失败'); return;
        }
        window.setTimeout(poll, 1600);
      } catch (requestError) {
        if (!cancelled) setError(requestError instanceof Error ? requestError.message : '场景服务不可用');
      }
    };
    void poll();
    return () => { cancelled = true; };
  }, [manifest, sceneId, viewToken]);

  const selected = useMemo(() => manifest?.objects.find((item) => item.id === selectedId) ?? null,
    [manifest, selectedId]);
  const inferred = useMemo(() => manifest?.objects.filter((item) => item.provenance.state === 'inferred') ?? [],
    [manifest]);
  const inferredVisible = inferred.some((item) => item.visible);
  const gaussianUrl = manifest ? siteSceneAssetUrl(manifest.gaussian.asset, viewToken) : '';
  const viewerUrl = gaussianUrl
    ? `/splat-viewer/index.html?content=${encodeURIComponent(gaussianUrl)}&lang=zh-CN&budget=3&nofx`
    : '';

  const generate = async () => {
    setBusy(true); setError(''); setManifest(null); setProgress(0); setPending([]);
    try {
      const credentials = await startSiteScene(oneKilometreBounds(lat, lng), Math.floor(Date.now() / 1000), season);
      setSceneId(credentials.sceneId); setViewToken(credentials.viewToken); setEditToken(credentials.editToken);
      window.localStorage.setItem(`scene-edit:${credentials.sceneId}`, credentials.editToken);
      const query = new URLSearchParams({ scene: credentials.sceneId, view: credentials.viewToken });
      window.history.replaceState(null, '', `/studio?${query}`);
      setStage('waiting_for_worker');
    } catch (requestError) {
      setError(requestError instanceof Error ? requestError.message : '无法创建场景');
    } finally { setBusy(false); }
  };

  const queueObjectChange = (object: SiteSceneObject, patch: Partial<SiteSceneObject['transform']>) => {
    if (!manifest) return;
    const transform = { ...object.transform, ...patch };
    setManifest({ ...manifest, objects: manifest.objects.map((item) =>
      item.id === object.id ? { ...item, transform } : item) });
    setPending((items) => [...items.filter((item) => !(item.type === 'transform_group' &&
      item.target_ids.includes(object.id))), { type: 'transform_group', target_ids: [object.id], payload: transform }]);
  };

  const toggleVisibility = (object: SiteSceneObject) => {
    if (!manifest) return;
    const visible = !object.visible;
    setManifest({ ...manifest, objects: manifest.objects.map((item) =>
      item.id === object.id ? { ...item, visible } : item) });
    setPending((items) => [...items, { type: 'set_visibility', target_ids: [object.id], payload: { visible } }]);
  };

  const queueOpacity = (object: SiteSceneObject, opacity: number) => {
    if (!manifest) return;
    setManifest({ ...manifest, objects: manifest.objects.map((item) => item.id === object.id
      ? { ...item, appearance: { ...item.appearance, opacity } } : item) });
    setPending((items) => [...items.filter((item) => !(item.type === 'set_splat_properties' &&
      item.target_ids.includes(object.id))), {
      type: 'set_splat_properties', target_ids: [object.id], payload: { opacity },
    }]);
  };

  const save = async (operations = pending) => {
    if (!manifest || !operations.length || !editToken) return;
    setBusy(true); setError('');
    try {
      const result = await saveSiteSceneRevision(sceneId, editToken, manifest.revision, operations);
      setManifest(result.manifest); setPending([]); setStage(`revision ${result.revision} 已保存`);
    } catch (requestError) {
      setError(requestError instanceof Error ? requestError.message : '保存失败');
    } finally { setBusy(false); }
  };

  const toggleInferred = () => save([...pending, {
    type: 'set_visibility', target_ids: inferred.map((item) => item.id), payload: { visible: !inferredVisible },
  }]);

  const share = async () => {
    await navigator.clipboard.writeText(`${window.location.origin}/studio?scene=${sceneId}&view=${viewToken}`);
    setStage('只读私密链接已复制；编辑密钥不会包含在链接中');
  };

  const exportPng = () => {
    const canvas = viewerRef.current?.contentDocument?.querySelector('canvas');
    if (!canvas) { setError('Gaussian 视图尚未完成载入'); return; }
    try {
      const link = document.createElement('a');
      link.download = `site-scene-${sceneId}-r${manifest?.revision ?? 0}.png`;
      link.href = canvas.toDataURL('image/png'); link.click();
    } catch { setError('当前图形后端不支持直接截图，请使用浏览器截图作为降级方案'); }
  };

  return <main className="studio-shell">
    <header className="studio-header">
      <div><span className="scale-kicker">GENERATIVE GEOGRAPHIC WORLD · 3DGS</span>
        <h1>现场场景编辑器</h1><p>{stage}</p></div>
      <div className="studio-actions">
        {manifest && <><button onClick={share}><Share2 size={15} />分享</button>
          <button onClick={exportPng}><Download size={15} />PNG</button>
          <button className="is-primary" disabled={!pending.length || busy || !editToken} onClick={() => save()}>
            {busy ? <Loader2 className="is-spinning" size={15} /> : <Save size={15} />}
            保存{pending.length ? ` (${pending.length})` : ''}</button></>}
      </div>
    </header>

    {!sceneId && <section className="studio-launch">
      <Sparkles size={30} /><h2>生成第一个 Gaussian 世界</h2>
      <p>地形来自约 30 m 高程，建筑来自 OpenStreetMap。没有数据的地方留空，推断内容默认关闭。</p>
      <div className="studio-fields"><label>纬度<input type="number" step="0.0001" value={lat}
        onChange={(event) => setLat(Number(event.target.value))} /></label>
        <label>经度<input type="number" step="0.0001" value={lng}
          onChange={(event) => setLng(Number(event.target.value))} /></label>
        <label>季节<select value={season} onChange={(event) => setSeason(event.target.value as ScaleSeason)}>
          <option value="spring">春</option><option value="summer">夏</option>
          <option value="autumn">秋</option><option value="winter">冬</option></select></label></div>
      <button className="studio-generate" disabled={busy} onClick={generate}>
        {busy ? <Loader2 className="is-spinning" size={17} /> : <Sparkles size={17} />}生成 1×1 km 场景</button>
    </section>}

    {sceneId && !manifest && <section className="studio-loading"><Loader2 className="is-spinning" size={30} />
      <strong>{progress}%</strong><div><i style={{ width: `${progress}%` }} /></div></section>}

    {manifest && <section className="studio-workspace">
      <aside className="studio-tree"><div className="studio-pane-title"><BoxSelect size={15} />场景对象</div>
        <button className={!selectedId ? 'is-active' : ''} onClick={() => setSelectedId('')}>全部 Gaussian
          <small>{manifest.gaussian.count.toLocaleString()}</small></button>
        {inferred.length > 0 && <button aria-pressed={inferredVisible} disabled={busy || !editToken}
          onClick={toggleInferred}><span>推断图层</span>
          <small className="truth-inferred">{inferredVisible ? '已显示' : '已关闭'}</small></button>}
        {manifest.objects.map((object) => <button key={object.id}
          className={selectedId === object.id ? 'is-active' : ''} onClick={() => setSelectedId(object.id)}>
          <span>{objectLabel(object)}</span>
          <small className={`truth-${object.provenance.state}`}>{object.provenance.state}</small></button>)}
      </aside>
      <div className="studio-viewport"><iframe ref={viewerRef} key={gaussianUrl} src={viewerUrl}
        title="3D Gaussian scene" allow="fullscreen; xr-spatial-tracking" />
        <span className="studio-watermark">{inferredVisible ? '含推断内容' : '仅显示观测来源'} · 非测绘真值 · revision {manifest.revision}</span></div>
      <aside className="studio-inspector"><div className="studio-pane-title">属性与来源</div>
        {selected ? <><h2>{selected.id}</h2><p>{selected.provenance.geometry} · 置信度 {Math.round(selected.provenance.confidence * 100)}%
            {selected.height_m !== undefined && <><br />高 {selected.height_m} m（{HEIGHT_SOURCES[selected.provenance.height ?? ''] ?? '来源未知'}）</>}</p>
          <div className="studio-vector"><label>X<input type="number" value={selected.transform.position[0]}
            onChange={(event) => queueObjectChange(selected, { position: [Number(event.target.value), selected.transform.position[1], selected.transform.position[2]] })} /></label>
            <label>Y<input type="number" value={selected.transform.position[1]}
              onChange={(event) => queueObjectChange(selected, { position: [selected.transform.position[0], Number(event.target.value), selected.transform.position[2]] })} /></label>
            <label>Z<input type="number" value={selected.transform.position[2]}
              onChange={(event) => queueObjectChange(selected, { position: [selected.transform.position[0], selected.transform.position[1], Number(event.target.value)] })} /></label></div>
          <div className="studio-vector"><label>旋转 Y°<input type="number" value={selected.transform.rotation[1]}
            onChange={(event) => queueObjectChange(selected, { rotation: [selected.transform.rotation[0], Number(event.target.value), selected.transform.rotation[2]] })} /></label>
            <label>缩放<input type="number" min="0.1" step="0.1" value={selected.transform.scale[0]}
              onChange={(event) => { const scale = Math.max(.1, Number(event.target.value)); queueObjectChange(selected, { scale: [scale, scale, scale] }); }} /></label>
            <label>透明度<input type="number" min="0.05" max="1" step="0.05" value={selected.appearance?.opacity ?? 1}
              onChange={(event) => queueOpacity(selected, Math.max(.05, Math.min(1, Number(event.target.value))))} /></label></div>
          <button className="studio-wide" onClick={() => toggleVisibility(selected)}>
            {selected.visible ? <EyeOff size={15} /> : <Eye size={15} />}{selected.visible ? '隐藏对象' : '恢复对象'}</button>
          <button className="studio-wide" disabled={!manifest.capabilities.ai_gaussian_edit}>
            <Sparkles size={15} />AI 局部重绘{!manifest.capabilities.ai_gaussian_edit && '（需 GPU）'}</button></>
          : <><h2>SiteScene {manifest.version}</h2><dl><div><dt>范围</dt><dd>{Math.round(manifest.extent_m.width)}×{Math.round(manifest.extent_m.height)} m</dd></div>
            <div><dt>主表示</dt><dd>{manifest.gaussian.format}</dd></div><div><dt>原型</dt><dd>{manifest.archetype}</dd></div></dl>
            <h3>数据来源</h3>{manifest.sources.map((source) => <p key={source.name}><strong>{source.name}</strong>
              {sourceDetails(source).map((detail) => <span key={detail}><br />{detail}</span>)}</p>)}</>}
      </aside>
    </section>}
    {error && <div className="studio-error">{error}</div>}
  </main>;
}
