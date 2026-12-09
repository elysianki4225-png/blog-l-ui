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

  function sanitizeUrl(url) {
    const u = String(url || '').trim();
    if (/^(https?:|mailto:)/i.test(u)) return u;
    if (/^(\/|#|\.\/|\.\.\/)/.test(u)) return u;
    return '#';
  }

  function renderInline(text) {
    let s = escapeHtml(text);
    // 行内代码
    s = s.replace(/`([^`\n]+)`/g, (_, c) => '<code>' + c + '</code>');
    // 图片 ![alt](src)
    s = s.replace(/!\[([^\]]*)\]\(([^)\s]+)(?:\s+"([^"]*)")?\)/g, function (_, alt, src) {
      return '<img class="md-img" alt="' + escapeHtml(alt) + '" src="' + escapeHtml(sanitizeUrl(src)) + '" loading="lazy">';
    });
    // 链接 [text](href)
    s = s.replace(/\[([^\]]+)\]\(([^)\s]+)(?:\s+"([^"]*)")?\)/g, function (_, t, href) {
      const u = escapeHtml(sanitizeUrl(href));
      const ext = /^https?:/i.test(u) ? ' target="_blank" rel="noopener noreferrer nofollow"' : '';
      return '<a href="' + u + '"' + ext + '>' + t + '</a>';
    });
    // 粗体 / 斜体 / 删除线
    s = s.replace(/\*\*([^*\n]+)\*\*/g, '<strong>$1</strong>');
    s = s.replace(/(^|[^*])\*([^*\n]+)\*/g, '$1<em>$2</em>');
    s = s.replace(/~~([^~\n]+)~~/g, '<del>$1</del>');
    return s;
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
        html.push('<pre><code' + (block.lang ? ' data-lang="' + escapeHtml(block.lang) + '"' : '') + '>' + escapeHtml(block.code) + '</code></pre>');
        i++; continue;
      }
      if (!trimmed) { flushAll(); i++; continue; }

      let m;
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

  const api = { renderMarkdown, escapeHtml, sanitizeUrl };
  if (typeof module !== 'undefined' && module.exports) module.exports = api;
  global.MyBlogMarkdown = api;
})(typeof window !== 'undefined' ? window : globalThis);
