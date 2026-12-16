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
  tag: '',
  searchTimer: null,
  currentSlug: null,
  siteTitle: '我的博客',
  authorName: '晚风写信',
  authorAvatar: '/static/shared/avatar-placeholder.jpg',
  authorFrame: { id: 'none', css: '' },
};

const DEFAULT_NAME = '晚风写信';
const DEFAULT_BIO = '把日子写成一封长信，等风来替你翻页。';
let announcementDismissed = false;
let announcementSeen = '';
const DEFAULT_AVATAR = '/static/shared/avatar-placeholder.jpg';

/* 前台部署到 Cloudflare Pages 等静态托管时，index.html 会用
   window.MYBLOG_API_BASE 指定后端地址；在本站直接访问时它是空的，
   所有请求仍然走相对路径，行为和以前完全一样。 */
const API_BASE = String(window.MYBLOG_API_BASE || '').replace(/\/+$/, '');
function apiURL(path) { return API_BASE ? API_BASE + path : path; }
function mediaURL(id) { return apiURL('/media/' + encodeURIComponent(String(id))); }
function commentThumbURL(id) { return mediaURL(id) + '?thumb=1'; }

// 仅累计页面处于前台时的停留片段；每 30 秒分段上报，离页/切后台也会尽力提交。
// 仅保存页面路径与停留秒数；搜索词和 URL 查询参数不上传。
const visitActivity = (() => {
  let currentPath = '';
  let startedAt = 0;
  let timer = 0;
  function randomId() {
    try {
      if (window.crypto && window.crypto.getRandomValues) {
        const bytes = new Uint8Array(16);
        window.crypto.getRandomValues(bytes);
        return Array.from(bytes, b => b.toString(16).padStart(2, '0')).join('');
      }
    } catch (_) { /* fall through; this ID only deduplicates telemetry writes */ }
    // 仅用于 Beacon 去重，不作认证令牌；兼容没有 Web Crypto 的旧浏览器。
    return Array.from({ length: 32 }, () => Math.floor(Math.random() * 16).toString(16)).join('');
  }
  function flush(allowHidden = false) {
    if (!startedAt || (document.hidden && !allowHidden)) return;
    const duration = Math.min(3600, Math.floor((Date.now() - startedAt) / 1000));
    startedAt = document.hidden ? 0 : Date.now();
    if (!currentPath || duration < 1) return;
    const payload = JSON.stringify({
      event_id: randomId(), path: currentPath, duration_seconds: duration
    });
    const url = apiURL('/api/visit/activity');
    try {
      const body = new Blob([payload], { type: 'text/plain;charset=UTF-8' });
      if (!navigator.sendBeacon || !navigator.sendBeacon(url, body)) {
        fetch(url, { method: 'POST', body, keepalive: true, credentials: 'same-origin' }).catch(() => {});
      }
    } catch (_) { /* 记录失败不影响阅读 */ }
  }
  function setPath(path) {
    path = String(path || '/').slice(0, 200);
    if (path === currentPath) return;
    flush();
    currentPath = path;
    startedAt = document.hidden ? 0 : Date.now();
    if (!timer) timer = window.setInterval(flush, 30000);
  }
  document.addEventListener('visibilitychange', () => {
    if (document.hidden) flush(true);
    else if (currentPath) startedAt = Date.now();
  });
  window.addEventListener('pagehide', () => flush(true));
  window.addEventListener('pageshow', () => {
    if (!document.hidden && currentPath) startedAt = Date.now();
  });
  return { setPath };
})();
// 导出到 Cloudflare Pages 时正文里的 /media/… 也要指回后端；站内 API_BASE 为空，原文不变。
function absoluteMediaInHtml(html) {
  if (!API_BASE) return html;
  return String(html).replace(/(\s(?:src|href)=["'])\/media\//gi, (_, attr) => attr + API_BASE + '/media/');
}

const listView = $('#viewHome');
const readerView = $('#viewReader');
const aboutView = $('#viewAbout');
const grid = $('#postGrid');
const listStatus = $('#listStatus');
const pager = $('#pager');
const pageNum = $('#pageNum');
const pagePrev = $('#pagePrev');
const pageNext = $('#pageNext');
const pagerPages = $('#pagerPages');
const pageJump = $('#pageJump');
const tagBar = $('#tagBar');
const tagScroll = $('#tagScroll');
const readerTags = $('#readerTags');
const searchInput = $('#searchInput');
const searchClear = $('#searchClear');
const pageSub = $('#pageSub');
const albumView = $('#viewAlbum');
const commentsView = $('#viewComments');
const friendsView = $('#viewFriends');
const views = [listView, readerView, aboutView, friendsView, albumView, commentsView];

/* ---------- 工具 ---------- */
function esc(s) { return String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c])); }
function safeDecode(v) { try { return decodeURIComponent(v); } catch (e) { return v; } }
function fmtNum(n) { return Number(n || 0).toLocaleString('zh-CN'); }
function parseISODate(iso) {
  const s = String(iso || '').trim().replace(' ', 'T');
  if (!s) return null;
  // 只有日期时按本地日期处理，避免 UTC 偏移把日期差一天；带时间的按自带时区解析（没写时区就当 UTC）
  if (/^\d{4}-\d{2}-\d{2}$/.test(s)) return new Date(s + 'T00:00:00');
  return new Date(/(?:Z|[+-]\d{2}:?\d{2})$/i.test(s) ? s : s + 'Z');
}
function fmtDate(iso) {
  if (!iso) return '';
  const d = parseISODate(iso);
  if (!d || isNaN(d)) return String(iso).slice(0, 10);
  return d.toLocaleDateString('zh-CN', { year: 'numeric', month: 'long', day: 'numeric' });
}
const HTTP_HINT = {
  0: '网络好像断了，检查一下连接再试',
  400: '请求的内容有点问题，刷新后再试一次',
  401: '需要登录后才能操作',
  403: '这个操作没有权限，或者来源被拦截了',
  404: '找不到这个内容，可能已经被删除了',
  413: '文件太大了，换个小一点的',
  422: '填写的内容格式不对',
  429: '操作太频繁，等一会儿再试',
  500: '服务器出了点问题，稍后再试',
  502: '服务器暂时连不上，稍后再试',
  503: '服务正在重启，稍等几秒再刷新',
};
async function api(path, options) {
  let res;
  try {
    res = await fetch(apiURL(path), Object.assign({ credentials: API_BASE ? 'omit' : 'same-origin' }, options));
  } catch (e) {
    if (e && e.name === 'AbortError') throw e;
    throw new Error(HTTP_HINT[0]);
  }
  let body = null;
  try { body = await res.json(); } catch (e) { body = null; }
  if (!res.ok) {
    // 服务端要求人机验证（站点开了 Turnstile 入口验证 / 高频挑战）
    if (body && body.turnstile_required && window.TurnstileGate) {
      // 多个接口同时 403 时只保留一个验证弹层，别重复渲染 widget / 重复 reload。
      if (!TurnstileGate.isOpen()) {
        TurnstileGate.showGate({ siteKey: body.site_key }).then(() => location.reload());
      }
      throw new Error('请先完成人机验证');
    }
    const msg = (body && typeof body.detail === 'string' && body.detail.trim())
      ? body.detail
      : (HTTP_HINT[res.status] || '请求没有成功，稍后再试');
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
function animateReaderBody() {
  const body = $('#readerBody');
  if (!body) return;
  // 超长文章直接跳过整块入场动画：几万个节点的 opacity / transform 动画
  // 会把主线程和合成器一起拖慢，首屏反而不如直接显示。
  if (body.childElementCount > 1200) return;
  body.classList.remove('reader-body-enter');
  void body.offsetWidth;
  body.classList.add('reader-body-enter');
  // 用属性而不是 addEventListener：快速连续打开文章时，上一次动画可能被
  // innerHTML 替换打断，once 监听器永远等不到 animationend，就会一个个堆积。
  body.onanimationend = () => {
    body.classList.remove('reader-body-enter');
    body.onanimationend = null;
  };
}

/* ---------- 关于页补充信息 ---------- */
function applyAboutProfile(about) {
  const box = $('#aboutExtra');
  if (!box) return;
  const data = about && typeof about === 'object' ? about : {};
  const longBio = String(data.bio || '').trim();
  const email = String(data.email || '').trim();
  const website = String(data.website || '').trim();
  const hasSafeWebsite = /^https?:[/][/]/i.test(website);

  const longEl = $('#aboutLongBio');
  if (longEl) {
    longEl.textContent = longBio;
    longEl.hidden = !longBio;
  }
  const links = $('#aboutLinks');
  if (links) {
    links.innerHTML = '';
    const addLink = (label, href, external) => {
      const a = document.createElement('a');
      a.className = 'about-link';
      a.href = href;
      a.textContent = label;
      if (external) {
        a.target = '_blank';
        a.rel = 'noopener noreferrer';
      }
      links.appendChild(a);
    };
    if (email) addLink('写邮件', 'mailto:' + email, false);
    if (hasSafeWebsite) addLink('个人网站', website, true);
    const social = Array.isArray(data.social) ? data.social : [];
    social.forEach((item) => {
      const label = String((item && item.label) || '').trim();
      const href = String((item && item.url) || '').trim();
      if (label && /^https?:[/][/]/i.test(href)) addLink(label, href, true);
    });
    links.hidden = !links.childElementCount;
  }
  box.hidden = !(longBio || (links && !links.hidden));
}

/* ---------- 友链 ---------- */
let friendSignature = '';
let friendsPageReq = 0;
function renderFriends(items) {
  const list = $('#friendList');
  const nav = $('#navFriends');
  const empty = $('#friendsEmpty');
  if (!list) return;
  const rows = Array.isArray(items) ? items : [];
  const sig = JSON.stringify(rows.map((f) => [f.id, f.name, f.url, f.description, f.avatar]));
  if (sig === friendSignature) return;
  friendSignature = sig;
  list.innerHTML = '';
  let rendered = 0;
  rows.forEach((f) => {
    const url = String(f.url || '');
    if (!/^https?:[/][/]/i.test(url)) return;
    const a = document.createElement('a');
    a.className = 'friend-item';
    a.href = url;
    a.target = '_blank';
    a.rel = 'noopener noreferrer';
    const avatar = document.createElement('span');
    avatar.className = 'friend-avatar';
    const raw = String(f.avatar || '');
    const mediaMatch = raw.match(/^[/]media[/](\d+)(?:[?#].*)?$/);
    const src = mediaMatch ? mediaURL(mediaMatch[1]) : raw;
    if (src && (/^https?:[/][/]/i.test(src) || src.startsWith('/'))) {
      const img = document.createElement('img');
      img.alt = '';
      img.loading = 'lazy';
      img.decoding = 'async';
      img.referrerPolicy = 'no-referrer';
      img.width = 36;
      img.height = 36;
      img.src = src;
      img.onerror = () => {
        img.remove();
        avatar.textContent = String(f.name || '友').trim().slice(0, 1);
      };
      avatar.appendChild(img);
    } else {
      avatar.textContent = String(f.name || '友').trim().slice(0, 1);
    }
    const info = document.createElement('span');
    info.className = 'friend-info';
    const name = document.createElement('b');
    name.textContent = f.name || '友链';
    info.appendChild(name);
    if (f.description) {
      const desc = document.createElement('small');
      desc.textContent = f.description;
      info.appendChild(desc);
    }
    a.append(avatar, info);
    list.appendChild(a);
    rendered += 1;
  });
  if (nav) nav.hidden = !rendered;
  if (empty) empty.hidden = !!rendered;
}

async function loadFriendsPage() {
  // 侧栏首屏只带 12 条友链；独立页面进入时再取一次公开列表（最多 60 条）。
  const seq = ++friendsPageReq;
  try {
    const d = await api('/api/friends');
    if (seq !== friendsPageReq) return;
    if (d && Array.isArray(d.items)) renderFriends(d.items);
  } catch (e) {
    // 拉取失败时保留侧栏首屏已有的友链，不把页面变成错误页。
  }
}

/* ---------- 相册 ---------- */
const albumState = { page: 1, pages: 1, total: 0, items: [], loaded: false, loading: false, req: 0, albumId: null, albums: [], totalAll: 0 };

function albumThumbURL(item) {
  return item && item.thumb_url ? apiURL(item.thumb_url) : '';
}

function renderAlbumFilters(albums, totalAll) {
  const box = $('#albumFilters');
  if (!box) return;
  const rows = Array.isArray(albums) ? albums : [];
  albumState.albums = rows;
  if (totalAll != null && Number.isFinite(Number(totalAll))) albumState.totalAll = Number(totalAll);
  if (albumState.albumId != null && !rows.some((a) => Number(a.id) === Number(albumState.albumId))) {
    albumState.albumId = null;
    albumState.loaded = false;
  }
  const descEl = $('#albumGroupDesc');
  const activeAlbum = rows.find((a) => Number(a.id) === Number(albumState.albumId))
    || (rows.length === 1 ? rows[0] : null);
  if (descEl) {
    const desc = activeAlbum && activeAlbum.description ? String(activeAlbum.description) : '';
    descEl.textContent = desc;
    descEl.hidden = !desc;
  }
  if (rows.length <= 1) { box.hidden = true; box.innerHTML = ''; return; }
  box.innerHTML = '';
  const chip = (id, name, count) => {
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'album-filter' + (String(albumState.albumId ?? '') === String(id ?? '') ? ' active' : '');
    btn.dataset.albumFilter = id == null ? '' : String(id);
    btn.setAttribute('aria-pressed', String(albumState.albumId ?? '') === String(id ?? '') ? 'true' : 'false');
    btn.textContent = name;
    if (count != null) {
      const n = document.createElement('span');
      n.textContent = String(count);
      btn.appendChild(n);
    }
    return btn;
  };
  // 同一张照片可以出现在多个分组里，所以「全部」要用真实照片数，不能把各组数量相加。
  const total = albumState.totalAll || rows.reduce((sum, a) => sum + Number(a.count || 0), 0);
  box.appendChild(chip(null, '全部', total));
  rows.forEach((a) => box.appendChild(chip(a.id, a.name || '相册', a.count)));
  box.hidden = false;
}

function selectAlbumFilter(id) {
  const next = id == null || id === '' ? null : Number(id);
  if (Number(albumState.albumId ?? -1) === Number(next ?? -1)) return;
  albumState.albumId = next;
  albumState.loaded = false;
  albumState.loading = false;
  albumState.req += 1;
  renderAlbumFilters(albumState.albums);
  loadAlbumPage(1, false);
}

function albumCard(item) {
  const btn = document.createElement('button');
  btn.type = 'button';
  btn.className = 'album-item';
  btn.dataset.albumId = String(item.id);
  const img = document.createElement('img');
  // 说明文字由下方 .album-cap 提供；有 caption 时不再让 img.alt 重复一遍。
  img.alt = item.caption ? '' : '相册照片';
  img.loading = 'lazy';
  img.decoding = 'async';
  img.width = 480;
  img.height = 360;
  img.src = albumThumbURL(item);
  img.onerror = () => {
    img.onerror = null;
    img.src = mediaURL(item.media_id);
  };
  const photo = document.createElement('span');
  photo.className = 'album-photo';
  photo.appendChild(img);
  const cap = document.createElement('span');
  cap.className = 'album-cap';
  cap.textContent = item.caption || '';
  cap.hidden = !item.caption;
  btn.append(photo, cap);
  return btn;
}

function renderAlbumItems(items, append) {
  const gridEl = $('#albumGrid');
  if (!gridEl) return;
  if (!append) gridEl.innerHTML = '';
  items.forEach((item) => gridEl.appendChild(albumCard(item)));
  const sub = $('#albumSub');
  if (sub) sub.textContent = albumState.total ? `共 ${fmtNum(albumState.total)} 张照片` : '相册还是空的';
  const more = $('#albumMoreBtn');
  if (more) more.hidden = albumState.page >= albumState.pages;
  const status = $('#albumStatus');
  if (status) {
    status.textContent = albumState.total ? '' : '还没有照片，管理员可以在后台「相册」里上传。';
    status.hidden = !!albumState.total;
  }
}

async function loadAlbumPage(page, append) {
  if (albumState.loading) return;
  const target = Math.max(1, Number(page) || 1);
  albumState.loading = true;
  const seq = ++albumState.req;
  const status = $('#albumStatus');
  if (status && !append) { status.hidden = false; status.textContent = '正在加载照片…'; }
  try {
    const albumParam = albumState.albumId ? `&album_id=${albumState.albumId}` : '';
    const d = await api(`/api/album?page=${target}&per_page=24${albumParam}`);
    if (seq !== albumState.req) return;
    const items = Array.isArray(d.items) ? d.items : [];
    albumState.page = Number(d.page) || target;
    albumState.pages = Math.max(1, Number(d.pages) || 1);
    albumState.total = Number(d.total) || 0;
    albumState.items = append ? albumState.items.concat(items) : items;
    albumState.loaded = true;
    renderAlbumItems(items, append);
  } catch (e) {
    if (seq === albumState.req && status) {
      status.hidden = false;
      status.textContent = e.message || '相册加载失败，刷新后再试。';
    }
  } finally {
    if (seq === albumState.req) albumState.loading = false;
  }
}

function showAlbum() {
  closeCommentGallery();
  if (postAbort) { postAbort.abort(); postAbort = null; }
  applyPostCustom('', '');
  releaseReader();
  showView(albumView);
  setActiveNav('navAlbum');
  document.title = '相册 · ' + state.siteTitle;
  state.currentSlug = null;
  loadStats();
  if (!albumState.loaded) loadAlbumPage(1, false);
  window.scrollTo({ top: 0, behavior: 'smooth' });
}

function openAlbumLightbox(item) {
  const box = $('#albumLightbox');
  const img = $('#albumLightboxImg');
  const caption = $('#albumLightboxCaption');
  if (!box || !img || !item) return;
  img.src = mediaURL(item.media_id);
  img.alt = item.caption || '相册照片';
  if (caption) {
    caption.textContent = item.caption || '';
    caption.hidden = !item.caption;
  }
  box.hidden = false;
  document.body.classList.add('album-lightbox-open');
  const close = $('#albumLightboxClose');
  if (close) close.focus({ preventScroll: true });
}

function closeAlbumLightbox() {
  const box = $('#albumLightbox');
  const img = $('#albumLightboxImg');
  if (!box || box.hidden) return;
  box.hidden = true;
  if (img) img.removeAttribute('src');
  document.body.classList.remove('album-lightbox-open');
}

/* ---------- 站点信息 / 管理员资料 ---------- */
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
  const previousAuthorName = state.authorName;
  const previousAuthorAvatar = state.authorAvatar;
  const previousAuthorFrame = JSON.stringify(state.authorFrame);
  state.authorName = (author.name || DEFAULT_NAME).trim() || DEFAULT_NAME;
  state.authorFrame = author.frame || { id: 'none', css: '' };
  const bio = (author.bio || '').trim() || DEFAULT_BIO;
  setText('authorName', state.authorName);
  setText('authorBio', bio);
  setText('aboutName', state.authorName);
  setText('aboutBio', bio);
  const gender = (author.gender_label || '').trim();
  ['authorGender', 'aboutGender'].forEach((id) => {
    const el = document.getElementById(id);
    if (!el) return;
    el.textContent = gender;
    el.hidden = !gender;
  });
  const avatarRaw = (author.avatar || '').trim() || DEFAULT_AVATAR;
  // 静态托管（Cloudflare Pages）时，头像在后端 /media，必须换成 API 地址
  const mediaMatch = avatarRaw.match(/^\/media\/(\d+)(?:[?#].*)?$/);
  const avatar = mediaMatch ? mediaURL(mediaMatch[1]) : avatarRaw;
  state.authorAvatar = avatar;
  ['authorAvatar', 'aboutAvatar'].forEach((id) => {
    const img = document.getElementById(id);
    if (!img) return;
    img.alt = state.authorName + '的头像';
    if (img.getAttribute('src') !== avatar) {
      img.onerror = () => { img.onerror = null; img.src = DEFAULT_AVATAR; };
      img.src = avatar;
    }
  });
  if (commentBoardState.items.length && (
    previousAuthorName !== state.authorName
    || previousAuthorAvatar !== state.authorAvatar
    || previousAuthorFrame !== JSON.stringify(state.authorFrame)
  )) renderCommentBoard();
  applyAboutProfile(author.about);
  if (Array.isArray(s.friends)) renderFriends(s.friends);
  if (Array.isArray(s.albums)) renderAlbumFilters(s.albums, s.album && s.album.count);
  // 侧栏「最近照片」已移除；相册入口仍按照片数/分组数显示。
  const navAlbum = $('#navAlbum');
  if (navAlbum) {
    const count = Number((s.album && s.album.count) || 0);
    navAlbum.hidden = !(count > 0 || (Array.isArray(s.albums) && s.albums.length > 0));
  }
  applyAnnouncement(s.announcement);
}

/* 首页公告：管理员在后台开关；关闭时不往页面里放任何节点。
   SSR 开启时服务端已经渲染好公告条，这里复用并补上关闭事件；
   静态托管（没有 SSR）时按接口返回值现建。 */
let announcementBox = null;

function ensureAnnouncementBox() {
  if (!announcementBox || !document.documentElement.contains(announcementBox)) {
    announcementBox = $('#announcement');
  }
  if (!announcementBox) {
    const home = $('#viewHome');
    if (!home) return null;
    const box = document.createElement('div');
    box.className = 'announcement glass';
    box.id = 'announcement';
    box.setAttribute('role', 'status');
    box.setAttribute('aria-label', '站点公告');
    box.innerHTML = `
      <span class="announcement-icon" data-icon="megaphone"></span>
      <div class="announcement-body">
        <b class="announcement-label">公告</b>
        <p class="announcement-text" id="announcementText"></p>
      </div>
      <button type="button" class="icon-btn small announcement-close" id="announcementClose" aria-label="关闭公告"><span data-icon="close" data-icon-class="sm"></span></button>`;
    const search = home.querySelector('.search-wrap');
    home.insertBefore(box, search || home.firstElementChild);
    announcementBox = box;
    if (window.hydrateIcons) hydrateIcons(box);
  }
  const close = announcementBox.querySelector('#announcementClose');
  if (close && close.dataset.bound !== '1') {
    close.dataset.bound = '1';
    close.addEventListener('click', () => {
      announcementDismissed = true;
      if (announcementBox) announcementBox.hidden = true;
    });
  }
  return { box: announcementBox, textEl: $('#announcementText') };
}

function applyAnnouncement(a) {
  const text = a && a.enabled ? String(a.text || '').trim() : '';
  if (!text) {
    if (announcementBox) { announcementBox.remove(); announcementBox = null; }
    const leftover = $('#announcement');
    if (leftover) leftover.remove();
    announcementSeen = '';
    announcementDismissed = false;
    return;
  }
  if (text !== announcementSeen) {
    announcementSeen = text;
    announcementDismissed = false;
  }
  const parts = ensureAnnouncementBox();
  if (!parts || !parts.textEl) return;
  parts.textEl.textContent = text;
  parts.box.hidden = announcementDismissed;
}
let statsAt = 0;
let statsPending = null;
function loadStats(force) {
  // 页面启动、切页、每分钟轮询都会来要一次；30 秒内复用结果，同时只留一个在飞
  if (!force && Date.now() - statsAt < 30000) return Promise.resolve();
  if (statsPending) return statsPending;
  statsPending = (async () => {
  try {
    const s = await api('/api/stats');
    statsAt = Date.now();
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
  } catch (e) { /* 统计失败不影响阅读 */ } finally { statsPending = null; }
  })();
  return statsPending;
}

/* ---------- 文章列表 ---------- */
function postCardHTML(p) {
  return `
  <a class="post-card" href="#/post/${encodeURIComponent(p.slug)}" aria-label="${esc(p.title)}">
    ${p.cover_media_id ? `<img class="post-cover" src="${mediaURL(p.cover_media_id)}" alt="" loading="lazy">` : ''}
    <h2>${p.pinned ? `<span class="pin-badge">${icon('flag', 'sm')}置顶</span>` : ''}${esc(p.title)}</h2>
    <p class="excerpt">${esc(p.excerpt || '')}</p>
    <div class="meta">
      <span>${icon('calendar', 'sm')}${esc(fmtDate(p.published_at))}</span>
      <span>${icon('clock', 'sm')}${esc(String(p.reading_time))} 分钟</span>
      <span>${icon('eye', 'sm')}${fmtNum(p.view_count)}</span>
    </div>
  </a>`;
}

/* 列表请求：同一时刻只保留最后一个请求（旧的直接中止），
   并把结果放进小缓存，来回翻页 / 重复搜索时不用再等网络。 */
const listCache = new Map();
let postsAbort = null;
let postsSeq = 0;

function renderList(data) {
  state.total = data.total;
  state.pages = Math.max(1, data.pages || 1);
  if (!data.items.length) {
    const filtered = state.q || state.tag;
    const title = state.q ? '没有找到相关文章' : state.tag ? `「${esc(state.tag)}」下还没有文章` : '还没有发布文章';
    const desc = state.q ? '换个关键词试试，标题、正文和标签都能搜' : state.tag ? '换一个标签，或者看看全部文章' : '第一篇文章还在路上';
    grid.innerHTML = `<div class="empty-state">${icon(state.q ? 'search' : state.tag ? 'tag' : 'inbox', 'lg')}
      <h3>${title}</h3>
      <p>${desc}</p>
      ${filtered ? '<button class="btn btn-outlined btn-sm empty-reset" type="button" data-clear-filter>看看全部文章</button>' : ''}</div>`;
  } else {
    grid.innerHTML = data.items.map(postCardHTML).join('');
  }
  pageSub.textContent = state.q
    ? (state.tag ? `「${state.tag}」里找到 ${fmtNum(data.total)} 篇与“${state.q}”相关的文章` : `找到 ${fmtNum(data.total)} 篇与“${state.q}”相关的文章`)
    : state.tag ? `「${state.tag}」下共 ${fmtNum(data.total)} 篇文章` : `共 ${fmtNum(data.total)} 篇文章`;
  renderPager();
}

async function loadPosts(page, options) {
  const opts = options || {};
  state.page = Math.max(1, Number(page) || 1);
  const key = state.page + '|' + state.q + '|' + state.tag;
  if (!opts.force && listCache.has(key)) {
    // 命中缓存也要取消在飞的旧请求，否则晚到的旧结果会盖掉刚渲染的列表
    if (postsAbort) { postsAbort.abort(); postsAbort = null; }
    postsSeq++;
    listStatus.textContent = '';
    renderList(listCache.get(key));
    return;
  }
  if (postsAbort) postsAbort.abort();
  const ctrl = new AbortController();
  postsAbort = ctrl;
  const seq = ++postsSeq;
  pager.hidden = true;
  listStatus.textContent = '';
  grid.innerHTML = Array.from({ length: 6 }, () => '<div class="skeleton" style="height:150px;border-radius:24px"></div>').join('');
  try {
    const data = await api(`/api/posts?page=${state.page}&per_page=${state.perPage}&q=${encodeURIComponent(state.q)}&tag=${encodeURIComponent(state.tag)}`, { signal: ctrl.signal });
    if (seq !== postsSeq) return; // 已经有更新的请求，丢弃这次结果
    if (state.page > Math.max(1, data.pages || 1)) {
      state.page = Math.max(1, data.pages || 1);
      return loadPosts(state.page, { force: true });
    }
    if (listCache.size > 24) listCache.clear();
    listCache.set(key, data);
    renderList(data);
  } catch (e) {
    if (e && e.name === 'AbortError') return;
    if (seq !== postsSeq) return;
    grid.innerHTML = '';
    pageSub.textContent = '加载失败';
    listStatus.innerHTML = `<span>${esc(e.message || '加载失败')}</span> <button class="link-btn" type="button" id="retryPosts">重试</button>`;
    $('#retryPosts')?.addEventListener('click', () => loadPosts(state.page, { force: true }));
  } finally {
    if (seq === postsSeq) postsAbort = null;
  }
}

function pageList(current, total) {
  const out = [];
  if (total <= 7) {
    for (let i = 1; i <= total; i++) out.push(i);
    return out;
  }
  out.push(1);
  const start = Math.max(2, current - 1);
  const end = Math.min(total - 1, current + 1);
  if (start > 2) out.push('…');
  for (let i = start; i <= end; i++) out.push(i);
  if (end < total - 1) out.push('…');
  out.push(total);
  return out;
}

function renderPager() {
  if (pagerPages) {
    pagerPages.innerHTML = pageList(state.page, state.pages).map((it) => it === '…'
      ? '<span class="pager-gap" aria-hidden="true">…</span>'
      : `<button type="button" class="pager-page${it === state.page ? ' active' : ''}" data-page="${it}"${it === state.page ? ' aria-current="page"' : ''}>${it}</button>`).join('');
  }
  if (pageNum) pageNum.textContent = `${state.page} / ${state.pages}`;
  if (pageJump) {
    pageJump.max = String(state.pages);
    pageJump.placeholder = String(state.page);
    pageJump.value = '';
  }
  pager.hidden = state.pages <= 1;
  pagePrev.disabled = state.page <= 1;
  pageNext.disabled = state.page >= state.pages;
}

function goPage(next, opts) {
  const target = Math.min(state.pages, Math.max(1, next));
  if (target === state.page) return;
  loadPosts(target);
  if (!(opts && opts.silent)) {
    try {
      const base = state.tag ? '#/tag/' + encodeURIComponent(state.tag) + '/page/' : '#/page/';
      history.replaceState(null, '', base + target);
    } catch (e) { /* ignore */ }
    const top = grid.getBoundingClientRect().top + window.scrollY - 90;
    window.scrollTo({ top: Math.max(0, top), behavior: 'smooth' });
  }
  visitActivity.setPath(state.q ? '/search' : state.tag ? '/tag/' + encodeURIComponent(state.tag) : (target > 1 ? '/page/' + target : '/'));
}

/* ---------- 阅读视图 ---------- */
let postAbort = null;
async function openPost(slug) {
  // 快速连点时只认最后一次：旧请求直接中止，避免晚到的内容盖掉新文章
  closeCommentGallery();
  if (postAbort) postAbort.abort();
  const ctrl = new AbortController();
  postAbort = ctrl;
  showView(readerView);
  setActiveNav(null);
  // 先撤掉上一篇的自定义 CSS / JS，避免加载失败或切换文章时残留在页面上
  applyPostCustom('', '');
  releaseReader();
  window.scrollTo(0, 0);
  $('#readerTitle').textContent = '加载中…';
  $('#readerBody').innerHTML = '<div class="skeleton" style="height:240px;border-radius:16px"></div>';
  $('#readerDate').textContent = '';
  $('#readerTime').textContent = '';
  $('#readerViews').textContent = '';
  renderReaderTags([]);
  try {
    const p = await api('/api/posts/' + encodeURIComponent(slug), { signal: ctrl.signal });
    if (ctrl.signal.aborted) return;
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
        coverImg.src = mediaURL(p.cover_media_id);
        coverImg.alt = p.title;
        cover.hidden = false;
      } else {
        cover.hidden = true;
        coverImg.removeAttribute('src');
      }
    }
    // 内容由 md 渲染器安全输出（HTML 已转义，链接协议白名单）
    renderReaderTags(p.tags || []);
    $('#readerBody').innerHTML = absoluteMediaInHtml(MyBlogMarkdown.renderMarkdown(p.content_md || ''));
    animateReaderBody();
    applyPostCustom(p.post_css, p.post_js);
  } catch (e) {
    if (e && e.name === 'AbortError') return;
    $('#readerBody').innerHTML = `<div class="reader-error">${icon('alert', 'lg')}
      <h3>这篇文章没能打开</h3>
      <p>${esc(e.message || '网络好像断了，检查一下连接再试')}</p>
      <div class="reader-error-actions">
        <button class="btn btn-filled btn-sm" type="button" id="retryPost">重新加载</button>
        <a class="btn btn-text btn-sm" href="#/">回到首页</a>
      </div></div>`;
    animateReaderBody();
    $('#readerTitle').textContent = '文章不可用';
    $('#retryPost')?.addEventListener('click', () => openPost(slug), { once: true });
    snack(e.message || '文章加载失败');
  } finally {
    if (postAbort === ctrl) postAbort = null;
  }
}

function renderReaderTags(tags) {
  if (!readerTags) return;
  const list = (tags || []).filter(Boolean);
  if (!list.length) {
    readerTags.hidden = true;
    readerTags.innerHTML = '';
    return;
  }
  readerTags.innerHTML = list.map((t) =>
    `<a class="tag-chip" href="#/tag/${encodeURIComponent(t)}">${esc(t)}</a>`).join('');
  readerTags.hidden = false;
}

/* 每篇文章的自定义 JS 可能注册定时器 / 监听器；离开文章时必须一并清掉，
   否则每打开一次文章就会多一份 interval、rAF 和事件回调。 */
const postCustomTimers = new Map();   // id -> timeout | interval | raf
const postCustomListeners = [];      // [target, type, fn, options]

function clearPostCustomRuntime() {
  postCustomTimers.forEach((kind, id) => {
    try {
      if (kind === 'interval') clearInterval(id);
      else if (kind === 'raf') cancelAnimationFrame(id);
      else clearTimeout(id);
    } catch (e) { /* ignore */ }
  });
  postCustomTimers.clear();
  postCustomListeners.forEach(([target, type, fn, options]) => {
    try { target.removeEventListener(type, fn, options); } catch (e) { /* ignore */ }
  });
  postCustomListeners.length = 0;
}

function trackPostListener(target, type, fn, options) {
  if (typeof fn === 'function') {
    postCustomListeners.push([target, type, fn, options]);
  }
  return target.addEventListener(type, fn, options);
}

function untrackPostListener(target, type, fn, options) {
  for (let i = postCustomListeners.length - 1; i >= 0; i -= 1) {
    const row = postCustomListeners[i];
    if (row[0] === target && row[1] === type && row[2] === fn) {
      postCustomListeners.splice(i, 1);
      break;
    }
  }
  return target.removeEventListener(type, fn, options);
}

function postSetTimeout(fn, ms, ...args) {
  if (typeof fn !== 'function') throw new Error('文章自定义 JS 的定时器必须传函数');
  const id = setTimeout(() => {
    postCustomTimers.delete(id);
    fn(...args);
  }, ms);
  postCustomTimers.set(id, 'timeout');
  return id;
}

function postSetInterval(fn, ms, ...args) {
  if (typeof fn !== 'function') throw new Error('文章自定义 JS 的定时器必须传函数');
  const id = setInterval(() => { fn(...args); }, ms);
  postCustomTimers.set(id, 'interval');
  return id;
}

function postClearTimer(id) {
  const kind = postCustomTimers.get(id);
  if (kind === 'interval') clearInterval(id);
  else if (kind === 'raf') cancelAnimationFrame(id);
  else clearTimeout(id);
  postCustomTimers.delete(id);
}

function postRequestAnimationFrame(fn) {
  if (typeof fn !== 'function') throw new Error('文章自定义 JS 的动画帧必须传函数');
  const id = requestAnimationFrame((time) => {
    postCustomTimers.delete(id);
    fn(time);
  });
  postCustomTimers.set(id, 'raf');
  return id;
}

/* 每篇文章的自定义 CSS / JS（CSS 自动限定在正文内；JS 只在管理员允许时存在） */
function postJsSandbox() {
  const deny = (what) => { throw new Error('文章自定义 JS 不允许访问 ' + what); };
  const denyFn = (what) => function () { deny(what); };
  const bind = (target, value) => (typeof value === 'function' ? value.bind(target) : value);
  const safeDocument = new Proxy(document, {
    get(t, k) {
      if (k === 'cookie') deny('cookie');
      if (k === 'location') return safeLocation;
      if (k === 'defaultView') return safeWindow;
      if (k === 'addEventListener') return (type, fn, opts) => trackPostListener(t, type, fn, opts);
      if (k === 'removeEventListener') return (type, fn, opts) => untrackPostListener(t, type, fn, opts);
      return bind(t, Reflect.get(t, k));
    },
    set(t, k, v) {
      if (k === 'cookie') deny('cookie');
      if (k === 'location') deny('页面跳转');
      if (k === 'domain') deny('document.domain');
      return Reflect.set(t, k, v);
    },
  });
  const safeWindow = new Proxy(window, {
    get(t, k) {
      if (k === 'document') return safeDocument;
      if (k === 'location') return safeLocation;
      if (k === 'navigator') return safeNavigator;
      if (k === 'window' || k === 'self' || k === 'top' || k === 'parent' || k === 'frames' || k === 'globalThis') return safeWindow;
      if (k === 'localStorage' || k === 'sessionStorage' || k === 'indexedDB' || k === 'caches') deny(k);
      if (k === 'fetch' || k === 'XMLHttpRequest' || k === 'WebSocket' || k === 'EventSource') deny(k);
      if (k === 'open' || k === 'eval' || k === 'Function') deny(k);
      if (k === 'setTimeout') return postSetTimeout;
      if (k === 'setInterval') return postSetInterval;
      if (k === 'clearTimeout' || k === 'clearInterval') return postClearTimer;
      if (k === 'requestAnimationFrame') return postRequestAnimationFrame;
      if (k === 'cancelAnimationFrame') return postClearTimer;
      if (k === 'addEventListener') return (type, fn, opts) => trackPostListener(t, type, fn, opts);
      if (k === 'removeEventListener') return (type, fn, opts) => untrackPostListener(t, type, fn, opts);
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
    setTimeout: postSetTimeout,
    setInterval: postSetInterval,
    clearTimeout: postClearTimer,
    clearInterval: postClearTimer,
    requestAnimationFrame: postRequestAnimationFrame,
    cancelAnimationFrame: postClearTimer,
  };
}

function applyPostCustom(css, js) {
  // 先清掉上一篇文章留下的定时器与监听器，再装载新文章的自定义 JS。
  clearPostCustomRuntime();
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

/* 离开阅读视图时真正释放正文：清空长文章的 DOM、暂停并断开音视频、丢掉封面解码缓存。
   只 hidden 不清理会让几万节点的文章、视频解码器和封面图一直占着内存。 */
function releaseReader() {
  const body = $('#readerBody');
  if (body) {
    body.onanimationend = null;
    body.classList.remove('reader-body-enter');
    body.querySelectorAll('video, audio').forEach((media) => {
      try { media.pause(); } catch (e) { /* 已停止 */ }
      try { media.removeAttribute('src'); media.load(); } catch (e) { /* ignore */ }
    });
    body.querySelectorAll('iframe').forEach((frame) => {
      try { frame.src = 'about:blank'; } catch (e) { /* ignore */ }
    });
    body.innerHTML = '';
  }
  const coverImg = $('#readerCoverImg');
  if (coverImg) { coverImg.removeAttribute('src'); coverImg.alt = ''; }
  const cover = $('#readerCover');
  if (cover) cover.hidden = true;
}

function showHome() {
  closeCommentGallery();
  if (postAbort) { postAbort.abort(); postAbort = null; }
  applyPostCustom('', '');
  releaseReader();
  showView(listView);
  setActiveNav('navHome');
  document.title = state.siteTitle;
  state.currentSlug = null;
  loadStats();
}

function showAbout() {
  closeCommentGallery();
  if (postAbort) { postAbort.abort(); postAbort = null; }
  applyPostCustom('', '');
  releaseReader();
  showView(aboutView);
  setActiveNav('navAbout');
  document.title = '关于 · ' + state.siteTitle;
  state.currentSlug = null;
  loadStats();
}

function showFriends() {
  closeCommentGallery();
  if (postAbort) { postAbort.abort(); postAbort = null; }
  applyPostCustom('', '');
  releaseReader();
  showView(friendsView);
  setActiveNav('navFriends');
  document.title = '友链 · ' + state.siteTitle;
  state.currentSlug = null;
  loadStats();
  loadFriendsPage();
  window.scrollTo({ top: 0, behavior: 'smooth' });
}

function showComments() {
  closeCommentGallery();
  if (postAbort) { postAbort.abort(); postAbort = null; }
  applyPostCustom('', '');
  releaseReader();
  showView(commentsView);
  setActiveNav('navComments');
  document.title = '留言板 · ' + state.siteTitle;
  state.currentSlug = null;
  loadStats();
  ensureCommentTurnstile(true);
  if (!commentBoardState.loaded && commentBoardList) {
    commentBoardList.innerHTML = '<div class="comment-board-empty">正在加载留言…</div>';
  }
  // 每次进入都取最新一页，管理员刚改的频率 / 审核状态也能立刻反映出来。
  loadCommentBoardPage(1, false);
  window.scrollTo({ top: 0, behavior: 'smooth' });
}

function visitPathForCurrentRoute() {
  const hash = location.hash || '#/';
  const post = hash.match(/^#\/post\/([^/?#]+)/);
  if (post) return '/post/' + encodeURIComponent(safeDecode(post[1]));
  const tag = hash.match(/^#\/tag\/([^/?#]+)/);
  if (tag) return '/tag/' + encodeURIComponent(safeDecode(tag[1]));
  const page = hash.match(/^#\/page\/(\d+)/);
  if (page) return '/page/' + page[1];
  for (const name of ['about', 'friends', 'comments', 'album']) {
    if (hash === '#/' + name || hash === '#/' + name + '/') return '/' + name;
  }
  if (state.q) return '/search';
  if (state.tag) return '/tag/' + encodeURIComponent(state.tag);
  return '/';
}

function route() {
  visitActivity.setPath(visitPathForCurrentRoute());
  const hash = location.hash || '#/';
  const post = hash.match(/^#\/post\/([^/?#]+)/);
  const tag = hash.match(/^#\/tag\/([^/?#]+)(?:\/page\/(\d+))?/);
  const page = hash.match(/^#\/page\/(\d+)/);
  if (post) openPost(safeDecode(post[1]));
  else if (/^#\/about\/?$/.test(hash)) showAbout();
  else if (/^#\/friends\/?$/.test(hash)) showFriends();
  else if (/^#\/comments\/?$/.test(hash)) showComments();
  else if (/^#\/album\/?$/.test(hash)) showAlbum();
  else if (tag) {
    showHome();
    setTagState(safeDecode(tag[1]), { scroll: true });
    loadPosts(tag[2] ? Number(tag[2]) : 1);
  }
  else if (page) { showHome(); setTagState(''); loadPosts(Number(page[1])); }
  else { showHome(); setTagState(''); loadPosts(1); }
}

/* ---------- 标签 ---------- */
let tagItems = [];
function renderTagBar() {
  if (!tagBar || !tagScroll) return;
  if (!tagItems.length) {
    tagBar.hidden = true;
    tagScroll.innerHTML = '';
    return;
  }
  const chip = (name, count) => {
    const on = name === state.tag;
    return `<button type="button" class="tag-chip${on ? ' active' : ''}" data-tag="${esc(name)}" aria-pressed="${on ? 'true' : 'false'}">${esc(name || '全部')}${name ? `<span class="tag-count">${fmtNum(count || 0)}</span>` : ''}</button>`;
  };
  tagScroll.innerHTML = chip('', 0) + tagItems.map((t) => chip(t.name, t.count)).join('');
  tagBar.hidden = false;
}

function setTagState(tag, opts) {
  state.tag = String(tag || '');
  if (state.tag) {
    state.q = '';
    searchInput.value = '';
    searchClear.style.display = 'none';
  }
  renderTagBar();
  visitActivity.setPath(visitPathForCurrentRoute());
  if (opts && opts.scroll) window.scrollTo({ top: 0, behavior: 'smooth' });
}

async function loadTags() {
  try {
    const d = await api('/api/tags');
    const next = (d && d.items) || [];
    // 数据没变就不重绘，避免每分钟轮询把键盘焦点从标签上抢走
    if (JSON.stringify(next) !== JSON.stringify(tagItems)) {
      tagItems = next;
      renderTagBar();
    }
  } catch (e) { /* 标签栏拿不到时保持隐藏，不影响阅读 */ }
}

if (tagScroll) {
  tagScroll.addEventListener('click', (e) => {
    const btn = e.target.closest('.tag-chip');
    if (!btn) return;
    let tag = btn.dataset.tag || '';
    // 再点一次当前标签 = 取消筛选
    if (tag && tag === state.tag) tag = '';
    const hash = tag ? '#/tag/' + encodeURIComponent(tag) : '#/';
    if (location.hash === hash) loadPosts(1);
    else location.hash = hash;
  });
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
function setDrawer(open, restoreFocus = false) {
  const bar = $('#sidebar');
  const scrim = $('#navScrim');
  const mobile = isMobileNav();
  bar.classList.toggle('open', !!open);
  scrim.classList.toggle('open', !!open);
  $('#navOpen').setAttribute('aria-expanded', open ? 'true' : 'false');
  bar.setAttribute('aria-hidden', open || !mobile ? 'false' : 'true');
  if (mobile && open) {
    bar.setAttribute('role', 'dialog');
    bar.setAttribute('aria-modal', 'true');
  } else {
    bar.setAttribute('role', 'complementary');
    bar.removeAttribute('aria-modal');
  }
  document.body.classList.toggle('nav-open', !!open);
  if (mobile && open) $('#navClose')?.focus();
  else if (restoreFocus && mobile) $('#navOpen').focus();
}
$('#navOpen').addEventListener('click', () => {
  const wasOpen = drawerOpen();
  setDrawer(!wasOpen, wasOpen);
});
$('#navClose').addEventListener('click', () => setDrawer(false, true));
$('#navScrim').addEventListener('click', () => setDrawer(false, true));
document.addEventListener('keydown', (e) => {
  if (!drawerOpen() || !isMobileNav()) return;
  if (e.key === 'Escape') { setDrawer(false, true); return; }
  if (e.key === 'Tab') {
    const items = Array.from($('#sidebar').querySelectorAll('a[href], button:not([disabled]), [tabindex="0"]'))
      .filter((item) => item.getClientRects().length > 0);
    if (!items.length) return;
    const first = items[0], last = items[items.length - 1];
    if (e.shiftKey && (document.activeElement === first || !$('#sidebar').contains(document.activeElement))) {
      e.preventDefault(); last.focus();
    } else if (!e.shiftKey && (document.activeElement === last || !$('#sidebar').contains(document.activeElement))) {
      e.preventDefault(); first.focus();
    }
  }
});
if (mobileNavQuery) {
  // 视口切回手机时也要把抽屉关掉：从桌面缩到手机时，若只处理「变成桌面」，
  // aria-hidden 会停留在 false，读屏软件仍能读到屏幕外的导航。
  const onViewport = () => {
    const wasOpen = drawerOpen();
    setDrawer(false);
    if (wasOpen) (isMobileNav() ? $('#navOpen') : $('#mainContent')).focus();
  };
  if (mobileNavQuery.addEventListener) mobileNavQuery.addEventListener('change', onViewport);
  else if (mobileNavQuery.addListener) mobileNavQuery.addListener(onViewport);
}
if (isMobileNav()) setDrawer(false);

/* ---------- 导航按钮 ---------- */
$('#navHome').addEventListener('click', () => {
  setDrawer(false, true);
  // 首页按钮统一回到「无筛选 + 第一页」，否则从搜索结果 / 标签 / 文章页回来会保留旧条件
  setTagState('');
  state.q = '';
  searchInput.value = '';
  searchClear.style.display = 'none';
  if (location.hash && location.hash !== '#/') location.hash = '#/';
  else {
    loadPosts(1);
    window.scrollTo({ top: 0, behavior: 'smooth' });
  }
});
$('#navSearch').addEventListener('click', () => {
  setDrawer(false, true);
  if (location.hash && location.hash !== '#/') location.hash = '#/';
  setTimeout(() => {
    searchInput.scrollIntoView({ block: 'center', behavior: 'smooth' });
    searchInput.focus({ preventScroll: true });
  }, 60);
});
$('#navAbout').addEventListener('click', () => {
  setDrawer(false, true);
  if (location.hash !== '#/about') location.hash = '#/about';
});
$('#navComments')?.addEventListener('click', () => {
  setDrawer(false, true);
  openCommentBoard();
});
$('#navFriends')?.addEventListener('click', () => {
  setDrawer(false, true);
  if (location.hash !== '#/friends') location.hash = '#/friends';
  else showFriends();
});
$('#navAlbum')?.addEventListener('click', () => {
  setDrawer(false, true);
  if (location.hash !== '#/album') location.hash = '#/album';
  else showAlbum();
});
/* 相册浏览：事件委托 + 每次只渲染一页，照片再多也不会一次性铺满 DOM */
$('#albumGrid')?.addEventListener('click', (e) => {
  const card = e.target.closest('.album-item');
  if (!card) return;
  const id = Number(card.dataset.albumId);
  const item = albumState.items.find((it) => Number(it.id) === id);
  if (item) openAlbumLightbox(item);
});
$('#albumFilters')?.addEventListener('click', (e) => {
  const btn = e.target.closest('[data-album-filter]');
  if (btn) selectAlbumFilter(btn.dataset.albumFilter);
});
$('#albumMoreBtn')?.addEventListener('click', () => {
  if (albumState.page < albumState.pages) loadAlbumPage(albumState.page + 1, true);
});
$('#albumLightboxClose')?.addEventListener('click', closeAlbumLightbox);
$('#albumLightbox')?.addEventListener('click', (e) => {
  if (e.target === e.currentTarget) closeAlbumLightbox();
});
document.addEventListener('keydown', (e) => {
  if (e.key === 'Escape') closeAlbumLightbox();
});


/* ---------- 留言板 ---------- */
// 200 × 224 = 44,800 种组合；昵称保持温和自然，避免随机字母的生硬感。
const COMMENT_NAME_A = [
  '温柔的', '安静的', '晚风里的', '清晨的', '爱做梦的', '爱写信的', '慢吞吞的', '亮晶晶的',
  '软乎乎的', '毛茸茸的', '懒洋洋的', '迷糊糊的', '不着急的', '会发光的', '藏心事的', '走夜路的',
  '看星星的', '等日出的', '拾贝壳的', '种花的', '养猫的', '听雨的', '晒太阳的', '踩影子的',
  '追风的', '数云的', '怕冷的', '贪睡的', '爱笑的', '爱吃的', '会唱歌的', '会画画的',
  '想飞的', '住海边的', '住山里的', '穿白衬衫的', '戴草帽的', '背帆布包的', '拿相机的', '骑单车的',
  '坐窗边的', '爱看书的', '爱喝茶的', '爱喝咖啡的', '爱种树的', '爱看海的', '爱看云的', '爱看月亮的',
  '爱看日落的', '爱逛公园的', '爱捡石头的', '爱吹晚风的', '爱淋小雨的', '爱晒太阳的', '爱听老歌的', '爱写明信片的',
  '住在巷口的', '住在河边的', '住在树下的', '住在灯塔旁的', '喜欢秋天的', '喜欢冬天的', '喜欢夏天的', '喜欢春天的',
  '会做布丁的', '会折纸鹤的', '会修钟表的', '会种向日葵的', '会讲故事的', '会拍星星的', '会烤面包的', '会煮奶茶的',
  '喜欢橘子的', '喜欢柠檬的', '喜欢海盐的', '喜欢木头的', '喜欢旧书的', '喜欢邮票的', '喜欢风铃的', '喜欢纸飞机的',
  '捧着热可可的', '背着旧相机的', '住在云端的', '来自远方的', '沿着海岸走的', '走过四季的', '收藏明信片的', '把梦写进信里的',
  '在窗边发呆的', '认真生活的', '慢慢长大的', '喜欢看烟火的', '喜欢听海浪的', '喜欢闻花香的', '喜欢收集故事的', '喜欢做手账的',
  '在山间散步的', '在雨中漫步的', '在月光下读书的', '在清风里醒来的', '在街角等人的', '在海边看船的', '在湖边喂鸭的', '在林间迷路的',
  '从春天出发的', '从夏天归来的', '把晚霞装进口袋的', '把星光别在衣襟上的', '把烦恼吹远的', '把快乐分享的', '把日常过成诗的', '把温暖藏起来的',
  '会写小诗的', '会讲冷笑话的', '会做手工的', '会弹尤克里里的', '会吹口琴的', '会煮一碗面的', '会烤曲奇的', '会画小漫画的',
  '喜欢逛旧书店的', '喜欢坐慢车的', '喜欢走小路的', '喜欢看老电影的', '喜欢听雨声的', '喜欢看萤火虫的', '喜欢追彩虹的', '喜欢等流星的',
  '带着好奇心的', '带着一身阳光的', '带着柔软心事的', '带着远行地图的', '带着风的问候的', '带着一点倔强的', '带着满袋糖果的', '带着小小愿望的',
  '爱在清晨散步的', '爱在黄昏看海的', '爱在深夜写字的', '爱在周末赖床的', '爱在厨房忙碌的', '爱在山顶看日出的', '爱在河畔听风的', '爱在雨后闻泥土的',
  '喜欢蓝色天空的', '喜欢绿色森林的', '喜欢金色麦田的', '喜欢银色月光的', '喜欢橙色晚霞的', '喜欢紫色花海的', '喜欢白色云朵的', '喜欢彩色气球的',
  '从小镇来的', '从海岛来的', '从山谷来的', '从森林来的', '从星球来的', '从梦里醒来的', '从故事里走来的', '从远方寄信来的',
  '住在老街深处的', '住在海风经过的', '住在云朵背面的', '住在月亮附近的', '住在松林旁边的', '住在小河对岸的', '住在花园角落的', '住在有猫的屋里的',
  '守着一盏灯的', '守着秘密花园的', '守着旧唱片的', '守着一封信的', '守着小小梦想的', '守着窗前绿植的', '守着晚风等你的', '守着四季更迭的',
  '不赶时间的', '不怕路远的', '不忘初衷的', '不太会告别的', '偶尔迷路的', '偶尔浪漫的', '偶尔勇敢的', '偶尔发光的',
  '愿意倾听的', '愿意等待的', '愿意拥抱世界的', '愿意把心打开的', '总会遇见美好的', '总在认真生活的', '总把日子过甜的', '总给自己加油的',
  '从不停止好奇的', '对世界充满善意的', '在平凡里找惊喜的', '在微光里看见希望的', '把温柔留给自己的', '把好运分给大家的', '把心愿交给风的', '把快乐留在今天的'
];
const COMMENT_NAME_B = [
  '云朵', '晚风', '月亮', '星星', '小鹿', '鲸鱼', '海豚', '猫',
  '柴犬', '兔子', '狐狸', '小熊', '企鹅', '松鼠', '萤火虫', '蝴蝶',
  '海鸥', '麻雀', '燕子', '白鸽', '小鱼', '海星', '贝壳', '珍珠',
  '露珠', '雨滴', '雪花', '落叶', '蒲公英', '四叶草', '向日葵', '栀子花',
  '桂花', '梅花', '樱花', '橘子', '柠檬', '青柠', '柚子', '桃子',
  '梨', '苹果', '栗子', '坚果', '面包', '饼干', '布丁', '奶糖',
  '棉花糖', '巧克力', '咖啡', '奶茶', '清茶', '米酒', '邮差', '旅人',
  '水手', '渔夫', '船长', '园丁', '木匠', '画家', '诗人', '作家',
  '歌手', '舞者', '裁缝', '钟表匠', '守灯人', '赶路人', '拾荒者', '放牛娃',
  '小姑娘', '少年', '孩子', '影子', '梦', '信', '风铃', '纸飞机',
  '小岛', '灯塔', '远山', '海风', '薄荷', '桂圆', '山茶', '木槿',
  '白桦', '松果', '青苔', '苔藓', '竹影', '芦苇', '荷叶', '莲蓬',
  '小溪', '瀑布', '湖泊', '潮汐', '浪花', '沙滩', '礁石', '帆船',
  '邮筒', '车站', '月台', '路牌', '街灯', '窗台', '阳台', '屋檐',
  '茶壶', '瓷杯', '玻璃瓶', '旧相册', '日记本', '手账本', '书签', '钢笔',
  '唱片机', '留声机', '收音机', '胶片机', '望远镜', '指南针', '怀表', '钥匙',
  '纸船', '纸鸢', '风筝', '陀螺', '积木', '拼图', '弹珠', '口琴',
  '吉他', '尤克里里', '手风琴', '小提琴', '钢琴键', '鼓槌', '乐谱', '歌谣',
  '蛋糕', '铜锣烧', '奶油泡芙', '桂花糕', '糖雪球', '糯米团', '烤红薯', '冰淇淋',
  '热可可', '柚子茶', '桂花酿', '蜂蜜水', '豆乳', '梅子酒', '青梅', '山楂',
  '小馒头', '布朗尼', '马卡龙', '可颂', '松饼', '曲奇', '果冻', '棉花糖球',
  '晨雾', '暮色', '霞光', '月色', '星河', '银河', '极光', '流星雨',
  '晴空', '云海', '雾凇', '霜花', '雪原', '麦浪', '花田', '竹林',
  '松林', '枫林', '果园', '菜园', '花圃', '温室', '草坪', '庭院',
  '夜归人', '邮递员', '海岸巡灯人', '摆渡人', '园艺师', '修表匠', '故事家', '收藏家',
  '画布', '调色盘', '明信片', '车票', '船票', '地图册', '藏宝图', '许愿瓶',
  '小木屋', '玻璃房', '阁楼', '书房', '咖啡馆', '杂货铺', '旧影院', '唱片店',
  '蒲公英种子', '小小探险家', '慢行者', '拾光者', '追风少年', '夜航船', '远行箱', '晴雨伞'
];
let lastRandomCommentName = '';
function randomCommentName() {
  let name = '';
  // 避免连点两次出现同一个名字；池子够大，最多重试几次即可。
  for (let i = 0; i < 8; i++) {
    name = COMMENT_NAME_A[Math.floor(Math.random() * COMMENT_NAME_A.length)] +
      COMMENT_NAME_B[Math.floor(Math.random() * COMMENT_NAME_B.length)];
    if (name !== lastRandomCommentName) break;
  }
  lastRandomCommentName = name;
  return name;
}

const commentBoardState = {
  page: 1, pages: 1, total: 0, perPage: 10, items: [], loaded: false, loading: false, req: 0,
  previewLoaded: false, submitting: false, files: [], previewUrls: [],
  token: '', galleryIds: [], galleryIndex: 0, turnstileBusy: false,
  config: { enabled: true, turnstile: false, site_key: '', max_images: 7, rate_limit: 5, rate_window_minutes: 10 }
};
const commentBoardList = $('#commentBoardList');
const commentImagePreview = $('#commentImagePreview');
const commentGallery = $('#commentGallery');

function fmtCommentDate(iso) {
  const d = parseISODate(iso);
  if (!d || isNaN(d)) return '';
  return d.toLocaleString('zh-CN', { month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', hour12: false });
}

function commentConfig(cfg) {
  if (!cfg || typeof cfg !== 'object') return commentBoardState.config;
  const stateCfg = commentBoardState.config;
  stateCfg.enabled = cfg.enabled !== false;
  stateCfg.turnstile = !!cfg.turnstile;
  stateCfg.site_key = String(cfg.site_key || '');
  stateCfg.max_images = Math.max(1, Math.min(7, Number(cfg.max_images) || 7));
  const limit = Number(cfg.rate_limit);
  if (Number.isFinite(limit)) stateCfg.rate_limit = Math.max(0, Math.min(100, Math.trunc(limit)));
  const windowMinutes = Number(cfg.rate_window_minutes);
  if (Number.isFinite(windowMinutes)) {
    stateCfg.rate_window_minutes = Math.max(1, Math.min(1440, Math.trunc(windowMinutes)));
  }
  const nav = $('#navComments');
  if (nav) nav.hidden = !stateCfg.enabled;
  if (!stateCfg.enabled) {
    const badge = $('#navCommentCount');
    if (badge) badge.hidden = true;
  }
  const hint = $('#commentImageHint');
  if (hint) hint.textContent = `最多 ${stateCfg.max_images} 张，每张不超过 8MB；留言里默认先展示 3 张`;
  const rate = $('#commentRateHint');
  if (rate) {
    // 0 表示后台关闭了频率限制；不要显示“最多 0 条”这种自相矛盾的提示。
    rate.textContent = stateCfg.rate_limit > 0
      ? `同一网络每 ${stateCfg.rate_window_minutes} 分钟最多 ${stateCfg.rate_limit} 条留言。`
      : '不限留言频率，慢慢写就好。';
  }
  if (!stateCfg.enabled) closeCommentBoard();
  // 配置是异步读回来的：如果留言页已经打开，补渲染一次验证组件。
  if (stateCfg.enabled && stateCfg.turnstile && commentsView && !commentsView.hidden) {
    ensureCommentTurnstile();
  }
  return stateCfg;
}

function renderCommentBadge(total) {
  const badge = $('#navCommentCount');
  if (!badge) return;
  badge.textContent = fmtNum(total);
  badge.hidden = !commentBoardState.config.enabled || !total;
}

function commentImagesHTML(c) {
  const ids = Array.isArray(c.images) ? c.images.map(Number).filter((id) => id > 0) : [];
  if (!ids.length) return '';
  const visible = ids.slice(0, 3);
  return `<div class="comment-images">${visible.map((id, i) => {
    const more = i === 2 && ids.length > 3 ? `<span class="comment-more" title="还有 ${ids.length - 3} 张图片">+${ids.length - 3}</span>` : '';
    return `<button class="comment-image" type="button" data-comment-gallery-id="${c.id}" data-gallery-index="${i}" aria-label="查看留言图片 ${i + 1}"><img src="${commentThumbURL(id)}" alt="" loading="lazy" decoding="async">${more}</button>`;
  }).join('')}</div>`;
}

function commentItemHTML(c) {
  const replyAvatar = esc(state.authorAvatar || DEFAULT_AVATAR);
  const replyName = esc(state.authorName || DEFAULT_NAME);
  const reply = c.reply ? `<div class="comment-reply">
    <div class="comment-reply-head">
      <span class="comment-reply-avatar-host avatar-frame-host"><img class="comment-reply-avatar" src="${replyAvatar}" alt="" loading="lazy" decoding="async" referrerpolicy="no-referrer"></span>
      <b class="comment-reply-name">${replyName}</b>
      <span class="comment-reply-label">博主回复</span>
    </div>
    <p>${esc(c.reply)}</p>
  </div>` : '';
  const initial = esc(Array.from(String(c.name || '?'))[0] || '?');
  return `<article class="comment-item" data-comment-id="${c.id}">
    <span class="comment-avatar" aria-hidden="true">${initial}</span>
    <div class="comment-item-main">
      <div class="comment-head"><b>${esc(c.name)}</b><time datetime="${esc(c.created_at || '')}">${esc(fmtCommentDate(c.created_at))}</time></div>
      <div class="comment-body">${esc(c.content)}</div>
      ${commentImagesHTML(c)}
      ${reply}
    </div>
  </article>`;
}

function renderCommentBoard() {
  const list = commentBoardList;
  if (!list) return;
  const count = $('#commentBoardCount');
  if (count) count.textContent = `${fmtNum(commentBoardState.total)} 条`;
  renderCommentBadge(commentBoardState.total);
  if (!commentBoardState.items.length) {
    list.innerHTML = '<div class="comment-board-empty">还没有公开留言，来坐第一排。</div>';
  } else {
    list.innerHTML = commentBoardState.items.map(commentItemHTML).join('');
    list.querySelectorAll('.comment-reply-avatar-host').forEach((host) => {
      if (window.AvatarFrame) AvatarFrame.apply(host, state.authorFrame);
      const img = $('.comment-reply-avatar', host);
      if (img) img.onerror = () => { img.onerror = null; img.src = DEFAULT_AVATAR; };
    });
  }
  const more = $('#commentMoreBtn');
  if (more) more.hidden = commentBoardState.page >= commentBoardState.pages;
}

async function loadCommentPreview() {
  // 只用来尽早拿到留言开关 / 计数，决定侧栏「留言」入口是否显示；
  // 留言正文由 loadCommentBoardPage 在进入留言页时加载。
  try {
    const d = await api('/api/comments?page=1&per_page=1');
    if (!d) return;
    commentConfig(d.config);
    commentBoardState.previewLoaded = true;
    renderCommentBadge(Number(d.total) || 0);
  } catch (e) {
    // Turnstile 入口验证 / 网络失败时保持入口隐藏，验证通过后 boot 会重新加载。
  }
}

async function loadCommentBoardPage(page, append) {
  const seq = ++commentBoardState.req;
  commentBoardState.loading = true;
  try {
    const d = await api(`/api/comments?page=${page}&per_page=${commentBoardState.perPage}`);
    if (seq !== commentBoardState.req) return;
    commentConfig(d.config);
    commentBoardState.page = Number(d.page) || 1;
    commentBoardState.pages = Number(d.pages) || 0;
    commentBoardState.total = Number(d.total) || 0;
    const items = Array.isArray(d.items) ? d.items : [];
    if (append) {
      // 两次翻页之间若有新留言插入，offset 分页可能返回重复项；按 id 去重。
      const seen = new Set(commentBoardState.items.map((c) => c.id));
      commentBoardState.items = commentBoardState.items.concat(items.filter((c) => !seen.has(c.id)));
    } else {
      commentBoardState.items = items;
    }
    commentBoardState.loaded = true;
    renderCommentBoard();
  } catch (e) {
    if (seq === commentBoardState.req) {
      snack(e.message || '留言加载失败');
      // 第一次进入且完全没有旧数据时，别让页面一直停在“正在加载”。
      if (!commentBoardState.loaded && commentBoardList) {
        commentBoardList.innerHTML = '<div class="comment-board-empty">留言暂时加载失败，刷新或稍后再试。</div>';
      }
    }
  } finally {
    if (seq === commentBoardState.req) commentBoardState.loading = false;
  }
}

function ensureCommentTurnstile(force) {
  const box = $('#commentTurnstile');
  if (!box) return;
  const cfg = commentBoardState.config;
  if (!cfg.turnstile) {
    box.hidden = true;
    box.innerHTML = '';
    commentBoardState.token = '';
    commentBoardState.turnstileBusy = false;
    return;
  }
  box.hidden = false;
  if (!force && (box.innerHTML.trim() || commentBoardState.turnstileBusy)) return;
  commentBoardState.token = '';
  commentBoardState.turnstileBusy = true;
  const hint = $('#commentSubmitHint');
  if (!window.TurnstileGate || !cfg.site_key) {
    box.innerHTML = '<p class="comment-rate-hint">人机验证暂时不可用，请刷新页面后再试。</p>';
    return;
  }
  if (hint) hint.textContent = '请先完成人机验证';
  TurnstileGate.renderWidget(box, cfg.site_key, (token) => {
    commentBoardState.turnstileBusy = false;
    commentBoardState.token = token || '';
    if (hint) hint.textContent = '';
  }, (msg) => {
    commentBoardState.turnstileBusy = false;
    commentBoardState.token = '';
    if (hint) hint.textContent = msg || '人机验证失败，请重试';
  }).catch(() => {
    commentBoardState.turnstileBusy = false;
    if (hint) hint.textContent = '人机验证组件加载失败，请检查网络后重试';
  });
}

function openCommentBoard() {
  if (!commentBoardState.config.enabled) { snack('留言板已关闭'); return; }
  if (location.hash !== '#/comments') {
    location.hash = '#/comments';
    return;
  }
  showComments();
}

function closeCommentBoard() {
  // 留言板不再是弹层；配置被后台关闭时，从留言页退回首页。
  closeCommentGallery();
  if (commentsView && !commentsView.hidden) {
    if (/^#\/comments\/?$/.test(location.hash)) location.hash = '#/';
    else showHome();
  }
}

function renderCommentImagePreview() {
  if (!commentImagePreview) return;
  commentBoardState.previewUrls.forEach((url) => { try { URL.revokeObjectURL(url); } catch (e) { /* ignore */ } });
  commentBoardState.previewUrls = [];
  commentImagePreview.innerHTML = commentBoardState.files.map((file, i) => {
    const url = URL.createObjectURL(file);
    commentBoardState.previewUrls.push(url);
    return `<button class="comment-preview-thumb" type="button" data-remove-comment-file="${i}" title="移除这张图片" aria-label="移除图片"><img src="${url}" alt=""><span>×</span></button>`;
  }).join('');
}

function addCommentFiles(fileList) {
  const max = commentBoardState.config.max_images || 7;
  const incoming = Array.from(fileList || []);
  for (const file of incoming) {
    if (commentBoardState.files.length >= max) { snack(`最多上传 ${max} 张图片`); break; }
    // 和 /media 的展示能力保持一致：SVG / TIFF / HEIC 上传成功也只会是裂图，
    // 在选图阶段就提示并跳过。
    if (!file.type || !/^image\/(?:png|apng|jpe?g|pjpeg|gif|webp|avif|bmp|x-ms-bmp|x-icon|vnd\.microsoft\.icon|ico)$/i.test(file.type)) {
      snack('只支持 PNG / JPG / WebP / GIF / AVIF 图片');
      continue;
    }
    if (file.size > 8 * 1024 * 1024) { snack('单张图片不能超过 8MB'); continue; }
    commentBoardState.files.push(file);
  }
  renderCommentImagePreview();
}

function clearCommentFiles() {
  commentBoardState.files = [];
  renderCommentImagePreview();
}

function resetCommentForm(clearIdentity) {
  const content = $('#commentContent');
  if (content) content.value = '';
  clearCommentFiles();
  if (clearIdentity) {
    const name = $('#commentName'); if (name) name.value = '';
    const email = $('#commentEmail'); if (email) email.value = '';
  }
  commentBoardState.token = '';
  ensureCommentTurnstile(true);
}

async function submitComment(ev) {
  ev.preventDefault();
  if (commentBoardState.submitting) return;
  const nameEl = $('#commentName');
  const emailEl = $('#commentEmail');
  const contentEl = $('#commentContent');
  const name = (nameEl && nameEl.value || '').trim();
  const email = (emailEl && emailEl.value || '').trim();
  const content = (contentEl && contentEl.value || '').trim();
  if (!name) { snack('请先填写名字'); if (nameEl) nameEl.focus(); return; }
  if (!content) { snack('留言内容不能为空'); if (contentEl) contentEl.focus(); return; }
  if (commentBoardState.config.turnstile && !commentBoardState.token) {
    snack('请先完成人机验证');
    return;
  }
  const fd = new FormData();
  fd.append('name', name);
  fd.append('email', email);
  fd.append('content', content);
  fd.append('turnstile_token', commentBoardState.token || '');
  commentBoardState.files.forEach((file) => fd.append('images', file, file.name));
  const btn = $('#commentSubmitBtn');
  const hint = $('#commentSubmitHint');
  if (btn) btn.disabled = true;
  commentBoardState.submitting = true;
  if (hint) hint.textContent = '正在发布…';
  try {
    await api('/api/comments', { method: 'POST', body: fd, timeout: 180000 });
    snack('留言已发布');
    resetCommentForm(false);
    commentBoardState.loaded = false;
    await loadCommentBoardPage(1, false);
    await loadCommentPreview();
    if (hint) hint.textContent = '';
  } catch (e) {
    if (hint) hint.textContent = e.message || '发布失败，请重试';
    // Turnstile token 是一次性的；发布失败（尤其是 429 / 验证失败）后要换一张票再试。
    commentBoardState.token = '';
    if (commentBoardState.config.turnstile) ensureCommentTurnstile(true);
  } finally {
    commentBoardState.submitting = false;
    if (btn) btn.disabled = false;
  }
}

function openCommentGallery(ids, index) {
  if (!commentGallery || !ids.length) return;
  commentBoardState.galleryIds = ids;
  commentBoardState.galleryIndex = Math.max(0, Math.min(ids.length - 1, Number(index) || 0));
  commentGallery.hidden = false;
  document.body.classList.add('comment-gallery-open');
  renderCommentGallery();
}

function renderCommentGallery() {
  const img = $('#commentGalleryImg');
  const thumbs = $('#commentGalleryThumbs');
  const ids = commentBoardState.galleryIds;
  if (img) {
    img.src = mediaURL(ids[commentBoardState.galleryIndex]);
    img.onerror = () => { img.alt = '图片加载失败'; };
    img.alt = '留言图片';
  }
  if (thumbs) {
    thumbs.innerHTML = ids.map((id, i) => `<button class="comment-gallery-thumb${i === commentBoardState.galleryIndex ? ' active' : ''}" type="button" data-gallery-index="${i}" aria-label="查看第 ${i + 1} 张"><img src="${commentThumbURL(id)}" alt="" loading="lazy"></button>`).join('');
  }
}

function closeCommentGallery() {
  if (!commentGallery || commentGallery.hidden) return;
  commentGallery.hidden = true;
  const img = $('#commentGalleryImg');
  if (img) img.removeAttribute('src');
  document.body.classList.remove('comment-gallery-open');
}

// 侧栏 / 弹层里所有图片点击统一在这里处理
document.addEventListener('click', (e) => {
  const btn = e.target.closest ? e.target.closest('[data-comment-gallery-id]') : null;
  if (!btn) return;
  const item = commentBoardState.items.find((c) => String(c.id) === btn.dataset.commentGalleryId);
  if (!item) return;
  const ids = Array.isArray(item.images) ? item.images.map(Number).filter((id) => id > 0) : [];
  if (ids.length) openCommentGallery(ids, btn.dataset.galleryIndex);
});

if ($('#commentMoreBtn')) $('#commentMoreBtn').addEventListener('click', () => {
  if (commentBoardState.page < commentBoardState.pages) loadCommentBoardPage(commentBoardState.page + 1, true);
});
// 从后台设置页切回博客时，重新取一次第一页：频率提示和留言列表都跟后台保持一致。
document.addEventListener('visibilitychange', () => {
  if (document.hidden) return;
  if (commentsView && !commentsView.hidden) loadCommentBoardPage(1, false);
});
if ($('#commentForm')) $('#commentForm').addEventListener('submit', submitComment);
if ($('#commentRandomName')) $('#commentRandomName').addEventListener('click', () => {
  const name = $('#commentName');
  if (name) { name.value = randomCommentName(); name.focus({ preventScroll: true }); }
});
if ($('#commentImages')) $('#commentImages').addEventListener('change', (e) => {
  addCommentFiles(e.target.files);
  e.target.value = '';
});
if (commentImagePreview) commentImagePreview.addEventListener('click', (e) => {
  const btn = e.target.closest ? e.target.closest('[data-remove-comment-file]') : null;
  if (!btn) return;
  const idx = Number(btn.dataset.removeCommentFile);
  if (idx >= 0 && idx < commentBoardState.files.length) {
    commentBoardState.files.splice(idx, 1);
    renderCommentImagePreview();
  }
});
// CSP 不允许内联 onerror；用捕获阶段统一把加载失败的留言图片藏掉，避免破图图标。
document.addEventListener('error', (e) => {
  const img = e.target;
  if (!img || img.tagName !== 'IMG') return;
  const box = img.closest ? img.closest('.comment-image') : null;
  if (!box) return;
  // 缩略图生成失败时退回原图一次；原图也失败才把破图藏掉。
  if (!img.dataset.fullTried && /\?thumb=1$/.test(img.src)) {
    img.dataset.fullTried = '1';
    img.src = img.src.replace(/\?thumb=1$/, '');
  } else {
    box.hidden = true;
  }
}, true);
if ($('#commentGalleryClose')) $('#commentGalleryClose').addEventListener('click', closeCommentGallery);
if (commentGallery) commentGallery.addEventListener('click', (e) => {
  if (e.target === commentGallery) closeCommentGallery();
  const thumb = e.target.closest ? e.target.closest('[data-gallery-index]') : null;
  if (thumb) {
    commentBoardState.galleryIndex = Number(thumb.dataset.galleryIndex) || 0;
    renderCommentGallery();
  }
});
document.addEventListener('keydown', (e) => {
  if (e.key !== 'Escape') return;
  if (commentGallery && !commentGallery.hidden) closeCommentGallery();
});

/* ---------- 回到顶部 ---------- */
const toTop = $('#toTop');
let toTopTick = false;
function syncToTop() {
  const show = window.scrollY >= 360;
  toTop.classList.toggle('is-visible', show);
  toTop.setAttribute('aria-hidden', show ? 'false' : 'true');
  toTop.tabIndex = show ? 0 : -1;
}
// 常驻 DOM，用透明度/位移动画显隐；比 hidden 的瞬间出现/消失更顺
toTop.hidden = false;
syncToTop();
window.addEventListener('scroll', () => {
  if (toTopTick) return;
  toTopTick = true;
  requestAnimationFrame(() => {
    syncToTop();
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
    visitActivity.setPath(state.q ? '/search' : visitPathForCurrentRoute());
    // 搜索是全局的：正在看某个标签或第 N 页时输入关键词，先把地址收敛回首页，
    // 否则刷新后又会回到旧的筛选 / 页码
    if (state.tag || (location.hash && location.hash !== '#/')) {
      if (state.tag) { state.tag = ''; renderTagBar(); }
      try { history.replaceState(null, '', '#/'); } catch (e) { /* ignore */ }
    }
    loadPosts(1);
  }, 250);
});
searchClear.addEventListener('click', () => {
  searchInput.value = '';
  searchClear.style.display = 'none';
  state.q = '';
  visitActivity.setPath(visitPathForCurrentRoute());
  loadPosts(1);
  searchInput.focus();
});
// 空状态里的「看看全部文章」：清掉标签/搜索，回到完整列表
grid.addEventListener('click', (e) => {
  const btn = e.target.closest('[data-clear-filter]');
  if (!btn) return;
  if (location.hash && location.hash !== '#/') location.hash = '#/';
  else { setTagState(''); state.q = ''; searchInput.value = ''; searchClear.style.display = 'none'; loadPosts(1); }
});
pagePrev.addEventListener('click', () => goPage(state.page - 1));
pageNext.addEventListener('click', () => goPage(state.page + 1));
if (pagerPages) {
  pagerPages.addEventListener('click', (e) => {
    const btn = e.target.closest('.pager-page');
    if (!btn) return;
    const n = Number(btn.dataset.page);
    if (Number.isFinite(n)) goPage(n);
  });
}
if (pageJump) {
  const jump = () => {
    const n = Number(pageJump.value);
    if (!Number.isFinite(n) || n < 1) return;
    goPage(Math.min(state.pages, Math.round(n)));
  };
  pageJump.addEventListener('change', jump);
  pageJump.addEventListener('keydown', (e) => { if (e.key === 'Enter') { e.preventDefault(); jump(); } });
}
$('#backBtn').addEventListener('click', () => { location.hash = '#/'; });
$('#backBtnBottom').addEventListener('click', () => { location.hash = '#/'; });
window.addEventListener('hashchange', route);

/* ---------- 启动 ---------- */
/* 归档 / 分享链接：/?post=slug 直接打开对应文章，再把地址收敛成正常 hash 路由 */
function applyBootDeepLink() {
  if (location.hash) return;
  let slug = '';
  // /post/<slug>：给搜索引擎和互联网档案馆一个不带 # 的干净地址
  const pathMatch = location.pathname.match(/^\/post\/([^/]+)\/?$/);
  if (pathMatch) slug = safeDecode(pathMatch[1]);
  if (!slug) {
    try { slug = new URLSearchParams(location.search).get('post') || ''; } catch (e) { slug = ''; }
  }
  slug = slug.trim();
  if (!slug) return;
  try {
    history.replaceState(null, '', '/#/post/' + encodeURIComponent(slug));
  } catch (e) { location.hash = '#/post/' + encodeURIComponent(slug); }
}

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
  loadStats(true);
  loadTags();
  loadSiteMeta();
  loadCommentPreview();
  applyBootDeepLink();
  route();
  scheduleStats();
}

/* 访问计数每分钟静默刷新一次：页面在后台时不发请求，同一时刻只允许一个在飞，
   避免切换标签页堆积请求（也避免任何定时器越积越多）。 */
let statsTimer = 0;
let statsBusy = false;
function scheduleStats() {
  clearTimeout(statsTimer);
  statsTimer = setTimeout(async function tick() {
    if (!document.hidden && !statsBusy) {
      statsBusy = true;
      try { await loadStats(true); loadTags(); } finally { statsBusy = false; }
    }
    scheduleStats();
  }, 60000);
}
document.addEventListener('visibilitychange', () => {
  if (!document.hidden) { clearTimeout(statsTimer); scheduleStats(); }
});


/* ---------- 备案信息 / 广告 / 广告拦截检测 ---------- */
const siteBoot = window.__SITE_BOOT__ || null;
if (siteBoot) {
  // 服务端已经把资料渲染进 HTML；这里同步状态并立刻显示公告，避免首屏空档
  applySiteInfo(siteBoot);
}

let adsScriptLoaded = false;

function applyIcp(icp) {
  const foot = $('.site-footer');
  if (!foot) return;
  let link = document.getElementById('siteIcp');
  if (icp && icp.enabled && icp.number) {
    if (!link) {
      const wrap = document.createElement('span');
      wrap.className = 'footer-icp';
      wrap.innerHTML = ' · ';
      link = document.createElement('a');
      link.id = 'siteIcp';
      link.className = 'footer-icp-link';
      link.target = '_blank';
      link.rel = 'noopener noreferrer nofollow';
      wrap.appendChild(link);
      foot.firstElementChild.appendChild(wrap);
    }
    link.href = icp.link || 'https://beian.miit.gov.cn/';
    link.textContent = icp.number;
  } else if (link) {
    const wrap = link.closest('.footer-icp');
    (wrap || link).remove();
  }
}

/* 把一段 HTML 插进容器；其中的 <script> 重新创建一遍才会执行（管理员自己填的内容） */
function injectHtmlWithScripts(target, html) {
  if (!target) return;
  // 静态导出到 Cloudflare Pages 时，旧版 HTML 广告里的 /media/… 也要指回后端
  target.innerHTML = absoluteMediaInHtml(html || '');
  Array.from(target.querySelectorAll('script')).forEach((old) => {
    const fresh = document.createElement('script');
    Array.from(old.attributes).forEach((attr) => fresh.setAttribute(attr.name, attr.value));
    fresh.textContent = old.textContent;
    old.replaceWith(fresh);
  });
  target.hidden = !target.innerHTML.trim();
}

/* ---------- 结构化广告（图片 / 纯文字，多条轮换） ---------- */
const adTimers = { top: 0, post: 0 };

function clearAdTimer(key) {
  if (adTimers[key]) {
    clearTimeout(adTimers[key]);
    adTimers[key] = 0;
  }
}

function safeAdLink(link) {
  const v = String(link || '').trim();
  if (!v) return '';
  // 反斜杠会被浏览器当成斜杠，可能把站内路径变成站外跳转；控制字符也不接受
  if (/[\\\u0000-\u001f\u007f]/.test(v)) return '';
  if (v.startsWith('//')) return '';
  if (v.startsWith('/')) return v;
  try {
    const u = new URL(v);
    return (u.protocol === 'http:' || u.protocol === 'https:') ? v : '';
  } catch (e) {
    return '';
  }
}

function buildAdNode(item) {
  const text = item && item.kind === 'text';
  let href = safeAdLink(item && item.link);
  // 静态托管时站内媒体链接要指回后端；普通站内文章链接仍留在当前站
  if (href && API_BASE && href.startsWith('/media/')) href = API_BASE + href;
  const node = document.createElement(href ? 'a' : 'div');
  // 类名不要改回 ad-*：广告拦截器的 cosmetic filter 会按 .ad-slot / .ad-* 隐藏
  node.className = 'listing-slide ' + (text ? 'listing-item-text' : 'listing-item-image');
  if (href) {
    node.href = href;
    if (/^https?:/i.test(href)) {
      node.target = '_blank';
      node.rel = 'noopener noreferrer nofollow sponsored';
    }
  }
  if (text) {
    const copy = String(item.text || '').trim();
    const span = document.createElement('span');
    span.className = 'listing-copy';
    span.textContent = copy;
    // 版面只显示前几行，鼠标悬停时仍能看到完整文案
    if (copy) node.title = copy;
    node.appendChild(span);
  } else {
    const img = document.createElement('img');
    img.className = 'listing-img';
    img.src = mediaURL(Number(item.media_id));
    img.alt = item.alt || '广告';
    img.loading = 'lazy';
    img.decoding = 'async';
    img.draggable = false;
    img.addEventListener('error', () => { node.classList.add('is-broken'); img.hidden = true; });
    node.appendChild(img);
  }
  const tag = document.createElement('span');
  tag.className = 'listing-tag';
  tag.textContent = '广告';
  node.appendChild(tag);
  return node;
}

function renderAdSlot(slot, key, items, rotate) {
  clearAdTimer(key);
  slot.innerHTML = '';
  if (!Array.isArray(items) || !items.length) {
    slot.hidden = true;
    return;
  }
  const wrap = document.createElement('div');
  wrap.className = 'listing-rotator';
  const slides = [];
  let first = true;
  items.forEach((item) => {
    if (!item || (item.kind !== 'text' && !item.media_id)) return;
    if (item.kind === 'text' && !String(item.text || '').trim()) return;
    const node = buildAdNode(item);
    node.classList.toggle('is-active', first);
    node.setAttribute('aria-hidden', first ? 'false' : 'true');
    first = false;
    slides.push(node);
    wrap.appendChild(node);
  });
  if (!slides.length) {
    slot.hidden = true;
    return;
  }

  const many = slides.length > 1;
  let dots = null;
  if (many) {
    // 小圆点既是位置提示，也是桌面端/键盘用户的切换按钮。
    dots = document.createElement('div');
    dots.className = 'listing-dots';
    dots.setAttribute('role', 'group');
    dots.setAttribute('aria-label', '选择广告');
    slides.forEach((_, i) => {
      const dot = document.createElement('button');
      dot.type = 'button';
      dot.className = 'listing-dot';
      dot.setAttribute('aria-label', '第 ' + (i + 1) + ' 条广告');
      dot.setAttribute('aria-current', i === 0 ? 'true' : 'false');
      dots.appendChild(dot);
    });
    wrap.appendChild(dots);
    wrap.tabIndex = 0;
    wrap.setAttribute('role', 'group');
    wrap.setAttribute('aria-roledescription', '轮播');
    wrap.setAttribute('aria-label', '广告轮播，可左右滑动切换');
  } else {
    wrap.tabIndex = -1;
  }

  slot.appendChild(wrap);
  slot.hidden = false;
  if (!many) return;

  const ms = Math.max(3, Math.min(60, Number(rotate) || 6)) * 1000;
  let index = 0;
  let paused = false;
  let timer = 0;
  let drag = null;
  let suppressClickUntil = 0;

  const hiddenSection = () => !!(slot.closest && slot.closest('section[hidden]'));
  const inactive = () => document.hidden || hiddenSection() || slot.hidden;

  function applyIndex(next) {
    const total = slides.length;
    next = ((next % total) + total) % total;
    if (next === index) return;
    slides[index].classList.remove('is-active');
    slides[index].setAttribute('aria-hidden', 'true');
    index = next;
    slides[index].classList.add('is-active');
    slides[index].setAttribute('aria-hidden', 'false');
    if (dots) {
      Array.from(dots.children).forEach((dot, i) => {
        dot.setAttribute('aria-current', i === index ? 'true' : 'false');
      });
    }
  }

  function schedule() {
    if (timer) { clearTimeout(timer); timer = 0; }
    adTimers[key] = 0;
    if (!many || paused) return;
    timer = setTimeout(tick, ms);
    adTimers[key] = timer;
  }

  function tick() {
    timer = 0;
    adTimers[key] = 0;
    if (paused) return;
    // 标签页在后台、或当前视图被切走时先不换；每秒重试，回到前台/视图后自然恢复
    if (inactive()) {
      timer = setTimeout(tick, 1000);
      adTimers[key] = timer;
      return;
    }
    applyIndex(index + 1);
    schedule();
  }

  function go(delta) {
    applyIndex(index + delta);
    schedule();
  }

  function setPaused(value) {
    paused = !!value;
    if (paused) {
      if (timer) { clearTimeout(timer); timer = 0; adTimers[key] = 0; }
    } else {
      schedule();
    }
  }

  if (dots) {
    dots.addEventListener('click', (e) => {
      const dot = e.target.closest ? e.target.closest('.listing-dot') : null;
      if (!dot || !dots.contains(dot)) return;
      e.preventDefault();
      e.stopPropagation();
      go(Array.prototype.indexOf.call(dots.children, dot) - index);
    });
  }

  wrap.addEventListener('keydown', (e) => {
    if (e.key === 'ArrowLeft') { e.preventDefault(); go(-1); }
    else if (e.key === 'ArrowRight') { e.preventDefault(); go(1); }
  });

  // 鼠标拖拽和手指滑动共用 Pointer Events；touch-action: pan-y 保证竖直滚动不被拦截。
  wrap.addEventListener('pointerdown', (e) => {
    if (e.pointerType === 'mouse' && e.button !== 0) return;
    if (e.target.closest && e.target.closest('.listing-dot, .listing-dots')) return;
    if (drag) return;
    drag = { id: e.pointerId, x: e.clientX, y: e.clientY, dx: 0, active: false };
  });

  wrap.addEventListener('pointermove', (e) => {
    if (!drag || e.pointerId !== drag.id) return;
    const dx = e.clientX - drag.x;
    const dy = e.clientY - drag.y;
    if (!drag.active) {
      // 先判断横向意图，避免用户上下滚动页面时误切换广告
      if (Math.abs(dx) < 10 || Math.abs(dx) <= Math.abs(dy)) return;
      drag.active = true;
      setPaused(true);
      wrap.classList.add('is-dragging');
      try { wrap.setPointerCapture(e.pointerId); } catch (err) { /* ignore */ }
    }
    drag.dx = dx;
    wrap.style.setProperty('--listing-drag', Math.max(-90, Math.min(90, dx)) + 'px');
    if (e.cancelable) e.preventDefault();
  });

  function finishDrag(e) {
    if (!drag || (e && e.pointerId !== undefined && e.pointerId !== drag.id)) return;
    const dx = drag.dx;
    const moved = drag.active;
    drag = null;
    wrap.classList.remove('is-dragging');
    wrap.style.removeProperty('--listing-drag');
    if (e && e.pointerId !== undefined) {
      try { wrap.releasePointerCapture(e.pointerId); } catch (err) { /* ignore */ }
    }
    if (moved) {
      // 拖拽结束后浏览器还会补发一次 click；暂时吞掉，避免误打开广告链接
      suppressClickUntil = Date.now() + 350;
      if (dx <= -36) go(1);
      else if (dx >= 36) go(-1);
    }
    setPaused(false);
  }

  wrap.addEventListener('pointerup', finishDrag);
  wrap.addEventListener('pointercancel', finishDrag);
  wrap.addEventListener('lostpointercapture', finishDrag);
  wrap.addEventListener('dragstart', (e) => e.preventDefault());
  wrap.addEventListener('click', (e) => {
    if (Date.now() < suppressClickUntil) {
      e.preventDefault();
      e.stopPropagation();
    }
  }, true);

  // 注意：不要再因为 prefers-reduced-motion 直接关掉自动轮换。
  // 之前在「减少动态效果」的系统上会永远停在第 1 条，表现就是“只显示一条”。
  // 该偏好只影响 CSS 过渡（见 blog.css），轮换本身照常进行。
  schedule();
}

function loadAdsScript(script) {
  script = String(script || '').trim();
  if (!script || adsScriptLoaded) return;
  adsScriptLoaded = true;
  try {
    const host = document.createElement('div');
    host.className = 'listing-script-host';
    host.hidden = true;
    document.body.appendChild(host);
    injectHtmlWithScripts(host, script);
    // injectHtmlWithScripts 会按内容取消 hidden；脚本宿主必须始终不可见
    host.hidden = true;
  } catch (e) { /* 第三方脚本失败不影响阅读 */ }
}

function applyAds(ads, renderOnly) {
  const enabled = !!(ads && ads.enabled);
  const homeItems = enabled && Array.isArray(ads.home_ads) ? ads.home_ads : [];
  const postItems = enabled && Array.isArray(ads.post_ads) ? ads.post_ads : [];
  const rotate = ads ? ads.rotate : 6;
  const hasHtml = (v) => typeof v === 'string' && !!v.trim();

  const top = $('#listingTopSlot');
  if (top) {
    if (homeItems.length) {
      renderAdSlot(top, 'top', homeItems, rotate);
    } else {
      clearAdTimer('top');
      if (enabled && hasHtml(ads.top) && !renderOnly) injectHtmlWithScripts(top, ads.top);
      else { top.hidden = true; top.innerHTML = ''; }
    }
  }

  const post = $('#listingPostSlot');
  if (post) {
    if (postItems.length) {
      renderAdSlot(post, 'post', postItems, rotate);
    } else {
      clearAdTimer('post');
      if (enabled && hasHtml(ads.post) && !renderOnly) injectHtmlWithScripts(post, ads.post);
      else { post.hidden = true; post.innerHTML = ''; }
    }
  }

  const hasAds = enabled && (homeItems.length || postItems.length ||
    hasHtml(ads.top) || hasHtml(ads.post) || hasHtml(ads.script));
  // 首帧只负责把广告画出来；第三方脚本和拦截检测等 /api/site/meta 回来后再跑，
  // 避免在入口验证之前加载广告脚本，也避免两个全屏提示抢层级。
  if (renderOnly) return;
  // 让旧的「检测到广告 / 跟踪器拦截」提示知道：广告拦截守卫是否已经接管，
  // 避免两个全屏提示叠在一起。
  const guard = enabled && hasAds && !!ads.block_adblock;
  window.__MYBLOG_ADBLOCK_STATE__ = { ready: true, enabled: enabled, block: guard };
  if (hasAds) loadAdsScript(ads.script);
  // 只有真的放了广告才检测拦截；否则开关开着也不会骚扰正常访客
  if (guard) checkAdblock();
  else showAdblockLock(false);
}

function detectAdblock() {
  return new Promise((resolve) => {
    if (!document.body || document.hidden) { resolve(false); return; }
    const bait = document.createElement('div');
    // 不要带 adsbygoogle：AdSense 自己的脚本可能会隐藏/接管这类节点，
    // 会误判成“访客装了拦截器”。只用最通用的广告类名做 cosmetic 探测。
    bait.className = 'adsbox ad-banner ad-placement';
    bait.setAttribute('aria-hidden', 'true');
    bait.style.cssText = 'position:absolute;left:-9999px;top:-9999px;width:12px;height:12px;pointer-events:none';
    const control = document.createElement('div');
    control.setAttribute('aria-hidden', 'true');
    control.style.cssText = 'position:absolute;left:-9999px;top:-9999px;width:12px;height:12px;pointer-events:none';
    document.body.appendChild(bait);
    document.body.appendChild(control);
    setTimeout(() => {
      let blocked = false;
      if (document.hidden) {
        if (bait.parentNode) bait.parentNode.removeChild(bait);
        if (control.parentNode) control.parentNode.removeChild(control);
        resolve(false);
        return;
      }
      try {
        const cs = getComputedStyle(bait);
        const ccs = getComputedStyle(control);
        // 如果连没有广告类名的对照节点都量不到（例如页面被隐藏），
        // 就不能据此判断访客装了广告拦截器，否则会把正常阅读者锁在门外。
        const measurable = control.offsetHeight > 0 && ccs.display !== 'none' && ccs.visibility !== 'hidden';
        blocked = measurable && (bait.offsetHeight === 0 || bait.clientHeight === 0 ||
          cs.display === 'none' || cs.visibility === 'hidden');
      } catch (e) {
        blocked = false;
      } finally {
        if (bait.parentNode) bait.parentNode.removeChild(bait);
        if (control.parentNode) control.parentNode.removeChild(control);
      }
      resolve(blocked);
    }, 320);
  });
}

function showAdblockLock(show) {
  const overlay = $('#readingShield');
  if (!overlay) return;
  overlay.hidden = !show;
  document.body.classList.toggle('reading-shield-lock', !!show);
  if (show) {
    const btn = $('#readingShieldRetry');
    if (btn) btn.focus({ preventScroll: true });
  }
}

let adblockPending = null;
async function checkAdblock() {
  // 重试按钮 / 配置加载可能并发触发；复用同一次探测，避免反复创建
  // 隐藏的探测节点和 320ms 定时器。
  if (adblockPending) return adblockPending;
  adblockPending = detectAdblock()
    .then((blocked) => { showAdblockLock(blocked); return blocked; })
    .finally(() => { adblockPending = null; });
  return adblockPending;
}

const readingShieldRetry = $('#readingShieldRetry');
if (readingShieldRetry) {
  readingShieldRetry.addEventListener('click', async () => {
    const blocked = await checkAdblock();
    if (blocked) snack('还是检测到广告拦截，请把本站加入白名单后重试');
  });
}

// 首帧广告由服务端塞进 __SITE_BOOT__，先只渲染；随后 /api/site/meta 再跑脚本和拦截检测
if (siteBoot && siteBoot.ads) applyAds(siteBoot.ads, true);

async function loadSiteMeta() {
  try {
    const meta = await api('/api/site/meta');
    if (!meta) return;
    if (meta.icp) applyIcp(meta.icp);
    if (meta.ads) applyAds(meta.ads);
    if (meta.author || meta.announcement || meta.friends || meta.album) applySiteInfo(meta);
  } catch (e) { /* 拿不到配置不影响阅读 */ }
}

hydrateIcons(document);
if (theme && theme.init) theme.init(); // 主题由 shared/theme.js 自绘，这里只确保图标已就绪
setText('footYear', String(new Date().getFullYear()));
boot();
