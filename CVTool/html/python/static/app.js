/* ============================================================
   多媒体工具箱 · 照片人物归类 前端逻辑
   ============================================================ */
const PAGE_SIZE = 20;

const $ = (s, root) => (root || document).querySelector(s);
// 必须支持限定根节点：卡片内查询若退化成全文档查询，
// 点击一个候选会清除所有卡片的选中态。
const $$ = (s, root) => Array.from((root || document).querySelectorAll(s));

let state = {
  pendingOffset: 0,
  pendingItems: [],
  polling: null,
  currentBrowsePath: '',
  connected: false,
  roots: [],
  needsReindex: false,
  // Shift 范围多选的锚点：{ dirId, rank }。
  // 合并只能在同一目录内做，因此跨目录时不沿用该锚点。
  candAnchor: null,
};

/* ---------------- 通用 ---------------- */
/* 统一请求封装。使用 XMLHttpRequest：file:// 下 fetch 可能静默挂起，
   而 XHR 的 onload/onerror 保证有回调。 */
function api(path, opts = {}) {
  return new Promise((resolve, reject) => {
    const method = (opts.method || 'GET').toUpperCase();
    const url = apiUrl(path);
    let settled = false;
    const fail = (msg) => { if (!settled) { settled = true; reject(new Error(msg)); } };
    const ok = (val) => { if (!settled) { settled = true; resolve(val); } };

    try {
      const xhr = new XMLHttpRequest();
      xhr.open(method, url, true);
      xhr.timeout = 120000;   // 扫描启动等操作可能较慢
      if (opts.body) xhr.setRequestHeader('Content-Type', 'application/json');
      xhr.onload = () => {
        let data = {};
        try { data = JSON.parse(xhr.responseText); } catch (e) { data = {}; }
        if (xhr.status < 200 || xhr.status >= 300 || data.ok === false) {
          fail(data.error || `请求失败 (${xhr.status})`);
          return;
        }
        ok(data);
      };
      xhr.onerror = () => fail('无法连接本地后端');
      xhr.ontimeout = () => fail('请求超时');
      xhr.onabort = () => fail('请求被中止');
      xhr.send(opts.body || null);
    } catch (e) {
      fail(e && e.message ? e.message : String(e));
    }
  });
}

function toast(msg, type = '') {
  const el = $('#toast');
  el.textContent = msg;
  el.className = 'toast show ' + type;
  clearTimeout(el._t);
  el._t = setTimeout(() => { el.className = 'toast ' + type; }, 2600);
}

function esc(s) {
  return String(s ?? '').replace(/[&<>"']/g, c => (
    { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]
  ));
}

function faceUrl(f) { return apiUrl(`/media/face/${encodeURIComponent(f)}`); }
function thumbUrl(t) { return apiUrl(`/media/thumb/${encodeURIComponent(t)}`); }

/* 路径分隔符与默认根目录：用 String.fromCharCode(92) 表示反斜杠，
   避免内联进单文件 HTML 时被转义破坏语法 */
function sep() { return String.fromCharCode(92); }
function defaultRoot() { return 'C:' + sep(); }

/* ---------------- 视图切换 ---------------- */
function switchView(name) {
  $$('.view').forEach(v => v.classList.remove('active'));
  const el = $('#view-' + name);
  if (el) el.classList.add('active');
  $$('.navlink').forEach(b => b.classList.toggle('active', b.dataset.view === name));
  if (name === 'indexer') refreshAll();
  if (name === 'settings') { loadParams(); loadStorage(); }
}

$$('.navlink').forEach(btn => {
  btn.addEventListener('click', () => switchView(btn.dataset.view));
});
$$('.card[data-open]').forEach(c => {
  c.addEventListener('click', () => switchView(c.dataset.open));
});

/* ---------------- 统计 ---------------- */
async function refreshStats() {
  if (!state.connected) return null;
  try {
    const d = await api('/api/stats');
    $('#s-dirs').textContent = d.dirs_total;
    $('#s-confirmed').textContent = d.dirs_confirmed;
    $('#s-pending').textContent = d.dirs_pending;
    $('#s-rejected').textContent = d.dirs_rejected;
    $('#s-images').textContent = d.images;
    $('#s-faces').textContent = d.faces;
    return d;
  } catch (e) { return null; }
}

/* ---------------- 根目录列表 ---------------- */
function normalizeRoot(p) {
  return String(p || '')
    .trim()
    .replace(/^["']+|["']+$/g, '')
    .replace(/[\\/]+$/, '');
}

async function loadRoots() {
  try {
    const d = await api('/api/roots');
    state.roots = d.roots || [];
  } catch (e) {
    state.roots = [];
  }
  renderRoots();
}

function renderRoots() {
  const box = $('#roots-list');
  if (!box) return;
  if (!state.roots.length) {
    box.innerHTML = '<span class="roots-empty">尚未添加根目录，其下的一级子目录会各自成为待确认条目</span>';
    return;
  }
  box.innerHTML = state.roots.map((p, i) => `
    <span class="root-chip" title="${esc(p)}">
      <span class="root-path">${esc(p)}</span>
      <button class="root-del" data-idx="${i}" title="移除">×</button>
    </span>`).join('');

  $$('#roots-list .root-del').forEach(btn => {
    btn.addEventListener('click', (e) => {
      e.stopPropagation();
      state.roots.splice(parseInt(btn.dataset.idx, 10), 1);
      saveRoots();
    });
  });
}

async function saveRoots() {
  renderRoots();
  try {
    const d = await api('/api/roots', {
      method: 'POST',
      body: JSON.stringify({ roots: state.roots }),
    });
    state.roots = d.roots || [];
    renderRoots();
  } catch (e) {
    toast(e.message, 'err');
  }
}

/* 支持一次粘贴多个路径，用分号或换行分隔 */
function addRoots(text, opts = {}) {
  const parts = String(text || '').split(/[\r\n;]+/).map(normalizeRoot).filter(Boolean);
  if (!parts.length) return 0;
  let added = 0;
  for (const p of parts) {
    const key = p.toLowerCase();
    if (state.roots.some(r => r.toLowerCase() === key)) continue;
    state.roots.push(p);
    added++;
  }
  if (!added) {
    if (!opts.silent) toast('该目录已在列表中');
    return 0;
  }
  saveRoots();
  return added;
}

/* ---------------- 扫描控制 ---------------- */
async function startScan() {
  const typed = ($('#root-input').value || '').trim();
  if (typed) addRoots(typed, { silent: true });
  const roots = state.roots.slice();
  if (!roots.length) { toast('请先添加至少一个照片根目录', 'err'); return; }
  const force = $('#opt-force').checked;
  const incremental = $('#opt-incremental').checked;
  try {
    await api('/api/scan/start', {
      method: 'POST',
      body: JSON.stringify({ roots, force, only_pending: incremental }),
    });
    toast('已开始建立索引', 'ok');
    setScanningUI(true);
    startPolling();
  } catch (e) {
    toast(e.message, 'err');
  }
}

async function stopScan() {
  try {
    await api('/api/scan/stop', { method: 'POST' });
    toast('已请求停止，正在收尾…');
  } catch (e) { toast(e.message, 'err'); }
}

function setScanningUI(running) {
  $('#btn-scan').disabled = running;
  $('#btn-stop').disabled = !running;
  $('#progress-wrap').classList.toggle('hidden', !running);
}

function startPolling() {
  if (state.polling) return;
  state.polling = setInterval(pollStatus, 900);
}

function stopPolling() {
  if (state.polling) { clearInterval(state.polling); state.polling = null; }
}

/* 把秒数格式化成易读的时长 */
function fmtDur(sec) {
  if (sec == null || !isFinite(sec)) return '--';
  sec = Math.max(0, Math.round(sec));
  if (sec < 60) return sec + 's';
  const m = Math.floor(sec / 60);
  const s = sec % 60;
  if (m < 60) return s ? `${m}m${s}s` : `${m}m`;
  const h = Math.floor(m / 60);
  return `${h}h${m % 60}m`;
}

async function pollStatus() {
  if (!state.connected) return;
  try {
    const d = await api('/api/scan/status');
    const pct = d.percent || 0;
    $('#progress-fill').style.width = pct + '%';

    // 进度只按图片数。目录数只作辅助信息：
    // 一个 500 张的目录和一个 3 张的目录按目录算权重相同，会严重失真。
    const parts = [];
    if (d.phase === 'loading') {
      // 加载模型要十几秒，不单独提示会被当成卡死
      parts.push('加载模型');
    } else if (d.phase === 'counting') {
      parts.push(d.message || '统计照片数量');
    } else if (d.running) {
      parts.push('扫描中');
      if (d.current_dir) parts.push(d.current_dir);
    } else {
      parts.push(d.phase === 'done' ? '扫描完成' : (d.message || '空闲'));
    }
    if (d.total_images) {
      parts.push(`${d.done_images || 0}/${d.total_images} 张`);
      parts.push(pct + '%');
    }
    if (d.skipped_images) parts.push(`跳过 ${d.skipped_images} 张`);
    $('#progress-text').textContent = parts.join(' · ');

    let timeText = `已用 ${fmtDur(d.elapsed)}`;
    if (d.running && d.eta != null) {
      timeText += ` · 剩余约 ${fmtDur(d.eta)}`;
      if (d.speed) timeText += ` · ${d.speed.toFixed(1)} 张/秒`;
    }
    $('#progress-time').textContent = timeText;

    if (!d.running) {
      setScanningUI(false);
      stopPolling();
      await refreshAll();
      return;
    }
    // 扫描进行中，定期刷新待确认列表
    if (d.done_dirs && d.done_dirs % 5 === 0) {
      await refreshPending();
      await refreshStats();
    }
  } catch (e) { /* 忽略瞬时错误 */ }
}

/* ---------------- 待确认列表 ---------------- */
async function loadPending(reset = true) {
  if (!state.connected) return;
  try {
    const all = await api('/api/pending');
    state.pendingItems = all.items || [];
    state.pendingOffset = 0;
    $('#pending-count').textContent = state.pendingItems.length;
    renderPending();
  } catch (e) {
    toast(e.message, 'err');
  }
}

async function refreshPending() {
  if (!state.connected) return;
  try {
    const all = await api('/api/pending');
    const prevLen = state.pendingItems.length;
    state.pendingItems = all.items || [];
    $('#pending-count').textContent = state.pendingItems.length;
    if (state.pendingItems.length !== prevLen || state.pendingOffset > PAGE_SIZE) {
      renderPending();
    }
  } catch (e) { /* 忽略 */ }
}

/* 按钮状态只看"全部待确认"，与筛选框无关：
   全部确认作用于所有目录，不局限于当前筛选出来的那些。 */
function syncConfirmAllBtn() {
  const btn = $('#btn-confirm-all');
  if (!btn) return;
  if (btn.dataset.busy === '1') return;   // 正在执行，不要抢改状态
  const n = (state.pendingItems || []).length;
  btn.disabled = n === 0;
  btn.title = n ? `按首位候选确认全部 ${n} 个目录` : '没有待确认目录';
}

function renderPending() {
  syncConfirmAllBtn();
  const wrap = $('#pending-list');
  const filter = ($('#filter-input').value || '').trim().toLowerCase();
  let items = state.pendingItems;
  if (filter) {
    items = items.filter(it =>
      (it.name || '').toLowerCase().includes(filter) ||
      (it.rel || '').toLowerCase().includes(filter));
  }

  if (!items.length) {
    wrap.innerHTML = `<div class="empty">${filter ? '没有匹配的文件夹' : '暂无待确认目录'}</div>`;
    $('#btn-more').classList.add('hidden');
    return;
  }

  const show = items.slice(0, Math.max(PAGE_SIZE, state.pendingOffset));
  wrap.innerHTML = show.map(renderPendingItem).join('');
  $('#btn-more').classList.toggle('hidden', show.length >= items.length);
  bindPendingEvents();
}

function renderPendingItem(it) {
  const cands = (it.candidates || []).map((c, i) => {
    const files = c.samples || [];
    const total = c.face_count || files.length;
    const rest = total - files.length;
    return `
    <div class="cand ${c.recommended ? 'top' : ''}" data-dir="${it.dir_id}"
         data-rank="${c.rank}" data-samples="${esc(files.join(','))}">
      ${c.recommended ? '<span class="cand-tag">最可能</span>' : ''}
      <img class="cand-cover" src="${faceUrl(c.cover)}" alt="候选 ${i + 1}" loading="lazy">
      ${rest > 0 ? `<span class="cand-more">+${rest}</span>` : ''}
      <div class="cand-info">
        <div class="cand-count">${c.photo_count} 张照片</div>
        <div class="cand-ratio">出现率 ${(c.ratio * 100).toFixed(1)}%</div>
      </div>
    </div>`;
  }).join('');

  const noCand = !(it.candidates || []).length;
  // 有多个候选时才提示多选合并：只有一个候选时提示没有意义。
  const canMerge = (it.candidates || []).length > 1;

  return `
    <div class="pitem" data-dir="${it.dir_id}">
      <div class="pitem-head">
        <div>
          <div class="pitem-name">${esc(it.name)}</div>
          <div class="pitem-path">${esc(it.rel)}</div>
        </div>
        <div class="spacer"></div>
        <div class="pitem-meta">${it.image_processed}/${it.image_total} 张 · ${it.face_count} 张人脸 · ${it.candidate_count} 个候选</div>
      </div>
      ${noCand
        ? `<div class="empty" style="padding:14px">该目录未检测到可用人脸</div>`
        : `<div class="cands">${cands}</div>
           ${canMerge ? `<div class="cand-hint">同一个人的脸被拆成多个候选时，按住 Ctrl 逐个点选、或按住 Shift 连选，即可合并为一个</div>` : ''}
           <div class="sample-pop"></div>`}
      <div class="pitem-foot">
        ${noCand ? `<button class="btn ghost small" data-act="noface" data-dir="${it.dir_id}">标记为无人脸</button>` : ''}
        <button class="btn ghost small" data-act="detail" data-dir="${it.dir_id}">查看全部照片</button>
        <div class="spacer"></div>
        <button class="btn danger small" data-act="reject" data-dir="${it.dir_id}">跳过此文件夹</button>
      </div>
    </div>`;
}

/* 悬停展开该候选的人脸样张（最多 9 张）。
   浮层挂在 .pitem 内、.cands 外：.cands 有 overflow-x:auto，
   放在它内部会被横向滚动裁掉，看起来像浮层"消失"了。 */
function bindSamplePops() {
  $$('#pending-list .cand').forEach(el => {
    const card = el.closest('.pitem');
    const pop = card ? card.querySelector('.sample-pop') : null;
    if (!pop) return;

    el.addEventListener('mouseenter', () => {
      const files = (el.dataset.samples || '').split(',').filter(Boolean);
      if (!files.length) return;

      pop.innerHTML = files.map((f, i) =>
        `<img src="${faceUrl(f)}" alt="样张 ${i + 1}" loading="lazy">`
      ).join('');

      // 先测量：浮层用 visibility 隐藏而非 display:none，
      // 因此此时已有真实尺寸，可以直接用来算位置，不会闪。
      const popW = pop.offsetWidth || 244;
      const popH = pop.offsetHeight || 244;

      const r = el.getBoundingClientRect();
      const pr = card.getBoundingClientRect();

      // 水平：默认左对齐卡片，贴到右边时左移
      let left = r.left - pr.left;
      const maxLeft = pr.width - popW - 8;
      if (left > maxLeft) left = Math.max(8, maxLeft);
      if (left < 8) left = 8;

      // 垂直：下方空间不足就向上展开，避免被视口底部裁掉
      const spaceBelow = window.innerHeight - r.bottom;
      let top;
      if (spaceBelow < popH + 16) {
        top = r.top - pr.top - popH - 8;
        if (top < 8) top = 8;
      } else {
        top = r.bottom - pr.top + 8;
      }

      pop.style.left = left + 'px';
      pop.style.top = top + 'px';
      pop.classList.add('show');
    });

    el.addEventListener('mouseleave', () => {
      pop.classList.remove('show');
    });
  });
}

function bindPendingEvents() {
  bindSamplePops();

  $$('#pending-list .cand').forEach(el => {
    el.addEventListener('click', async (ev) => {
      const dirId = el.dataset.dir;
      const rank = parseInt(el.dataset.rank, 10);
      const item = state.pendingItems.find(x => String(x.dir_id) === String(dirId));
      const card = el.closest('.pitem');

      // Ctrl/Cmd 逐个追加、Shift 连选，都是"多选合并"手势。
      const multi = ev.ctrlKey || ev.metaKey;
      const range = ev.shiftKey;

      // 双击 = 直接用文件夹名确认，跳过确认栏。
      // 但 Ctrl/Shift 参与时不当作确认：那是多选手势，
      // 误把还没选完的一组立刻确认掉，代价太大。
      if (ev.detail >= 2 && !multi && !range) {
        if (el.dataset.busy) return;
        el.dataset.busy = '1';
        // 双击默认按单个候选确认；若此前已多选出几个候选，
        // 且被双击的这个就在其中，则按合并确认，避免选好后双击反而丢掉合并。
        const picked = selectedCandList(card);
        const merge = picked.length > 1 && picked.some(c => c.rank === rank);
        try {
          if (merge) {
            const main = pickMainCand(picked);
            await confirmDir(dirId, main.rank, item ? item.name : '',
                             extrasOf(picked, main));
          } else {
            await confirmDir(dirId, rank, item ? item.name : '');
          }
        } finally {
          // 成功时卡片会被移除、DOM 重建，这里清掉无副作用；
          // 失败时必须清掉，否则这个候选再也双击不了。
          delete el.dataset.busy;
        }
        return;
      }

      if (range && state.candAnchor
          && state.candAnchor.dirId === String(dirId)) {
        // 范围选择：锚点到当前候选整段选上。
        // 只 add 不清除范围外的：Shift 在这里是"补一段"，
        // 若把范围外一律设为未选中，之前 Ctrl 挑好的会被一并清掉。
        const all = $$('.cand', card);
        const from = all.findIndex(
          c => parseInt(c.dataset.rank, 10) === state.candAnchor.rank);
        const to = all.indexOf(el);
        if (from >= 0 && to >= 0) {
          const lo = Math.min(from, to);
          const hi = Math.max(from, to);
          all.forEach((c, i) => {
            if (i >= lo && i <= hi) c.classList.add('selected');
          });
        } else {
          all.forEach(c => c.classList.remove('selected'));
          el.classList.add('selected');
        }
      } else if (multi) {
        // Ctrl 追加 / 取消追加，不影响其他已选项
        el.classList.toggle('selected');
        state.candAnchor = { dirId: String(dirId), rank };
      } else {
        // 无修饰键：单选，清掉同组其他选中
        $$('.cand', card).forEach(c => c.classList.remove('selected'));
        el.classList.add('selected');
        state.candAnchor = { dirId: String(dirId), rank };
      }

      const picked = selectedCandList(card);
      if (!picked.length) {
        // 全部取消选中就收起确认栏，避免残留一个指向已取消候选的按钮
        const bar = card.querySelector('.confirm-bar');
        if (bar) bar.remove();
        return;
      }

      // 在卡片底部显示确认栏（默认填入文件夹名）
      showConfirmBar(card, item, dirId, picked);
    });
  });

  $$('#pending-list [data-act="reject"]').forEach(el => {
    el.addEventListener('click', async () => {
      const dirId = el.dataset.dir;
      const item = state.pendingItems.find(x => String(x.dir_id) === String(dirId));
      const label = item ? item.name : dirId;
      if (!confirm(`确定跳过「${label}」？\n后续扫描将不再为该文件夹建立索引。`)) return;
      await rejectDir(dirId);
    });
  });

  $$('#pending-list [data-act="noface"]').forEach(el => {
    el.addEventListener('click', async () => {
      await confirmDir(el.dataset.dir, -1, null);
    });
  });

  $$('#pending-list [data-act="detail"]').forEach(el => {
    el.addEventListener('click', () => openDetail(el.dataset.dir));
  });
}

/* 取卡片内当前选中的候选，按页面显示顺序返回。
   从 state.pendingItems 按 rank 反查，避免把 face_ids 塞进 DOM 属性
   （一个候选可能有上百张脸，属性会变得极长）。 */
function selectedCandList(card) {
  const dirId = card.dataset.dir;
  const item = state.pendingItems.find(x => String(x.dir_id) === String(dirId));
  const byRank = new Map(((item && item.candidates) || []).map(c => [c.rank, c]));
  return $$('.cand', card)
    .filter(el => el.classList.contains('selected'))
    .map(el => byRank.get(parseInt(el.dataset.rank, 10)))
    .filter(Boolean);
}

/* 合并时主候选取选中里照片数最多的一个。
   合并后这个人代表整组照片，用照片最多的簇当主簇，
   出现率与代表向量才与"这些脸是同一个人"的语义一致。 */
function pickMainCand(picked) {
  return picked.reduce(
    (a, b) => ((b.photo_count || 0) > (a.photo_count || 0) ? b : a), picked[0]);
}

/* 选中集合里除主候选以外的人脸 id，交给后端并入主簇。 */
function extrasOf(picked, main) {
  const out = [];
  picked.forEach(c => {
    if (c.rank === main.rank) return;
    (c.face_ids || []).forEach(id => out.push(id));
  });
  return out;
}

/* 在待确认卡片内渲染确认栏。
   picked 为当前选中的候选列表；多于一个时按合并提交。 */
function showConfirmBar(card, item, dirId, picked) {
  const old = card.querySelector('.confirm-bar');
  if (old) old.remove();

  const main = pickMainCand(picked);
  const extras = extrasOf(picked, main);
  const totalPhotos = picked.reduce((s, c) => s + (c.photo_count || 0), 0);

  const bar = document.createElement('div');
  bar.className = 'confirm-bar';
  bar.innerHTML = `
    <span class="confirm-label">人物名称</span>
    <input type="text" class="confirm-input" value="${esc(item ? item.name : '')}"
           placeholder="输入人物名称">
    <button class="btn primary small" data-ok>${extras.length ? '合并并确认' : '确认建立索引'}</button>
    <button class="btn ghost small" data-cancel>取消</button>
    ${extras.length
      ? `<span class="merge-hint">已选 ${picked.length} 个候选，合并后共 ${totalPhotos} 张照片</span>`
      : ''}
  `;
  const foot = card.querySelector('.pitem-foot');
  card.insertBefore(bar, foot.nextSibling);

  const input = bar.querySelector('.confirm-input');
  input.focus();
  input.select();

  const submit = () => confirmDir(
    dirId, main.rank,
    input.value.trim() || (item ? item.name : ''),
    extras);
  bar.querySelector('[data-ok]').addEventListener('click', submit);
  input.addEventListener('keydown', e => {
    if (e.key === 'Enter') submit();
    if (e.key === 'Escape') bar.remove();
  });
  bar.querySelector('[data-cancel]').addEventListener('click', () => {
    bar.remove();
    card.querySelectorAll('.cand').forEach(c => c.classList.remove('selected'));
  });
}

async function confirmDir(dirId, rank, name, extraFaceIds) {
  try {
    const body = { cluster: rank, name };
    if (extraFaceIds && extraFaceIds.length) {
      body.extra_face_ids = extraFaceIds;
    }
    await api(`/api/dir/${dirId}/confirm`, {
      method: 'POST',
      body: JSON.stringify(body),
    });
    const merged = extraFaceIds && extraFaceIds.length;
    toast((merged ? '已合并并确认：' : '已确认：') + (name || '该目录'), 'ok');
    state.pendingItems = state.pendingItems.filter(x => String(x.dir_id) !== String(dirId));
    state.candAnchor = null;
    renderPending();
    await refreshStats();
    await loadConfirmed();
  } catch (e) { toast(e.message, 'err'); }
}

/* 一键确认所有待确认目录。
   规则与"双击第一个候选"完全一致：取出现照片数最多的那位，
   人物名用文件夹名。无人脸目录跳过，留给用户单独判断。 */
async function confirmAll() {
  const items = state.pendingItems || [];
  if (!items.length) { toast('没有待确认的目录', 'err'); return; }

  const withCand = items.filter(it => (it.candidates || []).length);
  const noCand = items.length - withCand.length;
  if (!withCand.length) {
    toast('待确认的目录都没有可用人脸，无法批量确认', 'err');
    return;
  }

  const lines = [
    `将为 ${withCand.length} 个目录确认人物标识。`,
    '',
    '规则：每个目录取出现照片数最多的候选，人物名直接用文件夹名。',
  ];
  if (noCand) {
    lines.push(`另有 ${noCand} 个目录没有可用人脸，会被跳过，需要你单独处理。`);
  }
  lines.push('', '确认后会写入索引并导出 .cvtool 结论文件。');
  if (!confirm(lines.join('\n'))) return;

  const btn = $('#btn-confirm-all');
  const label = btn ? btn.textContent : '';
  if (btn) {
    btn.dataset.busy = '1';
    btn.disabled = true;
    btn.textContent = '确认中…';
  }
  try {
    const d = await api('/api/confirm-all', { method: 'POST', body: '{}' });
    const parts = [`已确认 ${d.confirmed} 个目录`];
    if (d.skipped) parts.push(`跳过 ${d.skipped} 个无人脸目录`);
    if (d.failed) parts.push(`${d.failed} 个失败`);
    toast(parts.join('，'), d.failed ? 'err' : 'ok');
    if (d.errors && d.errors.length) console.warn('批量确认失败原因:', d.errors);
    await refreshAll();
    await loadConfirmed();
    loadStorage();   // 结论写入了旁路文件，占用统计跟着变
  } catch (e) {
    toast(e.message, 'err');
  } finally {
    if (btn) {
      delete btn.dataset.busy;
      btn.textContent = label || '全部确认';
      syncConfirmAllBtn();
    }
  }
}

async function rejectDir(dirId) {
  try {
    await api(`/api/dir/${dirId}/reject`, { method: 'POST', body: '{}' });
    toast('已跳过该文件夹', 'ok');
    state.pendingItems = state.pendingItems.filter(x => String(x.dir_id) !== String(dirId));
    renderPending();
    await refreshStats();
  } catch (e) { toast(e.message, 'err'); }
}

/* ---------------- 已确认列表 ---------------- */
async function loadConfirmed() {
  if (!state.connected) return;
  try {
    const d = await api('/api/confirmed');
    const wrap = $('#confirmed-list');
    const items = d.items || [];
    if (!items.length) {
      wrap.innerHTML = '<div class="empty">暂无</div>';
      return;
    }
    wrap.innerHTML = items.slice(0, 60).map(it => `
      <div class="citem" data-dir="${it.dir_id}">
        <img src="${it.cover ? faceUrl(it.cover) : ''}" alt="" loading="lazy"
             onerror="this.style.visibility='hidden'">
        <div class="citem-info">
          <div class="citem-name">${esc(it.subject_name || it.name)}</div>
          <div class="citem-sub">${it.image_total} 张照片</div>
        </div>
      </div>`).join('');
    $$('#confirmed-list .citem').forEach(el => {
      el.addEventListener('click', () => openDetail(el.dataset.dir));
    });
  } catch (e) { /* 兼容旧接口 */ }
}

/* ---------------- 目录详情 ---------------- */
async function openDetail(dirId) {
  if (!state.connected) { toast('后端未连接', 'err'); return; }
  try {
    const d = await api(`/api/dir/${dirId}`);
    $('#detail-title').textContent = d.name + ' · 目录详情';

    const cands = (d.candidates || []).map((c, i) => `
      <div class="cand ${c.recommended ? 'top' : ''}" data-dir="${d.dir_id}" data-rank="${c.rank}">
        ${c.recommended ? '<span class="cand-tag">最可能</span>' : ''}
        <img class="cand-cover" src="${faceUrl(c.cover)}" alt="" loading="lazy">
        <div class="cand-info">
          <div class="cand-count">${c.photo_count} 张</div>
          <div class="cand-ratio">${(c.ratio * 100).toFixed(1)}%</div>
        </div>
      </div>`).join('');

    const thumbs = (d.images || []).map(img => `
      <img src="${img.thumb ? thumbUrl(img.thumb) : ''}" alt="${esc(img.name)}"
           title="${esc(img.name)}（${img.face_count} 张人脸）" loading="lazy">`).join('');

    $('#detail-body').innerHTML = `
      <div class="detail-info">
        <span>状态：<b>${statusText(d.status)}</b></span>
        <span>照片：<b>${d.image_processed}/${d.image_total}</b></span>
        <span>人脸：<b>${d.face_count}</b></span>
        <span>人物标识：<b>${esc(d.subject_name || '未确认')}</b></span>
        <span>路径：<b style="font-family:monospace;font-size:12px">${esc(d.path)}</b></span>
      </div>
      ${cands ? `<h4 style="margin:0 0 10px;font-size:13.5px">候选人物（点击设为标识）</h4>
        <div class="detail-cands">${cands}</div>` : ''}
      <h4 style="margin:0 0 10px;font-size:13.5px">全部照片</h4>
      <div class="thumbs">${thumbs || '<div class="empty">暂无照片</div>'}</div>
    `;

    $$('#detail-body .cand').forEach(el => {
      el.addEventListener('click', async () => {
        $$('#detail-body .cand').forEach(c => c.classList.remove('selected'));
        el.classList.add('selected');
        const name = await inlinePrompt(d.subject_name || d.name);
        if (name === null) return;
        await confirmDir(el.dataset.dir, parseInt(el.dataset.rank, 10), name.trim() || d.name);
        closeModal('#modal-detail');
      });
    });

    $('#modal-detail').classList.remove('hidden');
  } catch (e) { toast(e.message, 'err'); }
}

function statusText(s) {
  return ({
    pending: '待扫描', scanning: '扫描中', ready: '待确认',
    confirmed: '已确认', rejected: '已跳过', empty: '无图片', error: '出错',
  })[s] || s;
}

/* 内联输入：返回 Promise<string|null>，避免使用原生 prompt */
function inlinePrompt(defaultValue) {
  return new Promise(resolve => {
    const body = $('#detail-body');
    const old = body.querySelector('.inline-prompt');
    if (old) old.remove();

    const box = document.createElement('div');
    box.className = 'inline-prompt';
    box.innerHTML = `
      <span>人物名称</span>
      <input type="text" value="${esc(defaultValue || '')}" placeholder="输入人物名称">
      <button class="btn primary small" data-ok>确定</button>
      <button class="btn ghost small" data-cancel>取消</button>
    `;
    body.insertBefore(box, body.firstChild);

    const input = box.querySelector('input');
    input.focus();
    input.select();

    let done = false;
    const finish = v => {
      if (done) return;
      done = true;
      box.remove();
      resolve(v);
    };
    box.querySelector('[data-ok]').addEventListener('click', () => finish(input.value));
    box.querySelector('[data-cancel]').addEventListener('click', () => finish(null));
    input.addEventListener('keydown', e => {
      if (e.key === 'Enter') finish(input.value);
      if (e.key === 'Escape') finish(null);
    });
  });
}

/* ---------------- 目录选择 ---------------- */
async function browseDir(path) {
  if (!state.connected) { toast('后端未连接，无法浏览本地目录', 'err'); return; }
  try {
    const d = await api('/api/browse?path=' + encodeURIComponent(path));
    state.currentBrowsePath = d.path;
    $('#browse-path').textContent = d.path;
    $('#drives').innerHTML = (d.drives || []).map(x =>
      `<button data-drive="${esc(x)}">${esc(x)}</button>`).join('');
    $('#dir-list').innerHTML = (d.dirs || []).map(x => `
      <li data-path="${esc(x.path)}">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8">
          <path d="M3 7a2 2 0 012-2h4l2 2h8a2 2 0 012 2v8a2 2 0 01-2 2H5a2 2 0 01-2-2V7z"/>
        </svg>
        ${esc(x.name)}
      </li>`).join('') || '<li style="color:#8b93a5">此目录下没有子目录</li>';

    $$('#dir-list li[data-path]').forEach(li => {
      li.addEventListener('click', () => browseDir(li.dataset.path));
    });
    $$('#drives button').forEach(b => {
      b.addEventListener('click', () => browseDir(b.dataset.drive));
    });
  } catch (e) { toast(e.message, 'err'); }
}

/* ---------------- 设置：识别模型 ---------------- */
function renderModels(d) {
  const list = $('#model-list');
  if (!list) return;
  const models = d.models || [];
  const cur = d.current_model;

  if (!models.length) {
    list.innerHTML = '<div class="empty">无可用模型</div>';
    return;
  }

  list.innerHTML = models.map(m => {
    const active = m.name === cur;
    // compatible 为 false 表示识别网络不同，切过去已有向量全部失效
    const incompat = m.compatible === false;
    return `
      <div class="model-card${active ? ' active' : ''}${incompat ? ' incompat' : ''}"
           data-model="${esc(m.name)}">
        <div class="model-top">
          <span class="model-name">${esc(m.label)}</span>
          ${m.recommend ? '<span class="mtag rec">推荐</span>' : ''}
          ${active ? '<span class="mtag cur">使用中</span>' : ''}
          ${incompat ? '<span class="mtag warn">向量不兼容</span>' : ''}
        </div>
        <div class="model-desc">${esc(m.desc)}</div>
        <div class="model-meta">
          <span>${m.size_mb} MB</span>
          <span>MR-ALL ${m.quality}</span>
          <span>亚洲 ${m.asian}</span>
          <span class="model-sig">向量 ${esc(m.vector_sig)}</span>
        </div>
      </div>`;
  }).join('');

  $$('#model-list .model-card').forEach(el => {
    el.addEventListener('click', () => switchModel(el.dataset.model));
  });

  const warn = $('#model-warn');
  if (warn) {
    if (d.vectors_stale) {
      warn.classList.remove('hidden');
      warn.textContent = '当前索引的向量由另一个识别模型生成，与所选模型不可比。需重新扫描才能得到可信结果。';
    } else if (d.model_changed) {
      warn.classList.remove('hidden');
      warn.textContent = '模型已切换，但识别网络相同，已有向量仍可复用，重新扫描即可。';
    } else {
      warn.classList.add('hidden');
      warn.textContent = '';
    }
  }
}

async function switchModel(name) {
  let d0 = null;
  try {
    d0 = await api('/api/settings/params');
  } catch (e) {
    toast(e.message, 'err');
    return;
  }
  if (!d0 || d0.current_model === name) return;

  const model = (d0.models || []).find(m => m.name === name);
  if (!model) return;

  let msg = `切换到 ${model.label}？\n\n${model.desc}\n\n`;
  if (model.compatible === false) {
    msg += '注意：该模型的识别网络与当前不同，已有向量会全部失效，\n' +
           '需要重新扫描所有目录才能得到可信结果。';
  } else {
    msg += '该模型的识别网络与当前相同，已有向量可以复用，无需全量重算。';
  }
  msg += `\n\n首次使用会自动下载模型包（约 ${model.size_mb} MB），可能需要等待。`;
  if (!confirm(msg)) return;

  const list = $('#model-list');
  if (list) list.classList.add('loading');
  try {
    const d = await api('/api/settings/model', {
      method: 'POST',
      body: JSON.stringify({ model: name }),
    });
    renderModels(d);
    renderParams(d);
    toast(`已切换到 ${model.label}`, 'ok');
  } catch (e) {
    toast(e.message, 'err');
    loadParams();
  } finally {
    if (list) list.classList.remove('loading');
  }
}

/* ---------------- 设置：识别参数 ---------------- */
function refreshParamBadges() {
  let indexDirty = false;

  $$('#params-list .pitem').forEach(row => {
    // affects=0 表示只影响速度或展示，改了不必重扫
    const affects = row.dataset.affects !== '0';
    const isEnum = row.dataset.type === 'enum';
    const inp = row.querySelector('.pitem-input');
    const badge = row.querySelector('.pitem-badge');
    if (!inp || !badge) return;

    // 枚举比较字符串，数值比较浮点（容差吸收 0.1+0.2 这类误差）。
    // 早期实现无条件用 Number()，对 select 会得到 NaN，
    // 变更标记永远不亮，用户以为改动没被记下。
    let changed;
    if (isEnum) {
      changed = inp.value !== row.dataset.applied;
    } else {
      const applied = Number(row.dataset.applied);
      const v = Number(inp.value);
      changed = inp.value !== '' && !Number.isNaN(v) && Math.abs(v - applied) > 1e-9;
    }

    badge.textContent = changed ? (affects ? '待重扫生效' : '下次扫描生效') : '';
    badge.classList.toggle('hidden', !changed);
    row.classList.toggle('dirty', changed);
    if (changed && affects) indexDirty = true;

    // 卡片选中态以隐藏域的值为准。点击时已同步过一次，
    // 这里再对齐一遍，防止后端回传的值与 DOM 状态不一致。
    if (isEnum) {
      Array.from(row.querySelectorAll('.opt-card')).forEach(c => {
        const on = c.dataset.value === inp.value;
        c.classList.toggle('active', on);
        c.setAttribute('aria-checked', on ? 'true' : 'false');
      });
    }
  });

  // 提示语跟随当前编辑状态实时更新，
  // 这样调并发数时不会看到"需要重新扫描"的误导提示。
  const warn = $('#params-warn');
  if (!warn) return;
  if (indexDirty) {
    warn.classList.remove('hidden');
    warn.textContent = '当前索引是用旧参数建立的，重新扫描后新参数才会生效。';
  } else if (state.needsReindex) {
    warn.classList.remove('hidden');
    warn.textContent = '所选模型的识别网络与已有向量不同，需要重新扫描才能得到可信结果。';
  } else {
    warn.classList.add('hidden');
    warn.textContent = '';
  }
}

function renderParams(d) {
  const list = $('#params-list');
  if (!list) return;
  const items = d.items || [];
  if (!items.length) {
    list.innerHTML = '<div class="empty">无可调参数</div>';
    return;
  }
  state.needsReindex = !!d.needs_reindex;

  list.innerHTML = items.map(i => {
    // 枚举参数渲染成可点击的选项卡片，数值参数保持输入框。
    // 两者共用 .pitem-input 类名，好让取值与变更标记走同一套逻辑：
    // 枚举用隐藏域承载当前值，卡片点击后写回，读值与校验逻辑无需分叉。
    let control;
    let defaultText;
    if (i.type === 'enum') {
      const opts = (i.options || []).map(o => `
        <button type="button" class="opt-card${o.value === i.value ? ' active' : ''}"
                data-value="${esc(o.value)}" role="radio"
                aria-checked="${o.value === i.value ? 'true' : 'false'}">
          <span class="opt-card-label">${esc(o.label)}</span>
          <span class="opt-card-desc">${esc(o.desc || '')}</span>
        </button>`).join('');
      control = `
        <input id="p-${esc(i.key)}" class="pitem-input" type="hidden" value="${esc(i.value)}">
        <div class="opt-cards" role="radiogroup" aria-label="${esc(i.label)}">${opts}</div>
        <span class="pitem-range">点击即生效</span>`;
      const defOpt = (i.options || []).find(o => o.value === i.default);
      defaultText = `默认 ${defOpt ? defOpt.label : i.default}`;
    } else {
      control = `
        <input id="p-${esc(i.key)}" class="pitem-input" type="number"
               value="${i.value}" min="${i.min}" max="${i.max}" step="${i.step}">
        <span class="pitem-range">范围 ${i.min} ~ ${i.max}</span>`;
      defaultText = `默认 ${i.default}`;
    }

    return `
    <div class="pitem" data-key="${esc(i.key)}" data-applied="${esc(i.applied)}"
         data-affects="${i.affects_index ? 1 : 0}" data-type="${esc(i.type)}">
      <div class="pitem-top">
        <label class="pitem-label" for="p-${esc(i.key)}">${esc(i.label)}</label>
        <span class="pitem-badge hidden"></span>
      </div>
      <div class="pitem-control">
        ${control}
        <span class="pitem-default">${esc(defaultText)}</span>
      </div>
      <p class="pitem-desc">${esc(i.desc)}</p>
      <p class="pitem-hint">${esc(i.hint)}${
        i.affects_index ? '' : '<span class="tag-live">不改识别结果，即时生效</span>'
      }</p>
    </div>`;
  }).join('');

  // 枚举卡片：点一下直接选中并保存，不用再点「保存参数」。
  // 该参数不影响索引，没有"保存后才生效"的必要，多一步只会让人困惑。
  $$('#params-list .opt-cards').forEach(box => {
    Array.from(box.querySelectorAll('.opt-card')).forEach(card => {
      card.addEventListener('click', () => selectEnumOption(card));
    });
  });

  $$('#params-list .pitem-input').forEach(inp => {
    // 隐藏域由卡片驱动，不监听输入事件
    if (inp.type === 'hidden') return;
    inp.addEventListener('input', refreshParamBadges);
  });
  // 提示语由 refreshParamBadges 统一维护，避免两处逻辑不一致
  refreshParamBadges();
}

/* 点击枚举卡片：先立即切换视觉选中态，再提交保存。
   本地先切是为了点击瞬间就有反馈，不必等网络往返；
   失败时用 loadParams 重新拉取，界面会回到服务器真实状态。 */
async function selectEnumOption(card) {
  const box = card.closest('.opt-cards');
  const row = card.closest('.pitem');
  if (!box || !row) return;
  const inp = row.querySelector('.pitem-input');
  if (!inp) return;

  const value = card.dataset.value;
  if (inp.value === value) return;   // 重复点已选中的项，不做无谓请求

  if (row.dataset.saving === '1') return;   // 上一笔还没回来，避免并发覆盖
  row.dataset.saving = '1';

  const prev = inp.value;
  inp.value = value;
  Array.from(box.querySelectorAll('.opt-card')).forEach(c => {
    const on = c.dataset.value === value;
    c.classList.toggle('active', on);
    c.setAttribute('aria-checked', on ? 'true' : 'false');
  });
  refreshParamBadges();

  try {
    const d = await api('/api/settings/params', {
      method: 'POST',
      body: JSON.stringify({ values: { [row.dataset.key]: value } }),
    });
    const it = (d.items || []).find(x => x.key === row.dataset.key);
    const opt = it && (it.options || []).find(o => o.value === value);
    renderParams(d);
    toast(`已切换为「${opt ? opt.label : value}」`, 'ok');

    // 代表向量换了合成方式，立刻按新方式重算，
    // 否则用户去看向量详情会读到旧方式的缓存结果。
    if (row.dataset.key === 'SUBJECT_VECTOR_MODE') await refreshVectors();
  } catch (e) {
    // 先本地回滚。不能只依赖下面的 loadParams——网络本身有问题时
    // 重新拉取同样会失败，界面就会停在用户没选中的那个卡片上。
    inp.value = prev;
    Array.from(box.querySelectorAll('.opt-card')).forEach(c => {
      const on = c.dataset.value === prev;
      c.classList.toggle('active', on);
      c.setAttribute('aria-checked', on ? 'true' : 'false');
    });
    refreshParamBadges();
    toast(e.message, 'err');
    loadParams();   // 已回滚过，这里只是进一步与服务器状态对齐
  } finally {
    delete row.dataset.saving;
  }
}

async function loadParams() {
  if (!state.connected) return;
  const list = $('#params-list');
  if (list) list.innerHTML = '<div class="empty">正在读取…</div>';
  try {
    const d = await api('/api/settings/params');
    renderParams(d);
    renderModels(d);
  } catch (e) {
    toast(e.message, 'err');
    if (list) list.innerHTML = `<div class="empty">读取失败：${esc(e.message)}</div>`;
  }
}

async function saveParams() {
  const values = {};
  let bad = null;
  $$('#params-list .pitem').forEach(row => {
    const inp = row.querySelector('.pitem-input');
    // 枚举直接取字符串，用 Number() 会变成 NaN 而被误判为非法
    if (row.dataset.type === 'enum') {
      values[row.dataset.key] = inp.value;
      return;
    }
    const v = Number(inp.value);
    if (inp.value === '' || Number.isNaN(v)) {
      bad = row.querySelector('.pitem-label').textContent;
      return;
    }
    values[row.dataset.key] = v;
  });
  if (bad) {
    toast(`${bad} 请填写有效数字`, 'err');
    return;
  }

  const btn = $('#btn-params-save');
  if (btn) btn.disabled = true;
  try {
    const d = await api('/api/settings/params', {
      method: 'POST',
      body: JSON.stringify({ values }),
    });
    renderParams(d);
    toast(d.needs_rescan ? '已保存，重新扫描后生效' : '已保存', 'ok');

    // 聚合方式变了就顺手重算代表向量：它不需重新推理，
    // 但若只保存不重算，用户打开向量详情会看到旧方式的缓存标记，
    // 容易以为切换没生效。
    const modeItem = (d.items || []).find(i => i.key === 'SUBJECT_VECTOR_MODE');
    if (modeItem && modeItem.changed) {
      await refreshVectors();
    }
  } catch (e) {
    toast(e.message, 'err');
  } finally {
    if (btn) btn.disabled = false;
  }
}

async function resetParams() {
  const ok = confirm(
    '把所有识别参数恢复为出厂默认？\n\n' +
    '已建立的索引不会自动重算，需重新扫描才会应用。'
  );
  if (!ok) return;
  try {
    const d = await api('/api/settings/params/reset', { method: 'POST' });
    renderParams(d);
    toast('已恢复默认参数', 'ok');
  } catch (e) {
    toast(e.message, 'err');
  }
}

/* 按当前聚合方式重算所有已确认目录的代表向量。
   不做这一步也能生效（读取时会发现 mode 不匹配自动重算），
   但切换方式后显式跑一次，能立刻确认新方式是否生效。 */
async function refreshVectors() {
  const btn = $('#btn-vectors-refresh');
  if (btn) btn.disabled = true;
  try {
    const d = await api('/api/settings/vectors/refresh', { method: 'POST' });
    if (d.failed) {
      toast(`已重算 ${d.done}/${d.total} 个目录，${d.failed} 个失败`, 'err');
    } else {
      toast(`已按「${d.mode_label}」重算 ${d.done} 个目录的代表向量`, 'ok');
    }
  } catch (e) {
    toast(e.message, 'err');
  } finally {
    if (btn) btn.disabled = false;
  }
}

/* ---------------- 设置：存储管理 ---------------- */
function fmtBytes(n) {
  const v = Number(n) || 0;
  if (v < 1024) return v + ' B';
  const units = ['KB', 'MB', 'GB', 'TB'];
  let x = v / 1024;
  let i = 0;
  while (x >= 1024 && i < units.length - 1) { x /= 1024; i++; }
  return x.toFixed(1) + ' ' + units[i];
}

function renderStorage(d) {
  const g = d.groups || {};

  const gbox = $('#storage-groups');
  if (gbox) {
    const cards = [
      { key: 'store', name: '权威数据', note: '不可清理', cls: 'store' },
      { key: 'cache', name: '可重建缓存', note: '可安全删除', cls: 'cache' },
      { key: 'models', name: '人脸模型', note: '可删除重下', cls: 'models' },
    ];
    gbox.innerHTML = cards.map(c => `
      <div class="sg ${c.cls}">
        <div class="sg-top">
          <span class="sg-name">${esc(c.name)}</span>
          <span class="sg-note">${esc(c.note)}</span>
        </div>
        <div class="sg-size">${fmtBytes(g[c.key] || 0)}</div>
      </div>
    `).join('') + `
      <div class="sg total">
        <div class="sg-top">
          <span class="sg-name">合计占用</span>
          <span class="sg-note">全部位置</span>
        </div>
        <div class="sg-size">${fmtBytes(g.total || 0)}</div>
      </div>`;
  }

  const list = $('#storage-list');
  if (list) {
    const items = d.items || [];
    list.innerHTML = items.length ? items.map(i => `
      <div class="sitem${i.removable ? '' : ' locked'}">
        <div class="sitem-main">
          <div class="sitem-name">
            ${esc(i.name)}
            ${i.removable ? '' : '<span class="tag-lock">核心</span>'}
          </div>
          <div class="sitem-path" title="${esc(i.path)}">${esc(i.path)}</div>
          <div class="sitem-desc">${esc(i.desc)}</div>
        </div>
        <div class="sitem-meta">
          <div class="sitem-size">${fmtBytes(i.bytes)}</div>
          <div class="sitem-files">${i.files} 个文件</div>
        </div>
      </div>
    `).join('') : '<div class="empty">暂无数据</div>';
  }

  // 用量为 0 的可选清理按钮置灰，避免无意义点击
  const cacheBtn = $('#btn-clean-cache');
  if (cacheBtn) cacheBtn.disabled = !(g.cache > 0);
  const modelBtn = $('#btn-clean-models');
  if (modelBtn) modelBtn.disabled = !(g.models > 0);
  const allBtn = $('#btn-clean-all');
  if (allBtn) allBtn.disabled = !(g.cache > 0 || g.models > 0);
}

/* 清除全部扫描数据：索引记录 + 缓存图片，可选删旁路文件 */
async function resetIndex() {
  const st = await api('/api/stats').catch(() => null);
  const dropEl = $('#opt-drop-sidecar');
  const drop = !!(dropEl && dropEl.checked);

  const scope = st
    ? `${st.dirs_total} 个目录、${st.images} 张照片、${st.faces} 张人脸`
    : '全部目录、照片与人脸';
  const msg = [
    '确定清除所有扫描数据？',
    '',
    `将删除 ${scope} 的索引记录，以及缩略图与人脸小图文件。`,
    drop
      ? '同时删除照片目录下的 .cvtool/ 结论文件。'
      : '照片目录下的 .cvtool/ 结论文件会保留。',
    '',
    '识别参数、模型选择与根目录配置会保留。',
    '此操作不可撤销，需要重新扫描才能重建。',
  ].join('\n');
  if (!confirm(msg)) return;
  if (!confirm('再次确认：清除后无法恢复，继续？')) return;

  const btn = $('#btn-reset-index');
  if (btn) btn.disabled = true;
  try {
    const d = await api('/api/settings/reset-index', {
      method: 'POST',
      body: JSON.stringify({ remove_sidecar: drop }),
    });
    renderStorage(d);

    state.pendingItems = [];
    state.pendingOffset = 0;
    renderPending();

    toast(`已清除 ${scope}`, 'ok');
    await refreshStats();
    await loadConfirmed();
    await loadParams();   // 模型基线已重置，重新渲染兼容性提示
  } catch (e) {
    toast(e.message, 'err');
  } finally {
    if (btn) btn.disabled = false;
  }
}

async function loadStorage() {
  if (!state.connected) return;
  const list = $('#storage-list');
  if (list) list.innerHTML = '<div class="empty">正在读取…</div>';
  try {
    const d = await api('/api/settings/storage');
    renderStorage(d);
  } catch (e) {
    toast(e.message, 'err');
    if (list) list.innerHTML = `<div class="empty">读取失败：${esc(e.message)}</div>`;
  }
}

async function cleanStorage(level) {
  const d = await api('/api/settings/storage').catch(() => null);
  const g = (d && d.groups) || {};

  const plans = {
    cache: {
      size: g.cache,
      msg: '确定清理缩略图与人脸小图？\n\n索引结论和 512 维人脸向量不会受影响，' +
           '但列表封面与候选图会暂时消失，重新扫描可重建。',
    },
    models: {
      size: g.models,
      msg: '确定删除人脸模型？\n\n下次启动需要重新下载约 325 MB。',
    },
    all: {
      size: (g.cache || 0) + (g.models || 0),
      msg: '确定清理全部可重建内容？\n\n将删除缩略图、人脸小图与模型，' +
           '索引数据库保留不受影响。',
    },
  };
  const plan = plans[level];
  if (!plan) return;
  if (!confirm(plan.msg)) return;

  const ids = ['#btn-clean-cache', '#btn-clean-models', '#btn-clean-all'];
  ids.forEach(s => { const b = $(s); if (b) b.disabled = true; });
  try {
    const r = await api('/api/settings/clean', {
      method: 'POST',
      body: JSON.stringify({ level }),
    });
    renderStorage(r);
    toast(`已删除 ${r.removed} 个文件`, 'ok');
    // 缓存清空后，统计面板与已确认列表的封面需要同步刷新
    await refreshAll();
  } catch (e) {
    toast(e.message, 'err');
  } finally {
    loadStorage();
  }
}

async function exportSidecar() {
  const ok = confirm(
    '把所有已确认 / 已拒绝目录的结论写一份到各自照片目录下？\n\n' +
    '每个目录生成隐藏的 .cvtool/ 文件夹，约 20 KB，' +
    '含人物名、512 维特征与代表脸。\n\n' +
    '这样清空 data/ 或换机器后，结论仍能自动恢复。'
  );
  if (!ok) return;

  const btn = $('#btn-sidecar-export');
  if (btn) btn.disabled = true;
  try {
    const r = await api('/api/settings/sidecar/export', { method: 'POST' });
    if (r.failed) {
      toast(`已导出 ${r.exported}/${r.total}，${r.failed} 个失败`, 'err');
      if (r.errors && r.errors.length) console.warn('旁路导出失败原因:', r.errors);
    } else {
      toast(`已导出 ${r.exported} 个目录的结论`, 'ok');
    }
  } catch (e) {
    toast(e.message, 'err');
  } finally {
    if (btn) btn.disabled = false;
  }
}

/* ---------------- 弹窗控制 ---------------- */
function closeModal(sel) { $(sel).classList.add('hidden'); }

$$('[data-close]').forEach(b => {
  b.addEventListener('click', () => b.closest('.modal').classList.add('hidden'));
});
$$('.modal').forEach(m => {
  m.addEventListener('click', e => { if (e.target === m) m.classList.add('hidden'); });
});

/* ---------------- 连接状态 UI ---------------- */
function setConnStatus(status, detail) {
  const bar = $('#conn-bar');
  if (!bar) return;
  bar.className = 'conn-bar ' + status;
  const text = bar.querySelector('.conn-text');
  if (status === 'connected') {
    bar.classList.add('hidden');
    if ($('#btn-scan')) $('#btn-scan').disabled = false;
    if ($('#btn-browse')) $('#btn-browse').disabled = false;
  } else {
    bar.classList.remove('hidden');
    if ($('#btn-scan')) $('#btn-scan').disabled = true;
    if ($('#btn-browse')) $('#btn-browse').disabled = true;
    if (text) text.textContent = detail || '无法连接后端';
  }
}

/* 页面由后端托管，直接视为已连接，只做一次连通性校验 */
async function connectBackend() {
  try {
    await api('/api/ping');
    state.connected = true;
    setConnStatus('connected');
    return true;
  } catch (e) {
    state.connected = false;
    setConnStatus('offline', '无法连接后端服务，请重新双击 启动CVTool.bat');
    return false;
  }
}

/* ---------------- 初始化 ---------------- */
async function refreshAll() {
  if (!state.connected) return;
  await refreshStats();
  await loadPending();
  await loadConfirmed();
}

function init() {
  const on = (sel, ev, fn) => {
    const el = $(sel);
    if (el) el.addEventListener(ev, fn);
    else console.warn('[init] 元素不存在:', sel);
  };

  on('#btn-scan', 'click', startScan);
  on('#btn-stop', 'click', stopScan);

  on('#btn-browse', 'click', () => {
    $('#modal-browse').classList.remove('hidden');
    const cur = normalizeRoot(($('#root-input').value || ''));
    browseDir(cur || state.roots[0] || defaultRoot());
  });
  on('#browse-up', 'click', () => {
    const p = state.currentBrowsePath;
    if (!p) return;
    const parent = p.replace(/[\\/][^\\/]+[\\/]?$/, '') || p;
    browseDir(parent.length <= 2 ? parent + sep() : parent);
  });
  on('#browse-choose', 'click', () => {
    const p = state.currentBrowsePath;
    if (p) addRoots(p);
    $('#root-input').value = '';
    closeModal('#modal-browse');
  });

  on('#btn-root-add', 'click', () => {
    if (addRoots($('#root-input').value)) $('#root-input').value = '';
  });
  on('#root-input', 'keydown', (e) => {
    if (e.key !== 'Enter') return;
    e.preventDefault();
    if (addRoots($('#root-input').value)) $('#root-input').value = '';
  });

  on('#filter-input', 'input', () => {
    state.pendingOffset = 0;
    renderPending();
  });
  on('#btn-more', 'click', () => {
    state.pendingOffset += PAGE_SIZE;
    renderPending();
  });
  on('#btn-confirm-all', 'click', confirmAll);

  // 设置页：识别参数
  on('#btn-params-save', 'click', saveParams);
  on('#btn-params-reset', 'click', resetParams);
  on('#btn-vectors-refresh', 'click', refreshVectors);

  // 设置页：存储管理
  on('#btn-storage-refresh', 'click', loadStorage);
  on('#btn-clean-cache', 'click', () => cleanStorage('cache'));
  on('#btn-clean-models', 'click', () => cleanStorage('models'));
  on('#btn-clean-all', 'click', () => cleanStorage('all'));
  on('#btn-sidecar-export', 'click', exportSidecar);
  on('#btn-reset-index', 'click', resetIndex);

  // 先确认后端连通，再加载数据
  (async () => {
    const ok = await connectBackend();
    if (ok) {
      await loadRoots();
      await refreshAll();
      pollStatus();
    }
  })();
}

/* 立即执行初始化：
   脚本位于 body 末尾，DOMContentLoaded 可能已触发过，
   因此判断 readyState 直接执行。 */
function bootstrap() {
  try {
    init();
  } catch (e) {
    console.error('[bootstrap]', e);
    setConnStatus('offline', '初始化失败：' + (e && e.message ? e.message : e));
  }
}

if (document.readyState === 'loading') {
  document.addEventListener('DOMContentLoaded', bootstrap);
} else {
  bootstrap();
}
