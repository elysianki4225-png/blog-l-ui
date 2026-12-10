"""站点接入配置：域名 / 端口 / TLS 四模式（生成 Caddyfile 由 root 助手应用）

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
import tempfile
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
TLS_MODES = ("off", "internal", "auto", "origin")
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
CF_PORTS = {80, 443, 8080, 8443, 2052, 2053, 2082, 2083, 2086, 2087, 2095, 2096}


@dataclass
class SiteConfig:
    blog_host: str = ""
    admin_host: str = ""
    app_port: int = 8000          # 源站 uvicorn 端口（Caddy 反代到这里）
    http_port: int = 80           # 对外 HTTP 端口
    https_port: int = 443         # 对外 HTTPS 端口
    tls_mode: str = "auto"        # off | internal | auto | origin
    cf_proxy: bool = False        # 域名是否套了 Cloudflare 小黄云
    le_email: str = ""            # ACME 邮箱（可选）
    updated_at: str = ""


def _defaults() -> SiteConfig:
    cfg = SiteConfig()
    cfg.blog_host = (CONFIG.get("blog_host") or "").strip().lower()
    cfg.admin_host = (CONFIG.get("admin_host") or "").strip().lower()
    return cfg


def _atomic_write(path: Path, text: str, default_mode: int = 0o600) -> None:
    """原子写文件，并保留原文件的权限 / 属主；文件不存在时按父目录属主创建。

    这些文件有的由 root 助手写（config.json 里含 Telegram / CF Token），如果 replace 后
    变成 root:root 0644，应用重启就再也读不到自己的配置了。
    """
    # mkstemp 用 O_EXCL + 随机名，避免 root 助手被诱导写穿固定名字的 .tmp 符号链接
    fd, tmp_name = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=str(path.parent))
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        try:
            st = path.stat()
            os.chmod(tmp, st.st_mode & 0o777)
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
    # systemd path 会监听这个文件；直接 write_text 可能让 root 助手读到半截 JSON，
    # 这里用临时文件 + 原子 replace，保证它看到的永远是完整配置
    _atomic_write(STATE_FILE, json.dumps(asdict(cfg), ensure_ascii=False, indent=2), 0o600)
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
        errors.append("TLS 模式只能是 off / internal / auto / origin")
    if cfg.tls_mode == "origin" and not origin_cert_ready():
        errors.append("选了「Cloudflare 源站证书」但还没上传证书和私钥（在上面粘贴 PEM 后保存）")
    if cfg.le_email and not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", cfg.le_email):
        errors.append("ACME 邮箱格式不对")
    if cfg.cf_proxy:
        if cfg.http_port not in CF_PORTS:
            errors.append(f"套了小黄云时 HTTP 端口只能是 Cloudflare 支持的端口（{', '.join(map(str, sorted(CF_PORTS)))}）")
        if cfg.tls_mode != "off" and cfg.https_port not in CF_PORTS:
            errors.append(f"套了小黄云时 HTTPS 端口只能是 Cloudflare 支持的端口（{', '.join(map(str, sorted(CF_PORTS)))}）")
    return errors


def warnings(cfg: SiteConfig) -> list[str]:
    """不阻止保存、但需要管理员知道的风险提示。"""
    out: list[str] = []
    if cfg.cf_proxy and cfg.tls_mode == "auto":
        out.append("小黄云 + 自动证书：Cloudflare 会挡住 TLS-ALPN 校验，Let's Encrypt 很可能签不下来。建议改成「④ Cloudflare 源站证书 + Full (strict)」，或「② 自签 + Full」。")
    if cfg.cf_proxy and cfg.tls_mode == "internal":
        out.append("小黄云 + 自签证书：Cloudflare 只能选「Full」，访客浏览器看到的是 CF 的证书，所以能用；但源站证书不受信任，建议换成「④ Cloudflare 源站证书 + Full (strict)」。")
    if cfg.cf_proxy and cfg.tls_mode == "origin":
        out.append("小黄云 + 源站证书：Cloudflare 后台把 SSL 设为「Full (strict)」，源站证书就不用再管了（Origin CA 证书有效期通常 15 年）。")
    if cfg.cf_proxy and cfg.tls_mode == "off":
        out.append("小黄云 + HTTP：对应 Cloudflare 的「Flexible」，Cloudflare 到源站这一段是明文，安全性较差；有条件建议换成「④ 源站证书 + Full (strict)」。")
    info = origin_cert_info()
    if info.get("set") and info.get("days_left") is not None and info["days_left"] < 14:
        out.append(f"源站证书还有 {info['days_left']} 天过期，记得去 Cloudflare 重新签发并粘贴。")
    if not cfg.cf_proxy and cfg.tls_mode == "off":
        out.append("没套小黄云又用 HTTP 明文：浏览器会提示不安全，建议至少用「② 自签」或「③ 自动证书」。")
    if cfg.http_port not in (80, 443) or cfg.https_port not in (80, 443):
        if not cfg.cf_proxy:
            out.append(f"用了非标准端口：访问时要带端口号（HTTP {cfg.http_port} / HTTPS {cfg.https_port}）。")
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
    if cfg.cf_proxy:
        # 套了小黄云：信任 Cloudflare 出口 IP，并用 CF-Connecting-IP 还原访客真实 IP
        # （否则限流 / 封禁 / 访客日志看到的都是 Cloudflare 边缘节点的地址）
        lines.append("\tservers {")
        lines.append("\t\ttrusted_proxies static " + " ".join(CF_IPV4 + CF_IPV6))
        lines.append("\t\tclient_ip_headers CF-Connecting-IP")
        lines.append("\t}")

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
        elif cfg.tls_mode == "origin":
            out.append(f"\ttls {ORIGIN_CERT_FILE} {ORIGIN_KEY_FILE}")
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
    # path 单元监听的是 site_config.json，而上面的 save() 用原子 replace 写入（inotify 事件是
    # MOVED_TO，老版本 PathModified 不一定认）。这里把同样的内容原地重写一遍：文件从头到尾
    # 都是完整 JSON，同时产生 IN_MODIFY，保证「只重新应用、配置没变」也能触发 root 助手。
    try:
        data = STATE_FILE.read_bytes()
        with STATE_FILE.open("r+b") as fh:
            fh.seek(0)
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
    except OSError:
        pass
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
        "origin_cert": origin_cert_info(),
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
    # 原子替换：应用进程会按 mtime 热加载 config.json，不能让它读到写了一半的文件；
    # 同时保留原来的 0600 / myblog:myblog，避免把 Token 暴露给其他用户
    _atomic_write(CONFIG_FILE, json.dumps(raw, ensure_ascii=False, indent=2), 0o600)


def write_status(state: str, detail: str, cfg: Optional[SiteConfig] = None) -> None:
    payload = {
        "state": state,
        "detail": detail,
        "at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "config": asdict(cfg) if cfg else None,
    }
    _atomic_write(STATUS_FILE, json.dumps(payload, ensure_ascii=False, indent=2), 0o644)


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
