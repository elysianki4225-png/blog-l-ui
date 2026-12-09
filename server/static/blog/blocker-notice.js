/* 广告 / 跟踪器拦截检测（浏览器插件或网络层过滤）
   - 触发：通用广告拦截的隐藏探测节点（cosmetic filter）或第三方脚本加载失败/挂起
   - 提示：顶部弹窗「可能影响部分体验」，点“好的，知道了”后写入 localStorage，永久不再出现
   - 诚实原则：本站没有广告、不埋跟踪器——提示用于帮你发现“图片/视频失败、控件异常”的真正原因，
     不怂恿关闭拦截；正文如实说明拦截通常不影响阅读。 */
(function () {
  'use strict';
  var DISMISS_KEY = 'blog-blocker-notice-dismissed';
  try {
    if (window.localStorage && localStorage.getItem(DISMISS_KEY) === '1') return;
  } catch (_) {
    return; // 隐私模式 localStorage 不可用 → 不打扰
  }

  var cosmeticBlocked = null;
  var scriptBlocked = null;
  var sessionSuppressed = false; // 本会话内已关闭过提示 → 之后不再弹出（防脚本超时后二次弹窗）

  function showNotice() {
    if (sessionSuppressed) return;
    if (document.getElementById('blockerNoticeOverlay')) return;
    var overlay = document.createElement('div');
    overlay.className = 'blocker-overlay';
    overlay.id = 'blockerNoticeOverlay';
    overlay.innerHTML =
      '<div class="blocker-card" role="dialog" aria-modal="true" aria-labelledby="blockerNoticeTitle">' +
        '<div class="blocker-icon"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12 22s8-3.6 8-10V5l-8-3-8 3v7c0 6.4 8 10 8 10z"/><path d="M9.5 12l2 2 3.5-4"/></svg></div>' +
        '<h2 id="blockerNoticeTitle">检测到广告 / 跟踪器拦截</h2>' +
        '<p class="blocker-text">你的浏览器插件（如 uBlock、AdGuard）或网络层广告过滤（如 DNS / 路由器过滤）可能会拦截第三方资源。<br><br>本站<strong>没有广告、也不埋跟踪器</strong>，阅读通常完全不受影响；如果你遇到图片、视频加载失败，或个别按钮/播放器异常，把本站加入白名单、或暂时关闭拦截即可恢复正常。</p>' +
        '<div class="blocker-actions"><button class="btn btn-filled" id="blockerNoticeOk" type="button">好的，知道了</button></div>' +
      '</div>';
    document.body.appendChild(overlay);

    var dismissed = false;
    function dismiss() {
      if (dismissed) return;
      dismissed = true;
      sessionSuppressed = true;
      try { localStorage.setItem(DISMISS_KEY, '1'); } catch (_) {}
      overlay.classList.add('is-leaving');
      setTimeout(function () { if (overlay.parentNode) overlay.parentNode.removeChild(overlay); }, 200);
    }
    var btn = overlay.querySelector('#blockerNoticeOk');
    btn.addEventListener('click', dismiss);
    overlay.addEventListener('click', function (e) { if (e.target === overlay) dismiss(); });
    document.addEventListener('keydown', function onEsc(e) {
      if (e.key === 'Escape') { dismiss(); document.removeEventListener('keydown', onEsc); }
    });
    try { btn.focus({ preventScroll: true }); } catch (_) { btn.focus(); }
  }

  function maybeShow() {
    if (cosmeticBlocked === true || scriptBlocked === true) showNotice();
  }

  /* 1) 隐藏探测节点：通用 cosmetic 规则会把这些类名/id 的元素藏掉 */
  function testCosmetic(done) {
    var bait = document.createElement('div');
    bait.setAttribute('aria-hidden', 'true');
    bait.className = 'blocker-bait';
    bait.innerHTML =
      '<div class="adsbox ad-placement ad-banner" id="ad-slot-top" style="height:24px;width:120px"></div>' +
      '<div class="adsbygoogle ad-unit" id="ad-slot-unit" style="height:24px;width:120px"></div>' +
      '<div class="textads banner-ads ad_box" id="ad-text-unit" style="height:24px;width:120px"></div>';
    document.body.appendChild(bait);
    setTimeout(function () {
      var blocked = Array.prototype.some.call(bait.children, function (n) {
        var cs = getComputedStyle(n);
        return cs.display === 'none' || cs.visibility === 'hidden' || n.offsetHeight === 0;
      });
      if (bait.parentNode) bait.parentNode.removeChild(bait);
      cosmeticBlocked = blocked;
      done();
    }, 80);
  }

  /* 2) 第三方脚本探测：被插件或网络层过滤时 onerror 或挂起。
        选 cpro.baidu.com：中文网络环境下通常可达，被拦即可靠判断；3s 挂起按拦截处理 */
  function testScript(done) {
    var finished = false;
    function finish(v) {
      if (finished) return;
      finished = true;
      scriptBlocked = v;
      done();
    }
    var s = document.createElement('script');
    s.async = true;
    s.src = 'https://cpro.baidu.com/cpro/ui/c.js';
    s.onload = function () { finish(false); };
    s.onerror = function () { finish(true); };
    setTimeout(function () { finish(true); }, 3000);
    (document.head || document.documentElement).appendChild(s);
  }

  function start() {
    // 首屏之后再测，不抢资源、不影响 LCP
    setTimeout(function () {
      testCosmetic(maybeShow);
      testScript(maybeShow);
      setTimeout(maybeShow, 3200); // 脚本测试到点后再判一次兜底
    }, 1200);
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', start);
  } else {
    start();
  }
})();
