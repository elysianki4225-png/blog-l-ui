/* 我的博客 —— 管理后台逻辑（原生 JS，单状态源 + 事件委托，无内存泄漏） */
'use strict';

const $ = (s, r) => (r || document).querySelector(s);
const $$ = (s, r) => Array.from((r || document).querySelectorAll(s));
const esc = (s) => String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
// Associate switch controls with their visible setting title for screen readers.
$$('.setting-row .switch input[type="checkbox"]').forEach((input) => {
  if (input.hasAttribute('aria-label') || input.hasAttribute('aria-labelledby')) return;
  const title = input.closest('.setting-row')?.querySelector('.lbl b')?.textContent?.trim();
  if (title) input.setAttribute('aria-label', title);
});
const fmtNum = (n) => Number(n || 0).toLocaleString('zh-CN');
const fmtBytes = (n) => {
  n = Number(n || 0);
  if (n < 1024) return n + ' B';
  if (n < 1024 * 1024) return (n / 1024).toFixed(1) + ' KB';
  if (n < 1024 * 1024 * 1024) return (n / 1024 / 1024).toFixed(2) + ' MB';
  return (n / 1024 / 1024 / 1024).toFixed(2) + ' GB';
};
const parseISODate = (iso) => {
  const s = String(iso || '').trim().replace(' ', 'T');
  if (!s) return null;
  if (/^\d{4}-\d{2}-\d{2}$/.test(s)) return new Date(s + 'T00:00:00');
  return new Date(/(?:Z|[+-]\d{2}:?\d{2})$/i.test(s) ? s : s + 'Z');
};
const fmtDateTime = (iso) => {
  if (!iso) return '–';
  const d = parseISODate(iso);
  if (!d || isNaN(d)) return String(iso).replace('T', ' ').slice(0, 16);
  return d.toLocaleString('zh-CN', { hour12: false, month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit' });
};
/* 服务端时间统一按 UTC 存储；访问与封禁列表按管理员浏览器所在时区展示，
   悬停时再给出 UTC 原始时间，避免不同时区的管理员看错。 */
const fmtLocalTime = (iso, opts = {}) => {
  const d = parseISODate(iso);
  if (!d || isNaN(d)) return String(iso || '').replace('T', ' ').slice(0, opts.seconds ? 19 : 16);
  const p = (n) => String(n).padStart(2, '0');
  const date = opts.year
    ? `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}`
    : `${p(d.getMonth() + 1)}-${p(d.getDate())}`;
  return `${date} ${p(d.getHours())}:${p(d.getMinutes())}${opts.seconds ? ':' + p(d.getSeconds()) : ''}`;
};
const utcHint = (iso) => {
  const d = parseISODate(iso);
  if (!d || isNaN(d)) return String(iso || '').replace('T', ' ').slice(0, 19);
  return d.toISOString().replace('T', ' ').slice(0, 19) + ' UTC';
};
const fmtDayShort = (isoDay) => { const [, m, d] = String(isoDay).split('-'); return `${Number(m)}/${Number(d)}`; };

/* ---------- 主题（亮 / 暗 / 跟随设备，见 shared/theme.js） ---------- */
const theme = window.ThemeEngine;

/* ---------- API ---------- */
class ApiError extends Error { constructor(msg, status) { super(msg); this.status = status; } }
async function api(path, options = {}) {
  const opts = Object.assign({ credentials: 'same-origin' }, options);
  const timeoutMs = Number(opts.timeout || 12000);
  delete opts.timeout;
  if (opts.body && !(opts.body instanceof FormData) && typeof opts.body !== 'string') opts.body = JSON.stringify(opts.body);
  if (opts.body && typeof opts.body === 'string') opts.headers = Object.assign({ 'Content-Type': 'application/json' }, opts.headers);
  // 默认 12 秒硬超时（调用方可传 timeout）：任何悬挂的请求都会被中止并抛出可读错误，不会永远停在转圈/骨架页
  const ctrl = new AbortController();
  const timer = setTimeout(() => ctrl.abort(), timeoutMs);
  opts.signal = ctrl.signal;
  try {
    const res = await fetch(path, opts);
    // 必须 await：否则 finally 会在响应头到达时就清掉超时计时器，
    // 服务器若在响应体阶段卡住，前端会永远等下去。
    return await handleApiResponse(res, path);
  } catch (e) {
    if (e && (e.name === 'AbortError' || /aborted/i.test(String(e.message || '')))) {
      throw new ApiError(`请求超时：${Math.round(timeoutMs / 1000)} 秒没有响应，检查网络后重试`, 0);
    }
    if (e instanceof ApiError) throw e;
    throw new ApiError('网络好像断了，检查一下连接再重试', 0);
  } finally { clearTimeout(timer); }
}
function uploadWithProgress(path, formData, options = {}) {
  const timeout = Number(options.timeout || 600000);
  const onProgress = typeof options.onProgress === 'function' ? options.onProgress : null;
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    xhr.open('POST', path, true);
    xhr.withCredentials = true;
    xhr.timeout = timeout;
    xhr.setRequestHeader('Accept', 'application/json');
    if (xhr.upload && onProgress) {
      xhr.upload.onprogress = (e) => {
        if (e.lengthComputable) {
          try { onProgress(e.loaded, e.total); } catch (err) { /* 进度 UI 出错不影响上传 */ }
        }
      };
    }
    xhr.onload = () => {
      let data = null;
      try {
        const ct = xhr.getResponseHeader('content-type') || '';
        data = ct.includes('application/json') ? JSON.parse(xhr.responseText || 'null') : xhr.responseText;
      } catch (e) { /* 非 JSON 响应 */ }
      if (xhr.status === 401) {
        enterLogin('登录已过期，请重新登录');
        reject(new ApiError('登录已过期，请重新登录', 401));
        return;
      }
      if (xhr.status < 200 || xhr.status >= 300) {
        let msg = HTTP_HINT[xhr.status] || '上传没有成功，稍后再试';
        if (data && typeof data.detail === 'string' && data.detail.trim()) msg = data.detail;
        else if (data && Array.isArray(data.detail) && data.detail.length) {
          const fields = data.detail.slice(0, 3).map((d) => (d.loc || []).filter((x) => !['body', 'query', 'path'].includes(x)).join('.')).filter(Boolean);
          msg = fields.length ? `这些字段要检查一下：${fields.join('、')}` : (HTTP_HINT[422] || msg);
        }
        reject(new ApiError(msg, xhr.status));
        return;
      }
      resolve(data);
    };
    xhr.onerror = () => reject(new ApiError('网络好像断了，检查一下连接再重试', 0));
    xhr.ontimeout = () => reject(new ApiError(`上传超时：${Math.round(timeout / 1000)} 秒没有完成，检查网络或换个小一点的文件`, 0));
    xhr.onabort = () => reject(new ApiError('上传已取消', 0));
    xhr.send(formData);
  });
}

let uploadProgressTimer = null;
let lastUploadAnnounceBucket = -1;
function showUploadProgress(name) {
  clearTimeout(uploadProgressTimer);
  uploadProgressTimer = null;
  const box = $('#uploadProgress');
  if (!box) return;
  $('#uploadProgressName').textContent = name || '正在上传…';
  $('#uploadProgressPct').textContent = '0%';
  $('#uploadProgressBar').style.width = '0%';
  $('#uploadProgressBar').parentElement?.setAttribute('aria-valuenow', '0');
  $('#uploadProgressHint').textContent = '准备上传…';
  $('#uploadProgressAnnounce').textContent = `开始上传：${name || '文件'}`;
  lastUploadAnnounceBucket = -1;
  box.hidden = false;
}
function setUploadProgress(loaded, total) {
  const bar = $('#uploadProgressBar');
  if (!bar) return;
  const hasTotal = Number(total) > 0;
  const pct = hasTotal ? Math.max(0, Math.min(100, Math.round((Number(loaded) / Number(total)) * 100))) : 0;
  bar.style.width = pct + '%';
  if (hasTotal) bar.parentElement?.setAttribute('aria-valuenow', String(pct));
  else bar.parentElement?.removeAttribute('aria-valuenow');
  $('#uploadProgressPct').textContent = hasTotal ? pct + '%' : '上传中';
  $('#uploadProgressHint').textContent = hasTotal
    ? (pct >= 100 ? '文件已传完，服务器正在处理…' : `${fmtBytes(loaded)} / ${fmtBytes(total)}`)
    : '正在上传…';
  if (hasTotal) {
    const bucket = Math.floor(pct / 10) * 10;
    if (bucket > lastUploadAnnounceBucket || pct >= 100) {
      $('#uploadProgressAnnounce').textContent = pct >= 100 ? '文件已传完，服务器正在处理' : `上传进度 ${bucket}%`;
      lastUploadAnnounceBucket = bucket;
    }
  }
}
function hideUploadProgress(delay = 0) {
  clearTimeout(uploadProgressTimer);
  const box = $('#uploadProgress');
  if (!box) return;
  const doHide = () => { box.hidden = true; };
  if (delay > 0) uploadProgressTimer = setTimeout(doHide, delay);
  else doHide();
}
async function uploadFormWithProgress(path, formData, label, timeout = 600000) {
  showUploadProgress(label);
  try {
    const r = await uploadWithProgress(path, formData, { timeout, onProgress: setUploadProgress });
    setUploadProgress(1, 1);
    $('#uploadProgressHint').textContent = '上传完成';
    hideUploadProgress(700);
    return r;
  } catch (e) {
    hideUploadProgress(0);
    throw e;
  }
}

function setButtonBusy(btn, label = '处理中…') {
  if (!btn) return () => {};
  const html = btn.innerHTML;
  const wasDisabled = btn.disabled;
  btn.disabled = true;
  btn.setAttribute('aria-busy', 'true');
  if (label) btn.textContent = label;
  let done = false;
  return () => {
    if (done) return;
    done = true;
    btn.disabled = wasDisabled;
    btn.removeAttribute('aria-busy');
    btn.innerHTML = html;
    if (window.hydrateIcons) hydrateIcons(btn);
  };
}

const HTTP_HINT = {
  400: '填写的内容有点问题，检查一下再保存',
  401: '登录已过期，请重新登录',
  403: '当前账号没有这个权限',
  404: '找不到这个内容，可能已经被删除了',
  405: '这个操作不支持',
  409: '这个内容已经存在，换一个再试',
  413: '文件太大了，换个小一点的',
  422: '填写的内容格式不对',
  429: '操作太频繁，等一会儿再试',
  500: '服务器出了点问题，稍后再试',
  502: '服务器暂时连不上，稍后再试',
  503: '服务正在重启，稍等几秒再刷新',
};
async function handleApiResponse(res, path = '') {
  // 登录接口的 401 是「用户名或密码错误」，不能当成会话过期把登录页重刷一遍，
  // 否则用户永远看不到后端返回的真实提示。
  if (res.status === 401 && path !== '/api/admin/login') {
    enterLogin('登录已过期，请重新登录');
    throw new ApiError('登录已过期，请重新登录', 401);
  }
  if (!res.ok) {
    let msg = HTTP_HINT[res.status] || '请求没有成功，稍后再试';
    try {
      const j = await res.json();
      if (j && typeof j.detail === 'string' && j.detail.trim()) msg = j.detail;
      else if (j && Array.isArray(j.detail) && j.detail.length) {
        const fields = j.detail.slice(0, 3).map((d) => (d.loc || []).filter((x) => !['body', 'query', 'path'].includes(x)).join('.')).filter(Boolean);
        msg = fields.length ? `这些字段要检查一下：${fields.join('、')}` : HTTP_HINT[422];
      }
    } catch (e) { /* 响应不是 JSON，用上面的通用说法 */ }
    throw new ApiError(msg, res.status);
  }
  const ct = res.headers.get('content-type') || '';
  return ct.includes('application/json') ? res.json() : res.text();
}

let snackTimer = null;
function snack(msg) {
  const el = $('#snackbar');
  el.textContent = msg;
  el.classList.add('show');
  clearTimeout(snackTimer);
  snackTimer = setTimeout(() => el.classList.remove('show'), 3600);
}

/* ---------- 对话框 ---------- */
const dialogScrim = $('#dialogScrim');
const dialogBox = $('#dialogBox');
let dialogResolver = null;
let dialogCloseTimer = null;
let dialogReturnFocus = null;
let bulkCreatePending = false;
function modalFocusables(dialog) {
  return Array.from(dialog.querySelectorAll('a[href], button:not([disabled]), input:not([type="hidden"]):not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])'))
    .filter((el) => !el.hidden && el.getAttribute('aria-hidden') !== 'true' && el.getClientRects().length > 0);
}
function activeModalDialog() {
  if (dialogScrim.classList.contains('open')) return dialogBox;
  const overlay = document.querySelector('.picker-scrim:not([hidden]), .migrate-scrim:not([hidden])');
  if (overlay) return overlay.querySelector('[role="dialog"]');
  // The mobile navigation drawer is a visual overlay too; keep keyboard focus in it
  // until Escape or a navigation choice closes it and restores the hamburger focus.
  return isMobileNav() && mobileNavOpen() ? $('#sidenav') : null;
}
function setModalBackgroundInert(active) {
  const app = $('#viewApp');
  if (!app) return;
  if ('inert' in app) app.inert = !!active;
  else if (active) app.setAttribute('aria-hidden', 'true');
  else app.removeAttribute('aria-hidden');
}
const auxiliaryModalReturnFocus = new WeakMap();
function openAuxiliaryModal(overlay, focusSelector) {
  const dialog = overlay.querySelector('[role="dialog"]');
  if (overlay.hidden) auxiliaryModalReturnFocus.set(overlay, document.activeElement);
  overlay.hidden = false;
  const target = (focusSelector && dialog.querySelector(focusSelector)) || modalFocusables(dialog)[0] || dialog;
  if (!target.hasAttribute('tabindex') && target === dialog) target.tabIndex = -1;
  try { target.focus({ preventScroll: true }); } catch (e) { target.focus(); }
  setModalBackgroundInert(true);
}
function closeAuxiliaryModal(overlay) {
  if (!overlay || overlay.hidden) return;
  overlay.hidden = true;
  setModalBackgroundInert(!!activeModalDialog());
  const target = auxiliaryModalReturnFocus.get(overlay);
  auxiliaryModalReturnFocus.delete(overlay);
  if (target && target.isConnected) {
    try { target.focus({ preventScroll: true }); } catch (e) { target.focus(); }
  }
}
function openDialog(html, extraClass = '') {
  // 上一个 confirm 还没被用户选择就被新弹层顶掉时，先把它的 Promise 结束掉，
  // 否则 dialogResolver 被覆盖，旧的 await 永远挂着（闭包 / 调用栈一起泄漏）。
  if (dialogScrim.classList.contains('open')) closeDialog(null);
  else if (!dialogCloseTimer) dialogReturnFocus = document.activeElement;
  clearTimeout(dialogCloseTimer);
  dialogCloseTimer = null;
  dialogBox.tabIndex = -1;
  dialogBox.className = 'dialog' + (extraClass ? ' ' + extraClass : '');
  dialogBox.innerHTML = html;
  const heading = dialogBox.querySelector('h1, h2, h3');
  if (heading) {
    if (!heading.id) heading.id = 'adminDialogHeading';
    dialogScrim.setAttribute('aria-labelledby', heading.id);
    dialogScrim.removeAttribute('aria-label');
  } else {
    dialogScrim.setAttribute('aria-label', '对话框');
    dialogScrim.removeAttribute('aria-labelledby');
  }
  dialogScrim.setAttribute('aria-hidden', 'false');
  dialogScrim.classList.add('open');
  const initialFocus = dialogBox.querySelector('[autofocus]') || modalFocusables(dialogBox)[0];
  try { (initialFocus || dialogBox).focus({ preventScroll: true }); } catch (e) { (initialFocus || dialogBox).focus(); }
  setModalBackgroundInert(true);
  return dialogBox;
}
function closeDialog(result) {
  const focusWasInside = dialogBox.contains(document.activeElement);
  // 先把 open 拿掉，让遮罩和卡片走完退场过渡；内容延后清空，关闭时不再“啪”地消失
  dialogScrim.classList.remove('open');
  clearTimeout(dialogCloseTimer);
  dialogCloseTimer = setTimeout(() => {
    if (!dialogScrim.classList.contains('open')) {
      dialogBox.innerHTML = '';
      // 等内容移除、焦点自然回到 body 后再从无障碍树隐藏，避免 aria-hidden 包住焦点
      dialogScrim.setAttribute('aria-hidden', 'true');
      setModalBackgroundInert(!!activeModalDialog());
      if (focusWasInside || document.activeElement === document.body) {
        const target = dialogReturnFocus && dialogReturnFocus.isConnected ? dialogReturnFocus : $('#adminMain');
        try { target?.focus({ preventScroll: true }); } catch (e) { target?.focus(); }
      }
      dialogReturnFocus = null;
      dialogCloseTimer = null;
    }
  }, 240);
  if (dialogResolver) { const r = dialogResolver; dialogResolver = null; r(result); }
}
function confirmDialog({ title, bodyHTML = '', confirmLabel = '确定', cancelLabel = '取消', danger = false }) {
  return new Promise((resolve) => {
    const box = openDialog(`
      <h2>${esc(title)}</h2>
      ${bodyHTML ? `<div style="font-size:14px;line-height:1.8;color:var(--md-on-surface-variant)">${bodyHTML}</div>` : ''}
      <div class="dialog-actions">
        <button class="btn btn-text" data-dialog-cancel>${esc(cancelLabel)}</button>
        <button class="btn ${danger ? 'btn-danger' : 'btn-filled'}" data-dialog-confirm>${esc(confirmLabel)}</button>
      </div>`);
    dialogResolver = resolve;
    box.querySelector('[data-dialog-cancel]').addEventListener('click', () => closeDialog(false));
    box.querySelector('[data-dialog-confirm]').addEventListener('click', () => closeDialog(true));
  });
}
function showInfoDialog(title, bodyHTML = '') {
  const box = openDialog(`
    <h2>${esc(title)}</h2>
    ${bodyHTML ? `<div style="font-size:14px;line-height:1.8;color:var(--md-on-surface-variant)">${bodyHTML}</div>` : ''}
    <div class="dialog-actions">
      <button class="btn btn-filled" data-dialog-ok>知道了</button>
    </div>`);
  box.querySelector('[data-dialog-ok]').addEventListener('click', () => closeDialog(true));
}
dialogScrim.addEventListener('click', (e) => { if (e.target === dialogScrim && !bulkCreatePending) closeDialog(null); });
document.addEventListener('keydown', (event) => {
  const modal = activeModalDialog();
  if (!modal) return;
  if (event.key === 'Tab') {
    const items = modalFocusables(modal);
    if (!items.length) {
      event.preventDefault();
      if (!modal.hasAttribute('tabindex')) modal.tabIndex = -1;
      modal.focus();
      return;
    }
    const first = items[0];
    const last = items[items.length - 1];
    if (event.shiftKey && (document.activeElement === first || !modal.contains(document.activeElement))) {
      event.preventDefault(); last.focus();
    } else if (!event.shiftKey && (document.activeElement === last || !modal.contains(document.activeElement))) {
      event.preventDefault(); first.focus();
    }
    return;
  }
  if (event.key === 'Escape' && !bulkCreatePending) {
    if (dialogScrim.classList.contains('open')) closeDialog(null);
    else if ($('#albumPicker') && !$('#albumPicker').hidden) closeAlbumPicker();
    else if ($('#coverPicker') && !$('#coverPicker').hidden) closeCoverPicker();
    else if (mobileNavOpen()) closeMobileNav();
  }
});

/* 站内单选弹层：不用浏览器原生 select / option 列表，手机和桌面都是同一套 UI */
function optionPickerDialog({ title, options, value, onPick, note = '' }) {
  const optionList = options || [];
  const hasSelectedOption = optionList.some((o) => String(o.value) === String(value));
  const items = optionList.map((o, index) => {
    const selected = String(o.value) === String(value);
    const tabbable = selected || (!hasSelectedOption && index === 0);
    return `<button class="option-picker-item" type="button" role="option" aria-selected="${selected}" tabindex="${tabbable ? '0' : '-1'}" data-value="${esc(o.value)}">
      <span class="option-picker-main"><b>${esc(o.label)}</b>${o.hint ? `<small>${esc(o.hint)}</small>` : ''}</span>
      <span class="option-radio" aria-hidden="true"></span>
    </button>`;
  }).join('');
  const box = openDialog(`
    <h2>${esc(title)}</h2>
    ${note ? `<p class="option-picker-note">${esc(note)}</p>` : ''}
    <div class="option-picker" role="listbox" aria-label="${esc(title)}">${items}</div>
    <div class="dialog-actions">
      <button class="btn btn-text" data-dialog-cancel>取消</button>
    </div>`);
  const optionButtons = Array.from(box.querySelectorAll('.option-picker-item'));
  optionButtons.forEach((btn, index) => {
    btn.addEventListener('click', () => {
      const picked = btn.dataset.value;
      closeDialog(picked);
      if (onPick) onPick(picked);
    });
    btn.addEventListener('keydown', (event) => {
      let nextIndex = index;
      if (event.key === 'ArrowDown' || event.key === 'ArrowRight') nextIndex = (index + 1) % optionButtons.length;
      else if (event.key === 'ArrowUp' || event.key === 'ArrowLeft') nextIndex = (index - 1 + optionButtons.length) % optionButtons.length;
      else if (event.key === 'Home') nextIndex = 0;
      else if (event.key === 'End') nextIndex = optionButtons.length - 1;
      else return;
      event.preventDefault();
      optionButtons.forEach((item, i) => { item.tabIndex = i === nextIndex ? 0 : -1; });
      optionButtons[nextIndex].focus();
    });
  });
  box.querySelector('[data-dialog-cancel]').addEventListener('click', () => closeDialog(null));
  const focusTarget = box.querySelector('.option-picker-item[aria-selected="true"]') || box.querySelector('.option-picker-item');
  if (focusTarget) focusTarget.focus();
}

function showPasswordsDialog(title, entries, extraHtml = '') {
  // entries: [{username, password}] —— 仅展示一次
  const lines = entries.map(e => `${e.username}  →  ${e.password}`).join('\n');
  const box = openDialog(`
    <h2>${esc(title)}</h2>
    ${entries.length ? '<p style="font-size:13px;color:var(--md-on-surface-variant);line-height:1.8">以下为自动生成的随机密码，<b>仅展示这一次</b>，请立即复制保存。</p><div class="generated-list" id="generatedList">' + esc(lines) + '</div>' : ''}
    ${extraHtml}
    <div class="dialog-actions">
      ${entries.length ? `<button class="btn btn-outlined" id="copyGeneratedBtn">${icon('copy', 'sm')}复制全部</button>` : ''}
      <button class="btn btn-filled" data-dialog-ok>知道了</button>
    </div>`);
  if (entries.length) $('#copyGeneratedBtn', box).addEventListener('click', async () => {
    try { await navigator.clipboard.writeText(lines); snack('已复制到剪贴板'); }
    catch (e) { snack('复制失败，请手动选择复制'); }
  });
  $('[data-dialog-ok]', box).addEventListener('click', () => closeDialog(true));
}

/* ---------- 视图切换 ---------- */
const views = { loading: $('#viewLoading'), setup: $('#viewSetup'), login: $('#viewLogin'), app: $('#viewApp') };
let bootSessionDone = false;
let activeLoginCleanup = null;
let loginAttemptSeq = 0;
function showView(name) {
  Object.entries(views).forEach(([k, el]) => { el.hidden = k !== name; });
  if (name !== 'loading') bootSessionDone = true;
}
// 登录响应缺 caps 时的兜底必须按角色完整映射。旧实现只给非 admin 一个 content，
// 副管理员重新登录后侧栏的设置 / 站点 / 存储都会消失，看起来就是「点了没反应」。
const ROLE_DEFAULT_CAPS = {
  admin: ['content', 'ip', 'settings', 'storage', 'site', 'network', 'backup', 'accounts'],
  manager: ['content', 'ip', 'settings', 'storage', 'site', 'network', 'backup'],
  editor: ['content'],
  viewer: [],
};
function capsForUser(user) {
  if (user && Array.isArray(user.caps)) return user.caps;
  return ROLE_DEFAULT_CAPS[user && user.role] || ROLE_DEFAULT_CAPS.viewer;
}
// 退出 / 会话过期 / 重新登录时，把上一次会话可能留下的遮罩、抽屉、上传浮层清掉；
// 否则透明遮罩会盖在登录页或新面板上，表现就是「按钮点不动」。
function resetTransientUI() {
  closeDialog(null);
  const dbox = $('#dialogBox');
  if (dbox) dbox.innerHTML = '';
  // 清理直接移除弹层会留下的延时焦点恢复，避免会话过期后焦点跳回隐藏的后台。
  clearTimeout(dialogCloseTimer);
  dialogCloseTimer = null;
  dialogReturnFocus = null;
  dialogScrim.classList.remove('open');
  dialogScrim.setAttribute('aria-hidden', 'true');
  const picker = $('#coverPicker');
  if (picker) picker.hidden = true;
  // 相册选择器是全屏遮罩（.picker-scrim，z-index 300），漏清会把登录页整个盖住：
  // 会话过期时它里面的媒体请求 401 → 回到登录页，但遮罩还活着 → 「第二次登录没反应」。
  closeAlbumPicker();
  const migrate = $('#migrateScrim');
  if (migrate) migrate.hidden = true;
  clearInterval(migratePollTimer);
  migratePollTimer = null;
  pickerOnPick = null;
  const upload = $('#uploadProgress');
  if (upload) upload.hidden = true;
  closeMobileNav();
  navResetSwipeStyles();
  navClickGuardUntil = 0;
  // 主题面板由 shared/theme.js 管理，不属于后台 dialogScrim；会话过期时它若仍打开，
  // z-index 高于登录卡片，会让登录按钮看得见却收不到点击。
  const themeDialog = $('.theme-dialog-scrim');
  if (themeDialog) themeDialog.hidden = true;
  document.body.classList.remove('theme-dialog-open', 'nav-open');
  // 所有覆盖层都已收起；尤其 cover/migrate 之前直接 hidden 时要解除 inert，
  // 否则重新登录后整个后台仍无法接收键盘或鼠标操作。
  setModalBackgroundInert(false);
}
// 站点名保存后，刷新时 /status 一到就写回标题和侧栏品牌；
// 否则后台会一直显示 HTML 里的初始「我的博客」，要等进入设置页才恢复。
function applySiteBrand(title) {
  const name = String(title || '').trim();
  if (!name) return;
  document.title = `${name} · 管理后台`;
  const brand = $('.sidenav-brand b');
  if (brand) brand.textContent = name;
  const input = $('#siteTitle');
  if (input && !input.matches(':focus')) input.value = name;
}
function enterLogin(msg) {
  // 中断旧会话期间遗留的登录忙碌态；旧请求的 finally 通过序号校验不会覆盖新提交状态。
  loginAttemptSeq += 1;
  if (activeLoginCleanup) {
    activeLoginCleanup();
    activeLoginCleanup = null;
  }
  resetTransientUI();
  const err = $('#loginError');
  if (err) err.textContent = '';
  const pass = $('#loginPass');
  if (pass) pass.value = '';
  const ts = $('#loginTs');
  const tsHint = $('#loginTsHint');
  if (ts) ts.hidden = true;
  if (tsHint) tsHint.hidden = true;
  loginTsToken = '';
  showView('login');
  if (msg) snack(msg);
}
function enterSetup() { resetTransientUI(); showView('setup'); }
function enterApp(user) {
  resetTransientUI();
  showView('app');
  $('#navUsername').textContent = user.username;
  $('#navAvatar').textContent = (user.username || '管').trim().charAt(0).toUpperCase();
  myCaps = new Set(capsForUser(user));
  $('#navRole').textContent = user.role_label || ROLE_LABELS[user.role] || '管理员';
  applyRoleUI();
  activatePage('dashboard');   // 概览数据由 activatePage 统一加载，避免重复请求
  // 若上次浏览器关闭时迁移正在进行，服务器仍在跑——这里恢复进度浮层
  if (!myCaps.has('storage')) return;
  api('/api/admin/storage/migrate/status').then(st => {
    if (st && st.state === 'running') {
      openMigrateOverlay(st.direction);
      updateMigrateUI(st);
      clearInterval(migratePollTimer);
      migratePollTimer = setInterval(pollMigrate, 600);
    }
  }).catch(() => {});
}

/* ---------- 导航 ---------- */
const pageTitles = {
  dashboard: '概览', posts: '文章管理', editor: '写文章', media: '媒体库',
  album: '相册', friends: '友链', comments: '留言管理',
  ip: '访问与 IP', accounts: '账号与权限', settings: '设置', sandwich: '三明治',
};
const paneTitles = {
  appearance: '外观与资料', site: '站点与访问', ads: '广告与备案',
  security: '安全与登录', storage: '存储与备份', network: '网络与代理',
};
const pageSubtitles = {
  dashboard: '今天的站点概况与运行状态',
  comments: '回复、隐藏、批量整理访客留言',
  posts: '管理文章、草稿、置顶与发布状态（点旗帜图标置顶）',
  editor: '写作、封面、标签与实时预览',
  media: '集中管理图片、视频与音频文件',
  album: '上传、说明与整理博客相册；一次只加载一页，照片再多也不卡',
  friends: '配置博客侧边栏展示的友情链接',
  ip: '访客日志、封禁记录与地区分布',
  accounts: '管理员账号、角色与登录设备',
  settings: '站点、安全、存储与网络配置',
  sandwich: '后厨特供，吃完再干活',
};
const paneSubtitles = {
  appearance: '头像、站点名称与主题外观',
  site: '域名、公告、端口与 TLS 证书',
  ads: '广告位与 ICP 备案信息',
  security: '登录验证、会话与审计日志',
  storage: 'Telegram 媒体存储、备份与迁移',
  network: '代理、CORS 与网络诊断',
};
// 左侧菜单 → 页面；带面板的菜单都落在 settings 页里，用 data-pane 切换卡片
const NAV_PAGE = {
  dashboard: 'dashboard', posts: 'posts', media: 'media', album: 'album', friends: 'friends',
  comments: 'comments', ip: 'ip', accounts: 'accounts',
  appearance: 'settings', site: 'settings', ads: 'settings',
  security: 'settings', storage: 'settings', network: 'settings', sandwich: 'sandwich',
};
const NAV_PANE = {
  appearance: 'appearance', site: 'site', ads: 'ads',
  security: 'security', storage: 'storage', network: 'network',
};
let currentPage = 'dashboard';
let currentPane = 'appearance';
let settingsLoaded = false;
let settingsLoading = false;
let myCaps = new Set();

function applyPane(pane) {
  if (pane) currentPane = pane;
  $$('.settings-grid .card[data-pane]').forEach((card) => {
    card.hidden = card.dataset.pane !== currentPane;
  });
}

function activatePage(name) {
  const page = NAV_PAGE[name] || name;
  currentPage = page;
  $$('.admin-page').forEach(p => p.classList.toggle('active', p.dataset.page === page));
  $$('.nav-item[data-nav]').forEach((n) => {
    const active = n.dataset.nav === name;
    n.classList.toggle('active', active);
    if (active) n.setAttribute('aria-current', 'page');
    else n.removeAttribute('aria-current');
  });
  let subtitle = '';
  if (page === 'settings') {
    applyPane(NAV_PANE[name] || currentPane);
    $('#pageTitle').textContent = paneTitles[currentPane] || '设置';
    subtitle = paneSubtitles[currentPane] || '站点配置';
  } else {
    $('#pageTitle').textContent = pageTitles[page] || '管理后台';
    subtitle = pageSubtitles[page] || '';
  }
  const subEl = $('#pageSubtitle');
  if (subEl) subEl.textContent = subtitle;
  closeMobileNav();
  if (page === 'dashboard') loadDashboard();
  if (page === 'media') loadMedia(mediaState.page || 1);
  if (page === 'album') loadAlbumGroups();
  if (page === 'friends') loadFriends();
  if (page === 'comments') loadAdminComments(1);
  if (page === 'ip') { loadVisits(1); loadBlocks(); }
  if (page === 'accounts') loadAccounts();
  if (page === 'settings') {
    // 设置卡片只是隐藏/显示；已载入后不重新拉取，避免切换面板覆盖尚未保存的输入。
    if (!settingsLoaded) loadSettings();
    if (currentPane === 'storage') loadStorageInfo();
    if (currentPane === 'security') { loadSessions(); loadAudit(); loadPasskeys(); }
    if (currentPane === 'site') { loadSite(); if (myCaps.has('site')) loadFrontendInfo(); }
    if (currentPane === 'network') loadNet();
  }
  if (page === 'posts') loadPosts(true);
  window.scrollTo(0, 0);
}
$$('.nav-item[data-nav]').forEach(btn => btn.addEventListener('click', async () => {
  if (!(await editorCanLeave())) return;
  activatePage(btn.dataset.nav);
}));

/* ---------- 彩蛋：三明治 ---------- */
const SANDWICH_QUIPS = [
  '咔嚓。面包边很脆。',
  '生菜是今天早上洗的，放心。',
  '番茄有一点点酸，刚好解腻。',
  '芝士拉丝了，可惜你看不到。',
  '最后一口。吃完记得保存草稿。',
];
let sandwichBites = 0;
let sandwichTimer = null;
$('#sandwichBiteBtn')?.addEventListener('click', () => {
  const stage = $('#sandwichStage');
  const btn = $('#sandwichBiteBtn');
  const count = $('#sandwichBiteCount');
  const quip = $('#sandwichQuip');
  if (!stage || !btn || btn.disabled) return;
  sandwichBites += 1;
  stage.classList.remove('chomp');
  void stage.offsetWidth; // 重新触发同一段动画
  stage.classList.add('chomp');
  clearTimeout(sandwichTimer);
  sandwichTimer = setTimeout(() => stage.classList.remove('chomp'), 620);
  if (count) count.textContent = `已咬 ${sandwichBites} 口`;
  if (quip) quip.textContent = SANDWICH_QUIPS[Math.min(sandwichBites, SANDWICH_QUIPS.length) - 1];
  if (sandwichBites >= SANDWICH_QUIPS.length) {
    if (count) count.textContent = '吃完了';
    if (quip) quip.textContent = '后厨再做一个……马上就好。';
    btn.disabled = true;
    sandwichTimer = setTimeout(() => {
      sandwichBites = 0;
      if (count) count.textContent = '还没动过';
      if (quip) quip.textContent = '据说，写完一篇草稿再吃，味道更好。';
      btn.disabled = false;
    }, 1500);
  }
});
$('#gotoSettingsBtn')?.addEventListener('click', () => activatePage('storage'));
$('#quickMaintenanceBtn')?.addEventListener('click', async () => {
  const next = !maintenanceOn;
  if (next) {
    const ok = await confirmDialog({
      title: '开启维护模式',
      bodyHTML: '开启后访客只能看到维护页，管理后台仍然可用。',
      confirmLabel: '开启维护',
    });
    if (!ok) return;
  }
  const btn = $('#quickMaintenanceBtn');
  btn.disabled = true;
  try {
    await api('/api/admin/settings', { method: 'PUT', body: { verify: false, maintenance_enabled: next } });
    maintenanceOn = next;
    snack(next ? '维护模式已开启' : '维护模式已关闭');
    loadDashboard();
  } catch (e) {
    snack(e.message);
  } finally {
    btn.disabled = false;
  }
});

/* ---------- 权限：菜单 / 按钮按账号等级显示（真正的拦截在服务端） ---------- */
const ROLE_LABELS = { admin: '管理员', manager: '副管理员', editor: '编辑', viewer: '只读' };
function applyRoleUI() {
  $$('.nav-item[data-cap]').forEach((el) => { el.hidden = !myCaps.has(el.dataset.cap); });
  $$('.nav-admin-only').forEach((el) => { el.hidden = !myCaps.has('accounts'); });
  $$('[data-needs-cap]').forEach((el) => { el.hidden = !myCaps.has(el.dataset.needsCap); });
  document.body.classList.toggle('role-viewer', myCaps.size === 0);
}

const MOBILE_NAV_QUERY = window.matchMedia ? window.matchMedia('(max-width: 1080px)') : null;
function mobileNavOpen() { return $('#sidenav').classList.contains('open'); }
function setMobileNav(open) {
  const nav = $('#sidenav');
  const scrim = $('#navScrim');
  nav.classList.toggle('open', !!open);
  scrim.classList.toggle('open', !!open);
  $('#hamburger').setAttribute('aria-expanded', open ? 'true' : 'false');
  nav.setAttribute('aria-hidden', open || !isMobileNav() ? 'false' : 'true');
  // 抽屉打开时锁住背景滚动，避免手指滑动带动页面（也不会撑宽屏幕）
  document.body.classList.toggle('nav-open', !!open);
}
function isMobileNav() { return !!(MOBILE_NAV_QUERY && MOBILE_NAV_QUERY.matches); }
function closeMobileNav() {
  const restoreFocus = $('#sidenav').contains(document.activeElement);
  if (restoreFocus) $('#hamburger').focus({ preventScroll: true });
  setMobileNav(false);
}
$('#hamburger').addEventListener('click', () => {
  const opening = !mobileNavOpen();
  setMobileNav(opening);
  if (opening) requestAnimationFrame(() => {
    if (!mobileNavOpen()) return;
    const firstItem = $('#sidenav').querySelector('.nav-item:not([hidden])');
    if (firstItem) firstItem.focus({ preventScroll: true });
  });
});
$('#navScrim').addEventListener('click', closeMobileNav);
document.addEventListener('keydown', (e) => { if (e.key === 'Escape' && mobileNavOpen()) { closeMobileNav(); $('#hamburger').focus(); } });
if (MOBILE_NAV_QUERY) {
  const onNavViewport = () => {
    navResetSwipeStyles();
    // 桌面↔手机来回切换都统一收起：否则从桌面缩到手机时 aria-hidden 仍是 false。
    closeMobileNav();
  };
  if (MOBILE_NAV_QUERY.addEventListener) MOBILE_NAV_QUERY.addEventListener('change', onNavViewport);
  else if (MOBILE_NAV_QUERY.addListener) MOBILE_NAV_QUERY.addListener(onNavViewport);
}
// 手机端初始：抽屉关闭并标记 aria-hidden，避免读屏软件读到屏幕外的导航
if (isMobileNav()) setMobileNav(false);

/* ---------- 手机端侧栏：跟手滑动开合 ---------- */
// 设计目标：
// 1. 手指按住时抽屉完全跟手，不先等一个阈值再「跳」过去；
// 2. 纵向滚动、表格横向滚动、输入框、弹窗都不抢手势；
// 3. 松手后按位移 + 速度决定开/关，用接近 Material 的减速曲线收尾；
// 4. 滑动结束不会误触到手指下面的按钮 / 链接。
const NAV_SWIPE_SLOP = 8;
const NAV_SWIPE_IGNORE = 'input, textarea, select, option, [contenteditable="true"], [data-no-nav-swipe]';
let navSwipe = null;
let navClickGuardUntil = 0;

function navHasHorizontalScroll(target) {
  for (let node = target; node && node !== document.body; node = node.parentElement) {
    if (!(node instanceof Element)) continue;
    const style = getComputedStyle(node);
    if (/(auto|scroll)/.test(style.overflowX) && node.scrollWidth > node.clientWidth + 1) return true;
  }
  return false;
}

function navGestureAllowed(target) {
  if (!isMobileNav() || !views.app || views.app.hidden) return false;
  if (document.querySelector('.dialog-scrim.open, .picker-scrim:not([hidden]), .migrate-scrim:not([hidden])')) return false;
  if (!(target instanceof Element)) return true;
  if (target.closest(NAV_SWIPE_IGNORE)) return false;
  if (target.closest('.table-wrap')) return false;
  // 抽屉打开时只做「左滑关闭」，它自己的 overflow-x 不应阻止手势。
  if (mobileNavOpen()) return true;
  return !navHasHorizontalScroll(target);
}

function navDrawerWidth() {
  const nav = $('#sidenav');
  const rect = nav.getBoundingClientRect();
  return Math.max(1, rect.width || Math.min(window.innerWidth * 0.84, 300));
}

function navPaintSwipe(x, width) {
  const progress = Math.max(0, Math.min(1, (x + width) / width));
  navSwipe.x = x;
  navSwipe.progress = progress;
  $('#sidenav').style.transform = `translate3d(${x.toFixed(2)}px, 0, 0)`;
  $('#navScrim').style.opacity = progress.toFixed(3);
}

function navResetSwipeStyles() {
  const state = navSwipe;
  navSwipe = null;
  if (state && state.animations) {
    state.animations.forEach((anim) => { try { anim.cancel(); } catch (e) {} });
  }
  const nav = $('#sidenav');
  const scrim = $('#navScrim');
  nav.classList.remove('nav-dragging', 'nav-opening');
  scrim.classList.remove('nav-dragging');
  nav.style.transform = '';
  nav.style.transition = '';
  scrim.style.opacity = '';
  scrim.style.transition = '';
}

function settleMobileNav(open, velocity) {
  const state = navSwipe;
  if (!state) return;
  const nav = $('#sidenav');
  const scrim = $('#navScrim');
  const width = state.width;
  const fromX = state.x;
  const fromOpacity = state.progress;
  const targetX = open ? 0 : -width;
  const distance = Math.abs(targetX - fromX);
  const speed = Math.max(Math.abs(velocity || 0), 0.25);
  const reduceMotion = window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
  const duration = reduceMotion ? 0 : Math.round(Math.min(340, Math.max(160, distance / speed)));
  const easing = open ? 'cubic-bezier(.22, 1, .36, 1)' : 'cubic-bezier(.4, 0, .2, 1)';
  state.settling = true;

  // 关闭时先保留 open 类直到动画结束，否则 visibility:hidden 会让动画直接看不见。
  if (open) setMobileNav(true);
  nav.classList.add('nav-dragging');
  scrim.classList.add('nav-dragging');

  let done = false;
  const finish = () => {
    if (done || navSwipe !== state) return;
    done = true;
    // 关闭时先把状态置为关闭，再清 inline transform，避免中间一帧闪回 open 位置。
    if (!open) setMobileNav(false);
    nav.classList.remove('nav-dragging', 'nav-opening');
    scrim.classList.remove('nav-dragging');
    nav.style.transition = '';
    scrim.style.transition = '';
    nav.style.transform = '';
    scrim.style.opacity = '';
    navSwipe = null;
  };

  if (!duration) {
    nav.style.transform = `translate3d(${targetX}px, 0, 0)`;
    scrim.style.opacity = open ? '1' : '0';
    finish();
    return;
  }

  if (typeof nav.animate !== 'function') {
    // 极老浏览器：退回 CSS transition，仍然有跟手和收尾动画。
    nav.classList.remove('nav-dragging');
    scrim.classList.remove('nav-dragging');
    nav.style.transition = `transform ${duration}ms ${easing}`;
    scrim.style.transition = `opacity ${duration}ms ${easing}`;
    requestAnimationFrame(() => {
      nav.style.transform = `translate3d(${targetX}px, 0, 0)`;
      scrim.style.opacity = open ? '1' : '0';
    });
    setTimeout(finish, duration + 40);
    return;
  }

  const navAnim = nav.animate(
    [
      { transform: `translate3d(${fromX}px, 0, 0)` },
      { transform: `translate3d(${targetX}px, 0, 0)` },
    ],
    { duration, easing, fill: 'both' }
  );
  const scrimAnim = scrim.animate(
    [{ opacity: String(fromOpacity) }, { opacity: open ? '1' : '0' }],
    { duration, easing: 'cubic-bezier(.4, 0, .2, 1)', fill: 'both' }
  );
  state.animations = [navAnim, scrimAnim];
  // 不用 Promise.allSettled：少数旧版 Safari 没有，且这里任一动画结束 / 被取消
  // 都应该立即收尾。
  Promise.all([
    navAnim.finished.catch(() => {}),
    scrimAnim.finished.catch(() => {}),
  ]).then(() => {
    navAnim.cancel();
    scrimAnim.cancel();
    finish();
  });
}

function onNavSwipeStart(e) {
  if (navSwipe || e.touches.length !== 1) return;
  const target = e.target;
  if (!navGestureAllowed(target)) return;
  const touch = e.touches[0];
  const open = mobileNavOpen();
  // 打开时只允许从抽屉 / 遮罩上开始，避免页面里的横向手势误关；
  // 关闭时允许从页面任意非交互区域右滑打开。
  if (open && !(target.closest && target.closest('#sidenav, #navScrim'))) return;
  const width = navDrawerWidth();
  navSwipe = {
    startX: touch.clientX,
    startY: touch.clientY,
    width,
    open,
    locked: false,
    settling: false,
    x: open ? 0 : -width,
    progress: open ? 1 : 0,
    lastX: touch.clientX,
    lastT: performance.now(),
    velocity: 0,
  };
}

function onNavSwipeMove(e) {
  if (!navSwipe || navSwipe.settling || e.touches.length !== 1) return;
  const touch = e.touches[0];
  const dx = touch.clientX - navSwipe.startX;
  const dy = touch.clientY - navSwipe.startY;
  if (!navSwipe.locked) {
    if (Math.hypot(dx, dy) < NAV_SWIPE_SLOP) return;
    // 纵向意图优先，保证页面和抽屉都能正常上下滚。
    // 只有横向明显大于纵向时才锁成抽屉手势，45° 斜滑不会误开。
    if (Math.abs(dx) < Math.abs(dy) * 1.15) { navSwipe = null; return; }
    if (navSwipe.open ? dx >= 0 : dx <= 0) { navSwipe = null; return; }
    navSwipe.locked = true;
    const nav = $('#sidenav');
    const scrim = $('#navScrim');
    nav.classList.add('nav-dragging');
    scrim.classList.add('nav-dragging');
    navClickGuardUntil = performance.now() + 420;
    nav.style.transform = `translate3d(${navSwipe.open ? 0 : -navSwipe.width}px, 0, 0)`;
    scrim.style.opacity = navSwipe.open ? '1' : '0';
    if (!navSwipe.open) {
      // 从关闭状态开始：先把菜单项入场动画压住，松手后再统一播；
      // 如果中途取消关闭，也不会让已打开的菜单反复重播入场。
      nav.classList.add('nav-opening');
      setMobileNav(true);
    }
  }
  const width = navSwipe.width;
  let x;
  if (navSwipe.open) {
    x = dx;
    if (x < -width) x = -width + (x + width) * 0.14; // 拉过头时加阻尼
    x = Math.max(-width - 18, x);
  } else {
    x = -width + dx;
    if (x > 0) x = Math.min(18, x * 0.14);
  }
  navPaintSwipe(x, width);

  const now = performance.now();
  const dt = now - navSwipe.lastT;
  if (dt > 0) {
    navSwipe.velocity = (touch.clientX - navSwipe.lastX) / dt;
    navSwipe.lastT = now;
    navSwipe.lastX = touch.clientX;
  }
  if (e.cancelable) e.preventDefault();
}

function onNavSwipeEnd() {
  if (!navSwipe || navSwipe.settling) return;
  if (!navSwipe.locked) { navSwipe = null; return; }
  if (performance.now() - navSwipe.lastT > 120) navSwipe.velocity = 0;
  const v = navSwipe.velocity;
  const open = Math.abs(v) > 0.32 ? v > 0 : navSwipe.progress >= 0.5;
  settleMobileNav(open, v);
}

function onNavSwipeCancel() {
  if (!navSwipe || navSwipe.settling) return;
  if (!navSwipe.locked) { navSwipe = null; return; }
  settleMobileNav(navSwipe.open, 0);
}

window.addEventListener('orientationchange', () => navResetSwipeStyles());
document.addEventListener('touchstart', onNavSwipeStart, { passive: true });
document.addEventListener('touchmove', onNavSwipeMove, { passive: false });
document.addEventListener('touchend', onNavSwipeEnd, { passive: true });
document.addEventListener('touchcancel', onNavSwipeCancel, { passive: true });
// 滑动后浏览器仍可能补一个 click（尤其从链接/按钮上开始）；拦掉这一次，
// 避免侧栏打开后还跳到了下面的页面。
document.addEventListener('click', (e) => {
  if (performance.now() < navClickGuardUntil) {
    e.preventDefault();
    e.stopPropagation();
  }
}, true);

/* ---------- 首次设置 ---------- */
let setupSubmitting = false;
function setSetupFeedback(message, focusSelector = '') {
  const errEl = $('#setupError');
  const field = errEl && errEl.closest('.field');
  if (!errEl) return;
  errEl.textContent = message || '';
  if (field) field.classList.toggle('invalid', !!message);
  if (message && focusSelector) $(focusSelector)?.focus();
}
function setupErrorMessage(err) {
  const message = String(err && err.message || '设置失败，请检查输入后重试');
  if (err && err.status === 403) return '初始授权码不正确。请核对安装脚本显示的一次性授权码后重试。';
  if (err && err.status === 409) return '系统已完成初始化或管理员账号已存在，请刷新页面后使用管理员账号登录。';
  if (err && err.status === 503 && /授权码/.test(message)) return '服务器缺少首次初始化授权码，请重新运行安装脚本或联系服务器管理员。';
  if (/username|用户名/i.test(message)) return '管理员用户名格式不正确：请输入 2–32 位字母、数字、点、下划线、短横线或中文。';
  if (/password|密码/i.test(message)) return '管理员密码不符合要求，请确认密码至少 8 位并重新输入。';
  if (/setup_token|授权码/i.test(message)) return '首次初始化授权码无效或格式不正确，请输入安装脚本显示的 8 位数字。';
  return message;
}
for (const selector of ['#setupToken', '#setupUser', '#setupPass', '#setupPass2']) {
  $(selector)?.addEventListener('input', () => setSetupFeedback(''));
}
$('#setupForm').addEventListener('submit', async (e) => {
  e.preventDefault();
  if (setupSubmitting) return;
  setSetupFeedback('');
  const username = $('#setupUser').value.trim();
  const pass = $('#setupPass').value;
  const pass2 = $('#setupPass2').value;
  const setupToken = $('#setupToken').value.trim();
  if (!$('#setupTokenField').hidden && !/^[0-9]{8}$/.test(setupToken)) {
    setSetupFeedback('授权码必须是安装脚本显示的 8 位数字。', '#setupToken'); return;
  }
  if (![...username].length || [...username].length < 2 || [...username].length > 32 || !/^[A-Za-z0-9_.一-龥-]+$/.test(username)) {
    setSetupFeedback('管理员用户名格式不正确：请输入 2–32 位字母、数字、点、下划线、短横线或中文。', '#setupUser'); return;
  }
  if (pass !== pass2) {
    setSetupFeedback('两次输入的密码不一致，请重新确认密码。', '#setupPass2'); return;
  }
  if ([...pass].length < 8) {
    setSetupFeedback('管理员密码至少需要 8 个字符。', '#setupPass'); return;
  }

  setupSubmitting = true;
  const submitBtn = $('#setupSubmitBtn');
  const labelNode = submitBtn && Array.from(submitBtn.childNodes).find(node => node.nodeType === Node.TEXT_NODE);
  const originalLabel = labelNode ? labelNode.textContent : '';
  if (submitBtn) {
    submitBtn.disabled = true;
    submitBtn.setAttribute('aria-busy', 'true');
    if (labelNode) labelNode.textContent = '正在创建管理员…';
  }
  try {
    const created = await api('/api/admin/setup', { method: 'POST', body: { username, password: pass, setup_token: setupToken } });
    if (!created || !created.username) throw new Error('管理员已创建，但服务器没有返回登录资料；请刷新页面后登录。');
    setSetupFeedback('');
    snack('初始化完成，正在进入后台…');
    enterApp(created);
  } catch (err) {
    setSetupFeedback(setupErrorMessage(err));
  } finally {
    setupSubmitting = false;
    if (submitBtn) {
      submitBtn.disabled = false;
      submitBtn.removeAttribute('aria-busy');
      if (labelNode) labelNode.textContent = originalLabel;
    }
  }
});

/* ---------- 登录 / 退出 ---------- */
let loginTsToken = '';
function showLoginTurnstile() {
  const box = $('#loginTs');
  const hint = $('#loginTsHint');
  if (!box || !hint) return;
  box.hidden = false;
  hint.hidden = false;
  hint.textContent = '登录尝试较多，请先完成人机验证。';
  if (!window.TurnstileGate) {
    hint.textContent = '人机验证组件暂时无法加载；请检查网络，或前往站点设置检查 Turnstile 配置。';
    return;
  }
  TurnstileGate.config().then((cfg) => {
    if (!cfg || !cfg.site_key) {
      hint.textContent = '后台尚未配置 Turnstile 密钥；请先前往站点设置完成配置。';
      return;
    }
    TurnstileGate.renderWidget(
      box, cfg.site_key,
      (token) => { loginTsToken = token; },
      (msg) => { hint.textContent = msg; loginTsToken = ''; }
    ).catch(() => { /* 错误已通过 hint 展示 */ });
  });
}

$('#loginForm').addEventListener('submit', async (e) => {
  e.preventDefault();
  if (activeLoginCleanup) return; // 按钮之外的回车提交也不能并发创建会话
  const errEl = $('#loginError');
  errEl.textContent = '';
  // 提交期间按钮立刻进入忙碌态并在 finally 恢复；enterLogin 也能主动清理，
  // 避免异常导航/旧请求让下一次打开登录页时按钮一直 disabled。
  const btn = $('#loginForm button[type="submit"]');
  const attempt = ++loginAttemptSeq;
  const done = setButtonBusy(btn, '登录中…');
  activeLoginCleanup = done;
  try {
    const payload = {
      username: $('#loginUser').value.trim(),
      password: $('#loginPass').value,
      remember: !!$('#rememberMe').checked,
    };
    if (loginTsToken) payload.turnstile_token = loginTsToken;
    const user = await api('/api/admin/login', { method: 'POST', body: payload });
    if (attempt !== loginAttemptSeq) return; // 丢弃已被重新进入登录页的旧请求结果
    loginTsToken = '';
    const box = $('#loginTs');
    if (box) box.hidden = true;
    const hint = $('#loginTsHint');
    if (hint) hint.hidden = true;
    enterApp(user);
  } catch (err) {
    if (attempt !== loginAttemptSeq) return;
    errEl.textContent = err.message;
    if (err.status === 428) {
      loginTsToken = '';
      showLoginTurnstile();
    }
  } finally {
    if (attempt === loginAttemptSeq && activeLoginCleanup === done) {
      done();
      activeLoginCleanup = null;
    }
  }
});
$('#logoutBtn').addEventListener('click', async () => {
  try { await api('/api/admin/logout', { method: 'POST' }); } catch (e) { /* 忽略 */ }
  enterLogin();
});

/* ---------- 概览仪表盘 ---------- */
async function loadDashboard() {
  try {
    const d = await api('/api/admin/dashboard');
    $('#stPublished').textContent = fmtNum(d.published);
    $('#stDrafts').textContent = fmtNum(d.drafts);
    $('#stTotalVisits').textContent = fmtNum(d.total_visits);
    $('#stTodayVisits').textContent = fmtNum(d.today_visits);
    $('#stMalicious').textContent = fmtNum(d.malicious_recent);
    visitsRetentionHours = Number(d.retention_hours) || visitsRetentionHours;
    applyRetentionLabels(visitsRetentionHours);
    maintenanceOn = !!d.maintenance_enabled;
    const qmb = $('#quickMaintenanceBtn');
    if (qmb) qmb.textContent = maintenanceOn ? '关闭维护模式' : '开启维护模式';
    $('#stBlocked').textContent = fmtNum(d.blocked);
    $('#stMedia').textContent = fmtNum(d.media_count);
    $('#kvTelegram').textContent = d.telegram_configured ? '已绑定 · TG 落盘 + VPS 中转' : '未绑定（媒体暂存服务器磁盘）';
    $('#kvCache').textContent = (d.proxy_cache_mb || '64') + ' MB';
    $('#kvFts').textContent = (d.fts_mode || 'LIKE').toUpperCase();
    $('#kvMediaSize').textContent = fmtBytes(d.media_bytes);
    $('#kvVisits').textContent = fmtNum(d.visits_recent) + ' 次请求';
    renderChart(d.chart || []);
  } catch (e) { snack(e.message); }
  loadHealth();
}

/* ---------- 运行状态与功能冲突提醒 ---------- */
function renderHealth(h) {
  const facts = $('#healthFacts');
  const list = $('#healthList');
  if (!facts || !list) return;
  const disk = h.disk || {};
  const diskKnown = disk.available !== false && Number(disk.total) > 0;
  const fact = (label, value, hint) =>
    `<div class="health-fact"><span>${label}</span><b>${value}</b>${hint ? `<small>${hint}</small>` : ''}</div>`;
  facts.innerHTML = [
    fact('磁盘剩余', diskKnown ? fmtBytes(disk.free) : '无法读取', diskKnown ? `共 ${fmtBytes(disk.total)}，已用 ${disk.used_pct}%` : '空间状态未知'),
    fact('数据库', fmtBytes(h.db_bytes || 0), `${fmtNum(h.posts)} 篇文章（已发布 ${fmtNum(h.published)}）`),
    fact('缓存 / 本机媒体', `${fmtBytes(h.cache_bytes || 0)} / ${fmtBytes(h.media_bytes || 0)}`, ''),
    fact('还能写', diskKnown ? fmtNum(h.room_posts || 0) + ' 篇' : '未知', '按每篇约 40KB 估算'),
  ].join('');
  const items = h.warnings || [];
  if (!items.length) {
    list.innerHTML = '<div class="health-ok"><span data-icon="checkCircle" data-icon-class="sm"></span>没有发现已知功能冲突。</div>';
    if (window.hydrateIcons) hydrateIcons(list);
    return;
  }
  list.innerHTML = items.map((w) => {
    const level = w.level === 'error' ? 'error' : w.level === 'warn' ? 'warn' : 'info';
    const label = level === 'error' ? '严重' : level === 'warn' ? '注意' : '提示';
    return `<div class="health-item ${level}">
      <span class="health-tag">${label}</span>
      <div class="health-text"><b>${esc(w.title)}</b><span>${esc(w.detail)}</span></div>
      ${w.target ? `<button class="btn btn-text btn-sm" type="button" data-goto="${esc(w.target)}">去处理</button>` : ''}
    </div>`;
  }).join('');
  if (window.hydrateIcons) hydrateIcons(list);
}
async function loadHealth() {
  if (!$('#healthList')) return;
  try {
    renderHealth(await api('/api/admin/health'));
  } catch (e) {
    $('#healthList').innerHTML = `<div class="health-item info"><span class="health-tag">提示</span><div class="health-text"><b>暂时读不到运行状态</b><span>${esc(e.message)}</span></div></div>`;
  }
}
$('#healthList')?.addEventListener('click', (e) => {
  const btn = e.target.closest('[data-goto]');
  if (!btn) return;
  const nav = $(`.nav-item[data-nav="${btn.dataset.goto}"]`);
  if (nav && !nav.hidden) nav.click();
  else snack('当前账号没有这个权限');
});
function renderChart(chart) {
  const wrap = $('#chartBars');
  if (!chart.length) { wrap.innerHTML = ''; return; }
  const max = Math.max(1, ...chart.map(c => c.visits));
  wrap.innerHTML = chart.map(c => {
    const h = Math.max(3, Math.round((c.visits / max) * 120));
    return `<div class="chart-col" title="${esc(c.day)}：${fmtNum(c.visits)} 次访问"><div class="chart-bar" style="height:${h}px"></div><span>${esc(fmtDayShort(c.day))}</span></div>`;
  }).join('');
}

/* ---------- 文章列表 ---------- */
const postsState = { page: 1, perPage: 10, q: '', status: 'all', total: 0, pages: 1, timer: null, req: 0 };
async function loadPosts(reset) {
  if (reset) postsState.page = 1;
  // 搜索 / 翻页 / 筛选可能同时有多个请求在飞；只允许最后发出的那个渲染结果，
  // 否则慢的旧请求晚到会盖掉新结果（表现为「搜了 A，列表却是上一次的 B」）。
  const seq = ++postsState.req;
  const params = new URLSearchParams({ q: postsState.q, status: postsState.status, page: String(postsState.page), per_page: String(postsState.perPage) });
  try {
    const d = await api('/api/admin/posts?' + params);
    if (seq !== postsState.req) return;
    // 删掉当前页最后一篇后页码可能越界，自动退回最后一页
    if (d.pages >= 1 && postsState.page > d.pages) {
      postsState.page = d.pages;
      return loadPosts(false);
    }
    postsState.total = d.total;
    postsState.pages = d.pages;
    renderPostsTable(d.items);
    $('#postsPageInfo').textContent = `第 ${d.page} / ${Math.max(1, d.pages)} 页 · 共 ${d.total} 篇`;
    $('#postsPrev').disabled = d.page <= 1;
    $('#postsNext').disabled = d.page >= d.pages;
  } catch (e) {
    if (seq === postsState.req) snack(e.message);
  }
}
function renderPostsTable(items) {
  const tbody = $('#postsTbody');
  if (!items.length) {
    tbody.innerHTML = `<tr class="empty-row"><td colspan="5" style="text-align:center;padding:36px;color:var(--md-on-surface-variant)">${postsState.q ? '没有匹配的文章' : '还没有文章，点击右上角「写新文章」开始'}</td></tr>`;
    return;
  }
  tbody.innerHTML = items.map(p => {
    const pinned = !!p.pinned;
    const pinTitle = pinned ? '取消置顶' : (p.status === 'published' ? '置顶到博客首页' : '发布后才能置顶');
    const pinDisabled = p.status !== 'published' && !pinned;
    return `
    <tr data-id="${p.id}">
      <td data-label="标题"><div class="post-title-cell">${p.cover_media_id ? `<img class="post-thumb" src="/media/${encodeURIComponent(String(p.cover_media_id))}?thumb=1" alt="" loading="lazy" decoding="async">` : ''}<div><b style="font-weight:600">${pinned ? `${icon('flag', 'sm')} ` : ''}${esc(p.title)}</b><div class="mono" style="color:var(--md-on-surface-variant);font-size:11px;margin-top:2px">/${esc(p.slug)}</div>${(p.tags && p.tags.length) ? `<div class="post-tag-row">${p.tags.slice(0, 3).map((t) => `<span class="post-tag">#${esc(t)}</span>`).join('')}${p.tags.length > 3 ? `<span class="post-tag">+${p.tags.length - 3}</span>` : ''}</div>` : ''}</div></div></td>
      <td data-label="状态">${pinned ? '<span class="chip primary">已置顶</span> ' : ''}${p.status === 'published' ? '<span class="chip success">已发布</span>' : '<span class="chip outline">草稿</span>'}</td>
      <td data-label="阅读">${fmtNum(p.view_count)}</td>
      <td data-label="更新时间">${esc(fmtDateTime(p.updated_at))}</td>
      <td data-label="操作">
        <button class="icon-btn small needs-content${pinned ? ' tonal' : ''}" data-action="pin" title="${pinTitle}" aria-label="${pinTitle}" ${pinDisabled ? 'disabled' : ''}>${icon('flag', 'sm')}</button>
        <button class="icon-btn small needs-content" data-action="edit" title="编辑" aria-label="编辑">${icon('edit', 'sm')}</button>
        <button class="icon-btn small needs-content" data-action="toggle" title="${p.status === 'published' ? '转为草稿' : '发布'}" aria-label="${p.status === 'published' ? '转为草稿' : '发布'}">${icon(p.status === 'published' ? 'archive' : 'send', 'sm')}</button>
        <button class="icon-btn small danger needs-content" data-action="delete" title="删除" aria-label="删除">${icon('trash', 'sm')}</button>
      </td>
    </tr>`;
  }).join('');
}
$('#postsTbody')?.addEventListener('click', async (e) => {
  const btn = e.target.closest('[data-action]');
  if (!btn) return;
  const tr = btn.closest('tr');
  const id = Number(tr.dataset.id);
  const action = btn.dataset.action;
  if (action === 'edit') { openEditor(id); }
  else if (action === 'pin') {
    try {
      const r = await api(`/api/admin/posts/${id}/pin`, { method: 'POST' });
      snack(r.pinned ? '已置顶，博客首页会排在前面' : '已取消置顶');
      // 置顶后文章会跳到第一页；回到第 1 页，避免它从当前页「消失」让人以为没成功。
      loadPosts(true);
    } catch (err) { snack(err.message); }
  } else if (action === 'toggle') {
    try { const r = await api(`/api/admin/posts/${id}/toggle`, { method: 'POST' }); snack(r.status === 'published' ? '已发布' : '已转为草稿'); if (r.warning) snack(r.warning); loadPosts(false); }
    catch (err) { snack(err.message); }
  } else if (action === 'delete') {
    const ok = await confirmDialog({ title: '删除文章', bodyHTML: '删除后无法恢复，确定继续？', confirmLabel: '删除', danger: true });
    if (!ok) return;
    try { await api(`/api/admin/posts/${id}`, { method: 'DELETE' }); snack('已删除'); loadPosts(false); }
    catch (err) { snack(err.message); }
  }
});
$('#postsSearch').addEventListener('input', (e) => {
  clearTimeout(postsState.timer);
  postsState.timer = setTimeout(() => { postsState.q = e.target.value.trim(); loadPosts(true); }, 200);
});
$$('.filter-chip[data-status]').forEach(btn => btn.addEventListener('click', () => {
  postsState.status = btn.dataset.status;
  $$('.filter-chip[data-status]').forEach((b) => {
    const active = b === btn;
    b.classList.toggle('active', active);
    b.setAttribute('aria-pressed', active ? 'true' : 'false');
  });
  loadPosts(true);
}));
$('#postsPrev').addEventListener('click', () => { if (postsState.page > 1) { postsState.page -= 1; loadPosts(false); } });
$('#postsNext').addEventListener('click', () => { if (postsState.page < postsState.pages) { postsState.page += 1; loadPosts(false); } });
$('#newPostBtn').addEventListener('click', () => openEditor(null));

/* ---------- 编辑器 ---------- */
const editorState = { postId: null, previewTimer: null, coverId: null, tags: [], saving: false, uploading: 0, dirty: false, view: 'write' };
const TAG_LIMIT = 8;
function setEditorDirty(value) {
  const dirty = !!value;
  if (editorState.dirty === dirty) return;
  editorState.dirty = dirty;
  const chip = $('#editorDirtyChip');
  if (chip) chip.hidden = !dirty;
}
async function editorCanLeave() {
  if (currentPage !== 'editor' || !editorState.dirty || editorState.saving) return true;
  return confirmDialog({
    title: '离开编辑器？',
    bodyHTML: '当前文章还有<b>未保存的修改</b>，离开后这些修改会丢失。',
    confirmLabel: '离开',
    danger: true,
  });
}
window.addEventListener('beforeunload', (e) => {
  if (currentPage === 'editor' && editorState.dirty && !editorState.saving) {
    e.preventDefault();
    e.returnValue = '';
  }
});
const TAG_MAX_LEN = 20;
const editorBody = $('#editorBody');
const editorTitle = $('#editorTitle');
const editorSlug = $('#editorSlug');
const editorPreview = $('#editorPreview');
const wordCountEl = $('#editorWordCount');

function updateWordCount() { wordCountEl.textContent = fmtNum(editorBody.value.replace(/\s+/g, '').length) + ' 字'; }

function applyPreviewCss() {
  let el = document.getElementById('editorCustomCss');
  if (!el) { el = document.createElement('style'); el.id = 'editorCustomCss'; document.head.appendChild(el); }
  const css = ($('#postCss') && $('#postCss').value || '').trim();
  // 和前台一致：用 CSS 嵌套把自定义样式关在预览区里
  el.textContent = css ? '#editorPreview {\n' + css + '\n}' : '';
}

const PREVIEW_MAX_CHARS = 200000;
function renderPreview() {
  const src = editorBody.value || '';
  // 超大正文每次输入都全量重渲染会把编辑器卡住；超过阈值只显示提示，
  // 保存后前台仍然完整渲染（阅读页另外做了屏幕外节点优化）。
  if (src.length > PREVIEW_MAX_CHARS) {
    editorPreview.innerHTML = `<div class="empty-state"><p>正文超过 ${fmtNum(PREVIEW_MAX_CHARS)} 字符，实时预览已暂停，避免编辑器卡顿。</p><p style="font-size:12px;margin-top:6px">保存后博客阅读页会完整显示。</p></div>`;
    applyPreviewCss();
    return;
  }
  editorPreview.innerHTML = MyBlogMarkdown.renderMarkdown(src);
  applyPreviewCss();
  if (MyBlogMarkdown.bindEmbeds) MyBlogMarkdown.bindEmbeds();
}

function setEditorView(view) {
  const selected = view === 'preview' ? 'preview' : 'write';
  editorState.view = selected;
  $$('.editor-mobile-tabs [data-editor-view]').forEach((button) => {
    const active = button.dataset.editorView === selected;
    button.classList.toggle('active', active);
    button.setAttribute('aria-pressed', active ? 'true' : 'false');
  });
  $$('.editor-pane[data-editor-pane]').forEach((pane) => {
    pane.classList.toggle('is-mobile-current', pane.dataset.editorPane === selected);
  });
  clearTimeout(editorState.previewTimer);
  if (selected === 'preview') renderPreview();
}
const editorCompactQuery = window.matchMedia && window.matchMedia('(max-width: 1080px)');
if (editorCompactQuery) {
  const syncEditorPreview = (event) => {
    if (!event.matches && currentPage === 'editor') renderPreview();
  };
  if (editorCompactQuery.addEventListener) editorCompactQuery.addEventListener('change', syncEditorPreview);
  else if (editorCompactQuery.addListener) editorCompactQuery.addListener(syncEditorPreview);
}
$('.editor-mobile-tabs')?.addEventListener('click', (event) => {
  const button = event.target.closest('[data-editor-view]');
  if (button) setEditorView(button.dataset.editorView);
});
$('#editorMoreTools')?.addEventListener('click', () => {
  const card = $('.editor-action-card');
  if (!card) return;
  const expanded = card.classList.toggle('tools-open');
  $('#editorMoreTools').setAttribute('aria-expanded', expanded ? 'true' : 'false');
  $('#editorMoreToolsLabel').textContent = expanded ? '收起工具' : '更多工具';
});

function renderCover() {
  const box = $('#coverPreview');
  const img = $('#coverPreviewImg');
  if (!box || !img) return;
  if (editorState.coverId) {
    img.src = '/media/' + editorState.coverId;
    box.hidden = false;
  } else {
    box.hidden = true;
    img.removeAttribute('src');
  }
}

function editorPostCss() { return $('#postCss') ? $('#postCss').value : ''; }
function editorPostJs() { return $('#postJs') ? $('#postJs').value : ''; }

function updatePostJsHint() {
  const el = $('#postJsHint');
  if (!el) return;
  const n = editorPostJs().length;
  el.textContent = n ? `${n} / 20000 字符 · 仅管理员可修改，编辑员保存时会保留原内容` : '最多 20000 字符；仅管理员可修改，编辑员保存时会保留原内容';
}

if ($('#postCss')) $('#postCss').addEventListener('input', applyPreviewCss);
if ($('#postJs')) $('#postJs').addEventListener('input', updatePostJsHint);

/* ---------- 标签编辑 ---------- */
const tagInput = $('#tagInput');
const tagChips = $('#tagChips');
const tagSuggest = $('#tagSuggest');
let tagPool = null;   // 已有的标签建议，懒加载一次

function cleanTag(raw) {
  const tag = String(raw || '').replace(/\s+/g, ' ').trim().replace(/^#+/, '').trim();
  if (!tag) return '';
  if (/[/?#\\]/.test(tag)) { snack('标签里不能带 / ? #，换一个写法'); return ''; }
  if (tag === '全部') { snack('「全部」是标签栏的保留词，换一个名字'); return ''; }
  if (Array.from(tag).length > TAG_MAX_LEN) { snack(`单个标签最多 ${TAG_MAX_LEN} 个字`); return ''; }
  return tag;
}

function renderTagChips() {
  if (!tagChips) return;
  tagChips.innerHTML = editorState.tags.map((t, i) =>
    `<span class="tag-pill">${esc(t)}<button type="button" class="tag-remove" data-remove-tag="${i}" aria-label="移除标签 ${esc(t)}" title="移除">${icon('close', 'sm')}</button></span>`
  ).join('');
  if (tagInput) tagInput.placeholder = editorState.tags.length >= TAG_LIMIT ? `最多 ${TAG_LIMIT} 个` : '输入后回车，最多 8 个';
  renderTagSuggest();
}

function addTags(raw) {
  const existed = editorState.tags.length;
  String(raw || '').split(/[,，;；]/).forEach((part) => {
    const tag = cleanTag(part);
    if (!tag) return;
    if (editorState.tags.some((t) => t.toLowerCase() === tag.toLowerCase())) return;
    if (editorState.tags.length >= TAG_LIMIT) { snack(`标签最多 ${TAG_LIMIT} 个，先删一个`); return; }
    editorState.tags.push(tag);
  });
  if (editorState.tags.length !== existed) {
    renderTagChips();
    setEditorDirty(true);
  }
}

function renderTagSuggest() {
  if (!tagSuggest) return;
  const pool = (tagPool || []).filter((t) => !editorState.tags.some((x) => x.toLowerCase() === t.name.toLowerCase()));
  if (!pool.length) { tagSuggest.hidden = true; tagSuggest.innerHTML = ''; return; }
  const shown = pool.slice(0, 12);
  tagSuggest.innerHTML = '<span class="tag-suggest-label">常用</span>' + shown.map((t) =>
    `<button type="button" class="tag-suggest-btn" data-suggest-tag="${esc(t.name)}" title="已有 ${t.count} 篇文章用了这个标签">${esc(t.name)}<span class="tag-count">${t.count}</span></button>`
  ).join('');
  tagSuggest.hidden = false;
}

async function loadTagSuggestions(force) {
  if (tagPool && !force) { renderTagSuggest(); return; }
  try {
    const d = await api('/api/admin/tags');
    tagPool = d.items || [];
    renderTagSuggest();
  } catch (e) { tagSuggest && (tagSuggest.hidden = true); }
}

if (tagInput) {
  tagInput.addEventListener('keydown', (e) => {
    if (e.key === 'Enter' || e.key === ',' || e.key === '，') {
      e.preventDefault();
      addTags(tagInput.value);
      tagInput.value = '';
    } else if (e.key === 'Backspace' && !tagInput.value && editorState.tags.length) {
      editorState.tags.pop();
      renderTagChips();
    }
  });
  tagInput.addEventListener('blur', () => { addTags(tagInput.value); tagInput.value = ''; });
}
if (tagChips) {
  tagChips.addEventListener('click', (e) => {
    const btn = e.target.closest('[data-remove-tag]');
    if (!btn) return;
    editorState.tags.splice(Number(btn.dataset.removeTag), 1);
    renderTagChips();
    setEditorDirty(true);
    if (tagInput) tagInput.focus();
  });
}
if (tagSuggest) {
  tagSuggest.addEventListener('click', (e) => {
    const btn = e.target.closest('[data-suggest-tag]');
    if (!btn) return;
    addTags(btn.dataset.suggestTag);
  });
}

/* ---------- AI 写稿助手：需求 → 提示词 ---------- */
const AI_KIND_OPTIONS = [
  { value: '教程', label: '教程 / 怎么做', hint: '步骤清楚，带常见问题和解决办法' },
  { value: '经验分享', label: '经验分享', hint: '讲自己的经历、判断和踩过的坑' },
  { value: '评测对比', label: '评测 / 对比', hint: '给维度、给结论，不堆参数' },
  { value: '清单合集', label: '清单 / 合集', hint: '按用途分组，每条都能直接用' },
  { value: '随笔', label: '随笔 / 观点', hint: '有个人语气，不写成说明文' },
];
const AI_TONE_OPTIONS = [
  { value: '真诚自然', label: '真诚自然', hint: '像朋友聊天，少一点套话' },
  { value: '专业克制', label: '专业克制', hint: '信息密度高，结论明确' },
  { value: '轻松幽默', label: '轻松幽默', hint: '可以开玩笑，但不油' },
  { value: '温柔治愈', label: '温柔治愈', hint: '慢一点，照顾读者情绪' },
];
const aiState = { generated: false, text: '', dirty: false };

function bindAiPicker(buttonId, inputId, valueId, title, options, onChange) {
  const btn = $('#' + buttonId);
  const input = $('#' + inputId);
  const valueEl = $('#' + valueId);
  if (!btn || !input || !valueEl) return;
  const sync = () => {
    const hit = options.find((o) => String(o.value) === String(input.value));
    valueEl.textContent = hit ? hit.label : (options[0] ? options[0].label : '');
  };
  sync();
  btn.addEventListener('click', () => {
    optionPickerDialog({
      title,
      options,
      value: input.value,
      onPick: (picked) => {
        input.value = picked;
        sync();
        if (onChange) onChange();
      },
    });
  });
}

function aiWordsValue() {
  const el = $('#aiWords');
  const raw = parseInt(el ? el.value : '', 10);
  if (!Number.isFinite(raw)) return 1200;
  return Math.min(10000, Math.max(200, raw));
}

function updateAiWordPresets() {
  const value = String(aiWordsValue());
  document.querySelectorAll('[data-ai-words]').forEach((btn) => {
    btn.classList.toggle('is-active', btn.dataset.aiWords === value);
  });
}

function aiIdleStatus() {
  const title = (editorTitle.value || '').trim();
  return title
    ? `生成时会带上标题「${title.slice(0, 24)}」`
    : '标题可以留空，AI 会先给几个选题';
}

function setAiStatus(text, tone) {
  const el = $('#aiStatus');
  if (!el) return;
  el.textContent = text;
  el.classList.toggle('is-warn', tone === 'warn');
}

function aiControlsChanged() {
  updateAiWordPresets();
  if (aiState.generated) {
    aiState.dirty = true;
    setAiStatus('设置有改动，点「生成提示词」更新', 'warn');
    const copy = $('#aiCopyBtn');
    if (copy) copy.disabled = true;
  } else {
    setAiStatus(aiIdleStatus());
  }
}

function buildAiPrompt() {
  const title = (editorTitle.value || '').trim();
  const requirements = ($('#aiRequirements') && $('#aiRequirements').value.trim()) || '';
  const kind = $('#aiKind') ? $('#aiKind').value : '教程';
  const tone = $('#aiTone') ? $('#aiTone').value : '真诚自然';
  const words = aiWordsValue();
  const audience = $('#aiAudience') ? $('#aiAudience').value.trim() : '';
  const needCss = !!($('#aiNeedCss') && $('#aiNeedCss').checked);
  const needJs = !!($('#aiNeedJs') && $('#aiNeedJs').checked);
  const topic = title || (requirements ? '（标题还没定，请根据下面的需求拟一个）' : '（还没想好，请先给我 5 个选题，我挑一个再写）');
  const lines = [
    '你是一名中文博客作者。请根据下面的需求，写一篇可以直接发布的 Markdown 文章。',
    '',
    '【写作需求】',
    `主题/标题：${topic}`,
    `我的要求：${requirements || '（没有额外要求，请围绕标题写一篇完整文章）'}`,
    `文章类型：${kind}`,
    `目标读者：${audience || '普通读者'}`,
    `语气：${tone}`,
    `目标篇幅：约 ${words} 字（正文，不含代码块和引用）`,
    '',
    '【写作要求】',
    '1. 先给 3 个候选标题，再给一段 80 字以内的摘要，以及 3–5 个标签。',
    '2. 正文用 Markdown：二级标题分节，步骤用有序列表，代码或命令放在代码块里。',
    '3. 讲清楚怎么做、为什么这么做，以及容易踩的坑；不写空话和套话。',
    '4. 不要编造数据、链接或引用；不确定的地方写「待补充」。',
    '5. 直接输出内容，不要解释你正在做什么，也不要用「当然可以」之类的开场白。',
    '',
    '【输出顺序】',
    '一、文章信息：标题 / 摘要 / 标签',
    '二、正文：Markdown 正文',
  ];
  if (needCss) {
    lines.push(
      '',
      '【自定义 CSS】',
      '另外给出一段 CSS，放在 ```css 代码块里。选择器统一用 & 开头（例如 & .tip { ... }），只影响本文正文；不要写 body、html、:root 或整站样式。',
    );
  }
  if (needJs) {
    lines.push(
      '',
      '【自定义 JavaScript】',
      '另外给出一段原生 JavaScript，放在 ```js 代码块里，实现需求里提到的交互。禁止使用 document.cookie、localStorage、sessionStorage、fetch、XMLHttpRequest、eval、new Function、import、window.open；不要依赖外部库。',
    );
  }
  lines.push('', '如果信息不够，请按合理假设补全，不要停下来问我；不要为了凑字数重复。');
  return lines.join('\n');
}

function resetAiPrompt() {
  aiState.generated = false;
  aiState.text = '';
  aiState.dirty = false;
  const box = $('#aiPrompt');
  const output = $('#aiOutput');
  const copy = $('#aiCopyBtn');
  const meta = $('#aiPromptMeta');
  if (box) box.value = '';
  if (output) output.hidden = true;
  if (copy) copy.disabled = true;
  if (meta) meta.textContent = '';
  if ($('#aiPrompt')) {
    updateAiWordPresets();
    setAiStatus(aiIdleStatus());
  }
}

function generateAiPrompt() {
  const box = $('#aiPrompt');
  const output = $('#aiOutput');
  const copy = $('#aiCopyBtn');
  if (!box || !output) return '';
  const text = buildAiPrompt();
  box.value = text;
  output.hidden = false;
  aiState.generated = true;
  aiState.text = text;
  aiState.dirty = false;
  if (copy) copy.disabled = false;
  const meta = $('#aiPromptMeta');
  if (meta) meta.textContent = `${text.length} 字符 · 目标约 ${aiWordsValue()} 字`;
  updateAiWordPresets();
  setAiStatus(`已生成，目标约 ${aiWordsValue()} 字`);
  output.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
  return text;
}

async function copyAiText(text) {
  if (!text) return false;
  try {
    if (navigator.clipboard && navigator.clipboard.writeText) {
      await navigator.clipboard.writeText(text);
      return true;
    }
  } catch (e) { /* 某些浏览器需要手动复制，走下面的兜底 */ }
  const box = $('#aiPrompt');
  if (!box) return false;
  const wasReadonly = box.hasAttribute('readonly');
  const previous = box.value;
  if (wasReadonly) box.removeAttribute('readonly');
  box.value = text;
  box.focus();
  box.select();
  let ok = false;
  try { ok = document.execCommand('copy'); } catch (e) { ok = false; }
  if (wasReadonly) box.setAttribute('readonly', 'readonly');
  if (box.value !== previous) box.value = previous;
  if (ok && box.setSelectionRange) {
    try { box.setSelectionRange(0, 0); } catch (e) { /* ignore */ }
  }
  return ok;
}

async function copyAiPrompt() {
  if (!aiState.generated || !aiState.text) {
    snack('先点「生成提示词」');
    return;
  }
  if (aiState.dirty) {
    snack('设置有改动，先重新生成提示词');
    return;
  }
  const ok = await copyAiText(aiState.text);
  if (ok) {
    setAiStatus('已复制，去 AI 里粘贴吧');
    snack('提示词已复制，粘到 AI 里就能用');
  } else {
    const box = $('#aiPrompt');
    if (box) box.focus();
    setAiStatus('自动复制失败，请手动选中提示词复制', 'warn');
    snack('复制失败，请手动选中提示词复制');
  }
}

async function generateAiPromptAndCopy() {
  const text = generateAiPrompt();
  if (!text) return;
  const ok = await copyAiText(text);
  if (ok) {
    setAiStatus('已生成并复制，去 AI 里粘贴吧');
    snack('提示词已生成并复制，去 AI 里粘贴吧');
  } else {
    setAiStatus('已生成，点「复制提示词」按钮', 'warn');
    snack('提示词已生成，点「复制提示词」按钮');
  }
}

if ($('#aiPrompt') && $('#aiGenerateBtn')) {
  const requirementsEl = $('#aiRequirements');
  const wordsEl = $('#aiWords');
  const audienceEl = $('#aiAudience');
  const needCssEl = $('#aiNeedCss');
  const needJsEl = $('#aiNeedJs');

  if (requirementsEl) {
    requirementsEl.addEventListener('input', aiControlsChanged);
    requirementsEl.addEventListener('keydown', (e) => {
      if ((e.ctrlKey || e.metaKey) && e.key === 'Enter') {
        e.preventDefault();
        generateAiPromptAndCopy();
      }
    });
  }
  if (audienceEl) audienceEl.addEventListener('input', aiControlsChanged);
  const syncAiAddon = (el) => {
    const label = el && el.closest ? el.closest('.ai-addon') : null;
    if (label) label.classList.toggle('is-on', !!el.checked);
  };
  [needCssEl, needJsEl].forEach((el) => {
    if (!el) return;
    syncAiAddon(el);
    el.addEventListener('change', () => {
      syncAiAddon(el);
      aiControlsChanged();
    });
  });

  if (wordsEl) {
    wordsEl.addEventListener('input', aiControlsChanged);
    wordsEl.addEventListener('blur', () => {
      const raw = parseInt(wordsEl.value, 10);
      const next = String(Number.isFinite(raw) ? Math.min(10000, Math.max(200, raw)) : 1200);
      if (wordsEl.value !== next) {
        wordsEl.value = next;
        aiControlsChanged();
      }
    });
  }
  document.querySelectorAll('[data-ai-words]').forEach((btn) => {
    btn.addEventListener('click', () => {
      if (wordsEl) wordsEl.value = btn.dataset.aiWords;
      aiControlsChanged();
    });
  });
  document.querySelectorAll('[data-ai-idea]').forEach((btn) => {
    btn.addEventListener('click', () => {
      if (!requirementsEl) return;
      const idea = btn.dataset.aiIdea || '';
      const current = requirementsEl.value.trim();
      requirementsEl.value = current ? `${current}\n${idea}` : idea;
      requirementsEl.focus();
      aiControlsChanged();
    });
  });

  bindAiPicker('aiKindBtn', 'aiKind', 'aiKindValue', '选择文章类型', AI_KIND_OPTIONS, aiControlsChanged);
  bindAiPicker('aiToneBtn', 'aiTone', 'aiToneValue', '选择语气', AI_TONE_OPTIONS, aiControlsChanged);
  editorTitle.addEventListener('input', aiControlsChanged);

  $('#aiGenerateBtn').addEventListener('click', generateAiPromptAndCopy);
  $('#aiCopyBtn').addEventListener('click', copyAiPrompt);
  $('#aiHelpBtn').addEventListener('click', () => {
    const panel = $('#aiHelper');
    if (panel) panel.open = true;
    if (requirementsEl) requirementsEl.focus();
    $('#aiHelper')?.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
  });

  updateAiWordPresets();
  setAiStatus(aiIdleStatus());
}

/* ---------- 图片选择器（封面 / 广告共用） ---------- */
let pickerOnPick = null;

async function openCoverPicker(onPick, opts) {
  const dlg = $('#coverPicker');
  const grid = $('#coverPickerGrid');
  if (!dlg || !grid) return;
  pickerOnPick = typeof onPick === 'function' ? onPick : null;
  const title = (opts && opts.title) || '选择封面';
  if ($('#pickerTitle')) $('#pickerTitle').textContent = title;
  if ($('#coverPickerHint')) $('#coverPickerHint').textContent = '正在读取图片媒体库…';
  grid.innerHTML = '<div class="picker-empty">正在加载媒体库…</div>';
  openAuxiliaryModal(dlg, '#coverPickerClose');
  try {
    const r = await api('/api/admin/media?per_page=60&images=1');
    const imgs = (r.items || []).filter((m) => mediaIsImage(m));
    if (!imgs.length) {
      grid.innerHTML = '<div class="picker-empty">媒体库里还没有图片，点右上角「上传新图」。</div>';
      if ($('#coverPickerHint')) $('#coverPickerHint').textContent = '没有可选择的图片；可使用“上传新图”添加。';
      return;
    }
    grid.innerHTML = imgs.map((m) =>
      `<button type="button" class="picker-item" data-media-id="${m.id}" aria-label="选择图片：${esc(m.filename)}" title="${esc(m.filename)}"><img src="${esc(mediaThumbSrc(m))}" alt="" loading="lazy" decoding="async" width="240" height="160"></button>`
    ).join('');
    if ($('#coverPickerHint')) $('#coverPickerHint').textContent = `找到 ${imgs.length} 张图片。选择一张即可设为封面。`;
  } catch (e) {
    grid.innerHTML = `<div class="picker-empty">${esc(e.message)}</div>`;
    if ($('#coverPickerHint')) $('#coverPickerHint').textContent = `读取失败：${e.message}`;
  }
}

function closeCoverPicker() {
  const dlg = $('#coverPicker');
  if (dlg) closeAuxiliaryModal(dlg);
  pickerOnPick = null;
}

function finishPicker(mediaId) {
  const cb = pickerOnPick;
  closeCoverPicker();
  if (cb) cb(mediaId);
}

if ($('#coverPickBtn')) $('#coverPickBtn').addEventListener('click', () => openCoverPicker(
  (id) => { editorState.coverId = id; setEditorDirty(true); renderCover(); },
  { title: '选择封面' }
));
if ($('#coverClearBtn')) $('#coverClearBtn').addEventListener('click', () => { editorState.coverId = null; setEditorDirty(true); renderCover(); });
if ($('#coverPickerClose')) $('#coverPickerClose').addEventListener('click', closeCoverPicker);
if ($('#coverPicker')) {
  $('#coverPicker').addEventListener('click', (e) => {
    if (e.target === $('#coverPicker')) { closeCoverPicker(); return; }
    const item = e.target.closest ? e.target.closest('.picker-item') : null;
    if (!item) return;
    const id = Number(item.getAttribute('data-media-id')) || null;
    finishPicker(id);
  });
}
if ($('#coverUploadBtn')) {
  $('#coverUploadBtn').addEventListener('click', () => $('#coverUploadFile').click());
  $('#coverUploadFile').addEventListener('change', async (e) => {
    const file = e.target.files && e.target.files[0];
    e.target.value = '';
    if (!file) return;
    if (!isDisplayImageFile(file)) { snack('请选择 PNG / JPG / WebP / GIF / AVIF 图片'); return; }
    if (file.size > 8 * 1024 * 1024) { snack('图片不要超过 8MB'); return; }
    const fd = new FormData();
    fd.append('file', file, file.name || 'cover.png');
    try {
      const up = await uploadFormWithProgress('/api/admin/media', fd, `正在上传封面 ${file.name}`, 300000);
      let mediaId = up.id || null;
      if (!mediaId) {
        const m = String(up.url || '').match(/\/media\/(\d+)/);
        mediaId = m ? Number(m[1]) : null;
      }
      if (mediaId) {
        finishPicker(mediaId);
        snack('图片已选好');
      } else {
        snack('上传成功，但没有拿到图片地址，刷新媒体库后再选一次');
      }
    } catch (err) { snack(err.message); }
  });
}
editorBody.addEventListener('input', () => {
  updateWordCount();
  setEditorDirty(true);
  clearTimeout(editorState.previewTimer);
  const compactEditor = !!(editorCompactQuery && editorCompactQuery.matches);
  if (!compactEditor || editorState.view === 'preview') {
    editorState.previewTimer = setTimeout(renderPreview, 280);
  }
});
$('#editorTitle').addEventListener('input', () => setEditorDirty(true));
$('#editorSlug').addEventListener('input', () => setEditorDirty(true));
if ($('#postCss')) $('#postCss').addEventListener('input', () => setEditorDirty(true));
if ($('#postJs')) $('#postJs').addEventListener('input', () => setEditorDirty(true));
if ($('#editorPinned')) $('#editorPinned').addEventListener('change', () => setEditorDirty(true));

async function openEditor(postId) {
  editorState.postId = postId;
  setEditorDirty(false);
  activatePage('editor');
  $('#editorStateChip').textContent = postId ? '编辑文章' : '新文章';
  if (!postId) maybePromptTgBinding();
  if (postId) {
    try {
      const p = await api(`/api/admin/posts/${postId}`);
      editorTitle.value = p.title;
      editorSlug.value = p.slug;
      editorBody.value = p.content_md || '';
      editorState.coverId = p.cover_media_id || null;
      editorState.tags = Array.isArray(p.tags) ? p.tags.slice(0, TAG_LIMIT) : [];
      if ($('#editorPinned')) $('#editorPinned').checked = !!p.pinned;
      if ($('#postCss')) $('#postCss').value = p.post_css || '';
      if ($('#postJs')) $('#postJs').value = p.post_js || '';
    } catch (e) { snack(e.message); return; }
  } else {
    editorTitle.value = '';
    editorSlug.value = '';
    editorBody.value = '';
    editorState.coverId = null;
    editorState.tags = [];
    if ($('#editorPinned')) $('#editorPinned').checked = false;
    if ($('#postCss')) $('#postCss').value = '';
    if ($('#postJs')) $('#postJs').value = '';
  }
  updateWordCount();
  updatePostJsHint();
  if (tagInput) tagInput.value = '';
  renderTagChips();
  loadTagSuggestions();
  resetAiPrompt();
  renderCover();
  setEditorView('write');
  // On compact screens the preview is hidden until requested; avoid parsing a
  // potentially large Markdown body during the initial editor open.
  if (!editorCompactQuery || !editorCompactQuery.matches) renderPreview();
  const toolsCard = $('.editor-action-card');
  if (toolsCard) toolsCard.classList.remove('tools-open');
  $('#editorMoreTools')?.setAttribute('aria-expanded', 'false');
  if ($('#editorMoreToolsLabel')) $('#editorMoreToolsLabel').textContent = '更多工具';
  setTimeout(() => editorTitle.focus(), 50);
}
$('#editorBackBtn').addEventListener('click', async () => {
  if (!(await editorCanLeave())) return;
  activatePage('posts');
});

async function savePost(status) {
  if (editorState.saving) { snack('正在保存，请稍候…'); return; }
  if (editorState.uploading > 0) { snack('媒体还在上传，等上传完成再发布'); return; }
  const title = editorTitle.value.trim();
  if (!title) { snack('请先填写标题'); editorTitle.focus(); return; }
  addTags(tagInput ? tagInput.value : '');
  if (tagInput) tagInput.value = '';
  const payload = {
    title,
    content_md: editorBody.value,
    status,
    slug: editorSlug.value.trim() || null,
    cover_media_id: editorState.coverId || null,
    tags: editorState.tags.slice(),
    post_css: editorPostCss(),
    post_js: editorPostJs(),
    pinned: !!($('#editorPinned') && $('#editorPinned').checked),
  };
  const draftBtn = $('#saveDraftBtn');
  const publishBtn = $('#publishBtn');
  const stateChip = $('#editorStateChip');
  const draftHTML = draftBtn ? draftBtn.innerHTML : '';
  const publishHTML = publishBtn ? publishBtn.innerHTML : '';
  const oldChip = stateChip ? stateChip.textContent : '';
  editorState.saving = true;
  if (draftBtn) draftBtn.disabled = true;
  if (publishBtn) {
    publishBtn.disabled = true;
    publishBtn.textContent = status === 'published' ? '发布中…' : '保存中…';
  }
  if (stateChip) stateChip.textContent = status === 'published' ? '正在发布…' : '正在保存…';
  try {
    let r;
    // 发布接口可能顺带做 Telegram 自动备份，12 秒默认超时不够；按钮保持“发布中”，
    // 成功/失败都会恢复，不会出现点了没反应、又不知道发没发出去的情况。
    const opts = { method: editorState.postId ? 'PUT' : 'POST', body: payload, timeout: 120000 };
    if (editorState.postId) r = await api(`/api/admin/posts/${editorState.postId}`, opts);
    else r = await api('/api/admin/posts', opts);
    if (r.warning) snack(r.warning); else snack(status === 'published' ? '已发布' : '草稿已保存');
    editorSlug.value = r.slug || editorSlug.value;
    tagPool = null; // 下次进编辑器重新拿标签建议（刚加的标签要出现在里面）
    setEditorDirty(false);
    activatePage('posts');
  } catch (e) {
    snack(e.message);
  } finally {
    editorState.saving = false;
    if (draftBtn) { draftBtn.disabled = false; draftBtn.innerHTML = draftHTML; }
    if (publishBtn) { publishBtn.disabled = false; publishBtn.innerHTML = publishHTML; }
    if (stateChip) stateChip.textContent = oldChip;
  }
}
$('#saveDraftBtn').addEventListener('click', () => savePost('draft'));
$('#publishBtn').addEventListener('click', () => savePost('published'));
document.addEventListener('keydown', (event) => {
  if (currentPage !== 'editor' || event.defaultPrevented || event.altKey
      || !(event.ctrlKey || event.metaKey) || event.key.toLowerCase() !== 's') return;
  event.preventDefault();
  savePost('draft');
});

$('#editorUploadBtn').addEventListener('click', () => $('#editorFileInput').click());
if ($('#insertLinkBtn')) $('#insertLinkBtn').addEventListener('click', () => {
  const ta = editorBody;
  const start = ta.selectionStart ?? ta.value.length;
  const end = ta.selectionEnd ?? ta.value.length;
  const picked = ta.value.slice(start, end);
  const label = picked || '链接文字';
  const md = `[${label}](https://)`;
  ta.value = ta.value.slice(0, start) + md + ta.value.slice(end);
  if (picked) {
    // 光标落在 https:// 上，直接打字就能替换
    const urlAt = start + label.length + 3;
    ta.selectionStart = urlAt;
    ta.selectionEnd = urlAt + 8;
  } else {
    ta.selectionStart = start + 1;
    ta.selectionEnd = start + 1 + label.length;
  }
  ta.focus();
  renderPreview();
  updateWordCount();
  snack('方括号里是显示的文字，把 https:// 换成真实网址；选中一段文字再点「链接」可以直接包起来');
});
/* ---------- 视频链接提取（B 站 / YouTube） ---------- */
function videoLinkLabel(candidate) {
  if (candidate.short) return candidate.kind === 'bilibili' ? 'B站短链' : '短链';
  return candidate.kind === 'bilibili' ? 'B站' : 'YouTube';
}

function videoLinkMarkdown(candidate) {
  if (!candidate || !candidate.id) return '';
  return candidate.kind === 'bilibili'
    ? `\n@bilibili(${candidate.id})\n`
    : `\n@youtube(${candidate.id})\n`;
}

function openVideoLinkDialog() {
  if (!window.MyBlogVideoLink) {
    snack('视频识别脚本没有加载，刷新页面再试');
    return;
  }
  const box = openDialog(`
    <h2>从链接提取视频</h2>
    <p class="video-link-hint">把 B 站 / YouTube 的链接或整段分享文案粘进来，自动找出视频 ID。短链会帮你展开，多个结果默认选第一个。</p>
    <label class="video-link-label" for="videoLinkInput">链接或分享文案</label>
    <textarea class="video-link-input" id="videoLinkInput" rows="3" maxlength="2000" spellcheck="false" autocomplete="off" autocapitalize="off" autocorrect="off" placeholder="例如：https://b23.tv/xxxxxx&#10;或【视频标题】https://youtu.be/xxxxxxxxxxx 复制打开"></textarea>
    <div class="video-link-tools">
      <button class="btn btn-tonal btn-sm" id="videoLinkDetect" type="button">识别</button>
      <span class="video-link-status" id="videoLinkStatus" role="status" aria-live="polite">等待粘贴…</span>
    </div>
    <div class="video-link-result" id="videoLinkResult" aria-live="polite"></div>
    <div class="dialog-actions">
      <button class="btn btn-text" type="button" data-video-cancel>取消</button>
      <button class="btn btn-filled" id="videoLinkInsert" type="button" disabled>插入正文</button>
    </div>`, 'video-link-dialog');

  const input = box.querySelector('#videoLinkInput');
  const detect = box.querySelector('#videoLinkDetect');
  const status = box.querySelector('#videoLinkStatus');
  const result = box.querySelector('#videoLinkResult');
  const insert = box.querySelector('#videoLinkInsert');
  let candidates = [];
  let picked = null;
  let busy = false;
  let seq = 0;
  let timer = 0;

  const setStatus = (text) => { status.textContent = text; };

  const pickerHTML = (candidate, index, active) => `
    <button type="button" class="video-link-alt${active ? ' active' : ''}" data-video-index="${index}">
      <span class="video-link-badge">${esc(videoLinkLabel(candidate))}</span>
      <code>${esc(candidate.id || '展开短链')}</code>
    </button>`;

  function render() {
    insert.disabled = busy || !picked;
    if (busy) {
      result.innerHTML = `<div class="video-link-pending">正在识别，短链可能需要等一两秒…</div>`;
      return;
    }
    if (!input.value.trim()) {
      result.innerHTML = `<div class="video-link-empty">支持电脑链接、手机分享文案、b23.tv 短链、iframe 片段，以及直接写 BV 号 / 视频 ID。</div>`;
      return;
    }
    if (!candidates.length) {
      result.innerHTML = `<div class="video-link-error">没找到视频 ID。可以试试只粘链接本身，或检查链接里有没有 BV 号 / 11 位 YouTube ID。</div>`;
      return;
    }
    if (!picked) {
      const buttons = candidates.slice(0, 6).map((c, i) => pickerHTML(c, i, false)).join('');
      result.innerHTML = `<div class="video-link-empty">识别到 ${candidates.length} 个视频，点一个插入：</div><div class="video-link-alts">${buttons}</div>`;
      return;
    }
    const alternatives = candidates.slice(0, 6)
      .map((c, i) => ({ c, i }))
      .filter(({ i }) => candidates[i] !== picked)
      .map(({ c, i }) => pickerHTML(c, i, false))
      .join('');
    result.innerHTML = `
      <div class="video-link-picked">
        <span class="video-link-badge">${esc(videoLinkLabel(picked))}</span>
        <code>${esc(picked.id)}</code>
        <span class="video-link-ready">已识别</span>
      </div>
      ${alternatives ? `<div class="video-link-alts"><span>另外还有：</span>${alternatives}</div>` : ''}`;
  }

  async function resolveShort(index) {
    const my = ++seq;
    const candidate = candidates[index];
    if (!candidate) return;
    if (!candidate.short) {
      busy = false;
      picked = candidate;
      setStatus('已识别，直接插入即可');
      render();
      return;
    }
    busy = true;
    picked = null;
    setStatus('正在展开 B 站短链…');
    render();
    try {
      const data = await api('/api/admin/video/resolve', {
        method: 'POST',
        body: { url: candidate.url },
        timeout: 15000
      });
      if (my !== seq || !input.isConnected) return;
      const resolved = window.MyBlogVideoLink.extract(data && data.url)
        .find((item) => !item.short && item.kind === 'bilibili');
      if (!resolved) throw new Error('短链已经打开，但没有找到 BV 号，可能不是视频页');
      candidates[index] = resolved;
      picked = resolved;
      busy = false;
      setStatus('短链已展开');
      render();
    } catch (e) {
      if (my !== seq || !input.isConnected) return;
      busy = false;
      picked = null;
      setStatus(e && e.message ? e.message : '短链展开失败');
      render();
    }
  }

  async function recognize() {
    const raw = input.value;
    if (!raw.trim()) {
      seq += 1;
      candidates = [];
      picked = null;
      busy = false;
      setStatus('等待粘贴…');
      render();
      return;
    }
    const my = ++seq;
    const found = window.MyBlogVideoLink ? window.MyBlogVideoLink.extract(raw) : [];
    if (my !== seq) return;
    candidates = found;
    picked = null;
    if (!found.length) {
      busy = false;
      setStatus('没有识别到视频 ID');
      render();
      return;
    }
    if (found[0].short) {
      resolveShort(0);
      return;
    }
    busy = false;
    picked = found[0];
    setStatus(found.length > 1 ? `识别到 ${found.length} 个视频，默认选第一个` : '已识别，直接插入即可');
    render();
  }

  function scheduleRecognize() {
    clearTimeout(timer);
    timer = setTimeout(() => { if (input.isConnected) recognize(); }, 260);
  }

  input.addEventListener('input', () => {
    // 输入一变，旧结果立即作废，避免在防抖的 260ms 里误插上一个链接。
    seq += 1;
    picked = null;
    insert.disabled = true;
    scheduleRecognize();
  });
  detect.addEventListener('click', recognize);
  input.addEventListener('keydown', (e) => {
    if (e.key !== 'Enter' || e.shiftKey || e.isComposing) return;
    e.preventDefault();
    clearTimeout(timer);
    recognize();
  });
  result.addEventListener('click', (e) => {
    const btn = e.target.closest('[data-video-index]');
    if (!btn) return;
    const index = Number(btn.getAttribute('data-video-index'));
    if (Number.isInteger(index)) resolveShort(index);
  });
  insert.addEventListener('click', () => {
    if (busy || !picked) return;
    const markdown = videoLinkMarkdown(picked);
    closeDialog(true);
    insertAtCursor(editorBody, markdown);
    renderPreview();
    updateWordCount();
    snack(`已插入 ${videoLinkLabel(picked)}：${picked.id}`);
  });
  box.querySelector('[data-video-cancel]').addEventListener('click', () => closeDialog(false));
  render();
  try { input.focus({ preventScroll: true }); } catch (e) { input.focus(); }
}

if ($('#insertBiliBtn')) $('#insertBiliBtn').addEventListener('click', openVideoLinkDialog);
if ($('#insertYtBtn')) $('#insertYtBtn').addEventListener('click', openVideoLinkDialog);
function isAudioUpload(file) {
  if (/^video\//i.test(file.type || '')) return false;
  return /^audio\//i.test(file.type || '') || /\.(mp3|m4a|aac|ogg|oga|opus|wav|flac|weba|webm)$/i.test(file.name || '');
}

// 浏览器 <img> 能稳定显示的位图；SVG 会被 /media 当附件下载，TIFF / HEIC
// 等浏览器也不显示，插进正文只会变成裂图。
const DISPLAY_IMAGE_TYPE_RE = /^image\/(?:png|apng|jpe?g|pjpeg|gif|webp|avif|bmp|x-ms-bmp|x-icon|vnd\.microsoft\.icon|ico)$/i;
const DISPLAY_IMAGE_EXT_RE = /\.(?:png|apng|jpe?g|gif|webp|avif|bmp|ico)$/i;
function isDisplayImageFile(file) {
  if (!file) return false;
  const type = String(file.type || '').toLowerCase();
  if (DISPLAY_IMAGE_TYPE_RE.test(type)) return true;
  // 部分手机相册选择器会给出空类型；只有这种情况才退回扩展名判断。
  if (type && type !== 'application/octet-stream') return false;
  return DISPLAY_IMAGE_EXT_RE.test(file.name || '');
}
function isImageUpload(file) {
  return isDisplayImageFile(file);
}

function audioMarkdown(url, filename) {
  const title = String(filename || '').replace(/"/g, '“').replace(/\s+/g, ' ').trim().slice(0, 80);
  return title ? `\n@audio(${url} "${title}")\n` : `\n@audio(${url})\n`;
}

async function uploadEditorMedia(file, expect) {
  if (!file) return;
  if (expect === 'audio' && !isAudioUpload(file)) { snack('请选择音频文件'); return; }
  const fd = new FormData();
  fd.append('file', file);
  editorState.uploading += 1;
  try {
    // 音频 / 视频可能很大，不能用默认 12 秒超时；用 XHR 才能拿到真实上传进度
    const r = await uploadFormWithProgress('/api/admin/media', fd, `正在上传 ${file.name}`, 600000);
    const url = r.url || (r.id ? `/media/${r.id}` : '');
    if (!url) throw new Error('上传成功但没有拿到文件地址，刷新媒体库后再试');
    let insert;
    if (isImageUpload(file)) insert = `![${file.name}](${url})`;
    else if (isAudioUpload(file)) insert = audioMarkdown(url, file.name);
    else insert = `[${/^video\//i.test(file.type || '') ? '视频' : '文件'}：${file.name}](${url})`;
    insertAtCursor(editorBody, insert);
    renderPreview();
    updateWordCount();
    if (r.warning) snack(r.warning);
    else snack(r.via === 'parts' ? `已上传到 Telegram（${r.parts || ''} 个分片）` : r.storage === 'telegram' ? '已上传到 Telegram 存储' : '已上传到服务器磁盘');
  } catch (err) { snack(err.message); }
  finally { editorState.uploading = Math.max(0, editorState.uploading - 1); }
}

$('#editorFileInput').addEventListener('change', async (e) => {
  const file = e.target.files[0];
  e.target.value = '';
  await uploadEditorMedia(file);
});
if ($('#insertAudioBtn') && $('#editorAudioInput')) {
  $('#insertAudioBtn').addEventListener('click', () => $('#editorAudioInput').click());
  $('#editorAudioInput').addEventListener('change', async (e) => {
    const file = e.target.files[0];
    e.target.value = '';
    await uploadEditorMedia(file, 'audio');
  });
}
function insertAtCursor(textarea, text) {
  const start = textarea.selectionStart ?? textarea.value.length;
  const end = textarea.selectionEnd ?? textarea.value.length;
  textarea.value = textarea.value.slice(0, start) + text + textarea.value.slice(end);
  textarea.selectionStart = textarea.selectionEnd = start + text.length;
  textarea.focus();
  setEditorDirty(true);
}

/* ---------- 媒体库 ---------- */
const mediaState = { page: 1, pages: 1, q: '', req: 0 };
const mediaSearchInput = $('#mediaSearch');

function mediaThumbSrc(m) {
  if (!m) return '';
  if (m.thumb_url) return m.thumb_url;
  return m.url ? `${m.url}?thumb=1` : '';
}
function mediaIsImage(m) {
  const mime = String((m && m.mime) || '');
  // 只给浏览器能显示的位图渲染缩略图；SVG 是附件下载，TIFF / HEIC 等
  // <img> 也显示不了，统一显示成普通文件图标。
  return /^image\/(?:png|apng|jpe?g|pjpeg|gif|webp|avif|bmp|x-ms-bmp|x-icon|vnd\.microsoft\.icon|ico)$/i.test(mime);
}

async function loadMedia(page) {
  const target = Math.max(1, Number(page) || 1);
  mediaState.page = target;
  const seq = ++mediaState.req;
  const grid = $('#mediaGrid');
  if (!grid) return;
  grid.setAttribute('aria-busy', 'true');
  try {
    const q = mediaState.q;
    const d = await api(`/api/admin/media?page=${target}&per_page=60&q=${encodeURIComponent(q)}`);
    if (seq !== mediaState.req) return;
    const pages = Math.max(1, Number(d.pages) || Math.ceil((d.total || 0) / 60) || 1);
    mediaState.pages = pages;
    // 删掉当前页最后一张，或导入/搜索后页数变少：自动退到还有内容的页
    if (!d.items.length && target > 1) {
      loadMedia(Math.max(1, Math.min(target - 1, pages)));
      return;
    }
    $('#mediaCountChip').textContent = q
      ? `找到 ${fmtNum(d.total)} 个文件`
      : `共 ${fmtNum(d.total)} 个文件`;
    const pager = $('#mediaPager');
    if (pager) {
      pager.hidden = pages <= 1;
      const info = $('#mediaPageInfo');
      if (info) info.textContent = `第 ${target} / ${pages} 页`;
      const prev = $('#mediaPrevBtn');
      const next = $('#mediaNextBtn');
      if (prev) prev.disabled = target <= 1;
      if (next) next.disabled = target >= pages;
    }
    if (!d.items.length) {
      grid.innerHTML = q
        ? `<div class="empty-state" style="grid-column:1/-1">${icon('search', 'lg')}<h3>没有找到匹配文件</h3><p>换个文件名关键字试试</p></div>`
        : `<div class="empty-state" style="grid-column:1/-1">${icon('image', 'lg')}<h3>媒体库是空的</h3><p>上传的图片、视频与文件会出现在这里</p></div>`;
      return;
    }
    grid.innerHTML = d.items.map(m => {
      const isImage = mediaIsImage(m);
      const isAudio = (m.mime || '').startsWith('audio/');
      const thumb = isImage
        ? `<img class="media-thumb-img" src="${esc(mediaThumbSrc(m))}" alt="${esc(m.filename)}" loading="lazy" decoding="async" width="480" height="360" style="width:100%;height:120px;object-fit:cover">`
        : `<div class="media-thumb">${icon(isAudio ? 'music' : (m.mime || '').startsWith('video/') ? 'eye' : 'fileText', 'lg')}</div>`;
      return `<div class="card media-item" data-id="${m.id}">
        ${thumb}
        <div class="media-meta">
          <div class="name" title="${esc(m.filename)}">${esc(m.filename)}</div>
          <div class="sub"><span>${fmtBytes(m.size)}</span><span class="storage-tag ${m.storage === 'local' ? 'local' : ''}">${m.storage === 'telegram' ? 'TG' : '磁盘'}</span><button class="icon-btn small danger needs-content" data-media-delete aria-label="删除">${icon('trash', 'sm')}</button></div>
        </div>
      </div>`;
    }).join('');
  } catch (e) {
    if (seq === mediaState.req) snack(e.message);
  } finally {
    if (seq === mediaState.req) grid.removeAttribute('aria-busy');
  }
}

if (mediaSearchInput) {
  let searchTimer = 0;
  mediaSearchInput.addEventListener('input', () => {
    clearTimeout(searchTimer);
    searchTimer = setTimeout(() => {
      mediaState.q = mediaSearchInput.value.trim();
      loadMedia(1);
    }, 220);
  });
}
$('#mediaPrevBtn')?.addEventListener('click', () => loadMedia(mediaState.page - 1));
$('#mediaNextBtn')?.addEventListener('click', () => loadMedia(mediaState.page + 1));

$('#mediaUploadBtn').addEventListener('click', () => $('#mediaFileInput').click());
$('#mediaFileInput').addEventListener('change', async (e) => {
  const files = Array.from(e.target.files || []);
  for (let i = 0; i < files.length; i++) {
    const file = files[i];
    const fd = new FormData();
    fd.append('file', file);
    const label = files.length > 1 ? `第 ${i + 1}/${files.length} 个：${file.name}` : `正在上传 ${file.name}`;
    try {
      const r = await uploadFormWithProgress('/api/admin/media', fd, label, 600000);
      if (r.warning) snack(r.warning);
      else snack(files.length > 1 ? `已上传第 ${i + 1}/${files.length} 个：${file.name}` : `已上传：${file.name}`);
    } catch (err) { snack(`${file.name}：${err.message}`); }
  }
  e.target.value = '';
  if (mediaSearchInput) mediaSearchInput.value = '';
  mediaState.q = '';
  loadMedia(1);
});
$('#mediaGrid').addEventListener('click', async (e) => {
  const btn = e.target.closest('[data-media-delete]');
  if (!btn) return;
  const card = btn.closest('.media-item');
  const id = card.dataset.id;
  const ok = await confirmDialog({ title: '删除媒体', bodyHTML: '仅删除索引（Telegram 上已发送的文件仍保留在你的存储会话中）；如果它是文章封面会清空封面，如果它已加入相册也会从相册移除。确定？', confirmLabel: '删除', danger: true });
  if (!ok) return;
  try {
    await api(`/api/admin/media/${id}`, { method: 'DELETE' });
    snack('已删除');
    const left = $('#mediaGrid').querySelectorAll('.media-item').length;
    loadMedia(left <= 1 && mediaState.page > 1 ? mediaState.page - 1 : mediaState.page);
  } catch (err) { snack(err.message); }
});


/* ---------- 友链 ---------- */
const friendsState = { items: [], editing: 0, loading: false, refreshQueued: false, dirty: false };
window.addEventListener('beforeunload', (event) => {
  if (!friendsState.dirty) return;
  event.preventDefault();
  event.returnValue = '';
});
function setFriendDirty(dirty) {
  friendsState.dirty = !!dirty;
  const chip = $('#friendDirtyChip');
  if (chip) chip.hidden = !friendsState.dirty;
  const label = $('#friendSaveLabel');
  if (label) label.textContent = friendsState.editing ? '保存更改' : '保存友链';
}
function updateFriendAvatarPreview() {
  const box = $('#friendAvatarPreview');
  const img = $('#friendAvatarPreviewImg');
  if (!box || !img) return;
  const raw = ($('#friendAvatar')?.value || '').trim();
  if (!raw || !(raw.startsWith('/media/') || raw.startsWith('/static/') || /^https?:\/\//i.test(raw))) {
    box.hidden = true;
    img.removeAttribute('src');
    return;
  }
  img.onerror = () => { box.hidden = true; img.removeAttribute('src'); };
  img.onload = () => { box.hidden = false; };
  img.referrerPolicy = 'no-referrer';
  img.src = raw;
}

function friendAvatarNode(item) {
  const wrap = document.createElement('span');
  wrap.className = 'friend-admin-avatar';
  const raw = String((item && item.avatar) || '');
  if (raw && (raw.startsWith('/') || /^https?:\/\//i.test(raw))) {
    const img = document.createElement('img');
    img.alt = '';
    img.loading = 'lazy';
    img.decoding = 'async';
    img.referrerPolicy = 'no-referrer';
    img.src = raw;
    img.onerror = () => { img.remove(); wrap.textContent = String(item.name || '友').slice(0, 1); };
    wrap.appendChild(img);
  } else {
    wrap.textContent = String((item && item.name) || '友').slice(0, 1);
  }
  return wrap;
}

function renderFriendsAdmin() {
  const list = $('#friendAdminList');
  if (!list) return;
  list.innerHTML = '';
  const count = $('#friendCount');
  if (count) count.textContent = `${friendsState.items.length} 条`;
  if (!friendsState.items.length) {
    const empty = document.createElement('div');
    empty.className = 'friend-admin-empty';
    empty.textContent = '还没有友链。填写左侧表单，保存后会立刻出现在博客侧边栏。';
    list.appendChild(empty);
    return;
  }
  friendsState.items.forEach((item) => {
    const row = document.createElement('div');
    row.className = 'friend-admin-item';
    row.dataset.friendId = String(item.id);
    row.appendChild(friendAvatarNode(item));
    const main = document.createElement('div');
    main.className = 'friend-admin-main';
    const name = document.createElement('b');
    name.textContent = item.name || '（未命名）';
    const rawUrl = String(item.url || '');
    const link = /^https?:\/\//i.test(rawUrl) ? document.createElement('a') : document.createElement('span');
    if (link.tagName === 'A') {
      link.href = rawUrl;
      link.target = '_blank';
      link.rel = 'noopener noreferrer';
    }
    link.textContent = rawUrl;
    main.append(name, link);
    if (item.description) {
      const desc = document.createElement('span');
      desc.textContent = item.description;
      main.appendChild(desc);
    }
    row.appendChild(main);
    const actions = document.createElement('span');
    actions.className = 'friend-admin-actions';
    const toggle = document.createElement('button');
    toggle.type = 'button';
    toggle.className = `friend-status-toggle${item.enabled ? ' is-enabled' : ''}`;
    toggle.dataset.friendToggle = String(item.id);
    toggle.setAttribute('aria-pressed', item.enabled ? 'true' : 'false');
    toggle.setAttribute('aria-label', `${item.enabled ? '隐藏' : '显示'}友链 ${item.name}`);
    toggle.textContent = item.enabled ? '显示中' : '已隐藏';
    const edit = document.createElement('button');
    edit.type = 'button';
    edit.className = 'icon-btn small';
    edit.dataset.friendEdit = String(item.id);
    edit.setAttribute('aria-label', `编辑 ${item.name}`);
    edit.innerHTML = icon('edit', 'sm');
    const del = document.createElement('button');
    del.type = 'button';
    del.className = 'icon-btn small danger';
    del.dataset.friendDelete = String(item.id);
    del.setAttribute('aria-label', `删除 ${item.name}`);
    del.innerHTML = icon('trash', 'sm');
    actions.append(toggle, edit, del);
    row.appendChild(actions);
    list.appendChild(row);
  });
  if (window.hydrateIcons) hydrateIcons(list);
}

async function loadFriends() {
  if (friendsState.loading) { friendsState.refreshQueued = true; return; }
  friendsState.loading = true;
  const list = $('#friendAdminList');
  if (list) list.innerHTML = '<div class="friend-admin-empty">正在加载友链…</div>';
  try {
    const d = await api('/api/admin/friends');
    friendsState.items = Array.isArray(d.items) ? d.items : [];
    renderFriendsAdmin();
  } catch (e) {
    if (list) list.innerHTML = '<div class="friend-admin-empty">友链加载失败，点这里重试</div>';
    snack(e.message);
  } finally {
    friendsState.loading = false;
    if (friendsState.refreshQueued) {
      friendsState.refreshQueued = false;
      void loadFriends();
    }
  }
}

function resetFriendForm() {
  friendsState.editing = 0;
  const set = (id, value) => { const el = $('#' + id); if (el) el.value = value; };
  set('friendName', '');
  set('friendUrl', '');
  set('friendDesc', '');
  set('friendAvatar', '');
  set('friendOrder', '0');
  const enabled = $('#friendEnabled');
  if (enabled) enabled.checked = true;
  const title = $('#friendFormTitle');
  if (title) title.textContent = '添加友链';
  const cancel = $('#friendCancelBtn');
  if (cancel) cancel.hidden = true;
  setFriendDirty(false);
  updateFriendAvatarPreview();
}

function fillFriendForm(item) {
  friendsState.editing = Number(item.id) || 0;
  const set = (id, value) => { const el = $('#' + id); if (el) el.value = value == null ? '' : value; };
  set('friendName', item.name);
  set('friendUrl', item.url);
  set('friendDesc', item.description);
  set('friendAvatar', item.avatar);
  set('friendOrder', item.sort_order || 0);
  const enabled = $('#friendEnabled');
  if (enabled) enabled.checked = !!item.enabled;
  const title = $('#friendFormTitle');
  if (title) title.textContent = '编辑友链';
  const cancel = $('#friendCancelBtn');
  if (cancel) cancel.hidden = false;
  setFriendDirty(false);
  updateFriendAvatarPreview();
  const card = $('#friendName');
  if (card) card.focus({ preventScroll: true });
}

$('#friendSaveBtn')?.addEventListener('click', async () => {
  const name = ($('#friendName').value || '').trim();
  const url = ($('#friendUrl').value || '').trim();
  if (!name) { snack('请填写友链名称'); $('#friendName').focus(); return; }
  if (!/^https?:\/\//i.test(url)) { snack('友链链接必须以 http:// 或 https:// 开头'); $('#friendUrl').focus(); return; }
  if (friendsState.editing && !friendsState.dirty) { snack('没有需要保存的修改'); return; }
  const body = {
    name,
    url,
    description: ($('#friendDesc').value || '').trim(),
    avatar: ($('#friendAvatar').value || '').trim(),
    sort_order: Number($('#friendOrder').value) || 0,
    enabled: !!$('#friendEnabled').checked,
  };
  const btn = $('#friendSaveBtn');
  const done = setButtonBusy(btn, '保存中…');
  try {
    if (friendsState.editing) {
      await api(`/api/admin/friends/${friendsState.editing}`, { method: 'PUT', body });
      snack('友链已更新');
    } else {
      await api('/api/admin/friends', { method: 'POST', body });
      snack('友链已添加');
    }
    resetFriendForm();
    await loadFriends();
  } catch (e) { snack(e.message); }
  finally { done(); }
});
$('#friendCancelBtn')?.addEventListener('click', resetFriendForm);
$('#friendFormCard')?.addEventListener('input', (event) => {
  if (event.target.matches('input:not([type="file"]), textarea')) {
    setFriendDirty(true);
    if (event.target.id === 'friendAvatar') updateFriendAvatarPreview();
  }
});
$('#friendFormCard')?.addEventListener('change', (event) => {
  if (event.target.matches('input:not([type="file"]), textarea')) setFriendDirty(true);
});
$('#friendAvatarUploadBtn')?.addEventListener('click', () => $('#friendAvatarFile')?.click());
$('#friendAvatarFile')?.addEventListener('change', async (event) => {
  const file = event.target.files && event.target.files[0];
  event.target.value = '';
  if (!file) return;
  if (!isDisplayImageFile(file)) { snack('请选择 PNG / JPG / WebP / GIF / AVIF / BMP / ICO 图片'); return; }
  if (file.size > 8 * 1024 * 1024) { snack('友链图标不能超过 8MB'); return; }
  const button = $('#friendAvatarUploadBtn');
  const oldHTML = button.innerHTML;
  button.disabled = true;
  try {
    const fd = new FormData();
    fd.append('file', file, file.name || 'friend-icon.png');
    const uploaded = await uploadFormWithProgress('/api/admin/friends/avatar', fd, `正在上传友链图标 ${file.name}`, 300000);
    $('#friendAvatar').value = uploaded.url;
    setFriendDirty(true);
    updateFriendAvatarPreview();
    snack(uploaded.warning ? `图片已上传；保存友链后生效（${uploaded.warning}）` : '图片已上传，保存友链后生效');
  } catch (error) { snack(error.message || '图标上传失败'); }
  finally { button.disabled = false; button.innerHTML = oldHTML; hydrateIcons(button); }
});
$('#friendFaviconBtn')?.addEventListener('click', async () => {
  const raw = ($('#friendUrl')?.value || '').trim();
  let site;
  try { site = new URL(raw); } catch (_) { snack('请先填写有效的友链地址'); $('#friendUrl')?.focus(); return; }
  const host = site.hostname.toLowerCase().replace(/\.$/, '');
  const privateLooking = !host.includes('.') || host === 'localhost' || host.endsWith('.localhost')
    || host.endsWith('.local') || host.endsWith('.internal') || host.endsWith('.test')
    || host.endsWith('.home') || host.endsWith('.lan') || host.endsWith('.onion')
    || host.endsWith('.arpa') || host.endsWith('.intranet') || host.endsWith('.localdomain')
    || host.startsWith('[') || /^\d+(?:\.\d+){3}$/.test(host);
  if (site.protocol !== 'https:' || site.username || site.password || (site.port && site.port !== '443') || privateLooking) {
    snack('仅支持标准 HTTPS 公网域名的站点图标；本地地址、IP 地址和非标准端口不抓取');
    return;
  }
  const button = $('#friendFaviconBtn');
  button.disabled = true;
  const candidates = ['/favicon.ico', '/favicon.png', '/apple-touch-icon.png', '/apple-touch-icon-precomposed.png'];
  try {
    for (const path of candidates) {
      const candidate = new URL(path, site.origin).href;
      const found = await new Promise((resolve) => {
        const img = new Image();
        let settled = false;
        const finish = (ok) => {
          if (settled) return;
          settled = true;
          clearTimeout(timer);
          resolve(ok);
        };
        const timer = setTimeout(() => {
          img.onload = null;
          img.onerror = null;
          img.src = 'data:,';
          finish(false);
        }, 4000);
        img.referrerPolicy = 'no-referrer';
        img.onload = () => finish(img.naturalWidth > 0 && img.naturalHeight > 0);
        img.onerror = () => finish(false);
        img.src = candidate;
      });
      if (!found) continue;
      $('#friendAvatar').value = candidate;
      setFriendDirty(true);
      updateFriendAvatarPreview();
      snack('找到站点图标；保存友链后生效');
      return;
    }
    snack('常见图标路径都没找到，请改用本地上传');
  } finally { button.disabled = false; }
});
$('#friendAdminList')?.addEventListener('click', async (e) => {
  const toggleBtn = e.target.closest('[data-friend-toggle]');
  if (toggleBtn) {
    const item = friendsState.items.find((it) => Number(it.id) === Number(toggleBtn.dataset.friendToggle));
    if (!item) return;
    if (friendsState.editing === Number(item.id) && friendsState.dirty) {
      snack('当前表单有未保存修改，请先保存或取消，再切换显示状态');
      return;
    }
    const enabled = !item.enabled;
    toggleBtn.disabled = true;
    try {
      await api(`/api/admin/friends/${item.id}`, {
        method: 'PUT',
        body: {
          name: item.name, url: item.url, description: item.description, avatar: item.avatar,
          sort_order: item.sort_order, enabled,
        },
      });
      item.enabled = enabled;
      toggleBtn.classList.toggle('is-enabled', enabled);
      toggleBtn.setAttribute('aria-pressed', enabled ? 'true' : 'false');
      toggleBtn.setAttribute('aria-label', `${enabled ? '隐藏' : '显示'}友链 ${item.name}`);
      toggleBtn.textContent = enabled ? '显示中' : '已隐藏';
      if (friendsState.editing === Number(item.id)) $('#friendEnabled').checked = enabled;
      snack(enabled ? '友链已显示' : '友链已隐藏');
    } catch (error) { snack(error.message || '切换友链状态失败'); }
    finally { toggleBtn.disabled = false; }
    return;
  }
  const editBtn = e.target.closest('[data-friend-edit]');
  if (editBtn) {
    if (friendsState.dirty) {
      const discard = await confirmDialog({
        title: '放弃未保存的修改？',
        bodyHTML: '切换到另一条友链会覆盖当前表单里的修改。',
        confirmLabel: '放弃并继续',
        danger: true,
      });
      if (!discard) return;
    }
    const item = friendsState.items.find((it) => Number(it.id) === Number(editBtn.dataset.friendEdit));
    if (item) fillFriendForm(item);
    return;
  }
  const delBtn = e.target.closest('[data-friend-delete]');
  if (!delBtn) return;
  const item = friendsState.items.find((it) => Number(it.id) === Number(delBtn.dataset.friendDelete));
  if (!item) return;
  const ok = await confirmDialog({
    title: '删除友链',
    bodyHTML: `确定从博客侧边栏移除 <b>${esc(item.name)}</b> 吗？`,
    confirmLabel: '删除',
    danger: true,
  });
  if (!ok) return;
  try {
    await api(`/api/admin/friends/${item.id}`, { method: 'DELETE' });
    snack('友链已删除');
    if (friendsState.editing === Number(item.id)) resetFriendForm();
    await loadFriends();
  } catch (err) { snack(err.message); }
});

/* ---------- 相册 ---------- */
const albumAdminState = { page: 1, pages: 1, total: 0, req: 0, uploading: false, albumId: 0, albums: [], editingAlbum: 0 };
const ALBUM_ADMIN_PAGE_SIZE = 48;

function albumGroupName(id) {
  const item = albumAdminState.albums.find((a) => Number(a.id) === Number(id));
  return item ? item.name : '';
}

function updateAlbumUploadTarget() {
  const el = $('#albumUploadTarget');
  if (!el) return;
  const name = albumGroupName(albumAdminState.albumId);
  el.textContent = name ? `当前：${name}` : '';
}

function resetAlbumGroupForm() {
  albumAdminState.editingAlbum = 0;
  $('#albumGroupName').value = '';
  $('#albumGroupDesc').value = '';
  $('#albumGroupOrder').value = '0';
  const btn = $('#albumGroupSaveBtn');
  if (btn) btn.innerHTML = icon('plus', 'sm') + '新建相册';
  const cancel = $('#albumGroupCancelBtn');
  if (cancel) cancel.hidden = true;
}

function renderAlbumGroups() {
  const list = $('#albumGroupList');
  if (!list) return;
  list.innerHTML = '';
  const count = $('#albumGroupCount');
  if (count) count.textContent = `${albumAdminState.albums.length} 个`;
  if (!albumAdminState.albums.length) {
    const empty = document.createElement('div');
    empty.className = 'album-group-empty';
    empty.textContent = '还没有相册分组。';
    list.appendChild(empty);
    return;
  }
  albumAdminState.albums.forEach((album) => {
    const wrap = document.createElement('span');
    wrap.className = 'album-group-item' + (Number(album.id) === Number(albumAdminState.albumId) ? ' active' : '');
    const pick = document.createElement('button');
    pick.type = 'button';
    pick.className = 'album-group-pick';
    pick.dataset.albumPick = String(album.id);
    const name = document.createElement('b');
    name.textContent = album.name || '未命名相册';
    const num = document.createElement('span');
    num.textContent = `${album.count || 0} 张`;
    pick.append(name, num);
    const edit = document.createElement('button');
    edit.type = 'button';
    edit.className = 'album-group-edit';
    edit.dataset.albumEdit = String(album.id);
    edit.title = '编辑相册名称';
    edit.setAttribute('aria-label', `编辑 ${album.name}`);
    edit.innerHTML = icon('edit', 'sm');
    const del = document.createElement('button');
    del.type = 'button';
    del.className = 'icon-btn small danger';
    del.dataset.albumGroupDelete = String(album.id);
    del.title = '删除相册分组（照片仍保留在媒体库）';
    del.setAttribute('aria-label', `删除 ${album.name}`);
    del.innerHTML = icon('trash', 'sm');
    wrap.append(pick, edit, del);
    list.appendChild(wrap);
  });
  if (window.hydrateIcons) hydrateIcons(list);
  updateAlbumUploadTarget();
}

async function loadAlbumGroups() {
  try {
    const d = await api('/api/admin/albums');
    albumAdminState.albums = Array.isArray(d.items) ? d.items : [];
    if (!albumAdminState.albums.some((a) => Number(a.id) === Number(albumAdminState.albumId))) {
      albumAdminState.albumId = albumAdminState.albums.length ? Number(albumAdminState.albums[0].id) : 0;
    }
    renderAlbumGroups();
    await loadAlbumAdmin(1);
  } catch (e) { snack(e.message); }
}

function selectAlbum(id) {
  if (albumAdminState.uploading) { snack('照片还在上传，等这批传完再切换相册'); return; }
  albumAdminState.albumId = Number(id) || 0;
  albumAdminState.loaded = false;
  renderAlbumGroups();
  loadAlbumAdmin(1);
}

$('#albumGroupSaveBtn')?.addEventListener('click', async () => {
  if (albumAdminState.uploading) { snack('照片还在上传，等这批传完再管理相册分组'); return; }
  const name = ($('#albumGroupName').value || '').trim();
  if (!name) { snack('请填写相册名称'); $('#albumGroupName').focus(); return; }
  const body = {
    name,
    description: ($('#albumGroupDesc').value || '').trim(),
    sort_order: Number($('#albumGroupOrder').value) || 0,
  };
  const btn = $('#albumGroupSaveBtn');
  const done = setButtonBusy(btn, '保存中…');
  try {
    if (albumAdminState.editingAlbum) {
      await api(`/api/admin/albums/${albumAdminState.editingAlbum}`, { method: 'PUT', body });
      snack('相册已更新');
    } else {
      const r = await api('/api/admin/albums', { method: 'POST', body });
      albumAdminState.albumId = Number(r.album && r.album.id) || albumAdminState.albumId;
      snack('相册已创建');
    }
    resetAlbumGroupForm();
    await loadAlbumGroups();
  } catch (e) { snack(e.message); }
  finally { done(); }
});
$('#albumGroupCancelBtn')?.addEventListener('click', resetAlbumGroupForm);
$('#albumGroupList')?.addEventListener('click', async (e) => {
  if (albumAdminState.uploading) { snack('照片还在上传，等这批传完再管理相册分组'); return; }
  const pick = e.target.closest('[data-album-pick]');
  if (pick) { selectAlbum(pick.dataset.albumPick); return; }
  const edit = e.target.closest('[data-album-edit]');
  if (edit) {
    const item = albumAdminState.albums.find((a) => Number(a.id) === Number(edit.dataset.albumEdit));
    if (!item) return;
    albumAdminState.editingAlbum = Number(item.id);
    $('#albumGroupName').value = item.name || '';
    $('#albumGroupDesc').value = item.description || '';
    $('#albumGroupOrder').value = item.sort_order || 0;
    const btn = $('#albumGroupSaveBtn');
    if (btn) btn.innerHTML = icon('save', 'sm') + '保存相册';
    $('#albumGroupCancelBtn').hidden = false;
    $('#albumGroupName').focus({ preventScroll: true });
    return;
  }
  const del = e.target.closest('[data-album-group-delete]');
  if (!del) return;
  const item = albumAdminState.albums.find((a) => Number(a.id) === Number(del.dataset.albumGroupDelete));
  if (!item) return;
  const ok = await confirmDialog({
    title: '删除相册分组',
    bodyHTML: `确定删除 <b>${esc(item.name)}</b> 吗？只删除这个分组和照片说明，照片继续留在媒体库，不会删除文件。`,
    confirmLabel: '删除',
    danger: true,
  });
  if (!ok) return;
  try {
    await api(`/api/admin/albums/${item.id}`, { method: 'DELETE' });
    snack('相册已删除');
    if (Number(albumAdminState.albumId) === Number(item.id)) albumAdminState.albumId = 0;
    if (albumAdminState.editingAlbum === Number(item.id)) resetAlbumGroupForm();
    await loadAlbumGroups();
  } catch (err) { snack(err.message); }
});

function albumAdminThumb(item) {
  const img = document.createElement('img');
  img.alt = item.caption || item.filename || '相册照片';
  img.loading = 'lazy';
  img.decoding = 'async';
  img.width = 480;
  img.height = 360;
  img.src = item.thumb_url || item.url;
  img.onerror = () => { img.onerror = null; img.src = item.url; };
  return img;
}

function renderAlbumAdmin(d) {
  const grid = $('#albumAdminGrid');
  if (!grid) return;
  grid.innerHTML = '';
  const items = Array.isArray(d.items) ? d.items : [];
  albumAdminState.total = Number(d.total) || 0;
  albumAdminState.pages = Math.max(1, Number(d.pages) || 1);
  albumAdminState.page = Math.max(1, Number(d.page) || 1);
  const count = $('#albumAdminCount');
  if (count) count.textContent = `共 ${fmtNum(albumAdminState.total)} 张照片`;
  const pager = $('#albumAdminPager');
  if (pager) {
    pager.hidden = albumAdminState.pages <= 1;
    const info = $('#albumAdminPageInfo');
    if (info) info.textContent = `第 ${albumAdminState.page} / ${albumAdminState.pages} 页`;
    const prev = $('#albumAdminPrev');
    const next = $('#albumAdminNext');
    if (prev) prev.disabled = albumAdminState.page <= 1;
    if (next) next.disabled = albumAdminState.page >= albumAdminState.pages;
  }
  if (!items.length) {
    grid.innerHTML = `<div class="empty-state" style="grid-column:1/-1">${icon('image', 'lg')}<h3>相册还是空的</h3><p>从设备上传照片，或从媒体库选择；媒体库上传的文件不会自动加入相册</p></div>`;
    return;
  }
  items.forEach((item) => {
    const card = document.createElement('div');
    card.className = 'card media-item album-admin-item';
    card.dataset.albumId = String(item.id);
    card.appendChild(albumAdminThumb(item));
    const meta = document.createElement('div');
    meta.className = 'album-admin-meta';
    const caption = document.createElement('input');
    caption.type = 'text';
    caption.className = 'album-caption-input';
    caption.maxLength = 200;
    caption.placeholder = '照片说明（可留空）';
    caption.value = item.caption || '';
    caption.dataset.albumCaption = String(item.id);
    const orderRow = document.createElement('label');
    orderRow.className = 'album-order-row';
    const orderLabel = document.createElement('span');
    orderLabel.textContent = '排序';
    const orderInput = document.createElement('input');
    orderInput.type = 'number';
    orderInput.min = '-999999';
    orderInput.max = '999999';
    orderInput.value = String(item.sort_order || 0);
    orderInput.dataset.albumOrder = String(item.id);
    orderInput.title = '数字越小越靠前';
    orderInput.setAttribute('aria-label', '照片排序，数字越小越靠前');
    orderRow.append(orderLabel, orderInput);
    const sub = document.createElement('div');
    sub.className = 'sub';
    const name = document.createElement('span');
    name.textContent = item.filename || '';
    name.title = item.filename || '';
    name.style.cssText = 'min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap';
    const storage = document.createElement('span');
    storage.className = 'storage-tag ' + (item.storage === 'local' ? 'local' : '');
    storage.textContent = item.storage === 'telegram' ? 'TG' : '磁盘';
    sub.append(name, storage);
    const actions = document.createElement('div');
    actions.className = 'album-admin-actions';
    const save = document.createElement('button');
    save.type = 'button';
    save.className = 'btn btn-text btn-sm';
    save.dataset.albumSaveCaption = String(item.id);
    save.textContent = '保存';
    const del = document.createElement('button');
    del.type = 'button';
    del.className = 'icon-btn small danger';
    del.dataset.albumDelete = String(item.id);
    del.title = '从相册移除（照片仍保留在媒体库）';
    del.setAttribute('aria-label', '从相册移除');
    del.innerHTML = icon('trash', 'sm');
    actions.append(save, del);
    meta.append(caption, orderRow, sub, actions);
    card.appendChild(meta);
    grid.appendChild(card);
  });
  if (window.hydrateIcons) hydrateIcons(grid);
}

async function loadAlbumAdmin(page) {
  const target = Math.max(1, Number(page) || 1);
  albumAdminState.page = target;
  const seq = ++albumAdminState.req;
  const grid = $('#albumAdminGrid');
  if (!grid) return;
  grid.setAttribute('aria-busy', 'true');
  try {
    const albumQuery = albumAdminState.albumId ? `&album_id=${albumAdminState.albumId}` : '';
    const d = await api(`/api/admin/album?page=${target}&per_page=${ALBUM_ADMIN_PAGE_SIZE}${albumQuery}`);
    if (seq !== albumAdminState.req) return;
    if (!d.items.length && target > 1) {
      loadAlbumAdmin(Math.max(1, Math.min(target - 1, d.pages || 1)));
      return;
    }
    renderAlbumAdmin(d);
  } catch (e) {
    if (seq === albumAdminState.req) snack(e.message);
  } finally {
    if (seq === albumAdminState.req) grid.removeAttribute('aria-busy');
  }
}

$('#albumAdminPrev')?.addEventListener('click', () => { if (albumAdminState.page > 1) loadAlbumAdmin(albumAdminState.page - 1); });
$('#albumAdminNext')?.addEventListener('click', () => { if (albumAdminState.page < albumAdminState.pages) loadAlbumAdmin(albumAdminState.page + 1); });
$('#albumAdminRefresh')?.addEventListener('click', () => loadAlbumGroups());

async function saveAlbumCaption(id, input, btn) {
  const done = setButtonBusy(btn, '保存中…');
  const orderInput = $(`[data-album-order="${id}"]`);
  const body = { caption: (input.value || '').trim() };
  if (orderInput) body.sort_order = Number(orderInput.value) || 0;
  try {
    await api(`/api/admin/album/${id}`, { method: 'PUT', body });
    snack('照片说明与排序已保存');
    await loadAlbumAdmin(albumAdminState.page);
  } catch (e) { snack(e.message); }
  finally { done(); }
}

$('#albumAdminGrid')?.addEventListener('click', async (e) => {
  const saveBtn = e.target.closest('[data-album-save-caption]');
  if (saveBtn) {
    const id = Number(saveBtn.dataset.albumSaveCaption);
    const input = $(`[data-album-caption="${id}"]`);
    if (input) await saveAlbumCaption(id, input, saveBtn);
    return;
  }
  const delBtn = e.target.closest('[data-album-delete]');
  if (!delBtn) return;
  const id = Number(delBtn.dataset.albumDelete);
  const ok = await confirmDialog({
    title: '从相册移除',
    bodyHTML: '只从相册移除这张照片，<b>不会删除媒体库里的原图</b>。确定？',
    confirmLabel: '移除',
    danger: true,
  });
  if (!ok) return;
  try {
    await api(`/api/admin/album/${id}`, { method: 'DELETE' });
    snack('已从相册移除');
    const left = $('#albumAdminGrid').querySelectorAll('.album-admin-item').length;
    loadAlbumAdmin(left <= 1 && albumAdminState.page > 1 ? albumAdminState.page - 1 : albumAdminState.page);
  } catch (err) { snack(err.message); }
});
$('#albumAdminGrid')?.addEventListener('keydown', async (e) => {
  if (e.key !== 'Enter') return;
  const caption = e.target.closest('[data-album-caption]');
  const order = e.target.closest('[data-album-order]');
  const id = Number((caption && caption.dataset.albumCaption) || (order && order.dataset.albumOrder));
  if (!id) return;
  e.preventDefault();
  const input = $(`[data-album-caption="${id}"]`);
  const btn = $(`[data-album-save-caption="${id}"]`);
  if (input && btn) await saveAlbumCaption(id, input, btn);
});

function albumIsImageFile(file) {
  return isDisplayImageFile(file);
}

function setAlbumUploadUI(active, text) {
  albumAdminState.uploading = active;
  const input = $('#albumFileInput');
  if (input) input.disabled = active;
  const bar = $('#albumProgress');
  if (bar) bar.hidden = !active && !text;
  const status = $('#albumUploadStatus');
  if (status && text != null) status.textContent = text;
}

function setAlbumProgress(done, total, label) {
  const pct = total ? Math.round((done / total) * 100) : 0;
  const bar = $('#albumProgressBar');
  if (bar) bar.style.width = pct + '%';
  const status = $('#albumUploadStatus');
  if (status) status.textContent = `${label}（${done}/${total}）`;
}

/* 从媒体库多选照片加入当前相册 */
const albumPickerState = { selected: new Set(), seq: 0 };

function updateAlbumPickerFooter() {
  const n = albumPickerState.selected.size;
  const hint = $('#albumPickerHint');
  if (hint) hint.textContent = n ? `已选 ${n} 张；已在当前相册里的照片会自动跳过。` : '点图片多选；最多显示最近 100 张，可搜索文件名；已在相册里的会自动跳过。';
  const btn = $('#albumPickerAddBtn');
  if (btn) btn.disabled = !n;
}

async function loadAlbumPicker(q) {
  const grid = $('#albumPickerGrid');
  if (!grid) return;
  const seq = ++albumPickerState.seq;
  grid.innerHTML = '<div class="picker-empty">正在加载媒体库…</div>';
  if ($('#albumPickerHint')) $('#albumPickerHint').textContent = '正在读取图片媒体库…';
  try {
    const suffix = q ? `&q=${encodeURIComponent(q)}` : '';
    const r = await api(`/api/admin/media?per_page=100&images=1${suffix}`);
    if (seq !== albumPickerState.seq) return;
    const imgs = (r.items || []).filter((m) => mediaIsImage(m));
    if (!imgs.length) {
      grid.innerHTML = `<div class="picker-empty">${q ? '没有找到匹配图片' : '媒体库里还没有图片，先去媒体库上传，或直接从设备选择上传。'}</div>`;
      updateAlbumPickerFooter();
      if ($('#albumPickerHint')) $('#albumPickerHint').textContent = q ? '没有找到符合条件的图片。' : '媒体库里还没有图片，可以先上传图片。';
      return;
    }
    grid.innerHTML = imgs.map((m) => {
      const on = albumPickerState.selected.has(Number(m.id));
      return `<button type="button" class="picker-item" data-media-id="${m.id}" aria-label="选择图片：${esc(m.filename)}" aria-pressed="${on ? 'true' : 'false'}" title="${esc(m.filename)}"><img src="${esc(mediaThumbSrc(m))}" alt="" loading="lazy" decoding="async" width="240" height="160"></button>`;
    }).join('');
    updateAlbumPickerFooter();
    if ($('#albumPickerHint')) $('#albumPickerHint').textContent = `找到 ${imgs.length} 张图片，勾选后可加入相册。`;
  } catch (e) {
    if (seq !== albumPickerState.seq) return;
    grid.innerHTML = `<div class="picker-empty">${esc(e.message)}</div>`;
    if ($('#albumPickerHint')) $('#albumPickerHint').textContent = `加载失败：${e.message}`;
  }
}

function openAlbumPicker() {
  if (albumAdminState.uploading) { snack('照片还在上传，等这批传完再从媒体库选择'); return; }
  if (!albumAdminState.albumId) { snack('请先选择一个相册分组'); return; }
  const dlg = $('#albumPicker');
  if (!dlg) return;
  albumPickerState.selected.clear();
  const search = $('#albumPickerSearch');
  if (search) search.value = '';
  openAuxiliaryModal(dlg, '#albumPickerSearch');
  updateAlbumPickerFooter();
  loadAlbumPicker('');
}

function closeAlbumPicker() {
  const dlg = $('#albumPicker');
  if (dlg) closeAuxiliaryModal(dlg);
  albumPickerState.seq += 1;
  albumPickerState.selected.clear();
}

async function addAlbumPickerSelection() {
  const ids = Array.from(albumPickerState.selected);
  if (!ids.length) return;
  const target = albumAdminState.albumId;
  if (!target) { snack('请先选择一个相册分组'); return; }
  const btn = $('#albumPickerAddBtn');
  const done = setButtonBusy(btn, '加入中…');
  try {
    let added = 0;
    let skipped = 0;
    for (let i = 0; i < ids.length; i += 100) {
      const r = await api('/api/admin/album', { method: 'POST', body: { media_ids: ids.slice(i, i + 100), album_id: target } });
      added += Number(r.added) || 0;
      skipped += Number(r.skipped) || 0;
    }
    closeAlbumPicker();
    snack(`已加入 ${added} 张${skipped ? `，${skipped} 张已在相册里` : ''}`);
    await loadAlbumGroups();
  } catch (e) { snack(e.message); }
  finally { done(); }
}

$('#albumPickFromLibraryBtn')?.addEventListener('click', openAlbumPicker);
$('#albumPickerClose')?.addEventListener('click', closeAlbumPicker);
if ($('#albumPicker')) {
  $('#albumPicker').addEventListener('click', (e) => {
    if (e.target === $('#albumPicker')) { closeAlbumPicker(); return; }
    const item = e.target.closest ? e.target.closest('.picker-item') : null;
    if (!item) return;
    const id = Number(item.getAttribute('data-media-id'));
    if (!id) return;
    if (albumPickerState.selected.has(id)) albumPickerState.selected.delete(id);
    else albumPickerState.selected.add(id);
    item.setAttribute('aria-pressed', albumPickerState.selected.has(id) ? 'true' : 'false');
    updateAlbumPickerFooter();
  });
}
if ($('#albumPickerAddBtn')) $('#albumPickerAddBtn').addEventListener('click', addAlbumPickerSelection);
if ($('#albumPickerSearch')) {
  let timer = 0;
  $('#albumPickerSearch').addEventListener('input', (e) => {
    const q = e.target.value.trim();
    clearTimeout(timer);
    timer = setTimeout(() => loadAlbumPicker(q), 220);
  });
}

async function albumUploadFiles(fileList) {
  if (albumAdminState.uploading) return;
  const files = Array.from(fileList || []).filter(albumIsImageFile);
  const input = $('#albumFileInput');
  if (input) input.value = '';
  if (!files.length) { snack('请选择 PNG / JPG / WebP / GIF / AVIF 图片'); return; }
  const targetAlbumId = albumAdminState.albumId || undefined;
  setAlbumUploadUI(true, `准备上传 ${files.length} 张照片…`);
  const progress = $('#albumProgress');
  if (progress) progress.hidden = false;
  setAlbumProgress(0, files.length, '正在上传');
  const queue = files.slice();
  const ids = [];
  const failures = [];
  let done = 0;
  const worker = async () => {
    while (queue.length) {
      const file = queue.shift();
      const fd = new FormData();
      fd.append('file', file, file.name || 'photo.jpg');
      try {
        const r = await uploadWithProgress('/api/admin/album/upload', fd, { timeout: 600000 });
        if (r && r.id) ids.push(Number(r.id));
        else failures.push(`${file.name}：上传成功但没有拿到媒体 ID`);
      } catch (err) {
        failures.push(`${file.name}：${err.message}`);
      }
      done += 1;
      setAlbumProgress(done, files.length, `正在上传：${file.name}`);
      // 让出主线程，几百张照片排队时页面仍可滚动 / 切换输入
      await new Promise((resolve) => setTimeout(resolve, 0));
    }
  };
  //最多同时传 2 张：兼顾速度与浏览器/Telegram 的并发承受能力
  const workers = Array.from({ length: Math.min(2, files.length) }, worker);
  await Promise.all(workers);
  const hint = $('#albumUploadHint');
  if (ids.length) {
    setAlbumUploadUI(true, `正在把 ${ids.length} 张照片加入相册…`);
    let added = 0;
    let skipped = 0;
    try {
      for (let i = 0; i < ids.length; i += 100) {
        const r = await api('/api/admin/album', { method: 'POST', body: { media_ids: ids.slice(i, i + 100), album_id: targetAlbumId } });
        added += Number(r.added) || 0;
        skipped += Number(r.skipped) || 0;
      }
      setAlbumUploadUI(false, `上传完成：新增 ${added} 张${skipped ? `，${skipped} 张已在相册里` : ''}`);
      const bar = $('#albumProgressBar');
      if (bar) bar.style.width = '100%';
      if (hint) hint.textContent = failures.length ? `${failures.length} 张没有上传成功：${failures.slice(0, 4).join('；')}${failures.length > 4 ? '…' : ''}` : '';
      snack(`相册已新增 ${added} 张照片`);
    } catch (err) {
      // 照片已经进入媒体库，即使加入相册失败也不需要删除。
      setAlbumUploadUI(false, '照片已上传到媒体库，但加入相册失败');
      if (hint) hint.textContent = err.message;
      snack(err.message);
    }
  } else {
    setAlbumUploadUI(false, '没有照片上传成功');
    if (hint) hint.textContent = failures.slice(0, 5).join('；');
  }
  setTimeout(() => { const p = $('#albumProgress'); if (p) p.hidden = true; }, 2500);
  await loadAlbumGroups();
}

$('#albumFileInput')?.addEventListener('change', (e) => albumUploadFiles(e.target.files));
const albumDrop = $('#albumDrop');
if (albumDrop) {
  ['dragenter', 'dragover'].forEach((evt) => albumDrop.addEventListener(evt, (e) => {
    e.preventDefault();
    albumDrop.classList.add('dragover');
  }));
  ['dragleave', 'drop'].forEach((evt) => albumDrop.addEventListener(evt, (e) => {
    e.preventDefault();
    albumDrop.classList.remove('dragover');
  }));
  albumDrop.addEventListener('drop', (e) => {
    if (e.dataTransfer && e.dataTransfer.files) albumUploadFiles(e.dataTransfer.files);
  });
}

/* ---------- 访问与 IP ---------- */
const visitsState = { page: 1, malicious: 0, pages: 1, req: 0, ipMasked: true };
let geoLoaded = false;
const ipTabs = $$('.tab[data-ip-tab]');
function activateIpTab(tab, focus = false) {
  ipTabs.forEach((item) => {
    const active = item === tab;
    item.classList.toggle('active', active);
    item.setAttribute('aria-selected', active ? 'true' : 'false');
    item.tabIndex = active ? 0 : -1;
  });
  $('#ipTabVisits').hidden = tab.dataset.ipTab !== 'visits';
  $('#ipTabBlocks').hidden = tab.dataset.ipTab !== 'blocks';
  $('#ipTabGeo').hidden = tab.dataset.ipTab !== 'geo';
  if (tab.dataset.ipTab === 'geo') loadGeo(!geoLoaded);
  if (focus) tab.focus();
}
ipTabs.forEach((tab, index) => {
  tab.addEventListener('click', () => activateIpTab(tab));
  tab.addEventListener('keydown', (event) => {
    let next = null;
    if (event.key === 'ArrowRight' || event.key === 'ArrowDown') next = ipTabs[(index + 1) % ipTabs.length];
    else if (event.key === 'ArrowLeft' || event.key === 'ArrowUp') next = ipTabs[(index - 1 + ipTabs.length) % ipTabs.length];
    else if (event.key === 'Home') next = ipTabs[0];
    else if (event.key === 'End') next = ipTabs[ipTabs.length - 1];
    if (next) { event.preventDefault(); activateIpTab(next, true); }
  });
});
$('#visitsAllChip').addEventListener('click', () => {
  visitsState.malicious = 0;
  $('#visitsAllChip').classList.add('active'); $('#visitsAllChip').setAttribute('aria-pressed', 'true');
  $('#visitsMalChip').classList.remove('active'); $('#visitsMalChip').setAttribute('aria-pressed', 'false');
  loadVisits(1);
});
$('#visitsMalChip').addEventListener('click', () => {
  visitsState.malicious = 1;
  $('#visitsMalChip').classList.add('active'); $('#visitsMalChip').setAttribute('aria-pressed', 'true');
  $('#visitsAllChip').classList.remove('active'); $('#visitsAllChip').setAttribute('aria-pressed', 'false');
  loadVisits(1);
});

const visitDetailsCache = new Map();
const visitFingerprintLabels = {
  'user-agent': '浏览器 UA', 'accept-language': '语言', 'accept': 'Accept',
  'sec-ch-ua': '浏览器品牌', 'sec-ch-ua-mobile': '移动设备',
  'sec-ch-ua-platform': '平台', 'sec-ch-ua-platform-version': '平台版本',
  'sec-ch-ua-model': '设备型号', 'sec-ch-ua-arch': '处理器架构',
  'sec-ch-ua-bitness': '系统位数', 'sec-ch-ua-full-version': '浏览器版本',
  'sec-ch-ua-full-version-list': '浏览器版本列表', 'sec-ch-ua-wow64': 'WOW64',
  'sec-ch-prefers-color-scheme': '配色偏好',
  'sec-ch-prefers-reduced-motion': '减少动态效果偏好',
  'sec-ch-prefers-reduced-transparency': '减少透明效果偏好',
  'sec-ch-viewport-width': '视口宽度', 'sec-ch-dpr': '设备像素比',
  'viewport-width': '视口宽度', 'dnt': 'Do Not Track', 'sec-gpc': '隐私信号'
};
function renderVisitDetails(id) {
  const state = visitDetailsCache.get(String(id));
  if (!state) return;
  const profiles = state.fingerprints.length ? state.fingerprints.map(item => {
    const entries = Object.entries(item.fingerprint || {});
    const fp = item.fingerprint || {};
    const mobileHint = fp['sec-ch-ua-mobile'];
    const ua = String(item.ua || '');
    const isTablet = /iPad|Tablet|Android(?!.*Mobile)/i.test(ua);
    const deviceType = isTablet ? '平板（UA 推测）'
      : mobileHint === '?1' || /iPhone|iPod|Android.*Mobile|Windows Phone/i.test(ua) ? '手机/移动设备'
        : mobileHint === '?0' ? '非移动设备（浏览器提示）'
          : /Windows NT|Macintosh|X11; Linux/i.test(ua) ? '桌面设备（UA 推测）' : '设备类别未知';
    const platform = String(fp['sec-ch-ua-platform'] || '').replace(/^\"|\"$/g, '');
    const model = String(fp['sec-ch-ua-model'] || '').replace(/^\"|\"$/g, '');
    const viewport = fp['sec-ch-viewport-width'] || fp['viewport-width'];
    const dpr = fp['sec-ch-dpr'];
    const displayHint = [viewport && `视口 ${viewport} CSS px`, dpr && `DPR ${dpr}`].filter(Boolean).join(' · ');
    const deviceSummary = [deviceType, platform, model, displayHint].filter(Boolean).join(' · ');
    const fields = entries.length
      ? entries.map(([key, value]) => `<div><b>${esc(visitFingerprintLabels[key] || key)}</b><span>${esc(value)}</span></div>`).join('')
      : '<p class="visit-detail-empty">浏览器没有发送额外客户端提示</p>';
    return `<article class="visit-fingerprint-card"><div class="visit-detail-meta"><b>${esc(fmtLocalTime(item.last_seen, { seconds: true }))}</b><span>${fmtNum(item.records)} 条请求 / 停留记录</span></div><div class="visit-device-summary">${esc(deviceSummary)}</div><p class="visit-detail-ua">${esc(item.ua || '未提供 User-Agent')}</p><div class="visit-fingerprint-grid">${fields}</div></article>`;
  }).join('') : '<p class="visit-detail-empty">此 IP 的留存记录中暂无设备指纹</p>';
  const activities = state.activities.length ? state.activities.map(item => `
    <div class="visit-activity-item"><time>${esc(fmtLocalTime(item.ts, { seconds: true }))}</time><code>${esc(item.path || '/')}</code><b>${fmtNum(item.duration_seconds)} 秒</b></div>`).join('')
    : '<p class="visit-detail-empty">暂时没有页面停留片段。需使用新版网站前台，且页面在前台停留至少 1 秒。</p>';
  const fpMore = state.fingerprints.length < state.fingerprintsTotal
    ? `<button class="btn btn-outlined btn-sm" data-details-more="fingerprints" data-visit-id="${esc(id)}">加载更多指纹记录（${state.fingerprints.length}/${fmtNum(state.fingerprintsTotal)}）</button>` : '';
  const activityMore = state.activities.length < state.activitiesTotal
    ? `<button class="btn btn-outlined btn-sm" data-details-more="activities" data-visit-id="${esc(id)}">加载更早停留记录（${state.activities.length}/${fmtNum(state.activitiesTotal)}）</button>` : '';
  const detailRow = document.getElementById(`visitDetails-${String(id)}`);
  const panel = detailRow && detailRow.querySelector('.visit-details-panel');
  if (panel) panel.innerHTML = `
    <div class="visit-details-heading"><b>${esc(state.ipDisplay || '')} · IP 详情</b><span>仅显示日志保留期内的数据</span></div>
    <section class="visit-detail-section"><h4>浏览器与设备提示 <small>${fmtNum(state.fingerprintsTotal)} 种组合 · 仅显示浏览器实际提供的字段</small></h4><div class="visit-profile-list">${profiles}</div>${fpMore}</section>
    <section class="visit-detail-section"><h4>页面停留记录 <small>${fmtNum(state.activitiesTotal)} 段 · 前台时长客户端估算，约 30 秒分段</small></h4><div class="visit-activity-list">${activities}</div>${activityMore}</section>`;
}
async function loadVisitDetails(id, moreKind = '') {
  const key = String(id);
  let state = visitDetailsCache.get(key);
  if (!state || !moreKind) {
    state = { fingerprints: [], activities: [], fingerprintsTotal: 0, activitiesTotal: 0, fpBusy: false, activityBusy: false };
    visitDetailsCache.set(key, state);
  }
  if (moreKind === 'fingerprints' && state.fpBusy) return;
  if (moreKind === 'activities' && state.activityBusy) return;
  if (moreKind === 'fingerprints') state.fpBusy = true;
  if (moreKind === 'activities') state.activityBusy = true;
  const detailRow = document.getElementById(`visitDetails-${key}`);
  const panel = detailRow && detailRow.querySelector('.visit-details-panel');
  if (!moreKind && panel) panel.innerHTML = '<span style="color:var(--md-on-surface-variant)">正在读取该 IP 的设备与停留记录…</span>';
  try {
    const fpOffset = moreKind === 'fingerprints' ? state.fingerprints.length : 0;
    const activityOffset = moreKind === 'activities' ? state.activities.length : 0;
    const d = await api(`/api/admin/visits/${encodeURIComponent(key)}/details?fingerprint_offset=${fpOffset}&activity_offset=${activityOffset}`);
    if (visitDetailsCache.get(key) !== state) return;
    state.ipDisplay = d.ip_display;
    state.fingerprintsTotal = d.fingerprints_total;
    state.activitiesTotal = d.activities_total;
    if (moreKind === 'fingerprints') state.fingerprints.push(...d.fingerprints);
    else if (moreKind === 'activities') state.activities.push(...d.activities);
    else { state.fingerprints = d.fingerprints; state.activities = d.activities; }
    renderVisitDetails(key);
  } catch (e) {
    if (panel) panel.innerHTML = `<span class="error-text">读取详情失败：${esc(e.message)}</span>`;
    if (!moreKind && visitDetailsCache.get(key) === state) visitDetailsCache.delete(key);
  } finally {
    if (moreKind === 'fingerprints') state.fpBusy = false;
    if (moreKind === 'activities') state.activityBusy = false;
  }
}

async function loadVisits(page) {
  visitsState.page = page || 1;
  visitDetailsCache.clear();
  const seq = ++visitsState.req;
  try {
    const d = await api(`/api/admin/visits?malicious=${visitsState.malicious}&page=${visitsState.page}&per_page=50`);
    if (seq !== visitsState.req) return;
    visitsState.pages = d.pages;
    const maskOn = d.ip_masked !== false;
    visitsState.ipMasked = maskOn;
    const tbody = $('#visitsTbody');
    if ($('#visitsMaskChip')) $('#visitsMaskChip').hidden = !maskOn;
    if ($('#visitsFullChip')) $('#visitsFullChip').hidden = maskOn;
    if ($('#visitsIpHeader')) $('#visitsIpHeader').textContent = maskOn ? 'IP（脱敏）' : 'IP（完整）';
    if (!d.items.length) {
      tbody.innerHTML = `<tr><td colspan="6" style="text-align:center;padding:32px;color:var(--md-on-surface-variant)">${visitsState.malicious ? '保留期内没有恶意请求记录' : '暂无访问记录'}</td></tr>`;
    } else {
      tbody.innerHTML = d.items.map(v => {
        const ipHint = [geoName(v.cc), v.is_hosting ? '机房/云 IP' : '', v.is_proxy ? '代理特征' : '', v.org || '']
          .filter(Boolean).join(' · ');
        const kind = v.is_hosting ? '<span class="chip outline" style="height:22px;font-size:10px;margin-left:4px">机房</span>'
          : v.is_proxy ? '<span class="chip outline" style="height:22px;font-size:10px;margin-left:4px">代理</span>' : '';
        return `
        <tr class="visit-row">
          <td class="mono" data-label="时间" title="${esc(utcHint(v.ts))}">${esc(fmtLocalTime(v.ts, { seconds: true }))}</td>
          <td class="mono visit-ip-cell" data-label="IP">${esc(v.ip_display || v.ip_mask)}${kind} <span class="ip-geo" title="${esc(ipHint)}">${geoFlag(v.cc)} ${esc((v.cc || '').toUpperCase())}</span><button class="btn btn-outlined btn-sm visit-detail-toggle" data-visit-details="${v.id}" aria-expanded="false" aria-controls="visitDetails-${v.id}">设备 / 停留详情</button></td>
          <td data-label="访客标记"><span class="chip outline" style="height:26px;font-size:11px">~${esc(v.ip_tag)}</span></td>
          <td class="mono reason-cell" data-label="请求路径" title="${esc(v.path)}${v.reasons ? ' · ' + esc(v.reasons) : ''}">${esc(v.path)}</td>
          <td data-label="风险">${v.malicious ? `<span class="chip error">恶意 ${v.score}</span>` : `<span class="chip">正常 ${v.score}</span>`}</td>
          <td data-label="操作"><button class="btn btn-outlined btn-sm" data-ban="${v.id}">${icon('ban', 'sm')}封禁</button></td>
        </tr>
        <tr class="visit-details-row" id="visitDetails-${v.id}" hidden><td colspan="6"><div class="visit-details-panel" data-detail-panel="${v.id}"><span style="color:var(--md-on-surface-variant)">展开查看此 IP 留存期内的设备指纹和页面停留记录</span></div></td></tr>`;
      }).join('');
    }
    visitsRetentionHours = Number(d.retention_hours) || visitsRetentionHours;
    applyRetentionLabels(visitsRetentionHours);
    $('#visitsPageInfo').textContent = `第 ${d.page} / ${Math.max(1, d.pages)} 页 · 共 ${fmtNum(d.total)} 条（保留 ${fmtRetention(visitsRetentionHours)}）`;
    $('#visitsPrev').disabled = d.page <= 1;
    $('#visitsNext').disabled = d.page >= d.pages;
  } catch (e) {
    if (seq === visitsState.req) snack(e.message);
  }
}
$('#visitsPrev').addEventListener('click', () => { if (visitsState.page > 1) loadVisits(visitsState.page - 1); });
$('#visitsNext').addEventListener('click', () => { if (visitsState.page < visitsState.pages) loadVisits(visitsState.page + 1); });
$('#visitsTbody').addEventListener('click', async (e) => {
  const more = e.target.closest('[data-details-more]');
  if (more) {
    await loadVisitDetails(more.dataset.visitId, more.dataset.detailsMore);
    return;
  }
  const detailBtn = e.target.closest('[data-visit-details]');
  if (detailBtn) {
    const id = detailBtn.dataset.visitDetails;
    const row = document.getElementById(`visitDetails-${id}`);
    if (!row) return;
    row.hidden = !row.hidden;
    detailBtn.setAttribute('aria-expanded', String(!row.hidden));
    if (!row.hidden) {
      if (visitDetailsCache.has(String(id))) renderVisitDetails(id);
      else await loadVisitDetails(id);
    }
    return;
  }
  const btn = e.target.closest('[data-ban]');
  if (!btn) return;
  const id = Number(btn.dataset.ban);
  const choice = await banDialog();
  if (!choice) return;
  try {
    const r = await api(`/api/admin/visits/${id}/ban`, { method: 'POST', body: { scope: choice.scope, reason: choice.reason } });
    snack(`已封禁 ${r.cidr}`);
    if (r.self) snack('注意：你封禁的是自己当前的 IP，博客对你将返回 403（管理后台仍可通过管理域名访问并解封）');
    loadBlocks();
  } catch (err) { snack(err.message); }
});
function banDialog() {
  return new Promise((resolve) => {
    const ipHint = visitsState.ipMasked
      ? '访客 IP 默认脱敏；封禁由服务器直接按日志内的原始地址执行。'
      : '完整 IP 已显示在访客日志中；封禁由服务器按该地址执行。';
    const box = openDialog(`
      <h2>封禁该访客</h2>
      <p style="font-size:13px;color:var(--md-on-surface-variant);line-height:1.8">${ipHint}</p>
      <div style="display:flex;flex-direction:column;gap:12px;margin-top:12px">
        <label class="check"><input type="radio" name="banScope" value="ip" checked> 仅封禁该 IP（/32 · /128）</label>
        <label class="check"><input type="radio" name="banScope" value="subnet"> 封禁所在网段（IPv4 /24 · IPv6 /48，用于清理僵尸网段）</label>
      </div>
      <div class="field" style="margin-top:14px">
        <label for="banReasonInput">理由（可选）</label>
        <div class="field-box"><input id="banReasonInput" type="text" placeholder="例如：恶意扫描后台路径" maxlength="200"></div>
      </div>
      <div class="dialog-actions">
        <button class="btn btn-text" data-cancel>取消</button>
        <button class="btn btn-danger" data-confirm>${icon('ban', 'sm')}确认封禁</button>
      </div>`);
    dialogResolver = resolve;
    box.querySelector('[data-cancel]').addEventListener('click', () => closeDialog(null));
    box.querySelector('[data-confirm]').addEventListener('click', () => {
      const scope = box.querySelector('input[name=banScope]:checked').value;
      const reason = box.querySelector('#banReasonInput').value.trim();
      closeDialog({ scope, reason });
    });
  });
}

/* —— 封禁列表 —— */
async function loadBlocks() {
  try {
    const d = await api('/api/admin/blocks');
    $('#blocksCount').textContent = `${d.total} 条`;
    const tbody = $('#blocksTbody');
    if (!d.items.length) {
      tbody.innerHTML = '<tr class="empty-row"><td colspan="4" style="text-align:center;padding:28px;color:var(--md-on-surface-variant)">暂无封禁记录</td></tr>';
      return;
    }
    tbody.innerHTML = d.items.map(b => `
      <tr><td class="mono" data-label="IP / CIDR">${esc(b.cidr)}</td><td class="reason-cell" data-label="理由" title="${esc(b.reason)}">${esc(b.reason || '–')}</td><td class="mono" data-label="封禁时间" title="${esc(utcHint(b.created_at))}">${esc(fmtLocalTime(b.created_at, { year: true }))}</td>
      <td data-label="操作"><button class="btn btn-text btn-sm" data-unban="${b.id}">解封</button></td></tr>`).join('');
  } catch (e) { snack(e.message); }
}
$('#blockAddBtn').addEventListener('click', async () => {
  const entry = $('#blockEntry').value.trim();
  const reason = $('#blockReason').value.trim();
  if (!entry) { snack('请输入 IP 或 CIDR'); return; }
  try {
    const r = await api('/api/admin/blocks', { method: 'POST', body: { entry, reason } });
    snack(`已封禁 ${r.cidr}`);
    if (r.self) snack('注意：该网段包含你当前的 IP，博客对你将返回 403（管理后台不受影响）');
    $('#blockEntry').value = '';
    $('#blockReason').value = '';
    loadBlocks();
  } catch (e) { snack(e.message); }
});
$('#blockBulkBtn').addEventListener('click', async () => {
  const text = $('#blockBulkText').value.trim();
  if (!text) { snack('请先粘贴要封禁的列表'); return; }
  try {
    const r = await api('/api/admin/blocks/bulk', { method: 'POST', body: { text, reason: '批量封禁' } });
    snack(`新增封禁 ${r.added} 条${r.invalid.length ? `，${r.invalid.length} 行无法识别（已忽略）` : ''}`);
    if (r.self) snack('注意：包含你当前的 IP 段，博客对你将返回 403（管理后台不受影响）');
    $('#blockBulkText').value = '';
    loadBlocks();
  } catch (e) { snack(e.message); }
});
$('#blocksExportBtn').addEventListener('click', () => { window.location.href = '/api/admin/blocks/export'; });
$('#blocksTbody').addEventListener('click', async (e) => {
  const btn = e.target.closest('[data-unban]');
  if (!btn) return;
  try { await api(`/api/admin/blocks/${btn.dataset.unban}`, { method: 'DELETE' }); snack('已解封'); loadBlocks(); }
  catch (err) { snack(err.message); }
});

/* ---------- 账号管理 ---------- */
const selectedAccounts = new Set();
async function loadAccounts() {
  selectedAccounts.clear();
  updateBulkBar();
  try {
    const d = await api('/api/admin/accounts');
    $('#accountsCount').textContent = String(d.items.length);
    $('#accountsTbody').innerHTML = d.items.map(u => `
      <tr>
        <td class="select-cell"><input type="checkbox" class="js-row-check" value="${u.id}" aria-label="选择 ${esc(u.username)}"></td>
        <td data-label="用户名"><b>${esc(u.username)}</b></td>
        <td data-label="角色"><select class="role-select ${u.role === 'admin' ? 'admin' : ''}" data-acc="role" data-id="${u.id}" aria-label="${esc(u.username)} 的角色">
          <option value="admin"${u.role === 'admin' ? ' selected' : ''}>管理员（全部权限）</option>
          <option value="manager"${u.role === 'manager' ? ' selected' : ''}>副管理员（不管账号）</option>
          <option value="editor"${u.role === 'editor' ? ' selected' : ''}>编辑（只管内容）</option>
          <option value="viewer"${u.role === 'viewer' ? ' selected' : ''}>只读</option>
        </select></td>
        <td data-label="状态"><span class="status-dot ${u.disabled ? 'off' : ''}">${u.disabled ? '已禁用' : '正常'}</span></td>
        <td class="mono" data-label="创建时间">${esc(String(u.created_at).replace('T', ' ').slice(0, 16))}</td>
        <td data-label="操作">
          <button class="icon-btn small" data-acc="toggle-disable" data-id="${u.id}" data-disabled="${u.disabled ? 1 : 0}" title="${u.disabled ? '启用' : '禁用'}">${icon(u.disabled ? 'checkCircle' : 'ban', 'sm')}</button>
          <button class="icon-btn small" data-acc="reset" data-id="${u.id}" title="重置密码（自动生成）">${icon('key', 'sm')}</button>
          <button class="icon-btn small danger" data-acc="delete" data-id="${u.id}" title="删除">${icon('trash', 'sm')}</button>
        </td>
      </tr>`).join('');
    $('#accountsSelectAll').checked = false;
    const allMobile = $('#accountsSelectAllMobile');
    if (allMobile) allMobile.checked = false;
  } catch (e) { snack(e.message); }
}
function updateBulkBar() {
  $('#bulkCount').textContent = `已选 ${selectedAccounts.size} 项`;
  $('#bulkBar').classList.toggle('show', selectedAccounts.size > 0);
}
$('#accountsTbody').addEventListener('change', async (e) => {
  const sel = e.target.closest('.role-select');
  if (sel) {
    try {
      await api(`/api/admin/accounts/${sel.dataset.id}`, { method: 'PUT', body: { role: sel.value } });
      snack('角色已更新');
      loadAccounts();
    } catch (err) { snack(err.message); loadAccounts(); }
    return;
  }
  const box = e.target.closest('.js-row-check');
  if (!box) return;
  const id = Number(box.value);
  if (box.checked) selectedAccounts.add(id); else selectedAccounts.delete(id);
  const boxes = $$('.js-row-check');
  const allOn = boxes.length > 0 && boxes.every(b => b.checked);
  $('#accountsSelectAll').checked = allOn;
  const mobileAll = $('#accountsSelectAllMobile');
  if (mobileAll) mobileAll.checked = allOn;
  updateBulkBar();
});
function setAllAccountChecks(checked) {
  $$('.js-row-check').forEach(box => {
    box.checked = checked;
    const id = Number(box.value);
    if (checked) selectedAccounts.add(id); else selectedAccounts.delete(id);
  });
  $('#accountsSelectAll').checked = checked;
  const mobileAll = $('#accountsSelectAllMobile');
  if (mobileAll) mobileAll.checked = checked;
  updateBulkBar();
}
$('#accountsSelectAll').addEventListener('change', (e) => setAllAccountChecks(e.target.checked));
const accountsSelectAllMobile = $('#accountsSelectAllMobile');
if (accountsSelectAllMobile) accountsSelectAllMobile.addEventListener('change', (e) => setAllAccountChecks(e.target.checked));
$('#bulkClearBtn').addEventListener('click', () => {
  selectedAccounts.clear();
  $$('.js-row-check').forEach(b => { b.checked = false; });
  $('#accountsSelectAll').checked = false;
  const mobileAll = $('#accountsSelectAllMobile');
  if (mobileAll) mobileAll.checked = false;
  updateBulkBar();
});
$('#bulkApplyBtn').addEventListener('click', async () => {
  const action = $('#bulkActionSelect').value;
  if (!selectedAccounts.size) return;
  if (action === 'delete') {
    const ok = await confirmDialog({ title: '批量删除账号', bodyHTML: `即将删除选中的 ${selectedAccounts.size} 个账号，确定？`, confirmLabel: '删除', danger: true });
    if (!ok) return;
  }
  try {
    const r = await api('/api/admin/accounts/bulk-action', { method: 'POST', body: { ids: [...selectedAccounts], action } });
    const failed = (r.results || []).filter(x => !x.ok);
    const resetEntries = (r.results || []).filter(x => x.password).map(x => ({ username: x.username, password: x.password }));
    if (resetEntries.length) showPasswordsDialog('已重置密码', resetEntries);
    snack(failed.length ? `完成，其中 ${failed.length} 项失败：${failed.map(f => f.username).join('、')}` : '操作完成');
    loadAccounts();
  } catch (e) { snack(e.message); }
});
$('#accountsTbody').addEventListener('click', async (e) => {
  const btn = e.target.closest('[data-acc]');
  if (!btn) return;
  const id = Number(btn.dataset.id);
  const action = btn.dataset.acc;
  if (action === 'toggle-disable') {
    const disable = btn.dataset.disabled !== '1';
    try { await api(`/api/admin/accounts/${id}`, { method: 'PUT', body: { disabled: disable } }); snack(disable ? '已禁用' : '已启用'); loadAccounts(); }
    catch (err) { snack(err.message); }
  } else if (action === 'reset') {
    try {
      const r = await api('/api/admin/accounts/bulk-action', { method: 'POST', body: { ids: [id], action: 'reset_password' } });
      const entry = (r.results || []).find(x => x.password);
      if (entry) showPasswordsDialog('密码已重置', [entry]);
      loadAccounts();
    } catch (err) { snack(err.message); }
  } else if (action === 'delete') {
    const ok = await confirmDialog({ title: '删除账号', bodyHTML: '删除后该账号将无法登录，确定？', confirmLabel: '删除', danger: true });
    if (!ok) return;
    try { await api(`/api/admin/accounts/${id}`, { method: 'DELETE' }); snack('已删除'); loadAccounts(); }
    catch (err) { snack(err.message); }
  }
});

/* 单个新建 */
$('#createAccountBtn').addEventListener('click', () => {
  const box = openDialog(`
    <h2>新建账号</h2>
    <div class="field" style="margin-bottom:12px"><label for="naUser">用户名</label>
      <div class="field-box"><input id="naUser" type="text" placeholder="2-32 位字母/数字/-_." maxlength="32" autocomplete="off"></div></div>
    <div class="field" style="margin-bottom:12px"><label for="naPass">密码（留空则自动生成）</label>
      <div class="field-box"><input id="naPass" type="password" placeholder="至少 8 位" autocomplete="new-password"><button type="button" class="btn btn-text" id="naPassToggle" aria-label="显示密码">显示</button></div></div>
    <div class="field"><label for="naRole">角色</label>
      <div class="field-box"><select id="naRole" style="flex:1;padding:12px 0;background:transparent;border:none;outline:none">
        <option value="editor">编辑（只管文章与媒体）</option>
        <option value="manager">副管理员（除账号外全部）</option>
        <option value="viewer">只读（只能看）</option>
        <option value="admin">管理员（全部权限）</option>
      </select></div>
      <span class="field-hint">想少给权限就选「编辑 / 只读」；「副管理员」能改设置但动不了账号。</span></div>
    <div class="dialog-actions">
      <button class="btn btn-text" data-cancel>取消</button>
      <button class="btn btn-filled" data-ok>创建</button>
    </div>`);
  box.querySelector('[data-cancel]').addEventListener('click', () => closeDialog(null));
  box.querySelector('#naPassToggle').addEventListener('click', (e) => {
    const input = box.querySelector('#naPass');
    input.type = input.type === 'password' ? 'text' : 'password';
    e.currentTarget.textContent = input.type === 'password' ? '显示' : '隐藏';
    e.currentTarget.setAttribute('aria-label', input.type === 'password' ? '显示密码' : '隐藏密码');
  });
  box.querySelector('[data-ok]').addEventListener('click', async () => {
    const username = box.querySelector('#naUser').value.trim();
    const password = box.querySelector('#naPass').value;
    const role = box.querySelector('#naRole').value;
    try {
      const r = await api('/api/admin/accounts', { method: 'POST', body: { username, password: password || null, role } });
      closeDialog(true);
      if (r.password) showPasswordsDialog('账号已创建', [{ username, password: r.password }]);
      else snack('账号已创建');
      loadAccounts();
    } catch (e) { snack(e.message); }
  });
});

/* 批量建号 */
$('#bulkCreateBtn').addEventListener('click', () => {
  const box = openDialog(`
    <h2>批量建号</h2>
    <p style="font-size:13px;color:var(--md-on-surface-variant);line-height:1.8">每行一个账号；格式：<code>用户名</code> 或 <code>用户名:密码</code>。密码留空时自动生成随机密码并在完成后统一展示。以 <code>#</code> 开头的整行作为注释；密码中的 <code>#</code> 会保留。大批量创建可能需要数分钟，请勿重复提交。</p>
    <textarea id="bulkUsersText" rows="9" spellcheck="false" style="width:100%;margin-top:12px;border:1px solid var(--md-outline-variant);border-radius:12px;padding:12px 14px;background:var(--md-surface-container-low);outline:none;font-family:var(--mono);font-size:12px" placeholder="editor01&#10;editor02&#10;ops03:自定义密码123&#10;# 注释行忽略"></textarea>
    <div class="field" style="margin-top:12px"><label for="bulkRole">角色</label>
      <div class="field-box"><select id="bulkRole" style="flex:1;padding:12px 0;background:transparent;border:none;outline:none">
        <option value="editor">编辑（只管文章与媒体）</option>
        <option value="manager">副管理员（除账号外全部）</option>
        <option value="viewer">只读（只能看）</option>
        <option value="admin">管理员（全部权限）</option>
      </select></div></div>
    <div id="bulkCreateStatus" class="field-hint" aria-live="polite"></div>
    <div class="dialog-actions">
      <button class="btn btn-text" data-cancel>取消</button>
      <button class="btn btn-filled" data-ok>批量创建</button>
    </div>`);
  const bulkCancel = box.querySelector('[data-cancel]');
  const bulkSubmit = box.querySelector('[data-ok]');
  let bulkOutcomeUncertain = false;
  let retryConfirmationShown = false;
  bulkCancel.addEventListener('click', () => closeDialog(null));
  bulkSubmit.addEventListener('click', async () => {
    if (bulkOutcomeUncertain) {
      if (retryConfirmationShown) return;
      retryConfirmationShown = true;
      const status = box.querySelector('#bulkCreateStatus');
      status.textContent = '请先检查账号列表。重复账号会被跳过，但自动生成的密码可能无法找回；确认后再重新提交。';
      const confirmRetry = document.createElement('button');
      confirmRetry.type = 'button';
      confirmRetry.className = 'btn btn-text btn-sm';
      confirmRetry.textContent = '我已检查，确认重试';
      status.append(' ', confirmRetry);
      confirmRetry.addEventListener('click', () => {
        bulkOutcomeUncertain = false;
        retryConfirmationShown = false;
        bulkSubmit.click();
      }, { once: true });
      return;
    }
    const text = box.querySelector('#bulkUsersText').value;
    const role = box.querySelector('#bulkRole').value;
    const count = text.split(/\r?\n/).filter(line => line.trim() && !line.trimStart().startsWith('#')).length;
    const timeout = Math.min(7200000, Math.max(120000, 60000 + count * 1000));
    bulkCreatePending = true;
    bulkSubmit.disabled = true;
    bulkCancel.disabled = true;
    bulkSubmit.textContent = '正在创建…';
    box.querySelector('#bulkCreateStatus').textContent = `正在处理约 ${count} 行，预计可能需要数分钟。请保持此窗口打开；提交期间按钮已锁定，避免重复创建。`;
    try {
      const r = await api('/api/admin/accounts/bulk', { method: 'POST', body: { text, role }, timeout });
      bulkCreatePending = false;
      closeDialog(true);
      const details = [];
      if (r.skipped.length) details.push(`<p><b>跳过（已存在） ${r.skipped.length} 个：</b>${r.skipped.map(esc).join('、')}</p>`);
      const invalidDetails = r.invalid_details || (r.invalid || []).map(username => ({ username, reason: '数据无效' }));
      if (invalidDetails.length) details.push(`<p><b>无效 ${invalidDetails.length} 行：</b><br>${invalidDetails.map(x => `第 ${Number(x.line) || '?'} 行（${esc(x.username || '账号')}）：${esc(x.reason || '数据无效')}`).join('<br>')}</p>`);
      if (r.failed && r.failed.length) details.push(`<p><b>创建失败 ${r.failed.length} 个：</b><br>${r.failed.map(x => `${esc(x.username)}：${esc(x.reason)}`).join('<br>')}</p>`);
      const generated = (r.created || []).filter(x => x.password);
      showPasswordsDialog(`批量创建结果：成功 ${r.created.length} 个`, generated,
        `<p>成功 ${r.created.length} 个；跳过 ${r.skipped.length} 个；无效 ${r.invalid.length} 行；失败 ${(r.failed || []).length} 个。</p>${details.join('')}`);
      loadAccounts();
    } catch (e) {
      bulkCreatePending = false;
      bulkOutcomeUncertain = !e.status || e.status >= 500;
      retryConfirmationShown = false;
      bulkSubmit.disabled = false;
      bulkCancel.disabled = false;
      bulkSubmit.textContent = bulkOutcomeUncertain ? '检查后重试' : '重试批量创建';
      box.querySelector('#bulkCreateStatus').textContent = bulkOutcomeUncertain
        ? `${e.message}。上次结果不确定；请先检查账号列表。重试前会再次确认，避免重复建号或丢失自动生成密码。`
        : e.message;
    }
  });
});


/* ---------- 留言管理 ---------- */
const commentsState = {
  page: 1, pages: 1, perPage: 20, total: 0, q: '', status: 'all',
  items: [], selected: new Set(), req: 0, loading: false, settings: null,
};
let commentSearchTimer = 0;

function commentSettingsEnabledValue(s) {
  if (s.comments_enabled !== undefined) return s.comments_enabled !== false;
  return s.enabled !== false;
}
function commentSettingsTurnstileValue(s) {
  if (s.comments_turnstile !== undefined) return !!s.comments_turnstile;
  return !!s.turnstile_enabled;
}
function fillCommentSettings(s) {
  if (!s) return;
  if ($('#commentsEnabled')) $('#commentsEnabled').checked = commentSettingsEnabledValue(s);
  if ($('#commentsTurnstile')) $('#commentsTurnstile').checked = commentSettingsTurnstileValue(s);
  // 两套敏感词库：新键缺失（老备份恢复）时按默认「关」显示。
  if ($('#commentsSwOverseas')) $('#commentsSwOverseas').checked = !!s.comments_sw_overseas;
  if ($('#commentsSwCn')) $('#commentsSwCn').checked = !!s.comments_sw_cn;
  if ($('#commentsRateLimit')) $('#commentsRateLimit').value = s.comments_rate_limit !== undefined ? s.comments_rate_limit : (s.rate_limit ?? 5);
  if ($('#commentsRateWindow')) $('#commentsRateWindow').value = s.comments_rate_window_minutes !== undefined ? s.comments_rate_window_minutes : (s.rate_window_minutes ?? 10);
  const globalTurnstileOn = s.turnstile_global_enabled !== undefined
    ? !!s.turnstile_global_enabled
    : !!s.turnstile_enabled;
  const turnstileConfigured = s.turnstile_configured !== undefined
    ? !!s.turnstile_configured
    : !!(s.turnstile_site_key && s.turnstile_secret_set);
  const ready = s.turnstile_ready !== undefined
    ? !!s.turnstile_ready
    : !!(globalTurnstileOn && turnstileConfigured);
  const hint = $('#commentsTurnstileHint');
  if (hint) {
    hint.textContent = ready
      ? '已检测到全局 Turnstile；开启后每位访客留言前需完成一次验证'
      : globalTurnstileOn
        ? '全局 Turnstile 已开启但密钥不完整；请先完成配置，否则留言验证请求会失败。'
        : '全局 Turnstile 未开启；留言验证开关暂不起作用。需要验证时，请先启用并配置完整密钥。';
  }
}

function commentAdminItemHTML(c) {
  const selected = commentsState.selected.has(Number(c.id));
  const images = Array.isArray(c.images) ? c.images.filter((id) => Number(id) > 0) : [];
  const imageHTML = images.length
    ? `<div class="comment-admin-images">${images.map((id) => `<a href="/media/${encodeURIComponent(String(id))}" target="_blank" rel="noopener noreferrer" title="打开原图"><img src="/media/${encodeURIComponent(String(id))}?thumb=1" alt="" loading="lazy" decoding="async"></a>`).join('')}</div>`
    : '';
  const reply = c.reply
    ? `<div class="comment-admin-reply"><b>博主回复</b><p>${esc(c.reply)}</p></div>`
    : '';
  const email = c.email
    ? `<span class="comment-admin-email">${esc(c.email)}</span>`
    : '<span class="comment-admin-email">未留邮箱</span>';
  const shownIp = c.ip_display || c.ip_mask || '';
  const meta = [shownIp ? `IP ${esc(shownIp)}` : '', c.ua ? esc(String(c.ua).slice(0, 46)) : ''].filter(Boolean);
  return `<article class="comment-admin-item${c.visible ? '' : ' is-hidden'}${selected ? ' selected' : ''}" data-comment-id="${c.id}">
    <label class="comment-admin-check"><input type="checkbox" data-comment-check="${c.id}" ${selected ? 'checked' : ''} aria-label="选择这条留言"></label>
    <div class="comment-admin-main">
      <div class="comment-admin-head">
        <b>${esc(c.name)}</b>
        ${email}
        <span class="comment-admin-badge${c.visible ? '' : ' hidden-badge'}">${c.visible ? '显示中' : '已隐藏'}</span>
        <time datetime="${esc(c.created_at || '')}">${esc(fmtDateTime(c.created_at))}</time>
      </div>
      <p class="comment-admin-content">${esc(c.content)}</p>
      ${imageHTML}
      ${meta.length ? `<div class="comment-admin-meta">${meta.map((m) => `<span>${m}</span>`).join('')}</div>` : ''}
      ${reply}
      <div class="comment-admin-actions">
        <button class="btn btn-text btn-sm" type="button" data-comment-act="reply"><span data-icon="message" data-icon-class="sm"></span>${c.reply ? '编辑回复' : '回复'}</button>
        <button class="btn btn-text btn-sm" type="button" data-comment-act="toggle"><span data-icon="${c.visible ? 'eyeOff' : 'eye'}" data-icon-class="sm"></span>${c.visible ? '隐藏' : '显示'}</button>
        <button class="btn btn-text btn-sm comment-danger" type="button" data-comment-act="delete"><span data-icon="trash" data-icon-class="sm"></span>删除</button>
      </div>
      <div class="comment-admin-reply-editor" data-comment-reply-editor hidden>
        <textarea maxlength="1000" placeholder="写下回复，保存后访客能在留言下方看到">${esc(c.reply || '')}</textarea>
        <div class="comment-editor-actions">
          <button class="btn btn-filled btn-sm" type="button" data-comment-act="reply-save">保存回复</button>
          <button class="btn btn-text btn-sm" type="button" data-comment-act="reply-cancel">取消</button>
        </div>
      </div>
    </div>
  </article>`;
}

function syncCommentSelectionUI() {
  const list = $('#commentAdminList');
  const boxes = list ? $$('[data-comment-check]', list) : [];
  const checked = boxes.filter((box) => box.checked).length;
  const bulk = $('#commentBulkBar');
  if (bulk) bulk.hidden = commentsState.selected.size === 0;
  const count = $('#commentSelectedCount');
  if (count) count.textContent = fmtNum(commentsState.selected.size);
  const all = $('#commentSelectAll');
  if (all) {
    all.disabled = boxes.length === 0;
    all.checked = boxes.length > 0 && checked === boxes.length;
    all.indeterminate = checked > 0 && checked < boxes.length;
  }
}

function renderAdminComments() {
  const list = $('#commentAdminList');
  if (!list) return;
  if (!commentsState.items.length) {
    const msg = commentsState.q ? '没有找到匹配的留言。' : (commentsState.status === 'hidden' ? '没有被隐藏的留言。' : '还没有留言。');
    list.innerHTML = `<div class="comment-admin-empty">${msg}</div>`;
  } else {
    list.innerHTML = commentsState.items.map(commentAdminItemHTML).join('');
  }
  // 列表是动态插入的，图标要再水合一次，否则回复 / 隐藏 / 删除只剩文字。
  if (window.hydrateIcons) hydrateIcons(list);
  const pager = $('#commentPager');
  if (pager) pager.hidden = commentsState.pages <= 1;
  const info = $('#commentPageInfo');
  if (info) info.textContent = `第 ${commentsState.page} / ${Math.max(1, commentsState.pages)} 页 · 共 ${fmtNum(commentsState.total)} 条`;
  const prev = $('#commentPrev');
  const next = $('#commentNext');
  if (prev) prev.disabled = commentsState.page <= 1;
  if (next) next.disabled = commentsState.page >= commentsState.pages;
  syncCommentSelectionUI();
}

async function loadAdminComments(page) {
  const seq = ++commentsState.req;
  commentsState.loading = true;
  const list = $('#commentAdminList');
  if (list && !commentsState.items.length) list.innerHTML = '<div class="comment-admin-empty">正在读取留言…</div>';
  const params = new URLSearchParams({
    page: String(page || 1), per_page: String(commentsState.perPage),
    status: commentsState.status, q: commentsState.q,
  });
  try {
    const d = await api(`/api/admin/comments?${params.toString()}`);
    if (seq !== commentsState.req) return;
    commentsState.page = Number(d.page) || 1;
    commentsState.pages = Number(d.pages) || 0;
    commentsState.total = Number(d.total) || 0;
    commentsState.items = Array.isArray(d.items) ? d.items : [];
    commentsState.settings = d.settings || null;
    if (d.settings) fillCommentSettings(d.settings);
    // 本页被删空时自动退回上一页，避免停在空页。
    if (!commentsState.items.length && commentsState.page > 1 && commentsState.total > 0) {
      commentsState.loading = false;
      loadAdminComments(commentsState.page - 1);
      return;
    }
    renderAdminComments();
  } catch (e) {
    if (seq === commentsState.req && list) list.innerHTML = `<div class="comment-admin-empty">${esc(e.message || '留言加载失败')}</div>`;
  } finally {
    if (seq === commentsState.req) commentsState.loading = false;
  }
}

function findAdminComment(id) {
  return commentsState.items.find((c) => Number(c.id) === Number(id));
}

async function patchAdminComment(id, body, btn) {
  if (btn) btn.disabled = true;
  try {
    await api(`/api/admin/comments/${encodeURIComponent(String(id))}`, { method: 'PUT', body });
    return true;
  } catch (e) {
    snack(e.message || '操作失败');
    return false;
  } finally {
    if (btn) btn.disabled = false;
  }
}

async function handleCommentAdminAction(btn) {
  const itemEl = btn.closest('[data-comment-id]');
  if (!itemEl) return;
  const id = Number(itemEl.dataset.commentId);
  const c = findAdminComment(id);
  if (!c) return;
  const act = btn.dataset.commentAct;
  if (act === 'reply') {
    const editor = $('[data-comment-reply-editor]', itemEl);
    if (editor) {
      editor.hidden = !editor.hidden;
      if (!editor.hidden) {
        const ta = $('textarea', editor);
        if (ta) { ta.focus({ preventScroll: true }); ta.setSelectionRange(ta.value.length, ta.value.length); }
      }
    }
    return;
  }
  if (act === 'reply-cancel') {
    const editor = $('[data-comment-reply-editor]', itemEl);
    if (editor) editor.hidden = true;
    return;
  }
  if (act === 'reply-save') {
    const editor = $('[data-comment-reply-editor]', itemEl);
    const ta = editor ? $('textarea', editor) : null;
    const reply = (ta && ta.value || '').trim();
    if (reply.length > 1000) { snack('回复不能超过 1000 字'); return; }
    const ok = await patchAdminComment(id, { reply }, btn);
    if (ok) {
      c.reply = reply;
      c.replied_at = reply ? new Date().toISOString() : null;
      snack(reply ? '回复已保存' : '回复已清除');
      renderAdminComments();
    }
    return;
  }
  if (act === 'toggle') {
    const visible = !c.visible;
    const ok = await patchAdminComment(id, { visible }, btn);
    if (ok) {
      c.visible = visible;
      snack(visible ? '留言已显示' : '留言已隐藏');
      renderAdminComments();
    }
    return;
  }
  if (act === 'delete') {
    if (!window.confirm(`确定删除「${c.name}」的这条留言吗？留言图片也会一并删除，且无法恢复。`)) return;
    btn.disabled = true;
    try {
      await api(`/api/admin/comments/${encodeURIComponent(String(id))}`, { method: 'DELETE' });
      commentsState.selected.delete(id);
      snack('留言已删除');
      await loadAdminComments(commentsState.page);
    } catch (e) {
      snack(e.message || '删除失败');
      btn.disabled = false;
    }
  }
}

async function bulkCommentAction(action) {
  const ids = Array.from(commentsState.selected).filter((id) => Number(id) > 0);
  if (!ids.length) { snack('请先勾选留言'); return; }
  const labels = { show: '显示', hide: '隐藏', delete: '删除' };
  if (action === 'delete' && !window.confirm(`确定删除选中的 ${ids.length} 条留言吗？此操作无法恢复。`)) return;
  try {
    const r = await api('/api/admin/comments/bulk', { method: 'POST', body: { ids, action } });
    snack(`已${labels[action] || '处理'} ${fmtNum(r.affected || ids.length)} 条留言`);
    commentsState.selected.clear();
    await loadAdminComments(commentsState.page);
  } catch (e) { snack(e.message || '批量操作失败'); }
}

if ($('#commentSearch')) {
  $('#commentSearch').addEventListener('input', (e) => {
    clearTimeout(commentSearchTimer);
    const value = e.target.value.trim();
    commentSearchTimer = setTimeout(() => {
      commentsState.q = value;
      commentsState.page = 1;
      commentsState.selected.clear();
      loadAdminComments(1);
    }, 320);
  });
  $('#commentSearch').addEventListener('keydown', (e) => {
    if (e.key === 'Enter') {
      e.preventDefault();
      clearTimeout(commentSearchTimer);
      commentsState.q = e.target.value.trim();
      commentsState.page = 1;
      commentsState.selected.clear();
      loadAdminComments(1);
    }
  });
}
if ($('#commentSearchClear')) $('#commentSearchClear').addEventListener('click', () => {
  clearTimeout(commentSearchTimer);
  if ($('#commentSearch')) $('#commentSearch').value = '';
  commentsState.q = '';
  commentsState.page = 1;
  commentsState.selected.clear();
  loadAdminComments(1);
});
if ($('#commentRefreshBtn')) $('#commentRefreshBtn').addEventListener('click', () => loadAdminComments(commentsState.page));
$$('[data-comment-status]').forEach((chip) => chip.addEventListener('click', () => {
  commentsState.status = chip.dataset.commentStatus || 'all';
  commentsState.page = 1;
  commentsState.selected.clear();
  $$('[data-comment-status]').forEach((el) => {
    const active = el === chip;
    el.classList.toggle('active', active);
    el.setAttribute('aria-pressed', active ? 'true' : 'false');
  });
  loadAdminComments(1);
}));
if ($('#commentPrev')) $('#commentPrev').addEventListener('click', () => {
  if (commentsState.page > 1) { commentsState.selected.clear(); loadAdminComments(commentsState.page - 1); }
});
if ($('#commentNext')) $('#commentNext').addEventListener('click', () => {
  if (commentsState.page < commentsState.pages) { commentsState.selected.clear(); loadAdminComments(commentsState.page + 1); }
});
if ($('#commentSelectAll')) $('#commentSelectAll').addEventListener('change', (e) => {
  const checked = e.target.checked;
  $$('[data-comment-check]').forEach((box) => {
    const id = Number(box.dataset.commentCheck);
    box.checked = checked;
    if (checked) commentsState.selected.add(id); else commentsState.selected.delete(id);
    const item = box.closest('.comment-admin-item');
    if (item) item.classList.toggle('selected', checked);
  });
  syncCommentSelectionUI();
});
if ($('#commentAdminList')) $('#commentAdminList').addEventListener('click', (e) => {
  const check = e.target.closest ? e.target.closest('[data-comment-check]') : null;
  if (check) {
    const id = Number(check.dataset.commentCheck);
    if (check.checked) commentsState.selected.add(id); else commentsState.selected.delete(id);
    const item = check.closest('.comment-admin-item');
    if (item) item.classList.toggle('selected', check.checked);
    syncCommentSelectionUI();
    return;
  }
  const btn = e.target.closest ? e.target.closest('[data-comment-act]') : null;
  if (btn) handleCommentAdminAction(btn);
});
$$('[data-comment-bulk]').forEach((btn) => btn.addEventListener('click', () => bulkCommentAction(btn.dataset.commentBulk)));
if ($('#commentClearSelection')) $('#commentClearSelection').addEventListener('click', () => {
  commentsState.selected.clear();
  $$('[data-comment-check]').forEach((box) => { box.checked = false; const item = box.closest('.comment-admin-item'); if (item) item.classList.remove('selected'); });
  syncCommentSelectionUI();
});
if ($('#commentsSettingsSaveBtn')) $('#commentsSettingsSaveBtn').addEventListener('click', async () => {
  const btn = $('#commentsSettingsSaveBtn');
  const done = setButtonBusy(btn, '保存中…');
  const rateLimit = Math.max(0, Math.min(100, Number($('#commentsRateLimit').value) || 0));
  const rateWindow = Math.max(1, Math.min(1440, Number($('#commentsRateWindow').value) || 10));
  try {
    await api('/api/admin/settings', {
      method: 'PUT',
      body: {
        comments_enabled: !!$('#commentsEnabled').checked,
        comments_turnstile: !!$('#commentsTurnstile').checked,
        comments_sw_overseas: !!$('#commentsSwOverseas').checked,
        comments_sw_cn: !!$('#commentsSwCn').checked,
        comments_rate_limit: rateLimit,
        comments_rate_window_minutes: rateWindow,
      },
    });
    $('#commentsRateLimit').value = rateLimit;
    $('#commentsRateWindow').value = rateWindow;
    snack('留言设置已保存');
    loadAdminComments(commentsState.page);
  } catch (e) { snack(e.message || '保存失败'); }
  finally { done(); }
});

/* ---------- 设置 ---------- */
async function loadSettings(force = false) {
  if (settingsLoaded && !force) return;
  if (settingsLoading) {
    if (!force) return;
    while (settingsLoading) await new Promise(resolve => setTimeout(resolve, 25));
    return loadSettings(force);
  }
  settingsLoading = true;
  try {
    const s = await api('/api/admin/settings');
    $('#tgStatusText').textContent = s.telegram_configured ? `已绑定 ${s.telegram_bot_token_masked} · ${s.telegram_chat_id}` : '未绑定（媒体存储于服务器磁盘）';
    $('#tgDot').className = 'dot ' + (s.telegram_configured ? 'ok' : 'bad');
    $('#tgChatId').value = s.telegram_chat_id || '';
    $('#tgToken').value = '';
    $('#tgToken').placeholder = s.telegram_configured ? '已保存（输入新 Token 可更换）' : '123456:ABC-DEF…';
    $('#proxyCacheMb').value = s.proxy_cache_mb;
    $('#autoBackupSwitch').checked = !!s.auto_backup;
    if ($('#ipMaskSwitch')) $('#ipMaskSwitch').checked = s.ip_mask_enabled !== false;
    $('#autoBlockSwitch').checked = !!s.auto_block;
    const siteTitle = s.site_title || '我的博客';
    $('#siteTitle').value = siteTitle;
    applySiteBrand(siteTitle);
    if ($('#adsEnabled')) $('#adsEnabled').checked = !!s.ads_enabled;
    if ($('#adsSlotTop')) $('#adsSlotTop').value = s.ads_slot_top || '';
    if ($('#adsSlotPost')) $('#adsSlotPost').value = s.ads_slot_post || '';
    if ($('#adsScript')) $('#adsScript').value = s.ads_script || '';
    if ($('#adblockBlock')) $('#adblockBlock').checked = !!s.adblock_block;
    if ($('#adsHomeList')) {
      adsState.home = Array.isArray(s.ads_home) ? s.ads_home.map(normalizeAd) : [];
      adsState.post = Array.isArray(s.ads_post) ? s.ads_post.map(normalizeAd) : [];
      adsState.rotate = Number(s.ads_rotate_seconds) || 6;
      renderAdsEditor();
    }
    if ($('#antiscrapeEnabled')) $('#antiscrapeEnabled').checked = s.antiscrape_enabled !== false;
    if ($('#logRetentionHours')) $('#logRetentionHours').value = s.log_retention_hours || 48;
    if ($('#archiveEnabled')) $('#archiveEnabled').checked = !!s.archive_enabled;
    if ($('#archiveIntervalHours')) $('#archiveIntervalHours').value = s.archive_interval_hours || 24;
    if ($('#maintenanceEnabled')) $('#maintenanceEnabled').checked = !!s.maintenance_enabled;
    if ($('#maintenanceMessage')) $('#maintenanceMessage').value = s.maintenance_message || '';
    if ($('#announcementEnabled')) $('#announcementEnabled').checked = !!s.announcement_enabled;
    if ($('#announcementText')) $('#announcementText').value = s.announcement_text || '';
    updateAnnouncementCount();
    maintenanceState.enabled = !!s.maintenance_enabled;
    visitsRetentionHours = Number(s.log_retention_hours) || 48;
    applyRetentionLabels(visitsRetentionHours);
    applyArchiveStatus(s);
    if ($('#icpEnabled')) $('#icpEnabled').checked = !!s.icp_enabled;
    if ($('#icpNumber')) $('#icpNumber').value = s.icp_number || '';
    applyCors(s);
    applyProfileForm(s);
    applyAboutForm(s);
    $('#infoBlogHost').textContent = s.blog_host || '（当前由安装脚本写入的域名生效）';
    $('#infoAdminHost').textContent = s.admin_host || '（同上）';
    $('#infoVersion').textContent = 'v' + '1.0.0';
    fillTurnstileSettings(s);
    fillCommentSettings(s);
    renderBackupMeta(s);
    const pref = ['auto', 'telegram', 'local'].includes(s.media_storage) ? s.media_storage : 'auto';
    $$('input[name="mediaStoragePref"]').forEach(r => { r.checked = r.value === pref; });
    syncChoiceCards();
    settingsLoaded = true;
  } catch (e) { snack(e.message); }
  finally { settingsLoading = false; }
  loadStorageInfo();
}

function syncChoiceCards() {
  // Firefox < 121 / 旧 Safari 不支持 :has()，用 class 兜底选中卡片的高亮
  $$('.storage-pref-item').forEach((el) => el.classList.toggle('is-selected', !!el.querySelector('input:checked')));
  $$('.reset-option').forEach((el) => el.classList.toggle('is-selected', !!el.querySelector('input:checked')));
}
$$('input[name="mediaStoragePref"], input[name="resetScope"]').forEach((el) => {
  el.addEventListener('change', syncChoiceCards);
});
syncChoiceCards();

/* ---------- 媒体存储位置：用量 / 选择 / 迁移 ---------- */
async function loadStorageInfo() {
  try {
    const info = await api('/api/admin/storage/info');
    $('#usageTgChip').textContent = `TG：${fmtNum(info.tg_count)} 个 · ${fmtBytes(info.tg_bytes)}`;
    $('#usageLocalChip').textContent = `磁盘：${fmtNum(info.local_count)} 个 · ${fmtBytes(info.local_bytes)}`;
    $('#diskFreeChip').textContent = `磁盘剩余 ${fmtBytes(info.disk_free)}`;
    const hint = $('#storageHint');
    if (hint) hint.textContent = info.telegram_configured
      ? '已绑定 TG：可把媒体在 TG 与服务器磁盘之间一键互迁，成功后来源侧数据会被删除。'
      : '未绑定 TG：所有媒体会保存到服务器磁盘；如需 TG 存储，请先在上方绑定 Bot 与存储频道。';
  } catch (e) { /* editor / 非管理员：静默 */ }
}

$('#mediaManageStorageBtn')?.addEventListener('click', () => activatePage('storage'));
$('#storageSaveBtn').addEventListener('click', async () => {
  const pref = ($('input[name="mediaStoragePref"]:checked') || {}).value || 'auto';
  const done = setButtonBusy($('#storageSaveBtn'), '保存中…');
  try {
    await api('/api/admin/settings', { method: 'PUT', body: { media_storage: pref } });
    snack('存储位置选择已保存');
  } catch (e) { snack(e.message); }
  finally { done(); }
});

let migratePollTimer = null;
function openMigrateOverlay() {
  openAuxiliaryModal($('#migrateScrim'), '#migrateCancelBtn');
  $('#migrateTitle').textContent = '正在迁移媒体…';
  $('#migrateSub').textContent = '准备中…';
  $('#migrateBar').style.width = '0%';
  $('#migrateBar').parentElement?.setAttribute('aria-valuenow', '0');
  $('#migrateCount').textContent = '0 / 0';
  $('#migrateBytes').textContent = '0 MB / 0 MB';
  $('#migrateNote').hidden = false;
  $('#migrateErrors').hidden = true;
  $('#migrateErrors').innerHTML = '';
  $('#migrateCancelBtn').hidden = false;
  $('#migrateCancelBtn').disabled = false;
  $('#migrateDoneBtn').hidden = true;
}
function closeMigrateOverlay() {
  clearInterval(migratePollTimer);
  migratePollTimer = null;
  closeAuxiliaryModal($('#migrateScrim'));
}
function renderMigrateErrors(s) {
  const box = $('#migrateErrors');
  if (!s.error_count) { box.hidden = true; return; }
  box.innerHTML = `<b>${s.error_count} 个文件失败（来源侧数据已保留）：</b>` +
    (s.errors || []).map(e => `<div>· ${esc(e)}</div>`).join('');
  box.hidden = false;
}
function updateMigrateUI(s) {
  const pct = s.total_bytes > 0
    ? Math.min(100, Math.round((s.done_bytes / s.total_bytes) * 100))
    : (s.total_items ? Math.min(100, Math.round((s.done_items / s.total_items) * 100)) : 0);
  $('#migrateBar').style.width = pct + '%';
  $('#migrateBar').parentElement?.setAttribute('aria-valuenow', String(pct));
  $('#migrateCount').textContent = `${fmtNum(s.done_items)} / ${fmtNum(s.total_items)}`;
  $('#migrateBytes').textContent = `${fmtBytes(s.done_bytes)} / ${fmtBytes(s.total_bytes)}`;
  $('#migrateSub').textContent = s.state === 'running'
    ? (s.cancel_requested ? '正在取消…' : (s.current ? `正在处理：${s.current}` : '准备中…'))
    : (s.summary || '');
  renderMigrateErrors(s);
}
function onMigrateFinished(s) {
  clearInterval(migratePollTimer);
  migratePollTimer = null;
  $('#migrateTitle').textContent = s.state === 'done' ? '迁移完成' : (s.state === 'cancelled' ? '迁移已取消' : '迁移失败');
  $('#migrateNote').hidden = true;
  $('#migrateCancelBtn').hidden = true;
  $('#migrateDoneBtn').hidden = false;
  $('#migrateDoneBtn').focus({ preventScroll: true });
  updateMigrateUI(s);
  loadStorageInfo();
  if (currentPage === 'media') loadMedia(1);
  const parts = [s.summary || ''];
  if (s.tg_deleted || s.tg_delete_failed) parts.push(`TG 消息已删 ${s.tg_deleted} 条${s.tg_delete_failed ? `，${s.tg_delete_failed} 条删除失败` : ''}`);
  snack(parts.filter(Boolean).join('；') || '迁移结束');
}
async function pollMigrate() {
  try {
    const s = await api('/api/admin/storage/migrate/status');
    updateMigrateUI(s);
    if (s.state !== 'running') onMigrateFinished(s);
  } catch (e) {
    clearInterval(migratePollTimer);
    migratePollTimer = null;
    closeMigrateOverlay();
    snack(e.message);
  }
}
$('#migrateCancelBtn').addEventListener('click', async () => {
  try { await api('/api/admin/storage/migrate/cancel', { method: 'POST' }); snack('已请求取消，当前文件处理完后停下'); $('#migrateCancelBtn').disabled = true; }
  catch (e) { snack(e.message); }
});
$('#migrateDoneBtn').addEventListener('click', closeMigrateOverlay);

async function startMigration(direction) {
  const label = direction === 'tg_to_local' ? 'Telegram → 服务器磁盘' : '服务器磁盘 → Telegram';
  let plan;
  try { plan = await api('/api/admin/storage/plan?direction=' + encodeURIComponent(direction)); }
  catch (e) { snack(e.message); return; }
  if (!plan.items) { snack('没有需要迁移的媒体'); return; }
  if (!plan.can_migrate) {
    if (direction === 'tg_to_local') {
      const box = openDialog(`
        <h2>磁盘空间不足，无法迁移</h2>
        <div style="font-size:14px;line-height:1.9;color:var(--md-on-surface-variant)">
          TG 中有 <b style="color:var(--md-on-surface)">${fmtNum(plan.items)} 个文件 · ${fmtBytes(plan.bytes)}</b>，<br>
          而本机磁盘仅剩 <b style="color:var(--md-on-surface)">${fmtBytes(plan.disk_free)}</b>（需要约 ${fmtBytes(plan.need || plan.bytes)}，含安全余量）。<br><br>
          可以改为<b>打包下载全部数据到你的设备</b>（包含媒体原文件 + 文章 JSON，不占用服务器磁盘）。
        </div>
        <div class="dialog-actions">
          <button class="btn btn-text" id="dlCancelBtn">取消</button>
          <button class="btn btn-filled" id="dlExportBtn">${icon('download', 'sm')}下载数据包</button>
        </div>`);
      box.querySelector('#dlCancelBtn').addEventListener('click', () => closeDialog(false));
      box.querySelector('#dlExportBtn').addEventListener('click', () => {
        closeDialog(true);
        window.location.href = '/api/admin/storage/export';
      });
      return;
    }
    const box = openDialog(`
      <h2>暂时无法迁移</h2>
      <div style="font-size:14px;line-height:1.9;color:var(--md-on-surface-variant)">${esc(plan.message || '未知原因')}</div>
      <div class="dialog-actions">
        <button class="btn btn-text" id="noPlanCancelBtn">取消</button>
        <button class="btn btn-filled" id="noPlanSettingsBtn">去设置绑定</button>
      </div>`);
    box.querySelector('#noPlanCancelBtn').addEventListener('click', () => closeDialog(false));
    box.querySelector('#noPlanSettingsBtn').addEventListener('click', () => { closeDialog(true); activatePage('storage'); setTimeout(() => $('#tgToken')?.focus(), 250); });
    return;
  }
  const ok = await confirmDialog({
    title: label,
    bodyHTML: `将迁移 <b>${fmtNum(plan.items)} 个文件 · ${fmtBytes(plan.bytes)}</b>。<br><br>` +
      (direction === 'tg_to_local'
        ? '迁移成功后，<b>TG 上的原文件会尽力删除</b>（Bot 需有删除消息权限，删不掉会如实汇报），本地文件保留。'
        : '迁移成功后，<b>服务器磁盘上的原文件会被删除</b>，TG 侧保留。') +
      '<br><br>迁移在服务器后台进行，可以随时关闭/刷新页面，回来后自动显示进度。失败的文件会保留在来源侧。',
    confirmLabel: '开始迁移',
  });
  if (!ok) return;
  try {
    await api('/api/admin/storage/migrate', { method: 'POST', body: { direction } });
  } catch (e) { snack(e.message); return; }
  openMigrateOverlay(direction);
  clearInterval(migratePollTimer);
  migratePollTimer = setInterval(pollMigrate, 600);
  pollMigrate();
}
$('#migrateLocalToTgBtn').addEventListener('click', () => startMigration('local_to_tg'));
$('#migrateTgToLocalBtn').addEventListener('click', () => startMigration('tg_to_local'));

/* ---------- 首次写文章且未绑定 TG：询问绑定 ---------- */
function maybePromptTgBinding() {
  if (localStorage.getItem('myblog-tg-bind-asked') === '1') return;
  api('/api/admin/dashboard').then(d => {
    if (!d || d.telegram_configured) return;
    if (localStorage.getItem('myblog-tg-bind-asked') === '1') return; // 弹窗期间可能被设上
    const box = openDialog(`
      <h2>要绑定 Telegram 存储吗？</h2>
      <div style="font-size:14px;line-height:1.9;color:var(--md-on-surface-variant)">
        你还没绑定 Telegram 机器人。<br><br>
        <b style="color:var(--md-on-surface)">不绑定的话，本篇文章里的图片、视频、文件都会落到服务器磁盘</b>，占用你的 VPS 空间；绑定后会落到你的 TG 私有频道（不占磁盘），访客读取时由本站中转，绝不暴露 t.me 链接。<br><br>
        之后也可以随时去「设置 → Telegram 绑定」。
      </div>
      <div class="dialog-actions">
        <button class="btn btn-text" id="tgBindLaterBtn">暂不绑定，直接写</button>
        <button class="btn btn-filled" id="tgBindGoBtn">${icon('send', 'sm')}去设置绑定</button>
      </div>`);
    box.querySelector('#tgBindLaterBtn').addEventListener('click', () => {
      localStorage.setItem('myblog-tg-bind-asked', '1');
      closeDialog();
      editorTitle.focus();
    });
    box.querySelector('#tgBindGoBtn').addEventListener('click', () => {
      localStorage.setItem('myblog-tg-bind-asked', '1');
      closeDialog();
      activatePage('storage');
      setTimeout(() => $('#tgToken')?.focus(), 250);
    });
  }).catch(() => {});
}
function updateTelegramSavedUi(chatId, tokenProvided) {
  const configured = !!chatId && (tokenProvided || $('#tgDot').classList.contains('ok'));
  $('#tgDot').className = 'dot ' + (configured ? 'ok' : 'bad');
  $('#tgStatusText').textContent = configured ? `已绑定 · ${chatId}` : '未绑定（媒体存储于服务器磁盘）';
  $('#tgToken').value = '';
  $('#tgToken').placeholder = configured ? '已保存（输入新 Token 可更换）' : '123456:ABC-DEF…';
}
$('#tgTokenToggle').addEventListener('click', () => {
  const input = $('#tgToken');
  input.type = input.type === 'password' ? 'text' : 'password';
});
$('#tgSaveBtn').addEventListener('click', async () => {
  const token = $('#tgToken').value.trim();
  const chatId = $('#tgChatId').value.trim();
  const body = { telegram_chat_id: chatId };
  if (token) body.telegram_bot_token = token;
  const done = setButtonBusy($('#tgSaveBtn'), '验证中…');
  try {
    await api('/api/admin/settings', { method: 'PUT', body: Object.assign({ verify: true }, body), timeout: 45000 });
    snack('Telegram 已保存并验证成功');
    updateTelegramSavedUi(chatId, !!token);
  } catch (e) {
    if (String(e.message).includes('仍然保存')) {
      const ok = await confirmDialog({ title: '无法连接 Telegram', bodyHTML: esc(e.message), confirmLabel: '仍然保存' });
      if (ok) {
        try { await api('/api/admin/settings', { method: 'PUT', body: Object.assign({ verify: false }, body) }); snack('已保存（未验证连接）'); updateTelegramSavedUi(chatId, !!token); }
        catch (e2) { snack(e2.message); }
      }
    } else snack(e.message);
  } finally {
    done();
  }
});
$('#tgTestBtn').addEventListener('click', async () => {
  const done = setButtonBusy($('#tgTestBtn'), '测试中…');
  try {
    const r = await api('/api/admin/settings/test-telegram', { method: 'POST', timeout: 65000 });
    if (r.ok) snack(`连接正常：Bot @${r.bot_username || ''}${r.chat_title ? ' · 存储会话「' + r.chat_title + '」' : ''}`);
    else snack(r.detail || '连接失败');
  } catch (e) { snack(e.message); }
  finally { done(); }
});
$('#generalSaveBtn').addEventListener('click', async () => {
  const done = setButtonBusy($('#generalSaveBtn'), '保存中…');
  try {
    await api('/api/admin/settings', {
      method: 'PUT',
      body: {
        proxy_cache_mb: Number($('#proxyCacheMb').value || 0),
        auto_backup: $('#autoBackupSwitch').checked,
        ip_mask_enabled: $('#ipMaskSwitch') ? $('#ipMaskSwitch').checked : true,
        auto_block: $('#autoBlockSwitch').checked,
      },
    });
    snack('已保存');
  } catch (e) { snack(e.message); }
  finally { done(); }
});

$('#siteTitleSaveBtn').addEventListener('click', async () => {
  const title = ($('#siteTitle').value || '').trim() || '我的博客';
  const done = setButtonBusy($('#siteTitleSaveBtn'), '保存中…');
  try {
    await api('/api/admin/settings', { method: 'PUT', body: { site_title: title } });
    $('#siteTitle').value = title;
    applySiteBrand(title);
    snack('博客名称已保存');
  } catch (e) {
    snack(e.message);
  } finally {
    done();
  }
});
$('#siteTitle').addEventListener('keydown', (e) => {
  if (e.key === 'Enter') {
    e.preventDefault();
    $('#siteTitleSaveBtn').click();
  }
});
function fillTurnstileSettings(s) {
  if (!$('#tsEnabled')) return;
  $('#tsEnabled').checked = !!s.turnstile_enabled;
  $('#tsLogin').checked = !!s.turnstile_login;
  $('#tsBlogGate').checked = !!s.turnstile_blog_gate;
  $('#tsApiGuard').checked = !!s.turnstile_api_guard;
  $('#tsSiteKey').value = s.turnstile_site_key || '';
  const secret = $('#tsSecret');
  if (secret) secret.value = '';
  const hint = $('#tsSecretHint');
  if (hint) hint.textContent = s.turnstile_secret_set ? `已设置：${s.turnstile_secret_masked || '已保存'}` : '还没设置（留空保存会保持原样）';
  $('#tsThreshold').value = s.turnstile_login_threshold || 3;
  $('#tsPassMinutes').value = s.turnstile_pass_minutes || 120;
  $('#riskScanBlock').checked = s.risk_scan_block !== false;
  $('#riskPreviewBlock').checked = !!s.risk_preview_block;
}

async function saveTurnstileSettings() {
  const btn = $('#tsSaveBtn');
  if (!btn) return;
  btn.disabled = true;
  try {
    const body = {
      turnstile_enabled: $('#tsEnabled').checked,
      turnstile_login: $('#tsLogin').checked,
      turnstile_blog_gate: $('#tsBlogGate').checked,
      turnstile_api_guard: $('#tsApiGuard').checked,
      turnstile_site_key: $('#tsSiteKey').value.trim(),
      turnstile_login_threshold: Number($('#tsThreshold').value) || 3,
      turnstile_pass_minutes: Number($('#tsPassMinutes').value) || 120,
      risk_scan_block: $('#riskScanBlock').checked,
      risk_preview_block: $('#riskPreviewBlock').checked,
    };
    const secret = $('#tsSecret').value.trim();
    if (secret) body.turnstile_secret = secret;
    await api('/api/admin/settings', { method: 'PUT', body });
    snack('验证与风控设置已保存');
    if (secret) { $('#tsSecret').value = ''; $('#tsSecretHint').textContent = 'Secret Key 已保存（输入新值可替换；留空保持原值）'; }
    loadSettings();
  } catch (e) { snack(e.message); }
  btn.disabled = false;
}

if ($('#tsSaveBtn')) $('#tsSaveBtn').addEventListener('click', saveTurnstileSettings);
if ($('#tsSecretClear')) {
  $('#tsSecretClear').addEventListener('click', async () => {
    try {
      await api('/api/admin/settings', { method: 'PUT', body: { turnstile_secret_clear: true } });
      snack('Secret Key 已清除');
      $('#tsSecretHint').textContent = '还没设置（留空保存会保持原样）';
      loadSettings();
    } catch (e) { snack(e.message); }
  });
}

/* ---------- 管理员信息（博客侧边栏展示） ---------- */
const DEFAULT_AVATAR = '/static/shared/avatar-placeholder.jpg';
const DEFAULT_FAVICON = '/favicon.ico';
let profileAvatarUrl = '';

function faviconCacheUrl(url) {
  const base = String(url || DEFAULT_FAVICON);
  return base + (base.includes('?') ? '&' : '?') + 'v=' + Date.now();
}

function applyFavicon(url) {
  const current = String(url || '');
  const preview = $('#siteIconPreview');
  if (preview) {
    preview.onerror = () => { preview.onerror = null; preview.src = faviconCacheUrl(DEFAULT_FAVICON); };
    preview.src = faviconCacheUrl(current);
  }
  const link = document.querySelector('link[rel="icon"]');
  // 标签图标始终走 /favicon.ico：媒体被删时后端能自动退回默认图标
  if (link) link.href = faviconCacheUrl(DEFAULT_FAVICON);
}

function syncGenderCustom() {
  const field = $('#profileGenderCustomField');
  const sel = $('#profileGender');
  if (field) field.hidden = !sel || sel.value !== 'nonbinary';
}
if ($('#profileGender')) $('#profileGender').addEventListener('change', syncGenderCustom);

function applyProfileForm(s) {
  profileAvatarUrl = (s && s.author_avatar) || '';
  $('#profileName').value = (s && s.author_name) || '';
  if ($('#profileGender')) {
    const g = (s && s.author_gender) || 'secret';
    $('#profileGender').value = ['secret', 'female', 'male', 'nonbinary', 'other'].includes(g) ? g : 'secret';
  }
  if ($('#profileGenderCustom')) $('#profileGenderCustom').value = (s && s.author_gender_custom) || '';
  syncGenderCustom();
  $('#profileBio').value = (s && s.author_bio) || '';
  profileFrame = (s && s.author_frame) || 'none';
  profileFrameCss = (s && s.author_frame_css) || '';
  if ($('#frameCss')) $('#frameCss').value = profileFrameCss;
  if (window.AvatarFrame && profileFrameCss) AvatarFrame.installCustom(profileFrameCss);
  syncFrameUI();
  const img = $('#profileAvatarPreview');
  img.onerror = () => { img.onerror = null; img.src = DEFAULT_AVATAR; };
  img.src = profileAvatarUrl || DEFAULT_AVATAR;
  $('#profileAvatarBadge').hidden = !profileAvatarUrl;
  // 头像重置等局部更新不会带 favicon_url，不能因此把已上传的图标清掉
  if (s && Object.prototype.hasOwnProperty.call(s, 'favicon_url')) applyFavicon(s.favicon_url);
  updateBioCount();
}
function updateBioCount() {
  const n = ($('#profileBio').value || '').length;
  $('#profileBioCount').textContent = `${n} / 300`;
}
$('#profileBio').addEventListener('input', updateBioCount);

/* ---------- 关于页补充信息 ---------- */
function applyAboutForm(s) {
  const set = (id, value) => { const el = $('#' + id); if (el) el.value = value || ''; };
  set('aboutLongBio', s && s.about_bio);
  set('aboutEmail', s && s.about_email);
  set('aboutWebsite', s && s.about_website);
  set('aboutSocial', s && s.about_social);
  updateAboutCount();
}
function updateAboutCount() {
  const el = $('#aboutLongBio');
  const count = $('#aboutLongBioCount');
  if (el && count) count.textContent = `${(el.value || '').length} / 2000`;
}
$('#aboutLongBio')?.addEventListener('input', updateAboutCount);
$('#aboutSaveBtn')?.addEventListener('click', async () => {
  const btn = $('#aboutSaveBtn');
  const done = setButtonBusy(btn, '保存中…');
  try {
    await api('/api/admin/settings', {
      method: 'PUT',
      body: {
        about_bio: $('#aboutLongBio').value.trim(),
        about_email: $('#aboutEmail').value.trim(),
        about_website: $('#aboutWebsite').value.trim(),
        about_social: $('#aboutSocial').value.trim(),
      },
    });
    updateAboutCount();
    snack('关于页信息已保存，刷新博客即可看到');
  } catch (e) { snack(e.message); }
  finally { done(); }
});

/* ---------- 头像框 ---------- */
let profileFrame = 'none';
let profileFrameCss = '';
const FRAME_DOC_EXAMPLE =
  '/* 会旋转的渐变细环 + 一圈淡淡的外描边 */\n' +
  '.avatar-frame-host[data-avatar-frame="custom"]::before {\n' +
  '  inset: -6px;\n' +
  '  padding: 3px;\n' +
  '  background: conic-gradient(from 0deg, transparent 38%, var(--md-primary) 68%, transparent 100%);\n' +
  '  -webkit-mask: radial-gradient(farthest-side, transparent calc(100% - 3px), #000 calc(100% - 2.6px));\n' +
  '  mask: radial-gradient(farthest-side, transparent calc(100% - 3px), #000 calc(100% - 2.6px));\n' +
  '  animation: my-frame-spin 7s linear infinite;\n' +
  '}\n' +
  '.avatar-frame-host[data-avatar-frame="custom"]::after {\n' +
  '  inset: -12px;\n' +
  '  border: 1px solid color-mix(in srgb, var(--md-primary) 30%, transparent);\n' +
  '}\n' +
  '@keyframes my-frame-spin { to { transform: rotate(360deg); } }';

function buildFrameGrid() {
  const grid = $('#frameGrid');
  if (!grid || !window.AvatarFrame) return;
  const tile = (id, name, hint) =>
    `<button type="button" class="frame-tile" role="radio" aria-checked="false" data-frame-id="${id}" title="${hint}">
       <span class="frame-demo avatar-frame-host" data-avatar-frame="${id}"><img src="${DEFAULT_AVATAR}" alt="" width="50" height="50" decoding="async"></span>
       <span>${name}</span>
     </button>`;
  grid.innerHTML =
    AvatarFrame.FRAMES.map((f) => tile(f.id, f.name, f.hint)).join('') +
    tile('custom', '自定义', '自己写 CSS，做一个别人没有的');
  grid.dataset.built = '1';
  const docCode = $('#frameDocCode');
  if (docCode) docCode.textContent = FRAME_DOC_EXAMPLE;
}

function syncFrameUI() {
  const grid = $('#frameGrid');
  if (!grid) return;
  if (!grid.dataset.built) buildFrameGrid();
  $$('#frameGrid .frame-tile').forEach((t) => {
    const on = t.getAttribute('data-frame-id') === profileFrame;
    t.classList.toggle('active', on);
    t.setAttribute('aria-checked', on ? 'true' : 'false');
  });
  const custom = $('#frameCustom');
  if (custom) custom.hidden = profileFrame !== 'custom';
  const host = $('#profileAvatarWrap');
  if (host) {
    if (profileFrame === 'custom') host.setAttribute('data-avatar-frame', 'custom');
    else if (window.AvatarFrame) AvatarFrame.apply(host, profileFrame);
  }
  updateFrameCssState();
}

function updateFrameCssState() {
  const ta = $('#frameCss');
  if (!ta) return;
  const css = ta.value;
  const msg = $('#frameCssMsg');
  const cnt = $('#frameCssCount');
  if (cnt) cnt.textContent = `${css.length} / 4000`;
  if (!window.AvatarFrame) return;
  const v = AvatarFrame.validate(css);
  if (!v.ok) {
    ta.classList.add('bad');
    msg.classList.add('bad');
    msg.textContent = v.error;
    return;
  }
  ta.classList.remove('bad');
  msg.classList.remove('bad');
  msg.textContent = v.empty ? '还没写内容；留空就等于无框' : '预览已更新，记得保存个人信息';
  if (profileFrame === 'custom') AvatarFrame.installCustom(css);
}

if ($('#frameGrid')) {
  $('#frameGrid').addEventListener('click', (e) => {
    const t = e.target.closest('.frame-tile');
    if (!t) return;
    profileFrame = t.getAttribute('data-frame-id') || 'none';
    syncFrameUI();
  });
}
if ($('#frameCss')) {
  $('#frameCss').addEventListener('input', () => {
    profileFrameCss = $('#frameCss').value;
    updateFrameCssState();
  });
}
if ($('#frameTplBtn')) {
  $('#frameTplBtn').addEventListener('click', () => {
    $('#frameCss').value = window.AvatarFrame ? AvatarFrame.TEMPLATE : FRAME_DOC_EXAMPLE;
    profileFrame = 'custom';
    syncFrameUI();
    $('#frameCss').focus();
  });
}
if ($('#frameClearBtn')) {
  $('#frameClearBtn').addEventListener('click', () => {
    $('#frameCss').value = '';
    updateFrameCssState();
  });
}
$('#profileAvatarFile').addEventListener('change', async (e) => {
  const file = e.target.files && e.target.files[0];
  e.target.value = '';
  if (!file) return;
  if (!isDisplayImageFile(file)) { snack('请选择 PNG / JPG / WebP / GIF / AVIF 图片'); return; }
  if (file.size > 8 * 1024 * 1024) { snack('图片不要超过 8MB'); return; }
  const label = document.querySelector('label[for="profileAvatarFile"]');
  const oldHTML = label.innerHTML;
  label.innerHTML = icon('refresh', 'sm') + '上传中…';
  label.style.pointerEvents = 'none';
  try {
    const fd = new FormData();
    fd.append('file', file, file.name || 'avatar.png');
    const up = await uploadFormWithProgress('/api/admin/media', fd, `正在上传头像 ${file.name}`, 300000);
    await api('/api/admin/settings', { method: 'PUT', body: { author_avatar: up.url } });
    profileAvatarUrl = up.url;
    const img = $('#profileAvatarPreview');
    img.onerror = () => { img.onerror = null; img.src = DEFAULT_AVATAR; };
    img.src = up.url + '?v=' + Date.now();
    $('#profileAvatarBadge').hidden = false;
    snack(up.warning ? `头像已保存（${up.warning}）` : '头像已更新，刷新博客即可看到');
  } catch (err) {
    snack(err.message || '上传失败');
  } finally {
    label.innerHTML = oldHTML;
    label.style.pointerEvents = '';
    hydrateIcons(label);
  }
});
$('#profileAvatarReset').addEventListener('click', async () => {
  try {
    await api('/api/admin/settings', { method: 'PUT', body: { author_avatar: '' } });
    applyProfileForm({
      author_avatar: '', author_name: $('#profileName').value, author_bio: $('#profileBio').value,
      author_gender: $('#profileGender')?.value || 'secret',
      author_gender_custom: $('#profileGenderCustom')?.value || '',
      author_frame: profileFrame, author_frame_css: profileFrameCss,
    });
    snack('已恢复内置占位头像');
  } catch (e) { snack(e.message); }
});

$('#siteIconFile')?.addEventListener('change', async (e) => {
  const file = e.target.files && e.target.files[0];
  e.target.value = '';
  if (!file) return;
  if (!isDisplayImageFile(file)) { snack('站点图标支持 PNG / JPG / WebP / GIF / AVIF / ICO'); return; }
  if (file.size > 2 * 1024 * 1024) { snack('站点图标不要超过 2MB'); return; }
  const label = document.querySelector('label[for="siteIconFile"]');
  const hint = $('#siteIconHint');
  const oldHTML = label ? label.innerHTML : '';
  if (label) { label.innerHTML = icon('refresh', 'sm') + '上传中…'; label.style.pointerEvents = 'none'; }
  if (hint) hint.textContent = '';
  try {
    const fd = new FormData();
    fd.append('file', file, file.name || 'favicon.png');
    const up = await uploadFormWithProgress('/api/admin/media', fd, `正在上传站点图标 ${file.name}`, 300000);
    if (!up || !up.url) throw new Error('上传成功，但没有拿到图片地址');
    await api('/api/admin/settings', { method: 'PUT', body: { favicon_url: up.url } });
    applyFavicon(up.url);
    if (hint) hint.textContent = up.warning ? `已更新（${up.warning}）` : '已更新，刷新页面即可看到新图标';
    snack(up.warning ? `站点图标已更新（${up.warning}）` : '站点图标已更新');
  } catch (err) {
    if (hint) hint.textContent = err.message || '上传失败';
    snack(err.message || '上传失败');
  } finally {
    if (label) { label.innerHTML = oldHTML; label.style.pointerEvents = ''; hydrateIcons(label); }
  }
});

$('#siteIconReset')?.addEventListener('click', async (e) => {
  const btn = e.currentTarget;
  if (btn) btn.disabled = true;
  const hint = $('#siteIconHint');
  try {
    await api('/api/admin/settings', { method: 'PUT', body: { favicon_url: '' } });
    applyFavicon('');
    if (hint) hint.textContent = '已恢复默认图标，刷新页面即可看到';
    snack('已恢复默认站点图标');
  } catch (err) {
    if (hint) hint.textContent = err.message || '恢复失败';
    snack(err.message || '恢复失败');
  } finally {
    if (btn) btn.disabled = false;
  }
});
$('#profileSaveBtn').addEventListener('click', async () => {
  const done = setButtonBusy($('#profileSaveBtn'), '保存中…');
  try {
    const css = $('#frameCss') ? $('#frameCss').value : '';
    if (window.AvatarFrame) {
      const v = AvatarFrame.validate(css);
      if (!v.ok) { snack(v.error); return; }
    }
    await api('/api/admin/settings', {
      method: 'PUT',
      body: {
        author_name: $('#profileName').value.trim(),
        author_bio: $('#profileBio').value.trim(),
        author_gender: $('#profileGender')?.value || 'secret',
        author_gender_custom: $('#profileGenderCustom')?.value?.trim() || '',
        author_frame: profileFrame,
        author_frame_css: css,
      },
    });
    snack('个人信息已保存，刷新博客即可看到');
  } catch (e) { snack(e.message); }
  finally { done(); }
});

/* ---------- 修改我的密码 ---------- */
$('#changePassBtn').addEventListener('click', async () => {
  const cur = $('#curPass').value;
  const np = $('#newPass').value;
  const np2 = $('#newPass2').value;
  if (!cur) { snack('请输入当前密码'); return; }
  if (np.length < 8) { snack('新密码至少 8 位'); return; }
  if (np !== np2) { snack('两次输入的新密码不一致'); return; }
  if (np === cur) { snack('新密码与当前密码相同'); return; }
  const done = setButtonBusy($('#changePassBtn'), '修改中…');
  try {
    await api('/api/admin/change-password', { method: 'POST', body: { old_password: cur, new_password: np } });
    $('#curPass').value = ''; $('#newPass').value = ''; $('#newPass2').value = '';
    snack('密码已修改，其他设备已退出登录');
  } catch (e) { snack(e.message); }
  finally { done(); }
});
/* ---------- 站点与访问：域名 / 端口 / TLS / 小黄云 ---------- */
const SITE_DOMAINS = [
  { key: 'blog', prefix: 'siteBlog', label: '访客入口', bind: 'cfBindBlog' },
  { key: 'admin', prefix: 'siteAdmin', label: '管理员入口', bind: 'cfBindAdmin' },
];
let siteDirty = false;
const SITE_FIELD_IDS = [
  'siteBlogHost', 'siteBlogHttpPort', 'siteBlogHttpsPort', 'siteBlogTlsMode',
  'siteBlogCfProxy', 'siteBlogCfSsl', 'siteBlogCfHttps',
  'siteAdminHost', 'siteAdminHttpPort', 'siteAdminHttpsPort', 'siteAdminTlsMode',
  'siteAdminCfProxy', 'siteAdminCfSsl', 'siteAdminCfHttps',
  'siteLeEmail',
];

function markSiteDirty() {
  siteDirty = true;
  const hint = $('#siteDirtyHint');
  if (hint) hint.hidden = false;
}

function clearSiteDirty() {
  siteDirty = false;
  const hint = $('#siteDirtyHint');
  if (hint) hint.hidden = true;
}

function siteDomainFromForm(prefix) {
  const val = (id) => ($(`#${prefix}${id}`) ? $(`#${prefix}${id}`).value : '');
  const always = val('CfHttps');
  return {
    host: (val('Host') || '').trim(),
    http_port: Number(val('HttpPort')) || 80,
    https_port: Number(val('HttpsPort')) || 443,
    tls_mode: val('TlsMode') || 'auto',
    cf_proxy: !!( $(`#${prefix}CfProxy`) && $(`#${prefix}CfProxy`).checked),
    cf_ssl_mode: val('CfSsl') || '',
    cf_always_https: always === '' ? null : always === 'on',
  };
}

function sitePayload() {
  return {
    app_port: Number($('#siteAppPort').value) || 8080,
    le_email: ($('#siteLeEmail').value || '').trim(),
    blog: siteDomainFromForm('siteBlog'),
    admin: siteDomainFromForm('siteAdmin'),
  };
}

function domainConfigFromSnapshot(c, key) {
  const d = c && c[key];
  if (d && typeof d === 'object') return d;
  // Legacy API snapshots stored the shared settings as flat fields.
  return {
    host: c && c[`${key}_host`] || '',
    http_port: c && c.http_port || 80,
    https_port: c && c.https_port || 443,
    tls_mode: c && c.tls_mode || 'auto',
    cf_proxy: !!(c && c.cf_proxy),
    cf_ssl_mode: '',
    cf_always_https: null,
  };
}

function fillDomainForm(prefix, d) {
  $(`#${prefix}Host`).value = d.host || '';
  $(`#${prefix}HttpPort`).value = d.http_port || 80;
  $(`#${prefix}HttpsPort`).value = d.https_port || 443;
  $(`#${prefix}TlsMode`).value = d.tls_mode || 'auto';
  $(`#${prefix}CfProxy`).checked = !!d.cf_proxy;
  $(`#${prefix}CfSsl`).value = d.cf_ssl_mode || '';
  const always = d.cf_always_https;
  $(`#${prefix}CfHttps`).value = always === true ? 'on' : always === false ? 'off' : '';
  updatePortHint(prefix);
}

// Cloudflare 边缘直接接受的访客端口（和 backend 的 CF_HTTP_PORTS / CF_HTTPS_PORTS 保持一致）。
const CF_HTTP_PORTS = new Set([80, 8080, 8880, 2052, 2082, 2086, 2095]);
const CF_HTTPS_PORTS = new Set([443, 8443, 2053, 2083, 2087, 2096]);

function updatePortHint(prefix) {
  const el = $(`#${prefix}PortHint`);
  if (!el) return;
  const cf = !!($(`#${prefix}CfProxy`) || {}).checked;
  const tls = ($(`#${prefix}TlsMode`) || {}).value || 'auto';
  const isHttp = tls === 'off';
  const input = $(`#${prefix}${isHttp ? 'HttpPort' : 'HttpsPort'}`);
  const port = Number(input && input.value);
  el.classList.remove('is-warn');
  if (!cf || !Number.isInteger(port) || port < 1 || port > 65535) {
    el.hidden = true;
    el.textContent = '';
    return;
  }
  el.hidden = false;
  const scheme = isHttp ? 'http' : 'https';
  const edge = isHttp ? 80 : 443;
  if (port === edge) {
    el.textContent = `橙云默认回源 ${edge}，不需要额外回源规则。`;
  } else if ((isHttp ? CF_HTTP_PORTS : CF_HTTPS_PORTS).has(port)) {
    el.textContent = `CF 支持这个访客端口：可直接访问 ${scheme}://域名:${port}；如果想让访客走标准 ${edge}，在 Origin Rules 里把回源端口改成 ${port}。两种方式都要在服务器防火墙 / 云安全组放行 ${port}。`;
  } else {
    el.classList.add('is-warn');
    el.textContent = `CF 边缘不接受 :${port} 作为访客端口，但 Origin Rules 支持自定义回源：请在 CF 把回源端口改成 ${port}，访客仍走 ${scheme}://域名（${edge}），并在服务器防火墙 / 云安全组放行 ${port}。`;
  }
}

function syncDomainCfControls(prefix) {
  const proxy = $(`#${prefix}CfProxy`);
  if (!proxy) return;
  const on = !!proxy.checked;
  ['CfSsl', 'CfHttps'].forEach((name) => {
    const el = $(`#${prefix}${name}`);
    if (!el) return;
    el.disabled = !on;
    const field = el.closest('.field');
    if (field) field.classList.toggle('is-disabled', !on);
  });
  updatePortHint(prefix);
}

function cfBindSummary() {
  SITE_DOMAINS.forEach(({ prefix, bind, label }) => {
    const host = ($(`#${prefix}Host`) || {}).value || '';
    const hostEl = $(`#${bind}Host`);
    const metaEl = $(`#${bind}Meta`);
    if (hostEl) hostEl.textContent = host || '还没填域名';
    if (!metaEl) return;
    const cf = $(`#${prefix}CfProxy`) && $(`#${prefix}CfProxy`).checked;
    const ssl = ($(`#${prefix}CfSsl`) || {}).value || '';
    const always = ($(`#${prefix}CfHttps`) || {}).value || '';
    const bits = [cf ? '小黄云开（橙云）' : '小黄云关（灰云）'];
    if (cf) {
      bits.push(ssl ? `SSL ${ssl}` : 'SSL 不改');
      bits.push(always === 'on' ? 'Always HTTPS 开' : always === 'off' ? 'Always HTTPS 关' : 'Always HTTPS 不改');
    } else {
      bits.push('灰云不改 Zone 设置');
    }
    metaEl.textContent = bits.join(' · ');
    metaEl.title = `${label}的绑定设置取自上面的配置卡片`;
  });
}

function renderSiteStatus(site) {
  const hint = $('#siteStatusHint');
  if (!hint || !site) return;
  const cur = site.current || {};
  const st = site.status || {};
  const parts = [`当前生效：博客 ${cur.blog_host || '（未设置）'} / 后台 ${cur.admin_host || '（未设置）'} · ${cur.https ? 'HTTPS' : 'HTTP'}`];
  if (site.helper_installed) {
    parts.push('root 助手已就绪，保存后自动热重载 Caddy');
  } else {
    parts.push('⚠️ 还没装 root 助手：保存后需在服务器执行 sudo bash <安装目录>/scripts/site_apply.sh（重跑 install.sh 可自动装上，以后一键应用）');
  }
  if (site.errors && site.errors.length) {
    parts.push('⚠️ 配置有误：' + site.errors.join('；'));
  }
  if (site.warnings && site.warnings.length) {
    parts.push('提示：' + site.warnings.join(' '));
  }
  if (st && st.state && st.state !== 'never') {
    parts.push(`上次应用：${st.state === 'ok' ? '成功' : st.state === 'pending' ? '进行中' : '失败'}${st.at ? '（' + String(st.at).replace('T', ' ') + '）' : ''}${st.detail ? ' · ' + st.detail : ''}`);
  }
  hint.textContent = parts.join(' ｜ ');
}

function fillSiteForm(site) {
  if (!site || !site.config) return;
  const c = site.config;
  $('#siteAppPort').value = c.app_port || 8080;
  fillDomainForm('siteBlog', domainConfigFromSnapshot(c, 'blog'));
  fillDomainForm('siteAdmin', domainConfigFromSnapshot(c, 'admin'));
  $('#siteLeEmail').value = c.le_email || '';
  const pre = $('#siteCaddyfile');
  if (pre) pre.textContent = site.caddyfile || '';
  cfBindSummary();
  renderSiteStatus(site);
  clearSiteDirty();
}

async function loadSite() {
  if (!$('#siteBlogHost')) return;
  try {
    const site = await api('/api/admin/site');
    fillSiteForm(site);
    renderOriginCert(site.origin_cert || null);
  } catch (e) { /* 忽略：设置页其它卡片照常可用 */ }
}

$$(SITE_FIELD_IDS.map((id) => '#' + id).join(',')).forEach((el) => {
  el.addEventListener('input', markSiteDirty);
  el.addEventListener('change', markSiteDirty);
});

const SITE_TEST_LABELS = { blog: '访客入口', admin: '管理员入口' };

function renderSiteTests(result, only) {
  const box = $('#siteTestResult');
  if (!box) return;
  box.hidden = false;
  const prefix = only && SITE_TEST_LABELS[only] ? SITE_TEST_LABELS[only] + '：' : '';
  const rows = (result.checks || []).map((c) =>
    `<div class="site-check ${c.ok ? 'ok' : 'bad'}"><b>${c.ok ? '✓' : '✕'} ${esc(c.name)}</b><span>${esc(c.detail)}</span></div>`
  ).join('');
  box.innerHTML = `<div class="site-test-head ${result.ok ? 'ok' : 'bad'}">${esc(prefix + (result.summary || ''))}</div>` + rows;
}

async function saveSite() {
  const done = setButtonBusy($('#siteSaveBtn'), '正在应用…');
  try {
    const r = await api('/api/admin/site', { method: 'PUT', body: sitePayload() });
    snack(r.helper_installed ? '已保存，正在应用…' : '已保存为待应用配置');
    fillSiteForm(r.site);
    loadArchiveStatus(); // 域名换了，归档地址也跟着刷新
    if (r.helper_installed) {
      // 只保留最后一次保存的刷新任务，连续点保存不会堆一堆定时器
      siteTimers.forEach(clearTimeout);
      siteTimers = [setTimeout(loadSite, 2500), setTimeout(loadSite, 6000)];
    }
    return r;
  } catch (e) {
    snack(e.message);
    return null;
  } finally {
    done();
  }
}

async function waitSiteApplied(maxMs = 9000) {
  const end = Date.now() + maxMs;
  while (Date.now() < end) {
    await new Promise((resolve) => setTimeout(resolve, 700));
    try {
      const site = await api('/api/admin/site', { timeout: 5000 });
      const state = site && site.status && site.status.state;
      if (state === 'ok' || state === 'fail') return site;
    } catch (e) { /* 状态接口偶尔失败就继续等 */ }
  }
  return null;
}

async function runSiteTest(only, btn) {
  const targetBtn = btn || $('#siteTestBtn');
  if (targetBtn) targetBtn.disabled = true;
  const box = $('#siteTestResult');
  const label = only && SITE_TEST_LABELS[only] ? SITE_TEST_LABELS[only] : '两个域名';

  // 表单有改动但还没保存时，测试连的还是旧 Caddy 配置。先问一次：
  // 保存并应用后再测，或者明确只测草稿。这样不会再出现「测试失败但其实没保存」。
  let draft = siteDirty;
  if (draft) {
    const saveFirst = await confirmDialog({
      title: '测试前先保存并应用？',
      bodyHTML: '当前表单有<b>未保存修改</b>，Caddy 还在用旧域名 / 端口；直接测试会连旧配置，结果一定是失败。<br><br>先保存并应用，再测试新配置吗？',
      confirmLabel: '保存并测试',
      cancelLabel: '仅测试草稿',
    });
    if (saveFirst) {
      const saved = await saveSite();
      if (!saved) {
        if (targetBtn) targetBtn.disabled = false;
        return;
      }
      draft = false;
      if (saved.helper_installed) {
        const applied = await waitSiteApplied();
        if (!applied) snack('已保存，但还没等到 root 助手确认应用；测试可能仍连旧配置');
      }
    }
  }

  if (box) {
    box.hidden = false;
    box.innerHTML = `<div class="site-test-head">正在测试${esc(label)}…（最多 30 秒）</div>`;
    if (typeof box.scrollIntoView === 'function') box.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
  }
  try {
    const url = '/api/admin/site/test' + (only ? `?only=${encodeURIComponent(only)}` : '');
    const r = await api(url, { method: 'POST', body: sitePayload(), timeout: 40000 });
    renderSiteTests(r, only);
    if (draft && box) {
      box.insertAdjacentHTML('afterbegin', '<div class="site-test-head bad">⚠️ 这是未保存的草稿，Caddy 还没应用；先点「保存并应用」再测。</div>');
    }
    snack(r.ok ? `${label}测试全部通过` : r.summary);
  } catch (e) {
    if (box) box.innerHTML = `<div class="site-test-head bad">${esc(e.message)}</div>`;
    snack(e.message);
  }
  if (targetBtn) targetBtn.disabled = false;
}

if ($('#siteTestBtn')) {
  $('#siteTestBtn').addEventListener('click', () => runSiteTest('', $('#siteTestBtn')));
}
$$('[data-site-test]').forEach((btn) => {
  btn.addEventListener('click', () => runSiteTest(btn.dataset.siteTest, btn));
});

let siteTimers = [];
if ($('#siteSaveBtn')) {
  $('#siteSaveBtn').addEventListener('click', async () => {
    const ok = await confirmDialog({
      title: '保存并应用站点配置',
      bodyHTML: '保存后会按新配置热重载 Caddy（<b>失败自动回滚</b>）。如果域名 / 端口改错，可能暂时打不开站点。确定继续？',
      confirmLabel: '保存并应用',
    });
    if (!ok) return;
    await saveSite();
  });
}

/* ---------- 广告与备案 ---------- */
const adsState = { home: [], post: [], rotate: 6 };

function normalizeAd(raw) {
  const it = raw && typeof raw === 'object' ? raw : {};
  return {
    kind: it.kind === 'text' ? 'text' : 'image',
    media_id: it.media_id ? Number(it.media_id) || null : null,
    text: String(it.text || ''),
    link: String(it.link || ''),
    alt: String(it.alt || ''),
    missing: !!it.missing,
  };
}

function adListEl(slot) {
  return slot === 'home' ? $('#adsHomeList') : $('#adsPostList');
}

function adItemHTML(item, index, total, slot) {
  const isImage = item.kind === 'image';
  const missing = isImage && !!item.missing;
  const thumb = item.media_id && !missing
    ? `<img src="/media/${Number(item.media_id)}?thumb=1" alt="" loading="lazy" decoding="async">`
    : `<span>${missing ? '图片失效' : '还没选图'}</span>`;
  return `<div class="listing-item" data-listing-slot="${slot}" data-listing-index="${index}">
    <div class="listing-item-head">
      <span class="chip outline">${isImage ? '图片' : '文字'}</span>
      <span class="listing-item-order">第 ${index + 1} 条</span>
      <div class="listing-item-tools">
        <button class="icon-btn small" type="button" data-listing-move="-1" title="上移" aria-label="上移" ${index === 0 ? 'disabled' : ''}>${icon('arrowUp', 'sm')}</button>
        <button class="icon-btn small" type="button" data-listing-move="1" title="下移" aria-label="下移" ${index === total - 1 ? 'disabled' : ''}>${icon('chevronDown', 'sm')}</button>
        <button class="icon-btn small danger" type="button" data-listing-remove title="删除" aria-label="删除这条广告">${icon('trash', 'sm')}</button>
      </div>
    </div>
    <div class="listing-item-body${isImage ? '' : ' text-only'}">
      ${isImage ? `<div class="listing-thumb-col">
        <div class="listing-thumb${item.media_id ? '' : ' empty'}">${thumb}</div>
        ${missing ? '<span class="listing-missing">图片已失效（被删除或格式不支持），请重新选择</span>' : ''}
        <button class="btn btn-outlined btn-sm" type="button" data-listing-pick>${item.media_id ? '更换图片' : '选择图片'}</button>
      </div>` : ''}
      <div class="listing-fields">
        ${isImage ? '' : `<label class="listing-field"><span>广告文字（必填，最多 120 字）</span><textarea rows="2" maxlength="120" data-listing-field="text" placeholder="例如：独立博客，记录折腾过程">${esc(item.text)}</textarea></label>`}
        <label class="listing-field"><span>链接（可选）</span><input maxlength="500" data-listing-field="link" value="${esc(item.link)}" placeholder="https://example.com"></label>
        ${isImage ? `<label class="listing-field"><span>图片说明（可选，给读屏用）</span><input maxlength="100" data-listing-field="alt" value="${esc(item.alt)}"></label>` : ''}
      </div>
    </div>
  </div>`;
}

function renderAdsEditor() {
  ['home', 'post'].forEach((slot) => {
    const list = adListEl(slot);
    if (!list) return;
    const items = adsState[slot];
    list.innerHTML = items.length
      ? items.map((item, i) => adItemHTML(item, i, items.length, slot)).join('')
      : '<div class="listing-empty">还没有广告：点右上角「图片广告」或「文字广告」添加，文字广告会出现输入框；不加也能正常保存</div>';
  });
  const rotate = $('#adsRotateSeconds');
  if (rotate) rotate.value = String(adsState.rotate || 6);
}

function wireAdList(slot) {
  const list = adListEl(slot);
  if (!list) return;
  list.addEventListener('click', (e) => {
    const card = e.target.closest ? e.target.closest('.listing-item') : null;
    if (!card) return;
    const index = Number(card.dataset.listingIndex);
    const item = adsState[slot][index];
    if (!item) return;
    if (e.target.closest('[data-listing-remove]')) {
      adsState[slot].splice(index, 1);
      renderAdsEditor();
      // 删除必须立刻落库：只改内存的话，用户刷新页面就会看到广告“复活”。
      queueAdsAutoSave(slot);
      return;
    }
    const move = e.target.closest('[data-listing-move]');
    if (move) {
      const step = Number(move.dataset.listingMove) || 0;
      const next = index + step;
      if (!step || next < 0 || next >= adsState[slot].length) return;
      [adsState[slot][index], adsState[slot][next]] = [adsState[slot][next], adsState[slot][index]];
      renderAdsEditor();
      return;
    }
    if (e.target.closest('[data-listing-pick]')) {
      openCoverPicker((mediaId) => {
        if (mediaId) { item.media_id = mediaId; item.missing = false; renderAdsEditor(); }
      }, { title: '选择广告图片' });
    }
  });
  list.addEventListener('input', (e) => {
    const input = e.target.closest ? e.target.closest('[data-listing-field]') : null;
    if (!input) return;
    const card = input.closest('.listing-item');
    const item = card && adsState[slot][Number(card.dataset.listingIndex)];
    if (item) item[input.dataset.listingField] = input.value;
  });
}

['home', 'post'].forEach(wireAdList);

document.querySelectorAll('[data-listing-add]').forEach((btn) => {
  btn.addEventListener('click', () => {
    const parts = String(btn.dataset.listingAdd || '').split(':');
    const slot = parts[0] === 'post' ? 'post' : 'home';
    const kind = parts[1] === 'text' ? 'text' : 'image';
    if (adsState[slot].length >= 8) {
      snack('每个广告位最多 8 条，先删掉一条再加');
      return;
    }
    const item = kind === 'image'
      ? { kind: 'image', media_id: null, text: '', link: '', alt: '' }
      : { kind: 'text', media_id: null, text: '', link: '', alt: '' };
    adsState[slot].push(item);
    renderAdsEditor();
    const list = adListEl(slot);
    const last = list && list.lastElementChild;
    if (last && typeof last.scrollIntoView === 'function') last.scrollIntoView({ block: 'nearest' });
    if (kind === 'image') {
      // 不自动弹出媒体库：弹窗会挡住「文字广告」按钮，用户连点两次都加不上文字广告。
      // 卡片里已经有「选择图片」按钮，点它再打开媒体库。
      list?.querySelector('.listing-item:last-child [data-listing-pick]')?.focus();
    } else {
      list?.querySelector('.listing-item:last-child [data-listing-field="text"]')?.focus();
    }
  });
});

function adSlotField(slot) {
  return slot === 'post' ? 'ads_post' : 'ads_home';
}

function adSlotLabel(slot) {
  return slot === 'post' ? '文章页' : '首页';
}

function collectAds(slot, label, options = {}) {
  // skipInvalid 只给「删除后自动保存」用：别的卡片可能刚添加还没填完，
  // 不能让它们挡住这次删除；这些半成品本来也不会出现在前台。
  const skipInvalid = !!options.skipInvalid;
  const out = [];
  for (const item of adsState[slot]) {
    if (item.kind === 'image') {
      if (!item.media_id) {
        // 不要静默跳过：保存成功但前台没有这条广告，最容易让人以为“设置没生效”
        if (skipInvalid) continue;
        snack(`${label}有一条图片广告还没选图，先选图或删掉这条`);
        return null;
      }
      if (item.missing) {
        if (skipInvalid) continue;
        snack(`${label}有一条广告的图片已失效（被删除或格式不支持），先重新选图或删掉这条`);
        return null;
      }
      out.push({
        kind: 'image',
        media_id: Number(item.media_id),
        link: String(item.link || '').trim(),
        alt: String(item.alt || '').trim(),
      });
    } else {
      const text = String(item.text || '').trim();
      if (!text) {
        if (skipInvalid) continue;
        snack(`${label}有一条文字广告还没写文字，先填写或删掉这条`);
        return null;
      }
      out.push({ kind: 'text', text, link: String(item.link || '').trim() });
    }
  }
  return out;
}

// 删除广告后按顺序串行保存，避免连点删除时两个请求乱序，把旧列表写回去。
let adsAutoSaveChain = Promise.resolve();
const adsAutoDirty = new Set();

function flushAdsAutoSave() {
  if (!adsAutoDirty.size) return adsAutoSaveChain;
  const slots = Array.from(adsAutoDirty);
  adsAutoDirty.clear();
  adsAutoSaveChain = adsAutoSaveChain.catch(() => {}).then(async () => {
    const body = { verify: false };
    for (const slot of slots) {
      const items = collectAds(slot, adSlotLabel(slot), { skipInvalid: true });
      if (items) body[adSlotField(slot)] = items;
    }
    if (Object.keys(body).length === 1) return; // 只有 verify，没东西可存
    // keepalive：用户删完马上刷新 / 关标签页时，浏览器也会把这次保存发完。
    await api('/api/admin/settings', { method: 'PUT', body, keepalive: true });
    snack('广告已删除并保存');
  }).catch((e) => {
    // 自动保存失败时保留脏标记，下次删除或手动点保存会重试。
    slots.forEach((slot) => adsAutoDirty.add(slot));
    snack(`广告删除没能自动保存：${e.message}。请点「保存广告设置」重试`);
  });
  return adsAutoSaveChain;
}

function queueAdsAutoSave(slot) {
  adsAutoDirty.add(slot);
  return flushAdsAutoSave();
}

async function waitAdsAutoSave() {
  await adsAutoSaveChain.catch(() => {});
  if (adsAutoDirty.size) await flushAdsAutoSave();
}

async function saveAds() {
  const btn = $('#adsSaveBtn');
  const hint = $('#adsHint');
  if (hint) { hint.textContent = ''; hint.style.color = ''; }
  // 先等删除触发的自动保存跑完，避免它晚到一步把刚保存的列表覆盖回旧版本。
  await waitAdsAutoSave();
  const enabled = !!$('#adsEnabled')?.checked;
  let home = null;
  let post = null;
  // 关闭广告时不再校验卡片：否则一张半填的图片广告会把「关闭广告」也卡住，
  // 用户想关都关不掉。此时保留库里的广告位内容，只保存开关和进阶代码。
  if (enabled) {
    home = collectAds('home', '首页');
    if (!home) return;
    post = collectAds('post', '文章页');
    if (!post) return;
  }
  const rotate = Math.min(60, Math.max(3, Number($('#adsRotateSeconds')?.value) || 6));
  if (btn) btn.disabled = true;
  try {
    const body = {
      verify: false,
      ads_enabled: enabled,
      ads_rotate_seconds: rotate,
      ads_slot_top: $('#adsSlotTop')?.value || '',
      ads_slot_post: $('#adsSlotPost')?.value || '',
      ads_script: $('#adsScript')?.value || '',
      adblock_block: !!$('#adblockBlock')?.checked,
    };
    if (home !== null) {
      body.ads_home = home;
      body.ads_post = post;
    }
    await api('/api/admin/settings', { method: 'PUT', body });
    if (home !== null) {
      adsState.home = home.map(normalizeAd);
      adsState.post = post.map(normalizeAd);
    }
    adsState.rotate = rotate;
    renderAdsEditor();
    if (hint) {
      hint.textContent = enabled ? '已保存，刷新博客就能看到' : '已保存，广告已关闭（广告卡片内容保留）';
      hint.style.color = '';
    }
    snack('广告设置已保存');
  } catch (e) {
    if (hint) { hint.textContent = e.message; hint.style.color = 'var(--md-error, #b3261e)'; }
    snack(e.message);
  }
  if (btn) btn.disabled = false;
}
$('#adsSaveBtn')?.addEventListener('click', saveAds);
// 一改设置就把上次的「已保存 / 报错」提示清掉，避免误以为新改动已经保存
['input', 'change', 'click'].forEach((evt) => {
  $('#adsCard')?.addEventListener(evt, () => {
    const hint = $('#adsHint');
    if (hint && hint.textContent) { hint.textContent = ''; hint.style.color = ''; }
  });
});
$('#adsRotateSeconds')?.addEventListener('change', () => {
  adsState.rotate = Math.min(60, Math.max(3, Number($('#adsRotateSeconds').value) || 6));
  $('#adsRotateSeconds').value = String(adsState.rotate);
});

/* ---------- 防扒站 / 归档 / 日志保留 / 维护模式 ---------- */
let visitsRetentionHours = 48;
let maintenanceOn = false;
let maintenanceState = { enabled: false };
let archivePollTimer = 0;
let archivePollCount = 0;

function fmtRetention(hours) {
  const h = Math.max(1, Math.round(Number(hours) || 48));
  return h % 24 === 0 ? `${h / 24} 天` : `${h} 小时`;
}

function applyRetentionLabels(hours) {
  const span = `近 ${fmtRetention(hours)}`;
  if ($('#stMaliciousLbl')) $('#stMaliciousLbl').textContent = `${span} 恶意请求`;
  if ($('#kvVisitsLbl')) $('#kvVisitsLbl').textContent = `${span} 请求总量`;
}

function applyArchiveStatus(d) {
  if (!d) return;
  const target = d.archive_target !== undefined ? d.archive_target : d.target;
  const last = d.archive_last_at !== undefined ? d.archive_last_at : d.last_at;
  const result = d.archive_last_result !== undefined ? d.archive_last_result : d.last_result;
  const running = d.archive_running !== undefined ? d.archive_running : d.running;
  if ($('#archiveTarget')) $('#archiveTarget').textContent = target || '还没配置博客域名';
  if ($('#archiveLast')) $('#archiveLast').textContent = last ? fmtDateTime(last) : '还没同步过';
  if ($('#archiveLastResult')) $('#archiveLastResult').textContent = result || '';
  if ($('#archiveHint')) $('#archiveHint').textContent = running ? '正在提交，页面可以关掉…' : '';
  const btn = $('#archiveSyncBtn');
  if (btn) btn.disabled = !!running;
  if (running) scheduleArchivePoll();
}

function scheduleArchivePoll() {
  clearTimeout(archivePollTimer);
  if (archivePollCount++ > 60) {
    // 同步超过 3 分钟还在跑：停止轮询，但不能把按钮永久锁死
    const btn = $('#archiveSyncBtn');
    if (btn) btn.disabled = false;
    if ($('#archiveHint')) $('#archiveHint').textContent = '同步还在后台进行，可稍后点「刷新状态」查看';
    return;
  }
  archivePollTimer = setTimeout(async () => {
    try {
      applyArchiveStatus(await api('/api/admin/archive/status'));
    } catch (e) {
      // 状态轮询失败不能把「立即同步」永久锁住；用户可以手动刷新或再点一次
      const btn = $('#archiveSyncBtn');
      if (btn) btn.disabled = false;
      if ($('#archiveHint')) $('#archiveHint').textContent = '状态刷新失败：' + e.message;
    }
  }, 3000);
}

async function loadArchiveStatus() {
  clearTimeout(archivePollTimer);
  archivePollTimer = 0;
  archivePollCount = 0;
  try {
    applyArchiveStatus(await api('/api/admin/archive/status'));
  } catch (e) {
    if ($('#archiveHint')) $('#archiveHint').textContent = e.message;
    const btn = $('#archiveSyncBtn');
    if (btn) btn.disabled = false;
  }
}

async function saveSiteGuard() {
  const btn = $('#siteGuardSaveBtn');
  const hint = $('#siteGuardHint');
  const hours = Math.min(8760, Math.max(1, Math.round(Number($('#logRetentionHours').value) || 48)));
  const interval = Math.min(720, Math.max(1, Math.round(Number($('#archiveIntervalHours').value) || 24)));
  if (btn) btn.disabled = true;
  try {
    await api('/api/admin/settings', { method: 'PUT', body: {
      verify: false,
      antiscrape_enabled: !!$('#antiscrapeEnabled').checked,
      archive_enabled: !!$('#archiveEnabled').checked,
      archive_interval_hours: interval,
      log_retention_hours: hours,
    } });
    $('#logRetentionHours').value = String(hours);
    $('#archiveIntervalHours').value = String(interval);
    visitsRetentionHours = hours;
    applyRetentionLabels(hours);
    if (hint) { hint.textContent = '已保存'; hint.style.color = ''; }
    snack('防护设置已保存');
    await loadArchiveStatus();
  } catch (e) {
    if (hint) { hint.textContent = e.message; hint.style.color = 'var(--md-error, #b3261e)'; }
    snack(e.message);
  }
  if (btn) btn.disabled = false;
}
$('#siteGuardSaveBtn')?.addEventListener('click', saveSiteGuard);
$('#archiveRefreshBtn')?.addEventListener('click', loadArchiveStatus);
$('#archiveSyncBtn')?.addEventListener('click', async () => {
  const btn = $('#archiveSyncBtn');
  const hint = $('#archiveHint');
  if (btn) btn.disabled = true;
  try {
    await api('/api/admin/archive/sync', { method: 'POST', body: {} });
    if (hint) hint.textContent = '已开始提交，稍等一会儿看状态';
    archivePollCount = 0;
    scheduleArchivePoll();
  } catch (e) {
    if (hint) hint.textContent = e.message;
    snack(e.message);
    if (btn) btn.disabled = false;
  }
});

async function saveMaintenance() {
  const btn = $('#maintenanceSaveBtn');
  const hint = $('#maintenanceHint');
  const want = !!$('#maintenanceEnabled').checked;
  if (want && !maintenanceState.enabled) {
    const ok = await confirmDialog({
      title: '打开维护模式',
      bodyHTML: '打开后所有访客会立刻看到维护页，搜索引擎和互联网档案馆也一样；管理后台仍然可用。',
      confirmLabel: '现在打开',
    });
    if (!ok) { $('#maintenanceEnabled').checked = false; return; }
  }
  if (btn) btn.disabled = true;
  try {
    await api('/api/admin/settings', { method: 'PUT', body: {
      verify: false,
      maintenance_enabled: want,
      maintenance_message: ($('#maintenanceMessage').value || '').trim(),
    } });
    maintenanceState.enabled = want;
    if (hint) {
      hint.textContent = want ? '已打开，访客现在看到维护页' : '已关闭，博客恢复正常';
      hint.style.color = '';
    }
    snack(want ? '维护模式已打开' : '维护模式已关闭');
  } catch (e) {
    $('#maintenanceEnabled').checked = maintenanceState.enabled;
    if (hint) { hint.textContent = e.message; hint.style.color = 'var(--md-error, #b3261e)'; }
    snack(e.message);
  }
  if (btn) btn.disabled = false;
}
$('#maintenanceSaveBtn')?.addEventListener('click', saveMaintenance);

function updateAnnouncementCount() {
  const el = $('#announcementCount');
  const ta = $('#announcementText');
  if (el && ta) el.textContent = `${(ta.value || '').length} / 200`;
}
if ($('#announcementText')) $('#announcementText').addEventListener('input', updateAnnouncementCount);

async function saveAnnouncement() {
  const btn = $('#announcementSaveBtn');
  const hint = $('#announcementHint');
  const enabledEl = $('#announcementEnabled');
  const textEl = $('#announcementText');
  if (!btn || !enabledEl || !textEl) return;
  const enabled = !!enabledEl.checked;
  const text = (textEl.value || '').trim();
  const done = setButtonBusy(btn, '保存中…');
  try {
    if (enabled && !text) {
      snack('先写一句公告内容，再打开公开开关');
      textEl.focus();
      return;
    }
    await api('/api/admin/settings', {
      method: 'PUT',
      body: { verify: false, announcement_enabled: enabled, announcement_text: text },
    });
    if (hint) {
      hint.textContent = enabled ? '已公开，访客刷新首页即可看到' : '已关闭，访客首页不再显示';
      hint.style.color = '';
    }
    snack(enabled ? '公告已公开' : '公告已关闭');
  } catch (e) {
    if (hint) { hint.textContent = e.message; hint.style.color = 'var(--md-error, #b3261e)'; }
    snack(e.message);
  } finally { done(); }
}
$('#announcementSaveBtn')?.addEventListener('click', saveAnnouncement);

const ICP_NUMBER_RE = /^[京津冀晋蒙辽吉黑沪苏浙皖闽赣鲁豫鄂湘粤桂琼渝川贵云藏陕甘青宁新]ICP备(?:\d{8}|\d{10})号(?:-[1-9]\d{0,5})?$/;

async function saveIcp() {
  const btn = $('#icpSaveBtn');
  if (btn) btn.disabled = true;
  const hint = $('#icpHint');
  const number = ($('#icpNumber').value || '').trim();
  const enabled = !!$('#icpEnabled').checked;
  if (number && !ICP_NUMBER_RE.test(number)) {
    const msg = '备案号格式不对：省份简称 + ICP备 + 8 位或 10 位数字 + 号，可带 -序号（如 京ICP备2021000000号-1）';
    if (hint) { hint.textContent = msg; hint.style.color = 'var(--md-error, #b3261e)'; }
    snack(msg);
    if (btn) btn.disabled = false;
    return;
  }
  if (enabled && !number) {
    if (hint) { hint.textContent = '显示备案号前，请先填写备案号'; hint.style.color = 'var(--md-error, #b3261e)'; }
    snack('先填备案号再开启');
    if (btn) btn.disabled = false;
    return;
  }
  try {
    await api('/api/admin/settings', { method: 'PUT', body: {
      verify: false, icp_enabled: enabled, icp_number: number,
    } });
    if (hint) { hint.textContent = enabled ? '已保存，博客页脚会显示备案号' : '已关闭，页脚不再显示备案号'; hint.style.color = ''; }
    snack('备案信息已保存');
  } catch (e) {
    if (hint) { hint.textContent = e.message; hint.style.color = 'var(--md-error, #b3261e)'; }
    snack(e.message);
  }
  if (btn) btn.disabled = false;
}
$('#icpSaveBtn')?.addEventListener('click', saveIcp);

/* ---------- 跨域访问 ---------- */
let corsMode = 'whitelist';
function applyCors(s) {
  corsMode = s && s.cors_mode === 'blacklist' ? 'blacklist' : 'whitelist';
  if ($('#corsEnabled')) $('#corsEnabled').checked = !!(s && s.cors_enabled);
  if ($('#corsOrigins')) $('#corsOrigins').value = (s && s.cors_origins) || '';
  $$('#corsModeGroup .seg-btn').forEach((b) => {
    const on = b.dataset.corsMode === corsMode;
    b.classList.toggle('active', on);
    b.setAttribute('aria-checked', on ? 'true' : 'false');
  });
}
if ($('#corsModeGroup')) {
  $('#corsModeGroup').addEventListener('click', (e) => {
    const b = e.target.closest('[data-cors-mode]');
    if (!b) return;
    corsMode = b.dataset.corsMode;
    $$('#corsModeGroup .seg-btn').forEach((x) => {
      const on = x === b;
      x.classList.toggle('active', on);
      x.setAttribute('aria-checked', on ? 'true' : 'false');
    });
  });
}
if ($('#corsSaveBtn')) {
  $('#corsSaveBtn').addEventListener('click', async () => {
    const btn = $('#corsSaveBtn');
    const hint = $('#corsHint');
    btn.disabled = true;
    try {
      await api('/api/admin/settings', { method: 'PUT', body: {
        verify: false,
        cors_enabled: !!$('#corsEnabled').checked,
        cors_mode: corsMode,
        cors_origins: $('#corsOrigins').value,
      } });
      if (hint) { hint.textContent = $('#corsEnabled').checked ? '已保存，设置立即生效' : '已关闭跨域'; hint.style.color = ''; }
      snack('跨域设置已保存');
    } catch (e) {
      if (hint) { hint.textContent = e.message; hint.style.color = 'var(--md-error, #b3261e)'; }
      snack(e.message);
    }
    btn.disabled = false;
  });
}

/* ---------- 导出前台（Cloudflare Pages） ---------- */
async function loadFrontendInfo() {
  const baseEl = $('#feApiBase');
  if (!baseEl) return;
  try {
    const info = await api('/api/admin/site/frontend/info');
    baseEl.textContent = info.api_base || '（未设置域名，将使用当前访问地址）';
    $('#feFileCount').textContent = info.files + ' 个文件（含 index.html / _headers / _redirects）';
  } catch (e) {
    baseEl.textContent = '读取失败：' + e.message;
  }
}
if ($('#frontendExportBtn')) {
  $('#frontendExportBtn').addEventListener('click', async () => {
    const btn = $('#frontendExportBtn');
    const hint = $('#frontendHint');
    btn.disabled = true;
    if (hint) { hint.textContent = '正在打包…'; hint.style.color = ''; }
    let url = '';
    try {
      const res = await fetch('/api/admin/site/frontend.zip', { credentials: 'same-origin' });
      if (!res.ok) {
        let msg = '下载失败（' + res.status + '）';
        try { const j = await res.json(); if (j && j.detail) msg = j.detail; } catch (e) { /* 非 JSON 响应 */ }
        throw new Error(msg);
      }
      const blob = await res.blob();
      url = URL.createObjectURL(blob);
      const a = document.createElement('a');
      a.href = url;
      a.download = 'myblog-frontend.zip';
      document.body.appendChild(a);
      a.click();
      a.remove();
      if (hint) hint.textContent = '已开始下载';
    } catch (e) {
      if (hint) { hint.textContent = e.message; hint.style.color = 'var(--md-error, #b3261e)'; }
      snack(e.message);
    } finally {
      if (url) setTimeout(() => URL.revokeObjectURL(url), 4000);
      btn.disabled = false;
    }
  });
}

/* ---------- 登录设备 / 最近登录 ---------- */
function deviceLabel(ua) {
  const s = String(ua || '');
  const browser = /Edg\//.test(s) ? 'Edge' : /Chrome\//.test(s) ? 'Chrome' : /Firefox\//.test(s) ? 'Firefox'
    : /Safari\//.test(s) ? 'Safari' : /curl|python|httpx/i.test(s) ? '脚本 / 命令行' : '未知浏览器';
  const os = /Android/.test(s) ? 'Android' : /iPhone|iPad|iOS/.test(s) ? 'iOS'
    : /Windows/.test(s) ? 'Windows' : /Mac OS X/.test(s) ? 'macOS' : /Linux/.test(s) ? 'Linux' : '';
  return os ? `${browser} · ${os}` : browser;
}

async function loadSessions() {
  const box = $('#sessionsList');
  if (!box) return;
  try {
    const d = await api('/api/admin/sessions');
    const items = d.items || [];
    if (!items.length) { box.innerHTML = '<p class="field-hint" style="margin:0">没有其它会话。</p>'; return; }
    box.innerHTML = items.map((it) => `
      <div class="session-row${it.current ? ' current' : ''}">
        <div class="session-main">
          <b>${esc(deviceLabel(it.ua))}${it.current ? '<span class="chip primary" style="margin-left:6px">当前设备</span>' : ''}</b>
          <span class="field-hint">${esc(it.ip || '未知 IP')} · 登录于 ${esc(String(it.created_at).replace('T', ' ').slice(0, 16))} · 到期 ${esc(String(it.expires_at).replace('T', ' ').slice(0, 10))}</span>
        </div>
        ${it.current ? '' : `<button class="btn btn-text btn-sm" data-session-revoke="${it.id}" type="button">下线</button>`}
      </div>`).join('');
  } catch (e) {
    box.innerHTML = `<p class="field-hint" style="margin:0">${esc(e.message)}</p>`;
  }
}
$('#sessionsList')?.addEventListener('click', async (e) => {
  const btn = e.target.closest('[data-session-revoke]');
  if (!btn) return;
  const ok = await confirmDialog({ title: '下线这台设备', bodyHTML: '该设备会立即退出登录，确定？', confirmLabel: '下线', danger: true });
  if (!ok) return;
  try {
    await api(`/api/admin/sessions/${btn.dataset.sessionRevoke}`, { method: 'DELETE' });
    snack('已下线');
    loadSessions();
  } catch (err) { snack(err.message); }
});
$('#sessionsRefreshBtn')?.addEventListener('click', loadSessions);
$('#sessionsRevokeOthersBtn')?.addEventListener('click', async () => {
  const ok = await confirmDialog({
    title: '下线其它所有设备',
    bodyHTML: '除了当前浏览器，其它设备上的后台会话都会被清除（它们需要重新登录），确定？',
    confirmLabel: '全部下线', danger: true,
  });
  if (!ok) return;
  try {
    const r = await api('/api/admin/sessions/revoke-others', { method: 'POST' });
    snack(`已下线 ${r.removed} 个会话`);
    loadSessions();
  } catch (e) { snack(e.message); }
});

async function loadAudit() {
  const box = $('#auditList');
  if (!box) return;
  try {
    const d = await api('/api/admin/security/audit?limit=15');
    const items = d.items || [];
    if (!items.length) { box.innerHTML = '<p class="field-hint" style="margin:0">还没有登录记录。</p>'; return; }
    box.innerHTML = items.map((it) => `
      <div class="audit-row ${it.ok ? 'ok' : 'bad'}">
        <span class="dot ${it.ok ? 'ok' : 'bad'}"></span>
        <div class="audit-main">
          <b>${it.ok ? '登录成功' : '登录失败'} · ${esc(it.username || '(空用户名)')}</b>
          <span class="field-hint">${esc(String(it.ts).replace('T', ' ').slice(0, 19))} · ${esc(it.ip || '未知 IP')}${it.reason ? ' · ' + esc(it.reason) : ''}</span>
        </div>
      </div>`).join('');
  } catch (e) {
    box.innerHTML = `<p class="field-hint" style="margin:0">${esc(e.message)}</p>`;
  }
}

/* ---------- Cloudflare 源站证书（Origin CA） ---------- */
let lastOriginCert = null;

function originTlsSelected() {
  return ['siteBlogTlsMode', 'siteAdminTlsMode'].some((id) => ($(`#${id}`) || {}).value === 'origin');
}

function renderOriginCert(info) {
  const box = $('#siteOriginCertBox');
  if (!box) return;
  lastOriginCert = info || null;
  box.hidden = !originTlsSelected();
  const st = $('#siteOriginCertStatus');
  if (!st) return;
  if (info && info.set) {
    const days = Number(info.days_left);
    const expiring = Number.isFinite(days) && days <= 14;
    const names = (info.names || []).join(', ') || '（证书里没写域名）';
    let text = `已上传：${esc(names)} · 有效到 ${esc(info.not_after || '?')}`;
    if (Number.isFinite(days)) text += `（剩 ${days} 天${expiring ? '，⚠️ 快到期了' : ''}）`;
    if (info.error) text += ` · 解析异常：${esc(info.error)}`;
    st.innerHTML = text;
    st.style.color = expiring ? 'var(--md-error, #b3261e)' : '';
  } else {
    st.textContent = '还没有上传证书（任一域名选 ④ 时必须上传，否则保存会被拦下）';
    st.style.color = '';
  }
}

['siteBlogTlsMode', 'siteAdminTlsMode'].forEach((id) => {
  if ($(`#${id}`)) $(`#${id}`).addEventListener('change', () => {
    renderOriginCert(lastOriginCert);
    updatePortHint(id.startsWith('siteBlog') ? 'siteBlog' : 'siteAdmin');
  });
});

['siteBlogHttpPort', 'siteBlogHttpsPort', 'siteAdminHttpPort', 'siteAdminHttpsPort'].forEach((id) => {
  const el = $(`#${id}`);
  if (!el) return;
  el.addEventListener('input', () => updatePortHint(id.startsWith('siteBlog') ? 'siteBlog' : 'siteAdmin'));
});

// 站点输入变化时同步 Cloudflare 卡片的绑定摘要；不用只靠用户切到那张卡片才发现值过期
['siteBlogHost', 'siteBlogCfSsl', 'siteBlogCfHttps',
 'siteAdminHost', 'siteAdminCfSsl', 'siteAdminCfHttps'].forEach((id) => {
  const el = $(`#${id}`);
  if (!el) return;
  el.addEventListener('input', cfBindSummary);
  el.addEventListener('change', cfBindSummary);
});
[['siteBlogCfProxy', 'siteBlog'], ['siteAdminCfProxy', 'siteAdmin']].forEach(([proxyId, prefix]) => {
  const el = $(`#${proxyId}`);
  if (!el) return;
  el.addEventListener('change', () => { syncDomainCfControls(prefix); cfBindSummary(); });
});

if ($('#siteOriginCertFile')) {
  $('#siteOriginCertFile').addEventListener('change', async (e) => {
    const file = e.target.files && e.target.files[0];
    if (!file) return;
    try { $('#siteOriginCertPem').value = (await readTextFile(file)).trim(); snack('已读入证书文件'); }
    catch (err) { snack('读取证书文件失败'); }
    e.target.value = '';
  });
}
if ($('#siteOriginKeyFile')) {
  $('#siteOriginKeyFile').addEventListener('change', async (e) => {
    const file = e.target.files && e.target.files[0];
    if (!file) return;
    try { $('#siteOriginCertKeyPem').value = (await readTextFile(file)).trim(); snack('已读入私钥文件'); }
    catch (err) { snack('读取私钥文件失败'); }
    e.target.value = '';
  });
}

if ($('#siteOriginCertSave')) {
  $('#siteOriginCertSave').addEventListener('click', async () => {
    const cert = ($('#siteOriginCertPem').value || '').trim();
    const key = ($('#siteOriginCertKeyPem').value || '').trim();
    const hint = $('#siteOriginCertHint');
    if (!cert || !key) { snack('证书和私钥都要粘贴（或选文件）'); return; }
    if (!/-----BEGIN CERTIFICATE-----/.test(cert)) { snack('证书里找不到 BEGIN CERTIFICATE 头'); return; }
    if (!/-----BEGIN [A-Z ]*PRIVATE KEY-----/.test(key)) { snack('私钥里找不到 BEGIN ... PRIVATE KEY 头'); return; }
    const btn = $('#siteOriginCertSave');
    btn.disabled = true;
    try {
      const r = await api('/api/admin/site/origin-cert', { method: 'POST', body: { cert, key }, timeout: 20000 });
      renderOriginCert(r.cert);
      $('#siteOriginCertPem').value = '';
      $('#siteOriginCertKeyPem').value = '';
      if (hint) hint.textContent = '证书已保存到服务器（私钥 0600）；点上面「保存并应用」让它生效。';
      snack('证书已保存');
    } catch (e) {
      if (hint) hint.textContent = e.message;
      snack(e.message);
    }
    btn.disabled = false;
  });
}

if ($('#siteOriginCertClear')) {
  $('#siteOriginCertClear').addEventListener('click', async () => {
    const ok = await confirmDialog({
      title: '清除源站证书',
      bodyHTML: '会删掉服务器上的证书和私钥；如果当前模式还是 ④，保存时会被拦下（需要重新上传或换模式）。',
      confirmLabel: '清除',
      danger: true,
    });
    if (!ok) return;
    try {
      const r = await api('/api/admin/site/origin-cert', { method: 'DELETE' });
      renderOriginCert(r.cert);
      snack(r.detail || '已清除');
    } catch (e) { snack(e.message); }
  });
}

/* ---------- Cloudflare 小黄云绑定 ---------- */
let lastCfStatus = null;

function renderCfStatus(data) {
  lastCfStatus = data || null;
  const hint = $('#cfTokenHint');
  if (hint) {
    if (!data.token_set) hint.textContent = '还没有保存 Token。';
    else if (data.token_ok) hint.textContent = `Token 有效（${data.token_masked}），可以读取 / 修改 DNS 了。`;
    else hint.textContent = `已保存 Token（${data.token_masked}）${data.error ? '：' + data.error : '，还没有验证成功。'}`;
  }
  const box = $('#cfStatusBox');
  if (!box) return;
  if (!data.hosts || !data.hosts.length) { box.hidden = true; return; }
  box.hidden = false;
  const rows = data.hosts.map((h) => {
    const zone = h.zone ? `${h.zone.name}（SSL：${h.zone.ssl || '?'}，Always HTTPS：${h.zone.always_use_https || '?'}）` : '没匹配到 Zone';
    return `<div class="site-check ${h.ok ? 'ok' : 'bad'}"><b>${h.ok ? '✓' : '✕'} ${esc(h.host)}</b><span>${esc(zone)}<br>${esc(h.detail || '')}</span></div>`;
  }).join('');
  const conflicts = (data.conflicts || []).map((c) =>
    `<div class="site-check bad"><b>⚠️ Zone ${esc(c.zone)}：${esc(c.field)} 冲突</b><span>${esc(c.detail)}</span></div>`
  ).join('');
  const scopeLabels = (data.scope || []).map((k) => ((data.domains || []).find((d) => d.key === k) || {}).label).filter(Boolean);
  const scopeNote = data.token_ok && scopeLabels.length === 1 ? `（只检测${scopeLabels[0]}）` : '';
  box.innerHTML = `<div class="site-test-head ${data.token_ok ? 'ok' : 'bad'}">${data.token_ok ? 'Cloudflare 连接正常' + scopeNote : esc(data.error || 'Token 不可用')}</div>` + rows + conflicts;
}

async function loadCfTokenState() {
  if (!$('#cfTokenHint')) return;
  try {
    const r = await api('/api/admin/cf/token');
    if ($('#cfTokenHint')) $('#cfTokenHint').textContent = r.token_set
      ? `已保存 Token（${r.token_masked}），可以点「读取 Cloudflare 状态」看当前 DNS。`
      : '还没有保存 Token。';
  } catch (e) { /* 忽略 */ }
}

if ($('#cfTokenSaveBtn')) {
  $('#cfTokenSaveBtn').addEventListener('click', async () => {
    const input = $('#cfTokenInput');
    const token = (input.value || '').trim();
    if (!token) { snack('先粘贴 Cloudflare API Token'); return; }
    const btn = $('#cfTokenSaveBtn');
    btn.disabled = true;
    try {
      const r = await api('/api/admin/cf/token', { method: 'PUT', body: { token, verify: true }, timeout: 25000 });
      input.value = '';
      $('#cfTokenHint').textContent = `Token 已验证并保存（${r.token_masked}）。`;
      snack('Token 已保存');
      await loadCfStatus(true);
    } catch (e) { snack(e.message); }
    btn.disabled = false;
  });
}

if ($('#cfTokenClearBtn')) {
  $('#cfTokenClearBtn').addEventListener('click', async () => {
    const ok = await confirmDialog({
      title: '清除 Cloudflare Token',
      bodyHTML: '只是删掉本机保存的 Token，不会动 Cloudflare 上的任何 DNS 记录或设置。',
      confirmLabel: '清除', danger: true,
    });
    if (!ok) return;
    try {
      await api('/api/admin/cf/token', { method: 'DELETE' });
      $('#cfTokenHint').textContent = '还没有保存 Token。';
      const box = $('#cfStatusBox'); if (box) box.hidden = true;
      snack('已清除');
    } catch (e) { snack(e.message); }
  });
}

async function loadCfStatus(force, keys) {
  const box = $('#cfStatusBox');
  if (box && !force) { box.hidden = false; box.innerHTML = '<div class="site-test-head">正在读取 Cloudflare…</div>'; }
  const key = keys && keys.length === 1 ? keys[0] : '';
  const url = '/api/admin/cf/status' + (key ? `?key=${encodeURIComponent(key)}` : '');
  try {
    const r = await api(url, { timeout: 45000 });
    renderCfStatus(r);
    return r;
  } catch (e) {
    if (box) { box.hidden = false; box.innerHTML = `<div class="site-test-head bad">${esc(e.message)}</div>`; }
    snack(e.message);
  }
}

if ($('#cfStatusBtn')) {
  $('#cfStatusBtn').addEventListener('click', async () => {
    const btn = $('#cfStatusBtn');
    btn.disabled = true;
    const r = await loadCfStatus(true);
    if (r && r.token_ok) snack('已读取 Cloudflare 状态');
    btn.disabled = false;
  });
}

if ($('#cfIpBtn')) {
  $('#cfIpBtn').addEventListener('click', async () => {
    const btn = $('#cfIpBtn');
    btn.disabled = true;
    try {
      const r = await api('/api/admin/cf/ip', { timeout: 20000 });
      if (r.ip) { $('#cfTarget').value = r.ip; snack(`公网 IP：${r.ip}`); }
      else snack(r.detail || '探测不到公网 IP');
    } catch (e) { snack(e.message); }
    btn.disabled = false;
  });
}

if ($('#cfBindBtn')) {
  $('#cfBindBtn').addEventListener('click', async () => {
    const target = ($('#cfTarget').value || '').trim();
    const specs = [];
    for (const { prefix, bind } of SITE_DOMAINS) {
      if (!$(`#${bind}`) || !$(`#${bind}`).checked) continue;
      const d = siteDomainFromForm(prefix);
      if (!d.host) {
        snack('勾选的入口还没填域名，先在「站点与访问」里填好');
        return;
      }
      specs.push({
        host: d.host,
        proxied: d.cf_proxy,
        ssl_mode: d.cf_ssl_mode,
        always_https: d.cf_always_https,
      });
    }
    if (!specs.length) { snack('至少勾选一个要绑定的域名'); return; }
    const rows = specs.map((s) => {
      const bits = [`小黄云：<b>${s.proxied ? '打开（橙云）' : '关闭（灰云）'}</b>`];
      bits.push(`SSL：<b>${s.ssl_mode ? esc(s.ssl_mode) : '不改'}</b>`);
      bits.push(`Always HTTPS：<b>${s.always_https === true ? '开启' : s.always_https === false ? '关闭' : '不改'}</b>`);
      return `<b>${esc(s.host)}</b> · ${bits.join(' · ')}`;
    });
    const ok = await confirmDialog({
      title: '绑定 Cloudflare 域名',
      bodyHTML: `目标：<b>${esc(target || '自动探测本机公网 IP')}</b><br><br>` + rows.join('<br>') +
        '<br><br>会创建 / 更新勾选主机名的 A / AAAA / CNAME 记录，<b>其它记录不受影响</b>。确定继续？',
      confirmLabel: '开始绑定',
    });
    if (!ok) return;
    const btn = $('#cfBindBtn');
    btn.disabled = true;
    try {
      const r = await api('/api/admin/cf/bind', { method: 'POST', body: { target, hosts: specs }, timeout: 60000 });
      const lines = (r.hosts || []).map((h) => `${h.ok ? '✓' : '✕'} ${h.host} → ${h.zone || '?'}：${h.detail}`);
      (r.zones || []).forEach((z) => {
        const bits = [];
        if (z.ssl) bits.push(`SSL=${z.ssl}`);
        if (z.always_use_https) bits.push(`AlwaysHTTPS=${z.always_use_https}`);
        if (bits.length) lines.push(`Zone ${z.name}：${bits.join('、')}`);
        if (z.ssl_error) lines.push(`Zone ${z.name} SSL 设置失败：${z.ssl_error}`);
        if (z.always_use_https_error) lines.push(`Zone ${z.name} Always HTTPS 设置失败：${z.always_use_https_error}`);
      });
      (r.conflicts || []).forEach((c) => lines.push(`⚠️ Zone ${c.zone} ${c.field} 冲突：${c.detail}`));
      const hint = $('#cfBindHint');
      if (hint) hint.textContent = lines.join(' ｜ ');
      snack(r.ok ? '绑定完成，DNS 生效通常几十秒' : '部分域名 / 设置没成功，看下面的结果');
      await loadCfStatus(true);
    } catch (e) {
      const hint = $('#cfBindHint');
      if (hint) hint.textContent = e.message;
      snack(e.message);
    }
    btn.disabled = false;
  });
}

/* ---------- 检测 Cloudflare 当前设置，并询问是否套用到面板 ---------- */
const CF_SSL_VALUES = new Set(['off', 'flexible', 'full', 'strict']);

function cfOriginPortFor(host, zone) {
  const rules = (zone && zone.origin_rules) || [];
  // 只认「整条规则就是这个域名」的简单写法；带路径 / 组合条件的不自动套用，避免误改端口。
  const exact = /^\s*\(?\s*http\.host\s+eq\s+"([^"]+)"\s*\)?\s*$/i;
  for (let i = rules.length - 1; i >= 0; i -= 1) {
    const m = exact.exec(String(rules[i].expression || ''));
    if (m && m[1].toLowerCase() === host.toLowerCase()) return Number(rules[i].port) || null;
  }
  return null;
}

function cfDetectPlan(data) {
  const scope = Array.isArray(data.scope) ? data.scope.filter(Boolean) : [];
  return SITE_DOMAINS.filter(({ key }) => !scope.length || scope.includes(key)).map(({ key, prefix, label }) => {
    const saved = (data.domains || []).find((d) => d.key === key) || {};
    const host = (saved.host || '').trim();
    const formHost = (siteDomainFromForm(prefix).host || '').trim();
    const entry = host ? (data.hosts || []).find((h) => h.host === host) || null : null;
    const zone = entry && entry.zone ? entry.zone : null;
    const ssl = zone && CF_SSL_VALUES.has(zone.ssl) ? zone.ssl : '';
    const always = zone && (zone.always_use_https === 'on' || zone.always_use_https === 'off')
      ? zone.always_use_https : '';
    return {
      key, prefix, label, host, formHost, entry, zone,
      mismatch: !!host && formHost !== host,
      proxied: entry && typeof entry.proxied === 'boolean' ? entry.proxied : null,
      ssl, always,
      originPort: host ? cfOriginPortFor(host, zone) : null,
      originRuleCount: zone && Array.isArray(zone.origin_rules) ? zone.origin_rules.length : 0,
      originError: zone && zone.origin_rules_error ? zone.origin_rules_error : '',
      settingsError: zone && zone.settings_error ? zone.settings_error : '',
      detail: entry && entry.detail ? entry.detail : '',
    };
  });
}

function cfPlanChanges(p) {
  if (!p.host || p.mismatch) return [];
  const cur = siteDomainFromForm(p.prefix);
  const out = [];
  if (p.proxied !== null && cur.cf_proxy !== p.proxied) out.push('小黄云');
  if (p.ssl && cur.cf_ssl_mode !== p.ssl) out.push('SSL');
  if (p.always && cur.cf_always_https !== (p.always === 'on')) out.push('Always HTTPS');
  const activePort = cur.tls_mode === 'off' ? cur.http_port : cur.https_port;
  if (p.originPort && activePort !== p.originPort) out.push(`回源端口 ${p.originPort}`);
  return out;
}

function cfDetectRow(p) {
  const proxyBad = p.proxied === null;
  const sslBad = !p.ssl;
  const alwaysBad = !p.always;
  const proxyText = p.proxied === null ? '未找到 DNS 记录' : p.proxied ? '橙云（开）' : '灰云（关）';
  const sslText = p.ssl || (p.settingsError ? '读不到' : '未知');
  const alwaysText = p.always === 'on' ? '开启' : p.always === 'off' ? '关闭' : (p.settingsError ? '读不到' : '未知');
  let bits = [
    `<span class="cf-detect-bit ${proxyBad ? 'bad' : ''}">小黄云：${esc(proxyText)}</span>`,
    `<span class="cf-detect-bit ${sslBad ? 'bad' : ''}">SSL：${esc(sslText)}</span>`,
    `<span class="cf-detect-bit ${alwaysBad ? 'bad' : ''}">Always HTTPS：${esc(alwaysText)}</span>`,
  ].join('');
  let note = '';
  if (p.originPort) {
    bits += `<span class="cf-detect-bit">回源端口：${p.originPort}（Origin Rules）</span>`;
  }
  if (p.mismatch) note += `<div class="cf-detect-note">⚠️ 卡片里现在是「${esc(p.formHost || '空')}」，和已保存的「${esc(p.host)}」不一致；先保存域名再套用。</div>`;
  else if (!p.entry) note += '<div class="cf-detect-note">Cloudflare 上还没找到这个域名的 A / AAAA / CNAME 记录。</div>';
  if (p.settingsError) note += `<div class="cf-detect-note">Zone 设置读取失败：${esc(p.settingsError)}</div>`;
  if (!p.originPort && p.originRuleCount) {
    note += `<div class="cf-detect-note">这个 Zone 有 ${p.originRuleCount} 条 Origin Rules，但没有匹配这个域名的「http.host eq "域名"」单域名规则，回源端口未自动套用；需要的话请手动填。</div>`;
  }
  if (p.originError) note += `<div class="cf-detect-note">Origin Rules 读取失败：${esc(p.originError)}（需要 Token 额外给 Zone Rulesets:Read；不影响其它设置）</div>`;
  if (!note && p.detail) note = `<div class="cf-detect-note">${esc(p.detail)}</div>`;
  return `<div class="cf-detect-row"><b>${esc(p.label)} · ${esc(p.host || '还没保存域名')}</b>` +
    `<div class="cf-detect-bits">${bits}</div>${note}</div>`;
}

function applyCfPlan(plan) {
  let changed = 0;
  plan.forEach((p) => {
    if (!p.host || p.mismatch) return;
    if (p.proxied !== null) $(`#${p.prefix}CfProxy`).checked = p.proxied;
    if (p.ssl) $(`#${p.prefix}CfSsl`).value = p.ssl;
    if (p.always) $(`#${p.prefix}CfHttps`).value = p.always;
    if (p.originPort) {
      const tls = ($(`#${p.prefix}TlsMode`) || {}).value || 'auto';
      const portInput = $(`#${p.prefix}${tls === 'off' ? 'HttpPort' : 'HttpsPort'}`);
      if (portInput) portInput.value = p.originPort;
    }
    syncDomainCfControls(p.prefix);
    changed += 1;
  });
  cfBindSummary();
  if (changed) snack('已套用到面板；检查后点「保存并应用」');
}

async function detectCfSettingsAndAsk(keys = [], trigger = null) {
  const btn = trigger || $('#cfAdoptBtn');
  if (btn) btn.disabled = true;
  try {
    const key = keys && keys.length === 1 ? keys[0] : '';
    const url = '/api/admin/cf/status' + (key ? `?key=${encodeURIComponent(key)}` : '');
    const data = await api(url, { timeout: 45000 });
    renderCfStatus(data);
    if (!data.token_ok) {
      snack(data.error || 'Cloudflare Token 不可用，先在上面保存并验证 Token');
      return;
    }
    const plan = cfDetectPlan(data);
    if (!plan.some((p) => p.host)) {
      snack(key ? '这个入口还没保存域名，先在卡片里填好并保存再来检测'
        : '先在「站点与访问」里填好两个域名并保存，再来检测');
      return;
    }
    const rows = plan.map(cfDetectRow).join('');
    const scopeLabel = key
      ? (((data.domains || []).find((d) => d.key === key) || {}).label || '')
      : '';
    const changes = plan.reduce((n, p) => n + cfPlanChanges(p).length, 0);
    const hasMismatch = plan.some((p) => p.mismatch);
    const usable = plan.some((p) => p.host && !p.mismatch &&
      (p.proxied !== null || p.ssl || p.always || p.originPort));
    const intro = '<div style="margin-bottom:2px">下面是 Cloudflare 现在<b>实际生效</b>的设置。套用只会改上面两张卡的「小黄云 / CF SSL / Always HTTPS / 检测到的回源端口」，不会自动保存，也不会改 TLS 模式。回源端口只自动识别 <code>http.host eq "域名"</code> 这种单域名规则。</div>';
    const body = `${intro}<div class="cf-detect-list">${rows}</div>` +
      '<div class="cf-detect-note">保存时如果 CF SSL 和源站 TLS 对不上（例如 CF 是 Flexible 但源站是 HTTPS），面板仍会拦下并提示改哪一边。</div>';
    if (!changes) {
      if (hasMismatch) {
        showInfoDialog('先保存域名再检测', `${body}<div style="margin-top:10px"><b>卡片里的域名和已保存的不一致，先点「保存并应用」保存域名，再回来检测。</b></div>`);
      } else if (!usable) {
        showInfoDialog('没有可套用的设置', `${body}<div style="margin-top:10px"><b>没有读到可以套用的 Cloudflare 设置；先确认 DNS 记录和 Token 权限。</b></div>`);
      } else {
        showInfoDialog('Cloudflare 设置已对齐', `${body}<div style="margin-top:10px"><b>面板里的值和 Cloudflare 当前值一致，不需要套用。</b></div>`);
      }
      return;
    }
    const ok = await confirmDialog({
      title: scopeLabel ? `检测到${scopeLabel}的 Cloudflare 设置` : '检测到 Cloudflare 设置',
      bodyHTML: body,
      confirmLabel: '套用到面板',
    });
    if (ok) applyCfPlan(plan);
  } catch (e) {
    snack(e.message);
  } finally {
    if (btn) btn.disabled = false;
  }
}

function askCfDetectScope() {
  optionPickerDialog({
    title: '检测哪里的 Cloudflare 设置？',
    note: '两个入口可以分别套小黄云。只检测一个入口时，另一个域名的慢请求 / 错误不会影响结果。',
    value: '',
    options: [
      { value: '', label: '两个入口都检测', hint: '一次读取访客入口和管理员入口的橙云 / SSL / Origin Rules' },
      { value: 'blog', label: '只检测访客入口', hint: '博客前台域名，适合只给访客页套小黄云的情况' },
      { value: 'admin', label: '只检测管理员入口', hint: '后台域名，和访客入口互不影响' },
    ],
    onPick: (picked) => detectCfSettingsAndAsk(picked ? [picked] : []),
  });
}

if ($('#cfAdoptBtn')) {
  $('#cfAdoptBtn').addEventListener('click', askCfDetectScope);
}
$$('[data-cf-detect]').forEach((btn) => {
  btn.addEventListener('click', () => detectCfSettingsAndAsk([btn.dataset.cfDetect], btn));
});

loadCfTokenState();

/* ---------- 备份与数据：导出 / 导入 / 恢复默认设置 ---------- */
$('#backupDownloadBtn').addEventListener('click', () => { window.location.href = '/api/admin/backup/download'; });
$('#backupTgBtn').addEventListener('click', async () => {
  try {
    const r = await api('/api/admin/backup', { method: 'POST' });
    snack(`已发送备份到 TG（${fmtBytes(r.bytes)}）`);
    renderBackupMeta({ tg_backup_at: new Date().toISOString().replace('Z', ''), tg_backup_name: r.filename });
    loadSettings();
  } catch (e) { snack(e.message); }
});

function renderBackupMeta(s) {
  const el = $('#backupMeta');
  if (!el) return;
  if (s && s.tg_backup_at) {
    el.textContent = `最近一次发送到 TG：${s.tg_backup_at.replace('T', ' ')} UTC${s.tg_backup_name ? ' · ' + s.tg_backup_name : ''}`;
  } else {
    el.textContent = '还没有向 TG 发送过备份';
  }
}

if ($('#importFile')) {
  $('#importFile').addEventListener('change', async (e) => {
    const file = e.target.files && e.target.files[0];
    e.target.value = '';
    if (!file) return;
    if (!/json$/i.test(file.name)) { snack('请选择 .json 备份文件'); return; }
    const ok = await confirmDialog({
      title: '导入整站备份',
      bodyHTML: '导入会覆盖当前的文章、媒体索引、封禁和统计（管理员账号与密码不受影响）。导入前会自动快照当前数据库。',
      confirmLabel: '继续导入',
    });
    if (!ok) return;
    const hint = $('#importHint');
    const btn = $('#importFile');
    try {
      if (btn) btn.disabled = true;
      if (hint) hint.textContent = '正在导入…';
      const fd = new FormData();
      fd.append('file', file, file.name);
      const r = await api('/api/admin/import?confirm=1', { method: 'POST', body: fd, timeout: 120000 });
      snack(`导入完成：${r.posts} 篇文章、${r.media} 个媒体、${r.blocks} 条封禁；快照 ${r.snapshot}`);
      if (hint) hint.textContent = `导入完成，已恢复 ${r.posts} 篇文章。旧数据快照：${r.snapshot}`;
      loadDashboard();
      loadSettings(true);
    } catch (err) {
      if (hint) hint.textContent = '导入失败：' + err.message;
      snack(err.message);
    } finally {
      if (btn) btn.disabled = false;
    }
  });
}

/* ---------- 只导入 / 导出「设置」JSON ---------- */
function readTextFile(file) {
  if (file && typeof file.text === 'function') return file.text();
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(String(reader.result || ''));
    reader.onerror = () => reject(reader.error || new Error('读取文件失败'));
    reader.readAsText(file);
  });
}

if ($('#settingsExportBtn')) {
  $('#settingsExportBtn').addEventListener('click', () => { window.location.href = '/api/admin/settings/export'; });
}

if ($('#settingsImportFile')) {
  $('#settingsImportFile').addEventListener('change', async (e) => {
    const file = e.target.files && e.target.files[0];
    e.target.value = '';
    if (!file) return;
    if (!/json$/i.test(file.name)) { snack('请选择 .json 文件'); return; }
    if (file.size > 1024 * 1024) { snack('设置文件不要超过 1MB'); return; }
    let doc = null;
    let text = '';
    try { text = await readTextFile(file); } catch (err) { snack('读取文件失败'); return; }
    try { doc = JSON.parse(text); } catch (err) { snack('文件不是有效的 JSON'); return; }
    if (!doc || typeof doc !== 'object' || !doc.settings || typeof doc.settings !== 'object' || Array.isArray(doc.settings)) {
      snack('这个文件里没有 settings，无法导入'); return;
    }
    if (doc.format && !['myblog-settings', 'myblog-backup'].includes(doc.format)) {
      snack('不是本站导出的设置文件（format 不认识）'); return;
    }
    const count = Object.keys(doc.settings).length;
    const isBackup = doc.format === 'myblog-backup';
    const ok = await confirmDialog({
      title: '导入设置',
      bodyHTML: `文件：<b>${esc(file.name)}</b><br>包含 <b>${count}</b> 项设置` +
        (isBackup ? '<br><br>这是整站备份文件，只会导入其中的<b>设置部分</b>，文章、媒体、账号都不会动。' : '') +
        '<br><br>会用文件里的值<b>覆盖同名设置</b>；文章、账号、媒体不受影响。确定导入？',
      confirmLabel: '导入设置',
    });
    if (!ok) return;
    const hint = $('#settingsIoHint');
    try {
      if (hint) hint.textContent = '正在导入设置…';
      const fd = new FormData();
      fd.append('file', file, file.name);
      const r = await api('/api/admin/settings/import?confirm=1', { method: 'POST', body: fd, timeout: 30000 });
      snack(`设置已导入：${r.count} 项${r.skipped && r.skipped.length ? '（跳过 ' + r.skipped.length + ' 项）' : ''}`);
      if (hint) {
        hint.textContent = `导入完成：应用 ${r.count} 项` +
          (r.skipped && r.skipped.length ? `，跳过 ${r.skipped.length} 项（${r.skipped.slice(0, 6).join('、')}${r.skipped.length > 6 ? '…' : ''}）` : '') +
          (r.note ? `。${r.note}` : '');
      }
      loadSettings(true);
      loadDashboard();
    } catch (err) {
      if (hint) hint.textContent = '导入失败：' + err.message;
      snack(err.message);
    }
  });
}

if ($('#importTgBtn')) {
  $('#importTgBtn').addEventListener('click', async () => {
    const ok = await confirmDialog({
      title: '从 Telegram 恢复备份',
      bodyHTML: '会覆盖当前文章、媒体索引、封禁和统计；导入前会自动快照当前数据库。',
      confirmLabel: '继续恢复',
    });
    if (!ok) return;
    const btn = $('#importTgBtn');
    btn.disabled = true;
    try {
      const r = await api('/api/admin/import/tg?confirm=1', { method: 'POST', body: {} , timeout: 120000 });
      snack(`已从 TG 恢复：${r.posts} 篇文章、${r.media} 个媒体；快照 ${r.snapshot}`);
      loadDashboard();
      loadSettings(true);
    } catch (e) { snack(e.message); }
    btn.disabled = false;
  });
}

if ($('#resetBtn')) {
  $('#resetBtn').addEventListener('click', async () => {
    const scopeEl = document.querySelector('input[name="resetScope"]:checked');
    const scope = scopeEl ? scopeEl.value : 'appearance';
    const names = { appearance: '外观与资料', security: '安全与验证', all: '全部设置' };
    const ok = await confirmDialog({
      title: '恢复默认设置',
      bodyHTML: `恢复「<b>${esc(names[scope] || scope)}</b>」的默认值？不会动管理员账号、文章、媒体与封禁记录。`,
      confirmLabel: '恢复默认',
      danger: true,
    });
    if (!ok) return;
    const btn = $('#resetBtn');
    btn.disabled = true;
    try {
      const r = await api('/api/admin/settings/reset', { method: 'POST', body: { scope, confirm: true } });
      snack(`已恢复默认（清理 ${r.cleared.length} 项）`);
      loadSettings(true);
    } catch (e) { snack(e.message); }
    btn.disabled = false;
  });
}

/* ---------- 启动：状态机 ---------- */
hydrateIcons(document);
if (theme && theme.init) theme.init();
/* ---------- 加载卡片：进度条 / 阶段 / 排查日志 ---------- */
const bootT0 = Date.now();
const bootTimerEl = $('#bootElapsed');
/* 启动计时器只服务于加载卡片：进入后台或没有计时元素时就自己停掉，
   不会在页面开着的时候一直空转。 */
const bootTick = setInterval(() => {
  if (bootSessionDone || !bootTimerEl) { clearInterval(bootTick); return; }
  const s = (Date.now() - bootT0) / 1000;
  if (s >= 3) bootTimerEl.textContent = '已等待 ' + s.toFixed(1) + ' 秒…';
}, 400);
const bootLog = (() => {
  const pre = $('#bootLogPre');
  const lines = [];
  const push = (level, msg) => {
    const line = `[+${((Date.now() - bootT0) / 1000).toFixed(1)}s] [${level}] ${msg}`;
    lines.push(line);
    if (pre) { pre.textContent = lines.join('\n'); pre.scrollTop = pre.scrollHeight; }
  };
  push('info', '环境: ' + navigator.userAgent);
  push('info', '地址: ' + location.href);
  return {
    info: (m) => push('info', m),
    ok:   (m) => push('ok', m),
    err:  (m) => push('error', m),
    text: () => lines.join('\n'),
  };
})();
function setBootPhase(phase, pct) {
  const p = $('#bootPhase');
  if (p) p.textContent = phase;
  const bar = $('#bootProgressBar');
  const wrap = $('#bootProgress');
  if (bar) bar.style.width = pct + '%';
  if (wrap) wrap.setAttribute('aria-valuenow', String(pct));
}
function showBootError(title, detail) {
  // 启动失败时加载卡片不再需要计时；不主动停掉的话 400ms 的 interval 会一直跑。
  clearInterval(bootTick);
  const box = $('#bootErrorBox');
  if (box) box.hidden = false;
  const t = $('#bootErrorTitle'); if (t) t.textContent = title;
  const m = $('#bootErrorMsg'); if (m) m.textContent = detail;
  setBootPhase('加载失败', 100);
  if (bootTimerEl) bootTimerEl.textContent = '';
}
$('#bootLogCopyBtn').addEventListener('click', async () => {
  try {
    await navigator.clipboard.writeText(bootLog.text());
    snack('排查日志已复制，直接粘贴发给管理员即可');
  } catch (e) { snack('复制失败，请手动选择复制'); }
});
// 看门狗：无论什么原因卡死，加载卡片最终都会变成错误卡片，绝不无限转圈
setTimeout(() => {
  if (!bootSessionDone && !$('#viewLoading').hidden && $('#bootErrorBox').hidden) {
    bootLog.err('看门狗触发：10 秒内服务器无响应');
    showBootError('加载超时', '服务器 10 秒内没有响应。展开「排查日志」可以看到卡在哪一步。');
  }
}, 10000);
(async function boot() {
  try {
    setBootPhase('正在连接服务器…', 15);
    bootLog.info('→ GET /api/admin/status');
    const s = await api('/api/admin/status');
    bootLog.ok(`← /api/admin/status 响应：setup_done=${s.setup_done} version=${s.version || '?'} fts=${s.fts_mode || '?'}`);
    applySiteBrand(s.site_title);
    const setupTokenField = $('#setupTokenField');
    const setupTokenInput = $('#setupToken');
    if (setupTokenField && setupTokenInput) {
      setupTokenField.hidden = !s.setup_token_required;
      setupTokenInput.required = !!s.setup_token_required;
    }
    // “查看博客首页”：管理域名访问时跳到博客域名（否则就地 /）
    const btn = $('#viewBlogBtn');
    if (btn && s.blog_host) {
      const scheme = (location.protocol === 'https:' || s.blog_host.endsWith('nip.io') || !s.blog_host.includes('local')) ? 'https' : 'http';
      btn.href = location.host === s.blog_host ? '/' : `${scheme}://${s.blog_host}/`;
    }
    if (!s.setup_done) { bootLog.info('系统未初始化 → 进入首次设置'); enterSetup(); return; }
    setBootPhase('正在验证登录态…', 55);
    bootLog.info('→ GET /api/admin/me');
    setBootPhase('正在读取账号信息…', 75);
    const user = await api('/api/admin/me');
    bootLog.ok('← /api/admin/me 响应：' + user.username + '（' + (ROLE_LABELS[user.role] || user.role) + '）');
    setBootPhase('正在进入后台…', 95);
    enterApp(user);
    bootLog.ok('后台已进入');
  } catch (e) {
    bootLog.err('✗ ' + (e && e.message ? e.message : String(e)));
    if (e && e.status === 401) {
      // api() 内部已切到登录页——此处只记日志，不再覆盖
      return;
    }
    showBootError('加载失败', (e && e.message ? e.message : String(e)) + '。展开「排查日志」可复制完整信息。');
  }
})();
$('#bootRetryBtn').addEventListener('click', () => location.reload());
/* ---------- 国家地图（世界地图 + 国家排行） ---------- */
const GEO_SHADES = ['#EFE6FD', '#D9C6F5', '#BEA3EA', '#9677D6', '#6D4AAE'];
const GEO_EMPTY = '#ECE9EE';
let worldSvgCache = null;

/* 地图缩放：transform 只改视觉，不改布局；缩放范围 1x–6x。 */
const GEO_MIN_SCALE = 1;
const GEO_MAX_SCALE = 6;
const geoView = { scale: 1, x: 0, y: 0 };
const geoPointers = new Map();
let geoGesture = null;
let geoResetTimer = 0;

function geoBoxEl() {
  return $('#geoMapBox');
}

function geoViewportEl() {
  return $('#geoMapViewport');
}

function geoClampView() {
  const box = geoBoxEl();
  if (!box) return;
  geoView.scale = Math.min(GEO_MAX_SCALE, Math.max(GEO_MIN_SCALE, Number(geoView.scale) || 1));
  const maxX = Math.max(0, box.clientWidth * (geoView.scale - 1));
  const maxY = Math.max(0, box.clientHeight * (geoView.scale - 1));
  geoView.x = Math.min(0, Math.max(-maxX, Number(geoView.x) || 0));
  geoView.y = Math.min(0, Math.max(-maxY, Number(geoView.y) || 0));
}

function geoApplyView(animate) {
  const box = geoBoxEl();
  const svg = box && box.querySelector('svg');
  if (!svg) return;
  geoClampView();
  const card = $('.geo-map-card');
  if (card) {
    clearTimeout(geoResetTimer);
    if (animate) {
      card.classList.add('is-resetting');
      void svg.getBoundingClientRect(); // 先应用 transition，再改 transform
    } else {
      card.classList.remove('is-resetting');
    }
  }
  svg.style.transform = `translate(${geoView.x}px, ${geoView.y}px) scale(${geoView.scale})`;
  const viewport = geoViewportEl();
  if (viewport) viewport.classList.toggle('is-zoomed', geoView.scale > 1.001);
  const resetBtn = $('#geoZoomReset');
  if (resetBtn) resetBtn.hidden = geoView.scale <= 1.001;
  if (animate && card) {
    geoResetTimer = setTimeout(() => card.classList.remove('is-resetting'), 320);
  }
}

function geoResetView(animate) {
  geoView.scale = 1;
  geoView.x = 0;
  geoView.y = 0;
  geoGesture = null;
  geoPointers.clear();
  const viewport = geoViewportEl();
  if (viewport) viewport.classList.remove('is-panning');
  geoApplyView(!!animate);
}

function geoZoomAt(clientX, clientY, factor) {
  const box = geoBoxEl();
  if (!box || !Number.isFinite(factor) || factor <= 0) return;
  const rect = box.getBoundingClientRect();
  if (!rect.width || !rect.height) return;
  const oldScale = geoView.scale;
  const nextScale = Math.min(GEO_MAX_SCALE, Math.max(GEO_MIN_SCALE, oldScale * factor));
  if (Math.abs(nextScale - oldScale) < 0.0001) return;
  const px = clientX - rect.left;
  const py = clientY - rect.top;
  const ratio = nextScale / oldScale;
  // 让鼠标指针下的那个点保持不动
  geoView.x = px - (px - geoView.x) * ratio;
  geoView.y = py - (py - geoView.y) * ratio;
  geoView.scale = nextScale;
  geoApplyView(false);
}

function geoPointerPair() {
  const pts = Array.from(geoPointers.values());
  return pts.length >= 2 ? [pts[0], pts[1]] : null;
}

function geoStartGesture() {
  const pair = geoPointerPair();
  const box = geoBoxEl();
  if (!box) { geoGesture = null; return; }
  if (pair) {
    const rect = box.getBoundingClientRect();
    const cx = (pair[0].x + pair[1].x) / 2 - rect.left;
    const cy = (pair[0].y + pair[1].y) / 2 - rect.top;
    geoGesture = {
      mode: 'pinch',
      dist: Math.max(1, Math.hypot(pair[0].x - pair[1].x, pair[0].y - pair[1].y)),
      scale: geoView.scale,
      x: geoView.x,
      y: geoView.y,
      anchorX: cx,
      anchorY: cy,
    };
  } else {
    const p = Array.from(geoPointers.values())[0];
    geoGesture = p ? {
      mode: 'pan',
      id: p.id,
      startX: p.x,
      startY: p.y,
      baseX: geoView.x,
      baseY: geoView.y,
    } : null;
  }
}

function geoWheel(ev) {
  const box = geoBoxEl();
  if (!box || !box.querySelector('svg')) return;
  ev.preventDefault();
  const delta = ev.deltaMode === 1 ? ev.deltaY * 16
    : ev.deltaMode === 2 ? ev.deltaY * Math.max(1, box.clientHeight)
    : ev.deltaY;
  const factor = Math.min(1.8, Math.max(0.55, Math.exp(-delta * 0.0015)));
  geoZoomAt(ev.clientX, ev.clientY, factor);
}

function geoPointerDown(ev) {
  if (ev.pointerType === 'mouse' && ev.button !== 0) return;
  const box = geoBoxEl();
  if (!box) return;
  const tip = $('#geoTooltip');
  if (tip) tip.hidden = true;
  geoPointers.set(ev.pointerId, { id: ev.pointerId, x: ev.clientX, y: ev.clientY });
  try { box.setPointerCapture(ev.pointerId); } catch (e) { /* 旧浏览器没有指针捕获 */ }
  geoStartGesture();
  const viewport = geoViewportEl();
  if (viewport && geoGesture && geoGesture.mode === 'pan') viewport.classList.add('is-panning');
}

function geoPointerMove(ev) {
  const p = geoPointers.get(ev.pointerId);
  if (!p) return;
  p.x = ev.clientX;
  p.y = ev.clientY;
  if (!geoGesture) return;
  if (geoGesture.mode === 'pinch') {
    const pair = geoPointerPair();
    const box = geoBoxEl();
    if (!pair || !box) return;
    const rect = box.getBoundingClientRect();
    const dist = Math.max(1, Math.hypot(pair[0].x - pair[1].x, pair[0].y - pair[1].y));
    const nextScale = Math.min(GEO_MAX_SCALE, Math.max(GEO_MIN_SCALE, geoGesture.scale * (dist / geoGesture.dist)));
    const cx = (pair[0].x + pair[1].x) / 2 - rect.left;
    const cy = (pair[0].y + pair[1].y) / 2 - rect.top;
    const mapX = (geoGesture.anchorX - geoGesture.x) / geoGesture.scale;
    const mapY = (geoGesture.anchorY - geoGesture.y) / geoGesture.scale;
    geoView.scale = nextScale;
    geoView.x = cx - mapX * nextScale;
    geoView.y = cy - mapY * nextScale;
    geoApplyView(false);
  } else if (geoGesture.mode === 'pan' && geoGesture.id === ev.pointerId) {
    geoView.x = geoGesture.baseX + (p.x - geoGesture.startX);
    geoView.y = geoGesture.baseY + (p.y - geoGesture.startY);
    geoApplyView(false);
  }
}

function geoPointerEnd(ev) {
  const box = geoBoxEl();
  geoPointers.delete(ev.pointerId);
  if (box) {
    try { box.releasePointerCapture(ev.pointerId); } catch (e) { /* 已经释放 */ }
  }
  if (geoPointers.size) {
    geoStartGesture();
  } else {
    geoGesture = null;
    const viewport = geoViewportEl();
    if (viewport) viewport.classList.remove('is-panning');
  }
}

function geoHover(ev) {
  const tip = $('#geoTooltip');
  const card = $('.geo-map-card');
  const box = geoBoxEl();
  if (!tip) return;
  const path = ev.target && ev.target.closest ? ev.target.closest('path') : null;
  if (!path || !box || !box.contains(path) || !card) { tip.hidden = true; return; }
  const code = path.dataset.cc || '';
  const req = Number(path.dataset.requests || 0);
  const mal = Number(path.dataset.malicious || 0);
  const totals = geoHover.totals || { requests: 0 };
  const share = totals.requests > 0 ? ((req / totals.requests) * 100).toFixed(1) : '0.0';
  tip.textContent = `${geoFlag(code)} ${geoName(code)} · ${fmtNum(req)} 次请求 · 恶意 ${fmtNum(mal)} · 占比 ${share}%`;
  tip.hidden = false;
  const rect = card.getBoundingClientRect();
  tip.style.left = (ev.clientX - rect.left + 12) + 'px';
  tip.style.top = (ev.clientY - rect.top + 12) + 'px';
}
geoHover.totals = { requests: 0 };

function initGeoZoom() {
  const box = geoBoxEl();
  if (!box) return;
  // 悬停提示用事件委托：地图 SVG 每次刷新都会重建，若给几百个 path
  // 各加一对 mousemove/mouseleave，每次切到「国家」页都会叠加几百个监听器，
  // 是后台最容易积累的内存泄漏之一。
  box.addEventListener('mousemove', geoHover);
  box.addEventListener('mouseleave', () => { const tip = $('#geoTooltip'); if (tip) tip.hidden = true; });
  box.addEventListener('wheel', geoWheel, { passive: false });
  box.addEventListener('pointerdown', geoPointerDown);
  box.addEventListener('pointermove', geoPointerMove);
  box.addEventListener('pointerup', geoPointerEnd);
  box.addEventListener('pointercancel', geoPointerEnd);
  box.addEventListener('lostpointercapture', geoPointerEnd);
  box.addEventListener('dblclick', () => geoResetView(true));
  const resetBtn = $('#geoZoomReset');
  if (resetBtn) resetBtn.addEventListener('click', () => geoResetView(true));
  window.addEventListener('resize', () => geoApplyView(false));
}
initGeoZoom();

function geoBucket(v, max) {
  if (!v || max <= 0) return -1;
  const t = Math.log(v + 1) / Math.log(max + 1);
  return Math.min(GEO_SHADES.length - 1, Math.floor(t * GEO_SHADES.length));
}

let geoLoadSeq = 0;
async function loadGeo(force) {
  const box = $('#geoMapBox');
  if (!box) return;
  const seq = ++geoLoadSeq;
  try {
    if (!worldSvgCache) {
      const res = await fetch('/static/shared/world.svg', { cache: 'force-cache' });
      if (!res.ok) throw new Error('地图资源加载失败（HTTP ' + res.status + '）');
      worldSvgCache = await res.text();
    }
    if (seq !== geoLoadSeq) return;
    if (force || !box.querySelector('svg')) {
      box.innerHTML = worldSvgCache;
      geoResetView(false);
    }
    const d = await api('/api/admin/visits/geo');
    if (seq !== geoLoadSeq) return;
    renderGeo(d);
    geoLoaded = true;
  } catch (e) {
    if (seq === geoLoadSeq) snack(e.message || '国家地图加载失败');
  }
}

function renderGeo(d) {
  const items = (d && d.items) || [];
  const totals = (d && d.totals) || { requests: 0, malicious: 0, countries: 0 };
  $('#geoTotalCountries').textContent = `${fmtNum(totals.countries)} 个国家/地区`;
  $('#geoTotalRequests').textContent = `${fmtNum(totals.requests)} 次请求`;
  $('#geoTotalMalicious').textContent = `${fmtNum(totals.malicious)} 次恶意`;

  const byCode = new Map(items.map(i => [String(i.cc).toUpperCase(), i]));
  const max = items.reduce((m, i) => Math.max(m, i.requests || 0), 0);

  // 着色：路径 id 即 ISO alpha-2 小写
  const svg = $('#geoMapBox svg');
  if (svg) {
    svg.querySelectorAll('path').forEach(p => {
      const code = (p.id || '').toUpperCase();
      const it = byCode.get(code);
      const bucket = it ? geoBucket(it.requests, max) : -1;
      p.style.fill = bucket >= 0 ? GEO_SHADES[bucket] : GEO_EMPTY;
      p.dataset.cc = code;
      p.dataset.requests = it ? String(it.requests) : '0';
      p.dataset.malicious = it ? String(it.malicious || 0) : '0';
    });
  }

  // 悬停提示由 initGeoZoom 的事件委托统一处理，这里只更新占比基数。
  geoHover.totals = totals;
  const tip = $('#geoTooltip');
  if (tip) tip.hidden = true;

  // 排行榜 Top 8 + 其他
  const rank = $('#geoRank');
  if (!items.length) {
    rank.innerHTML = '<div class="geo-empty">暂无国家统计。访客日志写入后，后台会先识别 IP 出境国家（同一 IP 只识别一次），识别完成后这里会出现排行。</div>';
    return;
  }
  const sorted = [...items].sort((a, b) => (b.requests || 0) - (a.requests || 0));
  const top = sorted.slice(0, 8);
  const rest = sorted.slice(8);
  const restReq = rest.reduce((s, i) => s + (i.requests || 0), 0);
  const restMal = rest.reduce((s, i) => s + (i.malicious || 0), 0);
  const rows = top.map((it, idx) => {
    const code = String(it.cc).toUpperCase();
    const pct = max > 0 ? Math.round((it.requests / max) * 100) : 0;
    return `<div class="geo-rank-row">
      <span class="geo-rank-idx">${idx + 1}</span>
      <span class="geo-rank-flag">${geoFlag(code)}</span>
      <span class="geo-rank-name" title="${esc(geoName(code))}">${esc(geoName(code))}</span>
      <span class="geo-rank-bar"><span style="width:${pct}%"></span></span>
      <span class="geo-rank-num mono">${fmtNum(it.requests)}</span>
    </div>`;
  });
  if (rest.length) {
    rows.push(`<div class="geo-rank-row geo-rank-rest">
      <span class="geo-rank-idx">…</span>
      <span class="geo-rank-flag">🌐</span>
      <span class="geo-rank-name">其余 ${rest.length} 个国家/地区${restMal > 0 ? `（恶意 ${fmtNum(restMal)}）` : ''}</span>
      <span class="geo-rank-bar"><span style="width:${max > 0 ? Math.round((restReq / max) * 100) : 0}%"></span></span>
      <span class="geo-rank-num mono">${fmtNum(restReq)}</span>
    </div>`);
  }
  rank.innerHTML = rows.join('');
}
$('#geoRefreshBtn')?.addEventListener('click', () => loadGeo(true));
/* ---------- 安全密钥（Passkey / WebAuthn） ---------- */
const passkeySupported = !!(window.PublicKeyCredential && navigator.credentials &&
  typeof navigator.credentials.create === 'function' && typeof navigator.credentials.get === 'function');
if (!passkeySupported) {
  const b = $('#passkeyLoginBtn'); if (b) b.hidden = true;
  const card = $('#passkeyCard'); if (card) card.hidden = true;
  const rb = $('#passkeyResetBtn'); if (rb) rb.hidden = true;
} else {
  const hint = $('#passkeyHint'); if (hint) hint.hidden = false;
}
function b64urlToBuf(str) {
  const pad = '='.repeat((4 - (str.length % 4)) % 4);
  const bin = atob(str.replace(/-/g, '+').replace(/_/g, '/') + pad);
  const buf = new ArrayBuffer(bin.length);
  const view = new Uint8Array(buf);
  for (let i = 0; i < bin.length; i++) view[i] = bin.charCodeAt(i);
  return buf;
}
function bufToB64url(buf) {
  const bytes = new Uint8Array(buf);
  let s = '';
  for (let i = 0; i < bytes.length; i++) s += String.fromCharCode(bytes[i]);
  return btoa(s).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '');
}
function passkeyCreateOptions(o) {
  const out = Object.assign({}, o);
  out.challenge = b64urlToBuf(o.challenge);
  out.user = Object.assign({}, o.user, { id: b64urlToBuf(o.user.id) });
  if (Array.isArray(o.excludeCredentials)) {
    out.excludeCredentials = o.excludeCredentials.map(c => Object.assign({}, c, { id: b64urlToBuf(c.id) }));
  }
  return out;
}
function passkeyGetOptions(o) {
  const out = Object.assign({}, o);
  out.challenge = b64urlToBuf(o.challenge);
  if (Array.isArray(o.allowCredentials)) {
    out.allowCredentials = o.allowCredentials.map(c => Object.assign({}, c, { id: b64urlToBuf(c.id) }));
  }
  return out;
}
function passkeyCredentialToJSON(cred) {
  const r = cred.response;
  const json = { id: cred.id, rawId: bufToB64url(cred.rawId), type: cred.type, response: {} };
  if (r.attestationObject) {
    json.response.attestationObject = bufToB64url(r.attestationObject);
    json.response.clientDataJSON = bufToB64url(r.clientDataJSON);
    try { json.response.transports = typeof r.getTransports === 'function' ? r.getTransports() : []; }
    catch (_) { json.response.transports = []; }
  } else {
    json.response.authenticatorData = bufToB64url(r.authenticatorData);
    json.response.clientDataJSON = bufToB64url(r.clientDataJSON);
    json.response.signature = bufToB64url(r.signature);
    if (r.userHandle) json.response.userHandle = bufToB64url(r.userHandle);
  }
  return json;
}

$('#passkeyLoginBtn').addEventListener('click', async () => {
  if (!passkeySupported) { snack('此浏览器不支持安全密钥'); return; }
  const btn = $('#passkeyLoginBtn');
  btn.disabled = true;
  try {
    const opts = await api('/api/admin/passkeys/login/begin', { method: 'POST', body: {} });
    const cred = await navigator.credentials.get({ publicKey: passkeyGetOptions(opts) });
    if (!cred) throw new Error('未选择安全密钥');
    const r = await api('/api/admin/passkeys/login/finish', {
      method: 'POST',
      body: { credential: passkeyCredentialToJSON(cred), remember: !!$('#rememberMe').checked },
    });
    snack(`欢迎回来，${r.username}`);
    enterApp(r);
  } catch (e) {
    if (e && e.name === 'NotAllowedError') snack('已取消安全密钥验证');
    else snack(e && e.message ? e.message : '安全密钥登录失败');
  } finally {
    btn.disabled = false;
  }
});

async function loadPasskeys() {
  const list = $('#passkeyList');
  const empty = $('#passkeyEmpty');
  if (!list) return;
  try {
    const d = await api('/api/admin/passkeys');
    const items = d.items || [];
    empty.hidden = items.length > 0;
    list.innerHTML = items.map(p => `
      <div class="passkey-item" data-id="${p.id}">
        <div class="passkey-item-icon">${icon('key', 'sm')}</div>
        <div class="passkey-item-body">
          <b>${esc(p.label || '安全密钥')}</b>
          <small>注册于 ${esc(fmtDateTime(p.created_at))}${p.last_used_at ? ' · 最近使用 ' + esc(fmtDateTime(p.last_used_at)) : ''}</small>
        </div>
        <button class="icon-btn small danger" data-pk-del aria-label="删除">${icon('trash', 'sm')}</button>
      </div>`).join('');
  } catch (e) { /* 列表加载失败不阻塞设置页 */ }
}
$('#passkeyList')?.addEventListener('click', async (ev) => {
  const btn = ev.target.closest('[data-pk-del]');
  if (!btn) return;
  const id = btn.closest('.passkey-item').dataset.id;
  const ok = await confirmDialog({ title: '删除安全密钥', bodyHTML: '删除后该密钥将无法用于登录和重置密码。确定？', confirmLabel: '删除', danger: true });
  if (!ok) return;
  try { await api(`/api/admin/passkeys/${id}`, { method: 'DELETE' }); snack('已删除'); loadPasskeys(); }
  catch (err) { snack(err.message); }
});
$('#passkeyAddBtn')?.addEventListener('click', async () => {
  if (!passkeySupported) { snack('此浏览器不支持安全密钥'); return; }
  const btn = $('#passkeyAddBtn');
  btn.disabled = true;
  try {
    const label = $('#passkeyLabel').value.trim();
    const opts = await api('/api/admin/passkeys/register/begin', { method: 'POST', body: {} });
    const cred = await navigator.credentials.create({ publicKey: passkeyCreateOptions(opts) });
    if (!cred) throw new Error('未完成注册');
    await api('/api/admin/passkeys/register/finish', { method: 'POST', body: { credential: passkeyCredentialToJSON(cred), label } });
    snack('安全密钥已添加');
    $('#passkeyLabel').value = '';
    loadPasskeys();
  } catch (e) {
    if (e && e.name === 'NotAllowedError') snack('已取消或被系统拒绝');
    else snack(e && e.message ? e.message : '添加安全密钥失败');
  } finally {
    btn.disabled = false;
  }
});
$('#passkeyResetBtn')?.addEventListener('click', async () => {
  if (!passkeySupported) { snack('此浏览器不支持安全密钥'); return; }
  const box = openDialog(`
    <h2>用安全密钥重置密码</h2>
    <div style="font-size:13px;color:var(--md-on-surface-variant);line-height:1.9;margin-bottom:12px">
      <b style="color:var(--md-on-surface)">不需要旧密码</b>：先用你的安全密钥验证身份，再直接设置新密码。<br>其他设备 / 浏览器会被退出，当前会话保留。
    </div>
    <div class="field" style="margin-bottom:10px">
      <label for="pkNewPass">新密码（至少 8 位）</label>
      <div class="field-box"><input id="pkNewPass" type="password" autocomplete="new-password" placeholder="请输入新密码" minlength="8"></div>
    </div>
    <div class="field" style="margin-bottom:4px">
      <label for="pkNewPass2">再输入一次新密码</label>
      <div class="field-box"><input id="pkNewPass2" type="password" autocomplete="new-password" placeholder="请再输入一次" minlength="8"></div>
    </div>
    <div class="dialog-actions">
      <button class="btn btn-text" id="pkResetCancel">取消</button>
      <button class="btn btn-filled" id="pkResetGo">${icon('key', 'sm')}验证并重置</button>
    </div>`);
  box.querySelector('#pkResetCancel').addEventListener('click', () => closeDialog(null));
  box.querySelector('#pkResetGo').addEventListener('click', async () => {
    const p1 = box.querySelector('#pkNewPass').value;
    const p2 = box.querySelector('#pkNewPass2').value;
    if (p1.length < 8) { snack('新密码至少 8 位'); return; }
    if (p1 !== p2) { snack('两次输入的密码不一致'); return; }
    const goBtn = box.querySelector('#pkResetGo');
    goBtn.disabled = true;
    try {
      const opts = await api('/api/admin/passkeys/password/begin', { method: 'POST', body: {} });
      const cred = await navigator.credentials.get({ publicKey: passkeyGetOptions(opts) });
      if (!cred) throw new Error('未完成验证');
      await api('/api/admin/passkeys/password/finish', { method: 'POST', body: { credential: passkeyCredentialToJSON(cred), new_password: p1 } });
      closeDialog(true);
      snack('密码已重置，其他设备已退出');
    } catch (e) {
      if (e && e.name === 'NotAllowedError') snack('已取消安全密钥验证');
      else snack(e && e.message ? e.message : '重置失败');
      goBtn.disabled = false;
    }
  });
});

/* ============================================================
   设置 · 网络与代理（Telegram 代理 / 可选 Xray）
   ============================================================ */
const netState = { proxyMask: '', xray: null };

function verNewer(a, b) {
  const pa = String(a || '').replace(/^v/i, '').split(/[.\-+]/).map((x) => parseInt(x, 10) || 0);
  const pb = String(b || '').replace(/^v/i, '').split(/[.\-+]/).map((x) => parseInt(x, 10) || 0);
  for (let i = 0; i < Math.max(pa.length, pb.length); i++) {
    const x = pa[i] || 0, y = pb[i] || 0;
    if (x !== y) return x > y;
  }
  return false;
}

function netInputUrl() {
  const v = ($('#tgProxyUrl')?.value || '').trim();
  return v === netState.proxyMask ? '' : v; // 密码打码的回显不算修改
}

function renderXrayStatus(st) {
  netState.xray = st;
  const box = $('#xrayStatusText');
  if (!box) return;
  if (!st.installed) {
    box.className = 'xray-status';
    box.textContent = '状态：未安装（默认不安装，不占磁盘、不联网）';
  } else if (st.running) {
    box.className = 'xray-status on';
    box.textContent = `状态：运行中 · 版本 ${st.version || '未知'} · SOCKS 127.0.0.1:${st.socks_port} · HTTP 127.0.0.1:${st.http_port}`;
  } else {
    box.className = 'xray-status';
    box.textContent = `状态：已安装 ${st.version || ''}，当前未运行${st.node ? ` · 已导入节点 ${st.node.protocol} ${st.node.host}:${st.node.port}` : ' · 还没导入节点'}`;
  }
  // 安装 / 更新 / 卸载会运行外部二进制，后端只允许账号管理员操作；
  // 副管理员仍可用「启动 / 停止 / 导入节点」，但不应看到会 403 的按钮。
  const canManageXray = myCaps.has('accounts');
  $('#xrayInstallBox').hidden = !!st.installed || !canManageXray;
  $('#xrayNodeBox').hidden = !st.installed;
  const latestHint = st.latest ? `当前官方最新：v${st.latest}` : '当前官方最新：安装时取 GitHub latest（也可以填镜像地址）';
  if ($('#xrayLatestHint')) $('#xrayLatestHint').textContent = latestHint;
  if (st.installed && $('#xrayVersionText')) {
    const ver = st.version ? 'v' + st.version : '版本未知';
    const canUpdate = !!(st.latest && (st.update_available || verNewer(st.latest, st.version)));
    const tail = st.latest
      ? (canUpdate ? ` · 可更新到 v${st.latest}` : ` · 已是最新（v${st.latest}）`)
      : '';
    $('#xrayVersionText').textContent = `版本：${ver}${tail}`;
  }
  if ($('#xrayUpdateBtn')) {
    const btn = $('#xrayUpdateBtn');
    btn.hidden = !canManageXray;
    btn.disabled = !st.installed || !canManageXray;
    btn.title = st.latest ? `重新下载官方 latest（v${st.latest}）` : '重新下载官方 latest';
  }
  if ($('#xrayUninstallBtn')) $('#xrayUninstallBtn').hidden = !canManageXray;
  if (st.installed) {
    if (st.node && st.node.protocol) {
      const extra = [st.node.transport, st.node.security].filter(Boolean).join(' · ');
      $('#xrayNodeHint').textContent = `当前节点：${st.node.name || ''} ${st.node.protocol}${extra ? '（' + extra + '）' : ''} ${st.node.host}:${st.node.port}${st.tg_uses_xray ? ' · Telegram 正在走它' : ''}`;
    } else {
      $('#xrayNodeHint').textContent = '已安装，把一条节点链接贴到上面即可生成配置。';
    }
    if (st.socks_port) $('#xraySocksPort').value = st.socks_port;
    if (st.http_port) $('#xrayHttpPort').value = st.http_port;
    const logBox = $('#xrayLogBox');
    if (st.log) { logBox.hidden = false; logBox.textContent = st.log; }
  }
}

async function loadNet() {
  if (!$('#netCard')) return;
  try {
    const [p, st] = await Promise.all([api('/api/admin/net/proxy'), api('/api/admin/xray/status')]);
    netState.proxyMask = p.proxy_set ? p.proxy_masked : '';
    $('#tgProxyUrl').value = netState.proxyMask;
    $('#tgProxyUrl').placeholder = p.proxy_set ? '已保存；要修改请重新输入完整地址' : 'socks5h://127.0.0.1:10808 或 http://user:pass@host:port';
    $('#tgProxyHint').textContent = p.proxy_set
      ? `已保存：${p.proxy_masked}（密码已打码；要改请重新输入完整地址）`
      : '尚未设置（直连）';
    if (!$('#xrayDownloadUrl').value) $('#xrayDownloadUrl').value = p.xray_download_url || '';
    renderXrayStatus(st);
  } catch (e) { snack(e.message); }
}

async function netAction(btn, fn) {
  const old = btn ? btn.disabled : null;
  if (btn) btn.disabled = true;
  try { await fn(); } catch (e) { snack(e.message); } finally { if (btn) btn.disabled = old; }
}

if ($('#tgProxySaveBtn')) {
  $('#tgProxySaveBtn').addEventListener('click', () => netAction($('#tgProxySaveBtn'), async () => {
    const raw = ($('#tgProxyUrl').value || '').trim();
    const url = raw === netState.proxyMask ? null : raw;
    if (url === null) { snack('地址没有变化；要改密码请重新输入完整的代理地址'); return; }
    const r = await api('/api/admin/net/proxy', { method: 'PUT', body: { url } });
    snack(r.proxy_set ? '代理已保存，建议点「测试代理」确认能连上' : '已恢复直连');
    await loadNet();
  }));
}

if ($('#tgProxyClear')) {
  $('#tgProxyClear').addEventListener('click', () => netAction($('#tgProxyClear'), async () => {
    const ok = await confirmDialog({
      title: '恢复直连',
      bodyHTML: '清空后，Telegram 请求会直接连 <b>api.telegram.org</b>（和没设代理时一样）。确定？',
      confirmLabel: '清空代理',
    });
    if (!ok) return;
    await api('/api/admin/net/proxy', { method: 'PUT', body: { url: '' } });
    snack('已恢复直连');
    await loadNet();
  }));
}

if ($('#tgProxyTestBtn')) {
  $('#tgProxyTestBtn').addEventListener('click', () => netAction($('#tgProxyTestBtn'), async () => {
    const url = netInputUrl();
    snack(url ? '正在通过代理连接 Telegram…' : '正在测试已保存的代理…');
    const r = await api('/api/admin/net/proxy/test', { method: 'POST', body: { url: url || null }, timeout: 45000 });
    if (r.ok) snack(`代理可用：Bot @${r.bot_username || ''}${r.bot_name ? '（' + r.bot_name + '）' : ''}`);
    else snack(r.detail || '代理测试失败');
  }));
}

if ($('#tgProxyUseXrayBtn')) {
  $('#tgProxyUseXrayBtn').addEventListener('click', () => netAction($('#tgProxyUseXrayBtn'), async () => {
    const r = await api('/api/admin/net/proxy/use-xray', { method: 'POST', body: {} });
    snack(r.running ? 'Telegram 已指向本机 Xray 的 SOCKS 入站' : '已填入本机 Xray 地址；Xray 还没运行，记得点「启动」');
    await loadNet();
  }));
}

if ($('#xrayInstallBtn')) {
  $('#xrayInstallBtn').addEventListener('click', () => netAction($('#xrayInstallBtn'), async () => {
    if (!$('#xrayAgree').checked) { snack('请先勾选免责声明'); return; }
    const url = ($('#xrayDownloadUrl').value || '').trim();
    snack('正在下载 Xray（几十 MB，可能要一两分钟）…');
    const r = await api('/api/admin/xray/install', { method: 'POST', body: { url, agree: true }, timeout: 180000 });
    snack(`Xray 安装完成${r.version ? '：' + r.version : ''}，接着导入节点吧`);
    await loadNet();
  }));
}

if ($('#xrayImportBtn')) {
  $('#xrayImportBtn').addEventListener('click', () => netAction($('#xrayImportBtn'), async () => {
    const link = ($('#xrayNodeLink').value || '').trim();
    if (!link) { snack('请先粘贴节点链接'); return; }
    const socks = Number($('#xraySocksPort').value || 10808);
    const http = Number($('#xrayHttpPort').value || 10809);
    const r = await api('/api/admin/xray/node', { method: 'POST', body: { link, socks_port: socks, http_port: http }, timeout: 30000 });
    $('#xrayNodeLink').value = '';
    snack(`节点已导入：${r.protocol} ${r.node} · SOCKS ${r.socks_port} / HTTP ${r.http_port}`);
    await loadNet();
  }));
}

if ($('#xrayStartBtn')) {
  $('#xrayStartBtn').addEventListener('click', () => netAction($('#xrayStartBtn'), async () => {
    const r = await api('/api/admin/xray/start', { method: 'POST', body: {} });
    snack(r.already ? 'Xray 已经在运行' : `Xray 已启动（PID ${r.pid}）`);
    await loadNet();
  }));
}

if ($('#xrayStopBtn')) {
  $('#xrayStopBtn').addEventListener('click', () => netAction($('#xrayStopBtn'), async () => {
    await api('/api/admin/xray/stop', { method: 'POST', body: {} });
    snack('Xray 已停止');
    await loadNet();
  }));
}

if ($('#xrayUpdateBtn')) {
  $('#xrayUpdateBtn').addEventListener('click', () => netAction($('#xrayUpdateBtn'), async () => {
    const ok = await confirmDialog({
      title: '更新 Xray',
      bodyHTML: '会从官方 latest 重新下载并替换当前版本；如果代理正在运行，会先短暂停止，装好后自动拉起。途中失败的话旧版本不会被删除。确定更新？',
      confirmLabel: '开始更新',
    });
    if (!ok) return;
    snack('正在下载最新版 Xray…');
    const r = await api('/api/admin/xray/update', { method: 'POST', body: { confirm: true }, timeout: 240000 });
    snack(`已更新到 v${r.version || '最新版'}${r.latest ? '（官方 latest v' + r.latest + '）' : ''}`);
    await loadNet();
  }));
}

if ($('#xrayTestBtn')) {
  $('#xrayTestBtn').addEventListener('click', () => netAction($('#xrayTestBtn'), async () => {
    snack('正在通过本机 Xray 访问 Telegram…');
    const r = await api('/api/admin/xray/test', { method: 'POST', body: {}, timeout: 20000 });
    snack(r.ok ? `Xray 连通正常：HTTP ${r.status}，耗时 ${r.ms}ms` : (r.detail || 'Xray 连通测试失败'));
  }));
}

if ($('#xrayUninstallBtn')) {
  $('#xrayUninstallBtn').addEventListener('click', () => netAction($('#xrayUninstallBtn'), async () => {
    const ok = await confirmDialog({
      title: '卸载 Xray',
      bodyHTML: '会<b>停止代理</b>并删除 <code>data/xray/</code> 下的程序、配置和节点信息；如果 Telegram 正在走本机 Xray，会自动改回直连。<br><br>以后想用可以重新安装并再导入节点。确定卸载？',
      confirmLabel: '卸载',
      danger: true,
    });
    if (!ok) return;
    await api('/api/admin/xray/uninstall', { method: 'POST', body: { confirm: true } });
    snack('Xray 已卸载，磁盘已清理');
    await loadNet();
  }));
}
