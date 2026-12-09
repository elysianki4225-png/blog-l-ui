#!/usr/bin/env python3
"""我的博客 · 管理员密码重置工具
用法（在 VPS 上以 root 运行）：
  sudo python3 scripts/reset_admin_password.py admin 新密码
或不指定参数进入交互模式：
  sudo python3 scripts/reset_admin_password.py
"""
import getpass
import os
import re
import sys
from pathlib import Path

INSTALL_DIR = Path(os.environ.get("MYBLOG_HOME", "/opt/myblog"))
sys.path.insert(0, str(INSTALL_DIR / "server"))


def main() -> int:
    args = sys.argv[1:]
    if len(args) >= 2:
        username, password = args[0], args[1]
    else:
        username = input("管理员用户名 [admin]: ").strip() or "admin"
        password = getpass.getpass("新密码（至少 8 位）: ").strip()
        confirm = getpass.getpass("再输入一次: ").strip()
        if password != confirm:
            print("[x] 两次输入不一致")
            return 1
    if len(password) < 8:
        print("[x] 密码至少需要 8 位")
        return 1
    try:
        from app import db, security  # noqa: WPS433
    except Exception as e:
        print(f"[x] 无法加载应用模块（{INSTALL_DIR}）：{e}")
        return 1
    with db.connect() as conn:
        row = conn.execute("SELECT id, username, role FROM admin_users WHERE username = ?", (username,)).fetchone()
        if row is None:
            print(f"[x] 用户不存在: {username}")
            users = [r["username"] for r in conn.execute("SELECT username FROM admin_users LIMIT 20").fetchall()]
            print("    现有账号:", ", ".join(users) or "（无）")
            return 1
        conn.execute("UPDATE admin_users SET password_hash = ?, disabled = 0 WHERE id = ?",
                     (security.hash_password(password), row["id"]))
        conn.execute("DELETE FROM sessions WHERE user_id = ?", (row["id"],))
        conn.commit()
    print(f"[+] 已重置账号 {row['username']} 的密码，并解除禁用 / 清空其登录会话。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
