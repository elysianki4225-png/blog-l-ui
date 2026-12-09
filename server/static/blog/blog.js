/* 我的博客 —— 博客前台逻辑（无框架、无内存泄漏：单一状态对象 + 事件委托） */
'use strict';

const $ = (s, r) => (r || document).querySelector(s);
const $$ = (s, r) => Array.from((r || document).querySelectorAll(s));

/* ---------- 主题（亮 / 暗 / 跟随设备，见 shared/theme.js） ---------- */
const theme = window.ThemeEngine;

/* ---------- 状态 ---------- */
const state = {
  page: 1,
  perPage: 10,
  total: 0,
  loading: false,
  q: '',
  searchTimer: null,
  currentSlug: null,
};

const listView = $('#viewHome');
const readerView = $('#viewReader');
const grid = $('#postGrid');
const listStatus = $('#listStatus');
const loadMoreBtn = $('#loadMoreBtn');
const searchInput = $('#searchInput');
const searchClear = $('#searchClear');
const searchMeta = $('#searchMeta');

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
  if (!res.ok) {
    let msg = '请求失败（' + res.status + '）';
    try { const j = await res.json(); if (j && j.detail) msg = typeof j.detail === 'string' ? j.detail : msg; } catch (e) { /* 忽略 */ }
    throw new Error(msg);
  }
  return res.json();
}
let snackTimer = null;
function snack(msg) {
  const el = $('#snackbar');
  el.textContent = msg;
  el.classList.add('show');
  clearTimeout(snackTimer);
  snackTimer = setTimeout(() => el.classList.remove('show'), 3200);
}

/* ---------- 统计 ---------- */
function setText(id, value) { const el = document.getElementById(id); if (el) el.textContent = value; }
/* 站点信息 / 站长资料：接口里带上就用，取不到就保留内置默认 */
function applySiteInfo(s) {
  if (!s) return;
  if (s.site_title) {
    document.title = s.site_title;
    setText('brandName', s.site_title);
    setText('footSiteName', s.site_title);
    setText('heroTitle', s.site_title);
  }
  const author = s.author || {};
  const name = (author.name || '站长').trim() || '站长';
  setText('authorName', name);
  setText('authorBio', (author.bio || '').trim() || '记录值得记录的事，也记录不想忘记的人。');
  const avatar = (author.avatar || '').trim() || '/static/shared/avatar-placeholder.jpg';
  const img = document.getElementById('authorAvatar');
  if (img) img.alt = name + '的头像';
  if (img && img.getAttribute('src') !== avatar) {
    img.onerror = () => { img.onerror = null; img.src = '/static/shared/avatar-placeholder.jpg'; };
    img.src = avatar;
  }
}
async function loadStats() {
  try {
    const s = await api('/api/stats');
    setText('statTotal', fmtNum(s.total_visits));
    setText('statToday', fmtNum(s.today_visits));
    setText('statPosts', fmtNum(s.total_posts));
    applySiteInfo(s);
  } catch (e) { /* 统计失败不影响阅读 */ }
}

/* ---------- 文章列表 ---------- */
function postCardHTML(p) {
  return `
  <a class="post-card" href="#/post/${encodeURIComponent(p.slug)}" aria-label="${esc(p.title)}">
    <h2>${esc(p.title)}</h2>
    <p class="excerpt">${esc(p.excerpt || '')}</p>
    <div class="meta">
      <span>${icon('calendar', 'sm')}${esc(fmtDate(p.published_at))}</span>
      <span>${icon('clock', 'sm')}${esc(String(p.reading_time))} 分钟</span>
      <span>${icon('eye', 'sm')}${fmtNum(p.view_count)}</span>
    </div>
    <span class="go">${icon('chevronRight')}</span>
  </a>`;
}

async function loadPosts(reset) {
  if (state.loading) return;
  state.loading = true;
  if (reset) { state.page = 1; grid.innerHTML = ''; }
  loadMoreBtn.style.display = 'none';
  listStatus.textContent = state.page === 1 ? '' : '加载中…';

  // 骨架屏仅在首屏
  if (state.page === 1 && !grid.children.length) {
    grid.innerHTML = Array.from({ length: 6 }, () => '<div class="skeleton" style="height:150px;border-radius:28px"></div>').join('');
  }
  try {
    const data = await api(`/api/posts?page=${state.page}&per_page=${state.perPage}&q=${encodeURIComponent(state.q)}`);
    state.total = data.total;
    if (state.page === 1) grid.innerHTML = '';
    if (!data.items.length && state.page === 1) {
      grid.innerHTML = `<div class="empty-state" style="grid-column:1/-1">${icon(state.q ? 'search' : 'inbox', 'lg')}
        <h3>${state.q ? '没有找到相关文章' : '还没有发布文章'}</h3>
        <p>${state.q ? '换个关键词试试，支持标题与正文全文搜索' : '站长正在努力创作中'}</p></div>`;
    } else {
      grid.insertAdjacentHTML('beforeend', data.items.map(postCardHTML).join(''));
    }
    if (state.q) {
      searchMeta.textContent = `找到 ${fmtNum(data.total)} 篇与“${state.q}”相关的文章`;
    } else {
      searchMeta.textContent = '';
    }
    const shown = grid.querySelectorAll('.post-card').length;
    loadMoreBtn.style.display = shown < data.total ? 'inline-flex' : 'none';
    listStatus.textContent = data.total > 0 ? `已显示 ${fmtNum(shown)} / ${fmtNum(data.total)} 篇` : '';
  } catch (e) {
    listStatus.textContent = '';
    if (state.page === 1) grid.innerHTML = '';
    snack(e.message || '加载失败');
  } finally {
    state.loading = false;
  }
}

/* ---------- 阅读视图 ---------- */
async function openPost(slug) {
  listView.hidden = true;
  readerView.hidden = false;
  window.scrollTo(0, 0);
  $('#readerTitle').textContent = '加载中…';
  $('#readerBody').innerHTML = '<div class="skeleton" style="height:240px;border-radius:16px"></div>';
  $('#readerDate').textContent = '';
  $('#readerTime').textContent = '';
  $('#readerViews').textContent = '';
  try {
    const p = await api('/api/posts/' + encodeURIComponent(slug));
    state.currentSlug = slug;
    document.title = p.title + ' · 我的博客';
    $('#readerTitle').textContent = p.title;
    $('#readerDate').textContent = fmtDate(p.published_at);
    $('#readerTime').textContent = String(p.reading_time);
    $('#readerViews').textContent = fmtNum(p.view_count);
    // 内容由 md 渲染器安全输出（HTML 已转义，链接协议白名单）
    $('#readerBody').innerHTML = MyBlogMarkdown.renderMarkdown(p.content_md || '');
  } catch (e) {
    $('#readerBody').innerHTML = '';
    $('#readerTitle').textContent = '文章不可用';
    snack(e.message || '文章加载失败');
  }
}

function showHome() {
  readerView.hidden = true;
  listView.hidden = false;
  document.title = '我的博客';
  state.currentSlug = null;
  loadStats();
}

function route() {
  const hash = location.hash || '#/';
  const m = hash.match(/^#\/post\/([^/?#]+)/);
  if (m) {
    openPost(decodeURIComponent(m[1]));
  } else {
    showHome();
  }
}

/* ---------- 事件 ---------- */
searchInput.addEventListener('input', () => {
  clearTimeout(state.searchTimer);
  searchClear.style.display = searchInput.value ? 'inline-flex' : 'none';
  state.searchTimer = setTimeout(() => {
    state.q = searchInput.value.trim();
    loadPosts(true);
  }, 250);
});
searchClear.addEventListener('click', () => {
  searchInput.value = '';
  searchClear.style.display = 'none';
  state.q = '';
  loadPosts(true);
  searchInput.focus();
});
loadMoreBtn.addEventListener('click', () => { state.page += 1; loadPosts(false); });
$('#backBtn').addEventListener('click', () => { location.hash = '#/'; });
window.addEventListener('hashchange', route);

/* ---------- 启动 ---------- */
hydrateIcons(document);
if (theme && theme.init) theme.init(); // 主题由 shared/theme.js 自绘，这里只确保图标已就绪
loadStats();
route();
loadPosts(true);
setInterval(loadStats, 60000); // 每分钟静默刷新访问计数（单定时器，无泄漏）
