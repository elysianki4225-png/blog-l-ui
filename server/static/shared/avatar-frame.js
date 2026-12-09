/* ============================================================
   头像框：内置款清单 + 应用 + 自定义 CSS 注入
   ------------------------------------------------------------
   一个「框」= 一串纯 CSS 装饰。内置款写在 avatar-frame.css，
   自定义款由站长在后台填写 CSS，运行时注入一份 <style>。
   服务端也会做同样的清洗，前端的校验只是为了即时提示。
   ============================================================ */
(function () {
  'use strict';

  var MAX_CSS = 4000;
  var STYLE_ID = 'avatar-frame-custom-style';
  var SCOPE = '.avatar-frame-host[data-avatar-frame="custom"]';

  var FRAMES = [
    { id: 'none', name: '无', hint: '干净利落，什么都不加' },
    { id: 'halo', name: '流光环', hint: '一道渐变高光慢慢绕着转' },
    { id: 'glow', name: '柔光', hint: '外发光像呼吸一样明暗' },
    { id: 'dashed', name: '虚线圈', hint: '缓慢旋转的裁切虚线' },
    { id: 'sticker', name: '贴纸', hint: '白色厚边，像贴上去的' },
    { id: 'orbit', name: '星轨', hint: '一颗小卫星绕圈' },
    { id: 'aurora', name: '极光', hint: '身后一团流动的彩色柔光' }
  ];

  var TEMPLATE =
    SCOPE + '::before {\n' +
    '  inset: -6px;\n' +
    '  border: 2px solid var(--md-primary);\n' +
    '  border-radius: 50%;\n' +
    '  box-shadow: 0 0 16px color-mix(in srgb, var(--md-primary) 45%, transparent);\n' +
    '}\n';

  function byId(id) {
    for (var i = 0; i < FRAMES.length; i++) if (FRAMES[i].id === id) return FRAMES[i];
    return null;
  }

  function normalize(id) {
    id = String(id == null ? '' : id).trim();
    if (id === 'custom') return 'custom';
    return byId(id) ? id : 'none';
  }

  /* 校验自定义 CSS：长度、闭合、不能逃出头像框作用域 */
  function validate(css) {
    css = String(css == null ? '' : css);
    if (!css.trim()) return { ok: true, empty: true, css: '' };
    if (css.length > MAX_CSS) return { ok: false, error: 'CSS 太长了（最多 ' + MAX_CSS + ' 个字符）' };
    if (css.indexOf('</') !== -1) return { ok: false, error: 'CSS 里不能出现 "</"' };
    if (css.indexOf('@import') !== -1) return { ok: false, error: '不支持 @import，请直接在下面写样式' };
    var depth = 0;
    for (var i = 0; i < css.length; i++) {
      var ch = css.charAt(i);
      if (ch === '{') depth++;
      else if (ch === '}') { depth--; if (depth < 0) return { ok: false, error: '花括号不匹配：} 多了一个' }; }
    }
    if (depth !== 0) return { ok: false, error: '花括号不匹配：还差 ' + depth + ' 个 }' };
    if (css.indexOf('avatar-frame-host') === -1) {
      return { ok: false, error: '请把样式限定在 ' + SCOPE + ' 里，否则会影响整站' };
    }
    return { ok: true, css: css };
  }

  function styleEl() {
    var el = document.getElementById(STYLE_ID);
    if (!el) {
      el = document.createElement('style');
      el.id = STYLE_ID;
      document.head.appendChild(el);
    }
    return el;
  }

  /* 注入（或清除）自定义 CSS；返回 false 表示被拒绝 */
  function installCustom(css) {
    var res = validate(css);
    if (!res.ok) return false;
    styleEl().textContent = res.css;
    return true;
  }

  /* 把框套到一个 .avatar-frame-host 上 */
  function apply(host, frame) {
    if (!host) return;
    var id, css = '';
    if (frame && typeof frame === 'object') { id = frame.id; css = frame.css || ''; }
    else { id = frame; }
    id = normalize(id);
    if (id === 'custom' && !installCustom(css)) id = 'none';
    host.setAttribute('data-avatar-frame', id);
  }

  /* 批量应用到某个容器下的所有 .avatar-frame-host（可跳过内层已单独设置的） */
  function applyAll(root, frame) {
    var list = (root || document).querySelectorAll('.avatar-frame-host');
    for (var i = 0; i < list.length; i++) apply(list[i], frame);
  }

  window.AvatarFrame = {
    FRAMES: FRAMES,
    MAX_CSS: MAX_CSS,
    SCOPE: SCOPE,
    TEMPLATE: TEMPLATE,
    find: byId,
    normalize: normalize,
    validate: validate,
    installCustom: installCustom,
    apply: apply,
    applyAll: applyAll
  };
})();
