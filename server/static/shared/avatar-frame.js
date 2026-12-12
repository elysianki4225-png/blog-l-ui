/* ============================================================
   头像框：内置款清单 + 应用 + 自定义 CSS 注入
   ------------------------------------------------------------
   内置只有「无」；想要装饰就选「自定义」，由管理员在后台写 CSS，
   运行时注入一份 <style>。服务端同样会清洗，前端校验只负责即时提示。
   服务端也会做同样的清洗，前端的校验只是为了即时提示。
   ============================================================ */
(function () {
  'use strict';

  var MAX_CSS = 4000;
  var STYLE_ID = 'avatar-frame-custom-style';
  var SCOPE = '.avatar-frame-host[data-avatar-frame="custom"]';

  /* 只保留「无」与「自定义」：内置装饰款已经去掉，想要什么自己写 CSS。 */
  var FRAMES = [
    { id: 'none', name: '无', hint: '干净，什么都不加' }
  ];

  var TEMPLATE =
    SCOPE + '::before {\n' +
    '  inset: -5px;\n' +
    '  padding: 3px;\n' +
    '  background: conic-gradient(from 0deg, #FF9AA2, #FFDAC1, #B5EAD7, #A0D8FF, #C7CEEA, #FF9AA2);\n' +
    '  -webkit-mask: linear-gradient(#000 0 0) content-box, linear-gradient(#000 0 0);\n' +
    '  -webkit-mask-composite: xor;\n' +
    '  mask: linear-gradient(#000 0 0) content-box, linear-gradient(#000 0 0);\n' +
    '  mask-composite: exclude;\n' +
    '  animation: my-frame-spin 9s linear infinite;\n' +
    '}\n' +
    SCOPE + '::after {\n' +
    '  inset: -10px;\n' +
    '  border: 1px solid rgba(255, 255, 255, .55);\n' +
    '}\n' +
    '@keyframes my-frame-spin { to { transform: rotate(360deg); } }\n';

  function byId(id) {
    for (var i = 0; i < FRAMES.length; i++) if (FRAMES[i].id === id) return FRAMES[i];
    return null;
  }

  function normalize(id) {
    id = String(id == null ? '' : id).trim();
    if (id === 'custom') return 'custom';
    return byId(id) ? id : 'none';
  }

  /* 检查每条顶层选择器都在头像框作用域内；只额外允许 my-frame-* 的 keyframes。 */
  function scopeOk(css) {
    var n = css.length, i = 0, SCOPED = '.avatar-frame-host';
    function skipComment(pos) { var e = css.indexOf('*/', pos + 2); return e < 0 ? n : e + 2; }
    function findBrace(pos, endAt) {
      var quote = '', limit = endAt == null ? n : endAt;
      while (pos < limit) {
        var ch = css.charAt(pos);
        if (quote) {
          if (ch === '\\') { pos += 2; continue; }
          if (ch === quote) quote = '';
          pos++; continue;
        }
        if (ch === "'" || ch === '"') { quote = ch; pos++; continue; }
        if (ch === '/' && css.charAt(pos + 1) === '*') { pos = skipComment(pos); continue; }
        if (ch === '{') return pos;
        if (ch === '}') return -1;
        pos++;
      }
      return -1;
    }
    function skipBlock(start) {
      var depth = 0, quote = '', pos = start;
      while (pos < n) {
        var ch = css.charAt(pos);
        if (quote) {
          if (ch === '\\') { pos += 2; continue; }
          if (ch === quote) quote = '';
          pos++; continue;
        }
        if (ch === "'" || ch === '"') { quote = ch; pos++; continue; }
        if (ch === '/' && css.charAt(pos + 1) === '*') { pos = skipComment(pos); continue; }
        if (ch === '{') depth++;
        else if (ch === '}') { depth--; if (!depth) return pos + 1; }
        pos++;
      }
      return -1;
    }
    while (i < n) {
      while (i < n && /\s/.test(css.charAt(i))) i++;
      if (css.slice(i, i + 2) === '/*') { i = skipComment(i); continue; }
      if (i >= n) break;
      if (css.charAt(i) === '@') {
        var webkit = css.slice(i, i + 18) === '@-webkit-keyframes';
        var plain = css.slice(i, i + 10) === '@keyframes';
        if (!plain && !webkit) return false;
        var headStart = i + (webkit ? 18 : 10);
        var kb = findBrace(headStart);
        if (kb < 0) return false;
        var head = css.slice(i, kb).trim().split(/\s+/);
        if (head.length !== 2 || !/^my-frame-[A-Za-z0-9_-]{1,64}$/.test(head[1])) return false;
        i = skipBlock(kb);
        if (i < 0) return false;
        continue;
      }
      var b = findBrace(i);
      if (b < 0) return false;
      var prelude = css.slice(i, b).trim();
      if (!prelude) return false;
      var sels = [], buf = '', depth = 0, quote = '';
      for (var ci = 0; ci < prelude.length; ci++) {
        var cc = prelude.charAt(ci);
        if (quote) { buf += cc; if (cc === quote) quote = ''; continue; }
        if (cc === "'" || cc === '"') { quote = cc; buf += cc; }
        else if (cc === '(' || cc === '[') { depth++; buf += cc; }
        else if (cc === ')' || cc === ']') { depth = Math.max(0, depth - 1); buf += cc; }
        else if (cc === ',' && depth === 0) { sels.push(buf); buf = ''; }
        else buf += cc;
      }
      sels.push(buf);
      for (var j = 0; j < sels.length; j++) {
        var sel = sels[j].trim();
        if (sel.indexOf(SCOPED) !== 0) return false;
        var tail = sel.charAt(SCOPED.length);
        if (tail && ' >+~:.[#'.indexOf(tail) < 0) return false;
        if (sel.indexOf('<') !== -1 || sel.indexOf('}') !== -1) return false;
      }
      // 声明的值里允许 }（字符串），但不允许嵌套规则。
      var end = skipBlock(b);
      if (end < 0) return false;
      i = end;
    }
    return true;
  }

  /* 校验自定义 CSS：长度、闭合、不能逃出头像框作用域 */
  function validate(css) {
    css = String(css == null ? '' : css);
    if (!css.trim()) return { ok: true, empty: true, css: '' };
    if (css.length > MAX_CSS) return { ok: false, error: 'CSS 太长了（最多 ' + MAX_CSS + ' 个字符）' };
    if (css.indexOf('</') !== -1) return { ok: false, error: 'CSS 里不能出现 "</"' };
    if (css.indexOf('@import') !== -1) return { ok: false, error: '不支持 @import，请直接在下面写样式' };
    if (!scopeOk(css)) {
      return { ok: false, error: '每条选择器都必须以 .avatar-frame-host 开头；只允许 my-frame-* 的 @keyframes' };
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
