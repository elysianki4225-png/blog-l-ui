#!/usr/bin/env bash
# ============================================================
# 以 root 应用「站点与访问」配置
#   1) 用 venv 里的 Python 按 data/site_config.json 生成 Caddyfile
#   2) caddy validate 校验（不通过就什么都不改）
#   3) 备份旧 Caddyfile → 原子替换 → systemctl reload caddy
#   4) 成功后把域名写进 config.json（应用 3 秒内自动生效，无需重启）
#   失败自动回滚，并把结果写进 data/site_apply_status.json 供后台显示
# 由 systemd path(myblog-site.path) 监听 data/site_apply_request.json 自动触发，
# 也可以手动执行：sudo bash /opt/myblog/scripts/site_apply.sh
# ============================================================
set -uo pipefail

# install.sh 使用 MYBLOG_HOME；旧版 systemd 单元 / 手动执行可能只带 MYBLOG_DIR。
# 两个都认，避免自定义安装目录时助手去操作 /opt/myblog 或找不到 venv。
INSTALL_DIR="${MYBLOG_DIR:-${MYBLOG_HOME:-/opt/myblog}}"
PY="$INSTALL_DIR/venv/bin/python"
LOG="${MYBLOG_APPLY_LOG:-/var/log/myblog-site-apply.log}"
CADDY_BIN="$(command -v caddy || echo /usr/local/bin/caddy)"
NEW="$(mktemp)"
trap 'rm -f "$NEW"' EXIT

export PYTHONPATH="$INSTALL_DIR/server"
export MYBLOG_HOME="$INSTALL_DIR"

note() { echo "[$(date -Is 2>/dev/null || date)] $*" >> "$LOG" 2>/dev/null || true; }
status() { "$PY" -m app.site_config --status "$1" --detail "${2:-}" >/dev/null 2>&1 || true; }

# Cloudflare 源站证书（Origin CA）：私钥是 0600，而 caddy 可能以 caddy 用户运行，
# 读不到就会整站起不来。这里在 reload 前把 key 交给 caddy 服务的属主（root 运行则不用动）。
prepare_origin_cert() {
  local dir="$INSTALL_DIR/data/origin"
  [ -f "$dir/origin_cert.pem" ] || return 0
  chmod 0644 "$dir/origin_cert.pem" 2>/dev/null || true
  chmod 0755 "$dir" 2>/dev/null || true
  # data/ 默认 0700，caddy 用户无法穿过目录去读 origin/ 里的证书。
  # 这里只放开「可穿过」的 o+x，同时把数据库 / 配置 / 快照目录重新收紧，
  # 否则本机其它用户能直接读 blog.db 里的密码哈希和 TG Token。
  chmod o+x "$INSTALL_DIR/data" 2>/dev/null || true
  chmod 0600 "$INSTALL_DIR/data/blog.db" "$INSTALL_DIR/data/blog.db-wal" "$INSTALL_DIR/data/blog.db-shm" "$INSTALL_DIR/data/blog.db-journal" \
    "$INSTALL_DIR/data/site_config.json" "$INSTALL_DIR/data/site_apply_request.json" 2>/dev/null || true
  chmod 0700 "$INSTALL_DIR/data/backups" 2>/dev/null || true
  find "$INSTALL_DIR/data/backups" -maxdepth 1 -type f -name '*.db' -exec chmod 0600 {} + 2>/dev/null || true
  local caddy_user
  caddy_user="$(systemctl show -p User --value caddy 2>/dev/null | tr -d '[:space:]')"
  case "$caddy_user" in
    ""|root) chmod 0600 "$dir/origin_key.pem" 2>/dev/null || true ;;
    *)
      if id "$caddy_user" >/dev/null 2>&1; then
        chown "$caddy_user" "$dir/origin_key.pem" 2>/dev/null || true
        chmod 0600 "$dir/origin_key.pem" 2>/dev/null || true
        note "origin key handed to $caddy_user"
      fi
      ;;
  esac
}

prepare_origin_cert

note "apply start"
if [ ! -x "$PY" ]; then
  status fail "找不到 Python 环境：$PY"
  note "missing python"
  exit 1
fi
if ! "$PY" -m app.site_config --render "$NEW" >>"$LOG" 2>&1; then
  status fail "站点配置校验未通过，没有做任何改动"
  note "render failed"
  exit 1
fi
VALIDATE_LOG="$(mktemp)"
if ! "$CADDY_BIN" validate --config "$NEW" --adapter caddyfile >"$VALIDATE_LOG" 2>&1; then
  cat "$VALIDATE_LOG" >>"$LOG" 2>/dev/null || true
  # 把 caddy 的原始报错带回面板，别只显示一句“校验未通过”。
  detail="$(tail -n 2 "$VALIDATE_LOG" 2>/dev/null | tr '\n' ' ' | cut -c1-240)"
  rm -f "$VALIDATE_LOG"
  status fail "Caddy 校验未通过：${detail:-没有输出}"
  note "caddy validate failed"
  exit 1
fi
cat "$VALIDATE_LOG" >>"$LOG" 2>/dev/null || true
rm -f "$VALIDATE_LOG"

BACKUP="/etc/caddy/Caddyfile.bak.$(date +%s)"
cp -a /etc/caddy/Caddyfile "$BACKUP" 2>/dev/null || true

if ! install -m 0644 "$NEW" /etc/caddy/Caddyfile; then
  status fail "写入 /etc/caddy/Caddyfile 失败"
  note "install failed"
  exit 1
fi

if ! systemctl reload caddy >>"$LOG" 2>&1; then
  if [ -f "$BACKUP" ]; then
    cp -a "$BACKUP" /etc/caddy/Caddyfile
    systemctl reload caddy >>"$LOG" 2>&1 || true
  fi
  status fail "Caddy 热重载失败，已回滚到旧配置"
  note "reload failed, rolled back"
  exit 1
fi

# 重载成功后才切应用的域名（保持一致，失败时不会出现「域名已切、Caddy 没切」）
"$PY" -m app.site_config --write-config >>"$LOG" 2>&1 || note "write-config failed"
status ok "已应用并热重载 Caddy"
note "apply ok"
exit 0
