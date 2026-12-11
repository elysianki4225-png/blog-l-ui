/*
 * 视频链接识别（管理后台用）
 * 从任意分享文本里尽量找出 B 站 / YouTube 视频 ID，不强依赖 URL 是否完整。
 * 纯函数，不访问网络；b23.tv 这类短链由后台 /api/admin/video/resolve 解析。
 */
(function (root) {
  'use strict';

  var SHORT_BILI_HOSTS = {
    'b23.tv': true, 'www.b23.tv': true,
    'bili2233.cn': true, 'www.bili2233.cn': true,
    'bili22.cn': true, 'www.bili22.cn': true,
    'bili23.cn': true, 'www.bili23.cn': true
  };
  var BILI_PATH_TYPES = { video: true };
  var YT_PATH_TYPES = { shorts: true, embed: true, live: true, v: true, e: true };
  var BILI_ID = /^(BV[0-9A-Za-z]{10}|av[0-9]{1,12})$/i;
  var YT_ID = /^[A-Za-z0-9_-]{11}$/;

  // 只抓包含已知视频站点的 URL，不会把普通 http 链接当视频。
  var URL_RE = /(?:https?:\/\/|\/\/)?(?:[a-z0-9-]+\.)*(?:youtube(?:-nocookie)?\.com|youtu\.be|bilibili\.com|b23\.tv|bili2233\.cn|bili22\.cn|bili23\.cn)(?::\d{1,5})?\/[^\s<>"'“”‘’（）()\[\]{}【】」』》〈〉,;|\u00b7\u2010-\u2015\u2022\u2026\u2212\u3000-\u303f\u4e00-\u9fff\uff00-\uffef]+/ig;
  var BILI_TEXT_ID_RE = /(?:^|[^0-9A-Za-z])(BV[0-9A-Za-z]{10}|av[0-9]{1,12})(?![0-9A-Za-z])/ig;
  var YT_TEXT_ID_RE = /(?:youtube|youtu\.be|视频\s*id|视频ID|video\s*id)\s*[:：=]\s*([A-Za-z0-9_-]{11})(?![A-Za-z0-9_-])/ig;
  var EMBED_TEXT_RE = /@(youtube|bilibili)\s*\(\s*([^)]{1,240})\s*\)/ig;

  function normalizeText(raw) {
    var s = String(raw == null ? '' : raw);
    s = s.replace(/[\u200B-\u200D\uFEFF]/g, '');
    s = s.replace(/[\u00A0\u3000]/g, ' ');
    // 从聊天软件 / 富文本复制出来的链接经常带 HTML 实体或全角符号。
    s = s.replace(/&nbsp;|&#0*160;|&#x0*a0;/gi, ' ');
    s = s.replace(/&amp;/gi, '&').replace(/&#0*38;/gi, '&').replace(/&#x0*26;/gi, '&')
      .replace(/&quot;/gi, '"').replace(/&#0*34;/gi, '"').replace(/&#x0*22;/gi, '"')
      .replace(/&#0*39;/gi, "'").replace(/&#x0*27;/gi, "'").replace(/&apos;/gi, "'")
      .replace(/&lt;/gi, '<').replace(/&gt;/gi, '>');
    s = s.replace(/[：]/g, ':').replace(/[／]/g, '/').replace(/[．]/g, '.')
      .replace(/[？]/g, '?').replace(/[＆]/g, '&').replace(/[＝]/g, '=')
      .replace(/[＃]/g, '#').replace(/[％]/g, '%')
      .replace(/[－]/g, '-').replace(/[＿]/g, '_').replace(/[～]/g, '~');
    // 全角字母 / 数字（少数输入法或排版工具会这样输出）。
    s = s.replace(/[ａ-ｚＡ-Ｚ０-９]/g, function (ch) {
      return String.fromCharCode(ch.charCodeAt(0) - 0xFEE0);
    });
    // JSON 里的 \/ 转义、以及被整体 percent-encode 的链接。
    s = s.replace(/\\\//g, '/');
    if (/%3a%2f%2f/i.test(s)) {
      try { s = decodeURIComponent(s); } catch (e) { /* 保留原样 */ }
    }
    // 有些聊天软件会把 https:// 吞掉一个斜杠（https:/）或整个双斜杠（https:）。
    s = s.replace(/\b(https?):\/(?!\/)/gi, '$1://');
    s = s.replace(/\b(https?):(?!\/)/gi, '$1://');
    return s.trim();
  }

  function trimUrl(value) {
    return String(value || '').replace(/[.,;:!?，。；：！？、…]+$/g, '');
  }

  function parseUrl(value) {
    var s = String(value || '').trim();
    if (!s) return null;
    if (s.indexOf('//') === 0) s = 'https:' + s;
    if (!/^[a-z][a-z0-9+.-]*:\/\//i.test(s)) s = 'https://' + s;
    try {
      var u = new URL(s);
      if (u.protocol !== 'http:' && u.protocol !== 'https:') return null;
      return u;
    } catch (e) {
      return null;
    }
  }

  function cleanHost(u) {
    return String((u && u.hostname) || '').toLowerCase().replace(/\.$/, '');
  }

  function pathParts(u) {
    var path = String((u && u.pathname) || '');
    try { path = decodeURIComponent(path); } catch (e) { /* 保留原样 */ }
    return path.split('/').filter(Boolean);
  }

  function biliId(value) {
    var s = String(value || '').trim().replace(/\.html?$/i, '');
    var m = s.match(BILI_ID);
    if (!m) return '';
    var id = m[1];
    if (/^bv/i.test(id)) return 'BV' + id.slice(2);
    return 'av' + id.slice(2);
  }

  function ytId(value) {
    var s = String(value || '').trim();
    try { s = decodeURIComponent(s); } catch (e) { /* 保留原样 */ }
    var m = s.match(/^([A-Za-z0-9_-]{11})(?:[?&#;].*)?$/);
    return m ? m[1] : '';
  }

  function biliFromUrl(u) {
    var host = cleanHost(u);
    if (SHORT_BILI_HOSTS[host]) {
      return { kind: 'bilibili', short: true, url: u.href, id: '' };
    }
    if (!(host === 'bilibili.com' || /\.bilibili\.com$/.test(host))) return null;
    var parts = pathParts(u);
    if (parts.length && BILI_PATH_TYPES[String(parts[0]).toLowerCase()]) {
      var id = biliId(parts[1] || '');
      if (id) return { kind: 'bilibili', id: id, short: false };
    }
    // player.bilibili.com 的 iframe 用 ?bvid= / ?aid= 传视频，不认这个会漏掉嵌入代码。
    var bvid = u.searchParams.get('bvid') || '';
    var fromQuery = biliId(bvid);
    if (fromQuery) return { kind: 'bilibili', id: fromQuery, short: false };
    var aid = (u.searchParams.get('aid') || '').trim();
    if (/^[0-9]{1,12}$/.test(aid)) return { kind: 'bilibili', id: 'av' + aid, short: false };
    return null;
  }

  function ytFromUrl(u) {
    var host = cleanHost(u);
    var parts = pathParts(u);
    if (host === 'youtu.be' || host === 'www.youtu.be') {
      var shortId = ytId(parts[0] || '');
      return shortId ? { kind: 'youtube', id: shortId, short: false } : null;
    }
    if (!(host === 'youtube.com' || /\.youtube\.com$/.test(host) ||
          host === 'youtube-nocookie.com' || /\.youtube-nocookie\.com$/.test(host))) return null;
    var first = String(parts[0] || '').toLowerCase();
    if (YT_PATH_TYPES[first] && parts[1]) {
      var pathId = ytId(parts[1]);
      if (pathId) return { kind: 'youtube', id: pathId, short: false };
    }
    // 一些老链接是 /watch/<ID>
    if (first === 'watch' && parts[1]) {
      var watchId = ytId(parts[1]);
      if (watchId) return { kind: 'youtube', id: watchId, short: false };
    }
    var queryId = ytId(u.searchParams.get('v') || '') ||
      ytId(u.searchParams.get('vi') || '') ||
      ytId(u.searchParams.get('video_id') || '');
    if (queryId) return { kind: 'youtube', id: queryId, short: false };
    var nested = u.searchParams.get('u');
    if (first === 'attribution_link' && nested) {
      var nestedUrl = parseUrl(nested.charAt(0) === '/' ? 'https://www.youtube.com' + nested : nested);
      if (nestedUrl) return ytFromUrl(nestedUrl);
    }
    return null;
  }

  function joinBrokenUrls(text) {
    // 聊天窗口把长链接折成两行时，ID 常单独落在下一行；只拼接已知前缀，避免误伤正文。
    text = text.replace(
      /((?:https?:\/\/|\/\/)?(?:[a-z0-9-]+\.)*(?:youtu\.be\/|youtube(?:-nocookie)?\.com\/(?:watch\?v=|shorts\/|embed\/|live\/|v\/|e\/)|bilibili\.com\/video\/))[ \t]*\r?\n[ \t]*(BV[0-9A-Za-z]{10}|av[0-9]{1,12}|[A-Za-z0-9_-]{11})(?![A-Za-z0-9_-])/gi,
      '$1$2'
    );
    return text.replace(
      /((?:https?:\/\/|\/\/)?(?:[a-z0-9-]+\.)*(?:b23\.tv\/|bili2233\.cn\/|bili22\.cn\/|bili23\.cn\/))[ \t]*\r?\n[ \t]*([A-Za-z0-9_-]{4,24})(?![A-Za-z0-9_-])/gi,
      '$1$2'
    );
  }

  function extract(raw) {
    var text = joinBrokenUrls(normalizeText(raw));
    if (!text) return [];
    var found = [];
    var seen = {};

    function add(candidate, index) {
      if (!candidate) return;
      var key = candidate.short
        ? 'short:' + candidate.url
        : candidate.kind + ':' + candidate.id;
      if (seen[key]) return;
      seen[key] = true;
      found.push({
        kind: candidate.kind,
        id: candidate.id || '',
        short: !!candidate.short,
        url: candidate.url || '',
        index: index
      });
    }

    var m;
    URL_RE.lastIndex = 0;
    while ((m = URL_RE.exec(text))) {
      // 避免把 notyoutube.com 这类域名里的 youtube.com 当成 URL 起点；
      // 带 scheme 的链接前面允许是中文标点或 -，但不能紧贴字母/数字。
      if (m.index > 0) {
        var prev = text.charAt(m.index - 1);
        var hasScheme = /^(?:https?:)?\/\//i.test(m[0]);
        if ((hasScheme ? /[A-Za-z0-9]/ : /[A-Za-z0-9.-]/).test(prev)) continue;
      }
      var candidateUrl = trimUrl(m[0]);
      var u = parseUrl(candidateUrl);
      if (!u) continue;
      add(biliFromUrl(u), m.index);
      add(ytFromUrl(u), m.index);
    }

    // 文本里直接写了 BV / av 号（即使链接被聊天软件截断）也认。
    BILI_TEXT_ID_RE.lastIndex = 0;
    while ((m = BILI_TEXT_ID_RE.exec(text))) {
      var id = biliId(m[1]);
      if (id) add({ kind: 'bilibili', id: id, short: false }, m.index);
    }

    // 只有整段文本就是一个 YouTube ID 时才把裸 ID 当视频，避免把普通 11 位字符串误判。
    var wholeYt = ytId(text.replace(/^[\s"'“”‘’]+|[\s"'“”‘’]+$/g, ''));
    if (wholeYt) add({ kind: 'youtube', id: wholeYt, short: false }, 0);

    YT_TEXT_ID_RE.lastIndex = 0;
    while ((m = YT_TEXT_ID_RE.exec(text))) {
      var yt = ytId(m[1]);
      if (yt) add({ kind: 'youtube', id: yt, short: false }, m.index);
    }

    // 也接受编辑器里已有的 @youtube(...) / @bilibili(...) 写法，方便改旧文章。
    EMBED_TEXT_RE.lastIndex = 0;
    while ((m = EMBED_TEXT_RE.exec(text))) {
      var kind = m[1].toLowerCase();
      var value = m[2].trim();
      if (kind === 'youtube') {
        var embedYt = ytId(value);
        if (embedYt) add({ kind: 'youtube', id: embedYt, short: false }, m.index);
      } else {
        var embedBili = biliId(value);
        if (embedBili) add({ kind: 'bilibili', id: embedBili, short: false }, m.index);
      }
    }

    found.sort(function (a, b) { return a.index - b.index; });
    return found.map(function (item) {
      return { kind: item.kind, id: item.id, short: item.short, url: item.url };
    });
  }

  var api = { extract: extract, normalizeText: normalizeText, parseUrl: parseUrl };
  if (typeof module !== 'undefined' && module.exports) module.exports = api;
  root.MyBlogVideoLink = api;
})(typeof window !== 'undefined' ? window : globalThis);
