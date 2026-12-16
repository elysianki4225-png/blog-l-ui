/* ============================================================
   主题引擎（博客前台 / 管理后台共用）
   · 三种模式：亮色 light / 暗色 dark / 跟随设备 system
   · 右上角按钮「点一下」直接切换（亮 → 暗 → 跟随设备），不弹菜单
   · 切换时从「右上角」以圆形扩散揭开新主题（View Transitions；
     不支持时退化为同一起点的圆形扩散遮罩，绝非硬切换）
   · 模式存 localStorage：myblog-theme-mode（兼容旧键 myblog-theme / myblog-admin-theme）
   ============================================================ */
(function () {
  'use strict';

  var KEY = 'myblog-theme-mode';
  var PALETTE_KEY = 'myblog-palette';
  var PALETTES = [
    { id: 'autumn', name: '秋叶信笺', color: '#C2604F' },
    { id: 'ocean', name: '深海蔚蓝', color: '#1A73E8' },
    { id: 'purple', name: '紫雾暮光', color: '#7B3FE4' },
    { id: 'green', name: '松柏林翠', color: '#1E8E3E' },
    { id: 'amber', name: '琥珀暖阳', color: '#B06000' },
    { id: 'crimson', name: '绯红印记', color: '#C5221F' },
    { id: 'teal', name: '黛青碧波', color: '#00796B' }
  ];
  var LEGACY_KEYS = ['myblog-theme', 'myblog-admin-theme'];
  var MODES = ['light', 'dark', 'system'];
  var LABELS = { light: '亮色', dark: '暗色', system: '跟随设备' };
  var ICON_NAMES = { light: 'sun', dark: 'moon', system: 'monitor' };
  var FALLBACK_URL = '/static/shared/avatar-placeholder.jpg';
  var DARK_BG = '#1C1B19';
  var LIGHT_BG = '#FBF8F1';

  var root = document.documentElement;
  var mql = window.matchMedia ? window.matchMedia('(prefers-color-scheme: dark)') : null;
  var mode = 'system';
  var palette = 'ocean';
  var initialized = false;
  var toastEl = null;
  var toastTimer = null;

  function isValid(m) { return MODES.indexOf(m) !== -1; }
  function osPrefersDark() { return !!(mql && mql.matches); }
  function resolve(m) { return m === 'system' ? (osPrefersDark() ? 'dark' : 'light') : m; }
  function prefersReducedMotion() {
    return !!(window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches);
  }

  function readMode() {
    var saved = null;
    try { saved = localStorage.getItem(KEY); } catch (e) { /* 隐私模式下忽略 */ }
    if (isValid(saved)) return saved;
    for (var i = 0; i < LEGACY_KEYS.length; i += 1) {
      var old = null;
      try { old = localStorage.getItem(LEGACY_KEYS[i]); } catch (e) { old = null; }
      if (old === 'light' || old === 'dark') return old;
    }
    return 'system';
  }

  function writeMode(m) {
    try { localStorage.setItem(KEY, m); } catch (e) { /* 忽略 */ }
  }

  function isAdminPage() {
    return !!(document.body && document.body.classList && document.body.classList.contains('admin-body'));
  }

  /* 博客前台默认「秋叶信笺」；管理后台固定 Material 3 baseline 紫色 */
  function defaultPalette() {
    if (isAdminPage()) return 'purple';
    return (document.body && document.body.classList.contains('blog-body')) ? 'autumn' : 'ocean';
  }

  function readPalette() {
    if (isAdminPage()) return 'purple';
    var saved = null;
    try { saved = localStorage.getItem(PALETTE_KEY); } catch (e) { saved = null; }
    for (var i = 0; i < PALETTES.length; i += 1) if (PALETTES[i].id === saved) return saved;
    return defaultPalette();
  }

  function applyPalette(id, persist) {
    var found = defaultPalette();
    for (var i = 0; i < PALETTES.length; i += 1) if (PALETTES[i].id === id) found = id;
    palette = found;
    root.setAttribute('data-palette', palette);
    if (persist) { try { localStorage.setItem(PALETTE_KEY, palette); } catch (e) { /* 忽略 */ } }
  }

  function iconOf(name) {
    return typeof window.icon === 'function' ? window.icon(name) : '';
  }

  /* 博客前台用暖纸底色，管理后台用 M3 紫色 surface */
  function pageBg(resolved) {
    var isBlog = !!(document.body && document.body.classList && document.body.classList.contains('blog-body'));
    if (isBlog) return resolved === 'dark' ? DARK_BG : LIGHT_BG;
    if (isAdminPage()) return resolved === 'dark' ? '#141218' : '#FEF7FF';
    return resolved === 'dark' ? '#202124' : '#FFFFFF';
  }

  /* 浏览器地址栏配色跟随“实际生效”的主题，而不是系统主题 */
  function syncThemeColor(resolved) {
    var metas = document.querySelectorAll('meta[name="theme-color"]');
    for (var i = 0; i < metas.length; i += 1) metas[i].parentNode.removeChild(metas[i]);
    var meta = document.createElement('meta');
    meta.setAttribute('name', 'theme-color');
    meta.setAttribute('content', pageBg(resolved));
    document.head.appendChild(meta);
  }

  function paint() {
    var resolved = resolve(mode);
    root.setAttribute('data-theme', resolved);
    if (document.body && document.body.classList.contains('blog-body')) {
      root.setAttribute('data-paper', resolved === 'dark' ? 'carbon' : 'cream');
    }
    root.setAttribute('data-theme-mode', mode);
    root.style.colorScheme = resolved;

    var icons = document.querySelectorAll('[data-theme-icon]');
    for (var i = 0; i < icons.length; i += 1) icons[i].innerHTML = iconOf(ICON_NAMES[mode]);

    var toggles = document.querySelectorAll('[data-theme-toggle]');
    for (var j = 0; j < toggles.length; j += 1) {
      toggles[j].setAttribute('aria-label', '主题：' + LABELS[mode] + '（点击切换）');
      toggles[j].setAttribute('title', '主题：' + LABELS[mode]);
    }
    syncThemeColor(resolved);
  }

  /* ---------- 切换后的小提示（不弹菜单，点一下就知道当前模式） ---------- */
  function showToast() {
    if (!toastEl) {
      toastEl = document.createElement('div');
      toastEl.className = 'theme-toast';
      toastEl.setAttribute('role', 'status');
      toastEl.setAttribute('aria-live', 'polite');
      document.body.appendChild(toastEl);
    }
    toastEl.innerHTML = iconOf(ICON_NAMES[mode]) + '<span>' + LABELS[mode] + '</span>';
    toastEl.classList.remove('out');
    // 固定出现在右上角（与扩散起点同一侧），不依赖按钮位置
    toastEl.style.top = '64px';
    toastEl.style.right = '12px';
    clearTimeout(toastTimer);
    toastTimer = setTimeout(function () {
      toastEl.classList.add('out');
      toastTimer = setTimeout(function () { if (toastEl) { toastEl.remove(); toastEl = null; } }, 220);
    }, 1500);
  }

  /* ---------- 圆形扩散过渡 ---------- */
  function rippleOverlay(commit, targetResolved, done) {
    var mask = document.createElement('div');
    mask.className = 'theme-ripple';
    mask.style.background = pageBg(targetResolved);
    mask.setAttribute('aria-hidden', 'true');
    document.body.appendChild(mask);
    var r = Math.ceil(Math.hypot(window.innerWidth, window.innerHeight) * 1.02);
    var frames = { clipPath: ['circle(0px at 100% 0)', 'circle(' + r + 'px at 100% 0)'] };
    var timing = { duration: 520, easing: 'cubic-bezier(.22,.7,.3,1)' };
    var anim;
    // 先落定主题（遮罩是对目标主题的“底色”，盖住的地方看起来就已经是新主题）
    commit();
    try { anim = mask.animate(frames, timing); } catch (e) { anim = null; }
    if (!anim) { mask.remove(); if (done) done(); return; }
    anim.onfinish = function () {
      var fade;
      try { fade = mask.animate({ opacity: [1, 0] }, { duration: 260, easing: 'ease-out' }); } catch (e) { fade = null; }
      if (!fade) { mask.remove(); if (done) done(); return; }
      fade.onfinish = function () { mask.remove(); if (done) done(); };
    };
  }

  function switchTo(nextMode, opts) {
    opts = opts || {};
    var next = isValid(nextMode) ? nextMode : 'system';
    var before = resolve(mode);
    var after = resolve(next);
    var commit = function () { mode = next; writeMode(next); paint(); };

    // 视觉结果没变化（如系统本来就是浅色，从“亮色”切到“跟随设备”）→ 直接落定，不做无意义动画
    if (before === after || opts.instant || prefersReducedMotion()) { commit(); return; }

    if (typeof document.startViewTransition === 'function') {
      root.classList.add('theme-transition');
      var transition = document.startViewTransition(commit);
      var cleanup = function () { root.classList.remove('theme-transition'); };
      transition.ready.then(function () {
        var w = window.innerWidth;
        var h = window.innerHeight;
        var r = Math.ceil(Math.hypot(w, h));
        try {
          root.animate(
            { clipPath: ['circle(0px at 100% 0)', 'circle(' + r + 'px at 100% 0)'] },
            { duration: 640, easing: 'cubic-bezier(.22,.7,.3,1)', pseudoElement: '::view-transition-new(root)' }
          );
        } catch (e) { /* 旧版实现忽略 */ }
      }).catch(cleanup);
      if (transition.finished && transition.finished.then) {
        transition.finished.then(cleanup, cleanup);
      } else {
        setTimeout(cleanup, 900);
      }
      return;
    }
    rippleOverlay(commit, after);
  }

  /* ---------- 点一下：亮 → 暗 → 跟随设备 ---------- */
  function nextMode() {
    if (mode === 'system') return osPrefersDark() ? 'light' : 'dark';
    if (mode === 'dark') return 'light';
    return 'system';
  }

  function cycle() {
    switchTo(nextMode());
    showToast();
  }

  /* ---------- 对外 API ---------- */
  var api = {
    MODES: MODES.slice(),
    labels: LABELS,
    placeholderAvatar: FALLBACK_URL,
    PALETTES: PALETTES.slice(),
    get: function () { return mode; },
    resolved: function () { return resolve(mode); },
    palette: function () { return palette; },
    setPalette: function (id, persist) { applyPalette(id, persist !== false); },
    set: function (next, opts) { switchTo(next, opts); },
    cycle: cycle,
    init: function () {
      if (initialized) { paint(); return; }
      initialized = true;
      mode = readMode();
      applyPalette(readPalette(), false);
      paint();
      if (mql) {
        var onChange = function () { if (mode === 'system') paint(); };
        if (mql.addEventListener) mql.addEventListener('change', onChange);
        else if (mql.addListener) mql.addListener(onChange);
      }
    }
  };
  window.ThemeEngine = api;

  /* ---------- 「主题与外观」对话框（显示模式 + 配色） ---------- */
  var dialogEl = null;
  var draftMode = 'system';
  var draftPalette = 'autumn';

  function closeDialog() {
    if (!dialogEl) return;
    dialogEl.hidden = true;
    document.body.classList.remove('theme-dialog-open');
    var trigger = document.querySelector('[data-theme-dialog]');
    if (trigger) trigger.focus({ preventScroll: true });
  }

  function syncDialog() {
    if (!dialogEl) return;
    var segs = dialogEl.querySelectorAll('[data-mode]');
    for (var i = 0; i < segs.length; i += 1) {
      var on = segs[i].getAttribute('data-mode') === draftMode;
      segs[i].classList.toggle('active', on);
      segs[i].setAttribute('aria-checked', on ? 'true' : 'false');
    }
    var items = dialogEl.querySelectorAll('[data-palette-id]');
    for (var j = 0; j < items.length; j += 1) {
      var sel = items[j].getAttribute('data-palette-id') === draftPalette;
      items[j].classList.toggle('active', sel);
      items[j].setAttribute('aria-checked', sel ? 'true' : 'false');
    }
  }

  function buildDialog() {
    if (dialogEl) return dialogEl;
    var modeList = [
      { id: 'light', label: '亮色', icon: 'sun' },
      { id: 'system', label: '自动', icon: 'monitor' },
      { id: 'dark', label: '暗色', icon: 'moon' }
    ];
    dialogEl = document.createElement('div');
    dialogEl.className = 'theme-dialog-scrim';
    dialogEl.hidden = true;
    dialogEl.innerHTML =
      '<div class="theme-dialog" role="dialog" aria-modal="true" aria-labelledby="themeDialogTitle">' +
        '<div class="theme-dialog-head">' +
          '<div><h2 id="themeDialogTitle">' + iconOf('palette') + '主题与外观</h2>' +
          '<p class="theme-dialog-sub">自定义您的外观偏好</p></div>' +
          '<button type="button" class="icon-btn small theme-dialog-close" aria-label="关闭">' + iconOf('close') + '</button>' +
        '</div>' +
        '<h3>显示模式</h3>' +
        '<div class="seg" role="radiogroup" aria-label="显示模式">' +
          modeList.map(function (m) {
            return '<button type="button" role="radio" aria-checked="false" data-mode="' + m.id + '">' + iconOf(m.icon) + m.label + '</button>';
          }).join('') +
        '</div>' +
        '<h3>配色方案</h3>' +
        '<div class="palette-grid" role="radiogroup" aria-label="配色方案">' +
          PALETTES.map(function (p) {
            return '<button type="button" class="palette-item" role="radio" aria-checked="false" data-palette-id="' + p.id + '">' +
              '<span class="palette-dot" style="background:' + p.color + '"></span>' + p.name + '</button>';
          }).join('') +
        '</div>' +
        '<div class="theme-dialog-actions">' +
          '<button type="button" class="btn btn-text" data-dlg-cancel>取消</button>' +
          '<button type="button" class="btn btn-filled" data-dlg-apply>' + iconOf('check') + '应用</button>' +
        '</div>' +
      '</div>';
    document.body.appendChild(dialogEl);

    dialogEl.addEventListener('click', function (e) {
      if (e.target === dialogEl) { closeDialog(); return; }
      var closeBtn = e.target.closest ? e.target.closest('.theme-dialog-close') : null;
      if (closeBtn || (e.target.closest && e.target.closest('[data-dlg-cancel]'))) { closeDialog(); return; }
      var seg = e.target.closest ? e.target.closest('[data-mode]') : null;
      if (seg) { draftMode = seg.getAttribute('data-mode'); syncDialog(); return; }
      var pal = e.target.closest ? e.target.closest('[data-palette-id]') : null;
      if (pal) { draftPalette = pal.getAttribute('data-palette-id'); syncDialog(); return; }
      var applyBtn = e.target.closest ? e.target.closest('[data-dlg-apply]') : null;
      if (applyBtn) {
        applyPalette(draftPalette, true);
        if (draftMode !== mode) switchTo(draftMode);
        closeDialog();
      }
    });
    return dialogEl;
  }

  function openDialog() {
    buildDialog();
    draftMode = mode;
    draftPalette = palette;
    syncDialog();
    dialogEl.hidden = false;
    document.body.classList.add('theme-dialog-open');
    var applyBtn = dialogEl.querySelector('[data-dlg-apply]');
    if (applyBtn) applyBtn.focus({ preventScroll: true });
  }

  document.addEventListener('keydown', function (e) {
    if (e.key === 'Escape' && dialogEl && !dialogEl.hidden) closeDialog();
  });

  document.addEventListener('click', function (e) {
    var trigger = e.target.closest ? e.target.closest('[data-theme-dialog]') : null;
    if (!trigger) return;
    e.preventDefault();
    openDialog();
  });

  // 事件委托：右上角按钮点一下直接切换
  document.addEventListener('click', function (e) {
    var btn = e.target.closest ? e.target.closest('[data-theme-toggle]') : null;
    if (!btn) return;
    e.preventDefault();
    cycle();
  });

  api.init();

  if (typeof module !== 'undefined' && module.exports) { module.exports = { MODES: MODES }; }
}());
