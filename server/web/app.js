/* PolarBear Web — vanilla ES2020, no dependencies, same-origin API only. */
'use strict';

(function () {
  const RESUME_KEY = 'polarbear-resume';
  const PAGE_SIZE = 100;

  const $ = (sel, root) => (root || document).querySelector(sel);
  const $$ = (sel, root) => Array.from((root || document).querySelectorAll(sel));

  const esc = (value) => {
    if (value === null || value === undefined) return '';
    return String(value).replace(/[&<>"']/g, (ch) => ({
      '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'
    })[ch]);
  };

  /* ---------------- formatting ---------------- */

  function fmtDuration(seconds) {
    if (seconds === null || seconds === undefined || !isFinite(seconds) || seconds < 0) return '--:--';
    const total = Math.floor(seconds);
    const h = Math.floor(total / 3600);
    const m = Math.floor((total % 3600) / 60);
    const s = total % 60;
    const pad = (n) => String(n).padStart(2, '0');
    return h > 0 ? `${h}:${pad(m)}:${pad(s)}` : `${m}:${pad(s)}`;
  }

  function fmtClock(ms) {
    if (!isFinite(ms)) return '--:--';
    return fmtDuration(ms / 1000);
  }

  function fmtBytes(bytes) {
    if (bytes === null || bytes === undefined || !isFinite(bytes) || bytes <= 0) return null;
    const units = ['B', 'KB', 'MB', 'GB', 'TB'];
    let i = 0;
    let n = bytes;
    while (n >= 1024 && i < units.length - 1) { n /= 1024; i += 1; }
    return `${n >= 100 || i === 0 ? n.toFixed(0) : n.toFixed(1)} ${units[i]}`;
  }

  function fmtDateTime(value) {
    if (!value) return null;
    const date = typeof value === 'number' ? new Date(value < 1e11 ? value * 1000 : value) : new Date(value);
    if (Number.isNaN(date.getTime())) return String(value);
    const diff = Date.now() - date.getTime();
    if (diff < 60000) return '刚刚';
    if (diff < 3600000) return `${Math.floor(diff / 60000)} 分钟前`;
    if (diff < 86400000) return `${Math.floor(diff / 3600000)} 小时前`;
    if (diff < 604800000) return `${Math.floor(diff / 86480000)} 天前`;
    return date.toLocaleString('zh-CN', {
      year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit'
    });
  }

  /* ---------------- state ---------------- */

  const state = {
    status: null,
    mirror: null,
    folders: [],
    collectionCache: new Map(),
    trackCache: new Map(),
    resume: {},
    route: { name: 'library', folderId: '', id: '', query: '' },
    renderToken: 0,
    retry: null,
    tracks: { id: '', page: 0, items: [], total: 0, loading: false, archivedOnly: false, order: 'desc' },
    selection: { active: false, ids: new Set() },
    local: new Map(),
    pollTimer: null,
    player: { track: null, subtitle: '', source: '', playing: false, pendingResume: null, scrubbing: false },
    lastSearch: null
  };

  const audio = $('#audio');

  /* ---------------- api ---------------- */

  class ApiError extends Error {
    constructor(message, status, code) {
      super(message);
      this.name = 'ApiError';
      this.status = status;
      this.code = code;
    }
  }

  /* The API paths used below are absolute ("/v1/...") in this file and in the
     JSON the server returns (playback "localUrl"). Requests have to be relative
     to the document instead, so the client keeps working when the service is
     mounted under a prefix (BASE_PATH, e.g. https://host/polarbear/). Relative
     "v1/..." URLs resolve to /v1/... at the root and to /polarbear/v1/... under
     the prefix; anything that is not an API path (external audio URLs) is
     returned untouched. */
  function relUrl(path) {
    const value = String(path || '');
    return value.indexOf('/v1/') === 0 ? value.slice(1) : value;
  }

  function buildUrl(path, params) {
    const search = new URLSearchParams();
    if (params) {
      Object.keys(params).forEach((key) => {
        const value = params[key];
        if (value !== undefined && value !== null && value !== '') search.set(key, String(value));
      });
    }
    const base = relUrl(path);
    const query = search.toString();
    return query ? `${base}?${query}` : base;
  }

  function apiGet(path, params) {
    const url = buildUrl(path, params);
    return fetch(url, {
      method: 'GET',
      headers: { Accept: 'application/json' },
      cache: 'no-store'
    }).then(async (res) => {
      if (!res.ok) {
        let message = `请求失败（HTTP ${res.status}）`;
        let code = 'HTTP_ERROR';
        try {
          const body = await res.json();
          const payload = body && (body.error || body.detail || body);
          if (payload && payload.message) message = String(payload.message);
          if (payload && payload.code) code = String(payload.code);
        } catch (err) { /* non-JSON error body */ }
        throw new ApiError(message, res.status, code);
      }
      return res.json();
    }, () => {
      throw new ApiError('无法连接到服务器，请检查网络或服务是否在运行。', 0, 'NETWORK');
    });
  }
  function apiPost(path, body) {
    const init = { method: 'POST', headers: { Accept: 'application/json' }, cache: 'no-store' };
    if (body !== undefined) {
      init.headers['Content-Type'] = 'application/json';
      init.body = JSON.stringify(body);
    }
    return fetch(relUrl(path), init).then(async (res) => {
      if (!res.ok) {
        let message = `请求失败（HTTP ${res.status}）`;
        try { const body = await res.json(); const payload = body && (body.error || body.detail || body); message = String((payload && payload.message) || message); } catch (err) { /* non-JSON error body */ }
        throw new ApiError(message, res.status, 'HTTP_ERROR');
      }
      return res.json();
    });
  }


  function apiDelete(path) {
    return fetch(relUrl(path), { method: 'DELETE', headers: { Accept: 'application/json' }, cache: 'no-store' }).then(async (res) => {
      if (!res.ok) {
        let message = `请求失败（HTTP ${res.status}）`;
        try { const body = await res.json(); const payload = body && (body.error || body.detail || body); message = String((payload && payload.message) || message); } catch (err) { /* non-JSON error body */ }
        throw new ApiError(message, res.status, 'HTTP_ERROR');
      }
      return res.json();
    });
  }


  /* ---------------- local storage ---------------- */

  function loadResume() {
    try {
      const raw = localStorage.getItem(RESUME_KEY);
      const parsed = raw ? JSON.parse(raw) : {};
      return parsed && typeof parsed === 'object' ? parsed : {};
    } catch (err) {
      return {};
    }
  }

  function persistResume() {
    try { localStorage.setItem(RESUME_KEY, JSON.stringify(state.resume)); } catch (err) { /* ignore */ }
  }

  function rememberPosition(trackId, position, duration) {
    if (!trackId) return;
    const prev = state.resume[trackId] || {};
    state.resume[trackId] = {
      position: Math.max(0, Math.floor(position || 0)),
      duration: duration || prev.duration || null,
      updatedAt: Date.now()
    };
    persistResume();
  }

  /* Server timestamps are UTC "yyyy-MM-dd HH:mm:ss.SSS" (the format the iOS app
     writes and reads back), so they need an explicit UTC parse to be comparable
     with the browser's local epoch milliseconds. */
  function parseServerTime(value) {
    const match = /^(\d{4})-(\d{2})-(\d{2})[ T](\d{2}):(\d{2}):(\d{2})(?:\.(\d{1,3}))?/.exec(String(value || ''));
    if (!match) return 0;
    const ms = Date.UTC(
      Number(match[1]), Number(match[2]) - 1, Number(match[3]),
      Number(match[4]), Number(match[5]), Number(match[6]),
      Number((match[7] || '0').padEnd(3, '0'))
    );
    return Number.isFinite(ms) ? ms : 0;
  }

  /* Progress is written back to the server so the phone sees it: the server
     keeps the newer of the two (last write wins on the recorded time), which is
     why the entry's own `updatedAt` — not "now" — is sent. */
  const pushedAt = {};

  function pushResume(trackId) {
    const entry = state.resume[trackId];
    if (!trackId || !entry || !entry.updatedAt) return;
    if (pushedAt[trackId] === entry.updatedAt) return;
    pushedAt[trackId] = entry.updatedAt;
    const body = JSON.stringify({
      position: Number(entry.position) || 0,
      duration: Number(entry.duration) || null,
      at: entry.updatedAt
    });
    fetch(relUrl(`/v1/library/tracks/${encodeURIComponent(trackId)}/playback`), {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', Accept: 'application/json' },
      body,
      cache: 'no-store',
      keepalive: true
    }).then((res) => (res.ok ? res.json() : null)).then((data) => {
      if (!data || data.applied !== false || !data.playback) return;
      const remoteAt = parseServerTime(data.playback.updatedAt);
      const playing = state.player.track && state.player.track.id === trackId && !audio.paused;
      if (playing || remoteAt <= (Number(entry.updatedAt) || 0)) return;
      // 另一个客户端（比如手机）写了更新的进度：采纳它，别让本地旧记录盖回去。
      state.resume[trackId] = {
        position: Math.max(0, Math.floor(Number(data.playback.position) || 0)),
        duration: Number(data.playback.duration) || entry.duration || null,
        updatedAt: remoteAt
      };
      pushedAt[trackId] = remoteAt;
      persistResume();
    }).catch(() => { delete pushedAt[trackId]; });
  }

  function savedPosition(trackId) {
    const entry = state.resume[trackId];
    if (!entry) return 0;
    const pos = Number(entry.position) || 0;
    const dur = Number(entry.duration) || 0;
    if (dur > 0 && pos >= dur - 5) return 0; // 已听完 → 从头开始
    return pos;
  }

  /* ---------------- routing ---------------- */

  function parseRoute() {
    const hash = (location.hash || '').replace(/^#/, '');
    const [pathPart, queryPart] = hash.split('?');
    const segments = pathPart.split('/').filter(Boolean);
    const query = queryPart ? new URLSearchParams(queryPart).get('q') || '' : '';
    const archived = queryPart ? new URLSearchParams(queryPart).get('archived') === '1' : false;
    const base = { folderId: '', id: '', query, archived: false };
    if (!segments.length) return { name: 'library', ...base };
    if (segments[0] === 'library') {
      const folderId = segments[1] === 'folder' ? (segments[2] || '') : (segments[1] || '');
      return { name: 'library', folderId, id: '', query };
    }
    if (segments[0] === 'collection') return { name: 'collection', folderId: '', id: segments[1] || '', query, archived };
    if (segments[0] === 'continue') return { name: 'continue', ...base };
    if (segments[0] === 'favorites') return { name: 'favorites', ...base };
    if (segments[0] === 'archived') return { name: 'archived', ...base };
    if (segments[0] === 'local') return { name: 'local', ...base };
    if (segments[0] === 'search') return { name: 'search', ...base };
    if (segments[0] === 'track') return { name: 'track', folderId: '', id: segments[1] || '', query };
    if (segments[0] === 'ai') return { name: 'ai', ...base };
    if (segments[0] === 'settings') return { name: 'settings', ...base };
    return { name: 'library', ...base };
  }

  function navigate(hash) {
    if (location.hash === hash) renderRoute();
    else location.hash = hash;
  }

  window.addEventListener('hashchange', () => {
    closeDrawer();
    renderRoute();
  });

  /* ---------------- drawer ---------------- */

  const scrim = $('#scrim');
  const menuButton = $('#menu-button');

  function openDrawer() {
    app.classList.add('drawer-open');
    scrim.hidden = false;
    menuButton.setAttribute('aria-expanded', 'true');
    document.body.classList.add('no-scroll');
  }

  function closeDrawer() {
    app.classList.remove('drawer-open');
    scrim.hidden = true;
    menuButton.setAttribute('aria-expanded', 'false');
    document.body.classList.remove('no-scroll');
  }

  menuButton.addEventListener('click', () => {
    if (app.classList.contains('drawer-open')) closeDrawer();
    else openDrawer();
  });
  $('#drawer-close').addEventListener('click', closeDrawer);
  scrim.addEventListener('click', closeDrawer);
  document.addEventListener('keydown', (event) => {
    if (event.key !== 'Escape') return;
    if (!$('#modal-root').hidden) { closeModal(); return; }
    closeDrawer();
  });

  /* ---------------- sidebar ---------------- */

  function folderName(folderId) {
    const folder = state.folders.find((item) => item.id === folderId);
    return folder ? folder.name : '';
  }

  function renderSidebar() {
    const list = $('#folder-list');
    const count = $('#folder-count');
    count.textContent = state.folders.length ? `${state.folders.length} 个` : '';
    const parts = [];
    const allActive = state.route.name === 'library' && !state.route.folderId;
    parts.push(`<button class="folder-item ${allActive ? 'active' : ''}" type="button" data-action="nav" data-href="#/library">
      <span class="folder-dot" style="background:#7f8896"></span><span class="name">全部合集</span></button>`);
    state.folders.forEach((folder) => {
      const active = state.route.name === 'library' && state.route.folderId === folder.id;
      parts.push(`<button class="folder-item ${active ? 'active' : ''}" type="button" data-action="nav" data-href="#/library/folder/${encodeURIComponent(folder.id)}">
        <span class="folder-dot"></span><span class="name">${esc(folder.name)}</span></button>`);
    });
    const hasUnfiled = Array.from(state.collectionCache.values()).some((item) => !item.folderId);
    if (hasUnfiled) {
      const active = state.route.name === 'library' && state.route.folderId === '__other__';
      parts.push(`<button class="folder-item ${active ? 'active' : ''}" type="button" data-action="nav" data-href="#/library/folder/__other__">
        <span class="folder-dot" style="background:#9e8a5b"></span><span class="name">未分类</span></button>`);
    }
    list.innerHTML = parts.join('');
  }

  function updateNavActive() {
    $$('.nav-item').forEach((item) => {
      const route = item.dataset.route.replace('#/', '');
      const name = route.split('/')[0];
      item.classList.toggle('active', name === state.route.name);
    });
  }

  /* ---------------- status strip ---------------- */

  function renderStatus() {
    const strip = $('#status-strip');
    const status = state.status;
    if (!status) {
      strip.innerHTML = '<span>状态未知</span>';
      return;
    }
    const bits = [];
    bits.push(status.dbReady ? '<span class="ok">书库就绪</span>' : '<span class="bad">书库未就绪</span>');
    bits.push(`<span>${Number(status.collections) || 0} 个合集</span>`);
    bits.push(`<span>${Number(status.tracks) || 0} 个曲目</span>`);
    const snapshot = fmtDateTime(status.snapshotTime);
    if (snapshot) bits.push(`<span>快照 ${esc(snapshot)}</span>`);
    const mirror = state.mirror;
    if (mirror && mirror.total) {
      bits.push(`<span>本地 ${mirror.complete}/${mirror.total}（${esc(fmtBytes(mirror.completeBytes) || '0 B')}）</span>`);
    }
    if (status.error) bits.push(`<span class="bad">${esc(status.error)}</span>`);
    strip.innerHTML = bits.join('');
  }

  async function loadStatus() {
    try {
      state.status = await apiGet('/v1/library/status');
    } catch (err) {
      state.status = { dbReady: false, snapshotTime: null, sourceMtime: null, tracks: 0, collections: 0, error: err.message };
    }
    renderStatus();
  }

  async function loadMirrorStatus() {
    try { state.mirror = await apiGet('/v1/library/mirror/status'); }
    catch (err) { state.mirror = null; }
    renderStatus();
  }

  /* ---------------- covers ---------------- */

  function coverSrc(collection) {
    if (!collection || !collection.id) return '';
    const cover = collection.cover || null;
    if (!cover || cover.kind !== 'image') return '';
    const data = cover.data || null;
    // The source filename embeds a timestamp; using it as a query keeps the
    // week-long browser cache valid while still picking up replaced covers.
    const relative = data && data.relativePath ? String(data.relativePath) : '';
    const stamp = relative ? relative.replace(/\.[^.]+$/, '').split('-').pop() : '';
    const version = stamp ? `?v=${encodeURIComponent(stamp)}` : '';
    return relUrl(`/v1/library/covers/${encodeURIComponent(collection.id)}${version}`);
  }

  function coverHtml(collection) {
    if (!collection || !collection.id) return '<div class="cover cover-placeholder">🐻</div>';
    const title = collection.title || '封面';
    const cover = collection.cover || null;
    const data = (cover && cover.data) || null;
    if (cover && cover.kind === 'solid') {
      const color = (data && data.colorHex) || cover.dominantColor;
      if (color) {
        return `<div class="cover" style="background:${esc(color)}" role="img" aria-label="${esc(title)}"></div>`;
      }
    }
    // A plain <img> lets the browser cache covers; the server serves them from
    // its own copy of the iCloud file and sends a week-long `Cache-Control`.
    return `<img class="cover" data-cover="${esc(collection.id)}" alt="${esc(title)}" loading="lazy" decoding="async"
      src="${esc(coverSrc(collection))}">`;
  }

  function replaceWithPlaceholder(image) {
    if (!image.parentNode) return;
    const placeholder = document.createElement('div');
    placeholder.className = 'cover cover-placeholder';
    placeholder.textContent = '🐻';
    image.parentNode.replaceChild(placeholder, image);
  }

  /* Covers are same-origin GETs, so the browser cache does the work. */
  function hydrateCovers(root) {
    $$('img[data-cover]', root).forEach((image) => {
      if (image.dataset.coverBound) return;
      image.dataset.coverBound = '1';
      image.addEventListener('error', () => replaceWithPlaceholder(image), { once: true });
    });
  }

  /* ---------------- install hint / storage ---------------- */

  const INSTALL_HINT_KEY = 'polarbear-install-hint';

  function isStandalone() {
    const standalone = Boolean(window.navigator.standalone);
    const displayMode = window.matchMedia && window.matchMedia('(display-mode: standalone)').matches;
    return standalone || Boolean(displayMode);
  }

  function isIosDevice() {
    return /iPad|iPhone|iPod/.test(navigator.userAgent)
      || (navigator.platform === 'MacIntel' && navigator.maxTouchPoints > 1);
  }

  function installHintHtml() {
    if (!isIosDevice() || isStandalone()) return '';
    try {
      const dismissed = Number(localStorage.getItem(INSTALL_HINT_KEY)) || 0;
      if (dismissed && Date.now() - dismissed < 30 * 24 * 60 * 60 * 1000) return '';
    } catch (err) {
      return '';
    }
    return `<div class="install-hint">
      <div class="install-hint-text"><strong>添加到主屏幕</strong>
        <span>Safari「分享」→「添加到主屏幕」后，锁屏仍可后台播放，离线缓存也更稳。</span></div>
      <button class="icon-btn" type="button" data-action="dismiss-install" aria-label="不再提示">✕</button>
    </div>`;
  }

  /* Script-writable storage is evicted without interaction; ask for the
     persistent bucket so cached audio survives. */
  async function ensurePersistentStorage() {
    try {
      if (!navigator.storage || !navigator.storage.persisted) return;
      if (await navigator.storage.persisted()) return;
      await navigator.storage.persist();
    } catch (err) {
      /* Best effort: Safari grants this only to installed web apps. */
    }
  }

  /* ---------------- shared templates ---------------- */

  function loadingHtml(label) {
    return `<div class="state"><p>${esc(label || '加载中…')}</p></div>`;
  }

  function emptyHtml(title, hint) {
    return `<div class="state"><h2>${esc(title)}</h2>${hint ? `<p>${esc(hint)}</p>` : ''}</div>`;
  }

  function errorBoxHtml(err) {
    const message = err && err.message ? err.message : '未知错误';
    return `<div class="error-box"><strong>加载失败</strong><p>${esc(message)}</p>
      <button class="btn" type="button" data-action="retry">重试</button></div>`;
  }

  function collectionCardHtml(collection) {
    const pct = Math.round((collection.progress || 0) * 100);
    const meta = [`${Number(collection.trackCount) || 0} 曲目`];
    if (collection.listenedCount) meta.push(`已听 ${collection.listenedCount}`);
    if (pct > 0) meta.push(`${pct}%`);
    return `<button class="card" type="button" data-action="collection" data-id="${esc(collection.id)}">
      ${coverHtml(collection)}
      <div class="card-body">
        <h3>${esc(collection.title)}</h3>
        <p class="author">${esc(collection.author || '未知作者')}</p>
        <div class="card-meta">${meta.map((item) => `<span>${esc(item)}</span>`).join('')}</div>
        ${pct > 0 ? `<div class="progress"><i style="width:${pct}%"></i></div>` : ''}
      </div>
    </button>`;
  }

  function trackProgressPct(track) {
    const playback = track && track.playback;
    if (!playback || !playback.duration) return 0;
    return Math.max(0, Math.min(100, (Number(playback.position) || 0) / playback.duration * 100));
  }

  function trackRowHtml(track, subtitle) {
    const pct = trackProgressPct(track);
    const isText = track.locationType === 'text' || track.locationType === 'cachedText';
    const label = track.displayName || track.filename || '未命名曲目';
    const sub = subtitle || track.chapter || track.filename || '';
    const picked = state.selection.ids.has(track.id);
    return `<div class="track-row ${track.isArchived ? 'archived' : ''}" data-track-id="${esc(track.id)}"
      data-action="track" data-id="${esc(track.id)}" role="link" tabindex="0">
      <label class="pick" data-action="pick" data-id="${esc(track.id)}"><input type="checkbox" data-action="pick" data-id="${esc(track.id)}"
        aria-label="选择 ${esc(label)}" ${picked ? 'checked' : ''}></label>
      <button class="play-btn ${isText ? 'text' : ''}" type="button" data-action="play" data-id="${esc(track.id)}"
        aria-label="${isText ? '阅读' : '播放'} ${esc(label)}" title="${isText ? '阅读文本' : '播放'}">${isText ? '▤' : '▶'}</button>
      <div class="track-info">
        <strong>${esc(label)}</strong>
        ${sub ? `<small>${esc(sub)}</small>` : ''}
        ${pct > 0 ? `<div class="progress"><i style="width:${pct.toFixed(1)}%"></i></div>` : ''}
      </div>
      <div class="track-side">
        <span class="local-badge" data-role="local"></span>
        ${track.isFavorite ? '<span class="star-btn on" title="已收藏" aria-label="已收藏">★</span>' : '<span class="star-btn" title="未收藏" aria-label="未收藏">☆</span>'}
        ${track.isArchived ? '<span class="badge archived">已归档</span>' : ''}
        <span class="track-duration">${fmtDuration(track.duration)}</span>
        ${isText ? '' : `<button class="row-btn" type="button" data-action="sync-track" data-id="${esc(track.id)}" title="下载到服务器本地">同步</button>
        <button class="row-btn" type="button" data-action="download-track" data-id="${esc(track.id)}" title="下载到这台设备">下载</button>`}
        <button class="icon-btn info-btn" type="button" data-action="track" data-id="${esc(track.id)}" aria-label="查看曲目详情" title="曲目详情">ⓘ</button>
      </div>
    </div>`;
  }

  function locationLabel(type) {
    const labels = { baidu: '百度网盘', external: '网络链接', text: '文本', cachedText: '缓存文本', local: '本地文件' };
    return labels[type] || type || '未知来源';
  }

  function mediaLabel(kind) {
    const labels = { audio: '音频', video: '视频' };
    return labels[kind] || kind || '未知';
  }

  /* ---------------- views ---------------- */

  const views = {};

  /* Views capture the current render token and bail out when a newer route
     took over, so a slow response can never overwrite a fresher view. */
  function stale(token) {
    return token !== state.renderToken;
  }

  views.library = async function (route) {
    const token = state.renderToken;
    const root = $('#view-root');
    root.innerHTML = loadingHtml('正在加载书库…');
    let collections = await apiGet('/v1/library/collections', { includeArchived: 0 });
    if (stale(token)) return;
    if (route.folderId === '__other__') {
      collections = collections.filter((item) => !item.folderId);
    } else if (route.folderId) {
      collections = collections.filter((item) => item.folderId === route.folderId);
    }
    collections.forEach((item) => state.collectionCache.set(item.id, item));
    const title = route.folderId === '__other__' ? '未分类' : (folderName(route.folderId) || '书库');
    const subtitle = route.folderId ? `${collections.length} 个合集` : `${collections.length} 个合集 · 共 ${Number(state.status && state.status.tracks) || 0} 个曲目`;
    root.innerHTML = `<div class="heading"><h1>${esc(title)}</h1><p>${esc(subtitle)}</p></div>` +
      installHintHtml() +
      (collections.length
        ? `<div class="grid">${collections.map(collectionCardHtml).join('')}</div>`
        : emptyHtml('暂无合集', '这个位置还没有可浏览的有声书。'));
    hydrateCovers(root);
    renderSidebar();
  };

  views.collection = async function (route) {
    const token = state.renderToken;
    const root = $('#view-root');
    root.innerHTML = loadingHtml('正在加载合集…');
    let collection = state.collectionCache.get(route.id);
    if (!collection) {
      const all = await apiGet('/v1/library/collections', { includeArchived: 1 });
      if (stale(token)) return;
      all.forEach((item) => state.collectionCache.set(item.id, item));
      collection = state.collectionCache.get(route.id) || null;
    }
    const archivedOnly = Boolean(route.archived);
    // Reverse chronological (newest first) unless iOS stored an explicit order.
    const order = collection && String(collection.preferredSortOrder || '').endsWith('Ascending') ? 'asc' : 'desc';
    const page = await apiGet(`/v1/library/collections/${encodeURIComponent(route.id)}/tracks`, {
      page: 0, pageSize: PAGE_SIZE, archivedOnly: archivedOnly ? 1 : 0, order
    });
    if (stale(token)) return;
    const tracks = (page.tracks || []).map(cacheTrack);
    state.tracks = {
      id: route.id, page: 0, items: tracks, total: page.total || tracks.length,
      loading: false, archivedOnly, order
    };
    const title = collection ? collection.title : '合集';
    const canRefresh = Boolean(collection && (collection.sourceType === 'baiduNetdisk' || collection.sourceType === 'rss'));
    const baseHref = `#/collection/${encodeURIComponent(route.id)}`;
    const emptyText = archivedOnly ? '没有已归档的曲目' : '这个合集没有曲目';
    root.innerHTML = `
      <button class="back" type="button" data-action="nav" data-href="#/library">‹ 返回书库</button>
      <div class="detail-head">
        ${coverHtml(collection)}
        <div class="detail-head-text">
          <h1>${esc(title)}</h1>
          <p class="detail-sub">${esc(collection ? (collection.author || '未知作者') : '')}${collection ? ` · ${collection.trackCount} 曲目` : ''}</p>
          <div class="player-controls">
            <button class="btn btn-sm" type="button" data-action="collection-sync" data-id="${esc(route.id)}">同步合集</button>
            <button class="btn btn-sm" type="button" data-action="collection-zip" data-id="${esc(route.id)}">打包下载</button>
            <button class="btn btn-sm" type="button" data-action="selection-toggle">选择</button>
            ${canRefresh ? `<button class="btn btn-sm" type="button" data-action="collection-refresh" data-id="${esc(route.id)}">刷新合集</button>` : ''}
          </div>
          ${collection && collection.description ? `<p class="detail-sub">${esc(collection.description)}</p>` : ''}
        </div>
      </div>
      <div class="seg" role="tablist">
        <button class="seg-item ${archivedOnly ? '' : 'active'}" type="button" role="tab" aria-selected="${archivedOnly ? 'false' : 'true'}"
          data-action="nav" data-href="${baseHref}">未归档</button>
        <button class="seg-item ${archivedOnly ? 'active' : ''}" type="button" role="tab" aria-selected="${archivedOnly ? 'true' : 'false'}"
          data-action="nav" data-href="${baseHref}?archived=1">已归档</button>
      </div>
      <div id="track-list" class="track-list">${tracks.length ? tracks.map((track) => trackRowHtml(track)).join('') : emptyHtml(emptyText)}</div>
      <div id="track-more"></div>
      <div id="selection-bar" class="selection-bar" hidden>
        <span class="selection-count">已选 0 首</span>
        <div class="selection-actions">
          <button class="btn btn-sm" type="button" data-action="selection-all">全选</button>
          <button class="btn btn-sm" type="button" data-action="selection-sync">同步</button>
          <button class="btn btn-sm" type="button" data-action="selection-download">下载</button>
          <button class="btn btn-sm" type="button" data-action="selection-ai">转录并摘要</button>
          <button class="btn btn-sm btn-ghost" type="button" data-action="selection-close">完成</button>
        </div>
      </div>`;
    hydrateCovers(root);
    renderMoreTracks();
    refreshTrackStatuses(tracks.map((track) => track.id));
  };

  function cacheTrack(track) {
    state.trackCache.set(track.id, track);
    return track;
  }

  // Time label that jumps the player to that position. Plain text when the track
  // cannot be played (text tracks, unavailable audio).
  function jumpChip(trackId, ms, label) {
    const start = Math.max(0, Math.round(Number(ms) || 0));
    const clock = fmtClock(start);
    const title = label ? `<b>${esc(label)}</b>` : '';
    const track = state.trackCache.get(trackId);
    const playable = Boolean(track) && track.playable !== false && track.locationType !== 'text' && track.locationType !== 'cachedText';
    if (!playable) return `<span class="jump-head"><span class="jump-time">${clock}</span>${title}</span>`;
    return `<button class="jump-head" type="button" data-action="jump" data-id="${esc(trackId)}" data-ms="${start}" title="从 ${clock} 开始播放"><span class="jump-time">▶ ${clock}</span>${title}</button>`;
  }

  function renderMoreTracks() {
    const host = $('#track-more');
    if (!host) return;
    const loaded = state.tracks.items.length;
    if (loaded >= state.tracks.total) { host.innerHTML = ''; return; }
    host.innerHTML = `<button class="btn" type="button" data-action="more-tracks" style="margin-top:14px">加载更多（${loaded}/${state.tracks.total}）</button>`;
  }

  async function loadMoreTracks() {
    if (state.tracks.loading || !state.tracks.id) return;
    state.tracks.loading = true;
    const nextPage = state.tracks.page + 1;
    try {
      const page = await apiGet(`/v1/library/collections/${encodeURIComponent(state.tracks.id)}/tracks`, {
        page: nextPage, pageSize: PAGE_SIZE, archivedOnly: state.tracks.archivedOnly ? 1 : 0, order: state.tracks.order
      });
      const more = (page.tracks || []).map(cacheTrack);
      state.tracks.page = nextPage;
      state.tracks.items = state.tracks.items.concat(more);
      const list = $('#track-list');
      if (list) list.insertAdjacentHTML('beforeend', more.map((track) => trackRowHtml(track)).join(''));
      renderMoreTracks();
      refreshTrackStatuses(more.map((track) => track.id));
    } catch (err) {
      showNotice('加载更多失败：' + err.message);
    } finally {
      state.tracks.loading = false;
    }
  }

  views.continue = async function () {
    const token = state.renderToken;
    const root = $('#view-root');
    root.innerHTML = loadingHtml('正在加载继续收听…');
    const items = await apiGet('/v1/library/tracks/continue', { limit: 50 });
    if (stale(token)) return;
    const tracks = (items || []).map(cacheTrack);
    root.innerHTML = `<div class="heading"><h1>继续收听</h1><p>${tracks.length} 个未听完的曲目</p></div>` +
      (tracks.length
        ? `<div class="track-list">${tracks.map((track) => trackRowHtml(track, track.collectionTitle)).join('')}</div>`
        : emptyHtml('还没有播放记录', '播放过的曲目会出现在这里。'));
  };

  views.favorites = async function () {
    const token = state.renderToken;
    const root = $('#view-root');
    root.innerHTML = loadingHtml('正在加载收藏…');
    const items = await apiGet('/v1/library/tracks/favorites', { limit: 200 });
    if (stale(token)) return;
    const tracks = (items || []).map(cacheTrack);
    root.innerHTML = `<div class="heading"><h1>收藏</h1><p>${tracks.length} 个收藏曲目</p></div>` +
      (tracks.length
        ? `<div class="track-list">${tracks.map((track) => trackRowHtml(track)).join('')}</div>`
        : emptyHtml('还没有收藏的曲目'));
  };

  views.archived = async function () {
    const token = state.renderToken;
    const root = $('#view-root');
    root.innerHTML = loadingHtml('正在加载归档…');
    const all = await apiGet('/v1/library/collections', { includeArchived: 1 });
    if (stale(token)) return;
    all.forEach((item) => state.collectionCache.set(item.id, item));
    const archived = all.filter((item) => item.isArchived);
    root.innerHTML = `<div class="heading"><h1>归档</h1><p>${archived.length} 个已归档合集</p></div>` +
      (archived.length
        ? `<div class="grid">${archived.map(collectionCardHtml).join('')}</div>`
        : emptyHtml('没有归档内容', '归档的合集会显示在这里。'));
    hydrateCovers(root);
    renderSidebar();
  };

  views.local = async function () {
    const root = $('#view-root');
    root.innerHTML = loadingHtml('正在加载本地资源…');
    const [mirror, files] = await Promise.all([
      apiGet('/v1/library/mirror/status'),
      apiGet('/v1/library/mirror/files')
    ]);
    state.mirror = mirror;
    const complete = files.filter((file) => file.status === 'complete');
    const active = files.filter((file) => file.status !== 'complete');
    const rows = complete.map((file) => `<div class="local-file">
      <div class="local-file-info"><strong>${esc(file.title)}</strong><span>${esc(file.collectionTitle || file.filename || '')} · ${esc(fmtBytes(file.downloadedBytes) || '未知大小')}</span></div>
      <button class="btn btn-sm btn-danger" type="button" data-action="local-delete" data-id="${esc(file.trackId)}">删除本地文件</button>
    </div>`).join('');
    const pending = active.length ? `<p class="detail-sub">${active.length} 个资源正在下载或等待处理。</p>` : '';
    root.innerHTML = `<div class="heading"><h1>本地资源</h1><p>已下载的音频保存在服务器本地，可随时删除以释放空间。</p></div>
      <section class="storage-summary"><div><span>已下载</span><strong>${complete.length} 首 · ${esc(fmtBytes(mirror.completeBytes) || '0 B')}</strong></div><div><span>磁盘可用</span><strong>${esc(fmtBytes(mirror.freeBytes) || '未知')}</strong></div></section>
      ${pending}${complete.length ? `<div class="local-files">${rows}</div>` : emptyHtml('暂无本地资源', '播放百度曲目时会按需下载。')}`;
  };

  /* AI pages are React islands (server/web/src → ai.js). */
  function aiBridge() {
    return window.PolarBearAI || null;
  }

  function mountAiPage(view) {
    const root = $('#view-root');
    const bridge = aiBridge();
    if (!bridge) {
      root.innerHTML = errorBoxHtml(new ApiError('AI 组件未加载，请强制刷新页面。', 0, 'AI_BUNDLE'));
      return;
    }
    root.innerHTML = '<div id="ai-page-slot"></div>';
    bridge.mount($('#ai-page-slot'), { view });
  }

  views.ai = async function () { mountAiPage('jobs'); };
  views.settings = async function () { mountAiPage('settings'); };

  views.search = async function (route) {
    const token = state.renderToken;
    const root = $('#view-root');
    const query = (route.query || '').trim();
    if (state.lastSearch !== query) {
      state.lastSearch = query;
      $('#search-input').value = query;
    }
    if (!query) {
      root.innerHTML = `<div class="heading"><h1>搜索</h1><p>输入合集、作者或曲目名称</p></div>`;
      return;
    }
    root.innerHTML = loadingHtml('正在搜索…');
    const results = await apiGet('/v1/library/search', { q: query, limit: 100 });
    if (stale(token)) return;
    const collections = [];
    const tracks = [];
    (results || []).forEach((item) => {
      if (!item) return;
      if (item.type === 'collection') { state.collectionCache.set(item.data.id, item.data); collections.push(item.data); }
      else if (item.type === 'track') tracks.push(cacheTrack(item.data));
    });
    root.innerHTML = `<div class="heading"><h1>“${esc(query)}”</h1><p>${collections.length} 个合集 · ${tracks.length} 个曲目</p></div>` +
      (collections.length ? `<h2 class="section-title">合集</h2><div class="grid">${collections.map(collectionCardHtml).join('')}</div>` : '') +
      (tracks.length ? `<h2 class="section-title">曲目</h2><div class="track-list">${tracks.map((track) => trackRowHtml(track)).join('')}</div>` : '') +
      (!collections.length && !tracks.length ? emptyHtml('没有找到结果', '换个关键词试试。') : '');
    hydrateCovers(root);
  };

  views.track = async function (route) {
    const token = state.renderToken;
    const root = $('#view-root');
    root.innerHTML = loadingHtml('正在加载曲目详情…');
    const detail = await apiGet(`/v1/library/tracks/${encodeURIComponent(route.id)}`);
    if (stale(token)) return;
    if (!detail || !detail.track) throw new ApiError('未找到该曲目。', 404, 'NOT_FOUND');
    cacheTrack(detail.track);
    const track = detail.track;
    const collection = detail.collection || null;
    if (collection) state.collectionCache.set(collection.id, collection);
    const playback = detail.playback || track.playback || null;
    const pct = playback && playback.duration ? Math.max(0, Math.min(100, (Number(playback.position) || 0) / playback.duration * 100)) : 0;
    const info = [];
    info.push(['文件名', track.filename]);
    info.push(['来源', locationLabel(track.locationType)]);
    info.push(['类型', mediaLabel(track.mediaKind)]);
    info.push(['时长', fmtDuration(track.duration)]);
    if (track.fileSize !== null && track.fileSize !== undefined) info.push(['大小', fmtBytes(track.fileSize)]);
    if (track.characterCount !== null && track.characterCount !== undefined) info.push(['字数', Number(track.characterCount).toLocaleString()]);
    if (track.chapter) info.push(['章节', track.chapter]);
    if (track.trackNumber) info.push(['音轨', track.trackNumber]);
    if (track.checksum) info.push(['校验', track.checksum]);
    if (playback && playback.updatedAt) info.push(['上次播放', fmtDateTime(playback.updatedAt)]);
    const listening = detail.listening || { sessions: 0, totalSec: 0, lastListenedAt: null };
    if (listening.sessions) info.push(['收听次数', `${listening.sessions} 次`]);
    if (listening.lastListenedAt) info.push(['最后收听', fmtDateTime(listening.lastListenedAt)]);

    const summary = detail.summary;
    const metadata = track.metadata && typeof track.metadata === 'object' ? track.metadata : null;
    const metadataEntries = metadata ? Object.keys(metadata).map((key) => [key, metadata[key]]) : [];

    root.innerHTML = `
      <button class="back" type="button" data-action="nav" data-href="#/library">‹ 返回书库</button>
      <div class="detail-head">
        ${collection ? coverHtml(collection) : '<div class="cover cover-placeholder">🐻</div>'}
        <div class="detail-head-text">
          <h1>${esc(track.displayName || track.filename || '未命名曲目')}</h1>
          <p class="detail-sub">${esc(collection ? collection.title : '独立曲目')}${collection && collection.author ? ` · ${collection.author}` : ''}</p>
          <div class="badges">
            <span class="badge">${esc(mediaLabel(track.mediaKind))}</span>
            <span class="badge">${esc(locationLabel(track.locationType))}</span>
            ${track.isFavorite ? '<span class="badge star">★ 收藏</span>' : ''}
            ${track.isArchived ? '<span class="badge archived">已归档</span>' : ''}
          </div>
          <div class="player-controls">
            <button class="btn btn-primary" type="button" data-action="play" data-id="${esc(track.id)}">
              ${track.locationType === 'text' || track.locationType === 'cachedText' ? '▤ 阅读文本' : '▶ 播放'}
            </button>
            ${track.locationType === 'text' || track.locationType === 'cachedText' ? '' : `
            <button class="btn btn-sm" type="button" data-action="sync-track" data-id="${esc(track.id)}">同步到服务器</button>
            <button class="btn btn-sm" type="button" data-action="download-track" data-id="${esc(track.id)}">下载本地</button>`}
          </div>
        </div>
      </div>

      ${playback && playback.duration ? `<section class="detail-section"><h2>播放进度</h2>
        <div class="progress" style="height:8px"><i style="width:${pct.toFixed(1)}%"></i></div>
        <p class="detail-sub">${fmtDuration(playback.position)} / ${fmtDuration(playback.duration)}</p></section>` : ''}

      <section class="detail-section"><h2>曲目信息</h2>
        <div class="info-grid">${info.filter((entry) => entry[1] !== null && entry[1] !== undefined && entry[1] !== '')
          .map((entry) => `<div class="info-item"><label>${esc(entry[0])}</label><span class="${entry[0] === '校验' ? 'mono' : ''}">${esc(entry[1])}</span></div>`).join('')}</div>
      </section>

      ${track.description ? `<section class="detail-section"><h2>曲目描述</h2><p class="summary-body">${esc(track.description)}</p></section>` : ''}

      ${metadataEntries.length ? `<section class="detail-section"><h2>元数据</h2>
        <div class="info-grid">${metadataEntries.map((entry) => `<div class="info-item"><label>${esc(entry[0])}</label><span>${esc(entry[1])}</span></div>`).join('')}</div></section>` : ''}

      <section class="detail-section"><h2>AI 摘要</h2>
        ${summary ? `<div class="summary-block">
          ${summary.title ? `<h3 class="summary-title">${esc(summary.title)}</h3>` : ''}
          ${summary.body ? `<p class="summary-body">${esc(summary.body)}</p>` : ''}
          ${summary.keywords && summary.keywords.length ? `<div class="keywords">${summary.keywords.map((word) => `<span>${esc(word)}</span>`).join('')}</div>` : ''}
          ${summary.sections && summary.sections.length ? `<details class="summary-sections" open><summary>${summary.sections.length} 个章节摘要 · 点时间可跳转</summary>
            ${summary.sections.map((section) => `<div class="summary-section">${jumpChip(track.id, section.startMs, section.title)}<p>${esc(section.summary)}</p></div>`).join('')}
          </details>` : ''}
        </div>` : '<p class="detail-sub">这个曲目还没有生成摘要。</p>'}
      </section>

      <div id="ai-track-slot"></div>

      <section class="detail-section"><h2>转录</h2><div id="transcript-body">${loadingHtml('正在加载转录…')}</div></section>`;
    hydrateCovers(root);
    loadTranscript(track.id);
    const bridge = aiBridge();
    const slot = $('#ai-track-slot');
    if (bridge && slot) {
      bridge.mount(slot, {
        view: 'track',
        trackId: track.id,
        hasTranscript: Boolean(detail.transcript),
        // A finished job wrote new rows: re-render so summary/transcript update.
        onChanged: () => {
          if (state.route.name === 'track' && state.route.id === track.id) renderRoute();
        }
      });
    }
  };

  async function loadTranscript(trackId) {
    const host = $('#transcript-body');
    if (!host) return;
    if (state.route.name !== 'track' || state.route.id !== trackId) return;
    try {
      const data = await apiGet(`/v1/library/tracks/${encodeURIComponent(trackId)}/transcript`, { fullText: 0 });
      if (!data) { host.innerHTML = '<p class="detail-sub">这个曲目没有转录内容。</p>'; return; }
      const segments = data.segments || [];
      host.innerHTML = `
        <p class="detail-sub">${segments.length} 段 · ${esc(data.language || '未知语言')}</p>
        ${segments.length ? `<div class="transcript-segments">${segments.map((segment) => `
          <div class="segment">
            ${jumpChip(trackId, segment.startMs)}
            <div class="seg-text">${segment.speaker ? `<span class="speaker">${esc(segment.speaker)}</span>` : ''}${esc(segment.text)}</div>
          </div>`).join('')}</div>` : '<p class="detail-sub">转录没有分段内容。</p>'}
        <div class="player-controls" style="margin-top:12px">
          <button class="btn btn-sm" type="button" data-action="transcript-full">显示全文</button>
        </div>`;
    } catch (err) {
      host.innerHTML = `<div class="error-box"><strong>转录加载失败</strong><p>${esc(err.message)}</p>
        <button class="btn" type="button" data-action="retry-transcript">重试</button></div>`;
    }
  }

  async function showTranscriptFullText(trackId) {
    const host = $('#transcript-body');
    if (!host) return;
    const button = $('[data-action="transcript-full"]', host);
    if (button) { button.disabled = true; button.textContent = '加载中…'; }
    try {
      const data = await apiGet(`/v1/library/tracks/${encodeURIComponent(trackId)}/transcript`, { fullText: 1 });
      if (!data || !data.fullText) {
        showNotice('这个转录没有全文内容。');
        if (button) { button.disabled = false; button.textContent = '显示全文'; }
        return;
      }
      const segments = data.segments || [];
      host.innerHTML = `
        <p class="detail-sub">${segments.length} 段 · ${esc(data.language || '未知语言')}</p>
        <pre class="transcript-full">${esc(data.fullText)}</pre>
        <div class="player-controls" style="margin-top:12px">
          <button class="btn btn-sm" type="button" data-action="transcript-segments">查看分段</button>
        </div>`;
    } catch (err) {
      showNotice('加载全文失败：' + err.message);
      if (button) { button.disabled = false; button.textContent = '显示全文'; }
    }
  }

  /* ---------------- notice bar ---------------- */

  function ensureNoticeBar() {
    if ($('#notice-bar')) return $('#notice-bar');
    const bar = document.createElement('div');
    bar.id = 'notice-bar';
    bar.className = 'notice-host';
    bar.addEventListener('click', (event) => {
      const button = event.target.closest('[data-action="dismiss-notice"]');
      if (button) bar.innerHTML = '';
    });
    const main = $('.main');
    main.insertBefore(bar, $('#view-root'));
    return bar;
  }

  function showNotice(text, kind) {
    const bar = ensureNoticeBar();
    bar.innerHTML = `<div class="notice ${kind === 'warn' ? 'warn' : ''}"><span>${esc(text)}</span>
      <button class="icon-btn" type="button" data-action="dismiss-notice" aria-label="关闭提示">✕</button></div>`;
  }

  function clearNotice() {
    const bar = $('#notice-bar');
    if (bar) bar.innerHTML = '';
  }

  const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

  async function ensureLocalAudio(trackId) {
    let status = await apiGet(`/v1/library/mirror/tracks/${encodeURIComponent(trackId)}/status`);
    if (status.status === 'complete') return;
    if (status.status !== 'downloading') await apiPost(`/v1/library/mirror/tracks/${encodeURIComponent(trackId)}/start`);
    for (let attempt = 0; attempt < 3600; attempt += 1) {
      await sleep(1000);
      status = await apiGet(`/v1/library/mirror/tracks/${encodeURIComponent(trackId)}/status`);
      if (status.status === 'complete') return;
      if (status.status === 'failed') throw new ApiError(status.error || '下载失败。', 409, 'MEDIA_DOWNLOAD_FAILED');
      const downloaded = fmtBytes(status.downloadedBytes) || '0 B';
      const expected = fmtBytes(status.expectedBytes) || '未知大小';
      showNotice(`正在下载：${downloaded} / ${expected}`, 'warn');
    }
    throw new ApiError('下载等待超时，请稍后重试。', 408, 'MEDIA_DOWNLOAD_TIMEOUT');
  }

  /* ---------------- media sync / download ---------------- */

  function statusBadgeHtml(status) {
    if (!status) return '';
    if (status.status === 'failed') return `同步失败`;
    return '';
  }

  function syncLabel(status) {
    if (!status) return '同步';
    if (status.status === 'complete') return '已同步';
    if (status.status === 'downloading') {
      const pct = status.expectedBytes ? Math.min(100, Math.round((status.downloadedBytes || 0) / status.expectedBytes * 100)) : 0;
      return pct ? `${pct}%` : '同步中';
    }
    if (status.status === 'failed') return '重试';
    return '同步';
  }

  function applyStatus(trackId, status) {
    state.local.set(trackId, status);
    const row = document.querySelector(`.track-row[data-track-id="${CSS.escape(trackId)}"]`);
    if (!row) return;
    const host = row.querySelector('[data-role="local"]');
    if (host) {
      host.textContent = statusBadgeHtml(status);
      if (status.status === 'failed') host.title = status.error || '同步失败';
      else host.removeAttribute('title');
    }
    const button = row.querySelector('[data-action="sync-track"]');
    if (button) {
      button.textContent = syncLabel(status);
      button.disabled = status.status === 'complete' || status.status === 'downloading';
      if (status.status === 'failed') button.title = status.error || '同步失败';
      else button.title = '下载到服务器本地';
    }
  }

  async function fetchStatuses(query) {
    try {
      const statuses = await apiGet('/v1/library/mirror/statuses', query);
      Object.keys(statuses).forEach((trackId) => applyStatus(trackId, statuses[trackId]));
      return statuses;
    } catch (err) {
      return {};
    }
  }

  function refreshTrackStatuses(ids) {
    const unique = Array.from(new Set(ids)).filter(Boolean);
    if (!unique.length) return Promise.resolve({});
    return fetchStatuses({ ids: unique.join(',') });
  }

  function startDownload(url) {
    const anchor = document.createElement('a');
    anchor.href = relUrl(url);
    anchor.rel = 'noopener';
    document.body.appendChild(anchor);
    anchor.click();
    anchor.remove();
  }

  async function pollSync(query, settleRounds = 40) {
    const token = state.renderToken;
    clearTimeout(state.pollTimer);
    for (let round = 0; round < settleRounds; round += 1) {
      await sleep(2500);
      if (token !== state.renderToken) return;
      const statuses = await fetchStatuses(query);
      const values = Object.values(statuses);
      const failed = values.filter((entry) => entry.status === 'failed').length;
      const busy = values.filter((entry) => entry.status === 'downloading' || entry.status === 'pending').length;
      if (!busy) {
        loadMirrorStatus();
        showNotice(failed ? `同步结束，${failed} 首失败` : '同步完成', failed ? 'warn' : undefined);
        return;
      }
      showNotice(`同步中，还剩 ${busy} 首${failed ? `（${failed} 首失败）` : ''}…`, 'warn');
    }
    loadMirrorStatus();
    showNotice('同步仍在后台继续，稍后刷新即可看到结果。', 'warn');
  }

  async function syncTracks(ids) {
    const unique = Array.from(new Set(ids)).filter(Boolean);
    if (!unique.length) return;
    showNotice(`正在提交 ${unique.length} 首曲目…`, 'warn');
    try {
      const result = await apiPost('/v1/library/mirror/sync', { trackIds: unique });
      const parts = [];
      if (result.started) parts.push(`${result.started} 首开始同步`);
      if (result.complete) parts.push(`${result.complete} 首已在本机`);
      if (result.skipped) parts.push(`${result.skipped} 首跳过`);
      const failures = result.failed || [];
      if (failures.length) parts.push(`${failures.length} 首失败：${failures[0].error}`);
      showNotice(parts.join('，') || '没有可同步的曲目', failures.length ? 'warn' : undefined);
      await refreshTrackStatuses(unique);
      if (result.started) pollSync({ ids: unique.join(',') });
    } catch (err) {
      showNotice('同步失败：' + err.message, 'warn');
      refreshTrackStatuses(unique);
    }
  }

  async function syncCollection(collectionId) {
    const archivedOnly = state.tracks.archivedOnly ? 1 : 0;
    showNotice('正在提交换集同步…', 'warn');
    try {
      const result = await apiPost(buildUrl(`/v1/library/collections/${encodeURIComponent(collectionId)}/sync`, { archivedOnly }));
      const failures = result.failed || [];
      const parts = [];
      if (result.started) parts.push(`${result.started} 首开始同步`);
      if (result.complete) parts.push(`${result.complete} 首已在本机`);
      if (failures.length) parts.push(`${failures.length} 首失败：${failures[0].error}`);
      showNotice(parts.join('，') || '没有需要同步的曲目', failures.length ? 'warn' : undefined);
      fetchStatuses({ collectionId, archivedOnly });
      if (result.started) pollSync({ collectionId, archivedOnly });
    } catch (err) {
      showNotice('同步失败：' + err.message, 'warn');
    }
  }

  async function downloadTrack(trackId) {
    const source = await apiGet(`/v1/library/tracks/${encodeURIComponent(trackId)}/playback`);
    if (!source || !source.kind) throw new ApiError('这个曲目没有可下载的音频。', 404, 'NOT_FOUND');
    if (source.kind === 'baidu') {
      await ensureLocalAudio(trackId);
      refreshTrackStatuses([trackId]);
    }
    startDownload(`/v1/library/tracks/${encodeURIComponent(trackId)}/download`);
  }

  async function downloadTracks(ids) {
    const unique = Array.from(new Set(ids)).filter(Boolean);
    for (let index = 0; index < unique.length; index += 1) {
      const track = state.trackCache.get(unique[index]);
      const label = track ? (track.displayName || track.filename || '') : '';
      try {
        showNotice(`正在下载 ${index + 1}/${unique.length}${label ? `：${label}` : ''}`, 'warn');
        await downloadTrack(unique[index]);
      } catch (err) {
        showNotice(`第 ${index + 1} 首下载失败：${err.message}`, 'warn');
        return;
      }
      await sleep(1200);
    }
    loadMirrorStatus();
    showNotice(`已开始下载 ${unique.length} 首。`);
  }

  async function exportCollection(collectionId) {
    const archivedOnly = state.tracks.archivedOnly ? 1 : 0;
    showNotice('正在检查本地文件…', 'warn');
    const statuses = await fetchStatuses({ collectionId, archivedOnly });
    const ids = Object.keys(statuses);
    if (!ids.length) {
      showNotice('合集内没有可下载的曲目。');
      return;
    }
    const missing = ids.filter((trackId) => statuses[trackId].status !== 'complete').length;
    if (missing) {
      showNotice(`还有 ${missing} 首没有同步到服务器，请先点「同步合集」。`, 'warn');
      return;
    }
    clearNotice();
    startDownload(buildUrl(`/v1/library/collections/${encodeURIComponent(collectionId)}/download.zip`, { archivedOnly }));
  }

  /* ---------------- selection ---------------- */

  function selectionBar() {
    return $('#selection-bar');
  }

  function renderSelectionBar() {
    const bar = selectionBar();
    const list = $('#track-list');
    if (!bar) return;
    const count = state.selection.ids.size;
    bar.hidden = !state.selection.active;
    if (list) list.classList.toggle('selecting', state.selection.active);
    const label = bar.querySelector('.selection-count');
    if (label) label.textContent = `已选 ${count} 首`;
    const actions = bar.querySelectorAll('[data-action^="selection-"]');
    actions.forEach((button) => {
      const needsPick = button.dataset.action !== 'selection-close' && button.dataset.action !== 'selection-all';
      button.disabled = needsPick && count === 0;
    });
  }

  function setSelectionMode(active) {
    state.selection.active = active;
    if (!active) {
      state.selection.ids.clear();
      $$('.track-row .pick input').forEach((input) => { input.checked = false; });
    }
    renderSelectionBar();
  }

  function setPicked(trackId, picked) {
    if (picked) state.selection.ids.add(trackId);
    else state.selection.ids.delete(trackId);
    renderSelectionBar();
  }

  async function selectAllTracks() {
    const collectionId = state.tracks.id;
    if (!collectionId) return;
    try {
      const result = await apiGet(`/v1/library/collections/${encodeURIComponent(collectionId)}/track-ids`, {
        archivedOnly: state.tracks.archivedOnly ? 1 : 0
      });
      const ids = result.ids || [];
      state.selection.ids = new Set(ids);
      $$('.track-row').forEach((row) => {
        const input = row.querySelector('.pick input');
        if (input) input.checked = state.selection.ids.has(row.dataset.trackId);
      });
      renderSelectionBar();
      showNotice(`已选择 ${ids.length} 首`, 'warn');
    } catch (err) {
      showNotice('全选失败：' + err.message, 'warn');
    }
  }

  /* ---------------- media session (lock screen / headphones) ---------------- */

  const mediaSessionSupported = typeof navigator !== 'undefined' && 'mediaSession' in navigator;

  function playlistNeighbors(trackId) {
    const items = state.tracks.items || [];
    const index = items.findIndex((item) => item.id === trackId);
    if (index < 0) return { previous: null, next: null };
    return {
      previous: index > 0 ? items[index - 1].id : null,
      next: index + 1 < items.length ? items[index + 1].id : null
    };
  }

  function seekTo(seconds) {
    if (!state.player.track) return;
    const duration = isFinite(audio.duration) && audio.duration > 0 ? audio.duration : null;
    const target = Math.max(0, duration ? Math.min(seconds, Math.max(0, duration - 1)) : seconds);
    try { audio.currentTime = target; } catch (err) { return; }
    state.player.pendingResume = null;
    updatePlayerProgress();
    updateMediaSessionPosition(true);
  }

  function seekBy(delta) {
    if (!state.player.track) return;
    seekTo((audio.currentTime || 0) + delta);
  }

  // Play `trackId` from `ms`: seek when it is already loaded, otherwise load it
  // first and jump once its metadata is known.
  async function jumpTo(trackId, ms) {
    const seconds = Math.max(0, (Number(ms) || 0) / 1000);
    const apply = () => {
      seekTo(seconds);
      audio.play().catch(() => showNotice('播放失败，请检查网络连接。'));
    };
    const loaded = Boolean(state.player.track) && state.player.track.id === trackId;
    if (!loaded) await playTrack(trackId, true);
    // playTrack gives up for text tracks or missing sources: never seek another track.
    if (!state.player.track || state.player.track.id !== trackId) return;
    if (audio.readyState >= 1) apply();
    else audio.addEventListener('loadedmetadata', apply, { once: true });
  }

  function updateMediaSession() {
    if (!mediaSessionSupported) return;
    const session = navigator.mediaSession;
    const track = state.player.track;
    if (!track) {
      session.metadata = null;
      session.playbackState = 'none';
      return;
    }
    const collection = state.collectionCache.get(track.collectionId) || null;
    const artwork = collection ? coverSrc(collection) : '';
    const album = track.chapter || (collection && collection.title) || 'PolarBear';
    try {
      session.metadata = new MediaMetadata({
        title: track.displayName || track.filename || '未命名曲目',
        artist: (collection && collection.title) || track.filename || 'PolarBear',
        album,
        artwork: artwork ? [{ src: artwork }] : []
      });
    } catch (err) {
      /* MediaMetadata missing on old WebKit — lock screen falls back to the URL title. */
    }
    const neighbors = playlistNeighbors(track.id);
    try {
      session.setActionHandler('nexttrack', neighbors.next ? () => { playTrack(neighbors.next, true); } : null);
      session.setActionHandler('previoustrack', neighbors.previous ? () => { playTrack(neighbors.previous, true); } : null);
    } catch (err) {
      /* Actions are optional. */
    }
    updateMediaSessionPosition(true);
  }

  let mediaSessionSyncedAt = 0;

  function updateMediaSessionPosition(force) {
    if (!mediaSessionSupported) return;
    const session = navigator.mediaSession;
    if (typeof session.setPositionState !== 'function') return;
    if (!state.player.track) return;
    const now = Date.now();
    if (!force && now - mediaSessionSyncedAt < 1000) return;
    const duration = isFinite(audio.duration) && audio.duration > 0
      ? audio.duration
      : Number(state.player.track.duration) || 0;
    if (!duration) return;
    mediaSessionSyncedAt = now;
    const position = Math.max(0, Math.min(Number(audio.currentTime) || 0, duration));
    try {
      session.setPositionState({ duration, playbackRate: audio.playbackRate || 1, position });
    } catch (err) {
      /* Out-of-range values throw on Safari; the next tick retries. */
    }
  }

  function updateMediaSessionState() {
    if (!mediaSessionSupported) return;
    navigator.mediaSession.playbackState = state.player.playing ? 'playing' : (state.player.track ? 'paused' : 'none');
  }

  function registerMediaSession() {
    if (!mediaSessionSupported) return;
    const session = navigator.mediaSession;
    const handlers = {
      play: () => { if (audio.paused) audio.play().catch(() => showNotice('播放失败，请检查网络连接。')); },
      pause: () => { audio.pause(); },
      seekbackward: (details) => seekBy(-Math.abs((details && details.seekOffset) || 15)),
      seekforward: (details) => seekBy(Math.abs((details && details.seekOffset) || 30)),
      seekto: (details) => { if (details && typeof details.seekTime === 'number') seekTo(details.seekTime); }
    };
    Object.keys(handlers).forEach((action) => {
      try { session.setActionHandler(action, handlers[action]); } catch (err) { /* unsupported action */ }
    });
  }

  /* ---------------- playback ---------------- */

  async function playTrack(trackId, autoplay) {
    const track = state.trackCache.get(trackId);
    if (!track) {
      try {
        const detail = await apiGet(`/v1/library/tracks/${encodeURIComponent(trackId)}`);
        if (!detail || !detail.track) throw new ApiError('未找到该曲目。', 404, 'NOT_FOUND');
        cacheTrack(detail.track);
        playTrack(trackId, autoplay);
        return;
      } catch (err) {
        showNotice('无法加载曲目：' + err.message);
        return;
      }
    }
    if (track.playable === false) {
      showNotice('这个曲目当前不可播放。');
      return;
    }
    const kind = track.locationType;
    if (kind === 'text' || kind === 'cachedText') {
      await openTextModal(track);
      return;
    }
    let source;
    try {
      if (kind === 'baidu') {
        showNotice('正在准备本地播放…', 'warn');
        await ensureLocalAudio(track.id);
        clearNotice();
        source = { kind: 'local', value: `/v1/library/tracks/${encodeURIComponent(track.id)}/audio` };
      } else {
        source = await apiGet(`/v1/library/tracks/${encodeURIComponent(track.id)}/playback`);
      }
    } catch (err) {
      showNotice('无法准备播放：' + err.message, 'warn');
      return;
    }
    if (!source || !source.value) {
      showNotice('这个曲目没有可用的播放地址。');
      return;
    }
    startAudio(track, source.localUrl || source.value);
    if (autoplay) audio.play().catch(() => showNotice('播放失败，请检查网络连接。'));
  }

  function startAudio(track, url) {
    const src = relUrl(url);
    const apiPosition = track.playback ? Number(track.playback.position) || 0 : 0;
    const localPosition = savedPosition(track.id);
    // Whichever client recorded progress last wins; an old local entry must not
    // override a newer position that came from the phone.
    const localAt = Number((state.resume[track.id] || {}).updatedAt) || 0;
    const apiAt = track.playback ? parseServerTime(track.playback.updatedAt) : 0;
    const resumeAt = localAt > apiAt ? localPosition : apiPosition;
    const pending = resumeAt > 3 ? resumeAt : null;

    state.player.track = track;
    state.player.subtitle = track.chapter || track.filename || '';
    state.player.source = src;
    state.player.playing = false;
    state.player.pendingResume = pending;
    audio.src = src;
    renderPlayer();
    updateMediaSession();
    updateMediaSessionState();
  }

  function renderPlayer() {
    const player = $('#player');
    const current = state.player.track;
    if (!current) {
      player.hidden = true;
      app.classList.remove('has-player');
      syncPlayerHeight();
      return;
    }
    player.hidden = false;
    app.classList.add('has-player');
    const pending = state.player.pendingResume;
    const resumeRow = pending
      ? `<div class="player-resume"><span>上次播放到 ${fmtDuration(pending)}</span>
          <button class="btn btn-sm btn-primary" type="button" data-action="resume">继续播放</button>
          <button class="btn btn-sm" type="button" data-action="restart">从头开始</button></div>`
      : '';
    player.innerHTML = `${resumeRow}
      <div class="player-now">
        <div class="mini-cover">🐻</div>
        <div class="player-now-text">
          <b>${esc(current.displayName || current.filename || '未命名曲目')}</b>
          <small>${esc(state.player.subtitle || '')}</small>
        </div>
      </div>
      <div class="player-controls">
        <button class="icon-btn" type="button" data-action="restart" aria-label="从头开始" title="从头开始">↺</button>
        <button class="btn" type="button" data-action="toggle" aria-label="${state.player.playing ? '暂停' : '播放'}">${state.player.playing ? '❚❚' : '▶'}</button>
      </div>
      <div class="player-timeline">
        <span class="player-time" id="pos-time">0:00</span>
        <input type="range" id="seek" min="0" max="1" step="1" value="0" aria-label="播放进度">
        <span class="player-time" id="dur-time">0:00</span>
      </div>`;
    updatePlayerProgress();
    syncPlayerHeight();
  }

  function syncPlayerHeight() {
    const player = $('#player');
    const height = player && !player.hidden ? Math.ceil(player.getBoundingClientRect().height) : 0;
    document.documentElement.style.setProperty('--player-h', `${height}px`);
  }

  function updatePlayerProgress() {
    if (state.player.scrubbing) return;
    const seek = $('#seek');
    const pos = $('#pos-time');
    const dur = $('#dur-time');
    if (!seek) return;
    const duration = isFinite(audio.duration) && audio.duration > 0 ? audio.duration : (state.player.track && state.player.track.duration) || 0;
    seek.max = String(Math.max(1, Math.round(duration)));
    seek.value = String(Math.min(Math.round(audio.currentTime || 0), Number(seek.max)));
    if (pos) pos.textContent = fmtDuration(audio.currentTime || 0);
    if (dur) dur.textContent = fmtDuration(duration);
  }

  function togglePlayback() {
    if (!state.player.track) return;
    if (state.player.pendingResume !== null) { resumePlayback(); return; }
    if (audio.paused) {
      audio.play().catch(() => showNotice('播放失败，请检查网络连接。'));
    } else {
      audio.pause();
    }
  }

  function restartPlayback() {
    if (!state.player.track) return;
    state.player.pendingResume = null;
    const start = () => {
      try { audio.currentTime = 0; } catch (err) { /* ignore */ }
      audio.play().catch(() => showNotice('播放失败，请检查网络连接。'));
    };
    if (audio.readyState >= 1) start();
    else audio.addEventListener('loadedmetadata', start, { once: true });
    renderPlayer();
  }

  function resumePlayback() {
    if (!state.player.track) return;
    const target = state.player.pendingResume || 0;
    state.player.pendingResume = null;
    const start = () => {
      const limit = isFinite(audio.duration) && audio.duration > 0 ? Math.max(0, audio.duration - 1) : target;
      try { audio.currentTime = Math.max(0, Math.min(target, limit)); } catch (err) { /* ignore */ }
      audio.play().catch(() => showNotice('播放失败，请检查网络连接。'));
    };
    if (audio.readyState >= 1) start();
    else audio.addEventListener('loadedmetadata', start, { once: true });
    renderPlayer();
  }

  audio.addEventListener('loadedmetadata', () => {
    const pending = state.player.pendingResume;
    if (pending) {
      const limit = isFinite(audio.duration) && audio.duration > 0 ? Math.max(0, audio.duration - 1) : pending;
      try { audio.currentTime = Math.max(0, Math.min(pending, limit)); } catch (err) { /* ignore */ }
    }
    updatePlayerProgress();
  });
  audio.addEventListener('timeupdate', () => {
    updatePlayerProgress();
    updateMediaSessionPosition(false);
  });
  audio.addEventListener('play', () => {
    state.player.playing = true;
    renderPlayer();
    updateMediaSessionState();
    updateMediaSessionPosition(true);
  });
  audio.addEventListener('loadedmetadata', updateMediaSessionPosition);
  audio.addEventListener('pause', () => {
    state.player.playing = false;
    renderPlayer();
    updateMediaSessionState();
    if (state.player.track) {
      rememberPosition(state.player.track.id, audio.currentTime, isFinite(audio.duration) ? audio.duration : null);
      pushResume(state.player.track.id);
    }
  });
  audio.addEventListener('ended', () => {
    state.player.playing = false;
    renderPlayer();
    updateMediaSessionState();
    if (state.player.track) {
      rememberPosition(state.player.track.id, 0, isFinite(audio.duration) ? audio.duration : null);
      pushResume(state.player.track.id);
    }
  });
  audio.addEventListener('error', () => {
    if (!state.player.track) return;
    showNotice('播放失败：音频地址无法访问。');
  });
  window.addEventListener('beforeunload', () => {
    if (!state.player.track) return;
    // Only re-stamp while actually playing: a paused tab would otherwise claim
    // its old position is newer than what the phone has played since.
    if (!audio.paused) rememberPosition(state.player.track.id, audio.currentTime, isFinite(audio.duration) ? audio.duration : null);
    pushResume(state.player.track.id);
  });

  setInterval(() => {
    if (!state.player.track || audio.paused) return;
    rememberPosition(state.player.track.id, audio.currentTime, isFinite(audio.duration) ? audio.duration : null);
  }, 3000);

  setInterval(() => {
    if (!state.player.track || audio.paused) return;
    pushResume(state.player.track.id);
  }, 10000);

  registerMediaSession();

  /* ---------------- text modal ---------------- */

  const modalRoot = $('#modal-root');

  function openModal(html) {
    modalRoot.innerHTML = `<div class="modal" role="dialog" aria-modal="true">${html}</div>`;
    modalRoot.hidden = false;
    document.body.classList.add('no-scroll');
  }

  function closeModal() {
    if (!modalRoot || modalRoot.hidden) return;
    modalRoot.hidden = true;
    modalRoot.innerHTML = '';
    document.body.classList.remove('no-scroll');
  }

  modalRoot.addEventListener('click', (event) => {
    if (event.target === modalRoot || event.target.closest('[data-action="close-modal"]')) closeModal();
  });

  async function openTextModal(track) {
    let content = '';
    try {
      const data = await apiGet(`/v1/library/tracks/${encodeURIComponent(track.id)}/text`);
      content = data && data.content ? data.content : '';
    } catch (err) {
      content = '';
      showNotice('读取文本失败：' + err.message);
    }
    openModal(`<div class="modal-head">
        <div class="modal-head-text"><h2>${esc(track.displayName || track.filename || '文本')}</h2>
          <p>${esc(track.chapter || '文本阅读')}</p></div>
        <button class="icon-btn" type="button" data-action="close-modal" aria-label="关闭">✕</button>
      </div>
      <div class="modal-body">${content ? `<pre>${esc(content)}</pre>` : '<p class="detail-sub">这个文本曲目没有内容。</p>'}</div>`);
  }

  /* ---------------- search form ---------------- */

  $('#search-form').addEventListener('submit', (event) => {
    event.preventDefault();
    const query = $('#search-input').value.trim();
    if (!query) return;
    navigate('#/search?q=' + encodeURIComponent(query));
  });

  /* ---------------- delegated actions ---------------- */

  document.addEventListener('keydown', (event) => {
    if (event.key !== 'Enter' && event.key !== ' ') return;
    const row = event.target.closest('.track-row[data-action="track"]');
    if (!row || event.target !== row) return;
    event.preventDefault();
    navigate('#/track/' + encodeURIComponent(row.dataset.id));
  });

  document.addEventListener('click', (event) => {
    const target = event.target.closest('[data-action]');
    if (!target) return;
    const action = target.dataset.action;
    const id = target.dataset.id;
    switch (action) {
      case 'nav':
        navigate(target.dataset.href);
        break;
      case 'collection':
        navigate('#/collection/' + encodeURIComponent(id));
        break;
      case 'track':
        navigate('#/track/' + encodeURIComponent(id));
        break;
      case 'play':
        playTrack(id);
        break;
      case 'jump':
        jumpTo(id, Number(target.dataset.ms) || 0);
        break;
      case 'local-delete':
        openModal(`<div class="modal-head">
            <div class="modal-head-text"><h2>删除本地音频</h2><p>之后仍可重新下载。</p></div>
            <button class="icon-btn" type="button" data-action="close-modal" aria-label="关闭">✕</button>
          </div>
          <div class="modal-body"><div class="player-controls">
            <button class="btn btn-sm" type="button" data-action="close-modal">取消</button>
            <button class="btn btn-sm btn-danger" type="button" data-action="local-delete-confirm" data-id="${esc(id)}">删除</button>
          </div></div>`);
        break;
      case 'local-delete-confirm':
        target.disabled = true;
        target.textContent = '删除中…';
        apiDelete('/v1/library/mirror/files/' + encodeURIComponent(id)).then(() => {
          closeModal();
          loadMirrorStatus();
          renderRoute();
        }).catch((err) => {
          closeModal();
          showNotice('删除失败：' + err.message, 'warn');
        });
        break;
      case 'pick': {
        const input = target.tagName === 'INPUT' ? target : target.querySelector('input');
        if (input) {
          const picked = target.tagName === 'INPUT' ? input.checked : !input.checked;
          if (target.tagName !== 'INPUT') {
            event.preventDefault();
            input.checked = picked;
          }
          setPicked(id, picked);
        }
        break;
      }
      case 'sync-track':
        target.disabled = true;
        syncTracks([id]);
        break;
      case 'download-track':
        target.disabled = true;
        downloadTrack(id)
          .catch((err) => showNotice('下载失败：' + err.message, 'warn'))
          .finally(() => { target.disabled = false; });
        break;
      case 'collection-sync':
        target.disabled = true;
        syncCollection(id).finally(() => { target.disabled = false; });
        break;
      case 'collection-zip':
        target.disabled = true;
        exportCollection(id).finally(() => { target.disabled = false; });
        break;
      case 'dismiss-install': {
        const hint = target.closest('.install-hint');
        try { localStorage.setItem(INSTALL_HINT_KEY, String(Date.now())); } catch (err) { /* ignore */ }
        if (hint) hint.remove();
        break;
      }
      case 'selection-toggle':
        setSelectionMode(true);
        break;
      case 'selection-close':
        setSelectionMode(false);
        break;
      case 'selection-all':
        selectAllTracks();
        break;
      case 'selection-sync':
        syncTracks(Array.from(state.selection.ids));
        break;
      case 'selection-download':
        downloadTracks(Array.from(state.selection.ids));
        break;
      case 'selection-ai': {
        const ids = Array.from(state.selection.ids);
        if (!ids.length || !window.PolarBearAI) break;
        target.disabled = true;
        // Default force=false: existing transcripts are kept, summary still runs.
        window.PolarBearAI.enqueue(ids, 'transcribe_summary', false)
          .then((result) => showNotice(`已提交 ${(result.jobs || []).length} 个 AI 任务，可在「AI 任务」查看进度。`))
          .catch((err) => showNotice('提交 AI 任务失败：' + err.message, 'warn'))
          .finally(() => { target.disabled = false; });
        break;
      }
      case 'more-tracks':
        loadMoreTracks();
        break;
      case 'retry':
        if (state.retry) state.retry();
        break;
      case 'mirror-start':
        target.disabled = true;
        target.textContent = '下载已开始';
        apiPost('/v1/library/mirror/start').then((status) => { state.mirror = status; renderStatus(); }).catch((err) => showNotice('启动下载失败：' + err.message, 'warn'));
        break;
      case 'collection-refresh':
        target.disabled = true;
        target.textContent = '刷新中…';
        apiPost(`/v1/library/collections/${encodeURIComponent(id)}/refresh`)
          .then((result) => {
            loadStatus();
            return renderRoute().then(() => {
              if (result.snapshotError) {
                showNotice(`曲目已写入书库，但页面数据刷新失败：${result.snapshotError}`, 'warn');
                return;
              }
              showNotice(result.added ? `新增 ${result.added} 个曲目（共 ${result.total} 个）` : `已是最新，共 ${result.total} 个曲目`);
            });
          })
          .catch((err) => {
            target.disabled = false;
            target.textContent = '刷新合集';
            showNotice('刷新失败：' + err.message, 'warn');
          });
        break;
      case 'toggle':
        togglePlayback();
        break;
      case 'restart':
        restartPlayback();
        break;
      case 'resume':
        resumePlayback();
        break;
      case 'transcript-full':
        showTranscriptFullText(state.route.id);
        break;
      case 'transcript-segments':
        loadTranscript(state.route.id);
        break;
      case 'retry-transcript':
        loadTranscript(state.route.id);
        break;
      case 'close-modal':
        closeModal();
        break;
      case 'dismiss-notice':
        clearNotice();
        break;
      default:
        break;
    }
  });

  $('#player').addEventListener('input', (event) => {
    if (event.target.id !== 'seek') return;
    state.player.scrubbing = true;
    const value = Number(event.target.value) || 0;
    const pos = $('#pos-time');
    if (pos) pos.textContent = fmtDuration(value);
  });

  $('#player').addEventListener('change', (event) => {
    if (event.target.id !== 'seek') return;
    const value = Number(event.target.value) || 0;
    state.player.scrubbing = false;
    if (isFinite(audio.duration)) audio.currentTime = Math.min(value, audio.duration);
    updatePlayerProgress();
  });

  /* ---------------- render orchestration ---------------- */

  async function renderRoute() {
    const token = ++state.renderToken;
    clearTimeout(state.pollTimer);
    // Unmount React islands before replacing their host DOM.
    if (window.PolarBearAI) window.PolarBearAI.unmountAll();
    state.selection = { active: false, ids: new Set() };
    const route = parseRoute();
    state.route = route;
    updateNavActive();
    renderSidebar();
    const root = $('#view-root');
    clearNotice();
    root.innerHTML = loadingHtml();
    state.retry = () => renderRoute();
    try {
      await views[route.name](route);
    } catch (err) {
      if (token !== state.renderToken) return;
      root.innerHTML = errorBoxHtml(err);
    }
  }

  async function bootstrap() {
    state.resume = loadResume();
    await Promise.all([loadStatus(), loadFolders(), loadMirrorStatus()]);
    renderSidebar();
    await renderRoute();
  }

  async function loadFolders() {
    try {
      state.folders = await apiGet('/v1/library/folders') || [];
    } catch (err) {
      state.folders = [];
    }
    renderSidebar();
  }

  /* ---------------- boot ---------------- */

  function boot() {
    ensurePersistentStorage();
    // The app container may still carry a stale `hidden` attribute from a
    // cached index.html. Clear it here so the client never renders blank.
    const app = $('#app');
    if (app) app.hidden = false;
    apiGet('/v1/library/status')
      .then((status) => {
        state.status = status;
        return bootstrap();
      })
      .catch((err) => {
        state.status = { dbReady: false, snapshotTime: null, sourceMtime: null, tracks: 0, collections: 0, error: err.message };
        bootstrap();
      });
  }

  setInterval(() => {
    if (document.hidden) return;
    loadStatus();
    loadMirrorStatus();
  }, 60000);

  boot();
})();
