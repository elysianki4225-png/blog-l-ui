"""站点接入配置：域名 / 端口 / TLS 三模式（生成 Caddyfile 由 root 助手应用）

三种 TLS 模式，正好对应 Cloudflare 的三种 SSL 设置：
  off       —— 源站只跑 HTTP，配合 CF「Flexible」（不套小黄云直连也用它）
  internal  —— 源站用自签证书，配合 CF「Full」（小黄云下最省事的一种）
  auto      —— Caddy 自动申请 Let's Encrypt 证书，配合 CF「Full (strict)」或直连

为什么应用配置要 root：改的是 /etc/caddy/Caddyfile 并 reload caddy。
面板只负责写 desired state（data/site_config.json）+ 触发一次应用请求；
install.sh 会装一个 systemd path + oneshot 服务，以 root 身份校验并热重载，
失败自动回滚并写状态文件，面板轮询这个状态显示结果。
"""
from __future__ import annotations

import ipaddress
import json
import re
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Optional

from .config import CONFIG, CONFIG_FILE, DATA_DIR

STATE_FILE = DATA_DIR / "site_config.json"
REQUEST_FILE = DATA_DIR / "site_apply_request.json"
STATUS_FILE = DATA_DIR / "site_apply_status.json"
HELPER_UNITS = (Path("/etc/systemd/system/myblog-site.path"), Path("/etc/systemd/system/myblog-site.service"))

HOST_RE = re.compile(r"^(?=.{1,253}$)([a-zA-Z0-9]([a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?\.)+[a-zA-Z]{2,63}$")
TLS_MODES = ("off", "internal", "auto")
CF_PORTS = {80, 443, 8080, 8443, 2052, 2053, 2082, 2083, 2086, 2087, 2095, 2096}


@dataclass
class SiteConfig:
    blog_host: str = ""
    admin_host: str = ""
    app_port: int = 8000          # 源站 uvicorn 端口（Caddy 反代到这里）
    http_port: int = 80           # 对外 HTTP 端口
    https_port: int = 443         # 对外 HTTPS 端口
    tls_mode: str = "auto"        # off | internal | auto
    cf_proxy: bool = False        # 域名是否套了 Cloudflare 小黄云
    le_email: str = ""            # ACME 邮箱（可选）
    updated_at: str = ""


def _defaults() -> SiteConfig:
    cfg = SiteConfig()
    cfg.blog_host = (CONFIG.get("blog_host") or "").strip().lower()
    cfg.admin_host = (CONFIG.get("admin_host") or "").strip().lower()
    return cfg


def load() -> SiteConfig:
    base = _defaults()
    if STATE_FILE.is_file():
        try:
            data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
            for key, value in data.items():
                if hasattr(base, key) and value not in (None, ""):
                    setattr(base, key, value)
        except Exception:
            pass
    return base


def save(cfg: SiteConfig) -> None:
    """只写 desired state；等 Caddy 真正应用成功后，root 助手才会改 config.json。"""
    cfg.updated_at = time.strftime("%Y-%m-%dT%H:%M:%S")
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps(asdict(cfg), ensure_ascii=False, indent=2), encoding="utf-8")


# ---------- 校验 ----------
def clean_host(value: str) -> str:
    host = (value or "").strip().lower()
    host = re.sub(r"^https?://", "", host).split("/")[0].split(":")[0]
    return host


def validate_host(host: str) -> Optional[str]:
    if not host:
        return "域名不能为空"
    if host in ("localhost",):
        return None
    try:
        ipaddress.ip_address(host)
        return "请填域名（如 blog.example.com），不要填 IP"
    except ValueError:
        pass
    if not HOST_RE.match(host):
        return f"域名格式不对：{host}"
    return None


def validate(cfg: SiteConfig) -> list[str]:
    errors: list[str] = []
    cfg.blog_host = clean_host(cfg.blog_host)
    cfg.admin_host = clean_host(cfg.admin_host)
    for name, value in (("博客域名", cfg.blog_host), ("后台域名", cfg.admin_host)):
        err = validate_host(value)
        if err:
            errors.append(f"{name}：{err}")
    if cfg.blog_host and cfg.blog_host == cfg.admin_host:
        errors.append("博客域名和后台域名不能相同（两者需要独立配置、互不干扰）")
    for name, port in (("源站端口", cfg.app_port), ("HTTP 端口", cfg.http_port), ("HTTPS 端口", cfg.https_port)):
        if not isinstance(port, int) or not (1 <= port <= 65535):
            errors.append(f"{name}不在 1–65535 之间")
    if cfg.app_port == cfg.http_port or cfg.app_port == cfg.https_port:
        errors.append("源站端口不能和对外端口重复")
    if cfg.http_port == cfg.https_port:
        errors.append("HTTP 和 HTTPS 对外端口不能相同")
    if cfg.tls_mode not in TLS_MODES:
        errors.append("TLS 模式只能是 off / internal / auto")
    if cfg.le_email and not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", cfg.le_email):
        errors.append("ACME 邮箱格式不对")
    if cfg.cf_proxy:
        if cfg.http_port not in CF_PORTS:
            errors.append(f"套了小黄云时 HTTP 端口只能是 Cloudflare 支持的端口（{', '.join(map(str, sorted(CF_PORTS)))}）")
        if cfg.tls_mode != "off" and cfg.https_port not in CF_PORTS:
            errors.append(f"套了小黄云时 HTTPS 端口只能是 Cloudflare 支持的端口（{', '.join(map(str, sorted(CF_PORTS)))}）")
    return errors


def warnings(cfg: SiteConfig) -> list[str]:
    """不阻止保存、但需要站长知道的风险提示。"""
    out: list[str] = []
    if cfg.cf_proxy and cfg.tls_mode == "auto":
        out.append("小黄云 + 自动证书：Cloudflare 会挡住 TLS-ALPN 校验，Let's Encrypt 很可能签不下来。建议改成「② 自签 HTTPS + Full」，或在 Cloudflare 后台用源站证书。")
    if not cfg.cf_proxy and cfg.tls_mode == "off":
        out.append("没套小黄云又用 HTTP 明文：浏览器会提示不安全，建议至少用「② 自签」或「③ 自动证书」。")
    if cfg.http_port not in (80, 443) or cfg.https_port not in (80, 443):
        if not cfg.cf_proxy:
            out.append(f"用了非标准端口：访问时要带端口号（HTTP {cfg.http_port} / HTTPS {cfg.https_port}）。")
    return out


# ---------- Caddyfile ----------
SEC_HEADERS = (
    '\theader {\n'
    '\t\tX-Content-Type-Options "nosniff"\n'
    '\t\tReferrer-Policy "strict-origin-when-cross-origin"\n'
    '\t\t-Server\n'
    '\t}\n'
)

ACME_ISSUERS = (
    "\ttls {\n"
    "\t\tissuer acme {\n"
    "\t\t\tdir https://acme-v02.api.letsencrypt.org/directory\n"
    "\t\t}\n"
    "\t\tissuer acme {\n"
    "\t\t\tdir https://api.buypass.com/acme/directory\n"
    "\t\t}\n"
    "\t}\n"
)


def build_caddyfile(cfg: SiteConfig) -> str:
    """按三种 TLS 模式生成 Caddyfile（和 install.sh 生成的保持同一套安全头）。"""
    app = f"127.0.0.1:{cfg.app_port}"
    lines: list[str] = ["# 我的博客 —— 由后台「站点与访问」生成（root 助手应用）", "{", "\tadmin localhost:2019"]

    def site_block(host: str, *, admin: bool) -> str:
        if cfg.tls_mode == "off":
            addr = f"http://{host}" + (f":{cfg.http_port}" if cfg.http_port != 80 else "")
        else:
            addr = f"https://{host}" + (f":{cfg.https_port}" if cfg.https_port != 443 else "")
        out = [f"{addr} {{"]
        if cfg.tls_mode == "internal":
            out.append("\ttls internal")
        elif cfg.tls_mode == "auto":
            out.append(ACME_ISSUERS.rstrip())
        out.append("\tencode zstd gzip")
        out.append(f"\treverse_proxy {app}")
        if cfg.tls_mode != "off":
            out.append('\theader Strict-Transport-Security "max-age=31536000"')
        out.append(SEC_HEADERS.rstrip())
        out.append("}")
        return "\n".join(out)

    if cfg.le_email:
        lines.append(f"\temail {cfg.le_email}")
    lines.append("}")
    lines.append("")
    lines.append(site_block(cfg.blog_host, admin=False))
    lines.append("")
    lines.append(site_block(cfg.admin_host, admin=True))
    lines.append("")
    return "\n".join(lines)


# ---------- 应用（root 助手） ----------
def helper_installed() -> bool:
    return all(p.exists() for p in HELPER_UNITS[:1])


def request_apply(requested_by: str = "admin") -> dict:
    """写一个应用请求；systemd path 单元会以 root 跑 site_apply.sh。"""
    payload = {"requested_at": time.strftime("%Y-%m-%dT%H:%M:%S"), "by": requested_by}
    REQUEST_FILE.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return payload


def read_status() -> dict:
    if not STATUS_FILE.is_file():
        return {"state": "never", "detail": "还没有应用过"}
    try:
        return json.loads(STATUS_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {"state": "unknown", "detail": "状态文件读取失败"}


def snapshot() -> dict:
    cfg = load()
    return {
        "config": asdict(cfg),
        "errors": validate(cfg),
        "warnings": warnings(cfg),
        "caddyfile": build_caddyfile(cfg),
        "current": {
            "blog_host": (CONFIG.get("blog_host") or ""),
            "admin_host": (CONFIG.get("admin_host") or ""),
            "https": bool(CONFIG.get("https")),
        },
        "helper_installed": helper_installed(),
        "status": read_status(),
        "app_port": cfg.app_port,
    }


def apply_hosts_to_config(cfg: SiteConfig) -> None:
    """（root 助手在 Caddy 校验通过后调用）把域名写进 config.json，应用 10 秒内自动生效。"""
    https = cfg.tls_mode != "off" or cfg.cf_proxy
    raw = {}
    try:
        if CONFIG_FILE.is_file():
            raw = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
    except Exception:
        raw = {}
    raw.update({"blog_host": cfg.blog_host, "admin_host": cfg.admin_host, "https": https})
    CONFIG_FILE.write_text(json.dumps(raw, ensure_ascii=False, indent=2), encoding="utf-8")


def write_status(state: str, detail: str, cfg: Optional[SiteConfig] = None) -> None:
    payload = {
        "state": state,
        "detail": detail,
        "at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "config": asdict(cfg) if cfg else None,
    }
    STATUS_FILE.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def _main(argv: list[str]) -> int:
    import argparse
    import sys

    parser = argparse.ArgumentParser(description="生成 / 应用站点配置（root 助手调用）")
    parser.add_argument("--render", metavar="PATH", help="把生成的 Caddyfile 写到这个路径")
    parser.add_argument("--write-config", action="store_true", help="把域名写进 config.json")
    parser.add_argument("--status", choices=["ok", "fail"], help="写应用状态")
    parser.add_argument("--detail", default="", help="状态说明")
    args = parser.parse_args(argv)

    cfg = load()
    errors = validate(cfg)
    if args.render:
        Path(args.render).write_text(build_caddyfile(cfg), encoding="utf-8")
        if errors:
            print("配置有问题：" + "；".join(errors), file=sys.stderr)
            return 2
    if args.write_config:
        if errors:
            print("配置有问题，拒绝写入：" + "；".join(errors), file=sys.stderr)
            return 2
        apply_hosts_to_config(cfg)
    if args.status:
        write_status(args.status, args.detail or ("已应用" if args.status == "ok" else "应用失败"), cfg)
    if not (args.render or args.write_config or args.status):
        parser.print_help()
    return 0


if __name__ == "__main__":
    import sys

    sys.exit(_main(sys.argv[1:]))
