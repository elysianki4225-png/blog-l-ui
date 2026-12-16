#!/usr/bin/env bash
# ============================================================================
#  l-ui —— 我的博客 · VPS 管理台
#  安装后在 SSH 终端输入 `l-ui`（不论大小写，如 L-UI / L-ui / l-UI …）即可打开。
#  功能：查看状态 · 启动 / 停止 / 重启 · 最近日志 · 重置管理员密码
#        · 彻底重装（清空数据后重新安装）· 卸载
#  也可以直接带参数非交互执行：
#    l-ui status | start | stop | restart | logs | urls
#    l-ui factory-reset | uninstall --keep|--purge
#    l-ui password | help
#  环境变量：
#    MYBLOG_HOME            安装目录（默认 /opt/myblog）
#    MYBLOG_PORT            后端端口（默认 8080）
#    L_UI_ASSUME_YES=1      跳过所有确认
#    L_UI_BIN_DIR           --install 时的目标目录（默认 /usr/local/bin，测试用）
# ============================================================================
set -uo pipefail

VERSION="1.2.0"
MYBLOG_HOME="${MYBLOG_HOME:-/opt/myblog}"
export MYBLOG_HOME   # 让子脚本（uninstall.sh / reset_admin_password.py）看到同一个目录

# install.sh 可能用 MYBLOG_PORT 装了非 8080 的端口，并把实际值写进 config.json。
# 这里优先读 config.json，避免状态页 / 重启后的健康检查连错端口，误报“未响应”。
cfg_app_port() {
  python3 - "$MYBLOG_HOME/config.json" <<'PY' 2>/dev/null || printf '8080\n'
import json, sys
try:
    with open(sys.argv[1], encoding="utf-8") as fh:
        port = int(json.load(fh).get("app_port") or 8080)
    print(port if 1 <= port <= 65535 else 8080)
except Exception:
    print(8080)
PY
}
APP_PORT="${MYBLOG_PORT:-$(cfg_app_port)}"
L_UI_BIN_DIR="${L_UI_BIN_DIR:-/usr/local/bin}"
RAW_INSTALL_URL="${MYBLOG_RAW_URL:-https://raw.githubusercontent.com/elysianki4225-png/blog-l-ui/main/install.sh}"

# ---------- 输出 ----------
if [ -t 1 ] && [ "${TERM:-}" != "dumb" ]; then
  C_RESET=$'\033[0m'; C_RED=$'\033[31m'; C_GREEN=$'\033[32m'; C_YELLOW=$'\033[33m'; C_BLUE=$'\033[34m'; C_BOLD=$'\033[1m'; C_DIM=$'\033[2m'
else
  C_RESET=""; C_RED=""; C_GREEN=""; C_YELLOW=""; C_BLUE=""; C_BOLD=""; C_DIM=""
fi
log()  { printf '%s[*]%s %s\n' "$C_BLUE" "$C_RESET" "$*"; }
ok()   { printf '%s[+]%s %s\n' "$C_GREEN" "$C_RESET" "$*"; }
warn() { printf '%s[!]%s %s\n' "$C_YELLOW" "$C_RESET" "$*" >&2; }
die()  { printf '%s[x]%s %s\n' "$C_RED" "$C_RESET" "$*" >&2; exit 1; }

# root 优先直接执行；否则尝试 sudo
SUDO=""
if [ "${EUID:-$(id -u)}" -ne 0 ]; then
  if command -v sudo >/dev/null 2>&1; then SUDO=sudo; else warn "需要 root 权限（部分操作不可用）"; fi
fi

have_systemd() { command -v systemctl >/dev/null 2>&1 && [ -d /run/systemd/system ]; }

# ---------- 输入 ----------
ui_read() { # ui_read <var> <prompt> —— EOF 时返回 1
  local __v="$1" __p="$2" __a=""
  if [ -r /dev/tty ] && ( : </dev/tty ) 2>/dev/null; then
    printf '%s' "$__p" > /dev/tty
    IFS= read -r __a < /dev/tty
  else
    printf '%s' "$__p"
    IFS= read -r __a
  fi
  local rc=$?
  printf -v "$__v" '%s' "$__a"
  return $rc
}
pause() { ui_read _dummy '按回车返回菜单……' || true; }  # EOF 直接继续（菜单循环会再读一次并退出）
confirm() { # confirm "问题" [Y|N] —— L_UI_ASSUME_YES=1 直接同意
  local q="$1" def="${2:-Y}" ans
  [ "${L_UI_ASSUME_YES:-0}" = "1" ] && return 0
  ui_read ans "$q" || ans="$def"
  case "${ans:-$def}" in [Yy]*|"") return 0;; *) return 1;; esac
}

# ---------- 配置 / 状态 ----------
cfg_hosts() { # 输出 "blog_host admin_host"
  python3 - "$MYBLOG_HOME/config.json" <<'PY' 2>/dev/null || true
import json, sys
try:
    cfg = json.load(open(sys.argv[1], encoding="utf-8"))
    print((cfg.get("blog_host") or "").strip(), (cfg.get("admin_host") or "").strip())
except Exception:
    print("", "")
PY
}

svc_state() { # 输出 active/inactive/failed/unknown
  if ! have_systemd; then echo "unknown"; return; fi
  local out
  out="$(systemctl is-active "$1" 2>/dev/null || true)"
  [ -n "$out" ] && echo "$out" || echo "unknown"
}

state_chip() { # 彩色状态点
  case "$1" in
    active)   printf '%s● 运行中%s' "$C_GREEN" "$C_RESET";;
    inactive) printf '%s○ 已停止%s' "$C_YELLOW" "$C_RESET";;
    failed)   printf '%s✗ 失败%s' "$C_RED" "$C_RESET";;
    *)        printf '%s? 未知%s' "$C_DIM" "$C_RESET";;
  esac
}

summary_line() {
  local blog_host admin_host; read -r blog_host admin_host <<< "$(cfg_hosts)"
  printf '  myblog %s   caddy %s\n' "$(state_chip "$(svc_state myblog)")" "$(state_chip "$(svc_state caddy)")"
  [ -n "$blog_host" ]  && printf '  博客前台  %shttps://%s/%s\n' "$C_BOLD" "$blog_host" "$C_RESET"
  [ -n "$admin_host" ] && printf '  管理后台  %shttps://%s/%s\n' "$C_BOLD" "$admin_host" "$C_RESET"
}

print_banner() {
  cat <<EOF
${C_BOLD}
  ╭────────────────────────────────────╮
  │   我的博客 · l-ui 管理台  v${VERSION}    │
  │   不论大小写输入 l-ui 都能打开      │
  ╰────────────────────────────────────╯
${C_RESET}
EOF
  summary_line
  echo
}

# ---------- 子命令实现 ----------
cmd_status() {
  print_banner
  echo "  ${C_BOLD}详细状态${C_RESET}"
  local blog_host admin_host; read -r blog_host admin_host <<< "$(cfg_hosts)"
  if have_systemd; then
    for svc in myblog caddy; do
      printf '  %-8s %s' "$svc" "$(state_chip "$(svc_state "$svc")")"
      systemctl is-enabled "$svc" >/dev/null 2>&1 && printf '  %s' "${C_DIM}开机自启${C_RESET}"
      echo
    done
  else
    warn "本机没有 systemd（或当前容器不适用），跳过服务状态"
  fi
  echo
  printf '  后端    '
  if curl -fsS --max-time 4 "http://127.0.0.1:${APP_PORT}/healthz" >/dev/null 2>&1; then
    ok "健康检查通过（127.0.0.1:${APP_PORT}）"
  else
    printf '%s未响应（127.0.0.1:%s）%s\n' "$C_RED" "$APP_PORT" "$C_RESET"
  fi
  echo
  local code
  if [ -n "$blog_host" ]; then code=$(curl -s -o /dev/null -w '%{http_code}' --max-time 10 "https://$blog_host/healthz" 2>/dev/null; true); printf '  博客前台  https://%s/  →  HTTP %s\n' "$blog_host" "${code:-000}"; fi
  if [ -n "$admin_host" ]; then code=$(curl -s -o /dev/null -w '%{http_code}' --max-time 10 "https://$admin_host/" 2>/dev/null; true); printf '  管理后台  https://%s/  →  HTTP %s\n' "$admin_host" "${code:-000}"; fi
  echo
  echo "  ${C_DIM}日志：journalctl -u myblog -f   ·   配置：${MYBLOG_HOME}/config.json${C_RESET}"
}

need_systemd() { have_systemd || die "本机没有 systemd，无法执行服务操作"; }

cmd_start() {
  need_systemd
  log "启动服务……"
  $SUDO systemctl start myblog  || die "myblog 启动失败：journalctl -u myblog -n 50 --no-pager"
  $SUDO systemctl start caddy 2>/dev/null || warn "caddy 启动失败（不影响后端，但 HTTPS 不可用）"
  sleep 1; ok "myblog $(state_chip "$(svc_state myblog)")  caddy $(state_chip "$(svc_state caddy)")"
}

cmd_stop() {
  need_systemd
  confirm "停止后博客将无法访问，继续？[y/N] " "N" || { echo "已取消"; return 0; }
  log "停止服务……"
  $SUDO systemctl stop myblog 2>/dev/null || true
  $SUDO systemctl stop caddy 2>/dev/null || true
  ok "已停止 myblog 与 caddy"
}

cmd_restart() {
  need_systemd
  log "重启 myblog（以及 caddy，如在运行）……"
  $SUDO systemctl restart myblog || die "myblog 重启失败：journalctl -u myblog -n 50 --no-pager"
  # caddy 若未运行（例如上次部署失败保留了进度页），先拉起
  if ! $SUDO systemctl reload caddy 2>/dev/null; then
    $SUDO systemctl restart caddy 2>/dev/null || warn "caddy 拉起失败：journalctl -u caddy -n 50 --no-pager"
  fi
  sleep 1
  curl -fsS --max-time 4 "http://127.0.0.1:${APP_PORT}/healthz" >/dev/null 2>&1 \
    && ok "重启完成，后端健康检查通过" || warn "后端看起来还没起来：journalctl -u myblog -n 50 --no-pager"
}

cmd_logs() {
  if have_systemd; then
    echo "  ${C_BOLD}— myblog 最近 60 行（实时跟踪：journalctl -u myblog -f）—${C_RESET}"
    $SUDO journalctl -u myblog -n 60 --no-pager 2>/dev/null || journalctl -u myblog -n 60 --no-pager 2>/dev/null || warn "无法读取 journalctl 日志"
    echo
    echo "  ${C_BOLD}— caddy 最近 15 行 —${C_RESET}"
    $SUDO journalctl -u caddy -n 15 --no-pager 2>/dev/null || true
  else
    tail -n 80 /var/log/myblog-install.log 2>/dev/null || warn "没有可查看的日志"
  fi
}

cmd_urls() {
  print_banner
  echo "  ${C_DIM}（以上就是你的访问地址，分享前台链接给访客即可）${C_RESET}"
}

cmd_blog() {
  local blog_host admin_host; read -r blog_host admin_host <<< "$(cfg_hosts)"
  if [ -z "$blog_host" ]; then die "config.json 里没有 blog_host（还没部署？）"; fi
  printf '  博客地址：%shttps://%s/%s\n' "$C_BOLD" "$blog_host" "$C_RESET"
  local code; code=$(curl -s -o /dev/null -w '%{http_code}' --max-time 8 "https://$blog_host/healthz" 2>/dev/null; true)
  case "${code:-000}" in
    200) ok "HTTP 200，博客正在运行";;
    000) warn "暂时无法连接（证书未签发 / DNS 未生效 / 防火墙未放行 80·443）";;
    *)   warn "HTTP ${code}（证书可能还在签发，Caddy 会自动重试）";;
  esac
}

cmd_admin() {
  local blog_host admin_host; read -r blog_host admin_host <<< "$(cfg_hosts)"
  if [ -z "$admin_host" ]; then die "config.json 里没有 admin_host（还没部署？）"; fi
  printf '  管理后台：%shttps://%s/%s\n' "$C_BOLD" "$admin_host" "$C_RESET"
  [ -n "$blog_host" ] && printf '  应急入口：https://%s/admin/（管理域名异常时可用）\n' "$blog_host"
  local code; code=$(curl -s -o /dev/null -w '%{http_code}' --max-time 8 "https://$admin_host/" 2>/dev/null; true)
  case "${code:-000}" in
    200|301|302|307) ok "HTTP ${code}，后台可以访问（首次进入会要求设置管理员账号）";;
    000) warn "暂时无法连接（证书未签发 / DNS 未生效 / 防火墙未放行 80·443）";;
    *)   warn "HTTP ${code}（证书可能还在签发，Caddy 会自动重试）";;
  esac
  if [ -n "$blog_host" ]; then
    code=$(curl -s -o /dev/null -w '%{http_code}' --max-time 8 "https://$blog_host/admin/" 2>/dev/null || true)
    case "${code:-000}" in
      200) ok "博客域名 /admin/ 应急入口正常";;
      *)   warn "博客域名 /admin/ 也返回 ${code:-000}；先看 l-ui logs 和 caddy 证书状态";;
    esac
  fi
}

cmd_deploy() {
  local status_file="/run/myblog-install-status.json"
  local log_file="/var/log/myblog-install.log"
  local blog_host admin_host
  local -a status_reader=(python3)
  if [ -f "$status_file" ] && [ ! -r "$status_file" ]; then
    if [ -n "$SUDO" ]; then
      status_reader=("$SUDO" python3)
    else
      warn "部署状态文件仅 root 可读；如需查看，请用 sudo l-ui deploy"
      return 0
    fi
  fi
  read -r blog_host admin_host <<< "$(cfg_hosts)"
  echo
  if [ -f "$status_file" ]; then
    "${status_reader[@]}" - "$status_file" "$blog_host" "$admin_host" <<'PY'
import json, sys, time

path, blog_host, admin_host = sys.argv[1:4]
ICON = {"done": "✓", "running": "●", "pending": "·", "failed": "✗"}
NAME = {"sysdeps": "安装系统依赖", "caddy": "安装 Caddy（HTTPS）", "app": "获取应用代码",
        "venv": "Python 环境与依赖", "config": "站点配置 / 域名 / 证书",
        "services": "systemd 服务与防火墙", "verify": "启动服务并验证"}

try:
    with open(path, encoding="utf-8") as f:
        d = json.load(f)
except Exception as e:
    print(f"[!] 状态文件损坏：{e}")
    sys.exit(0)

started = d.get("started_at") or 0
end = d.get("finished_at") or time.time()
el = int(max(0, end - started))
state = d.get("state", "running")
label = {"running": "部署中", "done": "部署完成", "failed": "部署失败", "pending": "等待中"}.get(state, state)
print(f"  部署状态：{label}（已用时 {el // 60} 分 {el % 60} 秒）")
for step in d.get("steps") or []:
    mark = ICON.get(step.get("status"), "?")
    detail = f"  — {step['detail']}" if step.get("detail") else ""
    print(f"    {mark} {NAME.get(step.get('key'), step.get('key'))}{detail}")
cert = d.get("cert") or {}
cst, cdl = cert.get("state"), cert.get("detail") or ""
if cst == "ok":
    print(f"  HTTPS 证书：已签发{f'（{cdl}）' if cdl else ''}")
elif cst == "pending":
    print("  HTTPS 证书：签发中（Caddy 后台自动重试）")
elif cst == "failed":
    print(f"  HTTPS 证书：⚠️ 未签发 — {cdl}")
    print("  排查：journalctl -u caddy -n 80 --no-pager ；Caddy 会持续自动重试，恢复后无需重装")
print()
if state == "running":
    ip, port = d.get("display_ip"), str(d.get("status_port") or "")
    if ip and port and port != "0":
        print(f"  进度页服务：http://{ip}:{port}/（还需首次安装终端显示的访问令牌；l-ui 不保存令牌）")
    print(f"  日志：tail -f {d.get('log_file') or '/var/log/myblog-install.log'}")
elif state == "done":
    if blog_host:
        print(f"  博客前台：https://{blog_host}/")
    if admin_host:
        print(f"  管理后台：https://{admin_host}/")
    print("  （健康检查也可以：l-ui status）")
elif state == "failed":
    print(f"  失败步骤：{NAME.get(d.get('failed_step') or '', d.get('failed_step') or '未知')}")
    print(f"  日志：{d.get('log_file') or '/var/log/myblog-install.log'}")
    print("  修复后重跑安装脚本即可（幂等，不会重复部署）。")
tail = (d.get("log_tail") or "").rstrip()
if tail:
    print()
    print("  ---- 日志尾部 ----")
    print("  " + tail.replace("\n", "\n  "))
PY
  else
    echo "  未找到部署状态文件 /run/myblog-install-status.json"
    echo "  （可能已重启过导致 /run 清空，或仍由旧版脚本安装）"
    if have_systemd && [ "$(svc_state myblog)" = "active" ]; then
      ok "myblog 服务正在运行"
    else
      warn "myblog 未在运行（或本机无 systemd）——部署可能未完成"
    fi
    [ -n "$blog_host" ]  && echo "  博客前台：https://$blog_host/"
    [ -n "$admin_host" ] && echo "  管理后台：https://$admin_host/"
    if [ -f "$log_file" ]; then
      echo
      echo "  ---- 日志尾部（$log_file）----"
      tail -n 15 "$log_file" | sed 's/^/  /'
    fi
  fi
}

cmd_factory_reset() { # 生成一次性随机密码的应急管理员 root（不再使用公开默认口令）
  warn "将创建 / 重置应急管理员 root，并生成一次性随机强密码"
  warn "密码只显示一次；登录后请立即在面板「设置 → 修改我的密码」改成你自己的密码"
  echo
  if [ "${L_UI_ASSUME_YES:-0}" = "1" ]; then
    log "L_UI_ASSUME_YES=1，跳过确认直接执行"
  else
    ui_read ans '  请输入 RESET 确认（其他任意键取消）: ' || ans=""
    [ "$ans" = "RESET" ] || { echo "已取消"; return 0; }
  fi
  if ! run_script "$MYBLOG_HOME/scripts/reset_admin_password.py" --factory-reset; then
    die "重置应急管理员失败，请查看上面的错误信息"
  fi
  local blog_host admin_host; read -r blog_host admin_host <<< "$(cfg_hosts)"
  echo
  [ -n "$admin_host" ] && echo "  现在可以用 root 和上面显示的随机密码登录：https://$admin_host/"
  echo "  然后进入 设置 →「修改我的密码」改成你的强密码。"
}

run_script() { # run_script <path> [args...] —— 找不到文件时给提示；.py 用 python3 执行
  local script="$1"; shift
  [ -f "$script" ] || die "找不到 $script（该安装方式可能不包含 scripts/ 目录，可改用 curl 方式重装）"
  case "$script" in
    *.py)
      local py; py="$(command -v python3 || command -v python || true)"
      [ -n "$py" ] || die "找不到 python3"
      "$py" "$script" "$@";;
    *)
      bash "$script" "$@";;
  esac
}

cmd_password() {
  log "重置管理员密码（接下来按提示输入用户名与新密码）……"
  run_script "$MYBLOG_HOME/scripts/reset_admin_password.py"
}

reinstall_target() {
  if [ -f "$MYBLOG_HOME/install.sh" ]; then echo "$MYBLOG_HOME/install.sh"; return 0; fi
  local tmp; tmp="$(mktemp /tmp/myblog-install-latest.XXXXXX.sh)" || return 1
  if curl -fsSL --connect-timeout 10 --max-time 120 -o "$tmp" "$RAW_INSTALL_URL"; then
    chmod 700 "$tmp"; echo "$tmp"; return 0
  fi
  rm -f "$tmp"; return 1
}

cmd_purge_reinstall() { # 彻底重装：清空数据
  warn "警告：将删除 ${MYBLOG_HOME} 下的全部数据（文章 / 媒体缓存 / 配置 / 数据库），不可恢复！"
  warn "建议先备份：cp -a $MYBLOG_HOME/data ${MYBLOG_HOME}.data.bak"
  ui_read ans '请输入 PURGE 确认彻底重装（其他任意键取消）: ' || ans=""
  [ "$ans" = "PURGE" ] || { echo "已取消"; return 0; }
  if ! run_script "$MYBLOG_HOME/scripts/uninstall.sh" --purge --yes; then
    die "卸载失败，已停止重装（请查看上面的错误信息）；数据未被删除。"
  fi
  local target
  if ! target="$(reinstall_target)"; then die "已卸载，但获取 install.sh 失败。请手动重新安装。"; fi
  bash "$target"
}

cmd_uninstall() {
  echo "  1) 卸载（保留数据：${MYBLOG_HOME}/data 与 config.json）"
  echo "  2) 彻底卸载（删除全部数据，不可恢复）"
  echo "  0) 返回"
  ui_read ans '请选择卸载方式 [1/2/0]: ' || ans="0"
  case "$ans" in
    1) run_script "$MYBLOG_HOME/scripts/uninstall.sh" --yes;;
    2)
      warn "将删除全部数据（文章 / 数据库 / 媒体缓存 / 配置）！"
      ui_read ans2 '请输入 PURGE 确认（其他任意键取消）: ' || ans2=""
      [ "$ans2" = "PURGE" ] || { echo "已取消"; return 0; }
      run_script "$MYBLOG_HOME/scripts/uninstall.sh" --purge --yes;;
    *) echo "已取消";;
  esac
}

# ---------- 帮助 / 参数 ----------
usage() {
  cat <<EOF
${C_BOLD}l-ui${C_RESET} v${VERSION} —— 我的博客 · VPS 管理台

用法：
  l-ui                  打开交互式管理菜单
  l-ui status           查看服务 / 健康检查 / HTTPS 状态
  l-ui start|stop|restart   启动 / 停止 / 重启（myblog + caddy）
  l-ui logs             查看最近日志
  l-ui blog             查询博客地址（并探测 HTTPS 是否就绪）
  l-ui admin            查询管理后台地址（并探测 HTTPS 是否就绪）
  l-ui urls             显示两个访问地址
  l-ui deploy           查看部署进度（断线 / 没看到网址时用）
  l-ui password         重置管理员密码（交互输入用户名与新密码）
  l-ui factory-reset    创建应急账号 root，生成一次性随机强密码（仅应急）
  l-ui uninstall --keep|--purge   卸载（默认保留数据需显式指定）
  l-ui help             显示本帮助

管理面板里也能改密码：登录后 设置 →「修改我的密码」。
升级方式：先备份 data/，再从仓库拉取最新安装脚本重跑（curl -fsSL https://raw.githubusercontent.com/elysianki4225-png/blog-l-ui/main/install.sh | sudo MYBLOG_ALLOW_REINSTALL=1 bash）；直接重跑 /opt/myblog/install.sh 只会用本地现有代码重装依赖与服务，不会拉取新代码。本项目不提供在线热更新；本菜单的「彻底重装」会清空数据。
忘记面板密码且进不去时：l-ui password 或 l-ui factory-reset。

提示：SSH 里不论大小写输入 l-ui（L-UI / l-Ui / L-Ui …）都能识别。
数据目录：${MYBLOG_HOME}/data   ·   配置文件：${MYBLOG_HOME}/config.json
EOF
}

dispatch() {
  case "${1:-}" in
    status)    cmd_status;;
    start)     cmd_start;;
    stop)      cmd_stop;;
    restart)   cmd_restart;;
    logs)      cmd_logs;;
    urls)      cmd_urls;;
    blog|blog-url)   cmd_blog;;
    admin|admin-url) cmd_admin;;
    deploy|deploy-status|progress) cmd_deploy;;
    password|reset-password|change-password) cmd_password;;
    factory-reset|reset-root-default) cmd_factory_reset;;
    uninstall)
      case "${2:-}" in
        --purge) run_script "$MYBLOG_HOME/scripts/uninstall.sh" --purge --yes;;
        --keep)  run_script "$MYBLOG_HOME/scripts/uninstall.sh" --yes;;
        *)       echo "用法: l-ui uninstall --keep|--purge" >&2; exit 2;;
      esac;;
    help|-h|--help) usage;;
    --version|-V) echo "l-ui v${VERSION}";;
    *) echo "未知参数: $1" >&2; usage; exit 2;;
  esac
}

# ---------- --install：注册 l-ui 及其全部大小写组合 ----------
case_names() { printf 'l-ui\nL-ui\nl-Ui\nl-uI\nL-Ui\nL-uI\nl-UI\nL-UI\n'; }

cmd_install() {
  local target="$MYBLOG_HOME/scripts/l-ui.sh"
  [ -f "$target" ] || target="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/l-ui.sh"
  [ -f "$target" ] || die "找不到 l-ui.sh 本体，无法注册"
  chmod 755 "$target" 2>/dev/null || true
  local name dest
  while IFS= read -r name; do
    dest="$L_UI_BIN_DIR/$name"
    # 若目标已存在且不是我们的软链接，先备份
    if [ -e "$dest" ] && [ ! -L "$dest" ]; then
      mv "$dest" "$dest.bak.$(date +%Y%m%d%H%M%S)"
    fi
    ln -sfn "$target" "$dest"
  done < <(case_names)
  ok "已注册管理命令：${L_UI_BIN_DIR}/l-ui（大小写变体全部可用）"
}

cmd_uninstall_links() {
  local name
  while IFS= read -r name; do rm -f "$L_UI_BIN_DIR/$name"; done < <(case_names)
  ok "已移除 l-ui 管理命令（含全部大小写变体）"
}

# ---------- 主入口 ----------
case "${1:-}" in
  --install)          cmd_install; exit $?;;
  --uninstall-links)  cmd_uninstall_links; exit $?;;
esac

if [ "${1:-}" != "" ]; then
  dispatch "$@"
  exit $?
fi

# ---------- 交互式菜单 ----------
while true; do
  print_banner
  cat <<'EOF'
  1) 查看详细状态（服务 / HTTPS / 健康检查）
  2) 启动服务
  3) 停止服务
  4) 重启服务
  5) 查看最近日志
  6) 查询博客地址
  7) 查询管理后台地址
  8) 查看部署进度（断线 / 没看到网址时用）
  9) 修改管理员密码（终端交互）
 10) 创建应急账号 root（一次性随机强密码，仅应急）
 11) 彻底重装（清空数据后重新安装）
 12) 卸载
  0) 退出
EOF
  echo
  if ! ui_read choice '  请选择 [0-12]: '; then
    echo
    ok "输入结束，退出 l-ui"
    exit 0
  fi
  echo
  case "$choice" in
    1)  cmd_status;;
    2)  cmd_start;;
    3)  cmd_stop;;
    4)  cmd_restart;;
    5)  cmd_logs;;
    6)  cmd_blog;;
    7)  cmd_admin;;
    8)  cmd_deploy;;
    9)  cmd_password;;
    10) cmd_factory_reset;;
    11) cmd_purge_reinstall;;
    12) cmd_uninstall;;
    0|q|Q) ok "再见 —— 有问题就再敲 l-ui"; exit 0;;
    *)  warn "无效选择：$choice";;
  esac
  pause
done
