#!/usr/bin/env bash
# 我的博客 · 卸载脚本（保留数据可选）
set -euo pipefail

INSTALL_DIR="${MYBLOG_HOME:-/opt/myblog}"
INSTALL_DIR="$(realpath -m -- "$INSTALL_DIR" 2>/dev/null || printf '%s' "$INSTALL_DIR")"

if [ "${EUID:-$(id -u)}" -ne 0 ]; then echo "[x] 请使用 root 运行"; exit 1; fi

# 这是 root 的 rm -rf 目标：必须拒绝系统目录，也拒绝明显不是本项目的目录。
# 仅靠调用方传对 MYBLOG_HOME 不够，环境变量写错一次就可能删掉 /opt。
case "$INSTALL_DIR" in
  ""|"/"|"/opt"|"/usr"|"/etc"|"/var"|"/home"|"/root"|"/tmp"|"/bin"|"/sbin")
    echo "[x] 拒绝操作不安全的安装目录: $INSTALL_DIR" >&2; exit 1;;
esac
if [ ! -d "$INSTALL_DIR/server/app" ] && [ ! -f "$INSTALL_DIR/config.json" ]; then
  echo "[x] 目标不像 myblog 安装目录（缺 server/app 与 config.json）: $INSTALL_DIR" >&2
  exit 1
fi

KEEP_DATA=1
PURGE=0
for arg in "$@"; do
  case "$arg" in
    --purge) PURGE=1; KEEP_DATA=0;;
    --keep)  KEEP_DATA=1;;
    --yes|-y) ASSUME_YES=1;;
  esac
done
ASSUME_YES="${ASSUME_YES:-0}"

if [ "$ASSUME_YES" != "1" ]; then
  printf '将停止并删除 myblog 服务'
  [ "$KEEP_DATA" = "1" ] && printf '（保留 %s/data 数据目录）' "$INSTALL_DIR" || printf '（连同数据目录一起删除）'
  printf '。继续？[y/N] '
  read -r ans || ans=""
  case "$ans" in [Yy]*) ;; *) echo "已取消"; exit 0;; esac
fi

# 清理旧版本可能残留的在线更新单元（该功能已移除）
systemctl stop myblog-update.path myblog-update.service 2>/dev/null || true
systemctl disable myblog-update.path 2>/dev/null || true
rm -f /etc/systemd/system/myblog-update.path /etc/systemd/system/myblog-update.service
rm -f /usr/local/bin/myblog-update-apply
systemctl stop myblog 2>/dev/null || true
systemctl disable myblog 2>/dev/null || true
rm -f /etc/systemd/system/myblog.service
# 站点配置 root 助手（path + oneshot）：只装服务不删单元，重装 / 卸载后会一直
# 监听一个已经不存在的请求文件，journal 里反复报错。
systemctl stop myblog-site.path myblog-site.service 2>/dev/null || true
systemctl disable myblog-site.path myblog-site.service 2>/dev/null || true
rm -f /etc/systemd/system/myblog-site.path /etc/systemd/system/myblog-site.service
rm -f /usr/local/bin/myblog-site-apply
systemctl daemon-reload

if [ "$KEEP_DATA" = "1" ]; then
  echo "[*] 已停止并删除服务。数据保留在 $INSTALL_DIR/data 与 $INSTALL_DIR/config.json"
else
  rm -rf -- "$INSTALL_DIR"
  echo "[*] 已删除 $INSTALL_DIR"
fi

# 移除 l-ui 管理命令（全部大小写变体）
for n in l-ui L-ui l-Ui l-uI L-Ui L-uI l-UI L-UI; do
  rm -f "/usr/local/bin/$n"
done
echo "[*] l-ui 管理命令已移除（含全部大小写变体）"
echo "[*] Caddy 与 /etc/caddy/Caddyfile 已保留（如需删除：systemctl stop caddy && rm /etc/caddy/Caddyfile）"
echo "[*] myblog 用户未删除（如需删除：userdel myblog）"
