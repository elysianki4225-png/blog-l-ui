/* 广告 / 跟踪器拦截提示（本地 cosmetic 探测）
   - 只在广告拦截守卫没有接管时弹一次：守卫负责“挡住内容”，这里只做轻量提醒
   - 不再加载任何第三方“探测脚本”（之前会请求百度广告脚本，既慢又会把正常网络误判成拦截）
   - 用户点“知道了”后写入 localStorage，永久不再出现
*/
(function () {
  'use strict';
  var DISMISS_KEY = 'blog-blocker-notice-dismissed';
  try {
    if (window.localStorage && localStorage.getItem(DISMISS_KEY) === '1') return;
  } catch (_) {
    return; // 隐私模式 localStorage 不可用 → 不打扰
  }

  var sessionSuppressed = false;
  var cosmeticBlocked = false;

  function showNotice() {
    if (sessionSuppressed) return;
    if (document.getElementById('blockerNoticeOverlay')) return;
    var state = window.__MYBLOG_ADBLOCK_STATE__;
    var adTip = state && state.enabled
      ? '如果只是广告位没显示，通常不影响阅读；'
      : '本站没有投放广告，拦截通常不影响阅读；';
    var overlay = document.createElement('div');
    overlay.className = 'blocker-overlay';
    overlay.id = 'blockerNoticeOverlay';
    overlay.innerHTML =
      '<div class="blocker-card" role="dialog" aria-modal="true" aria-labelledby="blockerNoticeTitle">' +
        '<div class="blocker-icon"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12 22s8-3.6 8-10V5l-8-3-8 3v7c0 6.4 8 10 8 10z"/><path d="M9.5 12l2 2 3.5-4"/></svg></div>' +
        '<h2 id="blockerNoticeTitle">检测到广告 / 跟踪器拦截</h2>' +
        '<p class="blocker-text">你的浏览器插件（如 uBlock、AdGuard）或网络层的广告过滤，可能拦截了本站的图片、视频或第三方资源。<br><br>' + adTip + '如果你遇到图片、视频加载失败，或按钮/播放器异常，把本站加入白名单或暂时关闭拦截即可恢复。</p>' +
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
    var state = window.__MYBLOG_ADBLOCK_STATE__;
    // 广告配置还没拿到、或 blog.js 的拦截守卫已经接管时，不弹第二个全屏提示
    if (!state || !state.ready || state.block || !cosmeticBlocked) return;
    showNotice();
  }

  /* 隐藏探测节点：通用 cosmetic 规则会把这些类名的元素藏掉。
     只做本地 DOM 检查，不发任何网络请求。 */
  function testCosmetic() {
    // 后台标签页里所有元素都量不到高度，不能据此判断拦截
    if (document.hidden) return;
    var bait = document.createElement('div');
    bait.setAttribute('aria-hidden', 'true');
    bait.className = 'blocker-bait';
    bait.innerHTML =
      '<div class="adsbox ad-placement ad-banner" style="height:24px;width:120px"></div>' +
      '<div class="ad-text-unit textads banner-ads ad_box" style="height:24px;width:120px"></div>';
    document.body.appendChild(bait);
    setTimeout(function () {
      try {
        cosmeticBlocked = Array.prototype.some.call(bait.children, function (n) {
          var cs = getComputedStyle(n);
          return cs.display === 'none' || cs.visibility === 'hidden' || n.offsetHeight === 0;
        });
      } catch (_) {
        cosmeticBlocked = false;
      }
      if (bait.parentNode) bait.parentNode.removeChild(bait);
      if (cosmeticBlocked) {
        maybeShow();
        // 站点配置可能比探测慢一点到；稍后再看一次，但守卫接管后不会再弹
        setTimeout(maybeShow, 2500);
      }
    }, 80);
  }

  function start() {
    // 首屏之后再测，不抢资源、不影响 LCP
    setTimeout(testCosmetic, 1200);
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', start);
  } else {
    start();
  }
})();
