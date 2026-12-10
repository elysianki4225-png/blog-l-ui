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

import io
import json
import zipfile
from datetime import date
from pathlib import Path

from . import site_config
from .config import CONFIG

APP_DIR = Path(__file__).resolve().parent.parent / "static"
BLOG_DIR = APP_DIR / "blog"

# 前台页面用到的文件都在这里，别把没用的（比如 1MB 的世界地图）塞进包里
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
]
BLOG_FILES = ["blog.css", "blog.js", "blocker-notice.js"]


def api_base(host: str, scheme: str) -> str:
    """导出时自动填好的接口地址：优先用站点配置里的博客域名。"""
    cfg = site_config.load()
    h = (cfg.blog_host or "").strip().lower()
    if not h:
        h = (host or "").strip().lower()
    if not h:
        return ""
    https = bool(CONFIG.get("https", scheme == "https")) and (cfg.tls_mode or "auto") != "off"
    scheme = "https" if https else "http"
    port = cfg.https_port if https else cfg.http_port
    default_port = 443 if https else 80
    if ":" not in h and port and int(port) != default_port:
        h = f"{h}:{port}"
    return f"{scheme}://{h}"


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
        "  Content-Security-Policy: default-src 'self'; img-src 'self' data: blob: https:; "
        # 文章自定义 JS 用 new Function 执行沙箱，静态托管的 CSP 必须放行 unsafe-eval
        "style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline' 'unsafe-eval' https:; "
        f"connect-src {connect} https:; font-src 'self' data:; frame-src https:; base-uri 'self'\n"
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
    index = index.replace('<link rel="icon" href="/favicon.ico" type="image/svg+xml">',
                          '<link rel="icon" href="/static/shared/icon.svg" type="image/svg+xml">', 1)
    if base:
        inject = '<script>window.MYBLOG_API_BASE = ' + json.dumps(base) + ';</script>'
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
