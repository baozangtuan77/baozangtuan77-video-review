(function () {
  'use strict';

  const BOOT = window.__BOOTSTRAP__ || {};
  const THEME_KEY = 'video-review-theme';
  const VERIFY_KEY = 'video-review-verify-v1';
  const SAFEZONE_KEY = 'video-review-safezone-v1';
  const ONBOARD_KEY = 'video-review-onboarded-v1';
  const AGENT_POLL_MS = 2500;
  const RATES = [0.75, 1, 1.5, 2];
  const SAFEZONE_CYCLE = ['off', '9:16', '16:9'];
  const SAFEZONE_LABELS = {
    'off': '关闭',
    '9:16': '9:16 竖屏（小红书/抖音）',
    '16:9': '16:9 横屏（B站/YouTube）',
  };

  let CSRF_TOKEN = BOOT.csrf_token || '';

  function loadJsonStorage(key, fallback) {
    try { return JSON.parse(localStorage.getItem(key) || 'null') || fallback; }
    catch (_) { return fallback; }
  }
  function saveJsonStorage(key, val) {
    try { localStorage.setItem(key, JSON.stringify(val)); } catch (_) {}
  }

  function initialSafeZoneMode() {
    try {
      const saved = localStorage.getItem(SAFEZONE_KEY);
      if (saved && SAFEZONE_CYCLE.includes(saved)) return saved;
    } catch (_) {}
    return 'off';
  }

  function initialProjectSlug(projects) {
    const list = Array.isArray(projects) ? projects : [];
    try {
      const qProj = new URLSearchParams(window.location.search).get('project');
      if (qProj && list.some(p => p.slug === qProj)) return qProj;
    } catch (_) {}
    if (BOOT.initial_slug && list.some(p => p.slug === BOOT.initial_slug)) return BOOT.initial_slug;
    return list[0] ? list[0].slug : '';
  }

  const STATE = {
    theme: localStorage.getItem(THEME_KEY) || 'dark',
    projects: Array.isArray(BOOT.projects) ? BOOT.projects : [],
    currentSlug: initialProjectSlug(BOOT.projects),
    ffmpegAvailable: Boolean(BOOT.ffmpeg_available),
    agentConnected: false,
    agentMatching: false,
    agentSlugs: [],
    agentPollTimer: null,
    filmQuery: '',
    filmStage: '',              // '' | pending | approved
    verIdx: 0,
    useHd: false,
    safeZoneMode: initialSafeZoneMode(), // off | 9:16 | 16:9
    compare: false,
    rateIdx: 1,
    sideTab: 'comments',        // comments | shots | verify
    filterOpen: false,
    scopeFilter: 'all',         // all | point | film_wide | global_rule
    composerScope: 'point',
    composerCategory: '花字字幕',
    openSelectId: '',
    draftPin: null,             // { x_norm, y_norm, x, y, canvas: [vw, vh] }
    selectedCmtId: '',
    editingId: '',
    lastPinSig: '',
    submitting: false,
    verifyMap: loadJsonStorage(VERIFY_KEY, {}),
    toastTimer: null,
  };

  const $ = id => document.getElementById(id);
  const esc = s => String(s == null ? '' : s)
    .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
  const mediaUrl = p => `/media?path=${encodeURIComponent(p || '')}`;

  const SCOPE_NAME = { point: '单点', film_wide: '全片通病', global_rule: '全局规则' };

  function fmtMMSS(sec) {
    const s = Math.max(0, Math.floor(Number(sec) || 0));
    return `${String(Math.floor(s / 60)).padStart(2, '0')}:${String(s % 60).padStart(2, '0')}`;
  }
  function fmtPrecise(sec) {
    const s = Math.max(0, Number(sec) || 0);
    const mm = String(Math.floor(s / 60)).padStart(2, '0');
    const ss = String(Math.floor(s % 60)).padStart(2, '0');
    const cs = String(Math.floor((s % 1) * 100)).padStart(2, '0');
    return `${mm}:${ss}.${cs}`;
  }

  function applyTheme(theme) {
    const next = theme === 'light' ? 'light' : 'dark';
    STATE.theme = next;
    document.documentElement.setAttribute('data-theme', next);
    const meta = document.querySelector('meta[name="theme-color"]');
    if (meta) meta.setAttribute('content', next === 'dark' ? '#0A0B0E' : '#FFFFFF');
    try { localStorage.setItem(THEME_KEY, next); } catch (_) {}
  }

  function showToast(msg, undoFn) {
    const el = $('toast');
    if (!el) return;
    el.innerHTML = `<span>${esc(msg)}</span>` + (undoFn ? '<button id="toast-undo-btn" class="btn btn-sm">撤销</button>' : '');
    el.classList.add('show');
    if (undoFn) {
      const ub = $('toast-undo-btn');
      if (ub) ub.addEventListener('click', () => { undoFn(); el.classList.remove('show'); }, { once: true });
    }
    clearTimeout(STATE.toastTimer);
    STATE.toastTimer = setTimeout(() => el.classList.remove('show'), undoFn ? 4400 : 2800);
  }

  async function postJson(url, body, _retried) {
    const r = await fetch(url, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'X-Workbench-Token': CSRF_TOKEN,
      },
      body: JSON.stringify(body || {}),
    });
    if (r.status === 403 && !_retried) {
      try {
        const cr = await fetch('/api/csrf');
        const cd = await cr.json();
        if (cd && cd.csrf_token) {
          CSRF_TOKEN = cd.csrf_token;
          return await postJson(url, body, true);
        }
      } catch (_) {}
    }
    let data = null;
    try { data = await r.json(); } catch (_) {}
    if (!r.ok && (!data || data.ok !== false)) {
      return { ok: false, error: (data && data.error) || `HTTP ${r.status}` };
    }
    return data || { ok: r.ok };
  }

  function currentProject() {
    return STATE.projects.find(p => p.slug === STATE.currentSlug) || STATE.projects[0] || null;
  }
  function currentVersion(proj) {
    if (!proj || !Array.isArray(proj.versions) || !proj.versions.length) return null;
    const idx = Math.max(0, Math.min(STATE.verIdx, proj.versions.length - 1));
    return proj.versions[idx];
  }
  function currentComments(proj) {
    if (!proj) return [];
    const ver = currentVersion(proj);
    const key = ver ? ver.id : 'draft';
    const map = proj.comments_by_version || {};
    return Array.isArray(map[key]) ? map[key] : [];
  }
  function setCurrentComments(proj, items) {
    if (!proj) return;
    if (!proj.comments_by_version) proj.comments_by_version = {};
    const ver = currentVersion(proj);
    proj.comments_by_version[ver ? ver.id : 'draft'] = items;
  }
  function nearestShot(proj, sec) {
    const shots = (proj && proj.shots) || [];
    if (!shots.length) return { id: '整镜', tech: '' };
    const t = Number(sec) || 0;
    for (const s of shots) {
      const ivs = Array.isArray(s.intervals) && s.intervals.length ? s.intervals : [[s.sec || 0, s.end_sec || 0]];
      for (const iv of ivs) {
        const start = Number(iv[0]) || 0;
        const end = iv[1] != null ? Number(iv[1]) : start + 5;
        if (t >= start - 0.1 && t <= end + 0.1) return s;
      }
    }
    return shots[0];
  }
  function prevCommentVersion(proj) {
    if (!proj || !Array.isArray(proj.versions)) return null;
    const map = proj.comments_by_version || {};
    for (let i = STATE.verIdx + 1; i < proj.versions.length; i++) {
      const v = proj.versions[i];
      if (Array.isArray(map[v.id]) && map[v.id].length) return { ver: v, items: map[v.id] };
    }
    for (let i = 0; i < proj.versions.length; i++) {
      if (i === STATE.verIdx) continue;
      const v = proj.versions[i];
      if (Array.isArray(map[v.id]) && map[v.id].length) return { ver: v, items: map[v.id] };
    }
    return null;
  }

  /* ── Adaptive Video Geometry & Pin Projection ───────────────── */
  function syncShellAspect(shellEl, videoEl) {
    if (!shellEl || !videoEl) return;
    const vw = videoEl.videoWidth || 0;
    const vh = videoEl.videoHeight || 0;
    if (vw > 0 && vh > 0) {
      shellEl.style.aspectRatio = `${vw} / ${vh}`;
      shellEl.classList.toggle('is-landscape', vw >= vh);
    } else {
      const defPortrait = (BOOT.default_aspect || '9:16') !== '16:9';
      shellEl.style.aspectRatio = defPortrait ? '9 / 16' : '16 / 9';
      shellEl.classList.toggle('is-landscape', !defPortrait);
    }
  }

  function getVideoContentBox(shellEl, videoEl) {
    const rect = shellEl.getBoundingClientRect();
    const vw = videoEl.videoWidth || 1080;
    const vh = videoEl.videoHeight || 1920;
    const scale = Math.min(rect.width / vw, rect.height / vh);
    const rw = vw * scale;
    const rh = vh * scale;
    const offX = (rect.width - rw) / 2;
    const offY = (rect.height - rh) / 2;
    return {
      left: rect.left + offX,
      top: rect.top + offY,
      offsetLeft: offX,
      offsetTop: offY,
      width: rw,
      height: rh,
      shellWidth: rect.width,
      shellHeight: rect.height,
      vw,
      vh,
    };
  }

  function pinNormCoords(pin) {
    if (!pin || typeof pin !== 'object') return null;
    if (typeof pin.x_norm === 'number' && typeof pin.y_norm === 'number') {
      return {
        xNorm: Math.max(0, Math.min(1, pin.x_norm)),
        yNorm: Math.max(0, Math.min(1, pin.y_norm)),
      };
    }
    if (typeof pin.x === 'number' && typeof pin.y === 'number') {
      const cw = (Array.isArray(pin.canvas) && pin.canvas[0]) ? Number(pin.canvas[0]) : 1080;
      const ch = (Array.isArray(pin.canvas) && pin.canvas[1]) ? Number(pin.canvas[1]) : 1920;
      return {
        xNorm: Math.max(0, Math.min(1, pin.x / cw)),
        yNorm: Math.max(0, Math.min(1, pin.y / ch)),
      };
    }
    return null;
  }

  function unloadVideo(videoEl) {
    if (!videoEl) return;
    try { videoEl.pause(); videoEl.removeAttribute('src'); videoEl.load(); } catch (_) {}
  }

  /* ── Safe-Zone Overlay (9:16 / 16:9 / Off) ──────────────────── */
  function renderSafeOverlay() {
    const ov = $('safe-overlay');
    const shell = $('primary-shell');
    const video = $('main-video');
    if (!ov || !shell || !video) return;
    const mode = STATE.safeZoneMode;
    ov.classList.toggle('show', mode !== 'off');
    if (mode === 'off') {
      ov.innerHTML = '';
      return;
    }
    const box = getVideoContentBox(shell, video);
    ov.style.left = `${box.offsetLeft.toFixed(1)}px`;
    ov.style.top = `${box.offsetTop.toFixed(1)}px`;
    ov.style.width = `${box.width.toFixed(1)}px`;
    ov.style.height = `${box.height.toFixed(1)}px`;

    if (mode === '9:16') {
      ov.innerHTML = `
        <div class="safe-h" style="top:11.5%;"><span class="safe-tag">顶部安全线</span></div>
        <div class="safe-h" style="top:73.5%;"><span class="safe-tag">主字幕区</span></div>
        <div class="safe-h" style="top:84.5%;"><span class="safe-tag">底部禁区</span></div>
        <div class="safe-v" style="left:88%;"></div>`;
    } else {
      ov.innerHTML = `
        <div class="safe-box" style="left:5%;top:5%;right:5%;bottom:5%;"><span class="safe-tag">动作安全区 90%</span></div>
        <div class="safe-h" style="top:10%;"><span class="safe-tag">标题上界 10%</span></div>
        <div class="safe-h" style="top:82%;"><span class="safe-tag">字幕 / 播控安全线 82%</span></div>`;
    }
  }

  function cycleSafeZone(explicitMode) {
    if (explicitMode && SAFEZONE_CYCLE.includes(explicitMode)) {
      STATE.safeZoneMode = explicitMode;
    } else {
      const idx = SAFEZONE_CYCLE.indexOf(STATE.safeZoneMode);
      STATE.safeZoneMode = SAFEZONE_CYCLE[(idx + 1) % SAFEZONE_CYCLE.length];
    }
    try { localStorage.setItem(SAFEZONE_KEY, STATE.safeZoneMode); } catch (_) {}
    renderSafeOverlay();
    renderTopbar();
    showToast(`安全区标尺：${SAFEZONE_LABELS[STATE.safeZoneMode]}`);
  }

  /* ── Popovers & Drawers ─────────────────────────────────────── */
  function closePopovers() {
    ['ver-pop', 'more-pop', 'cluster-pop', 'select-pop'].forEach(id => {
      const el = $(id);
      if (el) el.classList.remove('open');
    });
    STATE.openSelectId = '';
    document.querySelectorAll('[aria-expanded="true"]').forEach(el => {
      if (el.id !== 'filter-toggle') el.setAttribute('aria-expanded', 'false');
    });
  }

  function getSelectConfig(selId) {
    if (selId === 'composer-cat') {
      return {
        value: STATE.composerCategory,
        alignRight: true,
        options: ['花字字幕', '画面构图', '切点节奏', 'BGM/音效', '人像调色', '其他'].map(v => ({ value: v, label: v })),
        onPick: v => { STATE.composerCategory = v; const lb = $('composer-cat-label'); if (lb) lb.textContent = v; },
      };
    }
    return null;
  }

  function openSelectPopover(selId, triggerEl) {
    const wasSame = STATE.openSelectId === selId && $('select-pop').classList.contains('open');
    closePopovers();
    if (wasSame) return;
    const cfg = getSelectConfig(selId);
    if (!cfg) return;
    const pop = $('select-pop');
    pop.innerHTML = cfg.options.map(opt => {
      const active = opt.value === cfg.value;
      return `<button class="select-opt ${active ? 'active' : ''}" role="option" aria-selected="${active}" data-act="pick-select" data-select="${esc(selId)}" data-val="${esc(opt.value)}">
        <span>${esc(opt.label)}</span>
        <svg class="select-opt-check" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><polyline points="20 6 9 17 4 12"/></svg>
      </button>`;
    }).join('');
    pop.style.visibility = 'hidden';
    pop.classList.add('open');
    const tr = triggerEl.getBoundingClientRect();
    const pr = pop.getBoundingClientRect();
    const spaceBelow = window.innerHeight - tr.bottom - 10;
    const openUp = spaceBelow < Math.min(pr.height, 240) && tr.top > pr.height + 12;
    const top = openUp ? Math.max(8, tr.top - pr.height - 6) : Math.min(window.innerHeight - pr.height - 8, tr.bottom + 6);
    let left = cfg.alignRight ? (tr.right - pr.width) : tr.left;
    left = Math.max(8, Math.min(window.innerWidth - pr.width - 8, left));
    pop.style.top = `${Math.round(top)}px`;
    pop.style.left = `${Math.round(left)}px`;
    pop.style.right = 'auto';
    pop.style.visibility = '';
    STATE.openSelectId = selId;
    triggerEl.setAttribute('aria-expanded', 'true');
  }

  function closeDrawers() {
    ['film-drawer', 'detail-drawer'].forEach(id => {
      const el = $(id);
      if (!el) return;
      el.querySelectorAll('video, audio').forEach(unloadVideo);
      el.classList.remove('open');
      el.setAttribute('inert', '');
    });
    $('backdrop').classList.remove('open');
  }

  function openDetailDrawer(title, bodyHtml, footHtml) {
    closeDrawers();
    closePopovers();
    $('detail-drawer-title').textContent = title;
    $('detail-drawer-body').innerHTML = bodyHtml;
    const foot = $('detail-drawer-foot');
    if (footHtml) {
      foot.innerHTML = footHtml;
      foot.classList.remove('hidden');
    } else {
      foot.innerHTML = '';
      foot.classList.add('hidden');
    }
    const dr = $('detail-drawer');
    dr.removeAttribute('inert');
    dr.classList.add('open');
    $('backdrop').classList.add('open');
  }

  function openFilmDrawer() {
    closeDrawers();
    closePopovers();
    renderFilmDrawer();
    const dr = $('film-drawer');
    dr.removeAttribute('inert');
    dr.classList.add('open');
    $('backdrop').classList.add('open');
    const inp = $('film-search');
    if (inp) inp.focus();
  }

  function renderFilmDrawer() {
    const q = STATE.filmQuery.trim().toLowerCase();
    document.querySelectorAll('.stage-filter-btn').forEach(b => {
      b.classList.toggle('active', (b.dataset.stage || '') === STATE.filmStage);
    });
    const list = STATE.projects.filter(p => {
      const tg = String(p.tab_group || 'pending');
      if (STATE.filmStage === 'pending' && tg !== 'pending') return false;
      if (STATE.filmStage === 'approved' && tg !== 'approved') return false;
      if (q && !`${p.title} ${p.slug}`.toLowerCase().includes(q)) return false;
      return true;
    });
    const body = $('film-drawer-body');
    if (!list.length) {
      body.innerHTML = '<div class="feed-empty">没有匹配的视频项目</div>';
      return;
    }
    body.innerHTML = list.map(p => {
      const latestVer = p.versions && p.versions[0];
      const curN = latestVer && p.comments_by_version && Array.isArray(p.comments_by_version[latestVer.id])
        ? p.comments_by_version[latestVer.id].length : 0;
      return `
        <button class="film-row ${p.slug === STATE.currentSlug ? 'active' : ''}" data-act="pick-film" data-slug="${esc(p.slug)}">
          <span class="film-row-title">${esc(p.title)}</span>
          <span class="film-row-sub">
            <span>${esc(p.stage_badge || '待审')}</span>
            ${curN > 0 ? `<span class="mono">${curN} 条批注</span>` : ''}
          </span>
        </button>`;
    }).join('');
  }

  /* ── Onboarding Bar, Agent Status & Help Drawer ─────────────── */
  function renderOnboardingBar() {
    const bar = $('onboard-bar');
    if (!bar) return;
    let dismissed = false;
    try { dismissed = Boolean(localStorage.getItem(ONBOARD_KEY)); } catch (_) {}
    bar.classList.toggle('hidden', dismissed);
  }

  function dismissOnboarding() {
    try { localStorage.setItem(ONBOARD_KEY, '1'); } catch (_) {}
    const bar = $('onboard-bar');
    if (bar) bar.classList.add('hidden');
    requestAnimationFrame(() => {
      renderSafeOverlay();
      renderFramePins(true);
    });
  }

  function renderAgentStatus() {
    const pill = $('agent-status-pill');
    const fullEl = $('agent-status-full');
    const shortEl = $('agent-status-short');
    if (!pill || !fullEl || !shortEl) return;
    const on = Boolean(STATE.agentConnected || STATE.agentMatching);
    pill.classList.toggle('connected', on);
    pill.classList.toggle('offline', !on);
    if (on) {
      fullEl.textContent = '对话框已连接 · 提交返修将自动回流';
      shortEl.textContent = '已连对话框';
      pill.title = STATE.agentMatching
        ? 'AI 对话框正在监听当前项目，点击「提交返修」或「确认定稿」后立即自动回流'
        : `AI 对话框在线监听中（${STATE.agentSlugs.join(', ') || '当前工作区'}），提交返修将自动回流`;
    } else {
      fullEl.textContent = '离线落盘 · 提交生成返修单';
      shortEl.textContent = '离线模式';
      pill.title = '当前未检测到 AI 对话框实时监听；提交后仍会保存 .review/latest-handoff.md，可一键复制或对 AI 说「审完了」';
    }
  }

  async function pollAgentStatus() {
    if (document.hidden) return;
    try {
      const qs = STATE.currentSlug ? `?slug=${encodeURIComponent(STATE.currentSlug)}` : '';
      const r = await fetch(`/api/agent-status${qs}`, { cache: 'no-store' });
      if (!r.ok) return;
      const data = await r.json();
      if (data && data.ok) {
        STATE.agentConnected = Boolean(data.connected);
        STATE.agentMatching = Boolean(data.matching);
        STATE.agentSlugs = Array.isArray(data.slugs) ? data.slugs : [];
        renderAgentStatus();
      }
    } catch (_) {}
  }

  function startAgentStatusPolling() {
    if (STATE.agentPollTimer) clearInterval(STATE.agentPollTimer);
    pollAgentStatus();
    STATE.agentPollTimer = setInterval(() => {
      if (!document.hidden) pollAgentStatus();
    }, AGENT_POLL_MS);
  }

  function openHelpDrawer() {
    openDetailDrawer('使用指南与快捷键', `
      <div class="info-block">
        <div class="info-label"><span>快捷键速查</span><span class="mono">暗房高效操作</span></div>
        <div class="help-kbd-grid">
          <div class="help-kbd-row"><span>播放 / 暂停</span><span class="kbd-chip">Space</span></div>
          <div class="help-kbd-row"><span>后退 / 前进 1 帧</span><span class="kbd-chip">← / →</span></div>
          <div class="help-kbd-row"><span>后退 / 前进 1 秒</span><span class="kbd-chip">Shift + ← / →</span></div>
          <div class="help-kbd-row"><span>循环安全区标尺（9:16 / 16:9 / 关）</span><span class="kbd-chip">G</span></div>
          <div class="help-kbd-row"><span>同帧双屏版本对照</span><span class="kbd-chip">C</span></div>
          <div class="help-kbd-row"><span>快捷记入当前批注</span><span class="kbd-chip">⌘↵ / Ctrl+↵</span></div>
          <div class="help-kbd-row"><span>关闭当前浮层或抽屉</span><span class="kbd-chip">Esc</span></div>
        </div>
      </div>

      <div class="info-block">
        <div class="info-label"><span>为什么要区分三级问题归属</span></div>
        <div class="help-list">
          <div class="help-item">
            <span class="help-item-head"><i class="scope-dot point"></i>单点（point）</span>
            <span class="help-item-desc">仅修改当前时间码与落钉坐标所在的这一处，锁死其余已认可镜头，避免返修顺手改坏别处。</span>
          </div>
          <div class="help-item">
            <span class="help-item-head"><i class="scope-dot film_wide"></i>全片通病（film_wide）</span>
            <span class="help-item-desc">整条片子反复出现的同类问题（如字幕偏低、BGM 压人声），要求扫描全片统一修正，禁止只改示例帧。</span>
          </div>
          <div class="help-item">
            <span class="help-item-head"><i class="scope-dot global_rule"></i>全局规则（global_rule）</span>
            <span class="help-item-desc">今后所有片子都要遵守的长期剪辑规范，改完本片后同步写回目标规范文件（如 editing-rules.md）。</span>
          </div>
        </div>
      </div>

      <div class="info-block">
        <div class="info-label"><span>三种协作联动方式</span></div>
        <div class="help-list">
          <div class="help-item">
            <span class="help-item-head">1. 对话框实时回流（绿灯状态）</span>
            <span class="help-item-desc">由 Claude Code / Codex 送审并等待时，顶栏亮起「对话框已连接」绿灯；点击「提交返修」立刻回传原对话框开始返修。</span>
          </div>
          <div class="help-item">
            <span class="help-item-head">2. 离线审片后说「审完了」</span>
            <span class="help-item-desc">等待超时或手动启动审片台时，提交仍会写入 <code>.review/latest-handoff.md</code>；回到 AI 对话框说「审完了」即可拉取。</span>
          </div>
          <div class="help-item">
            <span class="help-item-head">3. 一键复制返修包</span>
            <span class="help-item-desc">提交后点击「复制返修包」，可直接发给人工剪辑师或粘贴到任意 AI 工具中逐项落实。</span>
          </div>
        </div>
      </div>
    `, '<button class="btn btn-sm btn-primary" data-act="close-drawers">知道了</button>');
  }

  /* ── Topbar & More Menu ─────────────────────────────────────── */
  function renderTopbar() {
    const proj = currentProject();
    const ver = currentVersion(proj);
    $('tb-film-title').textContent = proj ? proj.title : '视频逐帧审片台';
    $('tb-ver-name').textContent = ver ? (ver.short_title || ver.name || '当前版本') : '暂无样片';

    const szBtn = $('safezone-btn');
    const szTag = $('safezone-tag');
    const szOn = STATE.safeZoneMode !== 'off';
    szBtn.classList.toggle('active', szOn);
    szTag.classList.toggle('hidden', !szOn);
    if (szOn) szTag.textContent = STATE.safeZoneMode;

    $('compare-btn').classList.toggle('active', STATE.compare);
  }

  function renderMorePopover() {
    const proj = currentProject();
    const ver = currentVersion(proj);
    const histCount = proj && Array.isArray(proj.review_history) ? proj.review_history.length : 0;
    const pop = $('more-pop');
    pop.innerHTML = `
      ${proj && proj.script_excerpt ? '<button class="pop-item" data-act="open-script"><span>查看脚本 / 分镜稿</span></button>' : ''}
      ${proj ? `<button class="pop-item" data-act="open-history"><span>历史审片记录${histCount ? ` (${histCount})` : ''}</span></button>` : ''}
      ${ver ? `<button class="pop-item" data-act="ensure-proxy"><span>生成 540p 轻量审片流</span>${!STATE.ffmpegAvailable ? '<span style="color:var(--ink-3);font-size:12px;">需 ffmpeg</span>' : ''}</button>` : ''}
      <div class="pop-sep"></div>
      <button class="pop-item" data-act="cycle-safezone"><span>安全区标尺：${esc(STATE.safeZoneMode === 'off' ? '关闭' : STATE.safeZoneMode)}</span><span class="mono" style="color:var(--ink-3);font-size:12px;">G</span></button>
      <button class="pop-item" data-act="toggle-compare"><span>同帧双屏对照</span><span class="mono" style="color:var(--ink-3);font-size:12px;">C</span></button>
      <button class="pop-item" data-act="toggle-theme"><span>切换${STATE.theme === 'dark' ? '浅色日间' : '深色暗房'}</span></button>
      <button class="pop-item" data-act="refresh-all"><span>重新扫描本地项目</span></button>
      <button class="pop-item" data-act="open-help"><span>使用指南与快捷键</span><span class="mono" style="color:var(--ink-3);font-size:12px;">?</span></button>
      <div class="pop-sep"></div>
      <div class="pop-note mono">Space 播停 · ←/→ 单帧 · Shift 1s · G 安全区 · C 对照 · ⌘↵ 记入</div>
    `;
  }

  /* ── Review Studio Rendering ────────────────────────────────── */
  function renderReview(reloadVideo) {
    const proj = currentProject();
    const ver = currentVersion(proj);
    const isHistory = STATE.verIdx > 0;
    const latest = proj && proj.versions && proj.versions[0];

    const notice = $('stage-notice');
    notice.classList.toggle('show', Boolean(ver && isHistory));
    if (ver && isHistory && latest) {
      $('stage-notice-text').textContent = `正在回看历史版本（最新版为 ${latest.short_title || latest.name}）`;
    }

    const approveBtn = $('approve-btn');
    approveBtn.disabled = !proj || !ver || isHistory;
    approveBtn.title = isHistory ? '历史版本不可定稿，请先切回最新版' : '确认当前版本定稿通过';

    const hasHd = Boolean(ver && ver.hd_path && ver.hd_path !== ver.path);
    const hdBtn = $('hd-btn');
    hdBtn.classList.toggle('hidden', !hasHd);
    hdBtn.classList.toggle('active', STATE.useHd && hasHd);
    hdBtn.textContent = STATE.useHd && hasHd ? '原画' : '轻量';

    const hasPrevForCompare = Boolean(proj && proj.versions && proj.versions.length > 1);
    const compareOn = STATE.compare && hasPrevForCompare;
    $('stage-center').classList.toggle('compare-on', compareOn);
    $('primary-badge').classList.toggle('hidden', !compareOn);
    if (ver) $('primary-badge').textContent = ver.short_title || ver.name || '当前版';
    $('compare-shell').classList.toggle('hidden', !compareOn);

    const video = $('main-video');
    const emptyEl = $('video-empty');
    if (reloadVideo) {
      unloadVideo(video);
      unloadVideo($('compare-video'));
      $('compare-video').removeAttribute('data-src');
      $('res-badge').classList.add('hidden');
      if (ver && ver.path) {
        const srcPath = (STATE.useHd && ver.hd_path) ? ver.hd_path : ver.path;
        emptyEl.classList.add('hidden');
        video.classList.remove('hidden');
        video.src = mediaUrl(srcPath);
        video.playbackRate = RATES[STATE.rateIdx];
        video.load();
      } else {
        video.classList.add('hidden');
        emptyEl.classList.remove('hidden');
        $('video-empty-sub').textContent = '将 .mp4 / .mov 视频放入当前项目目录后，点击右上角刷新即可审片';
      }
    }

    if (compareOn && proj) {
      const altIdx = STATE.verIdx === 0 ? 1 : 0;
      const alt = proj.versions[altIdx];
      if (alt && alt.path) {
        $('compare-badge').textContent = alt.short_title || alt.name || '上一版';
        const cmp = $('compare-video');
        const targetSrc = mediaUrl(alt.path);
        if (cmp.getAttribute('data-src') !== targetSrc) {
          cmp.setAttribute('data-src', targetSrc);
          cmp.src = targetSrc;
          cmp.playbackRate = RATES[STATE.rateIdx];
          cmp.load();
        }
      }
    }

    renderSafeOverlay();
    renderTimelineDots();
    renderFramePins(true);
    renderSidePane();
    renderTopbar();
  }

  function renderTimelineDots() {
    const proj = currentProject();
    const cmts = currentComments(proj);
    const video = $('main-video');
    const dur = (video.duration && isFinite(video.duration)) ? video.duration : 60;
    const sorted = [...cmts].sort((a, b) => (Number(a.timestamp_sec) || 0) - (Number(b.timestamp_sec) || 0));
    const clusters = [];
    for (const c of sorted) {
      const pct = Math.max(2, Math.min(98, ((Number(c.timestamp_sec) || 0) / dur) * 100));
      const last = clusters[clusters.length - 1];
      if (last && Math.abs(pct - last.pct) <= 1.8) last.items.push(c);
      else clusters.push({ pct, items: [c] });
    }
    const lane = $('timeline-dots');
    lane.innerHTML = clusters.map((cl, i) => {
      const c0 = cl.items[0];
      return `<button class="t-dot scope-${esc(c0.scope || 'point')} ${cl.items.length > 1 ? 'multi' : ''}"
        style="left:${cl.pct.toFixed(2)}%;"
        data-act="click-cluster" data-idx="${i}"
        title="${fmtMMSS(c0.timestamp_sec)} ${cl.items.length > 1 ? `(${cl.items.length} 条批注)` : esc(String(c0.content || '').slice(0, 26))}"></button>`;
    }).join('');
    lane._clusters = clusters;
  }

  function renderFramePins(force) {
    const proj = currentProject();
    const shell = $('primary-shell');
    const video = $('main-video');
    const t = video.currentTime || 0;
    const cmts = currentComments(proj);
    const near = cmts.filter(c => c.pin && Math.abs((Number(c.timestamp_sec) || 0) - t) <= 1.5);
    const box = getVideoContentBox(shell, video);
    const sig = near.map(c => c.id).join(',') + '|' +
      (STATE.draftPin ? `${STATE.draftPin.x_norm},${STATE.draftPin.y_norm}` : '') +
      `|${Math.round(box.width)}x${Math.round(box.height)}`;
    if (!force && sig === STATE.lastPinSig) return;
    STATE.lastPinSig = sig;

    const toShellPos = (pin) => {
      const norm = pinNormCoords(pin);
      if (!norm) return null;
      const leftPx = box.offsetLeft + norm.xNorm * box.width;
      const topPx = box.offsetTop + norm.yNorm * box.height;
      return { leftPx, topPx };
    };

    let html = near.map((c, idx) => {
      const pos = toShellPos(c.pin);
      if (!pos) return '';
      return `<button class="frame-pin scope-${esc(c.scope || 'point')}" style="left:${pos.leftPx.toFixed(1)}px;top:${pos.topPx.toFixed(1)}px;" data-act="jump-cmt" data-id="${esc(c.id)}" title="${esc(c.content)}">${idx + 1}</button>`;
    }).join('');

    if (STATE.draftPin) {
      const dPos = toShellPos(STATE.draftPin);
      if (dPos) {
        html += `<span class="frame-pin draft" style="left:${dPos.leftPx.toFixed(1)}px;top:${dPos.topPx.toFixed(1)}px;">+</span>`;
      }
    }
    $('pin-layer').innerHTML = html;
  }

  function updateTimeUI() {
    const video = $('main-video');
    const t = video.currentTime || 0;
    const dur = (video.duration && isFinite(video.duration)) ? video.duration : 0;
    const pct = dur > 0 ? Math.max(0, Math.min(100, (t / dur) * 100)) : 0;
    $('timeline-fill').style.width = `${pct}%`;
    $('timeline-knob').style.left = `${pct}%`;
    $('time-text').innerHTML = `${fmtMMSS(t)} <span class="dim">/ ${fmtMMSS(dur)}</span>`;
    if (STATE.draftPin) {
      $('composer-pin-text').textContent = `已定格在 ${fmtPrecise(t)} · (${STATE.draftPin.x}, ${STATE.draftPin.y})`;
    }
    renderFramePins(false);
    if (STATE.compare) {
      const cmp = $('compare-video');
      if (cmp.readyState >= 1 && Math.abs((cmp.currentTime || 0) - t) > 0.14) {
        cmp.currentTime = Math.min(t, cmp.duration || t);
      }
    }
  }

  function renderSidePane() {
    const proj = currentProject();
    const cmts = currentComments(proj);

    document.querySelectorAll('.side-tab').forEach(b => {
      const act = b.dataset.tab === STATE.sideTab;
      b.classList.toggle('active', act);
      b.setAttribute('aria-selected', String(act));
    });

    const ft = $('filter-toggle');
    ft.classList.toggle('hidden', STATE.sideTab !== 'comments');
    ft.classList.toggle('active', STATE.filterOpen || STATE.scopeFilter !== 'all');
    ft.setAttribute('aria-expanded', String(STATE.filterOpen));

    const strip = $('filter-strip');
    strip.classList.toggle('open', STATE.sideTab === 'comments' && STATE.filterOpen);
    if (STATE.sideTab === 'comments' && STATE.filterOpen) {
      strip.innerHTML = [
        ['all', '全部'], ['point', '单点'], ['film_wide', '全片通病'], ['global_rule', '全局规则'],
      ].map(([k, l]) => `<button class="filter-opt ${STATE.scopeFilter === k ? 'active' : ''}" data-act="set-scope-filter" data-scope="${k}">${k !== 'all' ? `<i class="scope-dot ${k}"></i>` : ''}${l}</button>`).join('');
    }

    const submitBtn = $('submit-btn');
    submitBtn.disabled = STATE.submitting || !proj || cmts.length === 0;
    submitBtn.textContent = STATE.submitting ? '提交中...' : (cmts.length > 0 ? `提交 ${cmts.length} 条返修` : '暂无待提交修改');

    const feed = $('feed-scroll');
    if (!proj) {
      feed.innerHTML = '<div class="feed-empty">当前目录下未发现视频项目，请确认 `--dir` 路径包含视频文件。</div>';
      return;
    }

    if (STATE.sideTab === 'comments') {
      const items = cmts.filter(c => STATE.scopeFilter === 'all' || (c.scope || 'point') === STATE.scopeFilter);
      if (!items.length) {
        feed.innerHTML = '<div class="feed-empty">播放时点击画面任意位置，即可定格落钉并写下修改意见。</div>';
        return;
      }
      feed.innerHTML = items.map(c => {
        const sc = c.scope || 'point';
        if (STATE.editingId === c.id) {
          return `
            <div class="feed-item">
              <div class="feed-meta"><span class="mono">${fmtMMSS(c.timestamp_sec)}</span></div>
              <textarea id="edit-ta-${esc(c.id)}" class="edit-area">${esc(c.content)}</textarea>
              <div class="edit-bar">
                <div class="scope-inline">
                  ${['point', 'film_wide', 'global_rule'].map(sk => `
                    <button class="scope-choice ${sc === sk ? 'active' : ''}" data-act="edit-scope" data-id="${esc(c.id)}" data-scope="${sk}"><i class="scope-dot ${sk}"></i>${SCOPE_NAME[sk]}</button>
                  `).join('')}
                </div>
                <div style="display:flex;gap:6px;">
                  <button class="btn btn-ghost btn-sm" data-act="cancel-edit">取消</button>
                  <button class="btn btn-primary btn-sm" data-act="save-edit" data-id="${esc(c.id)}">保存</button>
                </div>
              </div>
            </div>`;
        }
        const pinTag = c.pin ? `<span class="mono" style="color:var(--ink-3);">(${c.pin.x},${c.pin.y})</span>` : '';
        return `
          <article class="feed-item ${STATE.selectedCmtId === c.id ? 'selected' : ''}" id="cmt-${esc(c.id)}">
            <div class="feed-meta">
              <div class="feed-meta-left">
                <button class="time-link mono" data-act="jump-cmt" data-id="${esc(c.id)}">${fmtMMSS(c.timestamp_sec)}</button>
                <span class="scope-label"><i class="scope-dot ${esc(sc)}"></i>${SCOPE_NAME[sc] || '单点'}</span>
                ${c.category ? `<span>${esc(c.category)}</span>` : ''}
                ${pinTag}
              </div>
              <div class="feed-hover-actions">
                <button class="quiet-action" data-act="start-edit" data-id="${esc(c.id)}">编辑</button>
                <button class="quiet-action danger" data-act="del-cmt" data-id="${esc(c.id)}">删除</button>
              </div>
            </div>
            <div class="feed-text">${esc(c.content)}</div>
          </article>`;
      }).join('');
    } else if (STATE.sideTab === 'shots') {
      const shots = proj.shots || [];
      if (!shots.length) {
        feed.innerHTML = '<div class="feed-empty">同目录未检测到含时间码的脚本/分镜表（支持 `script.md`、`shots.md` 或 `正文.md`）。</div>';
        return;
      }
      feed.innerHTML = shots.map((s, i) => {
        const rawSpoken = String(s.spoken || '');
        const cleanSpoken = rawSpoken.replace(/`[^`]+`/g, '').replace(/\s{2,}/g, ' ').trim() || rawSpoken;
        const hasTechDetail = Boolean(s.visual || rawSpoken.includes('`'));
        return `
          <div class="feed-item">
            <div class="feed-meta">
              <button class="time-link mono" data-act="seek-sec" data-sec="${Number(s.sec) || 0}">${fmtMMSS(s.sec)}</button>
              <span>${esc(s.id || '')}</span>
            </div>
            <div class="feed-text">${esc(cleanSpoken || s.visual || '')}</div>
            ${hasTechDetail ? `
              <div>
                <button class="quiet-action" data-act="toggle-shot-spec" data-idx="${i}">查看画面与参数 ▾</button>
                <div id="shot-spec-${i}" class="shot-spec-box mono hidden">${esc(`画面说明：${s.visual || '无'}`)}</div>
              </div>` : ''}
          </div>`;
      }).join('');
    } else {
      const prev = prevCommentVersion(proj);
      if (!prev) {
        feed.innerHTML = '<div class="feed-empty">暂无上一版本的历史批注可供逐条核销。导出新版视频放入目录后刷新即可对照核销。</div>';
        return;
      }
      feed.innerHTML = prev.items.map(c => {
        const vKey = `${proj.slug}:${prev.ver.id}:${c.id}`;
        const st = STATE.verifyMap[vKey] || 'pending';
        return `
          <div class="feed-item ${st === 'resolved' ? 'muted-item' : ''}">
            <div class="feed-meta">
              <button class="time-link mono" data-act="seek-sec" data-sec="${Number(c.timestamp_sec) || 0}">${fmtMMSS(c.timestamp_sec)}</button>
              <span>${st === 'resolved' ? '已核销' : st === 'rejected' ? '已退回本轮' : `来自 ${esc(prev.ver.short_title || prev.ver.name)}`}</span>
            </div>
            <div class="feed-text">${esc(c.content)}</div>
            <div class="verify-actions">
              <button class="verify-pill ${st === 'resolved' ? 'done' : ''}" data-act="verify-item" data-vkey="${esc(vKey)}" data-state="resolved">已解决</button>
              <button class="verify-pill ${st === 'rejected' ? 'done' : ''}" data-act="reopen-item" data-vkey="${esc(vKey)}" data-sec="${Number(c.timestamp_sec) || 0}" data-scope="${esc(c.scope || 'point')}" data-text="${esc(c.content)}">退回重改</button>
            </div>
          </div>`;
      }).join('');
    }
  }

  /* ── Comments & Submission Persistence ──────────────────────── */
  async function persistComments(proj, items) {
    const ver = currentVersion(proj) || { id: 'draft', label: '当前草稿' };
    const res = await postJson('/api/comments/save', {
      slug: proj.slug,
      version_id: ver.id,
      version_label: ver.label,
      items,
    });
    if (!res.ok) throw new Error(res.error || '批注保存失败');
    return res;
  }

  async function addComment(override) {
    const proj = currentProject();
    if (!proj) return false;
    const ta = $('composer-input');
    const txt = override ? override.text : (ta.value || '').trim();
    if (!txt) {
      ta.focus();
      showToast('请先输入具体修改意见');
      return false;
    }
    const sec = override ? Number(override.sec) || 0 : ($('main-video').currentTime || 0);
    const scope = override ? (override.scope || 'point') : STATE.composerScope;
    const sh = nearestShot(proj, sec);
    const fps = Number(proj.fps) || 30;
    const gTarget = ($('global-target-input').value || '').trim() || 'editing-rules.md';
    const item = {
      id: 'CMT-' + Date.now().toString(36).toUpperCase(),
      timestamp_sec: Number(sec.toFixed(2)),
      frame_no: Math.round(sec * fps),
      pin: (!override && STATE.draftPin) ? { ...STATE.draftPin } : null,
      shot_id: scope === 'film_wide' ? '全片' : (sh.id || '整镜'),
      technique_id: sh.tech || '',
      scope,
      global_target: scope === 'global_rule' ? gTarget : '',
      category: STATE.composerCategory || '花字字幕',
      content: txt,
      status: 'open',
    };
    const nextItems = [...currentComments(proj), item].sort((a, b) => (Number(a.timestamp_sec) || 0) - (Number(b.timestamp_sec) || 0));
    try {
      const res = await persistComments(proj, nextItems);
      setCurrentComments(proj, Array.isArray(res.items) ? res.items : nextItems);
      if (!override) {
        ta.value = '';
        STATE.draftPin = null;
        $('composer-pin-row').classList.remove('show');
      }
      STATE.selectedCmtId = item.id;
      STATE.sideTab = 'comments';
      renderTimelineDots();
      renderFramePins(true);
      renderSidePane();
      showToast('已记入并保存');
      return true;
    } catch (err) {
      showToast('保存失败（输入已保留）：' + err.message);
      return false;
    }
  }

  function openApproveDrawer() {
    const proj = currentProject();
    const ver = currentVersion(proj);
    if (!proj || !ver || STATE.verIdx > 0) return;
    openDetailDrawer('确认定稿通过', `
      <div class="info-block">
        <div class="info-label">当前定稿版本</div>
        <div class="info-val">${esc(proj.title)} · ${esc(ver.label || ver.short_title)}</div>
      </div>
      <div class="info-block">
        <div class="info-label">说明</div>
        <div class="info-val">确认定稿后，系统会写入 <code>.review/latest-handoff.md</code> 与审片历史记录，并将该项目状态标记为「已定稿」，不触碰任何原始视频文件。</div>
      </div>
    `, `
      <button class="btn btn-sm btn-ghost" data-act="close-drawers">取消</button>
      <button class="btn btn-sm btn-primary" data-act="confirm-approve">确认定稿</button>
    `);
  }

  async function submitReview(decision) {
    const proj = currentProject();
    if (!proj || STATE.submitting) return false;
    if (decision === '需修改' && ($('composer-input').value || '').trim()) {
      const ok = await addComment();
      if (!ok) return false;
    }
    const cmts = currentComments(proj);
    if (decision === '需修改' && !cmts.length) {
      showToast('请先添加至少 1 条修改意见');
      $('composer-input').focus();
      return false;
    }
    STATE.submitting = true;
    renderSidePane();
    const ver = currentVersion(proj) || { id: 'draft', label: '当前版本' };
    try {
      const res = await postJson('/api/review/submit', {
        slug: proj.slug,
        version_id: ver.id,
        version_label: ver.label,
        decision,
        items: cmts,
      });
      if (!res.ok) throw new Error(res.error || '提交失败');
      if (!Array.isArray(proj.review_history)) proj.review_history = [];
      proj.review_history.unshift({
        version_id: ver.id,
        version_label: ver.label,
        decision,
        submitted_at: res.submitted_at || '',
        item_count: cmts.length,
        handoff_prompt: res.handoff_prompt || '',
      });
      if (decision === '定稿通过') {
        proj.status = 'approved';
        proj.stage_badge = '已定稿';
        proj.tab_group = 'approved';
      } else {
        proj.status = 'needs_revision';
        proj.stage_badge = `待返修 · ${cmts.length} 条`;
        proj.tab_group = 'pending';
      }

      const hook = res.hook || {};
      const hookNote = hook.configured
        ? (hook.ran && hook.returncode === 0
          ? '已执行自定义回调命令（on_submit_cmd）。'
          : `自定义回调执行异常：${esc(hook.error || hook.stderr || `exit ${hook.returncode}`)}`)
        : '';
      const cliHint = `python3 -m video_review handoff ${proj.slug}`;
      const isLiveAgent = Boolean(STATE.agentConnected || STATE.agentMatching);
      const statusHead = isLiveAgent ? '已实时回流至 AI 对话框' : '本地返修单已落盘';
      const statusDesc = isLiveAgent
        ? (decision === '定稿通过'
          ? `已直接回流至你的 AI 对话框并标记本版定稿，同时写入 <code>.review/latest-handoff.md</code>。${hookNote ? `<br>${hookNote}` : ''}`
          : `已直接回流至你的 AI 对话框，等待新版导出后刷新核销；同步写入 <code>.review/latest-handoff.md</code>。${hookNote ? `<br>${hookNote}` : ''}`)
        : `已写入 <code>.review/latest-handoff.md</code>。AI Agent 或剪辑协作方可通过 <code>${esc(cliHint)}</code> 读取，或直接复制下方返修包。${hookNote ? `<br>${hookNote}` : ''}`;

      openDetailDrawer(`已保存结论 · ${decision}`, `
        <div class="info-block">
          <div class="info-label"><span>${statusHead}</span><span class="mono">${esc(res.submitted_at || '')}</span></div>
          <div class="info-val">${statusDesc}</div>
        </div>
        <pre id="handoff-pre" class="code-pre">${esc(res.handoff_prompt || '')}</pre>
      `, `
        <button class="btn btn-sm" data-act="copy-handoff">复制返修包</button>
        <button class="btn btn-sm btn-primary" data-act="close-drawers">完成</button>
      `);
      const toastMsg = isLiveAgent
        ? (decision === '定稿通过' ? '已定稿并回流至你的 AI 对话框' : '已直接回流至你的 AI 对话框，等待新版导出后刷新核销')
        : (decision === '定稿通过' ? '已标记当前版本定稿通过' : '已生成并保存结构化返修单');
      showToast(toastMsg);
      return true;
    } catch (err) {
      showToast('提交失败：' + err.message);
      return false;
    } finally {
      STATE.submitting = false;
      renderSidePane();
    }
  }

  /* ── Playback Controls ──────────────────────────────────────── */
  function syncPlaySvg() {
    $('play-svg').innerHTML = $('main-video').paused
      ? '<polygon points="6,4 20,12 6,20"/>'
      : '<rect x="6" y="4" width="4" height="16"/><rect x="14" y="4" width="4" height="16"/>';
  }
  function togglePlay() {
    const v = $('main-video');
    if (!v.src) return;
    if (v.paused) {
      v.play().catch(() => {});
      if (STATE.compare) $('compare-video').play().catch(() => {});
    } else {
      v.pause();
      $('compare-video').pause();
    }
    syncPlaySvg();
  }
  function stepFrame(delta) {
    const v = $('main-video');
    if (!v.src) return;
    const fps = Number((currentProject() || {}).fps) || 30;
    v.pause(); $('compare-video').pause(); syncPlaySvg();
    v.currentTime = Math.max(0, (v.currentTime || 0) + delta / fps);
    updateTimeUI();
  }

  async function refreshAll() {
    try {
      const res = await (await fetch('/api/projects')).json();
      if (res && res.ok) {
        STATE.projects = res.projects || [];
        STATE.ffmpegAvailable = Boolean(res.ffmpeg_available);
        if (!STATE.projects.some(p => p.slug === STATE.currentSlug)) {
          STATE.currentSlug = STATE.projects[0] ? STATE.projects[0].slug : '';
          STATE.verIdx = 0;
        }
        renderReview(true);
        showToast('已同步最新项目与视频版本');
      }
    } catch (err) {
      showToast('刷新失败：' + err.message);
    }
  }

  /* ── Unified Event Delegation ───────────────────────────────── */
  document.addEventListener('click', async (e) => {
    const target = e.target;
    if (!target.closest('.popover') && !target.closest('#ver-trigger-btn') && !target.closest('#more-btn') && !target.closest('.t-dot') && !target.closest('[data-act="open-select"]')) {
      closePopovers();
    }
    const el = target.closest('[data-act]');
    if (!el) return;
    const act = el.dataset.act;

    if (act === 'open-select') { openSelectPopover(el.dataset.select, el); return; }
    if (act === 'pick-select') {
      const cfg = getSelectConfig(el.dataset.select);
      closePopovers();
      if (cfg && cfg.onPick) cfg.onPick(el.dataset.val);
      return;
    }

    if (act === 'close-drawers') { closeDrawers(); return; }
    if (act === 'open-films') { openFilmDrawer(); return; }
    if (act === 'open-help') { openHelpDrawer(); return; }
    if (act === 'dismiss-onboard') { dismissOnboarding(); return; }

    if (act === 'toggle-ver-pop') {
      const pop = $('ver-pop');
      const willOpen = !pop.classList.contains('open');
      closePopovers();
      if (willOpen) {
        const proj = currentProject();
        const rect = el.getBoundingClientRect();
        pop.style.top = `${rect.bottom + 6}px`;
        pop.style.left = `${Math.min(rect.left, window.innerWidth - 260)}px`;
        pop.style.right = 'auto';
        const vers = (proj && proj.versions) || [];
        pop.innerHTML = vers.length ? vers.map((v, i) => {
          const n = proj.comments_by_version && Array.isArray(proj.comments_by_version[v.id]) ? proj.comments_by_version[v.id].length : 0;
          return `<button class="pop-item ${i === STATE.verIdx ? 'active' : ''}" data-act="pick-ver" data-idx="${i}"><span>${esc(v.short_title || v.name || v.label)}</span>${n ? `<span class="mono" style="font-size:12px;color:var(--ink-3);">${n} 条</span>` : ''}</button>`;
        }).join('') : '<div class="pop-note">暂无可用版本</div>';
        pop.classList.add('open');
        el.setAttribute('aria-expanded', 'true');
      }
      return;
    }

    if (act === 'toggle-more-pop') {
      const pop = $('more-pop');
      const willOpen = !pop.classList.contains('open');
      closePopovers();
      if (willOpen) {
        renderMorePopover();
        pop.style.top = '52px';
        pop.style.right = '14px';
        pop.style.left = 'auto';
        pop.classList.add('open');
        el.setAttribute('aria-expanded', 'true');
      }
      return;
    }

    if (act === 'set-film-filter') { STATE.filmStage = el.dataset.stage || ''; renderFilmDrawer(); return; }
    if (act === 'pick-film') {
      STATE.currentSlug = el.dataset.slug;
      STATE.verIdx = 0; STATE.useHd = false; STATE.draftPin = null; STATE.editingId = ''; STATE.selectedCmtId = '';
      $('composer-pin-row').classList.remove('show');
      try {
        if (window.location.pathname === '/' && STATE.currentSlug) {
          window.history.replaceState(null, '', `/?project=${encodeURIComponent(STATE.currentSlug)}`);
        }
      } catch (_) {}
      closeDrawers();
      renderReview(true);
      pollAgentStatus();
      return;
    }
    if (act === 'pick-ver') {
      STATE.verIdx = Number(el.dataset.idx) || 0;
      STATE.useHd = false; STATE.draftPin = null; STATE.editingId = ''; STATE.selectedCmtId = '';
      $('composer-pin-row').classList.remove('show');
      closePopovers();
      renderReview(true);
      return;
    }
    if (act === 'back-latest') { STATE.verIdx = 0; STATE.useHd = false; STATE.draftPin = null; renderReview(true); return; }
    if (act === 'toggle-hd') { STATE.useHd = !STATE.useHd; renderReview(true); return; }
    if (act === 'cycle-safezone') { closePopovers(); cycleSafeZone(); return; }
    if (act === 'toggle-compare') {
      const proj = currentProject();
      if (!proj || !proj.versions || proj.versions.length < 2) { showToast('当前项目只有一个版本，无法双屏对照'); return; }
      STATE.compare = !STATE.compare; closePopovers(); renderReview(false); return;
    }
    if (act === 'toggle-theme') { applyTheme(STATE.theme === 'dark' ? 'light' : 'dark'); closePopovers(); return; }
    if (act === 'toggle-play') { togglePlay(); return; }
    if (act === 'step-frame') { stepFrame(Number(el.dataset.delta) || 1); return; }
    if (act === 'cycle-rate') {
      STATE.rateIdx = (STATE.rateIdx + 1) % RATES.length;
      const r = RATES[STATE.rateIdx];
      $('main-video').playbackRate = r; $('compare-video').playbackRate = r;
      $('rate-btn').textContent = `${r.toFixed(r % 1 === 0 ? 1 : 2)}x`;
      return;
    }

    if (act === 'set-side-tab') { STATE.sideTab = el.dataset.tab; renderSidePane(); return; }
    if (act === 'toggle-filter') { STATE.filterOpen = !STATE.filterOpen; renderSidePane(); return; }
    if (act === 'set-scope-filter') { STATE.scopeFilter = el.dataset.scope; renderSidePane(); return; }
    if (act === 'set-scope') {
      STATE.composerScope = el.dataset.scope;
      document.querySelectorAll('.composer-tools .scope-choice').forEach(b => {
        const on = b.dataset.scope === STATE.composerScope;
        b.classList.toggle('active', on); b.setAttribute('aria-checked', String(on));
      });
      const grow = $('global-target-row');
      grow.classList.toggle('hidden', STATE.composerScope !== 'global_rule');
      if (STATE.composerScope === 'global_rule' && !$('global-target-input').value.trim()) {
        $('global-target-input').value = 'editing-rules.md';
      }
      return;
    }
    if (act === 'clear-pin') { STATE.draftPin = null; $('composer-pin-row').classList.remove('show'); renderFramePins(true); return; }
    if (act === 'add-comment') { await addComment(); return; }
    if (act === 'submit-review') { await submitReview('需修改'); return; }
    if (act === 'approve-version') { openApproveDrawer(); return; }
    if (act === 'confirm-approve') { closeDrawers(); await submitReview('定稿通过'); return; }

    if (act === 'jump-cmt') {
      const c = currentComments(currentProject()).find(x => x.id === el.dataset.id);
      if (!c) return;
      STATE.selectedCmtId = c.id;
      const v = $('main-video'); v.currentTime = Number(c.timestamp_sec) || 0; v.pause(); syncPlaySvg(); updateTimeUI();
      closePopovers();
      renderSidePane();
      return;
    }
    if (act === 'seek-sec') {
      const v = $('main-video'); v.currentTime = Number(el.dataset.sec) || 0; v.pause(); syncPlaySvg(); updateTimeUI();
      closePopovers(); return;
    }
    if (act === 'click-cluster') {
      const cl = $('timeline-dots')._clusters && $('timeline-dots')._clusters[Number(el.dataset.idx)];
      if (!cl) return;
      if (cl.items.length === 1) {
        const c = cl.items[0];
        STATE.selectedCmtId = c.id;
        const v = $('main-video'); v.currentTime = Number(c.timestamp_sec) || 0; v.pause(); syncPlaySvg(); updateTimeUI();
        renderSidePane();
      } else {
        const pop = $('cluster-pop');
        pop.style.left = `${Math.max(24, Math.min(76, cl.pct))}%`;
        pop.innerHTML = cl.items.map(c =>
          `<button class="cluster-btn" data-act="jump-cmt" data-id="${esc(c.id)}"><i class="scope-dot ${esc(c.scope || 'point')}"></i><span>${esc(c.content)}</span></button>`
        ).join('');
        pop.classList.add('open');
      }
      return;
    }

    if (act === 'start-edit') { STATE.editingId = el.dataset.id; renderSidePane(); return; }
    if (act === 'cancel-edit') { STATE.editingId = ''; renderSidePane(); return; }
    if (act === 'edit-scope') {
      const proj = currentProject();
      const hit = currentComments(proj).find(x => x.id === el.dataset.id);
      if (hit) { hit.scope = el.dataset.scope; renderSidePane(); renderTimelineDots(); }
      return;
    }
    if (act === 'save-edit') {
      const proj = currentProject();
      const items = [...currentComments(proj)];
      const hit = items.find(x => x.id === el.dataset.id);
      const ta = $(`edit-ta-${el.dataset.id}`);
      if (hit && ta && ta.value.trim()) {
        hit.content = ta.value.trim();
        try {
          const res = await persistComments(proj, items);
          setCurrentComments(proj, Array.isArray(res.items) ? res.items : items);
          STATE.editingId = '';
          renderTimelineDots();
          renderSidePane();
          showToast('批注修改已保存');
        } catch (err) { showToast('保存失败：' + err.message); }
      }
      return;
    }
    if (act === 'del-cmt') {
      const proj = currentProject();
      const prevItems = [...currentComments(proj)];
      const nextItems = prevItems.filter(x => x.id !== el.dataset.id);
      try {
        const res = await persistComments(proj, nextItems);
        setCurrentComments(proj, Array.isArray(res.items) ? res.items : nextItems);
        if (STATE.selectedCmtId === el.dataset.id) STATE.selectedCmtId = '';
        renderTimelineDots(); renderFramePins(true); renderSidePane();
        showToast('已删除批注', async () => {
          try {
            const rr = await persistComments(proj, prevItems);
            setCurrentComments(proj, Array.isArray(rr.items) ? rr.items : prevItems);
            renderTimelineDots(); renderFramePins(true); renderSidePane();
          } catch (_) {}
        });
      } catch (err) { showToast('删除失败：' + err.message); }
      return;
    }

    if (act === 'toggle-shot-spec') {
      const box = $(`shot-spec-${el.dataset.idx}`);
      if (box) box.classList.toggle('hidden');
      return;
    }
    if (act === 'verify-item') {
      STATE.verifyMap[el.dataset.vkey] = el.dataset.state;
      saveJsonStorage(VERIFY_KEY, STATE.verifyMap);
      renderSidePane();
      return;
    }
    if (act === 'reopen-item') {
      STATE.verifyMap[el.dataset.vkey] = 'rejected';
      saveJsonStorage(VERIFY_KEY, STATE.verifyMap);
      await addComment({ sec: el.dataset.sec, scope: el.dataset.scope, text: `【上轮未到位】${el.dataset.text}` });
      return;
    }

    /* More menu drawers & actions */
    if (act === 'open-script') {
      const proj = currentProject(); if (!proj) return;
      openDetailDrawer('脚本 / 分镜稿', `<pre class="code-pre">${esc(proj.script_excerpt || '暂无脚本内容')}</pre>`,
        '<button class="btn btn-sm btn-ghost" data-act="close-drawers">关闭</button>');
      return;
    }
    if (act === 'open-history') {
      const proj = currentProject(); if (!proj) return;
      const list = proj.review_history || [];
      openDetailDrawer(`历史审片记录 (${list.length})`, list.length ? list.map((h, idx) => `
        <div class="info-block">
          <div class="info-label">
            <span>${esc(h.decision)} · ${esc(h.version_label)}</span>
            <span class="mono">${esc(h.submitted_at)}</span>
          </div>
          <pre id="hist-pre-${idx}" class="code-pre">${esc(h.handoff_prompt || '')}</pre>
          <div style="display:flex;justify-content:flex-end;">
            <button class="quiet-action" data-act="copy-hist" data-idx="${idx}">复制本轮返修包</button>
          </div>
        </div>`).join('') : '<div class="feed-empty">暂无已提交的历史轮次</div>');
      return;
    }
    if (act === 'copy-hist') {
      const pre = $(`hist-pre-${el.dataset.idx}`);
      if (pre && navigator.clipboard) navigator.clipboard.writeText(pre.textContent).catch(() => {});
      showToast('已复制该轮返修包');
      return;
    }
    if (act === 'ensure-proxy') {
      const proj = currentProject(); const ver = currentVersion(proj);
      if (!proj || !ver) return;
      closePopovers();
      showToast('正在生成 540p 轻量审片代理...');
      try {
        const res = await postJson('/api/ensure-proxy', { slug: proj.slug, version_id: ver.id });
        if (!res.ok) throw new Error(res.error || '转码失败');
        await refreshAll();
        showToast(`轻量代理已就绪（${res.size_label}）`);
      } catch (err) { showToast('生成代理失败：' + err.message); }
      return;
    }
    if (act === 'refresh-all') { closePopovers(); await refreshAll(); return; }
    if (act === 'copy-handoff') {
      const pre = $('handoff-pre');
      if (pre && navigator.clipboard) navigator.clipboard.writeText(pre.textContent).catch(() => {});
      showToast('已复制结构化返修包');
      return;
    }
  });

  document.addEventListener('input', (e) => {
    if (e.target.id === 'film-search') {
      STATE.filmQuery = e.target.value;
      renderFilmDrawer();
    }
  });

  /* ── Canvas Click Pin (Adaptive Resolution) & Timeline Scrub ── */
  $('primary-shell').addEventListener('click', (e) => {
    if (e.target.closest('.frame-pin') || !$('main-video').src) return;
    const v = $('main-video');
    v.pause(); $('compare-video').pause(); syncPlaySvg();
    const box = getVideoContentBox(e.currentTarget, v);
    if (e.clientX < box.left || e.clientX > box.left + box.width || e.clientY < box.top || e.clientY > box.top + box.height) return;
    const xNorm = Math.max(0, Math.min(1, (e.clientX - box.left) / box.width));
    const yNorm = Math.max(0, Math.min(1, (e.clientY - box.top) / box.height));
    const vw = box.vw || 1080;
    const vh = box.vh || 1920;
    STATE.draftPin = {
      x_norm: Number(xNorm.toFixed(4)),
      y_norm: Number(yNorm.toFixed(4)),
      x: Math.round(xNorm * vw),
      y: Math.round(yNorm * vh),
      canvas: [vw, vh],
    };
    $('composer-pin-text').textContent = `已定格在 ${fmtPrecise(v.currentTime)} · (${STATE.draftPin.x}, ${STATE.draftPin.y})`;
    $('composer-pin-row').classList.add('show');
    renderFramePins(true);
    $('composer-input').focus();
  });

  const tl = $('timeline-wrap');
  tl.addEventListener('mousemove', (e) => {
    const r = tl.getBoundingClientRect();
    const ratio = Math.max(0, Math.min(1, (e.clientX - r.left) / r.width));
    const dur = ($('main-video').duration && isFinite($('main-video').duration)) ? $('main-video').duration : 0;
    $('timeline-tip').style.left = `${ratio * 100}%`;
    $('timeline-tip').textContent = fmtMMSS(ratio * dur);
  });
  tl.addEventListener('click', (e) => {
    if (e.target.closest('.t-dot') || e.target.closest('.cluster-pop')) return;
    const v = $('main-video');
    if (!v.src || !v.duration || !isFinite(v.duration)) return;
    const r = tl.getBoundingClientRect();
    const ratio = Math.max(0, Math.min(1, (e.clientX - r.left) / r.width));
    v.currentTime = ratio * v.duration;
    updateTimeUI();
  });

  const mainVideo = $('main-video');
  const compareVideo = $('compare-video');

  mainVideo.addEventListener('timeupdate', updateTimeUI);
  mainVideo.addEventListener('loadedmetadata', () => {
    syncShellAspect($('primary-shell'), mainVideo);
    const rb = $('res-badge');
    if (rb && mainVideo.videoWidth && mainVideo.videoHeight) {
      rb.textContent = `${mainVideo.videoWidth}×${mainVideo.videoHeight}`;
      rb.classList.remove('hidden');
    }
    requestAnimationFrame(() => {
      renderSafeOverlay();
      renderTimelineDots();
      renderFramePins(true);
      updateTimeUI();
    });
  });
  mainVideo.addEventListener('play', syncPlaySvg);
  mainVideo.addEventListener('pause', syncPlaySvg);

  compareVideo.addEventListener('loadedmetadata', () => {
    syncShellAspect($('compare-shell'), compareVideo);
  });

  window.addEventListener('resize', () => {
    renderSafeOverlay();
    renderFramePins(true);
  });

  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape') { closePopovers(); closeDrawers(); return; }
    if ((e.metaKey || e.ctrlKey) && e.key === 'Enter' && document.activeElement === $('composer-input')) {
      e.preventDefault(); addComment(); return;
    }
    if (/INPUT|TEXTAREA|SELECT/.test((document.activeElement && document.activeElement.tagName) || '')) return;
    if (e.code === 'Space') { e.preventDefault(); togglePlay(); }
    else if (e.key === 'ArrowLeft') { e.preventDefault(); stepFrame(e.shiftKey ? -30 : -1); }
    else if (e.key === 'ArrowRight') { e.preventDefault(); stepFrame(e.shiftKey ? 30 : 1); }
    else if (e.key === 'g' || e.key === 'G') { cycleSafeZone(); }
    else if (e.key === '?') { openHelpDrawer(); }
    else if (e.key === 'c' || e.key === 'C') {
      const p = currentProject();
      if (p && p.versions && p.versions.length > 1) { STATE.compare = !STATE.compare; renderReview(false); }
    }
  });

  document.addEventListener('visibilitychange', () => {
    if (!document.hidden) pollAgentStatus();
  });

  window.VideoReview = { refreshAll, pollAgentStatus };

  applyTheme(STATE.theme);
  renderOnboardingBar();
  renderAgentStatus();
  renderReview(true);
  startAgentStatusPolling();
})();
