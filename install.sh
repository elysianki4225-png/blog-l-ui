#!/usr/bin/env bash
# ============================================================================
#  我的博客 · 一键部署脚本
#  支持: Debian 11 / 12 / 13 · Ubuntu 22.04 / 24.04 / 26.04 · Rocky Linux 8 / 9
#  能力: 自动探测公网 IP · 自动 nip.io 子域名（或自定义域名）· 全自动 HTTPS（Let's Encrypt）
#        · 博客前台 + 管理后台（首次进入设置管理员账号密码）
#        · Telegram Bot 媒体落盘（VPS 中转图片/视频，绝不暴露 t.me 链接）
#        · 【部署进度页】确认开始后自动忽略 SIGHUP 并在 80 端口提供实时进度页，
#          关闭浏览器 / 断开 SSH 都不会中断部署，进度页可随时刷新查看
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
#    MYBLOG_STATUS_PORT           部署进度页端口（默认 80，切换到 Caddy 前自动迁移到 8088）
#    MYBLOG_STATUS_TOKEN          可选进度页访问令牌（32–128 位安全字符；默认生成随机高熵令牌）
#    ZEROSSL_EAB_KID / ZEROSSL_EAB_HMAC_KEY
#                                 可选：追加 ZeroSSL 作为第三 ACME 签发源（需先在 ZeroSSL 注册获取 EAB）
#    证书策略（自动）：Caddy 按 Let's Encrypt → BuyPass（免费 CA，无需注册）→ ZeroSSL（可选）
#                      顺序签发；Let's Encrypt 限流/不可达时自动回退，部署不会中断
#    MYBLOG_ASSUME_YES=1          跳过所有确认
#    MYBLOG_DRY_RUN=1             只演练不执行（不做任何系统改动）
#    MYBLOG_ALLOW_REINSTALL=1    允许在已有安装（config.json 存在）上重跑本脚本
#                                 （保留 data/ 与数据库，并沿用已装域名；缺省时非交互直接拒绝、交互默认取消）
#    MYBLOG_RAW_URL               管道模式下缓存脚本的地址（默认本仓库 raw 地址）
#    FORCE_PORTS=1                80/443 被占用时自动停止冲突服务（nginx/httpd/apache2/caddy）
#    REPO_TARBALL                 自定义代码包地址（默认本仓库 main 分支）
#    REPO_SHA256                  自定义代码包的 SHA-256（自定义地址必须提供，校验后才解压）
#    CADDY_SHA256                 可选固定 Caddy 二进制 tar.gz 的 SHA-256；未设置时必须取得官方 checksums
#    PIP_INDEX_URL                自定义 PyPI 镜像（默认官方源，失败自动回退清华源）
#    CADDY_VERSION                强制指定 Caddy 版本（默认自动取最新版）
# ============================================================================
set -euo pipefail

# ============================================================
#  断线保护第一步：检测「管道模式」（curl | bash）。
#  管道里的脚本随 SSH 连接流动——连接断开后 bash 读到 EOF 就会停在当前命令，
#  后面的部署步骤永远收不到。解决：先把脚本完整下载到临时文件，再 exec 重新执行，
#  之后与普通「bash install.sh」行为一致，可见、可断线。
# ============================================================
if [ -z "${MYBLOG_REEXECED:-}" ] && [ ! -f "${0:-}" ]; then
  MYBLOG_RAW_URL="${MYBLOG_RAW_URL:-https://raw.githubusercontent.com/elysianki4225-png/blog-l-ui/main/install.sh}"
  if [[ ! "$MYBLOG_RAW_URL" =~ ^https://[A-Za-z0-9._:/?\&=%+-]+$ ]]; then
    printf '[!] MYBLOG_RAW_URL 只接受安全字符组成的 HTTPS URL，拒绝继续缓存安装脚本\n' >&2
    exit 1
  fi
  _tmp="$(mktemp /tmp/myblog-install.XXXXXX.sh 2>/dev/null)" || _tmp=""
  if [ -n "$_tmp" ] && command -v curl >/dev/null 2>&1 && curl --proto '=https' --proto-redir '=https' -fsSL --max-time 60 -o "$_tmp" "$MYBLOG_RAW_URL"; then
    chmod 700 "$_tmp"
    printf '[*] 检测到管道模式，已缓存安装脚本至 %s —— 断开 SSH 也不会中断部署\n' "$_tmp" >&2
    export MYBLOG_REEXECED=1
    exec bash "$_tmp" "$@"
  elif [ -n "$_tmp" ] && command -v wget >/dev/null 2>&1 && wget --https-only -q -T 60 -O "$_tmp" "$MYBLOG_RAW_URL"; then
    chmod 700 "$_tmp"
    printf '[*] 检测到管道模式，已缓存安装脚本至 %s —— 断开 SSH 也不会中断部署\n' "$_tmp" >&2
    export MYBLOG_REEXECED=1
    exec bash "$_tmp" "$@"
  else
    [ -n "$_tmp" ] && rm -f "$_tmp"
    printf '[!] 无法缓存安装脚本（网络或 curl/wget 不可用），继续以管道模式运行；断线可能导致部署中断\n' >&2
  fi
fi

REPO_TARBALL_DEFAULT="https://codeload.github.com/elysianki4225-png/blog-l-ui/tar.gz/refs/heads/main"
REPO_TARBALL="${REPO_TARBALL:-$REPO_TARBALL_DEFAULT}"
if [[ ! "$REPO_TARBALL" =~ ^https://[A-Za-z0-9._:/?\&=%+-]+$ ]]; then
  printf '[x] REPO_TARBALL 只接受安全字符组成的 HTTPS URL\n' >&2
  exit 1
fi
REPO_SHA256="${REPO_SHA256:-}"
CADDY_SHA256="${CADDY_SHA256:-}"
if [[ -n "$REPO_SHA256" && ! "$REPO_SHA256" =~ ^[A-Fa-f0-9]{64}$ ]]; then
  printf '[x] REPO_SHA256 必须是 64 位十六进制 SHA-256\n' >&2
  exit 1
fi
if [[ -n "$CADDY_SHA256" && ! "$CADDY_SHA256" =~ ^[A-Fa-f0-9]{64}$ ]]; then
  printf '[x] CADDY_SHA256 必须是 64 位十六进制 SHA-256\n' >&2
  exit 1
fi
INSTALL_DIR="${MYBLOG_HOME:-/opt/myblog}"
printf -v INSTALL_DIR_Q '%q' "$INSTALL_DIR"
printf -v REPO_TARBALL_Q '%q' "$REPO_TARBALL"
APP_PORT="${MYBLOG_PORT:-8080}"
STATUS_PORT="${MYBLOG_STATUS_PORT:-80}"
DRY_RUN="${MYBLOG_DRY_RUN:-0}"
ASSUME_YES="${MYBLOG_ASSUME_YES:-0}"
LOG_FILE="/var/log/myblog-install.log"
# Root-only runtime directory: never let /tmp occupants plant symlinks for root writes.
STATUS_FILE="/run/myblog-install-status.json"
STATUS_PIDFILE="/run/myblog-install-status.pid"
# 进度页只给本次安装的人看；用一次性高熵 token 保护 /、/status.json、/log。
STATUS_TOKEN="${MYBLOG_STATUS_TOKEN:-}"
if [ -z "$STATUS_TOKEN" ]; then
  if command -v openssl >/dev/null 2>&1; then
    STATUS_TOKEN="$(openssl rand -hex 32 2>/dev/null || true)"
  fi
  if [ -z "$STATUS_TOKEN" ] && command -v python3 >/dev/null 2>&1; then
    STATUS_TOKEN="$(python3 -c 'import secrets; print(secrets.token_hex(32))' 2>/dev/null || true)"
  fi
  if [ -z "$STATUS_TOKEN" ]; then
    printf '%s\n' '[!] 无法获取安全随机数，拒绝启动未受保护的安装进度页' >&2
    exit 1
  fi
fi
# Token 写入页面 JS 与 URL，只接受 URL 安全字符并至少 32 字符；拒绝静默过滤/时间戳降级。
if [[ ! "$STATUS_TOKEN" =~ ^[A-Za-z0-9_-]{32,128}$ ]]; then
  printf '%s\n' '[!] MYBLOG_STATUS_TOKEN 必须是 32–128 位随机字母、数字、下划线或连字符' >&2
  exit 1
fi
INSTALL_STARTED=$(date +%s)
INSTALL_VERSION="1.2.0"

# ---------- 输出 ----------
if [ -t 1 ]; then
  C_RESET=$'\033[0m'; C_RED=$'\033[31m'; C_GREEN=$'\033[32m'; C_YELLOW=$'\033[33m'; C_BLUE=$'\033[34m'; C_BOLD=$'\033[1m'
else
  C_RESET=""; C_RED=""; C_GREEN=""; C_YELLOW=""; C_BLUE=""; C_BOLD=""
fi
LOG_IS_STDOUT=0   # 断线保护接管后 stdout 就是日志文件，此后不再重复写
log()  { local m; m=$(printf '%s[*]%s %s\n' "$C_BLUE" "$C_RESET" "$*"); printf '%s\n' "$m"; [ "$LOG_IS_STDOUT" = "1" ] || printf '[*] %s\n' "$*" >> "$LOG_FILE" 2>/dev/null || true; }
ok()   { local m; m=$(printf '%s[+]%s %s\n' "$C_GREEN" "$C_RESET" "$*"); printf '%s\n' "$m"; [ "$LOG_IS_STDOUT" = "1" ] || printf '[+] %s\n' "$*" >> "$LOG_FILE" 2>/dev/null || true; }
warn() { local m; m=$(printf '%s[!]%s %s\n' "$C_YELLOW" "$C_RESET" "$*"); printf '%s\n' "$m" >&2; [ "$LOG_IS_STDOUT" = "1" ] || printf '[!] %s\n' "$*" >> "$LOG_FILE" 2>/dev/null || true; }

# ---------- 部署状态（供进度页轮询） ----------
declare -a STEP_KEYS=(sysdeps caddy app venv config services verify)
declare -A STEP_NAME=([sysdeps]="安装系统依赖" [caddy]="安装 Caddy（自动 HTTPS）" [app]="获取应用代码" [venv]="Python 环境与依赖" [config]="站点配置 / 域名 / HTTPS 证书" [services]="systemd 服务与防火墙" [verify]="启动服务并验证")
declare -A STEP_STATUS=() STEP_DETAIL=()
for k in "${STEP_KEYS[@]}"; do STEP_STATUS[$k]="pending"; STEP_DETAIL[$k]=""; done
CURRENT_STEP=""
INSTALL_STATE="pending"   # pending|running|done|failed
STATUS_ENABLED=0
BLOG_HOST=""
ADMIN_HOST=""

_json_escape() { python3 -c 'import json,sys; print(json.dumps(sys.stdin.read()))'; }

write_status() {
  # 汇总步骤状态写入 STATUS_FILE；任何出错都不影响安装主流程
  [ "$DRY_RUN" = "1" ] && return 0
  local state="${1:-$INSTALL_STATE}" failed_step="${2:-}"
  INSTALL_STATE="$state"
  BLOG_HOST="$BLOG_HOST" ADMIN_HOST="$ADMIN_HOST" CURRENT_STEP="$CURRENT_STEP" \
  DISPLAY_IP="${DISPLAY_IP:-}" STATUS_PORT="${STATUS_PORT:-}" \
  python3 - "$STATUS_FILE" "$LOG_FILE" "$INSTALL_STARTED" "$INSTALL_VERSION" "$failed_step" "${STEP_KEYS[*]}" <<'PY' || true
import json, os, stat, sys, tempfile, time
path, log_file, started, version, failed_step = sys.argv[1:6]
keys = sys.argv[6].split()
def load():
    fd = None
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            os.close(fd)
            return {}
        with os.fdopen(fd, encoding="utf-8") as f:
            fd = None
            return json.load(f)
    except Exception:
        return {}
    finally:
        if fd is not None:
            os.close(fd)
doc = load()
steps = []
prev = {s["key"]: s for s in doc.get("steps", [])}
for k in keys:
    steps.append({
        "key": k,
        "status": os.environ.get(f"STEP_STATUS_{k}", prev.get(k, {}).get("status", "pending")),
        "detail": os.environ.get(f"STEP_DETAIL_{k}", prev.get(k, {}).get("detail", "")),
    })
out = {
    "state": os.environ.get("INSTALL_STATE", "running"),
    "version": version,
    "started_at": int(started),
    "finished_at": (int(time.time()) if os.environ.get("INSTALL_STATE") in ("done", "failed") else None),
    "blog_host": os.environ.get("BLOG_HOST", ""),
    "admin_host": os.environ.get("ADMIN_HOST", ""),
    "display_ip": os.environ.get("DISPLAY_IP", ""),
    "status_port": os.environ.get("STATUS_PORT", ""),
    "cert": {
        "state": os.environ.get("CERT_STATE", ""),
        "detail": os.environ.get("CERT_DETAIL", ""),
    },
    "failed_step": failed_step,
    "failed_msg": os.environ.get("FAILED_MSG", ""),
    "steps": steps,
    "log_file": log_file,
}
# 进度日志尾巴
try:
    with open(log_file, "rb") as f:
        f.seek(0, os.SEEK_END); size = f.tell(); f.seek(max(0, size - 4096))
        tail = f.read().decode("utf-8", "ignore")
    out["log_tail"] = tail[-1500:]
except OSError:
    out["log_tail"] = ""
tmp_fd, tmp_path = tempfile.mkstemp(prefix=".myblog-install-status.", dir=os.path.dirname(path) or ".")
try:
    os.fchmod(tmp_fd, 0o600)
    with os.fdopen(tmp_fd, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=1)
    os.replace(tmp_path, path)
finally:
    try:
        os.unlink(tmp_path)
    except FileNotFoundError:
        pass
PY
}

step() {  # step <key> <pending|running|done|failed> [detail]
  local key="$1" st="$2" detail="${3:-}"
  if [ "$st" = "running" ]; then
    [ "$LOG_IS_STDOUT" = "1" ] || printf '\n▸ [%s] %s\n' "$key" "${STEP_NAME[$key]}" >> "$LOG_FILE" 2>/dev/null || true
  fi
  STEP_STATUS[$key]="$st"
  if [ -n "$detail" ]; then local _d; _d=$(printf '%s' "$detail" | tr -d '|\n\r'); STEP_DETAIL[$key]="${_d:0:300}"; fi
  CURRENT_STEP="$key"
  export STEP_STATUS_$key="$st" STEP_DETAIL_$key="${STEP_DETAIL[$key]}" INSTALL_STATE BLOG_HOST ADMIN_HOST CURRENT_STEP
  write_status running
}

# 从 journal 里抓 caddy 报的最关键一行（进度页/日志里直接说人话）
journal_caddy_err() {
  local line msg
  line=$(journalctl -u caddy -n 80 --no-pager 2>/dev/null | { grep -E 'Error:|error:|address already in use|bind:|no space|timeout|refusing|unauthori[sz]ed|denied|connection refused' || true; } | tail -1)
  [ -z "$line" ] && return 0
  msg=$(printf '%s' "$line" | { grep -oE '"msg":"[^"]*"' || true; } | tail -1 | sed -E 's/^"msg":"//; s/"$//')
  if [ -z "$msg" ]; then
    case "$line" in
      *Error:*) msg="Error:${line#*Error:}";;
      *error:*) msg="error:${line#*error:}";;
      *)        msg="${line:0:240}";;
    esac
  fi
  printf '%s' "${msg:0:260}"
}

# 兜底：任何未走 die() 的意外退出（set -e 在函数/管道里杀死脚本）都要在终端说人话，
# 否则 redirect 之后终端零输出，用户只看到“屏幕一下子回到提示符”，不知道发生了什么。
_on_exit() {
  local rc=$?
  [ "$rc" -eq 0 ] && return 0
  [ "${INSTALL_STATE:-}" = "failed" ] && return 0   # die() 已处理过
  INSTALL_STATE=failed
  local detail="安装脚本意外退出（exit $rc）。完整日志：${LOG_FILE:-/var/log/myblog-install.log}"
  FAILED_MSG="$detail"; export FAILED_MSG
  type write_status >/dev/null 2>&1 && write_status failed "${CURRENT_STEP:-}" >/dev/null 2>&1 || true
  [ -n "${LOG_FILE:-}" ] && printf '[x] %s\n' "$detail" >>"$LOG_FILE" 2>/dev/null || true
  printf '\n[x] %s\n' "$detail" 2>/dev/null >&3 || true
  return 0
}
trap _on_exit EXIT

die() {
  local msg="$*"
  printf '%s[x]%s %s\n' "$C_RED" "$C_RESET" "$msg" >&2
  [ "$LOG_IS_STDOUT" = "1" ] || printf '[x] %s\n' "$msg" >> "$LOG_FILE"
  printf '\n[x] %s\n' "$msg" 2>/dev/null >&3 || true
  [ -n "$CURRENT_STEP" ] && step "$CURRENT_STEP" failed "$msg" || true
  INSTALL_STATE="failed"
  export INSTALL_STATE FAILED_MSG="$msg"
  write_status failed "$CURRENT_STEP"
  if [ "${STATUS_PORT:-80}" != "0" ]; then
    printf '\n  部署未完成。进度页（如未被本脚本停止）: http://<本机IP>:%s/  —— 其中包含完整日志。\n  全新重装：sudo bash %s/scripts/uninstall.sh --purge --yes 后重新运行本脚本。\n' "$STATUS_PORT" "$INSTALL_DIR" >&2
  else
    printf '\n  部署未完成。完整日志见: %s\n  全新重装：sudo bash %s/scripts/uninstall.sh --purge --yes 后重新运行本脚本。\n' "$LOG_FILE" "$INSTALL_DIR" >&2
  fi
  exit 1
}

# Values below are embedded in Caddy/systemd config and bash -c command strings.
# Validate directive-bearing scalars and restrict the install path to a safe syntax.
if [[ ! "$APP_PORT" =~ ^[0-9]{1,5}$ ]] || (( 10#$APP_PORT < 1 || 10#$APP_PORT > 65535 )); then
  die "MYBLOG_PORT 必须是 1–65535 的整数"
fi
if [[ ! "$STATUS_PORT" =~ ^[0-9]{1,5}$ ]] || (( 10#$STATUS_PORT > 65535 )); then
  die "MYBLOG_STATUS_PORT 必须是 0–65535 的整数（0 表示关闭进度页）"
fi
APP_PORT=$((10#$APP_PORT))
STATUS_PORT=$((10#$STATUS_PORT))
if [[ ! "$INSTALL_DIR" =~ ^/[A-Za-z0-9_./-]+$ ]]; then
  die "MYBLOG_HOME 必须是安全字符组成的绝对路径（仅允许字母、数字、_ . / -）"
fi
INSTALL_DIR=$(realpath -m -- "$INSTALL_DIR" 2>/dev/null) || die "无法规范化 MYBLOG_HOME"
printf -v INSTALL_DIR_Q '%q' "$INSTALL_DIR"
case "$INSTALL_DIR" in
  /|/opt|/usr|/etc|/var|/home|/root|/tmp|/bin|/sbin|/lib|/lib64)
    die "拒绝把 MYBLOG_HOME 指向系统目录：$INSTALL_DIR";;
esac
run()  { if [ "$DRY_RUN" = "1" ]; then printf '[dry-run] %s\n' "$*"; else bash -c "$*"; fi; }
prun() { local t="$1"; shift; if [ "$DRY_RUN" = "1" ]; then printf '[dry-run] %s\n' "$*"; return 0; else timeout "$t" bash -c "$*"; fi; }

# ---------- 前置检查 ----------
[ "$DRY_RUN" = "1" ] || [ "${EUID:-$(id -u)}" -eq 0 ] || die "请使用 root 运行（sudo bash install.sh）"
# Clean pre-hardening world-readable status remnants; unlinking a planted /tmp symlink
# removes only the link, never its target. Do this only after root authorization.
[ "$DRY_RUN" = "1" ] || rm -f -- /tmp/myblog-install-status.json /tmp/myblog-install-status.pid 2>/dev/null || true
mkdir -p "$(dirname "$LOG_FILE")" 2>/dev/null || true
RUN_DIR="$(dirname "$LOG_FILE")"
[ -d "$RUN_DIR" ] || RUN_DIR=/tmp
if [ -L "$LOG_FILE" ]; then die "拒绝使用符号链接作为安装日志: $LOG_FILE"; fi
if [ -e "$LOG_FILE" ] && [ ! -f "$LOG_FILE" ]; then die "安装日志路径不是普通文件: $LOG_FILE"; fi
if ! (umask 077; touch "$LOG_FILE") 2>/dev/null; then
  LOG_FILE="$(umask 077; mktemp /tmp/myblog-install.XXXXXX.log)" || die "无法创建安全安装日志"
fi
chmod 600 "$LOG_FILE" 2>/dev/null || die "无法将安装日志权限限制为 0600"
RUN_DIR="$(dirname "$LOG_FILE")"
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
      # Rocky 8 默认 python3 是 3.6，必须装 AppStream 里的 python311 / python39；
      # 包名有时是 python311、有时是 python3.11，两个都试一遍。
      8*|8) PKG_FAMILY="dnf"; PYTHON_PREF="python311 python3.11 python39 python3";;
      9*|9) PKG_FAMILY="dnf"; PYTHON_PREF="python3.12 python312 python3.11 python311 python3";;
      *) warn "$OS_ID $OS_VER 未经充分测试，将按 dnf 系处理"; PKG_FAMILY="dnf"; PYTHON_PREF="python3";;
    esac;;
  *)
    if [[ "$OS_LIKE" == *debian* || "$OS_LIKE" == *ubuntu* ]]; then PKG_FAMILY="apt"; PYTHON_PREF="python3"
    elif [[ "$OS_LIKE" == *rhel* ]]; then PKG_FAMILY="dnf"; PYTHON_PREF="python3"
    else die "不支持的系统: $OS_ID ($OS_VER)。支持 Debian 11/12/13、Ubuntu 22.04/24.04/26.04、Rocky Linux 8/9"; fi;;
esac
ok "检测到系统: ${PRETTY_NAME:-$OS_ID $OS_VER}（包管理器: $PKG_FAMILY）"

ARCH="$(uname -m)"
case "$ARCH" in
  x86_64|amd64) CADDY_ARCH=amd64; RPM_ARCH=x86_64;;
  aarch64|arm64) CADDY_ARCH=arm64; RPM_ARCH=aarch64;;
  *) die "不支持的架构: $ARCH（仅 x86_64 / arm64）";;
esac

print_banner() {
  cat <<'EOF'
┌──────────────────────────────────────────────┐
│          我的博客 · 一键部署安装程序          │
│   Debian 11-13 · Ubuntu 22-26 · Rocky 8/9    │
└──────────────────────────────────────────────┘
EOF
}
print_banner
log "开始安装。任何一步失败都会给出明确提示。"

# ============================================================
#  已安装检测：install.sh 是“全新部署”向导，它不知道服务器上已经装过。
#  不设防的后果：重新提问域名（留空=全新随机 nip.io 域名！）→ 覆盖 config.json，
#  重写 Caddyfile（同机其它站点配置一起丢，如 nui）。这里提前拦截，并沿用已有域名。
# ============================================================
EXISTING_CFG="$INSTALL_DIR/config.json"
EXISTING_BLOG=""
EXISTING_ADMIN=""
if [ -f "$EXISTING_CFG" ]; then
  EXISTING_BLOG=$(grep -oE '"blog_host"[[:space:]]*:[[:space:]]*"[^"]*"' "$EXISTING_CFG" | head -1 | cut -d'"' -f4)
  EXISTING_ADMIN=$(grep -oE '"admin_host"[[:space:]]*:[[:space:]]*"[^"]*"' "$EXISTING_CFG" | head -1 | cut -d'"' -f4)
  warn "检测到 $INSTALL_DIR 已安装（存在 config.json）"
  warn "全新重装：先 sudo bash ${INSTALL_DIR}/scripts/uninstall.sh --purge --yes，再重新跑本脚本"
  if [ -z "${BLOG_DOMAIN:-}" ] && [ -n "$EXISTING_BLOG" ]; then
    BLOG_DOMAIN="$EXISTING_BLOG"
    ADMIN_DOMAIN="${ADMIN_DOMAIN:-$EXISTING_ADMIN}"
    log "沿用已安装的域名: $BLOG_DOMAIN / ${ADMIN_DOMAIN:-admin.$BLOG_DOMAIN}"
  fi
  if [ "${MYBLOG_ALLOW_REINSTALL:-0}" != "1" ]; then
    if [ "$ASSUME_YES" = "1" ]; then
      die "非交互模式拒绝在已安装环境重跑（避免误覆盖配置）。确认要重新部署：MYBLOG_ALLOW_REINSTALL=1 sudo -E bash install.sh"
    fi
    _ans=""
    if [ -r /dev/tty ] && ( : </dev/tty ) 2>/dev/null; then
      printf '%s' "确实要重新部署吗（保留 data/ 与数据库，域名保持不变）？[y/N] " > /dev/tty
      IFS= read -r _ans < /dev/tty || _ans=""
    fi
    case "$_ans" in [Yy]*) : ;; *) log "已取消，未做任何改动"; exit 0 ;; esac
  fi
fi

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
    if command -v curl >/dev/null 2>&1; then
      ip=$(curl -fs4 --max-time 6 "$url" 2>/dev/null | tr -d ' \n\r' || true)
    elif command -v wget >/dev/null 2>&1; then
      ip=$(wget -q -4 -T 6 -O - "$url" 2>/dev/null | tr -d ' \n\r' || true)
    else
      ip=""
    fi
    if [[ "$ip" =~ ^([0-9]{1,3}\.){3}[0-9]{1,3}$ ]]; then echo "$ip"; return 0; fi
  done
  return 1
}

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

DOMAIN_RE='^([a-zA-Z0-9]([a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?\.)+[a-zA-Z]{2,63}$'
[[ "$BLOG_HOST" =~ $DOMAIN_RE ]] || die "博客域名格式不正确: $BLOG_HOST"
[[ "$ADMIN_HOST" =~ $DOMAIN_RE ]] || die "管理域名格式不正确: $ADMIN_HOST"
[ "$BLOG_HOST" != "$ADMIN_HOST" ] || die "博客域名与管理域名不能相同（需要分开部署两个证书）"
export BLOG_HOST ADMIN_HOST

if [[ "$BLOG_HOST" == *nip.io ]]; then
  log "nip.io 地址无需手动配置 DNS，解析自动指向 ${PUBLIC_IP:-本机IP}"
else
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

LE_EMAIL="${LE_EMAIL:-}"
if [ -z "$LE_EMAIL" ]; then
  LE_EMAIL=$(read_input "Let's Encrypt 通知邮箱（可留空）: " "")
fi
if [ -n "$LE_EMAIL" ] && [[ ! "$LE_EMAIL" =~ ^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$ ]]; then
  die "LE_EMAIL 格式不正确，只接受标准邮箱地址"
fi
if [ -n "${ZEROSSL_EAB_KID:-}" ] && [[ ! "$ZEROSSL_EAB_KID" =~ ^[A-Za-z0-9_-]{1,200}$ ]]; then
  die "ZEROSSL_EAB_KID 格式不正确"
fi
if [ -n "${ZEROSSL_EAB_HMAC_KEY:-}" ] && [[ ! "$ZEROSSL_EAB_HMAC_KEY" =~ ^[A-Za-z0-9_+/=-]{1,500}$ ]]; then
  die "ZEROSSL_EAB_HMAC_KEY 格式不正确"
fi
TG_BOT_TOKEN="${TG_BOT_TOKEN:-}"
TG_CHAT_ID="${TG_CHAT_ID:-}"
if [ -z "$TG_BOT_TOKEN" ] && [ "$ASSUME_YES" != "1" ]; then
  TG_BOT_TOKEN=$(read_input "现在绑定 Telegram Bot Token？（可留空，稍后在后台「设置」中绑定）: " "")
  if [ -n "$TG_BOT_TOKEN" ]; then
    TG_CHAT_ID=$(read_input "TG 媒体存储 Chat ID / 频道用户名: " "")
  fi
fi

DISPLAY_IP="${PUBLIC_IP:-$(hostname -I 2>/dev/null | awk '{print $1}')}"

cat <<EOF
${C_BOLD}
即将部署：
  博客前台（HTTPS）  https://$BLOG_HOST
  管理后台（HTTPS）  https://$ADMIN_HOST
  安装目录           $INSTALL_DIR
  后端端口           127.0.0.1:$APP_PORT
  证书               Let's Encrypt → BuyPass 自动签发（限流时自动换 CA）/ 到期自动续期
  部署进度页         http://${DISPLAY_IP}/  （确认后自动上线，断开 SSH 也能看）
${C_RESET}
EOF
confirm "开始安装？[Y/n] " "Y" || die "已取消"

# ============================================================
#  步骤 1：系统依赖（curl / python3 / venv / pip / openssl …）
#  放在「开始安装？」确认之后：未确认前一行系统命令都不执行
# ============================================================
step sysdeps running "正在安装系统依赖…"
install_base() {
  if [ "$PKG_FAMILY" = "apt" ]; then
    prun 420 'apt-get update -y'
    prun 600 'DEBIAN_FRONTEND=noninteractive apt-get install -y curl ca-certificates tar gzip openssl python3 python3-venv python3-pip sqlite3'
  else
    prun 600 'dnf -y install curl ca-certificates tar gzip openssl sqlite which python3-setuptools'
    local installed=0
    for py in $PYTHON_PREF; do
      if prun 420 "dnf -y install $py ${py}-pip"; then installed=1; break; fi
    done
    [ "$installed" = "1" ] || die "未能安装 Python3（Rocky 8 需要 AppStream 仓库可用）"
  fi
  # 磁盘空间提醒（小 VPS 友好）
  local free_mb
  free_mb=$(df -Pm / 2>/dev/null | awk 'NR==2{print $4}') || free_mb=999999
  if [ "${free_mb:-999999}" -lt 800 ]; then
    warn "根分区剩余空间不足 800MB（当前约 ${free_mb}MB），建议先清理后再部署"
  fi
}
log "安装系统依赖……"
install_base
PYTHON_BIN=""
for py in python3.13 python3.12 python3.11 python3.10 python3.9 python3; do
  if command -v "$py" >/dev/null 2>&1; then PYTHON_BIN=$(command -v "$py"); break; fi
done
[ -n "$PYTHON_BIN" ] || die "未找到 python3"
PY_VER=$("$PYTHON_BIN" -c 'import sys; print("%d.%d" % sys.version_info[:2])')
ok "Python: $PYTHON_BIN ($PY_VER)"
"$PYTHON_BIN" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)' || die "Python 版本过低（需要 ≥ 3.9）"
"$PYTHON_BIN" -c 'import venv' 2>/dev/null || {
  if [ "$PKG_FAMILY" = "apt" ]; then run "DEBIAN_FRONTEND=noninteractive apt-get install -y python3-venv python3-pip"; fi
}
step sysdeps done "Python $PY_VER 就绪"

# ============================================================
#  断线保护：从这里开始忽略 SIGHUP / SIGPIPE，并把输出重定向到日志文件。
#  之后关闭窗口 / 断开 SSH 都不会中断部署；进度由 80 端口的进度页呈现。
# ============================================================
trap '' HUP PIPE INT TERM QUIT
exec 3>&1 4>&2
exec >>"$LOG_FILE" 2>&1 </dev/null
LOG_IS_STDOUT=1
# 此后 stdout 是日志文件：去掉颜色，日志与网页面板都保持纯文本
C_RESET= C_RED= C_GREEN= C_YELLOW= C_BLUE= C_BOLD=

log "=========================================="
log " 部署开始 $(date '+%Y-%m-%d %H:%M:%S')  — 断线保护已启用"
log " 进度页将在端口 ${STATUS_PORT} 上线；访问令牌仅显示在当前终端"
log "=========================================="

# ============================================================
#  部署进度页（Python3 标准库，零依赖；独立会话运行，不受安装进程影响）
# ============================================================
start_status_server() {
  if [ "$STATUS_PORT" = "0" ]; then log "进度页已通过 MYBLOG_STATUS_PORT=0 关闭"; return 0; fi
  [ "$DRY_RUN" = "1" ] && return 0
  sweep_stale_status_pages
  local status_dir
  status_dir=$(mktemp -d /tmp/myblog-status.XXXXXX)
  cat > "$status_dir/server.py" <<'PYEOF'
#!/usr/bin/env python3
import os, sys, hmac, threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs
STATUS_FILE, LOG_FILE, PORT, TOKEN_FILE = sys.argv[1], sys.argv[2], int(sys.argv[3]), sys.argv[4]
with open(TOKEN_FILE, encoding="ascii") as token_file:
    TOKEN = token_file.read().strip()
os.unlink(TOKEN_FILE)
HTML = r"""<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="robots" content="noindex, nofollow"><title>我的博客 · 正在部署</title>
<style>
*{box-sizing:border-box;margin:0;padding:0}
body{min-height:100vh;font-family:"Noto Sans SC","PingFang SC","Microsoft YaHei",system-ui,sans-serif;background:#141218;color:#e6e0e9;display:flex;flex-direction:column;align-items:center;padding:28px 16px 44px}
.brand{display:flex;align-items:center;gap:10px;font-size:15px;color:#cac4d0;letter-spacing:1px;margin-bottom:26px}
.brand .shield{width:30px;height:30px;border-radius:9px;background:#4f378b;display:grid;place-items:center}
.card{width:min(680px,100%);background:#211f26;border-radius:28px;padding:26px 22px;box-shadow:0 8px 32px rgba(0,0,0,.45)}
.orb-wrap{display:flex;flex-direction:column;align-items:center;gap:16px;padding:6px 0 18px;border-bottom:1px solid #49454f}
.orb{width:86px;height:86px;border-radius:26px;position:relative;display:grid;place-items:center;background:#2b2930}
.orb .ring{position:absolute;inset:-9px;border-radius:34px;border:2px solid #d0bcff;opacity:.55;animation:pulse 2.2s ease-in-out infinite}
@keyframes pulse{0%,100%{transform:scale(.94);opacity:.65}50%{transform:scale(1.05);opacity:.25}}
.orb svg{width:40px;height:40px;stroke:#d0bcff;fill:none;stroke-width:1.7;stroke-linecap:round;stroke-linejoin:round}
h1{font-size:19px;font-weight:600;letter-spacing:.5px}
.sub{font-size:12.5px;color:#cac4d0;margin-top:6px;font-variant-numeric:tabular-nums}
.state-chip{display:inline-flex;align-items:center;gap:6px;height:28px;padding:0 12px;border-radius:999px;font-size:11.5px;font-weight:600;background:#4a4458;color:#e8def8;margin-top:12px}
.state-chip.done{background:#1d5a2b;color:#a9e5b7}.state-chip.failed{background:#8c1d18;color:#f2b8b5}
.steps{list-style:none;margin:18px 0 4px;display:flex;flex-direction:column;gap:4px}
.step{display:flex;align-items:center;gap:12px;padding:9px 10px;border-radius:14px;font-size:13.5px}
.step-name{flex:1;min-width:0}
.step-detail{font-size:11px;color:#938f99;margin-top:2px;white-space:pre-wrap;word-break:break-all}
.err-reason{margin:8px 0;padding:10px;border-radius:10px;background:rgba(0,0,0,.35);border:1px solid rgba(255,138,128,.45);color:#ffb4ab;font-family:ui-monospace,Menlo,Consolas,monospace;font-size:12px;line-height:1.6;word-break:break-all;white-space:pre-wrap}
.ic{width:26px;height:26px;flex:none;border-radius:50%;display:grid;place-items:center}
.ic svg{width:16px;height:16px;stroke-width:2;fill:none;stroke-linecap:round;stroke-linejoin:round}
.ic.pending{border:1.6px solid #49454f}
.ic.running{border:none}.ic.running svg{stroke:#d0bcff;animation:spin 1.1s linear infinite}
@keyframes spin{to{transform:rotate(360deg)}}
.ic.done{background:#1d5a2b}.ic.done svg{stroke:#a9e5b7}
.ic.failed{background:#8c1d18}.ic.failed svg{stroke:#f2b8b5}
.step.running{background:#2b2930}
.foot{width:min(680px,100%);margin-top:16px;display:flex;justify-content:space-between;align-items:center;gap:10px;flex-wrap:wrap;font-size:11.5px;color:#938f99}
.btn{display:inline-flex;align-items:center;gap:8px;height:40px;padding:0 18px;border-radius:999px;border:none;font-size:13px;font-weight:600;cursor:pointer;background:#d0bcff;color:#381e72;text-decoration:none}
.btn:active{transform:scale(.96)}
.btn.ghost{background:transparent;color:#d0bcff;border:1px solid #49454f}
.banner{display:none;margin-top:18px;border-radius:18px;padding:16px;font-size:13px;line-height:1.8}
.banner.ok{display:block;background:#1d5a2b;color:#c4f0cf}
.banner.err{display:block;background:#8c1d18;color:#f9dedc}
.banner b{font-size:14px}
.banner a{color:inherit;font-weight:700}
details{margin-top:16px;background:#1d1b20;border-radius:16px;overflow:hidden}
summary{cursor:pointer;padding:12px 16px;font-size:12.5px;color:#cac4d0;user-select:none}
pre{max-height:220px;overflow:auto;padding:0 16px 14px;font-size:10.5px;line-height:1.7;color:#b9b2c4;font-family:ui-monospace,Consolas,monospace;white-space:pre-wrap;word-break:break-all}
@media (prefers-reduced-motion:reduce){*{animation:none!important;transition:none!important}}
</style></head><body>

<div class="brand"><span class="shield"><svg viewBox="0 0 24 24" width="17" height="17" stroke="#d0bcff" stroke-width="2" fill="none" stroke-linecap="round" stroke-linejoin="round"><path d="M12 22s8-3.6 8-10V5l-8-3-8 3v7c0 6.4 8 10 8 10z"/></svg></span>我的博客 · 部署进度</div>

<div class="card">
  <div class="orb-wrap">
    <div class="orb" id="orb"><div class="ring"></div>
      <svg id="orbIcon" viewBox="0 0 24 24"><path d="M10 13a5 5 0 0 0 7.54.54l3-3a5 5 0 0 0-7.07-7.07l-1.72 1.71"/><path d="M14 11a5 5 0 0 0-7.54-.54l-3 3a5 5 0 0 0 7.07 7.07l1.71-1.71"/></svg>
    </div>
    <div style="text-align:center">
      <h1 id="bigTitle">正在部署我的博客</h1>
      <div class="sub" id="bigSub">准备中…</div>
      <span class="state-chip" id="stateChip">部署进行中</span>
    </div>
  </div>

  <ul class="steps" id="steps"></ul>

  <div class="banner" id="banner"></div>

  <details open>
    <summary>实时日志（自动刷新）<span id="logPath" style="opacity:.6"></span></summary>
    <pre id="logBox">（等待日志…）</pre>
  </details>

  <div style="display:flex;gap:10px;margin-top:14px;flex-wrap:wrap">
    <button class="btn ghost" id="copyBtn"><svg width="15" height="15" viewBox="0 0 24 24" stroke="currentColor" stroke-width="2" fill="none" stroke-linecap="round" stroke-linejoin="round"><rect x="9" y="9" width="12" height="12" rx="2"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/></svg>复制日志</button>
    <a class="btn" id="openBlogBtn" href="#" style="display:none"><svg width="15" height="15" viewBox="0 0 24 24" stroke="currentColor" stroke-width="2" fill="none" stroke-linecap="round" stroke-linejoin="round"><path d="M18 13v6a2 2 0 0 1-2 2H6a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h6"/><polyline points="15 3 21 3 21 9"/><line x1="10" y1="14" x2="21" y2="3"/></svg>打开博客</a>
  </div>
</div>

<div class="foot"><span>部署完成后此地址将由你的博客自动接管</span><span id="hostEcho"></span></div>

<script>
var STATUS_TOKEN='__STATUS_TOKEN__';
var stepsEl=document.getElementById('steps'),logBox=document.getElementById('logBox'),bigTitle=document.getElementById('bigTitle'),bigSub=document.getElementById('bigSub'),stateChip=document.getElementById('stateChip'),banner=document.getElementById('banner'),orbIcon=document.getElementById('orbIcon'),openBlog=document.getElementById('openBlogBtn'),copyBtn=document.getElementById('copyBtn');
document.getElementById('hostEcho').textContent='当前地址: '+location.host;
var ICONS={
 pending:'<span class="ic pending"></span>',
 running:'<span class="ic running"><svg viewBox="0 0 24 24"><circle cx="12" cy="12" r="9" stroke-opacity=".25"/><path d="M21 12a9 9 0 0 0-9-9"/></svg></span>',
 done:'<span class="ic done"><svg viewBox="0 0 24 24"><polyline points="20 6 9 17 4 10"/></svg></span>',
 failed:'<span class="ic failed"><svg viewBox="0 0 24 24"><line x1="6" y1="6" x2="18" y2="18"/><line x1="18" y1="6" x2="6" y2="18"/></svg></span>'};
var STEP_NAMES={sysdeps:'安装系统依赖',caddy:'安装 Caddy（自动 HTTPS）',app:'获取应用代码',venv:'Python 环境与依赖',config:'站点配置 / 域名 / HTTPS 证书',services:'systemd 服务与防火墙',verify:'启动服务并验证'};
var lastLog='',lastState='';
function esc(s){return String(s==null?'':s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;');}
function fmtElapsed(a,b){var s=Math.max(0,(b||Math.floor(Date.now()/1000))-a);var m=Math.floor(s/60);return (m?m+' 分 ':'')+(s%60)+' 秒';}
function render(s){
 lastState=s.state;
 var html='';
 (s.steps||[]).forEach(function(st){
   html+='<li class="step '+esc(st.status)+'">'+(ICONS[st.status]||ICONS.pending)+'<span class="step-name">'+esc(STEP_NAMES[st.key]||st.key)+(st.detail?'<div class="step-detail">'+esc(st.detail)+'</div>':'')+'</span></li>';
 });
 stepsEl.innerHTML=html||'<li class="step"><span class="step-name" style="color:#938f99">正在初始化…</span></li>';
 bigSub.textContent='已用时 '+fmtElapsed(s.started_at||Math.floor(Date.now()/1000), s.state==='running'?null:s.finished_at)+' · 版本 '+(s.version||'');
 if(s.state==='done'){
   stateChip.textContent='部署完成';stateChip.className='state-chip done';
   bigTitle.textContent='部署完成';
   orbIcon.innerHTML='<polyline points="20 6 9 17 4 10"/>';
   banner.className='banner ok';
   var certHtml='';
   if(s.cert&&s.cert.state==='failed'){
     certHtml='<div style="margin-top:10px;padding:10px;border-radius:10px;background:rgba(255,82,82,.22);line-height:1.7"><b>⚠️ HTTPS 证书未签发成功，网站暂时打不开</b><br>'+esc(s.cert.detail)+'<br>排查：SSH 执行 <b>journalctl -u caddy -n 80 --no-pager</b><br>Caddy 会持续在后台自动重试；恢复后会自动可用，无需重装。<br>也可以稍后运行 <b>l-ui deploy</b> 查看证书状态。</div>';
   }else if(s.cert&&s.cert.state==='ok'&&s.cert.detail){
     certHtml='<div style="margin-top:8px;opacity:.95">ℹ️ '+esc(s.cert.detail)+'</div>';
   }
   banner.innerHTML='<b>博客已上线</b><br>博客前台：<a href="https://'+esc(s.blog_host)+'/">https://'+esc(s.blog_host)+'/</a><br>管理后台：<a href="https://'+esc(s.admin_host)+'/">https://'+esc(s.admin_host)+'/</a><br>管理域名打不开时，可用应急入口：<a href="https://'+esc(s.blog_host)+'/admin/">https://'+esc(s.blog_host)+'/admin/</a><br>首次进入管理后台会要求设置管理员账号密码。<br>SSH 里输入 <b>l-ui</b>（大小写均可）打开管理菜单：启动 / 停止 / 重启 / 日志 / 重置密码。'+certHtml;
   if(s.blog_host){openBlog.href='https://'+s.blog_host+'/';openBlog.style.display='inline-flex';}
   document.title='我的博客 · 部署完成';
 }else if(s.state==='failed'){
   stateChip.textContent='部署失败';stateChip.className='state-chip failed';
   bigTitle.textContent='部署未完成';
   orbIcon.innerHTML='<line x1="6" y1="6" x2="18" y2="18"/><line x1="18" y1="6" x2="6" y2="18"/>';
   banner.className='banner err';
   banner.innerHTML='<b>某一步执行失败</b><br>'+(s.failed_msg?'<div class="err-reason">'+esc(s.failed_msg)+'</div>':'')+'修复后重新运行安装脚本即可（可安全重跑）。下方「实时日志」里也有本次完整日志。'+(s.failed_step?'<br>失败步骤：'+esc(STEP_NAMES[s.failed_step]||s.failed_step):'');
   document.title='我的博客 · 部署失败';
 }else{
   stateChip.textContent='部署进行中';stateChip.className='state-chip';
   document.title='我的博客 · 正在部署';
 }
 if(s.log_file){document.getElementById('logPath').textContent=' · '+s.log_file;}
}
function tick(){
 fetch('/status.json?token='+encodeURIComponent(STATUS_TOKEN),{cache:'no-store'}).then(function(r){return r.json();}).then(function(s){
   render(s);
   fetch('/log?token='+encodeURIComponent(STATUS_TOKEN),{cache:'no-store'}).then(function(r){return r.text();}).then(function(t){
     var lines=t.split('\n');var tail=lines.slice(-40).join('\n');
     if(tail!==lastLog){lastLog=tail;logBox.textContent=tail;logBox.scrollTop=logBox.scrollHeight;}
   }).catch(function(){});
 }).catch(function(){bigSub.textContent='状态读取失败，正在重试…';});
}
copyBtn.addEventListener('click',function(){
 var text='我的博客 · 部署日志\n\n'+lastLog;
 function fallback(){var ta=document.createElement('textarea');ta.value=text;ta.style.position='fixed';ta.style.opacity='0';document.body.appendChild(ta);ta.select();try{document.execCommand('copy');copyBtn.textContent='已复制到剪贴板';}catch(e){copyBtn.textContent='复制失败，请手动选择下方日志';}document.body.removeChild(ta);}
 if(navigator.clipboard&&navigator.clipboard.writeText){navigator.clipboard.writeText(text).then(function(){copyBtn.textContent='已复制到剪贴板';},fallback);}else{fallback();}
 setTimeout(function(){copyBtn.innerHTML='<svg width="15" height="15" viewBox="0 0 24 24" stroke="currentColor" stroke-width="2" fill="none" stroke-linecap="round" stroke-linejoin="round"><rect x="9" y="9" width="12" height="12" rx="2"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/></svg>复制日志';},2600);
});
setInterval(tick,2000);tick();
</script></body></html>"""
class BoundedThreadingHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 32
    def __init__(self, *args, **kwargs):
        self._slots = threading.BoundedSemaphore(16)
        super().__init__(*args, **kwargs)
    def get_request(self):
        request, client_address = super().get_request()
        request.settimeout(10)
        return request, client_address
    def process_request(self, request, client_address):
        if not self._slots.acquire(blocking=False):
            request.close()
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._slots.release()
            raise
    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()

class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def _authorized(self):
        qs = parse_qs(urlparse(self.path).query)
        return hmac.compare_digest((qs.get("token") or [""])[0], TOKEN)
    def _send(self, body, ctype="text/html; charset=utf-8", code=200):
        data = body.encode("utf-8") if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(data)
    def do_GET(self):
        if not self._authorized():
            self._send("Forbidden", "text/plain; charset=utf-8", 403)
            return
        path = urlparse(self.path).path
        if path == "/" or path.startswith("/index"):
            self._send(HTML.replace("__STATUS_TOKEN__", TOKEN))
        elif path == "/status.json":
            try:
                with open(STATUS_FILE, "rb") as f: data = f.read()
            except OSError:
                data = b'{"state":"running","steps":[],"started_at":0,"version":""}'
            self._send(data, "application/json; charset=utf-8")
        elif path == "/log":
            try:
                with open(LOG_FILE, "rb") as f:
                    f.seek(0, os.SEEK_END); size = f.tell(); f.seek(max(0, size - 65536)); data = f.read()
            except OSError:
                data = b"(log not ready)"
            self._send(data, "text/plain; charset=utf-8")
        else:
            self._send("Not Found", "text/plain; charset=utf-8", 404)
BoundedThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
PYEOF
  (umask 077; printf '%s' "$STATUS_TOKEN" > "$status_dir/token")
  chmod 600 "$status_dir/token"
  # 端口被占用就换 8081，再不行就放弃进度页（不影响安装）
  local port="$STATUS_PORT"
  if ! "$PYTHON_BIN" - "$port" <<'PY'
import socket, sys
s = socket.socket()
try:
    s.bind(("0.0.0.0", int(sys.argv[1])))
    sys.exit(0)
except OSError:
    sys.exit(1)
finally:
    s.close()
PY
  then
    warn "端口 $port 被占用，进度页改用 8081；若 8081 也被占用则跳过进度页"
    port=8081
    "$PYTHON_BIN" - "$port" <<'PY' || { warn "进度页启动失败（不影响安装本体）"; return 0; }
import socket, sys
s = socket.socket()
s.bind(("0.0.0.0", int(sys.argv[1])))
PY
  fi
  export STATUS_PORT="$port"
  rm -f "$STATUS_PIDFILE"
  # 脚本 trap '' TERM 之后子进程会继承 SIG_IGN —— 否则进度页永远杀不掉、:80 一直被占。
  # 用子 shell 把信号重置为默认再 exec：python 拿到默认 SIGTERM，kill 就能杀。
  ( trap - HUP INT TERM PIPE QUIT; exec "$PYTHON_BIN" "$status_dir/server.py" "$STATUS_FILE" "$LOG_FILE" "$STATUS_PORT" "$status_dir/token" ) >/dev/null 2>&1 &
  "$PYTHON_BIN" - "$STATUS_PIDFILE" "$!" <<'PY'
import os, sys, tempfile
path, pid = sys.argv[1:3]
fd, tmp = tempfile.mkstemp(prefix=".myblog-status-pid.", dir=os.path.dirname(path) or ".")
try:
    os.fchmod(fd, 0o600)
    with os.fdopen(fd, "w", encoding="ascii") as f:
        f.write(pid + "\n")
    os.replace(tmp, path)
finally:
    try: os.unlink(tmp)
    except FileNotFoundError: pass
PY
  STATUS_ENABLED=1
  printf '[*] 部署进度页已上线: http://%s:%s/?token=%s\n' "$DISPLAY_IP" "$STATUS_PORT" "$STATUS_TOKEN" >&3
  log "部署进度页已上线（访问令牌未写入安装日志）"
}

_is_status_server_pid() {
  local pid="$1" args uid
  [[ "$pid" =~ ^[0-9]+$ ]] || return 1
  args=$(ps -p "$pid" -o args= 2>/dev/null || true)
  [[ "$args" =~ myblog-status\.[A-Za-z0-9]*/server\.py ]] || return 1
  uid=$(ps -p "$pid" -o uid= 2>/dev/null | tr -d '[:space:]')
  [ "$uid" = "0" ]
}

stop_status_server() {
  [ -f "$STATUS_PIDFILE" ] || { STATUS_ENABLED=0; return 0; }
  local old_pid i
  old_pid=$(cat "$STATUS_PIDFILE" 2>/dev/null || true)
  rm -f "$STATUS_PIDFILE"
  if [ -n "$old_pid" ] && _is_status_server_pid "$old_pid"; then
    kill "$old_pid" 2>/dev/null || true          # TERM（新进度页已重置信号，默认可杀）
    for i in $(seq 1 12); do                       # 最多等 ~3 秒让它死透
      kill -0 "$old_pid" 2>/dev/null || break
      sleep 0.25
    done
    if kill -0 "$old_pid" 2>/dev/null; then
      kill -9 "$old_pid" 2>/dev/null || true       # 老进程（继承 SIG_IGN）只能 KILL
      for i in $(seq 1 5); do
        kill -0 "$old_pid" 2>/dev/null || break
        sleep 0.2
      done
    fi
  fi
  STATUS_ENABLED=0
}

# 上一次运行遗留的进度页：pidfile 可能已被覆盖，光靠它找不到。按命令行特征扫一遍（只杀我们生成的 server.py）
sweep_stale_status_pages() {
  [ "$DRY_RUN" = "1" ] && return 0
  command -v pgrep >/dev/null 2>&1 || return 0
  local pid
  pgrep -f 'myblog-status\.[A-Za-z0-9]*/server\.py' 2>/dev/null | while read -r pid; do
    [ -n "$pid" ] && [ "$pid" != "$$" ] || continue
    # /tmp names are attacker-creatable; never let a forged command line make root
    # kill another user's process while sweeping stale installer servers.
    proc_uid=$(ps -o uid= -p "$pid" 2>/dev/null | tr -d '[:space:]')
    [ "$proc_uid" = "0" ] || continue
    kill -9 "$pid" 2>/dev/null || true
  done || true
  return 0
}

# ============================================================
#  端口检查（先杀掉上一次运行残留的进度页，再查 80/443）
# ============================================================
if [ -f "$STATUS_PIDFILE" ] && [ "$DRY_RUN" != "1" ]; then
  old_pid=$(cat "$STATUS_PIDFILE" 2>/dev/null || true)
  if [ -n "$old_pid" ] && _is_status_server_pid "$old_pid"; then
    warn "检测到上一次安装残留的进度页（PID $old_pid），已停止"
    kill "$old_pid" 2>/dev/null || true
    sleep 0.5
    kill -9 "$old_pid" 2>/dev/null || true
    rm -f "$STATUS_PIDFILE"
  fi
fi
sweep_stale_status_pages   # 连 pidfile 都一并失效的僵尸也要清掉，:80 才能腾出来

check_ports() {
  local in_use=0
  if command -v ss >/dev/null 2>&1; then
    ss -ltn 2>/dev/null | grep -qE '[:.]80[[:space:]]' && in_use=1
    ss -ltn 2>/dev/null | grep -qE '[:.]443[[:space:]]' && in_use=1
  fi
  [ "$in_use" = "0" ] && return 0
  warn "80/443 端口已被占用"
  if [ "${FORCE_PORTS:-0}" = "1" ]; then
    warn "FORCE_PORTS=1：将停止并禁用 nginx/httpd/apache2/caddy（若存在）"
    for svc in nginx httpd apache2 caddy; do run "systemctl stop $svc 2>/dev/null || true"; run "systemctl disable $svc 2>/dev/null || true"; done
    return 0
  fi
  # 本安装器生成的 Caddyfile（含“由 install.sh 生成”标记）且 80/443 由 caddy 占用
  # → 这是“重新部署”而不是冲突：放行继续，进度页自动退到 8081，结束后统一 reload caddy。
  if [ -f /etc/caddy/Caddyfile ] && grep -q '由 install.sh 生成' /etc/caddy/Caddyfile \
     && ss -ltnp 2>/dev/null | grep -E '[:.](80|443)\b' | grep -qi caddy; then
    warn "80/443 由本站 Caddy（install.sh 生成）占用——按重新部署继续（进度页改用 8081，完成后自动重载 Caddy）"
    return 0
  fi
  ss -ltnp 2>/dev/null | grep -E '[:.](80|443)\b' || true
  die "80/443 被其它服务占用。全新重装：先 sudo bash ${INSTALL_DIR}/scripts/uninstall.sh --purge --yes 再重新跑本脚本；切勿对非本站服务用 FORCE_PORTS=1（会连同 nui 等同机站点一起停掉）"
}
check_ports

# 启动进度页（失败不影响安装本体）
start_status_server
write_status running

# ============================================================
#  步骤 2：安装 Caddy（自动 HTTPS）—— 国内 VPS 优化
# ============================================================
step caddy running "正在安装 Caddy（系统源 → COPR/Cloudsmith 官方源 → TUNA/GitHub 二进制兜底）…"
# All installer downloads are HTTPS; also reject HTTPS redirects that downgrade to HTTP.
CURL_OPTS="--proto =https --proto-redir =https -fL --retry 3 --connect-timeout 10"

sha256_ok() { # sha256_ok <file> <expected-lowercase>
  local file="$1" expected="${2,,}" actual
  [ -n "$expected" ] || return 1
  actual=$(sha256sum "$file" 2>/dev/null | awk '{print tolower($1)}')
  [ "$actual" = "$expected" ]
}

caddy_verify_archive() { # caddy_verify_archive <file> <version>
  local file="$1" version="$2" sums expected name
  if [ -n "$CADDY_SHA256" ]; then
    if sha256_ok "$file" "$CADDY_SHA256"; then return 0; fi
    warn "Caddy 校验失败（与 CADDY_SHA256 不匹配），拒绝使用该文件"
    return 1
  fi
  name="caddy_${version}_linux_${CADDY_ARCH}.tar.gz"
  sums=$(curl -fsSL --max-time 30 "https://github.com/caddyserver/caddy/releases/download/v${version}/caddy_${version}_checksums.txt" 2>/dev/null || true)
  if [ -z "$sums" ]; then
    warn "无法获取 Caddy 官方 checksums，拒绝使用未经校验的二进制；可用 CADDY_SHA256 固定哈希后重试"
    return 1
  fi
  expected=$(printf '%s\n' "$sums" | awk -v n="$name" '$2 == n || $2 == "*"n {print $1; exit}')
  if [ -z "$expected" ]; then
    warn "官方 checksums 中没有 $name，拒绝使用该二进制"
    return 1
  fi
  if sha256_ok "$file" "$expected"; then return 0; fi
  warn "Caddy 校验失败：下载内容与官方 checksum 不一致"
  return 1
}

caddy_binary_from_urls() {
  local version="$1"
  local tmpdir
  tmpdir=$(mktemp -d)
  local -a urls=(
    "https://mirrors.tuna.tsinghua.edu.cn/github-release/caddyserver/caddy/v${version}/caddy_${version}_linux_${CADDY_ARCH}.tar.gz"
    "https://mirrors.tuna.tsinghua.edu.cn/github-release/caddyserver/caddy/caddy_${version}_linux_${CADDY_ARCH}.tar.gz"
    "https://github.com/caddyserver/caddy/releases/download/v${version}/caddy_${version}_linux_${CADDY_ARCH}.tar.gz"
  )
  local url
  for url in "${urls[@]}"; do
    log "尝试下载 Caddy v${version}: $url"
    if curl $CURL_OPTS --max-time 300 -o "$tmpdir/caddy.tar.gz" "$url" \
       && caddy_verify_archive "$tmpdir/caddy.tar.gz" "$version" \
       && tar -xzf "$tmpdir/caddy.tar.gz" -C "$tmpdir" caddy 2>/dev/null; then
      install -m 0755 "$tmpdir/caddy" /usr/local/bin/caddy
      rm -rf "$tmpdir"
      return 0
    fi
    warn "下载失败，尝试下一个源……"
  done
  rm -rf "$tmpdir"
  return 1
}

install_caddy_cloudsmith() {
  # Caddy 官方 RPM 仓库（Cloudsmith CDN），Rocky/RHEL 8/9 通用
  local major="${OS_VER%%.*}"
  log "配置 Caddy 官方 RPM 源（Cloudsmith，el${major:-9}）…"
  if ! curl -1sLf $CURL_OPTS --max-time 60 -o /etc/yum.repos.d/caddy-stable.repo \
      "https://dl.cloudsmith.io/public/caddy/stable/rpm/el/${major:-9}/${RPM_ARCH}/caddy.repo"; then
    warn "Cloudsmith caddy.repo 下载失败"
    return 1
  fi
  # 预导入 GPG key（.repo 里也声明了 gpgkey，双保险）
  rpm --import "https://dl.cloudsmith.io/public/caddy/stable/gpg.key" 2>/dev/null || true
  if prun 300 'dnf -y install caddy'; then
    log "已通过 Caddy 官方 RPM 源安装"
    return 0
  fi
  rm -f /etc/yum.repos.d/caddy-stable.repo
  return 1
}

install_caddy() {
  if [ "$DRY_RUN" = "1" ]; then
    printf '[dry-run] 安装 Caddy：系统包 → COPR 官方源（@caddy/caddy）→ Cloudsmith 官方 RPM 源 → TUNA/GitHub 二进制兜底\n'
    CADDY_FROM_BINARY=0
    return 0
  fi
  if command -v caddy >/dev/null 2>&1; then
    ok "Caddy 已存在: $(caddy version 2>/dev/null | head -1)"
    # 只装了二进制、没有 systemd 单元时，后面的 reload/restart 会直接失败；
    # 标记成“二进制安装”，让后面的配置步骤补建 caddy.service。
    if command -v systemctl >/dev/null 2>&1 && ! systemctl cat caddy.service >/dev/null 2>&1; then
      warn "检测到 Caddy 但没有 caddy.service，稍后补建 systemd 服务"
      CADDY_FROM_BINARY=1
      CADDY_BIN="$(command -v caddy)"
    fi
    return 0
  fi
  log "安装 Caddy……"
  if [ "$PKG_FAMILY" = "apt" ]; then
    if prun 420 'apt-get update -y && DEBIAN_FRONTEND=noninteractive apt-get install -y caddy'; then
      systemctl enable caddy >/dev/null 2>&1 || true
      ok "Caddy 已通过系统包安装"
      return 0
    fi
    warn "系统仓库中没有可用的 Caddy，改用镜像二进制……"
  else
    # Rocky / RHEL：系统源 → COPR 官方源 → Cloudsmith 官方 RPM 源 → 二进制兜底
    if prun 240 'dnf -y install caddy'; then
      systemctl enable caddy >/dev/null 2>&1 || true
      ok "Caddy 已通过系统包安装"
      return 0
    fi
    warn "系统仓库中没有 Caddy，改用 COPR 官方源（Rocky 官方文档做法）……"
    if prun 420 "dnf -y install 'dnf-command(copr)' || dnf -y install dnf-plugins-core" \
       && prun 180 'dnf copr enable -y @caddy/caddy' \
       && prun 300 'dnf -y install caddy'; then
      systemctl enable caddy >/dev/null 2>&1 || true
      ok "Caddy 已通过 COPR 官方源安装"
      return 0
    fi
    warn "COPR 安装失败，改用 Caddy 官方 RPM 源（Cloudsmith）……"
    if install_caddy_cloudsmith; then
      systemctl enable caddy >/dev/null 2>&1 || true
      ok "Caddy 已通过 Caddy 官方 RPM 源安装"
      return 0
    fi
    warn "DNF 途径全部失败，改用二进制镜像（TUNA 清华镜像 → GitHub 官方）……"
  fi
  # 二进制兜底：TUNA 清华镜像 → 官方 GitHub
  local version="${CADDY_VERSION:-}"
  version="${version#v}"
  if [ -z "$version" ]; then
    version=$(curl $CURL_OPTS --max-time 20 https://api.github.com/repos/caddyserver/caddy/releases/latest 2>/dev/null | grep -oE '"tag_name"[[:space:]]*:[[:space:]]*"v[0-9.]+"' | grep -oE '[0-9.]+' | head -1 || true)
  fi
  # GitHub API 被墙时没有版本号可查；用一个确实存在的旧稳定版兜底，
  # 宁可装旧版也不要拼出 404 的版本号。
  version="${version:-2.10.0}"
  caddy_binary_from_urls "$version" || die "Caddy 安装失败。请手动安装后重跑本脚本：Rocky 见 https://docs.rockylinux.org/9/guides/web/caddy/ ，或设置 CADDY_VERSION 后重试"
  CADDY_FROM_BINARY=1
  CADDY_BIN=/usr/local/bin/caddy
  ok "Caddy v${version} 已安装到 /usr/local/bin/caddy"
}
CADDY_FROM_BINARY=0
CADDY_BIN=/usr/local/bin/caddy
export CADDY_BIN
install_caddy
# 系统包自动拉起的 caddy 会占用 80 端口，先停掉（最终步骤统一拉起）
if command -v systemctl >/dev/null 2>&1; then systemctl stop caddy >/dev/null 2>&1 || true; fi
# 手工装二进制的人常常直接 `caddy run`，没有 service；systemctl 停不掉它，
# 新的 caddy.service 启动时会抢不到 80/443。仅在确认没有 caddy.service 时
# 结束这个独立进程，避免和随后补建的单元冲突。
if [ "$DRY_RUN" != "1" ] && [ "$CADDY_FROM_BINARY" = "1" ] \
   && command -v systemctl >/dev/null 2>&1 && ! systemctl cat caddy.service >/dev/null 2>&1 \
   && command -v pgrep >/dev/null 2>&1 && pgrep -x caddy >/dev/null 2>&1; then
  warn "检测到没有 systemd 单元的独立 Caddy 进程，先停止以释放 80/443"
  pkill -TERM -x caddy 2>/dev/null || true
  sleep 2
  pkill -KILL -x caddy 2>/dev/null || true
fi
step caddy done "$(command -v caddy >/dev/null 2>&1 && caddy version 2>/dev/null | head -1 || echo '将安装 Caddy')"

# ============================================================
#  步骤 3：获取应用代码
# ============================================================
step app running "正在获取应用代码…"
fetch_app() {
  local tar_excludes=(
    --exclude='./.git'
    --exclude='./data'
    --exclude='./config.json'
    --exclude='./.env'
    --exclude='./venv'
    --exclude='./.venv'
    --exclude='./.venv-audit'
    --exclude='./.pytest_cache'
    --exclude='./.ruff_cache'
    --exclude='./tests'
    --exclude='./docs'
    --exclude='./pyproject.toml'
    --exclude='__pycache__'
    --exclude='*.pyc'
  )
  if [ -f "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/server/requirements.txt" ]; then
    SCRIPT_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
    log "使用脚本旁的本地代码: $SCRIPT_DIR"
    # 从已安装目录里的 install.sh 重跑时，源目录就是目标目录。
    # 再 tar 覆盖自己会把正在读取的文件截断，轻则报 “file changed as we read it”，
    # 重则留下半截代码；这种情况直接保留现有代码，只重装依赖和服务。
    local src_real="" dst_real=""
    src_real=$(cd "$SCRIPT_DIR" 2>/dev/null && pwd -P) || src_real=""
    dst_real=$(cd "$INSTALL_DIR" 2>/dev/null && pwd -P) || dst_real=""
    if [ -n "$src_real" ] && [ "$src_real" = "$dst_real" ]; then
      log "安装目录就是脚本目录，保留现有代码（跳过自我复制）"
      return 0
    fi
    run "mkdir -p $INSTALL_DIR_Q"
    if [ "$DRY_RUN" = "1" ]; then printf '[dry-run] tar 复制 %s → %s\n' "$SCRIPT_DIR" "$INSTALL_DIR"; return 0; fi
    ( cd "$SCRIPT_DIR" && tar "${tar_excludes[@]}" -cf - . ) | tar -xf - -C "$INSTALL_DIR"
    return 0
  fi
  if [[ "$REPO_TARBALL" != "$REPO_TARBALL_DEFAULT" && -z "$REPO_SHA256" ]]; then
    die "自定义 REPO_TARBALL 必须同时设置 REPO_SHA256，拒绝下载并执行未校验的源码包"
  fi
  log "下载应用代码: $REPO_TARBALL"
  local tmpdir
  tmpdir=$(mktemp -d)
  run "curl $CURL_OPTS --max-time 600 -o '$tmpdir/src.tar.gz' $REPO_TARBALL_Q"
  if [ -n "$REPO_SHA256" ]; then
    if ! sha256_ok "$tmpdir/src.tar.gz" "$REPO_SHA256"; then
      rm -rf "$tmpdir"
      die "应用代码包 sha256 与 REPO_SHA256 不一致，已拒绝解压"
    fi
  else
    warn "未设置 REPO_SHA256：无法校验代码包完整性（自定义源建议设置）"
  fi
  run "mkdir -p $INSTALL_DIR_Q"
  run "tar -xzf '$tmpdir/src.tar.gz' -C '$tmpdir'"
  if [ "$DRY_RUN" != "1" ]; then
    local src
    src=$(find "$tmpdir" -maxdepth 1 -mindepth 1 -type d | head -1)
    [ -n "$src" ] || { rm -rf "$tmpdir"; die "代码包解压后未找到根目录"; }
    ( cd "$src" && tar "${tar_excludes[@]}" -cf - . ) | tar -xf - -C "$INSTALL_DIR"
    rm -rf "$tmpdir"
  fi
}
fetch_app
[ "$DRY_RUN" = "1" ] || [ -f "$INSTALL_DIR/server/requirements.txt" ] || die "应用代码获取失败（缺少 server/requirements.txt）"
step app done "代码已就位: $INSTALL_DIR"

# ============================================================
#  步骤 4：Python 虚拟环境 + 依赖（官方 PyPI 失败自动回退清华镜像）
# ============================================================
step venv running "正在创建虚拟环境并安装依赖…"
log "创建虚拟环境并安装 Python 依赖……"
printf -v VENV_DIR_Q '%q' "$INSTALL_DIR/venv"
printf -v PYTHON_BIN_Q '%q' "$PYTHON_BIN"
run "rm -rf $VENV_DIR_Q"
run "$PYTHON_BIN_Q -m venv $VENV_DIR_Q"
# Rocky/RHEL 的 ensurepip 可能被禁用（虚拟环境创建成功但缺 pip）→ 补齐或给出确切修复办法
if [ "$DRY_RUN" != "1" ] && [ ! -x "$INSTALL_DIR/venv/bin/pip" ]; then
  warn "虚拟环境缺少 pip（Rocky/RHEL 的 ensurepip 可能未启用），尝试补齐……"
  if ! "$INSTALL_DIR/venv/bin/python" -m ensurepip --upgrade >/dev/null 2>&1; then
    # RHEL/Rocky 常整体移除 ensurepip → 用官方引导脚本补齐（等价于 dnf 安装 pip）
    warn "ensurepip 不可用，改用 bootstrap.pypa.io 引导安装 pip……"
    if ! curl -fsSL --max-time 90 https://bootstrap.pypa.io/get-pip.py | "$INSTALL_DIR/venv/bin/python" - >/dev/null 2>&1; then
      die "虚拟环境启用 pip 失败。Rocky 9 请先执行: sudo dnf install python3.11-pip（如装了 3.12 则用 python3.12-pip）后重新运行本脚本"
    fi
  fi
  ok "pip 已在虚拟环境中启用"
fi
PIP_INDEX="${PIP_INDEX_URL:-https://pypi.org/simple}"
if [[ ! "$PIP_INDEX" =~ ^https://[^[:space:]]+$ ]]; then
  die "PIP_INDEX_URL 必须是无空白字符的 HTTPS URL"
fi
# Keep a potentially credential-bearing index URL in the process environment, not pip argv.
export PIP_INDEX_URL="$PIP_INDEX"
printf -v PIP_BIN_Q '%q' "$INSTALL_DIR/venv/bin/pip"
printf -v REQUIREMENTS_Q '%q' "$INSTALL_DIR/server/requirements.txt"
if ! prun 600 "$PIP_BIN_Q install --disable-pip-version-check --no-input -r $REQUIREMENTS_Q"; then
  warn "官方 PyPI 安装失败，回退清华镜像……"
  export PIP_INDEX_URL="https://pypi.tuna.tsinghua.edu.cn/simple"
  prun 600 "$PIP_BIN_Q install --disable-pip-version-check --no-input -r $REQUIREMENTS_Q" || die "Python 依赖安装失败（可设置 PIP_INDEX_URL 指定镜像）"
fi
unset PIP_INDEX_URL
step venv done "依赖安装完成"

# ============================================================
#  步骤 5：运行用户 / config.json / Caddyfile / myblog.service
# ============================================================
step config running "正在写入站点配置与 Caddyfile…"
if ! id myblog >/dev/null 2>&1; then run "useradd --system --no-create-home --shell /sbin/nologin myblog || useradd --system --no-create-home --shell /usr/sbin/nologin myblog"; fi
printf -v DATA_DIR_Q '%q' "$INSTALL_DIR/data"
run "mkdir -p $DATA_DIR_Q"
run "chown -R myblog:myblog $DATA_DIR_Q"
run "chmod 700 $DATA_DIR_Q"

log "写入站点配置……"
if [ "$DRY_RUN" != "1" ]; then
  SETUP_TOKEN=$(TG_BOT_TOKEN="$TG_BOT_TOKEN" TG_CHAT_ID="$TG_CHAT_ID" \
    python3 - "$INSTALL_DIR/config.json" "$BLOG_HOST" "$ADMIN_HOST" "$APP_PORT" <<'PY'
import grp, json, os, pwd, re, secrets, sys, tempfile
path, blog, admin, app_port = sys.argv[1:5]
tg_token = os.environ.get("TG_BOT_TOKEN", "")
tg_chat = os.environ.get("TG_CHAT_ID", "")
cfg = {}
try:
    with open(path, encoding="utf-8") as f:
        cfg = json.load(f)
except Exception:
    cfg = {}
cfg.update({"blog_host": blog, "admin_host": admin, "app_port": int(app_port), "https": True})
if tg_token:
    cfg["telegram_bot_token"] = tg_token
if tg_chat:
    cfg["telegram_chat_id"] = tg_chat
setup_token = str(cfg.get("setup_token") or "").strip()
# Use an easy-to-enter but still unpredictable eight-digit bootstrap code.
# Regenerate legacy tokens (or malformed values) during installer upgrades.
if not re.fullmatch(r"[0-9]{8}", setup_token):
    setup_token = f"{secrets.randbelow(100_000_000):08d}"
cfg["setup_token"] = setup_token
# Never create/truncate config.json with the process umask (often 0644): it contains
# the bootstrap token and other credentials. Write a private same-directory temp file
# and atomically replace the destination so readers never observe partial JSON.
tmp_fd, tmp_path = tempfile.mkstemp(prefix=".config.", dir=os.path.dirname(path) or ".")
try:
    os.fchown(tmp_fd, pwd.getpwnam("myblog").pw_uid, grp.getgrnam("myblog").gr_gid)
    os.fchmod(tmp_fd, 0o600)
    with os.fdopen(tmp_fd, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
    os.replace(tmp_path, path)
finally:
    try:
        os.unlink(tmp_path)
    except FileNotFoundError:
        pass
print(setup_token)
PY
  )
  [ -n "$SETUP_TOKEN" ] || die "无法生成首次初始化授权码"
  chmod 600 "$INSTALL_DIR/config.json"
  chown myblog:myblog "$INSTALL_DIR/config.json"

  # root 助手监听的是 data/site_config.json 与 site_apply_request.json。
  # 不用 shell 重定向创建：数据目录由 myblog 写入，若路径被换成悬空 symlink，
  # root 的 `>` 会跟随链接改写任意文件。用同目录私有临时文件 + replace，拒绝非普通现存路径。
  python3 - "$INSTALL_DIR/data" "$APP_PORT" <<'PY'
import grp, os, pwd, stat, sys, tempfile
root, app_port = sys.argv[1], int(sys.argv[2])
owner, group = pwd.getpwnam("myblog").pw_uid, grp.getgrnam("myblog").gr_gid
for name, content in (("site_config.json", '{\n  "app_port": %d\n}\n' % app_port),
                      ("site_apply_request.json", "{}\n")):
    path = os.path.join(root, name)
    try:
        existing = os.lstat(path)
    except FileNotFoundError:
        existing = None
    if existing is not None:
        if not stat.S_ISREG(existing.st_mode) or existing.st_nlink != 1:
            raise SystemExit("refusing unsafe existing data path: " + name)
        continue
    fd, tmp = tempfile.mkstemp(prefix="." + name + ".", dir=root)
    try:
        os.fchown(fd, owner, group)
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(content)
        os.replace(tmp, path)
    finally:
        try: os.unlink(tmp)
        except FileNotFoundError: pass
PY
fi

if [ "$DRY_RUN" != "1" ]; then
  # ACME 签发源（按序自动回退）：Let's Encrypt → BuyPass（免费、无需注册）→ ZeroSSL（可选 EAB）
  # 任何一家报错/限流，Caddy 自动尝试下一家，绝不中断部署
  build_tls_issuers() {
    printf '\ttls {\n'
    printf '\t\tissuer acme {\n\t\t\tdir https://acme-v02.api.letsencrypt.org/directory\n\t\t}\n'
    printf '\t\tissuer acme {\n\t\t\tdir https://api.buypass.com/acme/directory\n\t\t}\n'
    if [ -n "${ZEROSSL_EAB_KID:-}" ] && [ -n "${ZEROSSL_EAB_HMAC_KEY:-}" ]; then
      printf '\t\tissuer acme {\n\t\t\tdir https://acme.zerossl.com/v2/DV90\n\t\t\teab %s %s\n\t\t}\n' "$ZEROSSL_EAB_KID" "$ZEROSSL_EAB_HMAC_KEY"
    fi
    printf '\t}\n'
  }
  TLS_ISSUERS="$(build_tls_issuers)"
  mkdir -p /etc/caddy
  cat > /etc/caddy/Caddyfile <<EOF
# 我的博客 —— 由 install.sh 生成
{
$( [ -n "$LE_EMAIL" ] && printf '\temail %s\n' "$LE_EMAIL" || printf '' )
}

$BLOG_HOST {
$TLS_ISSUERS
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
$TLS_ISSUERS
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
ExecStart=${CADDY_BIN:-/usr/local/bin/caddy} run --config /etc/caddy/Caddyfile --adapter caddyfile
ExecReload=${CADDY_BIN:-/usr/local/bin/caddy} reload --config /etc/caddy/Caddyfile --adapter caddyfile
Restart=always
RestartSec=3
LimitNOFILE=1048576

[Install]
WantedBy=multi-user.target
EOF
  fi
fi
step config done "域名与 HTTPS 配置已写入"

# ============================================================
#  步骤 6：myblog.service + 防火墙
# ============================================================
step services running "正在注册 systemd 服务并放行防火墙…"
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
Environment=MYBLOG_APP_PORT=$APP_PORT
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
# 注册 l-ui 管理命令（不论大小写都能识别）
if [ "$DRY_RUN" != "1" ]; then
  if MYBLOG_HOME="$INSTALL_DIR" bash "$INSTALL_DIR/scripts/l-ui.sh" --install 2>/dev/null; then
    ok "已注册管理命令：终端输入 l-ui（大小写均可）打开运维菜单"
  else
    warn "l-ui 命令注册失败（不影响博客）。可稍后手动执行: bash $INSTALL_DIR/scripts/l-ui.sh --install"
  fi
fi
run "systemctl daemon-reload"
run "systemctl enable myblog"

# 站点配置应用助手：后台改域名 / 端口 / SSL 模式后，由 root 校验 Caddyfile 并热重载
if [ "$DRY_RUN" != "1" ]; then
  mkdir -p "$INSTALL_DIR/data"
  chown -R myblog:myblog "$INSTALL_DIR/data" 2>/dev/null || true
  if [ -f "$INSTALL_DIR/scripts/site_apply.sh" ]; then
    install -m 0755 "$INSTALL_DIR/scripts/site_apply.sh" /usr/local/bin/myblog-site-apply
    cat > /etc/systemd/system/myblog-site.service <<EOF
[Unit]
Description=MyBlog apply site config (Caddyfile)
After=network-online.target caddy.service
Wants=network-online.target

[Service]
Type=oneshot
Environment=MYBLOG_DIR=$INSTALL_DIR
ExecStart=/usr/local/bin/myblog-site-apply
Nice=10
EOF
    cat > /etc/systemd/system/myblog-site.path <<EOF
[Unit]
Description=Watch MyBlog site config for changes

[Path]
PathModified=$INSTALL_DIR/data/site_apply_request.json
Unit=myblog-site.service

[Install]
WantedBy=paths.target
EOF
    systemctl daemon-reload
    # 升级安装时 path 单元可能已经在跑；enable --now 不会重启它，旧 unit 仍监听旧文件。
    # 先 enable 再 restart，确保新的 PathModified 立即生效。
    systemctl enable myblog-site.path >/dev/null 2>&1 || true
    systemctl restart myblog-site.path >/dev/null 2>&1 && \
      ok "已启用「站点与访问」助手：后台改域名 / 端口 / SSL 后自动热重载 Caddy" || \
      warn "站点配置助手启用失败（后台仍可保存，但需手动执行 sudo myblog-site-apply）"
  fi

  # 旧版本可能装过在线更新助手；该功能已移除，重装时一并清理
  if [ -e /etc/systemd/system/myblog-update.path ] || [ -e /etc/systemd/system/myblog-update.service ] \
    || [ -e /usr/local/bin/myblog-update-apply ]; then
    systemctl stop myblog-update.path myblog-update.service 2>/dev/null || true
    systemctl disable myblog-update.path myblog-update.service 2>/dev/null || true
    rm -f /etc/systemd/system/myblog-update.path /etc/systemd/system/myblog-update.service
    rm -f /usr/local/bin/myblog-update-apply
    systemctl daemon-reload
    ok "已清理旧版本的在线更新助手"
  fi
fi
step services done

# ============================================================
#  步骤 7：启动 + 健康检查 + 证书签发
# ============================================================
step verify running "正在启动服务并等待 HTTPS 证书签发…"
run "systemctl restart myblog"
if [ "$DRY_RUN" != "1" ]; then
  sleep 2
  ok_flag=0
  for i in $(seq 1 15); do
    if curl -fsS --max-time 10 "http://127.0.0.1:$APP_PORT/healthz" >/dev/null 2>&1; then ok_flag=1; break; fi
    sleep 2
  done
  [ "$ok_flag" = "1" ] || die "后端启动失败，请查看: journalctl -u myblog -n 50 --no-pager"
  ok "后端健康检查通过（127.0.0.1:$APP_PORT）"
  # 管理后台走同一个后端，只靠 Host 分流；这里用管理域名做一次本机检查，
  # 避免部署完成后才发现后台 404 / 500。
  ADMIN_LOCAL_CODE=$(curl -s -o /dev/null -w '%{http_code}' --max-time 10 \
    -H "Host: $ADMIN_HOST" "http://127.0.0.1:$APP_PORT/" 2>/dev/null || echo 000)
  if [ "$ADMIN_LOCAL_CODE" = "200" ]; then
    ok "管理后台后端响应正常（Host: $ADMIN_HOST）"
  else
    warn "管理后台后端响应异常（HTTP $ADMIN_LOCAL_CODE）。可先试 https://$BLOG_HOST/admin/ 应急入口"
  fi

  # 放掉 80 端口给 Caddy：默认 80 端口的进度页迁移到 8088 继续实时播报；
  # 用户自定义 STATUS_PORT（含 0=关闭进度页）时保持原样不动
  write_status running
  STATUS_PORT_OLD="$STATUS_PORT"
  if [ "$STATUS_PORT_OLD" = "80" ]; then
    log "正在切换到 Caddy（部署进度页迁移到 8088 端口继续播报）……"
    stop_status_server
    STATUS_PORT=8088
    export STATUS_PORT
    # 8088 仅供切换期间看进度用：运行时临时放行（不永久写入），最终退出前关闭
    if command -v firewall-cmd >/dev/null 2>&1 && systemctl is-active --quiet firewalld 2>/dev/null; then
      run "firewall-cmd --add-port=8088/tcp" || true
    elif command -v ufw >/dev/null 2>&1 && ufw status 2>/dev/null | grep -q '^Status: active'; then
      run "ufw allow 8088/tcp" || true
    fi
    start_status_server || true
  else
    log "正在切换到 Caddy……"
  fi
  # 换 Caddy 前先让 Caddy 自己解析一遍配置：失败就把原文报错打进日志，而不是直接起不来
  if command -v caddy >/dev/null 2>&1; then
    if ! caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile >"$RUN_DIR/caddy-validate.log" 2>&1; then
      warn "Caddy 拒绝了本次生成的配置，caddy validate 原文如下："
      sed -e 's/^/    caddy: /' "$RUN_DIR/caddy-validate.log" | head -20 >&2 || true
      log "caddy validate 输出："; cat "$RUN_DIR/caddy-validate.log" >>"$LOG_FILE" 2>/dev/null || true
    fi
  fi
  systemctl enable caddy >/dev/null 2>&1 || true
  if ! systemctl reload caddy 2>/dev/null; then
    if ! systemctl restart caddy; then
      warn "caddy 未能启动——journal 原文如下："
      journalctl -u caddy -n 40 --no-pager 2>/dev/null | sed -e 's/^/    journal: /' | head -40 >&2 || true
      journalctl -u caddy -n 40 --no-pager >>"$LOG_FILE" 2>/dev/null || true
      stop_status_server
      # 失败时绝不把进度页重新占回 :80——那是害死 Caddy 的元凶。迁移到 8088：
      # :80 留给 Caddy；你手动 systemctl restart caddy 或重跑安装都能直接活过来
      STATUS_PORT=8088
      export STATUS_PORT
      start_status_server >/dev/null 2>&1 || true
      CADDY_ERR=$(journal_caddy_err)
      [ -n "$CADDY_ERR" ] && step "$CURRENT_STEP" failed "$CADDY_ERR"
      die "Caddy 启动失败${CADDY_ERR:+：$CADDY_ERR}"
    fi
  fi
  ok "Caddy 已启动"

  log "等待 Caddy 自动签发 HTTPS 证书（主用 Let's Encrypt，受限时自动回退 BuyPass，通常 10–90 秒）……"
  CERT_OK=0 CERT_STATE="pending" CERT_DETAIL="" RL_SEEN=0
  export CERT_STATE CERT_DETAIL
  for i in $(seq 1 60); do
    code=$(curl -s -o /dev/null -w '%{http_code}' --max-time 15 "https://$BLOG_HOST/healthz" 2>/dev/null || echo 000)
    if [ "$code" = "200" ]; then CERT_OK=1; break; fi
    # 每 10 秒扫描一次 Caddy 日志，识别限流/拒绝信号（只记录，不中断）
    if [ $((i % 2)) -eq 0 ]; then
      clog=$(journalctl -u caddy --no-pager -n 100 2>/dev/null || true)
      if printf '%s' "$clog" | grep -qiE 'ratelimited|rate limit|429|too many certificates|duplicate certificate|too many failed authorizations|acme: error|challenge failed'; then
        if [ "$RL_SEEN" = "0" ]; then
          RL_SEEN=1
          log "检测到证书机构限流/拒绝信号：Caddy 将按 Let's Encrypt → BuyPass${ZEROSSL_EAB_KID:+ → ZeroSSL} 顺序自动回退签发，部署不会中断……"
        fi
      fi
    fi
    sleep 5
  done
  if [ "$CERT_OK" = "1" ]; then
    if [ "$RL_SEEN" = "1" ]; then
      CERT_STATE="ok"; CERT_DETAIL="主 CA 受限/不可达，已自动改由备用 CA（BuyPass）签发成功"
      warn "HTTPS 证书已由备用 CA 签发（Let's Encrypt 受限时自动回退，无需手动处理）"
    else
      CERT_STATE="ok"; CERT_DETAIL=""
    fi
    ok "HTTPS 证书签发成功"
    step verify done "证书已签发，博客可访问"
  else
    CERT_STATE="failed"
    JERR=$(journal_caddy_err)
    CERT_DETAIL="约 5 分钟仍未签发；已按 Let's Encrypt → BuyPass${ZEROSSL_EAB_KID:+ → ZeroSSL} 自动回退仍失败${JERR:+。Caddy 最后报错：$JERR}"
    warn "HTTPS 证书暂未就绪——服务照常运行，Caddy 会持续在后台自动重试（不需要重装）"
    warn "常见原因：1) Let's Encrypt 限流（同名 5 张/周、同注册域名 50 张/周；nip.io 是多人共用的解析服务，重装多次很容易撞上） 2) 80/443 未对公网开放（云安全组/防火墙） 3) DNS 未指向本机 4) 当前网络连不上 CA 服务器"
    warn "排查：journalctl -u caddy -n 80 --no-pager"
    warn "解决：限流等 1 小时后会自动好；或改用自有域名重装；或设置 ZEROSSL_EAB_KID / ZEROSSL_EAB_HMAC_KEY 重跑脚本，追加 ZeroSSL 第三签发源"
    step verify done "服务已启动；HTTPS 证书签发中（Caddy 持续自动重试）"
  fi
  export CERT_STATE CERT_DETAIL

  # 管理域名单独检查一次：证书 / DNS / 防火墙有任何一处没准备好，这里能直接提示。
  ADMIN_CODE=$(curl -s -o /dev/null -w '%{http_code}' --max-time 15 "https://$ADMIN_HOST/" 2>/dev/null || echo 000)
  case "$ADMIN_CODE" in
    200|301|302|307|308) ok "管理后台 HTTPS 检查通过（HTTP $ADMIN_CODE）" ;;
    *) warn "管理后台域名暂时打不开（https://$ADMIN_HOST/ 返回 $ADMIN_CODE）；可先用 https://$BLOG_HOST/admin/ 应急入口，或检查 DNS / 证书：journalctl -u caddy -n 80 --no-pager" ;;
  esac
  INSTALL_STATE="done"
  export INSTALL_STATE
  write_status done
else
  step verify done "演练完成"
fi

# ---------- 完成 ----------
cat >&3 <<EOF

${C_GREEN}${C_BOLD}  部署完成${C_RESET}

  博客前台（HTTPS）   https://$BLOG_HOST
  管理后台（HTTPS）   https://$ADMIN_HOST
  后台应急入口        https://$BLOG_HOST/admin/   （管理域名打不开时用）

  首次打开管理后台时，会要求你设置管理员用户名与密码（仅此一次）。
$( [ -n "${SETUP_TOKEN:-}" ] && printf '  首次初始化授权码：%s\n  请仅在首次设置页面输入，不要公开分享。\n\n' "$SETUP_TOKEN" )
$( [ "${CERT_STATE:-}" = "failed" ] && printf '\n  ⚠️  HTTPS 证书尚未签发（网站暂时打不开）：Caddy 会持续在后台自动重试，\n      限流通常 1 小时内自动好转；排查 journalctl -u caddy -n 80 --no-pager\n      或稍后运行 l-ui deploy 查看证书状态，无需重装。\n' )
  管理台：终端输入 l-ui 打开（大小写均可），包含 启动/停止/重启/日志/
          重置密码/卸载/重装 等全部运维操作。

  常用命令：
    l-ui                           # 打开管理菜单
    systemctl status myblog        # 查看后端状态
    journalctl -u myblog -f        # 实时日志
    systemctl reload caddy         # 重载 HTTPS 配置
    $INSTALL_DIR/data/             # 数据目录（SQLite、缓存）

  国内访问说明：图片/视频由本机 VPS 中转，不会暴露 t.me 链接；
  如需绑定 Telegram Bot 存储，请在管理后台「设置」中填入 Bot Token 与存储会话。

  卸载：sudo bash scripts/uninstall.sh
  全新重装：先卸载（--purge 清空数据），再重新运行本脚本

EOF
log "部署完成: https://$BLOG_HOST （后台 https://$ADMIN_HOST）"

# 进度页（如已迁移到 8088）保留 45 秒，让盯着它的人看到最终状态，然后撤掉
if [ "${STATUS_ENABLED:-0}" = "1" ] && [ -f "$STATUS_PIDFILE" ]; then
  log "进度页（http://${DISPLAY_IP}:${STATUS_PORT}/）保留 45 秒后自动关闭……"
  sleep 45
  stop_status_server
  if [ "$STATUS_PORT" = "8088" ]; then
    if command -v firewall-cmd >/dev/null 2>&1 && systemctl is-active --quiet firewalld 2>/dev/null; then
      run "firewall-cmd --remove-port=8088/tcp" || true
    elif command -v ufw >/dev/null 2>&1 && ufw status 2>/dev/null | grep -q '^Status: active'; then
      run "ufw delete allow 8088/tcp" || true
    fi
  fi
fi
