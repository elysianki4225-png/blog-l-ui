#!/usr/bin/env bash
# 我的博客 · 在线更新 root 助手
#
# ⚠ 实验性：目前未在真实服务器上完整测试，不建议生产使用。
# ⚠ 供应链投毒风险：本脚本以 root 从 GitHub main 下载代码，并执行 pip install 安装
#   未做哈希锁定的依赖；仓库 / 账号 / PyPI 包 / 下载链路被篡改时可能执行恶意代码。
#
# 由后台「系统更新」写 data/update_request.json，systemd path 单元触发本脚本。
# 代码替换只动程序文件；data/、venv/、config.json 不会被覆盖（但新版启动可能写库）。
# 流程：下载 GitHub tarball → 在临时目录编译/导入自检 → 备份旧代码 → 装依赖 →
#       替换代码 → 重启 myblog → 轮询 /healthz；失败自动用备份回滚。
set -uo pipefail

INSTALL_DIR="${MYBLOG_HOME:-/opt/myblog}"
DATA_DIR="$INSTALL_DIR/data"
REQUEST_FILE="$DATA_DIR/update_request.json"
STATUS_FILE="$DATA_DIR/update_status.json"
COMMIT_FILE="$DATA_DIR/app_commit.json"
# 后台「强制禁用在线更新」会写这个标记；助手只认文件，避免数据库不可用时绕过。
DISABLED_FLAG="$DATA_DIR/update_disabled"
LOG_FILE="${MYBLOG_UPDATE_LOG:-/var/log/myblog-update.log}"
HELPER_BIN="${MYBLOG_UPDATE_HELPER_BIN:-/usr/local/bin/myblog-update-apply}"
VENV_DIR="$INSTALL_DIR/venv"
VENV_PY="$VENV_DIR/bin/python"
PIP="$VENV_DIR/bin/pip"
REPO="${MYBLOG_REPO:-elysianki4225-png/blog-l-ui}"
PYTHON="${MYBLOG_PYTHON:-python3}"
STARTED_AT="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
STATE="running"
STEP="准备"
DETAIL=""
BACKUP=""
TARGET_COMMIT=""
TARGET_REF="main"
REQUEST_ID=""
ROLLED_BACK=0
REQUIRES_REINSTALL=0
TMP=""

command -v "$PYTHON" >/dev/null 2>&1 || PYTHON="python"
if ! command -v "$PYTHON" >/dev/null 2>&1; then
  echo "缺少 python3，无法执行更新" >&2
  exit 1
fi

mkdir -p "$DATA_DIR" 2>/dev/null || true

log() {
  printf '[%s] %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*" >> "$LOG_FILE" 2>/dev/null || true
}

# 强制禁用优先于任何排队请求；在写状态 / 抢锁之前退出，避免误触发一次 root 更新。
if [ "${MYBLOG_UPDATE_DISABLED:-0}" = "1" ] || [ -f "$DISABLED_FLAG" ]; then
  log "在线更新已被强制禁用（$DISABLED_FLAG），跳过本次请求"
  rm -f "$REQUEST_FILE" 2>/dev/null || true
  exit 0
fi

write_status() {
  "$PYTHON" - "$STATUS_FILE" "$STATE" "$STEP" "$DETAIL" "$TARGET_COMMIT" "$TARGET_REF" \
    "$BACKUP" "$ROLLED_BACK" "$REQUIRES_REINSTALL" "$STARTED_AT" "$REQUEST_ID" "$LOG_FILE" <<'PY' 2>/dev/null || true
import json
import os
import sys
import time
from pathlib import Path

(path, state, step, detail, commit, ref, backup, rolled, reinstall,
 started, req_id, log_path) = sys.argv[1:]

tail = ""
try:
    text = Path(log_path).read_text(encoding="utf-8", errors="replace")
    tail = text[-4000:]
except Exception:
    pass

now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
payload = {
    "state": state,
    "step": step,
    "detail": detail,
    "message": detail,
    "target_commit": commit,
    "target_short": commit[:7],
    "target_ref": ref,
    "request_id": req_id,
    "backup": backup,
    "rolled_back": rolled == "1",
    "requires_reinstall": reinstall == "1",
    "data_backup_recommended": True,
    "started_at": started,
    "finished_at": "" if state == "running" else now,
    "updated_at": now,
    "log_tail": tail,
}
target = Path(path)
tmp = target.with_suffix(".json.tmp")
try:
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.chmod(tmp, 0o644)
    os.replace(tmp, target)
except Exception:
    try:
        tmp.unlink()
    except Exception:
        pass
PY
  chown myblog:myblog "$STATUS_FILE" 2>/dev/null || true
}

cleanup() {
  [ -n "$TMP" ] && rm -rf "$TMP"
}

on_exit() {
  local code=$?
  cleanup
  if [ "$STATE" = "running" ]; then
    STATE="failed"
    STEP="${STEP:-未知}"
    DETAIL="更新脚本意外退出（exit $code）。代码可能正在恢复，请刷新本页；如果服务起不来，先备份 data/，再按页面提示重装。"
    write_status
  fi
}
trap on_exit EXIT

fail_update() {
  STEP="$1"
  DETAIL="$2"
  STATE="failed"
  log "FAIL [$STEP] $DETAIL"
  write_status
  log "=== update finished: failed"
  exit 1
}

rollback_code() {
  # 没有可用的备份时绝不能先删代码；先把备份完整解到临时目录，确认没坏再替换
  [ -n "$BACKUP" ] && [ -f "$BACKUP" ] || return 1
  [ -n "$TMP" ] || return 1
  local restore="$TMP/rollback"
  rm -rf "$restore"
  mkdir -p "$restore" || return 1
  if ! tar -xzf "$BACKUP" -C "$restore" >> "$LOG_FILE" 2>&1; then
    log "备份解包失败，保留当前代码不动"
    return 1
  fi
  log "回滚代码..."
  find "$INSTALL_DIR" -mindepth 1 -maxdepth 1 \
    ! -name data ! -name venv ! -name .git ! -name config.json ! -name .env \
    -exec rm -rf -- {} + || return 1
  ( cd "$restore" && tar -cf - . 2>> "$LOG_FILE" ) | tar -xf - -C "$INSTALL_DIR" >> "$LOG_FILE" 2>&1 || return 1
  return 0
}

restore_dependencies() {
  [ -x "$PIP" ] || return 0
  [ -n "$BACKUP" ] && [ -f "$BACKUP" ] || return 0
  mkdir -p "$TMP/oldreq"
  tar -xzf "$BACKUP" -C "$TMP/oldreq" ./server/requirements.txt >> "$LOG_FILE" 2>&1 || return 0
  local oldreq="$TMP/oldreq/server/requirements.txt"
  [ -f "$oldreq" ] || return 0
  "$PIP" install --disable-pip-version-check -q -r "$oldreq" >> "$LOG_FILE" 2>&1 || true
}

copy_new_code() {
  ( cd "$NEW" && tar --exclude='./data' --exclude='./venv' --exclude='./.git' \
    --exclude='./config.json' --exclude='./.env' -cf - . 2>> "$LOG_FILE" ) \
    | tar -xf - -C "$INSTALL_DIR" >> "$LOG_FILE" 2>&1
}

restore_old_and_restart() {
  local port="$1"
  STEP="回滚"
  log "尝试回滚到旧代码并重启"
  if ! rollback_code; then
    REQUIRES_REINSTALL=1
    return 1
  fi
  restore_dependencies
  systemctl restart myblog >> "$LOG_FILE" 2>&1 || true
  if health_check "$port"; then
    ROLLED_BACK=1
    return 0
  fi
  REQUIRES_REINSTALL=1
  return 1
}

health_check() {
  local port="$1" i
  for i in $(seq 1 30); do
    if curl -fsS --max-time 2 "http://127.0.0.1:$port/healthz" 2>/dev/null \
      | grep -qE '"ok"[[:space:]]*:[[:space:]]*true'; then
      return 0
    fi
    sleep 1
  done
  return 1
}

read_app_port() {
  local port="${MYBLOG_APP_PORT:-}"
  if ! [[ "$port" =~ ^[0-9]+$ ]] && [ -f "$INSTALL_DIR/config.json" ]; then
    port="$("$PYTHON" - "$INSTALL_DIR/config.json" <<'PY' 2>/dev/null || true
import json
import sys
try:
    value = json.load(open(sys.argv[1], encoding="utf-8")).get("app_port")
    value = int(value)
    if 1 <= value <= 65535:
        print(value)
except Exception:
    pass
PY
)"
  fi
  if ! [[ "$port" =~ ^[0-9]+$ ]] || [ "$port" -lt 1 ] || [ "$port" -gt 65535 ]; then
    port=8080
  fi
  printf '%s\n' "$port"
}

# systemd path 可能因快速连续写文件触发多次；同一时间只允许一个更新。
if command -v flock >/dev/null 2>&1; then
  exec 9>"$DATA_DIR/.update.lock" || exit 1
  if ! flock -n 9; then
    log "另一个更新正在进行，跳过本次触发"
    STATE="skipped"   # 不要把正在运行的状态覆盖成 failed
    exit 0
  fi
fi

log "=== update start (request=$REQUEST_FILE)"

# ---------- 读取请求 ----------
if [ -f "$REQUEST_FILE" ]; then
  mapfile -t REQ < <("$PYTHON" - "$REQUEST_FILE" <<'PY' 2>/dev/null || true
import json
import sys
try:
    data = json.load(open(sys.argv[1], encoding="utf-8"))
except Exception:
    data = {}
for key in ("id", "target_commit", "target_ref"):
    value = data.get(key, "")
    print(value if isinstance(value, str) else "")
PY
)
  REQUEST_ID="${REQ[0]:-}"
  TARGET_COMMIT="${REQ[1]:-}"
  TARGET_REF="${REQ[2]:-main}"
fi

if ! [[ "$TARGET_COMMIT" =~ ^[0-9a-fA-F]{7,40}$ ]]; then
  TARGET_COMMIT=""
fi
TARGET_COMMIT="$(printf '%s' "$TARGET_COMMIT" | tr 'A-F' 'a-f')"
if ! [[ "$TARGET_REF" =~ ^[A-Za-z0-9._/-]{1,80}$ ]]; then
  TARGET_REF="main"
fi
if [ -z "$TARGET_COMMIT" ]; then
  TARGET_REF="main"
fi

if [ -n "${MYBLOG_UPDATE_TARBALL:-}" ]; then
  TARBALL_URL="$MYBLOG_UPDATE_TARBALL"
elif [ -n "$TARGET_COMMIT" ]; then
  TARBALL_URL="https://codeload.github.com/$REPO/tar.gz/$TARGET_COMMIT"
else
  TARBALL_URL="https://codeload.github.com/$REPO/tar.gz/refs/heads/$TARGET_REF"
fi

STEP="检查环境"
write_status
log "target=${TARGET_COMMIT:-$TARGET_REF} url=$TARBALL_URL"

if [ ! -d "$INSTALL_DIR" ] || [ ! -x "$VENV_PY" ]; then
  fail_update "检查环境" "找不到 $INSTALL_DIR 或虚拟环境 $VENV_PY，没法安全更新。请在服务器确认安装目录，必要时重跑 install.sh。"
fi
if ! command -v curl >/dev/null 2>&1 || ! command -v tar >/dev/null 2>&1; then
  fail_update "检查环境" "服务器缺少 curl 或 tar，没法下载和解包。请先安装：apt install -y curl tar（或 dnf install -y curl tar）。"
fi

TMP="$(mktemp -d /tmp/myblog-update.XXXXXX)" || fail_update "准备临时目录" "无法创建临时目录，检查 /tmp 空间和权限。"
NEW="$TMP/new"

# ---------- 下载 + 解包 ----------
STEP="下载新版"
write_status
mkdir -p "$NEW"
log "下载 $TARBALL_URL"
if ! curl -fL --retry 2 --retry-delay 2 --connect-timeout 15 --max-time 420 \
  -o "$TMP/src.tar.gz" "$TARBALL_URL" >> "$LOG_FILE" 2>&1; then
  fail_update "下载新版" "从 GitHub 下载新版失败（网络超时 / 被阻断 / 仓库暂时不可用）。现有代码和 data/ 都没有改动；稍后再试，或在 SSH 里手动重跑 install.sh。"
fi
if ! tar -xzf "$TMP/src.tar.gz" --strip-components=1 -C "$NEW" >> "$LOG_FILE" 2>&1; then
  fail_update "下载新版" "新版压缩包解不开（可能下载不完整）。现有代码和 data/ 都没有改动，请稍后再试。"
fi
if find "$NEW" -type l -print -quit | grep -q .; then
  fail_update "检查新版" "新版代码里包含符号链接，出于安全考虑拒绝替换。现有代码没有改动。"
fi
for f in server/app/main.py server/requirements.txt scripts/update_apply.sh; do
  if [ ! -f "$NEW/$f" ]; then
    fail_update "检查新版" "新版代码缺少必要文件 $f，可能是仓库结构变化或下载不完整。现有代码没有改动。"
  fi
done
log "下载解包完成"

# ---------- 先验证新代码，再碰线上目录 ----------
STEP="检查新版代码"
write_status
if ! "$VENV_PY" -m compileall -q "$NEW/server/app" >> "$LOG_FILE" 2>&1; then
  fail_update "检查新版代码" "新版的 Python 代码编译失败。现有代码和 data/ 都没有改动；请把这条提示发给开发者，或重跑 install.sh 换回稳定版本。"
fi
if command -v node >/dev/null 2>&1 && [ -d "$NEW/server/static" ]; then
  while IFS= read -r -d '' js; do
    if ! node --check "$js" >> "$LOG_FILE" 2>&1; then
      fail_update "检查新版代码" "新版前端脚本语法检查失败：$js。现有代码和 data/ 都没有改动。"
    fi
  done < <(find "$NEW/server/static" -type f -name '*.js' -print0)
fi

# ---------- 备份旧代码（data/、venv/、config.json 不在备份里，代码替换也不会覆盖它们） ----------
STEP="备份旧代码"
write_status
TS="$(date -u +%Y%m%d-%H%M%S)-$$"
BACKUP_DIR="$DATA_DIR/update_backup/$TS"
BACKUP_TARGET="$BACKUP_DIR/code.tar.gz"
mkdir -p "$BACKUP_DIR" || fail_update "备份旧代码" "无法创建备份目录 $BACKUP_DIR，更新已中止；现有代码和 data/ 没有改动。"
if ! tar -C "$INSTALL_DIR" \
  --exclude='./data' --exclude='./venv' --exclude='./.git' \
  --exclude='./config.json' --exclude='./.env' \
  -czf "$BACKUP_TARGET" . >> "$LOG_FILE" 2>&1; then
  fail_update "备份旧代码" "旧代码备份失败，更新已中止；现有代码和 data/ 没有改动。请检查 $DATA_DIR/update_backup 的磁盘空间和权限。"
fi
BACKUP="$BACKUP_TARGET"
log "旧代码已备份到 $BACKUP"

# ---------- 安装依赖（失败时还没替换代码，现有版本可继续运行） ----------
STEP="安装依赖"
write_status
log "安装 Python 依赖"
if ! "$PIP" install --disable-pip-version-check -q -r "$NEW/server/requirements.txt" >> "$LOG_FILE" 2>&1; then
  log "默认 PyPI 失败，尝试清华镜像"
  if ! PIP_INDEX_URL="${MYBLOG_PIP_MIRROR:-https://pypi.tuna.tsinghua.edu.cn/simple}" \
    "$PIP" install --disable-pip-version-check -q -r "$NEW/server/requirements.txt" >> "$LOG_FILE" 2>&1; then
    restore_dependencies
    fail_update "安装依赖" "新版依赖安装失败（网络、PyPI 或系统编译依赖问题）。代码还没替换，已尽量恢复旧依赖，现有版本应能继续运行；data/ 没有改动。稍后重试，或看 $LOG_FILE 里的具体报错。"
  fi
fi

# 用临时 HOME 导入一次，提前发现缺模块 / 语法外的初始化错误
STEP="启动前自检"
write_status
CHECK_HOME="$TMP/checkhome"
mkdir -p "$CHECK_HOME"
if ! ( cd "$NEW/server" && MYBLOG_HOME="$CHECK_HOME" MYBLOG_DEV=1 "$VENV_PY" -c "import app.main" ) >> "$LOG_FILE" 2>&1; then
  restore_dependencies
  fail_update "启动前自检" "新版代码导入失败（常见原因：依赖没装全、数据库迁移不兼容、配置文件格式变化）。代码还没替换，已尽量恢复旧依赖；data/ 没有改动。请先备份 data/，再重跑 install.sh；仍不行就按页面提示重装。"
fi

# ---------- 替换代码 ----------
STEP="替换代码"
write_status
log "替换程序代码（保留 data/ venv/ config.json）"
if ! find "$INSTALL_DIR" -mindepth 1 -maxdepth 1 \
  ! -name data ! -name venv ! -name .git ! -name config.json ! -name .env \
  -exec rm -rf -- {} + >> "$LOG_FILE" 2>&1; then
  APP_PORT="$(read_app_port)"
  if restore_old_and_restart "$APP_PORT"; then
    fail_update "替换代码" "清理旧代码失败，已自动恢复备份并重启成功。更新过程没有删除或覆盖 data/（但新版本启动可能写过数据库）；请先备份 data/ 并刷新本页确认。"
  fi
  fail_update "替换代码" "清理旧代码失败，自动恢复后服务仍未通过 /healthz。更新过程没有删除或覆盖 data/（但新版本启动可能写过数据库）；请先备份 data/，然后重装：sudo bash $INSTALL_DIR/scripts/uninstall.sh --yes（保留数据）后重新运行 install.sh。"
fi
if ! copy_new_code; then
  APP_PORT="$(read_app_port)"
  if restore_old_and_restart "$APP_PORT"; then
    fail_update "替换代码" "复制新版代码失败，已自动恢复旧代码并重启成功。更新过程没有删除或覆盖 data/（但新版本启动可能写过数据库）；请先备份 data/ 并刷新本页确认。"
  fi
  fail_update "替换代码" "复制新版代码失败，自动回滚后服务仍未通过 /healthz。更新过程没有删除或覆盖 data/（但新版本启动可能写过数据库）；请先备份 data/，然后重装：sudo bash $INSTALL_DIR/scripts/uninstall.sh --yes（保留数据）后重新运行 install.sh。"
fi

# 替换后再校验一次（防止 tar 复制过程丢文件）
if ! "$VENV_PY" -m compileall -q "$INSTALL_DIR/server/app" >> "$LOG_FILE" 2>&1; then
  APP_PORT="$(read_app_port)"
  if restore_old_and_restart "$APP_PORT"; then
    fail_update "替换代码" "替换后的代码编译检查失败，已自动恢复旧代码并重启成功。更新过程没有删除或覆盖 data/（但新版本启动可能写过数据库）；请先备份 data/ 并刷新本页确认。"
  fi
  fail_update "替换代码" "替换后的代码编译检查失败，自动回滚后服务仍未通过 /healthz。更新过程没有删除或覆盖 data/（但新版本启动可能写过数据库）；请先备份 data/，然后重装：sudo bash $INSTALL_DIR/scripts/uninstall.sh --yes（保留数据）后重新运行 install.sh。"
fi

# ---------- 重启 + healthz ----------
STEP="重启服务"
write_status
APP_PORT="$(read_app_port)"
log "重启 myblog，端口 $APP_PORT"
if ! systemctl restart myblog >> "$LOG_FILE" 2>&1; then
  if restore_old_and_restart "$APP_PORT"; then
    fail_update "重启服务" "myblog 重启失败，已自动回滚并恢复旧版本。更新过程没有删除或覆盖 data/（但新版本启动可能写过数据库）；请先备份 data/ 并刷新本页确认。"
  fi
  fail_update "重启服务" "myblog 重启失败，自动回滚后仍起不来。更新过程没有删除或覆盖 data/（但新版本启动可能写过数据库）；请先备份 data/，然后重装：sudo bash $INSTALL_DIR/scripts/uninstall.sh --yes（保留数据）后重新运行 install.sh。"
fi

STEP="服务自检"
write_status
if ! health_check "$APP_PORT"; then
  log "健康检查失败，开始回滚"
  if restore_old_and_restart "$APP_PORT"; then
    fail_update "服务自检" "新版启动后 /healthz 一直不通过，已自动回滚到旧版本，服务已恢复。更新过程没有删除或覆盖 data/（但新版本启动可能写过数据库）；先备份 data/，建议重跑 install.sh 换回稳定版本，仍不行再按页面提示重装。"
  fi
  fail_update "服务自检" "新版启动失败，自动回滚后旧版本也没能通过 /healthz。更新过程没有删除或覆盖 data/（但新版本启动可能写过数据库）；请先备份 data/，然后必须重装：sudo bash $INSTALL_DIR/scripts/uninstall.sh --yes（保留数据）后重新运行 install.sh。"
fi

# ---------- 成功 ----------
if [ -n "$TARGET_COMMIT" ]; then
  "$PYTHON" - "$COMMIT_FILE" "$TARGET_COMMIT" "$TARGET_REF" <<'PY' 2>/dev/null || true
import json
import os
import sys
import time
path, commit, ref = sys.argv[1:]
tmp = path + ".tmp"
with open(tmp, "w", encoding="utf-8") as fh:
    json.dump({
        "commit": commit,
        "ref": ref,
        "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }, fh, ensure_ascii=False, indent=2)
    fh.flush()
    os.fsync(fh.fileno())
os.chmod(tmp, 0o644)
os.replace(tmp, path)
PY
  chown myblog:myblog "$COMMIT_FILE" 2>/dev/null || true
fi

STATE="success"
STEP="完成"
if [ -n "$TARGET_COMMIT" ]; then
  DETAIL="已更新到 ${TARGET_COMMIT:0:7}（$TARGET_REF），依赖安装、代码导入、服务重启和 /healthz 自检全部通过。代码替换没有覆盖 data/ 与 config.json；升级前仍建议备份 data/。"
else
  DETAIL="已更新到 GitHub $TARGET_REF 最新版，依赖安装、代码导入、服务重启和 /healthz 自检全部通过。代码替换没有覆盖 data/ 与 config.json；升级前仍建议备份 data/。"
fi
write_status
log "=== update finished: success"

# 更新助手自身（下次触发使用新逻辑）；失败不影响本次更新
if [ -f "$INSTALL_DIR/scripts/update_apply.sh" ] && [ -w "$(dirname "$HELPER_BIN")" ]; then
  install -m 0755 "$INSTALL_DIR/scripts/update_apply.sh" "$HELPER_BIN" \
    >> "$LOG_FILE" 2>&1 || log "警告：更新助手自拷贝失败，下次需重跑 install.sh"
fi
exit 0
