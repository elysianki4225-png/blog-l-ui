/* ============================================================
   Cloudflare Turnstile 前端：进站验证弹层 + 组件渲染
   ------------------------------------------------------------
   只在后台开启了「博客入口验证 / 接口高频挑战」时才出现；
   验证通过后服务端会种一个签名 Cookie，N 分钟内不再打扰。
   脚本从 Cloudflare 官方 CDN 加载（国内可访问；被墙时会给出可读错误）。
   ============================================================ */
(function () {
  'use strict';

  var SCRIPT_SRC = 'https://challenges.cloudflare.com/turnstile/v0/api.js?render=explicit';
  var loading = null;
  var cfgCache = null;
  var gateEl = null;
  var widgetId = null;
  var resolveGate = null;
  var gatePromise = null;

  function loadScript() {
    if (window.turnstile) return Promise.resolve(window.turnstile);
    if (loading) return loading;
    loading = new Promise(function (resolve, reject) {
      var s = document.createElement('script');
      s.src = SCRIPT_SRC;
      s.async = true;
      s.defer = true;
      s.onload = function () {
        if (window.turnstile) {
          resolve(window.turnstile);
        } else {
          // 允许用户点「重新加载验证」再试一次，别被 rejected 的 promise 永久卡住。
          loading = null;
          if (s.parentNode) s.parentNode.removeChild(s);
          reject(new Error('验证组件没有正确加载'));
        }
      };
      s.onerror = function () {
        loading = null;
        if (s.parentNode) s.parentNode.removeChild(s);
        reject(new Error('连不上 Cloudflare 验证服务，请检查网络后重试'));
      };
      document.head.appendChild(s);
    });
    return loading;
  }

  /* 前台被部署到别的域名（Cloudflare Pages）时，接口地址由 window.MYBLOG_API_BASE 指定 */
  function apiURL(path) {
    var base = String(window.MYBLOG_API_BASE || '').replace(/\/+$/, '');
    return base ? base + path : path;
  }
  function credMode() {
    return window.MYBLOG_API_BASE ? 'omit' : 'same-origin';
  }

  function config() {
    if (cfgCache) return Promise.resolve(cfgCache);
    return fetch(apiURL('/api/turnstile/config'), { credentials: credMode() })
      .then(function (r) { return r.ok ? r.json() : { enabled: false }; })
      .then(function (json) {
        cfgCache = json || { enabled: false };
        return cfgCache;
      })
      .catch(function () { return { enabled: false }; });
  }

  function currentTheme() {
    var t = document.documentElement.getAttribute('data-theme');
    if (t === 'dark') return 'dark';
    if (t === 'light') return 'light';
    return window.matchMedia && window.matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light';
  }

  function buildGate() {
    if (gateEl) return gateEl;
    gateEl = document.createElement('div');
    gateEl.className = 'ts-gate';
    gateEl.hidden = true;
    gateEl.innerHTML =
      '<div class="ts-gate-card" role="dialog" aria-modal="true" aria-labelledby="tsGateTitle" tabindex="-1">' +
        '<div class="ts-gate-badge" aria-hidden="true">' +
          '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">' +
            '<path d="M12 3l7 3v6c0 4.2-2.8 7.5-7 9-4.2-1.5-7-4.8-7-9V6l7-3z"/><path d="M9 12l2 2 4-4"/>' +
          '</svg>' +
        '</div>' +
        '<h2 id="tsGateTitle">进站前先确认一下</h2>' +
        '<p class="ts-gate-sub">为了挡住刷流量的脚本，先完成一次人机验证，之后 ' +
          '<b class="ts-gate-minutes">120</b> 分钟内不再打扰。</p>' +
        '<div class="ts-gate-widget"></div>' +
        '<p class="ts-gate-err" hidden></p>' +
        '<button type="button" class="ts-gate-retry" hidden>重新加载验证</button>' +
      '</div>';
    document.body.appendChild(gateEl);
    return gateEl;
  }

  function renderWidget(container, siteKey, onToken, onError) {
    return loadScript().then(function (ts) {
      // 重试 / 过期重新验证前先清掉旧 widget，避免旧回调还往同一块 DOM 里写状态。
      if (widgetId != null && window.turnstile && typeof window.turnstile.remove === 'function') {
        try { window.turnstile.remove(widgetId); } catch (e) { /* 已移除就算了 */ }
      }
      widgetId = null;
      container.innerHTML = '';
      widgetId = ts.render(container, {
        sitekey: siteKey,
        theme: currentTheme(),
        language: 'zh-cn',
        callback: function (token) { onToken(token); },
        'error-callback': function (code) { if (onError) onError('验证组件出错（' + (code || 'unknown') + '），请重试'); },
        'expired-callback': function () { if (onError) onError('验证已过期，请重新勾选'); },
      });
      return widgetId;
    }).catch(function (err) {
      if (onError) onError(err.message || '验证组件加载失败');
      throw err;
    });
  }

  function postVerify(token, purpose) {
    return fetch(apiURL('/api/turnstile/verify'), {
      method: 'POST',
      credentials: credMode(),
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ token: token, purpose: purpose || 'blog' }),
    }).then(function (res) {
      return res.json().catch(function () { return {}; }).then(function (body) {
        if (!res.ok) throw new Error((body && body.detail) || '验证失败，请重试');
        return body;
      });
    });
  }

  function showGate(opts) {
    opts = opts || {};
    // 多个接口同时 403 时只保留一个验证流程；重复调用复用同一个 Promise，
    // 否则旧 Promise 永远不 resolve，闭包和等待者会一直留在内存里。
    if (gatePromise) return gatePromise;
    var el = buildGate();
    var widget = el.querySelector('.ts-gate-widget');
    var errEl = el.querySelector('.ts-gate-err');
    var retryBtn = el.querySelector('.ts-gate-retry');
    el.hidden = false;
    document.body.classList.add('ts-gate-open');
    // 把焦点送进验证卡片，键盘 / 读屏用户不会还停在被遮住的页面上。
    var card = el.querySelector('.ts-gate-card');
    if (card && typeof card.focus === 'function') {
      try { card.focus({ preventScroll: true }); } catch (e) { card.focus(); }
    }

    gatePromise = new Promise(function (resolve) {
      resolveGate = resolve;
      function fail(msg) {
        errEl.textContent = msg;
        errEl.hidden = false;
        retryBtn.hidden = false;
      }
      function start(siteKey, minutes) {
        if (minutes) el.querySelector('.ts-gate-minutes').textContent = String(minutes);
        errEl.hidden = true;
        retryBtn.hidden = true;
        renderWidget(widget, siteKey, function (token) {
          errEl.hidden = true;
          postVerify(token, opts.purpose || 'blog')
            .then(function () {
              el.hidden = true;
              document.body.classList.remove('ts-gate-open');
              gatePromise = null;
              if (resolveGate) { resolveGate(true); resolveGate = null; }
            })
            .catch(function (err) { fail(err.message || '验证失败'); });
        }, fail).catch(function () { /* fail 已经显示过错误，这里吞掉避免未处理的 Promise */ });
      }

      retryBtn.onclick = function () {
        config().then(function (cfg) { start(opts.siteKey || cfg.site_key, cfg.pass_minutes); });
      };

      if (opts.siteKey) {
        start(opts.siteKey, opts.passMinutes);
        // 从接口 403 弹层进来时拿不到 pass_minutes，用配置里的真实时长校正文案。
        if (!opts.passMinutes) {
          config().then(function (cfg) {
            var minutes = el.querySelector('.ts-gate-minutes');
            if (minutes && cfg && cfg.pass_minutes) minutes.textContent = String(cfg.pass_minutes);
          });
        }
      } else {
        config().then(function (cfg) { start(cfg.site_key, cfg.pass_minutes); });
      }
    });
    // 调用方（博客启动 / 接口 403）会 await 或 .then 这个 Promise，
    // 验证通过后才继续加载；漏掉 return 会让 await 立即拿到 undefined。
    return gatePromise;
  }

  window.TurnstileGate = {
    config: config,
    showGate: showGate,
    renderWidget: renderWidget,
    verify: postVerify,
    isOpen: function () { return !!(gateEl && !gateEl.hidden); },
  };
})();
