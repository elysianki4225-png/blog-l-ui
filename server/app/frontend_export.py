"""把博客前台打包成可以直接上传到 Cloudflare Pages 的 ZIP。

为什么单独做一个模块：前台本身是纯静态的（HTML/CSS/JS），唯一需要和后端
说话的地方是 ``/api/*`` 和 ``/media/*``。导出时在 ``index.html`` 里写一行
``window.MYBLOG_API_BASE``，前台就会把这两类地址指回本站，页面其余部分
不用改任何一行代码。

ZIP 结构（就是 Pages 直传要的样子）::

    index.html
    _headers        # 静态资源长缓存 + 基础安全头
    _redirects      # SPA 回退：任何路径都回 index.html
    README.txt      # 三步上线说明
    static/shared/* # 前台用到的共享脚本与样式
    static/blog/*   # 前台自己的脚本与样式
"""
from __future__ import annotations

import html
import io
import json
import zipfile
from datetime import date
from pathlib import Path

from . import site_config
from .config import CONFIG

APP_DIR = Path(__file__).resolve().parent.parent / "static"
BLOG_DIR = APP_DIR / "blog"

# 前台页面用到的文件都在这里，别把没用的（比如 1MB 的世界地图）塞进包里；
# 正文字体优先使用常用字符子集，并保留原完整字库按需回退；两者及字体映射 CSS 都必须随包走。
SHARED_FILES = [
    "m3.css",
    "avatar-frame.css",
    "avatar-frame.js",
    "icons.js",
    "md.js",
    "theme.js",
    "turnstile.js",
    "icon.svg",
    "avatar-placeholder.jpg",
    "fonts/lxgw-wenkai.css",
    "fonts/lxgw-wenkai-lite-common.woff2",
    "fonts/lxgw-wenkai-lite-regular.woff2",  # 完整字库：文章遇到子集未覆盖字符时按需加载
    "fonts/OFL.txt",
]
BLOG_FILES = ["blog.css", "blog.js", "blocker-notice.js"]


def api_base(host: str, scheme: str) -> str:
    """导出时自动填好的接口地址：优先用站点配置里的博客域名。"""
    cfg = site_config.load()
    configured_host = site_config.clean_host(cfg.blog.host)
    if configured_host:
        # Old/directly-edited state files may not have gone through the admin
        # validator. Never place an invalid host into the exported CSP or HTML.
        if site_config.validate_host(configured_host):
            return ""
        return site_config.public_url(cfg, "blog")
    # site_config 状态文件可能还没写过（旧安装只有 config.json）；优先用
    # config.json 里的博客域名，别把当前后台域名当成前台 API 地址。
    h = site_config.clean_host(CONFIG.get("blog_host") or host or "")
    if not h or site_config.validate_host(h):
        return ""
    # config.json 的 https 是部署事实：后台可能从 Caddy 的明文回环端口
    # 收到请求（scheme=http），但对外博客仍是 HTTPS；只看请求协议会把
    # 静态 Pages 的 API 地址生成成 http://，浏览器按混合内容直接拦截。
    secure = bool(CONFIG.get("https", True)) or scheme == "https"
    return f"{'https' if secure else 'http'}://{h}"


def _headers_text(base: str) -> str:
    connect = "'self'" + (" " + base if base else "")
    return (
        "# Cloudflare Pages 使用的响应头\n"
        "/static/*\n"
        "  Cache-Control: public, max-age=31536000, immutable\n"
        "\n"
        "/*\n"
        "  X-Content-Type-Options: nosniff\n"
        "  Referrer-Policy: strict-origin-when-cross-origin\n"
        "  X-Frame-Options: SAMEORIGIN\n"
        "  Permissions-Policy: camera=(), microphone=(), geolocation=()\n"
        "  Content-Security-Policy: default-src 'self'; img-src 'self' data: blob: http: https:; "
        "media-src 'self' http: https: blob:; "
        # 文章自定义 JS 用 new Function 执行沙箱，静态托管的 CSP 必须放行 unsafe-eval；
        # 但不再放行任意 https 脚本，只允许本站和 Turnstile。
        "style-src 'self' 'unsafe-inline'; "
        "script-src 'self' 'unsafe-inline' 'unsafe-eval' https://challenges.cloudflare.com; "
        f"connect-src {connect} https://challenges.cloudflare.com; "
        "font-src 'self' data:; frame-src 'self' https:; child-src 'self' https:; "
        "frame-ancestors 'self'; base-uri 'self'\n"
    )


def _readme(base: str, host: str) -> str:
    return (
        "我的博客 · 前台静态包（Cloudflare Pages 直传）\n"
        "==============================================\n\n"
        f"接口地址已经填好：{base or '（未填，请手动补）'}\n\n"
        "上线三步：\n"
        "1. Cloudflare 控制台 → Workers & Pages → 创建 → Pages → 上传资源（Direct Upload），\n"
        "   把本 ZIP 原样拖进去即可，不需要构建命令，也不要设输出目录。\n"
        "2. 绑定域名后，回到本站后台「站点与访问 → 跨域访问」：\n"
        "   打开开关，模式选「白名单」，把 Pages 的域名（例如 https://blog.pages.dev）加进去。\n"
        "   不打开这个开关，Pages 上的页面会拿不到文章数据。\n"
        "3. 以后每改一次样式或前台逻辑，重新导出一份、覆盖上传即可。\n\n"
        "想换接口地址：编辑 index.html 里的 window.MYBLOG_API_BASE 即可。\n"
        "注意：如果本站开启了「入口人机验证」，静态托管上的页面无法完成验证流程，\n"
        "      这种情况请直接访问本站域名，或在后台关闭入口验证。\n"
        "媒体文件（图片 / 视频）仍由本站提供，不会跟着这个 ZIP 一起走。\n"
        f"本次导出的站点域名：{host or '（未知）'}\n"
    )


def build_zip(base: str, host: str) -> tuple[bytes, str]:
    index = (BLOG_DIR / "index.html").read_text(encoding="utf-8")
    # 站点图标允许后台自传；静态站指向后端 /favicon.ico，没配后端时退回内置图标
    icon_href = (base.rstrip("/") + "/favicon.ico") if base else "/static/shared/icon.svg"
    index = index.replace('<link rel="icon" href="/favicon.ico">',
                          f'<link rel="icon" href="{html.escape(icon_href, quote=True)}">', 1)
    if base:
        # Escape '<' at the HTML layer; a case-sensitive '</' replacement can be
        # bypassed with a mixed-case script end tag in a hostile Host header.
        safe_base = json.dumps(base, ensure_ascii=False).replace("<", "\\u003c")
        inject = '<script>window.MYBLOG_API_BASE = ' + safe_base + ';</script>'
        index = index.replace("<head>", "<head>\n" + inject, 1)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        zf.writestr("index.html", index)
        zf.writestr("_headers", _headers_text(base))
        zf.writestr("_redirects", "/*  /index.html  200\n")
        zf.writestr("README.txt", _readme(base, host))
        for name in BLOG_FILES:
            path = BLOG_DIR / name
            zf.write(path, f"static/blog/{name}")
        for name in SHARED_FILES:
            path = APP_DIR / "shared" / name
            zf.write(path, f"static/shared/{name}")
    stamp = date.today().strftime("%Y%m%d")
    return buf.getvalue(), f"myblog-frontend-{stamp}.zip"
