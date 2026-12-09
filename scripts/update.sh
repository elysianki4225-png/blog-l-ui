#!/usr/bin/env bash
# 我的博客 · 更新脚本（保留数据，重新下载代码并重启）
set -euo pipefail

REPO_TARBALL="${REPO_TARBALL:-https://codeload.github.com/elysianki4225-png/blog-l-ui/tar.gz/refs/heads/main}"
INSTALL_DIR="${MYBLOG_HOME:-/opt/myblog}"

if [ "${EUID:-$(id -u)}" -ne 0 ]; then echo "[x] 请使用 root 运行"; exit 1; fi
[ -d "$INSTALL_DIR" ] || { echo "[x] $INSTALL_DIR 不存在，请先运行 install.sh"; exit 1; }

TMP=$(mktemp -d); trap 'rm -rf "$TMP"' EXIT
echo "[*] 下载最新代码……"
curl -fL --retry 3 --max-time 600 -o "$TMP/src.tar.gz" "$REPO_TARBALL"
tar -xzf "$TMP/src.tar.gz" -C "$TMP"
SRC=$(find "$TMP" -maxdepth 2 -mindepth 1 -type d | head -1)

# 备份并保留 data/ 与 config.json
( cd "$SRC" && tar --exclude='./data' --exclude='./venv' --exclude='./.git' -cf - . ) \
  | tar -xf - -C "$INSTALL_DIR"

# 增量更新 Python 依赖
if [ -f "$INSTALL_DIR/venv/bin/pip" ]; then
  "$INSTALL_DIR/venv/bin/pip" install --disable-pip-version-check --no-input -r "$INSTALL_DIR/server/requirements.txt" \
    || "$INSTALL_DIR/venv/bin/pip" install --disable-pip-version-check --no-input -i https://pypi.tuna.tsinghua.edu.cn/simple -r "$INSTALL_DIR/server/requirements.txt"
fi

chown -R myblog:myblog "$INSTALL_DIR/data" 2>/dev/null || true
# 重新注册 l-ui 管理命令（scripts/l-ui.sh 随更新一起替换）
MYBLOG_HOME="$INSTALL_DIR" bash "$INSTALL_DIR/scripts/l-ui.sh" --install 2>/dev/null || true
systemctl restart myblog
echo "[+] 更新完成，后端已重启。HTTPS 配置未变更。终端输入 l-ui 打开管理菜单。"
