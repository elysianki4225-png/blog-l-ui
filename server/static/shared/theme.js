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
  var LEGACY_KEYS = ['myblog-theme', 'myblog-admin-theme'];
  var MODES = ['light', 'dark', 'system'];
  var LABELS = { light: '亮色', dark: '暗色', system: '跟随设备' };
  var ICON_NAMES = { light: 'sun', dark: 'moon', system: 'monitor' };
  var FALLBACK_URL = '/static/shared/avatar-placeholder.jpg';
  var DARK_BG = '#202124';
  var LIGHT_BG = '#FFFFFF';

  var root = document.documentElement;
  var mql = window.matchMedia ? window.matchMedia('(prefers-color-scheme: dark)') : null;
  var mode = 'system';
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

  function iconOf(name) {
    return typeof window.icon === 'function' ? window.icon(name) : '';
  }

  /* 浏览器地址栏配色跟随“实际生效”的主题，而不是系统主题 */
  function syncThemeColor(resolved) {
    var metas = document.querySelectorAll('meta[name="theme-color"]');
    for (var i = 0; i < metas.length; i += 1) metas[i].parentNode.removeChild(metas[i]);
    var meta = document.createElement('meta');
    meta.setAttribute('name', 'theme-color');
    meta.setAttribute('content', resolved === 'dark' ? DARK_BG : LIGHT_BG);
    document.head.appendChild(meta);
  }

  function paint() {
    var resolved = resolve(mode);
    root.setAttribute('data-theme', resolved);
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
    // 锚定右上角按钮下方，手机上也不会盖住顶栏
    var btn = document.querySelector('[data-theme-toggle]');
    if (btn) {
      var rect = btn.getBoundingClientRect();
      toastEl.style.top = Math.round(rect.bottom + 10) + 'px';
      toastEl.style.right = Math.max(10, Math.round(window.innerWidth - rect.right)) + 'px';
    }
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
    mask.style.background = targetResolved === 'dark' ? DARK_BG : LIGHT_BG;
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
    get: function () { return mode; },
    resolved: function () { return resolve(mode); },
    set: function (next, opts) { switchTo(next, opts); },
    cycle: cycle,
    init: function () {
      if (initialized) { paint(); return; }
      initialized = true;
      mode = readMode();
      paint();
      if (mql) {
        var onChange = function () { if (mode === 'system') paint(); };
        if (mql.addEventListener) mql.addEventListener('change', onChange);
        else if (mql.addListener) mql.addListener(onChange);
      }
    }
  };
  window.ThemeEngine = api;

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
