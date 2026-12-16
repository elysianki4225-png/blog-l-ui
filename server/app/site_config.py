"""站点接入配置：每个域名独立的端口 / TLS / 小黄云（生成 Caddyfile 由 root 助手应用）

博客前台和管理员后台是两个独立入口，可以分别配置：
  host              —— 该入口的域名
  http_port         —— 该入口对外 HTTP 端口
  https_port        —— 该入口对外 HTTPS 端口
  tls_mode          —— off / internal / auto / origin
  cf_proxy          —— 该域名是否套了 Cloudflare 小黄云
  cf_ssl_mode       —— Cloudflare Zone 上对应的 SSL 档位（面板只做检测 / 顺手设置）
  cf_always_https   —— Cloudflare Zone 的 Always Use HTTPS（同上）

四种 TLS 模式，覆盖 Cloudflare 的三种 SSL 设置 + 直连：
  off       —— 源站只跑 HTTP，配合 CF「Flexible」（不套小黄云直连也用它）
  internal  —— 源站用自签证书，配合 CF「Full」（小黄云下临时用）
  auto      —— Caddy 自动申请 Let's Encrypt 证书，配合 CF「Full (strict)」或直连
  origin    —— Cloudflare Origin CA 源站证书（自己上传 PEM），配合「Full (strict)」最省心

为什么应用配置要 root：改的是 /etc/caddy/Caddyfile 并 reload caddy。
面板只负责写 desired state（data/site_config.json）+ 触发一次应用请求；
install.sh 会装一个 systemd path + oneshot 服务，以 root 身份校验并热重载，
失败自动回滚并写状态文件，面板轮询这个状态显示结果。

"""
from __future__ import annotations

import ipaddress
import json
import os
import re
import stat
import tempfile
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Optional

from .config import CONFIG, CONFIG_FILE, DATA_DIR

STATE_FILE = DATA_DIR / "site_config.json"
REQUEST_FILE = DATA_DIR / "site_apply_request.json"
STATUS_FILE = DATA_DIR / "site_apply_status.json"
HELPER_UNITS = (Path("/etc/systemd/system/myblog-site.path"), Path("/etc/systemd/system/myblog-site.service"))

HOST_RE = re.compile(r"^(?=.{1,253}$)([a-zA-Z0-9]([a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?\.)+[a-zA-Z]{2,63}$")
TLS_MODES = ("off", "internal", "auto", "origin")
CF_SSL_MODES = ("off", "flexible", "full", "strict")
# 每个入口的 key / 界面标签 / 生成 Caddyfile 时的注释
DOMAINS = (("blog", "博客前台", "访客入口"), ("admin", "管理员后台", "管理员入口"))
# 单独放一个子目录：root 助手只需把这个目录放开给 caddy 用户，数据库等文件仍保持私有
ORIGIN_DIR = DATA_DIR / "origin"
ORIGIN_CERT_FILE = ORIGIN_DIR / "origin_cert.pem"
ORIGIN_KEY_FILE = ORIGIN_DIR / "origin_key.pem"

# Cloudflare 官方公布的出口 IP 段（https://www.cloudflare.com/ips/）：
# 套了小黄云后，源站看到的连接来自这些地址，用它们 + CF-Connecting-IP 才能还原访客真实 IP。
CF_IPV4 = (
    "173.245.48.0/20", "103.21.244.0/22", "103.22.200.0/22", "103.31.4.0/22",
    "141.101.64.0/18", "108.162.192.0/18", "190.93.240.0/20", "188.114.96.0/20",
    "197.234.240.0/22", "198.41.128.0/17", "162.158.0.0/15", "104.16.0.0/13",
    "104.24.0.0/14", "172.64.0.0/13", "131.0.72.0/22",
)
CF_IPV6 = (
    "2400:cb00::/32", "2606:4700::/32", "2803:f800::/32", "2405:b500::/32",
    "2405:8100::/32", "2a06:98c0::/29", "2c0f:f248::/32",
)
# Cloudflare 边缘直接接受的「访客端口」白名单，HTTP 和 HTTPS 分开。
# 回源端口不受这张表限制：Origin Rules 可以把回源端口改成 1–65535 的任意端口。
CF_HTTP_PORTS = {80, 8080, 8880, 2052, 2082, 2086, 2095}
CF_HTTPS_PORTS = {443, 8443, 2053, 2083, 2087, 2096}
# Cloudflare 的 Zone SSL 档位与源站 TLS 的兼容关系：Flexible 只能回源 http；
# Full 接受自签；Full (strict) 必须是浏览器 / 系统信任的证书（Origin CA 或 LE）。
CF_SSL_TLS = {
    "off": {"off", "internal", "auto", "origin"},
    "flexible": {"off"},
    "full": {"internal", "auto", "origin"},
    "strict": {"auto", "origin"},
}


@dataclass
class DomainConfig:
    """一个入口（博客前台或管理员后台）的独立接入配置。"""
    host: str = ""
    http_port: int = 80                 # 该域名对外 HTTP 端口
    https_port: int = 443               # 该域名对外 HTTPS 端口
    tls_mode: str = "auto"              # off | internal | auto | origin
    cf_proxy: bool = False              # 该域名是否套了 Cloudflare 小黄云
    cf_ssl_mode: str = ""               # 空 = 不在面板里改；off/flexible/full/strict
    cf_always_https: Optional[bool] = None  # None = 不在面板里改


@dataclass
class SiteConfig:
    blog: DomainConfig = field(default_factory=DomainConfig)
    admin: DomainConfig = field(default_factory=DomainConfig)
    app_port: int = 8080                # 源站 uvicorn 端口（由安装脚本的 MYBLOG_PORT 决定）
    le_email: str = ""                  # ACME 邮箱（可选，两个域名共用）
    updated_at: str = ""

    # Read-only aliases retained for older scripts and templates.
    @property
    def blog_host(self) -> str:
        return self.blog.host

    @property
    def admin_host(self) -> str:
        return self.admin.host

    @property
    def http_port(self) -> int:
        return self.blog.http_port

    @property
    def https_port(self) -> int:
        return self.blog.https_port

    @property
    def tls_mode(self) -> str:
        return self.blog.tls_mode

    @property
    def cf_proxy(self) -> bool:
        return self.blog.cf_proxy

    def domain(self, key: str) -> DomainConfig:
        return self.blog if key == "blog" else self.admin

    def domains(self):
        """按固定顺序返回 (key, 中文名称, 域名配置)。"""
        return [(key, label, self.domain(key)) for key, label, _tag in DOMAINS]


def _defaults() -> SiteConfig:
    cfg = SiteConfig()
    cfg.blog.host = clean_host(CONFIG.get("blog_host") or "")
    cfg.admin.host = clean_host(CONFIG.get("admin_host") or "")
    try:
        cfg.app_port = int(CONFIG.get("app_port") or 8080)
    except (TypeError, ValueError):
        cfg.app_port = 8080
    return cfg


def _atomic_write(path: Path, text: str, default_mode: int = 0o600) -> None:
    """原子写文件，强制使用调用方指定权限并尽量保留原文件属主。

    这些文件有的由 root 助手写（config.json 里含 Telegram / CF Token），如果 replace 后
    变成 root:root 0644，应用重启就再也读不到自己的配置了；反过来，也不能沿用旧的
    过宽权限，因此权限总是按 default_mode 收紧，而不继承原文件 mode。
    """
    # mkstemp 用 O_EXCL + 随机名，避免 root 助手被诱导写穿固定名字的 .tmp 符号链接
    fd, tmp_name = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=str(path.parent))
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        try:
            st = path.stat()
            os.chmod(tmp, default_mode)
            try:
                os.chown(tmp, st.st_uid, st.st_gid)
            except OSError:
                # 非 root 时 chown 可能被拒；至少退回父目录属主，别把文件留成别的用户
                try:
                    parent = path.parent.stat()
                    os.chown(tmp, parent.st_uid, parent.st_gid)
                except OSError:
                    pass
        except OSError:
            try:
                os.chmod(tmp, default_mode)
                parent = path.parent.stat()
                try:
                    os.chown(tmp, parent.st_uid, parent.st_gid)
                except OSError:
                    pass
            except OSError:
                pass
        tmp.replace(path)
    finally:
        try:
            tmp.unlink()
        except OSError:
            pass


def _as_int(value, fallback: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return fallback


def _as_bool(value, fallback: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "on", "yes")
    if value is None:
        return fallback
    return bool(value)


def _as_tristate(value) -> Optional[bool]:
    if value is None or value == "":
        return None
    return _as_bool(value)


def _apply_domain(base: DomainConfig, raw: dict) -> None:
    if not isinstance(raw, dict):
        return
    if "host" in raw:
        base.host = clean_host(str(raw.get("host") or ""))
    for key in ("http_port", "https_port"):
        if key in raw:
            setattr(base, key, _as_int(raw.get(key), getattr(base, key)))
    if "tls_mode" in raw:
        base.tls_mode = str(raw.get("tls_mode") or "").strip().lower()
    if "cf_proxy" in raw:
        base.cf_proxy = _as_bool(raw.get("cf_proxy"))
    if "cf_ssl_mode" in raw:
        base.cf_ssl_mode = str(raw.get("cf_ssl_mode") or "").strip().lower()
    if "cf_always_https" in raw:
        base.cf_always_https = _as_tristate(raw.get("cf_always_https"))


def load() -> SiteConfig:
    base = _defaults()
    if not STATE_FILE.is_file():
        return base
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except Exception:
        return base
    if not isinstance(data, dict):
        return base

    # 新格式：每个域名分别配置；旧格式是一组扁平字段同时作用于两个域名。
    if isinstance(data.get("blog"), dict) or isinstance(data.get("admin"), dict):
        _apply_domain(base.blog, data.get("blog") or {})
        _apply_domain(base.admin, data.get("admin") or {})
    else:
        for key in ("http_port", "https_port", "tls_mode", "cf_proxy"):
            if key not in data:
                continue
            if key in ("http_port", "https_port"):
                value = _as_int(data[key], getattr(base.blog, key))
            elif key == "cf_proxy":
                value = _as_bool(data[key])
            else:
                value = str(data[key] or "").strip().lower()
            setattr(base.blog, key, value)
            setattr(base.admin, key, value)
        if "blog_host" in data:
            base.blog.host = clean_host(str(data.get("blog_host") or ""))
        if "admin_host" in data:
            base.admin.host = clean_host(str(data.get("admin_host") or ""))

    if "app_port" in data:
        base.app_port = _as_int(data.get("app_port"), base.app_port)

    # 部署实际启动 uvicorn 的端口保存在 config.json；它覆盖站点状态文件中的值，
    # 避免反代误指向未监听的端口。
    installed_port = _as_int(CONFIG.get("app_port"), 0)
    if 1 <= installed_port <= 65535:
        base.app_port = installed_port

    if "le_email" in data:
        base.le_email = str(data.get("le_email") or "")
    if "updated_at" in data:
        base.updated_at = str(data.get("updated_at") or "")
    return base


def to_dict(cfg: SiteConfig) -> dict:
    """Serialize the current nested shape and retain flat aliases for older readers."""
    data = asdict(cfg)
    data.update({
        "blog_host": cfg.blog.host,
        "admin_host": cfg.admin.host,
        "app_port": cfg.app_port,
        "http_port": cfg.blog.http_port,
        "https_port": cfg.blog.https_port,
        "tls_mode": cfg.blog.tls_mode,
        "cf_proxy": cfg.blog.cf_proxy,
        "le_email": cfg.le_email,
    })
    return data


def save(cfg: SiteConfig) -> None:
    """只写 desired state；等 Caddy 真正应用成功后，root 助手才会改 config.json。"""
    cfg.updated_at = time.strftime("%Y-%m-%dT%H:%M:%S")
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    # systemd path 会监听这个文件；直接 write_text 可能让 root 助手读到半截 JSON，
    # 这里用临时文件 + 原子 replace，保证它看到的永远是完整配置
    _atomic_write(STATE_FILE, json.dumps(to_dict(cfg), ensure_ascii=False, indent=2), 0o600)
    try:
        from . import cors
        cors.invalidate_cache()   # 域名变了，同源判断要立刻用新域名
    except Exception:
        pass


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


def _port_error(label: str, name: str, port) -> Optional[str]:
    if not isinstance(port, int) or not (1 <= port <= 65535):
        return f"{label}：{name}不在 1–65535 之间"
    return None


def validate(cfg: SiteConfig) -> list[str]:
    errors: list[str] = []
    for _key, label, domain in cfg.domains():
        domain.host = clean_host(domain.host)
        err = validate_host(domain.host)
        if err:
            errors.append(f"{label}：{err}")

    if cfg.blog.host and cfg.blog.host == cfg.admin.host:
        errors.append("博客前台域名和管理员后台域名不能相同（两者需要独立配置、互不干扰）")

    if not isinstance(cfg.app_port, int) or not (1 <= cfg.app_port <= 65535):
        errors.append("源站端口不在 1–65535 之间")

    for _key, label, domain in cfg.domains():
        for name, port in (("HTTP 端口", domain.http_port), ("HTTPS 端口", domain.https_port)):
            err = _port_error(label, name, port)
            if err:
                errors.append(err)
        if domain.http_port == domain.https_port:
            errors.append(f"{label}：HTTP 和 HTTPS 对外端口不能相同")
        if domain.tls_mode not in TLS_MODES:
            errors.append(f"{label}：TLS 模式只能是 off / internal / auto / origin")
        if domain.cf_ssl_mode and domain.cf_ssl_mode not in CF_SSL_MODES:
            errors.append(f"{label}：Cloudflare SSL 档位只能是 off / flexible / full / strict（或留空）")
        if domain.cf_proxy:
            # 回源端口可以任意：Cloudflare 的 Origin Rules 能把边缘 443 / 80
            # 改写到自定义回源端口；不在白名单只是需要手动配规则，不拦保存。
            if domain.cf_ssl_mode:
                allowed = CF_SSL_TLS.get(domain.cf_ssl_mode, set())
                if domain.tls_mode not in allowed:
                    errors.append(
                        f"{label}：Cloudflare SSL 是 {domain.cf_ssl_mode}，但源站 TLS 是 {domain.tls_mode}，"
                        "两边对不上（Flexible 需要源站 HTTP；Full 需要自签 / 有效 HTTPS；Full (strict) 需要有效证书）"
                    )
            if domain.cf_ssl_mode == "off" and domain.cf_always_https is True:
                errors.append(f"{label}：Cloudflare SSL 关了，不能再要求 Always Use HTTPS")
        # 灰云时 CF 不终止 TLS，SSL / Always HTTPS 只是留作以后开橙云用，不拦保存

    # 两个域名可能共用同一个监听端口：同一种协议可以共用 listener，HTTP 和 HTTPS
    # 混在同一个端口上则 Caddy 无法同时绑定，必须拦下。
    listeners: dict[int, tuple[str, str]] = {}
    for _key, label, domain in cfg.domains():
        scheme = "http" if domain.tls_mode == "off" else "https"
        port = domain.http_port if scheme == "http" else domain.https_port
        if port in listeners and listeners[port][0] != scheme:
            other_scheme, other_label = listeners[port]
            errors.append(
                f"{label}和{other_label}都要监听端口 {port}，但一个是 {scheme.upper()}、一个是 {other_scheme.upper()}；"
                "同一个端口不能同时跑 HTTP 和 HTTPS，请给其中一个换端口"
            )
        else:
            listeners.setdefault(port, (scheme, label))
    if cfg.app_port in listeners:
        label = listeners[cfg.app_port][1]
        errors.append(f"源站端口 {cfg.app_port} 和{label}的对外端口重复，Caddy 会反代到自己")

    if any(domain.tls_mode == "origin" for _key, _label, domain in cfg.domains()) and not origin_cert_ready():
        errors.append("选了「Cloudflare 源站证书」但还没上传证书和私钥（在下面粘贴 PEM 后保存）")
    if cfg.le_email and not re.fullmatch(
        r"[A-Za-z0-9][A-Za-z0-9._+-]{0,63}@"
        r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
        r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+",
        cfg.le_email,
    ):
        # This value is emitted as a Caddyfile token in the root-applied config.
        # Keep it to a conservative, whitespace- and delimiter-free email subset;
        # generic RFC local-part punctuation could otherwise alter Caddyfile syntax.
        errors.append("ACME 邮箱格式不对（仅支持常见的字母、数字、点、加号、下划线和连字符）")
    return errors


def _cert_covers(host: str, names: list[str]) -> bool:
    """粗略判断证书 SAN 是否覆盖某个域名（支持单层 *.example.com）。"""
    host = (host or "").lower().rstrip(".")
    for raw in names or []:
        name = str(raw or "").lower().rstrip(".")
        if not name:
            continue
        if name == host:
            return True
        if name.startswith("*."):
            tail = name[2:]
            if host.endswith("." + tail) and host.count(".") == tail.count(".") + 1:
                return True
    return False


def warnings(cfg: SiteConfig) -> list[str]:
    """不阻止保存、但需要管理员知道的风险提示。按域名给出，避免不知道是哪一边。"""
    out: list[str] = []
    for _key, label, domain in cfg.domains():
        prefix = f"{label}："
        if domain.cf_proxy and domain.tls_mode == "auto":
            out.append(prefix + "小黄云 + 自动证书：Cloudflare 会挡住 TLS-ALPN 校验，Let's Encrypt 很可能签不下来。建议改成「④ Cloudflare 源站证书 + Full (strict)」，或「② 自签 + Full」。")
        if domain.cf_proxy and domain.tls_mode == "internal":
            out.append(prefix + "小黄云 + 自签证书：Cloudflare 只能选「Full」，访客浏览器看到的是 CF 的证书，所以能用；但源站证书不受信任，建议换成「④ Cloudflare 源站证书 + Full (strict)」。")
        if domain.cf_proxy and domain.tls_mode == "origin":
            out.append(prefix + "小黄云 + 源站证书：Cloudflare 后台把 SSL 设为「Full (strict)」，源站证书就不用再管了（Origin CA 证书有效期通常 15 年）。")
        if domain.cf_proxy and domain.tls_mode == "off":
            out.append(prefix + "小黄云 + HTTP：对应 Cloudflare 的「Flexible」，Cloudflare 到源站这一段是明文，安全性较差；有条件建议换成「④ 源站证书 + Full (strict)」。")
        # Cloudflare 的「支持端口」是访客端口白名单；回源端口可以在 Origin Rules
        # 里改成任意端口。白名单端口可以直接带端口访问，非白名单只能靠回源改写。
        if domain.cf_proxy and domain.tls_mode != "off" and domain.https_port != 443:
            if domain.https_port in CF_HTTPS_PORTS:
                out.append(prefix + f"HTTPS 源站端口是 {domain.https_port}：访客可以访问 https://域名:{domain.https_port}（CF 支持这个端口），也可以在 Origin Rules 里把回源端口改成 {domain.https_port}，让访客走标准 443；两种方式都要在服务器防火墙 / 云安全组放行 {domain.https_port}。")
            else:
                out.append(prefix + f"HTTPS 源站端口是 {domain.https_port}：Cloudflare 边缘不允许访客直接访问 :{domain.https_port}，但 Origin Rules 支持自定义回源端口。请在 CF 的 Origin Rules 把回源端口改成 {domain.https_port}，访客仍访问 https://域名（443），并在服务器防火墙 / 云安全组放行 {domain.https_port}；否则会连不上。")
        if domain.cf_proxy and domain.tls_mode == "off" and domain.http_port != 80:
            if domain.http_port in CF_HTTP_PORTS:
                out.append(prefix + f"HTTP 源站端口是 {domain.http_port}：访客可以访问 http://域名:{domain.http_port}（CF 支持这个端口），也可以在 Origin Rules 里把回源端口改成 {domain.http_port}，让访客走标准 80；两种方式都要在服务器防火墙 / 云安全组放行 {domain.http_port}。")
            else:
                out.append(prefix + f"HTTP 源站端口是 {domain.http_port}：Cloudflare 边缘不允许访客直接访问 :{domain.http_port}，但 Origin Rules 支持自定义回源端口。请在 CF 的 Origin Rules 把回源端口改成 {domain.http_port}，访客仍访问 http://域名（80），并在服务器防火墙 / 云安全组放行 {domain.http_port}；否则会连不上。")
        if domain.cf_proxy and domain.cf_always_https is False and domain.cf_ssl_mode != "off":
            out.append(prefix + "Cloudflare 的 Always Use HTTPS 是关的：访客走 http 时不会自动跳 https，建议打开。")
        if not domain.cf_proxy and domain.tls_mode == "off":
            out.append(prefix + "没套小黄云又用 HTTP 明文：浏览器会提示不安全，建议至少用「② 自签」或「③ 自动证书」。")
        if domain.tls_mode == "auto" and (domain.https_port != 443 or domain.http_port != 80):
            out.append(prefix + "自动证书通常需要 80 / 443 可访问；用了自定义端口时，Let's Encrypt 可能签不下来，建议改用源站证书或自签。")
        if not domain.cf_proxy:
            used_port = domain.http_port if domain.tls_mode == "off" else domain.https_port
            used_default = 80 if domain.tls_mode == "off" else 443
            if used_port != used_default:
                scheme = "HTTP" if domain.tls_mode == "off" else "HTTPS"
                out.append(prefix + f"用了非标准端口：访问时要带端口号（{scheme} {used_port}）。")

    modes = {d.cf_ssl_mode for _k, _l, d in cfg.domains() if d.cf_proxy and d.cf_ssl_mode}
    https_flags = {d.cf_always_https for _k, _l, d in cfg.domains() if d.cf_proxy and d.cf_always_https is not None}
    if len(modes) > 1 or len(https_flags) > 1:
        out.append("两个域名的 Cloudflare SSL / Always Use HTTPS 设置不同：如果它们在同一个 Cloudflare Zone，Zone 级设置只能有一套，无法同时成立；请拆到不同 Zone，或用 Configuration Rules 按域名覆盖。小黄云开关和源站端口 / TLS 不受这个限制，仍然可以各设各的。")

    info = origin_cert_info()
    if info.get("set") and info.get("days_left") is not None and info["days_left"] < 14:
        out.append(f"源站证书还有 {info['days_left']} 天过期，记得去 Cloudflare 重新签发并粘贴。")
    if info.get("set"):
        origin_hosts = [(label, d.host) for _k, label, d in cfg.domains() if d.tls_mode == "origin"]
        for label, host in origin_hosts:
            if host and info.get("names") and not _cert_covers(host, info["names"]):
                out.append(f"{label}：当前源站证书的域名列表（{', '.join(info['names'])}）不包含 {host}；两个域名都用源站证书时，证书要同时包含两个域名，否则这个入口会握手失败。")
    return out


# ---------- Cloudflare 源站证书（Origin CA） ----------
def origin_cert_ready() -> bool:
    return ORIGIN_CERT_FILE.is_file() and ORIGIN_KEY_FILE.is_file()


def origin_cert_info() -> dict:
    """读取源站证书信息：是否设置、域名、到期时间、剩余天数。"""
    if not origin_cert_ready():
        return {"set": False, "names": [], "not_after": "", "days_left": None}
    info: dict = {"set": True, "names": [], "not_after": "", "days_left": None}
    try:
        import ssl as _ssl
        import time as _time
        cert = _ssl._ssl._test_decode_cert(str(ORIGIN_CERT_FILE))  # type: ignore[attr-defined]
        names = {v for rdn in cert.get("subject", ()) for k, v in rdn if k == "commonName"}
        for kind, value in cert.get("subjectAltName", ()):
            if kind in ("DNS", "IP Address"):
                names.add(value)
        info["names"] = sorted(n for n in names if n)
        not_after = cert.get("notAfter", "")
        info["not_after"] = not_after
        if not_after:
            try:
                expires = _ssl.cert_time_to_seconds(not_after)
                info["days_left"] = int((expires - _time.time()) // 86400)
            except Exception:
                pass
    except Exception as e:
        info["error"] = f"证书解析失败：{e}"
    return info


def save_origin_cert(cert_pem: str, key_pem: str) -> dict:
    """校验证书与私钥是否配对后落盘（0600），只给 Caddy 用。"""
    cert_pem = (cert_pem or "").strip()
    key_pem = (key_pem or "").strip()
    if "BEGIN CERTIFICATE" not in cert_pem or "PRIVATE KEY-----" not in key_pem:
        raise ValueError("需要粘贴完整的 PEM：证书以 -----BEGIN CERTIFICATE----- 开头，私钥以 -----BEGIN ... PRIVATE KEY----- 开头")
    if len(cert_pem) > 64 * 1024 or len(key_pem) > 32 * 1024:
        raise ValueError("内容太大（证书 ≤64KB，私钥 ≤32KB）")
    import ssl as _ssl
    import tempfile
    ORIGIN_DIR.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(ORIGIN_DIR, 0o755)   # 目录可穿越（不列目录也会被 caddy 读到证书）
    except OSError:
        pass
    # 临时文件必须和目标同盘（跨文件系统 replace 会 EXDEV）
    tmp_cert = tempfile.NamedTemporaryFile("w", suffix=".pem", delete=False, encoding="utf-8", dir=ORIGIN_DIR)
    tmp_key = tempfile.NamedTemporaryFile("w", suffix=".pem", delete=False, encoding="utf-8", dir=ORIGIN_DIR)
    try:
        tmp_cert.write(cert_pem + "\n")
        tmp_key.write(key_pem + "\n")
        tmp_cert.close()
        tmp_key.close()
        ctx = _ssl.SSLContext(_ssl.PROTOCOL_TLS_SERVER)
        try:
            ctx.load_cert_chain(tmp_cert.name, tmp_key.name)
        except _ssl.SSLError as e:
            raise ValueError("证书和私钥不匹配，或者格式不对：" + str(e)) from e
        Path(tmp_cert.name).replace(ORIGIN_CERT_FILE)
        Path(tmp_key.name).replace(ORIGIN_KEY_FILE)
        try:
            os.chmod(ORIGIN_KEY_FILE, 0o600)
            os.chmod(ORIGIN_CERT_FILE, 0o644)
        except OSError:
            pass
    finally:
        for path in (tmp_cert.name, tmp_key.name):
            try:
                os.unlink(path)
            except OSError:
                pass
    return origin_cert_info()


def clear_origin_cert() -> None:
    for path in (ORIGIN_CERT_FILE, ORIGIN_KEY_FILE):
        try:
            path.unlink()
        except OSError:
            pass


def prepare_origin_cert_permissions(caddy_user: str = "") -> bool:
    """Safely expose the origin cert to Caddy without following app-owned symlinks.

    The root site-apply helper runs after the myblog user updates data/origin. Use
    directory-relative O_NOFOLLOW opens and fchmod/fchown on verified, single-link file
    descriptors; pathname checks followed by root chmod/chown would permit a symlink or
    hardlink attack to alter arbitrary files (or chown a sensitive file to the Caddy account).
    """
    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    file_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    opened: list[int] = []

    def open_regular_at(parent_fd: int, name: str, track: bool = True) -> int:
        fd = os.open(name, file_flags, dir_fd=parent_fd)
        if track:
            opened.append(fd)
        try:
            info = os.fstat(fd)
            is_private_regular = stat.S_ISREG(info.st_mode) and info.st_nlink == 1
        except OSError:
            os.close(fd)
            if track:
                opened.remove(fd)
            raise
        if not is_private_regular:
            os.close(fd)
            if track:
                opened.remove(fd)
            raise OSError("not a unique regular file")
        return fd

    try:
        data_fd = os.open(str(DATA_DIR), dir_flags)
        opened.append(data_fd)
        try:
            origin_fd = os.open("origin", dir_flags, dir_fd=data_fd)
        except FileNotFoundError:
            return True
        opened.append(origin_fd)
        try:
            cert_fd = open_regular_at(origin_fd, "origin_cert.pem")
            key_fd = open_regular_at(origin_fd, "origin_key.pem")
        except FileNotFoundError:
            return True

        # Caddy needs only traversal through data/ and read access to the public cert;
        # keep every other data child private even when the parent is traversable.
        os.fchmod(data_fd, 0o701)
        os.fchmod(origin_fd, 0o755)
        os.fchmod(cert_fd, 0o644)
        os.fchmod(key_fd, 0o600)
        if caddy_user and caddy_user != "root":
            import pwd
            os.fchown(key_fd, pwd.getpwnam(caddy_user).pw_uid, -1)

        for private_file in ("blog.db", "blog.db-wal", "blog.db-shm", "blog.db-journal",
                             "secret_key", "site_config.json", "site_apply_request.json",
                             "site_apply_status.json"):
            try:
                fd = open_regular_at(data_fd, private_file, track=False)
            except OSError:
                continue
            try:
                os.fchmod(fd, 0o600)
            finally:
                os.close(fd)

        for name in ("localmedia", "proxycache", "thumbcache", "xray", "backups"):
            try:
                child_fd = os.open(name, dir_flags, dir_fd=data_fd)
            except OSError:
                continue
            try:
                os.fchmod(child_fd, 0o700)
                if name == "backups":
                    try:
                        entries = os.listdir(child_fd)
                    except OSError:
                        entries = []
                    for entry in entries:
                        if not entry.endswith(".db"):
                            continue
                        try:
                            backup_fd = open_regular_at(child_fd, entry, track=False)
                        except OSError:
                            continue
                        try:
                            os.fchmod(backup_fd, 0o600)
                        finally:
                            os.close(backup_fd)
            finally:
                os.close(child_fd)
        return True
    except (OSError, KeyError):
        return False
    finally:
        for fd in reversed(opened):
            try:
                os.close(fd)
            except OSError:
                pass


# ---------- 对外访问地址 ----------
def public_url(cfg: SiteConfig, key: str = "blog", host: str = "") -> str:
    """某个入口的浏览器访问地址（含非标准端口）；套了 CF 时由 CF 边缘的 443 提供。

    host 只在「站点配置已保存、root 助手还没应用」时由调用方传入 config.json 里
    当前真正生效的域名，避免 301 跳到还没接管的域名。
    """
    domain = cfg.domain(key)
    host = clean_host(host or domain.host)
    if not host:
        return ""
    if domain.cf_proxy:
        return f"https://{host}"
    if domain.tls_mode == "off":
        scheme, port, default = "http", domain.http_port, 80
    else:
        scheme, port, default = "https", domain.https_port, 443
    authority = host if port == default else f"{host}:{port}"
    return f"{scheme}://{authority}"


# ---------- Caddyfile ----------
def _sec_headers(x_frame_options: str, referrer_policy: str) -> str:
    # 和 install.sh 的首装 Caddyfile 保持同一组头：博客允许同源嵌套，
    # 管理后台禁止任何嵌套。之前这里漏了 X-Frame-Options，后台「应用」
    # 过站点配置后博客就失去了点击劫持防护。
    return (
        '\theader {\n'
        '\t\tX-Content-Type-Options "nosniff"\n'
        f'\t\tX-Frame-Options "{x_frame_options}"\n'
        f'\t\tReferrer-Policy "{referrer_policy}"\n'
        '\t\t-Server\n'
        '\t}\n'
    )


SEC_HEADERS = _sec_headers("SAMEORIGIN", "strict-origin-when-cross-origin")
SEC_HEADERS_ADMIN = _sec_headers("DENY", "no-referrer")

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
    """按每个域名自己的 TLS / 端口生成 Caddyfile（和 install.sh 保持同一套安全头）。"""
    app = f"127.0.0.1:{cfg.app_port}"
    domains = cfg.domains()
    # 不用 Caddy 的 trusted_proxies / client_ip_headers：这两个全局选项在
    # 部分发行版自带的旧 Caddy（< 2.7）会直接让 validate 失败，而安装器可能
    # 复用了系统包。真实访客 IP 改由应用层解析（common.client_ip）：
    # Caddy 在 127.0.0.1 反代，XFF 末段是 CF 边缘时再看 CF-Connecting-IP。
    lines: list[str] = ["# 我的博客 —— 由后台「站点与访问」生成（root 助手应用）", "{", "\tadmin localhost:2019"]

    def site_block(key: str, domain: DomainConfig) -> str:
        if domain.tls_mode == "off":
            addr = f"http://{domain.host}" + (f":{domain.http_port}" if domain.http_port != 80 else "")
        else:
            addr = f"https://{domain.host}" + (f":{domain.https_port}" if domain.https_port != 443 else "")
        out = [f"{addr} {{"]
        if domain.tls_mode == "internal":
            out.append("\ttls internal")
        elif domain.tls_mode == "auto":
            out.append(ACME_ISSUERS.rstrip())
        elif domain.tls_mode == "origin":
            out.append(f"\ttls {ORIGIN_CERT_FILE} {ORIGIN_KEY_FILE}")
        out.append("\tencode zstd gzip")
        out.append(f"\treverse_proxy {app}")
        if domain.tls_mode != "off":
            out.append('\theader Strict-Transport-Security "max-age=31536000"')
        out.append((SEC_HEADERS if key == "blog" else SEC_HEADERS_ADMIN).rstrip())
        out.append("}")
        return "\n".join(out)

    if cfg.le_email:
        lines.append(f"\temail {cfg.le_email}")
    lines.append("}")
    for key, _label, domain in domains:
        # 域名还没填时不要生成 "https:// {" 这种空 host 块：Caddy 会直接
        # 判定配置无效，预览里也会出现两个一模一样的块。
        if not domain.host:
            continue
        lines.append("")
        lines.append(site_block(key, domain))
    if not any(domain.host for _key, _label, domain in domains):
        lines.append("")
        lines.append("# 请先填写博客域名和后台域名，再点击「应用」")
    lines.append("")
    return "\n".join(lines)


# ---------- 应用（root 助手） ----------
def helper_installed() -> bool:
    # .path 和 .service 必须同时存在：只装了一半时面板会显示「已安装」，
    # 点应用却永远没有 root 进程执行，用户只会看到一直“未应用”。
    return all(p.exists() for p in HELPER_UNITS)


def request_apply(requested_by: str = "admin") -> dict:
    """写一个应用请求；systemd path 单元会以 root 跑 site_apply.sh。

    path 单元监听的是 REQUEST_FILE，不是 STATE_FILE：save() 用临时文件 + rename
    原子替换 site_config.json，systemd 的 inotify watch 会跟着旧 inode 失效，之后
    保存就再也触发不了助手。这里对请求文件用普通 open("w") 原地重写（保留 inode），
    每次保存都会产生 IN_MODIFY，root 助手才能真正被叫醒。
    """
    payload = {"requested_at": time.strftime("%Y-%m-%dT%H:%M:%S"), "by": requested_by}
    REQUEST_FILE.parent.mkdir(parents=True, exist_ok=True)
    with REQUEST_FILE.open("w", encoding="utf-8") as fh:
        fh.write(json.dumps(payload, ensure_ascii=False))
        fh.flush()
        os.fsync(fh.fileno())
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
        "config": to_dict(cfg),
        "domains": [
            {
                "key": key,
                "label": label,
                "tag": tag,
                "host": domain.host,
                "http_port": domain.http_port,
                "https_port": domain.https_port,
                "tls_mode": domain.tls_mode,
                "cf_proxy": domain.cf_proxy,
                "cf_ssl_mode": domain.cf_ssl_mode,
                "cf_always_https": domain.cf_always_https,
            }
            for key, label, tag in DOMAINS
            for domain in (cfg.domain(key),)
        ],
        "errors": validate(cfg),
        "warnings": warnings(cfg),
        "caddyfile": build_caddyfile(cfg),
        "current": {
            "blog_host": (CONFIG.get("blog_host") or ""),
            "admin_host": (CONFIG.get("admin_host") or ""),
            "https": bool(CONFIG.get("https")),
        },
        "helper_installed": helper_installed(),
        "origin_cert": origin_cert_info(),
        "status": read_status(),
        "app_port": cfg.app_port,
    }


def apply_hosts_to_config(cfg: SiteConfig) -> None:
    """（root 助手在 Caddy 校验通过后调用）把域名写进 config.json，应用 10 秒内自动生效。"""
    https = any(domain.tls_mode != "off" or domain.cf_proxy for _key, _label, domain in cfg.domains())
    raw = {}
    try:
        if CONFIG_FILE.is_file():
            raw = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
    except Exception:
        raw = {}
    raw.update({"blog_host": cfg.blog.host, "admin_host": cfg.admin.host, "https": https})
    # 原子替换：应用进程会按 mtime 热加载 config.json，不能让它读到写了一半的文件；
    # 同时保留原来的 0600 / myblog:myblog，避免把 Token 暴露给其他用户
    _atomic_write(CONFIG_FILE, json.dumps(raw, ensure_ascii=False, indent=2), 0o600)


def write_status(state: str, detail: str, cfg: Optional[SiteConfig] = None) -> None:
    payload = {
        "state": state,
        "detail": detail,
        "at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "config": to_dict(cfg) if cfg else None,
    }
    # Status is consumed by the app and root helper only; it includes the full desired
    # site configuration, so do not expose domain/proxy metadata to other local users.
    _atomic_write(STATUS_FILE, json.dumps(payload, ensure_ascii=False, indent=2), 0o600)


def _main(argv: list[str]) -> int:
    import argparse
    import sys

    parser = argparse.ArgumentParser(description="生成 / 应用站点配置（root 助手调用）")
    parser.add_argument("--render", metavar="PATH", help="把生成的 Caddyfile 写到这个路径")
    parser.add_argument("--write-config", action="store_true", help="把域名写进 config.json")
    parser.add_argument("--status", choices=["ok", "fail"], help="写应用状态")
    parser.add_argument("--detail", default="", help="状态说明")
    parser.add_argument("--prepare-origin-cert", metavar="CADDY_USER",
                        help="安全设置源站证书读取权限（root 助手调用；空字符串表示 root Caddy）")
    args = parser.parse_args(argv)

    if args.prepare_origin_cert is not None:
        if prepare_origin_cert_permissions(args.prepare_origin_cert):
            return 0
        print("源站证书权限检查失败（路径不是安全的常规文件，或无法应用权限）", file=sys.stderr)
        return 1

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
