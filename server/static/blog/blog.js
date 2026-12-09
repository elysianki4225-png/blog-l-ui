/* 我的博客 —— 博客前台逻辑（无框架、无内存泄漏：单一状态对象 + 事件委托） */
'use strict';

const $ = (s, r) => (r || document).querySelector(s);
const $$ = (s, r) => Array.from((r || document).querySelectorAll(s));

/* ---------- 主题（亮 / 暗 / 跟随设备 + 配色，见 shared/theme.js） ---------- */
const theme = window.ThemeEngine;

/* ---------- 状态 ---------- */
const state = {
  page: 1,
  pages: 1,
  perPage: 10,
  total: 0,
  loading: false,
  q: '',
  searchTimer: null,
  currentSlug: null,
  siteTitle: '我的博客',
  authorName: '站长',
};

const DEFAULT_BIO = '记录值得记录的事，也记录不想忘记的人。';
const DEFAULT_AVATAR = '/static/shared/avatar-placeholder.jpg';

const listView = $('#viewHome');
const readerView = $('#viewReader');
const aboutView = $('#viewAbout');
const grid = $('#postGrid');
const listStatus = $('#listStatus');
const pager = $('#pager');
const pageNum = $('#pageNum');
const pagePrev = $('#pagePrev');
const pageNext = $('#pageNext');
const searchInput = $('#searchInput');
const searchClear = $('#searchClear');
const pageSub = $('#pageSub');
const views = [listView, readerView, aboutView];

/* ---------- 工具 ---------- */
function esc(s) { return String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c])); }
function fmtNum(n) { return Number(n || 0).toLocaleString('zh-CN'); }
function fmtDate(iso) {
  if (!iso) return '';
  const d = new Date(iso.replace(' ', 'T') + (iso.includes('Z') || iso.includes('+') ? '' : 'Z'));
  if (isNaN(d)) return iso.slice(0, 10);
  return d.toLocaleDateString('zh-CN', { year: 'numeric', month: 'long', day: 'numeric' });
}
async function api(path, options) {
  const res = await fetch(path, Object.assign({ credentials: 'same-origin' }, options));
  let body = null;
  try { body = await res.json(); } catch (e) { body = null; }
  if (!res.ok) {
    // 服务端要求人机验证（站点开了 Turnstile 入口验证 / 高频挑战）
    if (body && body.turnstile_required && window.TurnstileGate) {
      TurnstileGate.showGate({ siteKey: body.site_key }).then(() => location.reload());
      throw new Error('请先完成人机验证');
    }
    const msg = (body && typeof body.detail === 'string') ? body.detail : '请求失败（' + res.status + '）';
    throw new Error(msg);
  }
  return body;
}
let snackTimer = null;
function snack(msg) {
  const el = $('#snackbar');
  el.textContent = msg;
  el.classList.add('show');
  clearTimeout(snackTimer);
  snackTimer = setTimeout(() => el.classList.remove('show'), 3200);
}
function setText(id, value) { const el = document.getElementById(id); if (el) el.textContent = value; }
function setAllText(selector, value) { $$(selector).forEach((el) => { el.textContent = value; }); }
function showView(view) { views.forEach((v) => { v.hidden = v !== view; }); }

/* ---------- 站点信息 / 站长资料 ---------- */
function applySiteInfo(s) {
  if (!s) return;
  if (window.AvatarFrame) {
    AvatarFrame.applyAll(document, (s.author && s.author.frame) || 'none');
  }
  if (s.site_title) {
    state.siteTitle = s.site_title;
    // 只有首页才用站点名做标题；阅读页 / 关于页有自己的标题，别被 60s 轮询覆盖
    if (!listView.hidden) document.title = state.siteTitle;
    setAllText('[data-site-name]', s.site_title);
  }
  const author = s.author || {};
  state.authorName = (author.name || '站长').trim() || '站长';
  const bio = (author.bio || '').trim() || DEFAULT_BIO;
  setText('authorName', state.authorName);
  setText('authorBio', bio);
  setText('aboutName', state.authorName);
  setText('aboutBio', bio);
  const avatar = (author.avatar || '').trim() || DEFAULT_AVATAR;
  ['authorAvatar', 'aboutAvatar'].forEach((id) => {
    const img = document.getElementById(id);
    if (!img) return;
    img.alt = state.authorName + '的头像';
    if (img.getAttribute('src') !== avatar) {
      img.onerror = () => { img.onerror = null; img.src = DEFAULT_AVATAR; };
      img.src = avatar;
    }
  });
}
async function loadStats() {
  try {
    const s = await api('/api/stats');
    const totalText = fmtNum(s.total_visits);
    const todayText = fmtNum(s.today_visits);
    const postsText = fmtNum(s.total_posts);
    setText('statTotal', totalText);
    setText('statToday', todayText);
    setText('statPosts', postsText);
    setText('navPostCount', postsText);
    setText('aboutTotal', totalText);
    setText('aboutToday', todayText);
    setText('aboutPosts', postsText);
    applySiteInfo(s);
  } catch (e) { /* 统计失败不影响阅读 */ }
}

/* ---------- 文章列表 ---------- */
function postCardHTML(p) {
  return `
  <a class="post-card" href="#/post/${encodeURIComponent(p.slug)}" aria-label="${esc(p.title)}">
    ${p.cover_media_id ? `<img class="post-cover" src="/media/${encodeURIComponent(String(p.cover_media_id))}" alt="" loading="lazy">` : ''}
    <h2>${esc(p.title)}</h2>
    <p class="excerpt">${esc(p.excerpt || '')}</p>
    <div class="meta">
      <span>${icon('calendar', 'sm')}${esc(fmtDate(p.published_at))}</span>
      <span>${icon('clock', 'sm')}${esc(String(p.reading_time))} 分钟</span>
      <span>${icon('eye', 'sm')}${fmtNum(p.view_count)}</span>
    </div>
  </a>`;
}

async function loadPosts(page) {
  if (state.loading) return;
  state.loading = true;
  state.page = Math.max(1, Number(page) || 1);
  pager.hidden = true;
  listStatus.textContent = '';
  grid.innerHTML = Array.from({ length: 6 }, () => '<div class="skeleton" style="height:150px;border-radius:24px"></div>').join('');
  try {
    const data = await api(`/api/posts?page=${state.page}&per_page=${state.perPage}&q=${encodeURIComponent(state.q)}`);
    state.total = data.total;
    state.pages = Math.max(1, data.pages || 1);
    if (state.page > state.pages) { state.page = state.pages; state.loading = false; return loadPosts(state.page); }
    grid.innerHTML = '';
    if (!data.items.length) {
      grid.innerHTML = `<div class="empty-state">${icon(state.q ? 'search' : 'inbox', 'lg')}
        <h3>${state.q ? '没有找到相关文章' : '还没有发布文章'}</h3>
        <p>${state.q ? '换个关键词试试，支持标题与正文全文搜索' : '站长正在努力创作中'}</p></div>`;
    } else {
      grid.innerHTML = data.items.map(postCardHTML).join('');
    }
    pageSub.textContent = state.q
      ? `找到 ${fmtNum(data.total)} 篇与“${state.q}”相关的文章`
      : `共 ${fmtNum(data.total)} 篇文章`;
    pageNum.textContent = `${state.page} / ${state.pages}`;
    pager.hidden = state.pages <= 1;
    pagePrev.disabled = state.page <= 1;
    pageNext.disabled = state.page >= state.pages;
  } catch (e) {
    grid.innerHTML = '';
    pageSub.textContent = '加载失败';
    snack(e.message || '加载失败');
  } finally {
    state.loading = false;
  }
}

function goPage(next) {
  const target = Math.min(state.pages, Math.max(1, next));
  if (target === state.page) return;
  loadPosts(target);
  const top = grid.getBoundingClientRect().top + window.scrollY - 90;
  window.scrollTo({ top: Math.max(0, top), behavior: 'smooth' });
}

/* ---------- 阅读视图 ---------- */
async function openPost(slug) {
  showView(readerView);
  setActiveNav(null);
  window.scrollTo(0, 0);
  $('#readerTitle').textContent = '加载中…';
  $('#readerBody').innerHTML = '<div class="skeleton" style="height:240px;border-radius:16px"></div>';
  $('#readerDate').textContent = '';
  $('#readerTime').textContent = '';
  $('#readerViews').textContent = '';
  try {
    const p = await api('/api/posts/' + encodeURIComponent(slug));
    state.currentSlug = slug;
    document.title = p.title + ' · ' + state.siteTitle;
    $('#readerTitle').textContent = p.title;
    $('#readerDate').textContent = fmtDate(p.published_at);
    $('#readerTime').textContent = String(p.reading_time);
    $('#readerViews').textContent = fmtNum(p.view_count);
    // 封面（可选）
    const cover = $('#readerCover');
    const coverImg = $('#readerCoverImg');
    if (cover && coverImg) {
      if (p.cover_media_id) {
        coverImg.src = '/media/' + encodeURIComponent(String(p.cover_media_id));
        coverImg.alt = p.title;
        cover.hidden = false;
      } else {
        cover.hidden = true;
        coverImg.removeAttribute('src');
      }
    }
    // 内容由 md 渲染器安全输出（HTML 已转义，链接协议白名单）
    $('#readerBody').innerHTML = MyBlogMarkdown.renderMarkdown(p.content_md || '');
    applyPostCustom(p.post_css, p.post_js);
  } catch (e) {
    $('#readerBody').innerHTML = '';
    $('#readerTitle').textContent = '文章不可用';
    snack(e.message || '文章加载失败');
  }
}

/* 每篇文章的自定义 CSS / JS（CSS 自动限定在正文内；JS 只在管理员允许时存在） */
function postJsSandbox() {
  const deny = (what) => { throw new Error('文章自定义 JS 不允许访问 ' + what); };
  const denyFn = (what) => function () { deny(what); };
  const bind = (target, value) => (typeof value === 'function' ? value.bind(target) : value);
  const safeDocument = new Proxy(document, {
    get(t, k) {
      if (k === 'cookie') deny('cookie');
      if (k === 'defaultView') return safeWindow;
      return bind(t, Reflect.get(t, k));
    },
    set(t, k, v) {
      if (k === 'cookie') deny('cookie');
      return Reflect.set(t, k, v);
    },
  });
  const safeWindow = new Proxy(window, {
    get(t, k) {
      if (k === 'document') return safeDocument;
      if (k === 'localStorage' || k === 'sessionStorage' || k === 'indexedDB' || k === 'caches') deny(k);
      if (k === 'fetch' || k === 'XMLHttpRequest' || k === 'WebSocket' || k === 'EventSource') deny(k);
      if (k === 'open' || k === 'eval' || k === 'Function') deny(k);
      return bind(t, Reflect.get(t, k));
    },
    set(t, k, v) {
      if (k === 'location') deny('页面跳转');
      return Reflect.set(t, k, v);
    },
  });
  const safeLocation = new Proxy(window.location, {
    get(t, k) {
      if (k === 'assign' || k === 'replace' || k === 'reload') return () => deny('页面跳转');
      return bind(t, Reflect.get(t, k));
    },
    set() { deny('页面跳转'); return true; },
  });
  const safeNavigator = new Proxy(window.navigator, {
    get(t, k) {
      if (k === 'clipboard' || k === 'sendBeacon' || k === 'geolocation') deny(k);
      return bind(t, Reflect.get(t, k));
    },
  });
  return {
    window: safeWindow,
    location: safeLocation,
    navigator: safeNavigator,
    document: safeDocument,
    globalThis: safeWindow,
    self: safeWindow,
    top: safeWindow,
    parent: safeWindow,
    localStorage: { getItem: () => deny('localStorage'), setItem: () => deny('localStorage') },
    sessionStorage: { getItem: () => deny('sessionStorage'), setItem: () => deny('sessionStorage') },
    indexedDB: denyFn('indexedDB'),
    caches: denyFn('caches'),
    fetch: denyFn('网络请求'),
    XMLHttpRequest: denyFn('网络请求'),
    WebSocket: denyFn('网络请求'),
    EventSource: denyFn('网络请求'),
    cookieStore: denyFn('cookie'),
  };
}

function applyPostCustom(css, js) {
  let styleEl = document.getElementById('postCustomCss');
  if (!styleEl) {
    styleEl = document.createElement('style');
    styleEl.id = 'postCustomCss';
    document.head.appendChild(styleEl);
  }
  const clean = String(css || '').trim();
  // 用 CSS 嵌套把作者写的样式关在 #readerBody 里，避免影响整站
  styleEl.textContent = clean ? '#readerBody {\n' + clean + '\n}' : '';

  const old = document.getElementById('postCustomJs');
  if (old) old.remove();
  const code = String(js || '').trim();
  if (!code) return;
  // 双重保险：服务端已拦掉敏感 API，这里再把 cookie / 存储 / 网络请求的影子变量关死
  try {
    const box = postJsSandbox();
    const names = Object.keys(box);
    const runner = new Function(...names, '"use strict";\ntry {\n' + code + '\n} catch (e) { console.warn("[文章自定义 JS]", e); }');
    runner(...names.map((n) => box[n]));
  } catch (e) {
    console.warn('[文章自定义 JS]', e);
  }
}

function showHome() {
  applyPostCustom('', '');
  const homeCover = $('#readerCover');
  if (homeCover) homeCover.hidden = true;
  showView(listView);
  setActiveNav('navHome');
  document.title = state.siteTitle;
  state.currentSlug = null;
  loadStats();
}

function showAbout() {
  applyPostCustom('', '');
  const aboutCover = $('#readerCover');
  if (aboutCover) aboutCover.hidden = true;
  showView(aboutView);
  setActiveNav('navAbout');
  document.title = '关于 · ' + state.siteTitle;
  state.currentSlug = null;
  loadStats();
}

function route() {
  const hash = location.hash || '#/';
  const m = hash.match(/^#\/post\/([^/?#]+)/);
  if (m) openPost(decodeURIComponent(m[1]));
  else if (/^#\/about\/?$/.test(hash)) showAbout();
  else showHome();
}

/* ---------- 导航高亮 ---------- */
function setActiveNav(id) {
  $$('.side-nav .nav-item').forEach((el) => {
    const on = el.id === id;
    el.classList.toggle('active', on);
    if (on) el.setAttribute('aria-current', 'page');
    else el.removeAttribute('aria-current');
  });
}

/* ---------- 手机端侧栏抽屉 ---------- */
const mobileNavQuery = window.matchMedia ? window.matchMedia('(max-width: 1024px)') : null;
function isMobileNav() { return !!(mobileNavQuery && mobileNavQuery.matches); }
function drawerOpen() { return $('#sidebar').classList.contains('open'); }
function setDrawer(open) {
  const bar = $('#sidebar');
  const scrim = $('#navScrim');
  bar.classList.toggle('open', !!open);
  scrim.classList.toggle('open', !!open);
  $('#navOpen').setAttribute('aria-expanded', open ? 'true' : 'false');
  bar.setAttribute('aria-hidden', open || !isMobileNav() ? 'false' : 'true');
  document.body.classList.toggle('nav-open', !!open);
}
$('#navOpen').addEventListener('click', () => setDrawer(!drawerOpen()));
$('#navScrim').addEventListener('click', () => setDrawer(false));
document.addEventListener('keydown', (e) => {
  if (e.key === 'Escape' && drawerOpen()) { setDrawer(false); $('#navOpen').focus(); }
});
if (mobileNavQuery) {
  const onViewport = () => { if (!isMobileNav()) setDrawer(false); };
  if (mobileNavQuery.addEventListener) mobileNavQuery.addEventListener('change', onViewport);
  else if (mobileNavQuery.addListener) mobileNavQuery.addListener(onViewport);
}
if (isMobileNav()) setDrawer(false);

/* ---------- 导航按钮 ---------- */
$('#navHome').addEventListener('click', () => {
  setDrawer(false);
  if (location.hash && location.hash !== '#/') location.hash = '#/';
  else window.scrollTo({ top: 0, behavior: 'smooth' });
});
$('#navSearch').addEventListener('click', () => {
  setDrawer(false);
  if (location.hash && location.hash !== '#/') location.hash = '#/';
  setTimeout(() => {
    searchInput.scrollIntoView({ block: 'center', behavior: 'smooth' });
    searchInput.focus({ preventScroll: true });
  }, 60);
});
$('#navAbout').addEventListener('click', () => {
  setDrawer(false);
  if (location.hash !== '#/about') location.hash = '#/about';
});

/* ---------- 回到顶部 ---------- */
const toTop = $('#toTop');
let toTopTick = false;
window.addEventListener('scroll', () => {
  if (toTopTick) return;
  toTopTick = true;
  requestAnimationFrame(() => {
    toTop.hidden = window.scrollY < 360;
    toTopTick = false;
  });
}, { passive: true });
toTop.addEventListener('click', () => window.scrollTo({ top: 0, behavior: 'smooth' }));

/* ---------- 搜索 / 翻页 ---------- */
searchInput.addEventListener('input', () => {
  clearTimeout(state.searchTimer);
  searchClear.style.display = searchInput.value ? 'inline-flex' : 'none';
  state.searchTimer = setTimeout(() => {
    state.q = searchInput.value.trim();
    loadPosts(1);
  }, 250);
});
searchClear.addEventListener('click', () => {
  searchInput.value = '';
  searchClear.style.display = 'none';
  state.q = '';
  loadPosts(1);
  searchInput.focus();
});
pagePrev.addEventListener('click', () => goPage(state.page - 1));
pageNext.addEventListener('click', () => goPage(state.page + 1));
$('#backBtn').addEventListener('click', () => { location.hash = '#/'; });
window.addEventListener('hashchange', route);

/* ---------- 启动 ---------- */
async function boot() {
  // 站点开了「入口验证」且还没验证过 → 先弹出 Turnstile，过了再加载内容
  try {
    if (window.TurnstileGate) {
      const cfg = await TurnstileGate.config();
      if (cfg && cfg.enabled && cfg.blog_gate && !cfg.verified) {
        await TurnstileGate.showGate({ siteKey: cfg.site_key, passMinutes: cfg.pass_minutes });
      }
    }
  } catch (e) { /* 验证组件不可用时不阻塞阅读；服务端仍会兜底 */ }
  loadStats();
  route();
  loadPosts(1);
  setInterval(loadStats, 60000); // 每分钟静默刷新访问计数（单定时器，无泄漏）
}

hydrateIcons(document);
if (theme && theme.init) theme.init(); // 主题由 shared/theme.js 自绘，这里只确保图标已就绪
setText('footYear', String(new Date().getFullYear()));
boot();
