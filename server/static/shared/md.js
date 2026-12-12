/* 极简安全 Markdown 渲染器（无依赖，HTML 全部转义后白名单渲染） */
(function (global) {
  'use strict';

  function escapeHtml(s) {
    return String(s)
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;')
      .replace(/'/g, '&#39;');
  }

  // renderInline 先把整段文本转义，链接 / 图片语法里的 URL 也变成了
  // &amp; 这种实体。如果直接再 escapeHtml 一次，浏览器最终拿到的地址会是
  // ?a=1&amp;b=2（多一个 &amp;），带查询参数的链接和图片就会 404。
  function unescapeHtml(s) {
    return String(s)
      .replace(/&lt;/g, '<')
      .replace(/&gt;/g, '>')
      .replace(/&quot;/g, '"')
      .replace(/&#39;/g, "'")
      .replace(/&amp;/g, '&');
  }

  function sanitizeUrl(url) {
    const u = String(url || '').trim();
    if (/^(https?:|mailto:)/i.test(u)) return u;
    // //evil.com 会被浏览器当成站外地址；/\evil.com 在部分浏览器里也会归一成 //。
    // 站内相对路径只放行单斜杠、#、./、../，避免 Markdown 链接变成开放重定向。
    if (u.slice(0, 2) === '//' || (u.charAt(0) === '/' && u.charAt(1) === '\\')) return '#';
    if (/^(\/|#|\.\/|\.\.\/)/.test(u)) return u;
    return '#';
  }

  function renderInline(text) {
    let s = escapeHtml(text);
    // 行内代码
    s = s.replace(/`([^`\n]+)`/g, (_, c) => '<code>' + c + '</code>');
    // 图片 ![alt](src)
    s = s.replace(/!\[([^\]]*)\]\(([^)\s]+)(?:\s+"([^"]*)")?\)/g, function (_, alt, src) {
      // alt 已经是转义过的文本，不能重复转义；URL 先还原实体再统一转义一次。
      return '<img class="md-img" alt="' + alt + '" src="' + escapeHtml(sanitizeUrl(unescapeHtml(src))) + '" loading="lazy">';
    });
    // 链接 [text](href)
    s = s.replace(/\[([^\]]+)\]\(([^)\s]+)(?:\s+"([^"]*)")?\)/g, function (_, t, href) {
      const u = escapeHtml(sanitizeUrl(unescapeHtml(href)));
      const ext = /^https?:/i.test(u) ? ' target="_blank" rel="noopener noreferrer nofollow"' : '';
      return '<a href="' + u + '"' + ext + '>' + t + '</a>';
    });
    // 粗体 / 斜体 / 删除线
    s = s.replace(/\*\*([^*\n]+)\*\*/g, '<strong>$1</strong>');
    s = s.replace(/(^|[^*])\*([^*\n]+)\*/g, '$1<em>$2</em>');
    s = s.replace(/~~([^~\n]+)~~/g, '<del>$1</del>');
    return s;
  }

  /* ---------- B 站 / YouTube 嵌入 ---------- */
  var BV_RE = /^BV[0-9A-Za-z]{10}$/;
  var AV_RE = /^av[0-9]+$/i;
  var YT_RE = /^[A-Za-z0-9_-]{11}$/;

  function parseVideoLine(line) {
    var t = String(line || '').trim();
    var m = t.match(/^@(bilibili|youtube)\(([^)\s]+)\)$/i);
    if (m) {
      var kind = m[1].toLowerCase(), id = m[2];
      if (kind === 'bilibili' && (BV_RE.test(id) || AV_RE.test(id))) return { kind: kind, id: id };
      if (kind === 'youtube' && YT_RE.test(id)) return { kind: kind, id: id };
      return null;
    }
    m = t.match(/^https?:\/\/(?:www\.|m\.)?bilibili\.com\/video\/(BV[0-9A-Za-z]{10}|av[0-9]+)/i);
    if (m) return { kind: 'bilibili', id: m[1] };
    m = t.match(/^https?:\/\/(?:www\.|m\.)?youtube\.com\/(?:watch\?[^\s]*v=|shorts\/|embed\/)([A-Za-z0-9_-]{11})/i);
    if (m) return { kind: 'youtube', id: m[1] };
    m = t.match(/^https?:\/\/youtu\.be\/([A-Za-z0-9_-]{11})/i);
    if (m) return { kind: 'youtube', id: m[1] };
    return null;
  }

  function videoCardHTML(v) {
    var label = v.kind === 'bilibili' ? '哔哩哔哩' : 'YouTube';
    var poster = v.kind === 'youtube'
      ? '<img src="https://i.ytimg.com/vi/' + v.id + '/hqdefault.jpg" alt="" loading="lazy" referrerpolicy="no-referrer">'
      : '';
    return '<div class="embed-video embed-' + v.kind + '" data-embed="' + v.kind + '" data-id="' + v.id + '">' +
      '<button type="button" class="embed-play" aria-label="播放 ' + label + ' 视频">' +
      '<span class="embed-poster">' + poster + '<span class="embed-badge">' + label + '</span></span>' +
      '<span class="embed-playbtn" aria-hidden="true"><svg viewBox="0 0 24 24"><path d="M8 5v14l11-7z"/></svg></span>' +
      '</button></div>';
  }

  /* ---------- 音频文件 ---------- */
  var AUDIO_RE = /^@audio\(\s*([^)\s]+)\s*(?:"([^"]*)")?\s*\)\s*$/i;

  function parseAudioLine(line) {
    var m = String(line || '').trim().match(AUDIO_RE);
    if (!m) return null;
    var src = sanitizeUrl(m[1]);
    if (src === '#') return null;
    return { src: src, title: m[2] || '' };
  }

  function audioCardHTML(a) {
    var title = a.title || '音频';
    return '<figure class="embed-audio">' +
      '<div class="embed-audio-head">' +
        '<span class="embed-audio-badge">音频</span>' +
        '<span class="embed-audio-title">' + escapeHtml(title) + '</span>' +
        '<a class="embed-audio-dl" href="' + escapeHtml(a.src) + '" download rel="noopener noreferrer">下载</a>' +
      '</div>' +
      '<audio controls preload="metadata" playsinline src="' + escapeHtml(a.src) + '"></audio>' +
      '</figure>';
  }

  function playerSrc(kind, id) {
    if (kind === 'bilibili') {
      return AV_RE.test(id)
        ? 'https://player.bilibili.com/player.html?aid=' + encodeURIComponent(id.slice(2)) + '&autoplay=1&high_quality=1&danmaku=0'
        : 'https://player.bilibili.com/player.html?bvid=' + encodeURIComponent(id) + '&autoplay=1&high_quality=1&danmaku=0';
    }
    return 'https://www.youtube-nocookie.com/embed/' + encodeURIComponent(id) + '?autoplay=1&rel=0&modestbranding=1';
  }

  /* 点击封面才真正加载播放器：省流量、也不让第三方脚本常驻 */
  function bindEmbeds() {
    if (typeof document === 'undefined' || bindEmbeds.done) return;
    bindEmbeds.done = true;
    document.addEventListener('click', function (e) {
      var btn = e.target && e.target.closest ? e.target.closest('.embed-play') : null;
      if (!btn) return;
      var box = btn.closest('[data-embed]');
      if (!box || box.querySelector('iframe')) return;
      e.preventDefault();
      var src = playerSrc(box.getAttribute('data-embed'), box.getAttribute('data-id'));
      box.innerHTML = '<iframe src="' + src + '" title="视频播放器" loading="lazy" allow="accelerometer; autoplay; encrypted-media; gyroscope; picture-in-picture; fullscreen" allowfullscreen referrerpolicy="strict-origin-when-cross-origin"></iframe>';
    });
  }

  function renderMarkdown(src) {
    const input = String(src || '').replace(/\r\n?/g, '\n');
    // 1) 先摘出围栏代码块
    const codeBlocks = [];
    const withoutCode = input.replace(/```([a-zA-Z0-9_-]*)\n([\s\S]*?)```/g, function (_, lang, code) {
      codeBlocks.push({ lang: lang || '', code: code.replace(/\n$/, '') });
      return '\n@@CODE_BLOCK_' + (codeBlocks.length - 1) + '@@\n';
    });

    const lines = withoutCode.split('\n');
    const html = [];
    let i = 0;
    let paragraph = [];
    let listType = null; // 'ul' | 'ol'

    function flushParagraph() {
      if (paragraph.length) {
        html.push('<p>' + renderInline(paragraph.join(' ')) + '</p>');
        paragraph = [];
      }
    }
    function flushList() {
      if (listType) { html.push('</' + listType + '>'); listType = null; }
    }
    function flushAll() { flushParagraph(); flushList(); }

    while (i < lines.length) {
      const raw = lines[i];
      const line = raw.trimEnd();
      const trimmed = line.trim();

      const codeMatch = trimmed.match(/^@@CODE_BLOCK_(\d+)@@$/);
      if (codeMatch) {
        flushAll();
        const block = codeBlocks[Number(codeMatch[1])];
        // 文章正文里如果本来就写了一行 @@CODE_BLOCK_0@@，上面没有对应代码块；
        // 不判空会直接 TypeError，整篇文章渲染失败。
        if (block) {
          html.push('<pre><code' + (block.lang ? ' data-lang="' + escapeHtml(block.lang) + '"' : '') + '>' + escapeHtml(block.code) + '</code></pre>');
        } else {
          html.push('<p>' + escapeHtml(trimmed) + '</p>');
        }
        i++; continue;
      }
      if (!trimmed) { flushAll(); i++; continue; }

      let m;
      const video = parseVideoLine(trimmed);
      if (video) {
        flushAll();
        html.push(videoCardHTML(video));
        i++; continue;
      }
      const audio = parseAudioLine(trimmed);
      if (audio) {
        flushAll();
        html.push(audioCardHTML(audio));
        i++; continue;
      }
      if ((m = trimmed.match(/^(#{1,6})\s+(.*)$/))) {
        flushAll();
        const level = m[1].length;
        html.push('<h' + level + '>' + renderInline(m[2]) + '</h' + level + '>');
        i++; continue;
      }
      if (/^(-{3,}|\*{3,}|_{3,})$/.test(trimmed)) { flushAll(); html.push('<hr>'); i++; continue; }

      if ((m = trimmed.match(/^>\s?(.*)$/))) {
        flushAll();
        const quoteLines = [m[1]];
        while (i + 1 < lines.length && /^>\s?/.test(lines[i + 1].trim())) {
          i++; quoteLines.push(lines[i].trim().replace(/^>\s?/, ''));
        }
        html.push('<blockquote>' + renderInline(quoteLines.join(' ')) + '</blockquote>');
        i++; continue;
      }

      if ((m = trimmed.match(/^[-*+]\s+(.*)$/))) {
        flushParagraph();
        if (listType !== 'ul') { flushList(); html.push('<ul>'); listType = 'ul'; }
        html.push('<li>' + renderInline(m[1]) + '</li>');
        i++; continue;
      }
      if ((m = trimmed.match(/^\d+[.)]\s+(.*)$/))) {
        flushParagraph();
        if (listType !== 'ol') { flushList(); html.push('<ol>'); listType = 'ol'; }
        html.push('<li>' + renderInline(m[1]) + '</li>');
        i++; continue;
      }

      flushList();
      paragraph.push(trimmed);
      i++;
    }
    flushAll();
    return html.join('\n');
  }

  if (typeof document !== 'undefined') bindEmbeds();

  const api = { renderMarkdown, escapeHtml, sanitizeUrl, parseVideoLine, playerSrc, parseAudioLine };
  if (typeof module !== 'undefined' && module.exports) module.exports = api;
  global.MyBlogMarkdown = api;
})(typeof window !== 'undefined' ? window : globalThis);
