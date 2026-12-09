#!/usr/bin/env bash
# ============================================================================
#  我的博客 · 一键部署脚本
#  支持: Debian 11 / Debian 13(兼容 12) · Ubuntu 22.04 / 26.04(兼容 24.04) · Rocky Linux 8 / 9
#  能力: 自动探测公网 IP · 自动 nip.io 子域名（或自定义域名）· 全自动 HTTPS（Let's Encrypt）
#        · 博客前台 + 管理后台（首次进入设置管理员账号密码）
#        · Telegram Bot 媒体落盘（VPS 中转图片/视频，绝不暴露 t.me 链接）
#  用法:
#    curl -fsSL https://raw.githubusercontent.com/elysianki4225-png/blog-l-ui/main/install.sh | sudo bash
#    或先下载再执行: sudo bash install.sh
#  非交互（全自动）: sudo BLOG_DOMAIN=blog.example.com ADMIN_DOMAIN=admin.example.com \
#                    LE_EMAIL=me@example.com TG_BOT_TOKEN=123:abc TG_CHAT_ID=-100xxx bash install.sh
#  可选环境变量:
#    BLOG_DOMAIN / ADMIN_DOMAIN   指定域名（留空=自动 nip.io）
#    LE_EMAIL                     Let's Encrypt 通知邮箱
#    TG_BOT_TOKEN / TG_CHAT_ID    安装时预绑定 Telegram 存储
#    MYBLOG_PORT                  后端端口（默认 8080）
#    MYBLOG_ASSUME_YES=1          跳过所有确认
#    MYBLOG_DRY_RUN=1             只演练不执行（不做任何系统改动）
#    FORCE_PORTS=1                80/443 被占用时自动停止冲突服务（nginx/httpd/apache2/caddy）
#    REPO_TARBALL                 自定义代码包地址（默认本仓库 main 分支）
#    PIP_INDEX_URL                自定义 PyPI 镜像（默认官方源，失败自动回退清华源）
# ============================================================================
set -euo pipefail

REPO_TARBALL="${REPO_TARBALL:-https://codeload.github.com/elysianki4225-png/blog-l-ui/tar.gz/refs/heads/main}"
INSTALL_DIR="${MYBLOG_HOME:-/opt/myblog}"
APP_PORT="${MYBLOG_PORT:-8080}"
DRY_RUN="${MYBLOG_DRY_RUN:-0}"
ASSUME_YES="${MYBLOG_ASSUME_YES:-0}"
LOG_FILE="/var/log/myblog-install.log"

# ---------- 输出 ----------
if [ -t 1 ]; then
  C_RESET=$'\033[0m'; C_RED=$'\033[31m'; C_GREEN=$'\033[32m'; C_YELLOW=$'\033[33m'; C_BLUE=$'\033[34m'; C_BOLD=$'\033[1m'
else
  C_RESET=""; C_RED=""; C_GREEN=""; C_YELLOW=""; C_BLUE=""; C_BOLD=""
fi
log()  { printf '%s[*]%s %s\n' "$C_BLUE" "$C_RESET" "$*" | tee -a "$LOG_FILE" 2>/dev/null || printf '[*] %s\n' "$*"; }
ok()   { printf '%s[+]%s %s\n' "$C_GREEN" "$C_RESET" "$*"; }
warn() { printf '%s[!]%s %s\n' "$C_YELLOW" "$C_RESET" "$*" >&2; }
die()  { printf '%s[x]%s %s\n' "$C_RED" "$C_RESET" "$*" >&2; printf '详情见日志: %s\n' "$LOG_FILE" >&2; exit 1; }
run()  { if [ "$DRY_RUN" = "1" ]; then printf '[dry-run] %s\n' "$*"; else bash -c "$*"; fi; }

# ---------- 前置检查 ----------
[ "$DRY_RUN" = "1" ] || [ "${EUID:-$(id -u)}" -eq 0 ] || die "请使用 root 运行（sudo bash install.sh）"
mkdir -p "$(dirname "$LOG_FILE")" 2>/dev/null || true
touch "$LOG_FILE" 2>/dev/null || LOG_FILE=/tmp/myblog-install.log
log "安装日志: $LOG_FILE"

# ---------- 操作系统识别 ----------
[ -r /etc/os-release ] || die "无法读取 /etc/os-release，不支持的系统"
# shellcheck disable=SC1091
. /etc/os-release
OS_ID="${ID:-unknown}"
OS_VER="${VERSION_ID:-0}"
OS_LIKE="${ID_LIKE:-}"

case "$OS_ID" in
  debian)
    case "$OS_VER" in
      11|12|13) PKG_FAMILY="apt"; PYTHON_PREF="python3";;
      *) warn "Debian $OS_VER 未经充分测试，将按 apt 系处理"; PKG_FAMILY="apt"; PYTHON_PREF="python3";;
    esac;;
  ubuntu)
    case "$OS_VER" in
      22.04|24.04|26.04) PKG_FAMILY="apt"; PYTHON_PREF="python3";;
      *) warn "Ubuntu $OS_VER 未经充分测试，将按 apt 系处理"; PKG_FAMILY="apt"; PYTHON_PREF="python3";;
    esac;;
  rocky|rhel|centos|almalinux)
    case "$OS_VER" in
      8*|8) PKG_FAMILY="dnf"; PYTHON_PREF="python3.11 python3";;
      9*|9) PKG_FAMILY="dnf"; PYTHON_PREF="python3.12 python3.11 python3";;
      *) warn "$OS_ID $OS_VER 未经充分测试，将按 dnf 系处理"; PKG_FAMILY="dnf"; PYTHON_PREF="python3";;
    esac;;
  *)
    if [[ "$OS_LIKE" == *debian* || "$OS_LIKE" == *ubuntu* ]]; then PKG_FAMILY="apt"; PYTHON_PREF="python3"
    elif [[ "$OS_LIKE" == *rhel* ]]; then PKG_FAMILY="dnf"; PYTHON_PREF="python3"
    else die "不支持的系统: $OS_ID ($OS_VER)。支持 Debian 11/13、Ubuntu 22.04/26.04、Rocky Linux 8/9"; fi;;
esac
ok "检测到系统: $PRETTY_NAME（包管理器: $PKG_FAMILY）"

ARCH="$(uname -m)"
case "$ARCH" in
  x86_64|amd64) CADDY_ARCH=amd64;;
  aarch64|arm64) CADDY_ARCH=arm64;;
  *) die "不支持的架构: $ARCH（仅 x86_64 / arm64）";;
esac

# ---------- 交互输入 ----------
read_input() {
  local prompt="$1" default="$2" answer=""
  if [ "$ASSUME_YES" = "1" ]; then echo "$default"; return; fi
  if [ -r /dev/tty ]; then
    printf '%s' "$prompt" > /dev/tty
    IFS= read -r answer < /dev/tty || answer="$default"
  elif [ -t 0 ]; then
    printf '%s' "$prompt"
    IFS= read -r answer || answer="$default"
  fi
  echo "${answer:-$default}"
}
confirm() {
  local prompt="$1" default="${2:-Y}" answer
  if [ "$ASSUME_YES" = "1" ]; then return 0; fi
  answer=$(read_input "$prompt" "$default")
  case "$answer" in [Yy]*|"") return 0;; *) return 1;; esac
}

print_banner() {
  cat <<'EOF'
┌──────────────────────────────────────────────┐
│          我的博客 · 一键部署安装程序          │
│   Debian 11/13 · Ubuntu 22.04/26.04 · Rocky  │
└──────────────────────────────────────────────┘
EOF
}
print_banner
log "开始安装。任何一步失败都会给出明确提示。"

# ---------- 公网 IP 探测 ----------
detect_public_ip() {
  local ip=""
  local -a endpoints=(
    "https://api.ipify.org"
    "https://checkip.amazonaws.com"
    "https://ifconfig.me/ip"
    "https://ip.sb/ip"
    "https://myip.ipip.net"
  )
  for url in "${endpoints[@]}"; do
    ip=$(curl -fs4 --max-time 6 "$url" 2>/dev/null | tr -d ' \n\r' || true)
    if [[ "$ip" =~ ^([0-9]{1,3}\.){3}[0-9]{1,3}$ ]]; then echo "$ip"; return 0; fi
  done
  return 1
}

BLOG_DOMAIN="${BLOG_DOMAIN:-}"
ADMIN_DOMAIN="${ADMIN_DOMAIN:-}"
if [ -z "$BLOG_DOMAIN" ]; then
  BLOG_DOMAIN=$(read_input "请输入博客域名（留空 = 自动分配 <随机前缀>.<IP>.nip.io）: " "")
fi

if [ -z "$BLOG_DOMAIN" ]; then
  log "正在探测公网 IPv4……"
  PUBLIC_IP=$(detect_public_ip) || die "无法探测公网 IP（请检查出网连通性，或手动指定 BLOG_DOMAIN）"
  ok "公网 IP: $PUBLIC_IP"
  if command -v openssl >/dev/null 2>&1; then
    PREFIX="blog-$(openssl rand -hex 3)"
  else
    PREFIX="blog-$(head -c 32 /dev/urandom | od -An -tx1 | tr -d ' \n' | head -c 6)"
  fi
  BLOG_HOST="${PREFIX}.${PUBLIC_IP}.nip.io"
  ADMIN_HOST="admin-${PREFIX}.${PUBLIC_IP}.nip.io"
  ok "已自动分配: 博客 $BLOG_HOST · 管理 $ADMIN_HOST"
else
  BLOG_HOST="$BLOG_DOMAIN"
  if [ -z "$ADMIN_DOMAIN" ]; then
    ADMIN_DOMAIN=$(read_input "管理后台域名（默认 admin.$BLOG_HOST）: " "admin.$BLOG_HOST")
  fi
  ADMIN_HOST="$ADMIN_DOMAIN"
fi

# 域名格式粗校验
DOMAIN_RE='^([a-zA-Z0-9-]+\.)+[a-zA-Z]{2,}$'
[[ "$BLOG_HOST" =~ $DOMAIN_RE ]] || die "博客域名格式不正确: $BLOG_HOST"
[[ "$ADMIN_HOST" =~ $DOMAIN_RE ]] || die "管理域名格式不正确: $ADMIN_HOST"
[ "$BLOG_HOST" != "$ADMIN_HOST" ] || die "博客域名与管理域名不能相同（需要分开部署两个证书）"

if [[ "$BLOG_HOST" == *nip.io ]]; then
  log "nip.io 地址无需手动配置 DNS，解析自动指向 $PUBLIC_IP"
else
  if command -v python3 >/dev/null 2>&1; then
    python3 - "$BLOG_HOST" "$ADMIN_HOST" <<'PY' || true
import socket, sys
for host in sys.argv[1:]:
    try:
        ips = {ai[4][0] for ai in socket.getaddrinfo(host, None)}
        print(f"[*] DNS {host} -> {', '.join(sorted(ips))}")
    except Exception as e:
        print(f"[!] DNS {host} 暂无法解析（{e}）。请先将 A/AAAA 记录指向本服务器，否则 HTTPS 证书签发会失败。安装将继续。")
PY
  fi
fi

LE_EMAIL="${LE_EMAIL:-}"
if [ -z "$LE_EMAIL" ]; then
  LE_EMAIL=$(read_input "Let's Encrypt 通知邮箱（可留空）: " "")
fi
TG_BOT_TOKEN="${TG_BOT_TOKEN:-}"
TG_CHAT_ID="${TG_CHAT_ID:-}"
if [ -z "$TG_BOT_TOKEN" ] && [ "$ASSUME_YES" != "1" ]; then
  TG_BOT_TOKEN=$(read_input "现在绑定 Telegram Bot Token？（可留空，稍后在后台「设置」中绑定）: " "")
  if [ -n "$TG_BOT_TOKEN" ]; then
    TG_CHAT_ID=$(read_input "TG 媒体存储 Chat ID / 频道用户名: " "")
  fi
fi

cat <<EOF
${C_BOLD}
即将部署：
  博客前台（HTTPS）  https://$BLOG_HOST
  管理后台（HTTPS）  https://$ADMIN_HOST
  安装目录           $INSTALL_DIR
  后端端口           127.0.0.1:$APP_PORT
  证书               Let's Encrypt 自动签发 / 到期自动续期
${C_RESET}
EOF
confirm "开始安装？[Y/n] " "Y" || die "已取消"

# ---------- 端口检查 ----------
check_ports() {
  local in_use=0
  if command -v ss >/dev/null 2>&1; then
    if ss -ltn "sport = :80" 2>/dev/null | grep -q LISTEN || ss -ltn 2>/dev/null | grep -qE '[:.]80[[:space:]]'; then in_use=1; fi
    if ss -ltn "sport = :443" 2>/dev/null | grep -q LISTEN || ss -ltn 2>/dev/null | grep -qE '[:.]443[[:space:]]'; then in_use=1; fi
  fi
  [ "$in_use" = "0" ] && return 0
  warn "80/443 端口已被占用"
  if [ "${FORCE_PORTS:-0}" = "1" ]; then
    warn "FORCE_PORTS=1：将停止并禁用 nginx/httpd/apache2/caddy（若存在）"
    for svc in nginx httpd apache2 caddy; do run "systemctl stop $svc 2>/dev/null || true"; run "systemctl disable $svc 2>/dev/null || true"; done
    return 0
  fi
  ss -ltnp 2>/dev/null | grep -E '[:.](80|443)\b' || true
  die "请先释放 80/443 端口（或用 FORCE_PORTS=1 自动停用冲突服务）"
}
check_ports

# ---------- 安装基础依赖 ----------
install_base() {
  if [ "$PKG_FAMILY" = "apt" ]; then
    run "apt-get update -y"
    run "DEBIAN_FRONTEND=noninteractive apt-get install -y curl ca-certificates tar gzip openssl python3 python3-venv python3-pip sqlite3"
  else
    run "dnf -y install curl ca-certificates tar gzip openssl sqlite which"
    local installed=0
    for py in $PYTHON_PREF; do
      if run "dnf -y install $py ${py}-pip"; then installed=1; break; fi
    done
    [ "$installed" = "1" ] || die "未能安装 Python3（Rocky 8 需要 AppStream 仓库可用）"
  fi
}
log "安装系统依赖……"
install_base

# 选择可用的 python3
PYTHON_BIN=""
for py in python3.13 python3.12 python3.11 python3.10 python3.9 python3; do
  if command -v "$py" >/dev/null 2>&1; then PYTHON_BIN=$(command -v "$py"); break; fi
done
[ -n "$PYTHON_BIN" ] || die "未找到 python3"
PY_VER=$("$PYTHON_BIN" -c 'import sys; print("%d.%d" % sys.version_info[:2])')
ok "Python: $PYTHON_BIN ($PY_VER)"
"$PYTHON_BIN" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)' || die "Python 版本过低（需要 ≥ 3.9）"
# venv 可用性
"$PYTHON_BIN" -c 'import venv' 2>/dev/null || {
  if [ "$PKG_FAMILY" = "apt" ]; then run "DEBIAN_FRONTEND=noninteractive apt-get install -y python3-venv python3-pip"; fi
}

# ---------- 安装 Caddy（自动 HTTPS） ----------
install_caddy() {
  if command -v caddy >/dev/null 2>&1; then ok "Caddy 已存在: $(caddy version | head -1)"; return 0; fi
  log "安装 Caddy……"
  if [ "$PKG_FAMILY" = "apt" ]; then
    if run "DEBIAN_FRONTEND=noninteractive apt-get install -y caddy"; then
      systemctl enable caddy >/dev/null 2>&1 || true
      ok "Caddy 已通过系统包安装"
      return 0
    fi
    warn "系统仓库中没有可用的 Caddy，改用官方二进制"
  else
    if run "dnf -y install caddy"; then systemctl enable caddy >/dev/null 2>&1 || true; ok "Caddy 已通过系统包安装"; return 0; fi
    warn "系统仓库中没有 Caddy，尝试启用 EPEL…"
    if run "dnf -y install epel-release" && run "dnf -y install caddy"; then
      systemctl enable caddy >/dev/null 2>&1 || true
      ok "Caddy 已通过 EPEL 安装"
      return 0
    fi
    warn "EPEL 也不可用，改用官方二进制"
  fi
  # 官方二进制兜底：https://github.com/caddyserver/caddy/releases
  local tag version tmpdir
  tag=$(curl -fsSL --max-time 15 https://api.github.com/repos/caddyserver/caddy/releases/latest 2>/dev/null | grep -oE '"tag_name"[[:space:]]*:[[:space:]]*"v[0-9.]+"' | grep -oE '[0-9.]+' | head -1 || true)
  version="${tag:-2.8.4}"
  tmpdir=$(mktemp -d)
  local url="https://github.com/caddyserver/caddy/releases/download/v${version}/caddy_${version}_linux_${CADDY_ARCH}.tar.gz"
  log "下载 $url"
  run "curl -fL --retry 3 --max-time 300 -o '$tmpdir/caddy.tar.gz' '$url'"
  run "tar -xzf '$tmpdir/caddy.tar.gz' -C '$tmpdir' caddy"
  run "install -m 0755 '$tmpdir/caddy' /usr/local/bin/caddy"
  run "rm -rf '$tmpdir'"
  command -v caddy >/dev/null 2>&1 || [ "$DRY_RUN" = "1" ] || die "Caddy 二进制安装失败"
  CADDY_FROM_BINARY=1
  systemctl enable caddy >/dev/null 2>&1 || true
  ok "Caddy v${version} 已安装到 /usr/local/bin/caddy"
}
CADDY_FROM_BINARY=0
install_caddy

# ---------- 获取应用代码 ----------
fetch_app() {
  if [ -f "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/server/requirements.txt" ]; then
    SCRIPT_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
    log "使用脚本旁的本地代码: $SCRIPT_DIR"
    run "mkdir -p '$INSTALL_DIR'"
    if [ "$DRY_RUN" = "1" ]; then printf '[dry-run] cp -a %s/. %s\n' "$SCRIPT_DIR" "$INSTALL_DIR"; return 0; fi
    ( cd "$SCRIPT_DIR" && tar --exclude='./.git' --exclude='./data' --exclude='./venv' -cf - . ) | tar -xf - -C "$INSTALL_DIR"
    return 0
  fi
  log "下载应用代码: $REPO_TARBALL"
  local tmpdir
  tmpdir=$(mktemp -d)
  run "curl -fL --retry 3 --max-time 600 -o '$tmpdir/src.tar.gz' '$REPO_TARBALL'"
  run "mkdir -p '$INSTALL_DIR'"
  run "tar -xzf '$tmpdir/src.tar.gz' -C '$tmpdir'"
  if [ "$DRY_RUN" != "1" ]; then
    local src
    src=$(find "$tmpdir" -maxdepth 2 -mindepth 1 -type d | head -1)
    ( cd "$src" && tar --exclude='./.git' --exclude='./data' --exclude='./venv' -cf - . ) | tar -xf - -C "$INSTALL_DIR"
    rm -rf "$tmpdir"
  fi
}
fetch_app
[ "$DRY_RUN" = "1" ] || [ -f "$INSTALL_DIR/server/requirements.txt" ] || die "应用代码获取失败（缺少 server/requirements.txt）"

# ---------- Python 虚拟环境 + 依赖 ----------
log "创建虚拟环境并安装 Python 依赖……"
run "rm -rf '$INSTALL_DIR/venv'"
run "'$PYTHON_BIN' -m venv '$INSTALL_DIR/venv'"
PIP_INDEX="${PIP_INDEX_URL:-https://pypi.org/simple}"
if ! run "'$INSTALL_DIR/venv/bin/pip' install --disable-pip-version-check --no-input -i '$PIP_INDEX' -r '$INSTALL_DIR/server/requirements.txt'"; then
  warn "官方 PyPI 安装失败，回退清华镜像……"
  run "'$INSTALL_DIR/venv/bin/pip' install --disable-pip-version-check --no-input -i https://pypi.tuna.tsinghua.edu.cn/simple -r '$INSTALL_DIR/server/requirements.txt'" || die "Python 依赖安装失败（可设置 PIP_INDEX_URL 指定镜像）"
fi

# ---------- 运行用户与数据目录 ----------
if ! id myblog >/dev/null 2>&1; then run "useradd --system --no-create-home --shell /sbin/nologin myblog || useradd --system --no-create-home --shell /usr/sbin/nologin myblog"; fi
run "mkdir -p '$INSTALL_DIR/data'"
run "chown -R myblog:myblog '$INSTALL_DIR/data'"
run "chmod 700 '$INSTALL_DIR/data'"

# ---------- 写入 config.json ----------
log "写入站点配置……"
if [ "$DRY_RUN" != "1" ]; then
  python3 - "$INSTALL_DIR/config.json" "$BLOG_HOST" "$ADMIN_HOST" "$TG_BOT_TOKEN" "$TG_CHAT_ID" <<'PY'
import json, sys
path, blog, admin, tg_token, tg_chat = sys.argv[1:6]
cfg = {}
try:
    with open(path, encoding="utf-8") as f:
        cfg = json.load(f)
except Exception:
    cfg = {}
cfg.update({"blog_host": blog, "admin_host": admin, "https": True})
if tg_token:
    cfg["telegram_bot_token"] = tg_token
if tg_chat:
    cfg["telegram_chat_id"] = tg_chat
with open(path, "w", encoding="utf-8") as f:
    json.dump(cfg, f, ensure_ascii=False, indent=2)
PY
  chmod 600 "$INSTALL_DIR/config.json"
  chown myblog:myblog "$INSTALL_DIR/config.json"
fi

# ---------- myblog.service ----------
log "安装 systemd 服务……"
if [ "$DRY_RUN" != "1" ]; then
  cat > /etc/systemd/system/myblog.service <<EOF
[Unit]
Description=MyBlog (我的博客) backend
After=network-online.target caddy.service
Wants=network-online.target

[Service]
Type=simple
User=myblog
Group=myblog
Environment=MYBLOG_HOME=$INSTALL_DIR
ExecStart=$INSTALL_DIR/venv/bin/uvicorn app.main:app --app-dir $INSTALL_DIR/server --host 127.0.0.1 --port $APP_PORT
Restart=always
RestartSec=3
NoNewPrivileges=yes
PrivateTmp=yes
ProtectSystem=full
ProtectHome=yes
ReadWritePaths=$INSTALL_DIR/data
LimitNOFILE=65536

[Install]
WantedBy=multi-user.target
EOF
fi

# ---------- Caddyfile（双域名，两个独立证书，全自动 HTTPS） ----------
log "写入 Caddyfile……"
if [ "$DRY_RUN" != "1" ]; then
  mkdir -p /etc/caddy
  if [ -f /etc/caddy/Caddyfile ]; then
    cp /etc/caddy/Caddyfile "/etc/caddy/Caddyfile.bak.$(date +%Y%m%d%H%M%S)"
  fi
  cat > /etc/caddy/Caddyfile <<EOF
# 我的博客 —— 由 install.sh 生成
{
$( [ -n "$LE_EMAIL" ] && printf '\temail %s\n' "$LE_EMAIL" || printf '' )
}

$BLOG_HOST {
	encode zstd gzip
	reverse_proxy 127.0.0.1:$APP_PORT
	header {
		Strict-Transport-Security "max-age=31536000"
		X-Content-Type-Options "nosniff"
		X-Frame-Options "SAMEORIGIN"
		Referrer-Policy "strict-origin-when-cross-origin"
		-Server
	}
}

$ADMIN_HOST {
	encode zstd gzip
	reverse_proxy 127.0.0.1:$APP_PORT
	header {
		Strict-Transport-Security "max-age=31536000"
		X-Content-Type-Options "nosniff"
		X-Frame-Options "DENY"
		Referrer-Policy "no-referrer"
		-Server
	}
}
EOF
  if [ "$CADDY_FROM_BINARY" = "1" ]; then
    cat > /etc/systemd/system/caddy.service <<'EOF'
[Unit]
Description=Caddy (binary install by MyBlog)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
ExecStart=/usr/local/bin/caddy run --config /etc/caddy/Caddyfile --adapter caddyfile
ExecReload=/usr/local/bin/caddy reload --config /etc/caddy/Caddyfile --adapter caddyfile
Restart=always
RestartSec=3
LimitNOFILE=1048576

[Install]
WantedBy=multi-user.target
EOF
  fi
fi

# ---------- 防火墙 ----------
log "配置防火墙（放行 80/443）……"
if command -v firewall-cmd >/dev/null 2>&1 && systemctl is-active --quiet firewalld 2>/dev/null; then
  run "firewall-cmd --permanent --add-service=http --add-service=https"
  run "firewall-cmd --reload"
  ok "firewalld 已放行 80/443"
elif command -v ufw >/dev/null 2>&1 && ufw status 2>/dev/null | grep -q '^Status: active'; then
  run "ufw allow 80/tcp"
  run "ufw allow 443/tcp"
  ok "ufw 已放行 80/443"
else
  log "未检测到启用的 firewalld/ufw，跳过（请确认云安全组已放行 80/443）"
fi

# ---------- 启动服务 ----------
log "启动服务……"
run "systemctl daemon-reload"
run "systemctl enable myblog"
run "systemctl restart myblog"
if [ "$DRY_RUN" != "1" ]; then
  systemctl reload caddy 2>/dev/null || systemctl restart caddy
  ok "Caddy 已启动"
fi

# ---------- 健康检查 ----------
if [ "$DRY_RUN" != "1" ]; then
  sleep 2
  if curl -fsS --max-time 10 "http://127.0.0.1:$APP_PORT/healthz" >/dev/null; then
    ok "后端健康检查通过（127.0.0.1:$APP_PORT）"
  else
    die "后端启动失败，请查看: journalctl -u myblog -n 50 --no-pager"
  fi
  log "等待 Caddy 签发证书（首次约 10–60 秒）……"
  CERT_OK=0
  for i in $(seq 1 24); do
    code=$(curl -s -o /dev/null -w '%{http_code}' --max-time 15 "https://$BLOG_HOST/healthz" 2>/dev/null || echo 000)
    if [ "$code" = "200" ]; then CERT_OK=1; break; fi
    sleep 5
  done
  if [ "$CERT_OK" = "1" ]; then ok "HTTPS 证书签发成功"; else
    warn "证书暂未就绪（Caddy 会持续重试）。若 5 分钟后仍失败：确认 DNS 已指向本机、80/443 可达、且域名未触发 Let's Encrypt 限流。"
  fi
fi

# ---------- 完成 ----------
cat <<EOF

${C_GREEN}${C_BOLD}  部署完成${C_RESET}

  博客前台（HTTPS）   https://$BLOG_HOST
  管理后台（HTTPS）   https://$ADMIN_HOST

  首次打开管理后台时，会要求你设置管理员用户名与密码（仅此一次）。

  常用命令：
    systemctl status myblog        # 查看后端状态
    journalctl -u myblog -f        # 实时日志
    systemctl reload caddy         # 重载 HTTPS 配置
    /opt/myblog/data/              # 数据目录（SQLite、缓存）

  国内访问说明：图片/视频由本机 VPS 中转，不会暴露 t.me 链接；
  如需绑定 Telegram Bot 存储，请在管理后台「设置」中填入 Bot Token 与存储会话。

  卸载：sudo bash scripts/uninstall.sh
  更新：sudo bash scripts/update.sh

EOF
