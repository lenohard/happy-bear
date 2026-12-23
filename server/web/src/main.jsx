import { createRoot } from 'react-dom/client';
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';
import { apiDelete, apiGet, apiPost, apiPut } from './api.js';

const DASH_URL = 'https://dashscope.aliyuncs.com/compatible-mode/v1';
const PROTOCOL_DEFAULTS = { chat: DASH_URL, response: DASH_URL, message: DASH_URL };
const PROTOCOL_PATH = { chat: '/chat/completions', response: '/responses', message: '/messages' };
const TYPE_LABEL = { transcribe: '转录', summary: '摘要', transcribe_summary: '转录并摘要' };
const STATUS_LABEL = { queued: '排队', running: '进行中', succeeded: '完成', failed: '失败', canceled: '已取消' };
const notified = new Set();
const roots = new Map();

function normalizeBase(value) {
  let base = String(value || '').trim().replace(/\/+$/, '');
  ['/chat/completions', '/responses', '/messages', '/models'].forEach((suffix) => {
    if (base.endsWith(suffix)) base = base.slice(0, -suffix.length).replace(/\/+$/, '');
  });
  return base;
}

function endpointUrl(baseUrl, protocol) {
  return normalizeBase(baseUrl) + (PROTOCOL_PATH[protocol] || PROTOCOL_PATH.chat);
}

function providerOf(model) {
  if (model && model.provider) return model.provider;
  const id = typeof model === 'string' ? model : (model && model.id) || '';
  const slash = id.indexOf('/');
  return slash > 0 ? id.slice(0, slash) : '';
}

function hintsText(value) {
  return String(value || '').split(/[,，\s]+/).map((item) => item.trim()).filter(Boolean);
}

function Modal({ title, children, onClose, tall }) {
  const dialogRef = useRef(null);
  useLayoutEffect(() => {
    const dialog = dialogRef.current;
    dialog.showModal();
    return () => dialog.close();
  }, []);
  return (
    <dialog ref={dialogRef} className="ai-modal-root" aria-label={title}
      onCancel={(event) => { event.preventDefault(); onClose(); }}
      onClick={(event) => { if (event.target === event.currentTarget) onClose(); }}>
      <div className={`ai-modal${tall ? ' tall' : ''}`}>
        <div className="ai-modal-head">
          <h2>{title}</h2>
          <button className="icon-btn" type="button" onClick={onClose} aria-label="关闭">✕</button>
        </div>
        <div className="ai-modal-body">{children}</div>
      </div>
    </dialog>
  );
}

function SettingsView() {
  const [config, setConfig] = useState(null);
  const [draft, setDraft] = useState(null);
  const [apiKey, setApiKey] = useState('');
  const [sonioxKey, setSonioxKey] = useState('');
  const [showKey, setShowKey] = useState(false);
  const [showSoniox, setShowSoniox] = useState(false);
  const [status, setStatus] = useState('');
  const [models, setModels] = useState([]);
  const [filter, setFilter] = useState('');
  const [note, setNote] = useState('');
  const [busy, setBusy] = useState('');
  const [error, setError] = useState('');
  const keyDirty = useRef(false);
  const sonioxDirty = useRef(false);
  const apiKeyRef = useRef('');
  const sonioxKeyRef = useRef('');
  const urlTouched = useRef(false);
  const timer = useRef(0);
  const seq = useRef(0);
  const draftRef = useRef(null);

  useEffect(() => {
    let live = true;
    apiGet('/v1/library/ai/config').then((data) => {
      if (!live) return;
      setConfig(data);
      const next = {
        baseUrl: data.baseUrl,
        protocol: data.protocol,
        model: data.model,
        reasoningEffort: data.reasoningEffort || '',
        sonioxModel: data.sonioxModel,
        languageHints: (data.languageHints || []).join(', ')
      };
      draftRef.current = next;
      setDraft(next);
    }).catch((err) => { if (live) setError(err.message); });
    return () => { live = false; window.clearTimeout(timer.current); };
  }, []);

  function remember(next) {
    draftRef.current = next;
    setDraft(next);
  }

  async function save(next = draftRef.current) {
    const token = ++seq.current;
    setStatus('保存中…');
    const body = {
      baseUrl: next.baseUrl,
      protocol: next.protocol,
      reasoningEffort: next.reasoningEffort,
      sonioxModel: next.sonioxModel,
      languageHints: hintsText(next.languageHints)
    };
    // An empty model keeps the saved one, so the list can be fetched before a
    // model has been chosen.
    if (String(next.model || '').trim()) body.model = next.model;
    if (keyDirty.current) body.apiKey = apiKeyRef.current;
    if (sonioxDirty.current) body.sonioxApiKey = sonioxKeyRef.current;
    try {
      const saved = await apiPut('/v1/library/ai/config', body);
      if (token !== seq.current) return saved;
      setConfig(saved);
      if (keyDirty.current) { keyDirty.current = false; apiKeyRef.current = ''; setApiKey(''); }
      if (sonioxDirty.current) { sonioxDirty.current = false; sonioxKeyRef.current = ''; setSonioxKey(''); }
      setStatus('已保存 ✓');
      setError('');
      return saved;
    } catch (err) {
      if (token === seq.current) { setStatus('保存失败'); setError(err.message); }
      throw err;
    }
  }

  function schedule(next) {
    remember(next);
    setStatus('保存中…');
    window.clearTimeout(timer.current);
    timer.current = window.setTimeout(() => { save(next).catch(() => {}); }, 600);
  }

  async function saveNow() {
    window.clearTimeout(timer.current);
    return save(draftRef.current);
  }

  function onProtocol(protocol) {
    const next = { ...draft, protocol };
    if (!urlTouched.current && normalizeBase(draft.baseUrl) === normalizeBase(PROTOCOL_DEFAULTS[draft.protocol] || '')) {
      next.baseUrl = PROTOCOL_DEFAULTS[protocol] || draft.baseUrl;
    }
    schedule(next);
  }

  async function loadModels(done) {
    // Listing the models must not depend on the save succeeding (for example
    // while the model field is still empty), so a failed save is only reported.
    let saveError = '';
    try { await saveNow(); } catch (err) { saveError = err.message; }
    try {
      const data = await apiGet('/v1/library/ai/models');
      const list = data.models || [];
      setModels(list);
      setNote(saveError ? `${done(list.length)}（配置未保存：${saveError}）` : done(list.length));
    } catch (err) {
      setNote(err.message);
    }
  }

  async function refreshModels() {
    setBusy('models');
    setNote('');
    try {
      await loadModels((count) => `已刷新 ${count} 个模型`);
    } finally {
      setBusy('');
    }
  }

  const filtered = useMemo(() => {
    const query = filter.trim().toLowerCase();
    if (!query) return models;
    return models.filter((model) => [model.id, model.name, model.provider, providerOf(model)].join(' ').toLowerCase().includes(query));
  }, [models, filter]);

  if (error && !draft) return <div className="error-box"><strong>模型设置加载失败</strong><p>{error}</p></div>;
  if (!draft || !config) return <p className="detail-sub">正在加载模型设置…</p>;

  const keyStatus = apiKey ? '已填写待保存' : (config.hasApiKey ? '已保存' : '未设置');
  const sonioxStatus = sonioxKey ? '已填写待保存' : (config.hasSonioxApiKey ? '已保存' : '未设置');

  return (
    <div className="ai-settings">
      <div className="ai-page-head">
        <div>
          <h1>模型设置</h1>
          <p>连接和模型会自动保存。密钥只留在服务器上。</p>
        </div>
        <span className={status === '保存失败' ? 'ai-save-bad' : 'ai-save-ok'} aria-live="polite">{status}</span>
      </div>
      {error ? <p className="ai-error">{error}</p> : null}

      <section className="ai-card">
        <h2>连接</h2>
        <label className="ai-field">
          <span className="ai-field-label">Base URL</span>
          <span className="ai-input-row">
            <input value={draft.baseUrl} autoComplete="off" spellCheck="false" onChange={(event) => { urlTouched.current = true; schedule({ ...draft, baseUrl: event.target.value }); }} />
            <button className="btn btn-sm" type="button" onClick={() => { urlTouched.current = false; schedule({ ...draft, baseUrl: DASH_URL, protocol: 'chat', model: 'qwen3.7-plus' }); }}>默认</button>
          </span>
          <span className="ai-endpoint-note">实际请求：{endpointUrl(draft.baseUrl, draft.protocol)}</span>
        </label>
        <label className="ai-field">
          <span className="ai-field-label">协议</span>
          <select value={draft.protocol} onChange={(event) => onProtocol(event.target.value)}>
            <option value="chat">Chat Completions</option>
            <option value="response">Responses</option>
            <option value="message">Messages</option>
          </select>
          <span className="ai-field-note">路径 {PROTOCOL_PATH[draft.protocol]}</span>
        </label>
        <label className="ai-field">
          <span className="ai-field-label">API Key <em>{keyStatus}</em></span>
          <span className="ai-input-row">
            <input type={showKey ? 'text' : 'password'} value={apiKey} autoComplete="off" spellCheck="false" placeholder={config.hasApiKey ? '已保存，留空则保留' : '未设置'} onChange={(event) => { keyDirty.current = true; apiKeyRef.current = event.target.value; setApiKey(event.target.value); schedule(draftRef.current); }} />
            <button className="btn btn-sm" type="button" onClick={() => setShowKey((value) => !value)}>{showKey ? '隐藏' : '显示'}</button>
          </span>
        </label>
        <div className="ai-actions">
          <button className="btn btn-primary btn-sm" type="button" disabled={busy === 'test'} onClick={async () => {
            setBusy('test');
            setNote('');
            try {
              await loadModels((count) => `连接成功 — ${count} 个模型可用`);
            } finally {
              setBusy('');
            }
          }}>{busy === 'test' ? '测试中…' : '测试连接'}</button>
          {note ? <span className="ai-field-note">{note}</span> : null}
        </div>
      </section>

      <section className="ai-card">
        <h2>模型</h2>
        <label className="ai-field">
          <span className="ai-field-label">当前模型</span>
          <input value={draft.model} autoComplete="off" spellCheck="false" onChange={(event) => schedule({ ...draft, model: event.target.value })} />
          <span className="ai-field-note">可在下方列表中点击选用，或手动输入；留空则保留已保存的模型</span>
        </label>
        <label className="ai-field">
          <span className="ai-field-label">思考强度</span>
          <select value={draft.reasoningEffort} onChange={(event) => schedule({ ...draft, reasoningEffort: event.target.value })}>
            <option value="">默认</option>
            <option value="none">禁用</option>
            <option value="low">低</option>
            <option value="medium">中</option>
            <option value="high">高</option>
          </select>
          <span className="ai-field-note">仅对支持推理的模型生效</span>
        </label>
        <div className="ai-browser-controls">
          <input value={filter} placeholder="搜索模型" aria-label="搜索模型" onChange={(event) => setFilter(event.target.value)} />
          <button className="btn btn-sm" type="button" disabled={busy === 'models'} onClick={refreshModels}>{busy === 'models' ? '加载中…' : '刷新'}</button>
          <span>{filtered.length} / {models.length} 个</span>
        </div>
        <div className="ai-model-list" role="listbox" aria-label="模型列表">
          {models.length === 0 ? <p className="ai-field-note">获取模型列表：{normalizeBase(draft.baseUrl)}/models</p> : null}
          {filtered.map((model) => {
            const active = model.id === draft.model;
            return (
              <button key={model.id} type="button" role="option" aria-selected={active} className={`ai-model-row${active ? ' active' : ''}`} onClick={() => schedule({ ...draft, model: model.id })}>
                <span className="ai-mark">{active ? '✓' : ''}</span>
                <span className="ai-model-id">{model.id}</span>
                <span className="ai-model-provider">{providerOf(model)}</span>
              </button>
            );
          })}
        </div>
      </section>

      <section className="ai-card">
        <h2>转录</h2>
        <label className="ai-field">
          <span className="ai-field-label">Soniox API Key <em>{sonioxStatus}</em></span>
          <span className="ai-input-row">
            <input type={showSoniox ? 'text' : 'password'} value={sonioxKey} autoComplete="off" spellCheck="false" placeholder={config.hasSonioxApiKey ? '已保存，留空则保留' : '未设置'} onChange={(event) => { sonioxDirty.current = true; sonioxKeyRef.current = event.target.value; setSonioxKey(event.target.value); schedule(draftRef.current); }} />
            <button className="btn btn-sm" type="button" onClick={() => setShowSoniox((value) => !value)}>{showSoniox ? '隐藏' : '显示'}</button>
          </span>
          <span className="ai-field-note">留空不会清除已保存的密钥。未填写时，服务器上的 SONIOX_API_KEY 仍可作为后备。</span>
        </label>
        <label className="ai-field">
          <span className="ai-field-label">转录模型</span>
          <input value={draft.sonioxModel} autoComplete="off" spellCheck="false" onChange={(event) => schedule({ ...draft, sonioxModel: event.target.value })} />
        </label>
        <label className="ai-field">
          <span className="ai-field-label">语言提示</span>
          <input value={draft.languageHints} autoComplete="off" spellCheck="false" onChange={(event) => schedule({ ...draft, languageHints: event.target.value })} />
          <span className="ai-field-note">用逗号分隔，例如 zh, en</span>
        </label>
      </section>
    </div>
  );
}

function JobList({ jobs, loaded = true, onChanged, onRefresh, selectable = false, selectedIds = new Set(), onSelect }) {
  const [confirm, setConfirm] = useState(null);
  const [deleteJob, setDeleteJob] = useState(null);
  const [deleting, setDeleting] = useState(false);
  const [detail, setDetail] = useState(null);
  const seen = useRef(null);
  useEffect(() => {
    // Baseline only after the first real load, else already-finished jobs
    // look "new" and onChanged re-renders the host page in a loop.
    if (!loaded) return;
    if (seen.current === null) {
      seen.current = new Set(jobs.map((job) => `${job.id}:${job.status}`));
      return;
    }
    jobs.forEach((job) => {
      const key = `${job.id}:${job.status}`;
      if (job.status === 'succeeded' && !seen.current.has(key) && onChanged) onChanged(job);
      seen.current.add(key);
    });
  }, [jobs, loaded, onChanged]);

  async function act(path) {
    try {
      await apiPost(path);
      if (onRefresh) onRefresh();
    } catch (err) {
      setDetail({ title: '操作失败', body: err.message });
    }
  }

  async function removeFailed(job) {
    if (deleting) return;
    setDeleting(true);
    try {
      await apiDelete(`/v1/library/ai/jobs/${job.id}`);
    } catch (err) {
      setDetail({ title: '操作失败', body: err.message });
    } finally {
      setDeleteJob(null);
      setDeleting(false);
      if (onRefresh) onRefresh();
    }
  }

  if (!jobs.length) return <p className="detail-sub">还没有 AI 任务。</p>;
  return (
    <div className="ai-jobs">
      {jobs.map((job) => {
        const percent = Math.round((job.progress || 0) * 1000) / 10;
        const active = job.status === 'queued' || job.status === 'running';
        const status = STATUS_LABEL[job.status] || job.status;
        return (
        <article key={job.id} className={`ai-job${selectable ? ' selectable' : ''}${selectedIds.has(job.id) ? ' selected' : ''}`}>
          {selectable ? (
            <label className="ai-job-select">
              <input type="checkbox" checked={selectedIds.has(job.id)} aria-label={`选择 ${job.trackTitle || job.trackId} 的失败任务`} onChange={() => onSelect(job.id)} />
            </label>
          ) : null}
          <div>
            <strong title={job.trackTitle || job.trackId}>{job.trackTitle || job.trackId}</strong>
            <p>{TYPE_LABEL[job.type] || job.type} · {status}{job.phase && job.phase !== status ? ` · ${job.phase}` : ''}</p>
            {job.error ? <p className="ai-error ai-job-error">{job.error}</p> : null}
          </div>
          <div className="ai-job-side">
            {active ? <span>{percent}%</span> : null}
            {active ? <button className="btn btn-sm" type="button" onClick={() => setConfirm(job)}>取消</button> : null}
            {job.status === 'failed' || job.status === 'canceled' ? <button className="btn btn-sm" type="button" onClick={() => act(`/v1/library/ai/jobs/${job.id}/retry`)}>重试</button> : null}
            {job.status === 'failed' ? <button className="btn btn-sm btn-danger" type="button" onClick={() => setDeleteJob(job)}>删除</button> : null}
            {job.error ? <button className="btn btn-sm btn-ghost" type="button" onClick={() => setDetail({ title: '任务错误', body: job.error })}>详情</button> : null}
          </div>
          {active ? <div className="progress" aria-hidden="true"><i style={{ width: `${percent}%` }} /></div> : null}
        </article>
        );
      })}
      {confirm ? (
        <Modal title="取消任务" onClose={() => setConfirm(null)}>
          <p>取消「{confirm.trackTitle || '这首曲目'}」的{TYPE_LABEL[confirm.type] || '任务'}？已写入的旧转录和摘要会保留。</p>
          <div className="ai-actions">
            <button className="btn btn-sm" type="button" onClick={() => setConfirm(null)}>返回</button>
            <button className="btn btn-sm btn-danger" type="button" onClick={() => { const id = confirm.id; setConfirm(null); act(`/v1/library/ai/jobs/${id}/cancel`); }}>取消任务</button>
          </div>
        </Modal>
      ) : null}
      {deleteJob ? (
        <Modal title="删除失败任务" onClose={() => { if (!deleting) setDeleteJob(null); }}>
          <p>删除「{deleteJob.trackTitle || deleteJob.trackId}」的失败任务记录？</p>
          <div className="ai-actions">
            <button className="btn btn-sm" type="button" disabled={deleting} onClick={() => setDeleteJob(null)}>返回</button>
            <button className="btn btn-sm btn-danger" type="button" disabled={deleting} onClick={() => removeFailed(deleteJob)}>{deleting ? '删除中…' : '删除记录'}</button>
          </div>
        </Modal>
      ) : null}
      {detail ? (
        <Modal title={detail.title} tall onClose={() => setDetail(null)}>
          <pre className="ai-detail">{detail.body}</pre>
        </Modal>
      ) : null}
    </div>
  );
}

function useJobs(trackId) {
  const [raw, setJobs] = useState(null);
  const jobs = raw || [];
  const [error, setError] = useState('');
  const active = jobs.some((job) => job.status === 'queued' || job.status === 'running');
  const requestId = useRef(0);
  const reload = useCallback(async () => {
    // An older poll can finish after the refresh following a deletion.
    const id = ++requestId.current;
    try {
      const data = await apiGet('/v1/library/ai/jobs', trackId ? { trackId } : undefined);
      if (id !== requestId.current) return;
      setJobs(data.jobs || []);
      setError('');
    } catch (err) {
      if (id === requestId.current) setError(err.message);
    }
  }, [trackId]);

  useEffect(() => {
    let stopped = false;
    let timer;
    async function poll() {
      await reload();
      if (!stopped) timer = window.setTimeout(poll, active ? 2000 : 8000);
    }
    poll();
    return () => {
      stopped = true;
      requestId.current++;
      window.clearTimeout(timer);
    };
  }, [reload, active]);
  return { jobs, loaded: raw !== null, error, reload };
}

const JOB_TABS = [
  { id: 'active', label: '进行中', matches: (job) => job.status === 'queued' || job.status === 'running' },
  { id: 'succeeded', label: '成功', matches: (job) => job.status === 'succeeded' },
  { id: 'failed', label: '失败', matches: (job) => job.status === 'failed' },
  { id: 'canceled', label: '已取消', matches: (job) => job.status === 'canceled' },
];

function JobsView() {
  const { jobs, loaded, error, reload } = useJobs();
  const [tab, setTab] = useState(null);
  const [query, setQuery] = useState('');
  const [selectedIds, setSelectedIds] = useState(() => new Set());
  const [pendingIds, setPendingIds] = useState(null);
  const [deleteBusy, setDeleteBusy] = useState(false);
  const [feedback, setFeedback] = useState('');
  const selectAllRef = useRef(null);
  const selected = JOB_TABS.find((item) => item.id === tab) || JOB_TABS[0];
  const tabJobs = jobs.filter(selected.matches);
  const normalizedQuery = query.trim().toLocaleLowerCase();
  const visible = normalizedQuery ? tabJobs.filter((job) =>
    [job.trackTitle, job.trackId, TYPE_LABEL[job.type], job.error, job.phase]
      .join(' ').toLocaleLowerCase().includes(normalizedQuery)
  ) : tabJobs;
  const selectedVisible = visible.filter((job) => selectedIds.has(job.id));
  const allVisibleSelected = visible.length > 0 && selectedVisible.length === visible.length;

  useEffect(() => {
    if (loaded && !tab) {
      const first = JOB_TABS.find((item) => jobs.some(item.matches));
      setTab(first?.id || 'active');
    }
  }, [jobs, loaded, tab]);

  useEffect(() => {
    if (selectAllRef.current) selectAllRef.current.indeterminate = selectedVisible.length > 0 && !allVisibleSelected;
  }, [selectedVisible.length, allVisibleSelected]);

  function filterJobs(value) {
    setQuery(value);
    setSelectedIds(new Set());
    setFeedback('');
  }

  function changeTab(id) {
    if (id === tab) return;
    setTab(id);
    filterJobs('');
  }

  function navigateTabs(event) {
    const index = JOB_TABS.indexOf(selected);
    const count = JOB_TABS.length;
    let next;
    switch (event.key) {
      case 'ArrowRight': next = (index + 1) % count; break;
      case 'ArrowLeft': next = (index + count - 1) % count; break;
      case 'Home': next = 0; break;
      case 'End': next = count - 1; break;
      default: return;
    }
    event.preventDefault();
    event.currentTarget.children[next].focus();
    changeTab(JOB_TABS[next].id);
  }

  function toggleSelected(id) {
    setSelectedIds((current) => {
      const next = new Set(current);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  }

  function toggleAllVisible() {
    setSelectedIds(new Set(allVisibleSelected ? [] : visible.map((job) => job.id)));
  }

  async function deleteSelected() {
    if (deleteBusy || !pendingIds?.length) return;
    setDeleteBusy(true);
    setFeedback('');
    try {
      const result = await apiDelete('/v1/library/ai/jobs', { ids: pendingIds });
      setSelectedIds(new Set());
      setFeedback(`已删除 ${result.deleted} 条失败任务记录。`);
    } catch (err) {
      setFeedback(`删除失败：${err.message}`);
    } finally {
      setPendingIds(null);
      await reload();
      setDeleteBusy(false);
    }
  }

  return (
    <div className="ai-settings ai-task-page">
      <div className="ai-page-head">
        <h1>AI 任务</h1>
        {jobs.length === 200 ? <p>最近 200 条记录</p> : null}
      </div>
      {error ? <p className="ai-error">{error}</p> : null}
      <div className="ai-job-tabs" role="tablist" aria-label="任务状态" onKeyDown={navigateTabs}>
        {JOB_TABS.map((item) => (
          <button key={item.id} id={`ai-tab-${item.id}`} type="button" role="tab"
            aria-controls="ai-job-panel" aria-selected={selected.id === item.id}
            tabIndex={selected.id === item.id ? 0 : -1}
            onClick={() => changeTab(item.id)}>
            <span>{item.label}</span><span className="ai-tab-count">{jobs.filter(item.matches).length}</span>
          </button>
        ))}
      </div>
      <section id="ai-job-panel" className="ai-job-panel" role="tabpanel" aria-labelledby={`ai-tab-${selected.id}`}>
        {tab === 'failed' && (tabJobs.length > 0 || query) ? (
          <div className="ai-job-tools">
            <label className="ai-job-search">
              <span className="sr-only">搜索失败任务</span>
              <input type="search" value={query} placeholder="搜索曲目或错误信息" onChange={(event) => filterJobs(event.target.value)} />
            </label>
            <label className="ai-select-all">
              <input ref={selectAllRef} type="checkbox" checked={allVisibleSelected} disabled={!visible.length} onChange={toggleAllVisible} />
              <span>全选{normalizedQuery ? '结果' : ''}（{visible.length}）</span>
            </label>
            <button className="btn btn-sm btn-danger" type="button" disabled={!selectedVisible.length || deleteBusy}
              onClick={() => setPendingIds(selectedVisible.map((job) => job.id))}>
              删除所选{selectedVisible.length ? `（${selectedVisible.length}）` : ''}
            </button>
          </div>
        ) : null}
        {feedback ? <p className={feedback.startsWith('删除失败') ? 'ai-error ai-feedback' : 'ai-success ai-feedback'} role="status" aria-live="polite">{feedback}</p> : null}
        {visible.length ? (
          <JobList key={tab} jobs={visible} loaded={loaded} onRefresh={reload} selectable={tab === 'failed'}
            selectedIds={selectedIds} onSelect={toggleSelected} />
        ) : !error ? (
          <div className="ai-empty">
            <strong>{loaded ? (normalizedQuery ? '没有匹配的任务' : `暂无${selected.label}任务`) : '正在加载任务…'}</strong>
            {normalizedQuery ? <button type="button" className="btn btn-sm" onClick={() => filterJobs('')}>清除搜索</button> : null}
          </div>
        ) : null}
      </section>
      {pendingIds ? (
        <Modal title="批量删除失败任务" onClose={() => { if (!deleteBusy) setPendingIds(null); }}>
          <p>确认删除选中的 {pendingIds.length} 条失败记录？曲目的转录和摘要会保留。</p>
          <div className="ai-actions">
            <button className="btn btn-sm" type="button" disabled={deleteBusy} onClick={() => setPendingIds(null)}>返回</button>
            <button className="btn btn-sm btn-danger" type="button" disabled={deleteBusy} onClick={deleteSelected}>{deleteBusy ? '删除中…' : `删除 ${pendingIds.length} 条记录`}</button>
          </div>
        </Modal>
      ) : null}
    </div>
  );
}

function TrackIsland({ trackId, hasTranscript, onChanged }) {
  const { jobs, loaded, error, reload } = useJobs(trackId);
  const [confirm, setConfirm] = useState(null);
  const [notice, setNotice] = useState('');

  async function enqueue(type, force) {
    setNotice('');
    try {
      await apiPost('/v1/library/ai/jobs', { trackIds: [trackId], type, force: Boolean(force) });
      setNotice('已加入队列');
      reload();
    } catch (err) {
      setNotice(err.message);
    }
  }

  function ask(type) {
    if (type !== 'summary' && hasTranscript) setConfirm(type);
    else enqueue(type, false);
  }

  return (
    <section className="detail-section ai-island">
      <h2>AI</h2>
      <div className="player-controls">
        <button className="btn btn-sm" type="button" onClick={() => ask('transcribe')}>{hasTranscript ? '重新转录' : '转录'}</button>
        <button className="btn btn-sm" type="button" onClick={() => ask('summary')}>生成摘要</button>
        <button className="btn btn-sm btn-primary" type="button" onClick={() => ask('transcribe_summary')}>{hasTranscript ? '重新转录并摘要' : '转录并摘要'}</button>
      </div>
      {notice ? <p className="ai-field-note">{notice}</p> : null}
      {error ? <p className="ai-error">{error}</p> : null}
      <JobList jobs={jobs.slice(0, 5)} loaded={loaded} onChanged={onChanged} onRefresh={reload} />
      {confirm ? (
        <Modal title="覆盖现有转录" onClose={() => setConfirm(null)}>
          <p>这首曲目已有转录。重新生成会在写入前检查它是否被其他设备改过；失败时保留旧结果。</p>
          <div className="ai-actions">
            <button className="btn btn-sm" type="button" onClick={() => setConfirm(null)}>返回</button>
            <button className="btn btn-sm btn-danger" type="button" onClick={() => { const type = confirm; setConfirm(null); enqueue(type, true); }}>继续覆盖</button>
          </div>
        </Modal>
      ) : null}
    </section>
  );
}

function Page({ view, trackId, hasTranscript, onChanged }) {
  if (view === 'settings') return <SettingsView />;
  if (view === 'jobs') return <JobsView />;
  return <TrackIsland trackId={trackId} hasTranscript={hasTranscript} onChanged={onChanged} />;
}

function mount(element, props) {
  if (!element) return;
  unmount(element);
  const root = createRoot(element);
  roots.set(element, root);
  root.render(<Page {...props} />);
}

function unmount(element) {
  const root = roots.get(element);
  if (!root) return;
  root.unmount();
  roots.delete(element);
}

function unmountAll() {
  Array.from(roots.keys()).forEach(unmount);
}

window.PolarBearAI = {
  mount,
  unmount,
  unmountAll,
  enqueue(trackIds, type, force) {
    return apiPost('/v1/library/ai/jobs', { trackIds, type, force: Boolean(force) });
  }
};
