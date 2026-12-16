#!/usr/bin/env python3
"""我的博客 · 管理员密码重置工具

用法（在 VPS 上以 root 运行）：
  sudo python3 scripts/reset_admin_password.py                 # 交互模式（getpass 输入用户名与新密码）
  sudo python3 scripts/reset_admin_password.py --factory-reset  # 生成随机强密码的应急管理员

出于安全考虑，不再支持把密码放在命令行参数里（会进入 shell history 和 ps）。
"""
import getpass
import os
import secrets
import sys
from pathlib import Path

INSTALL_DIR = Path(os.environ.get("MYBLOG_HOME", "/opt/myblog"))
sys.path.insert(0, str(INSTALL_DIR / "server"))


FACTORY_USER = "root"


def _fix_data_owner() -> None:
    """只对数据目录本身和普通数据库文件做 no-follow chown。"""
    if os.geteuid() != 0:
        return
    try:
        import pwd
        import stat
        pw = pwd.getpwnam("myblog")
    except (KeyError, ImportError):
        return
    data_dir = INSTALL_DIR / "data"
    try:
        st = os.lstat(data_dir)
        if not stat.S_ISDIR(st.st_mode):
            return
        os.chown(data_dir, pw.pw_uid, pw.pw_gid, follow_symlinks=False)
    except OSError:
        return
    for name in ("blog.db", "blog.db-wal", "blog.db-shm", "blog.db-journal", "secret_key"):
        path = data_dir / name
        try:
            st = os.lstat(path)
            if stat.S_ISREG(st.st_mode) and st.st_nlink == 1:
                os.chown(path, pw.pw_uid, pw.pw_gid, follow_symlinks=False)
        except OSError:
            pass


def _drop_root_to_app_user() -> bool:
    """Run database maintenance as myblog, never as root on app-writable DB paths."""
    if os.geteuid() != 0:
        return True
    try:
        import pwd
        import stat
        user = pwd.getpwnam("myblog")
    except ImportError:
        print("[x] 当前系统不支持安全降权；拒绝以 root 维护数据库")
        return False
    except KeyError:
        print("[x] 找不到 myblog 服务用户；拒绝以 root 维护数据库")
        return False
    if user.pw_uid == 0:
        print("[x] myblog 服务用户不能是 root")
        return False

    try:
        if not stat.S_ISDIR(os.lstat(INSTALL_DIR).st_mode):
            print("[x] 安装根目录不是实际目录；拒绝以 root 维护数据库")
            return False
        if not stat.S_ISDIR(os.lstat(INSTALL_DIR / "server").st_mode) or not stat.S_ISDIR(
            os.lstat(INSTALL_DIR / "server" / "app").st_mode
        ):
            print("[x] 安装目录缺少真实的 server/app；拒绝以 root 维护数据库")
            return False
    except OSError as e:
        print(f"[x] 无法验证 myblog 安装目录：{e}")
        return False

    data_dir = INSTALL_DIR / "data"
    try:
        st = os.lstat(data_dir)
    except FileNotFoundError:
        print("[x] 数据目录不存在；拒绝以 root 初始化数据库")
        return False
    except OSError as e:
        print(f"[x] 无法检查数据目录：{e}")
        return False
    if not stat.S_ISDIR(st.st_mode):
        print("[x] 数据目录不是实际目录；拒绝跟随符号链接")
        return False
    for name in ("blog.db", "blog.db-wal", "blog.db-shm", "blog.db-journal", "secret_key"):
        try:
            file_st = os.lstat(data_dir / name)
            if not stat.S_ISREG(file_st.st_mode):
                print(f"[x] 数据文件 {name} 不是普通文件；拒绝以 root 访问")
                return False
            if file_st.st_nlink != 1:
                print(f"[x] 数据文件 {name} 是硬链接；拒绝以 root 修改其属主")
                return False
        except FileNotFoundError:
            pass
        except OSError as e:
            print(f"[x] 无法检查数据文件 {name}：{e}")
            return False

    _fix_data_owner()
    try:
        os.setgroups([user.pw_gid])
        os.setgid(user.pw_gid)
        os.setuid(user.pw_uid)
    except OSError as e:
        print(f"[x] 无法降权到 myblog 用户：{e}")
        return False
    return True


def admin_host() -> str:
    """读安装时写入的 config.json，尽量给出管理后台地址提示"""
    try:
        import json

        with open(INSTALL_DIR / "config.json", encoding="utf-8") as f:
            return (json.load(f).get("admin_host") or "").strip()
    except Exception:
        return ""


def factory_reset() -> int:
    """创建 / 重置应急管理员 root，使用一次性随机强密码（不再使用公开默认口令）。"""
    try:
        from app import db, security  # noqa: WPS433
    except Exception as e:
        print(f"[x] 无法加载应用模块（{INSTALL_DIR}）：{e}")
        return 1

    db.init_db()  # 全新安装 / 数据库还没建表时，factory-reset 也要能直接建出账号
    with db.connect() as conn:
        row = conn.execute("SELECT id FROM admin_users WHERE username = ?", (FACTORY_USER,)).fetchone()
        password = secrets.token_urlsafe(18)
        pw_hash = security.hash_password(password)
        if row is not None:
            conn.execute(
                "UPDATE admin_users SET password_hash = ?, role = 'admin', disabled = 0 WHERE id = ?",
                (pw_hash, row["id"]),
            )
            user_id = row["id"]
            action = "已重置"
        else:
            conn.execute(
                "INSERT INTO admin_users(username, password_hash, role, disabled, created_at) VALUES (?, ?, 'admin', 0, ?)",
                (FACTORY_USER, pw_hash, security.iso_now()),
            )
            user_id = conn.execute("SELECT id FROM admin_users WHERE username = ?", (FACTORY_USER,)).fetchone()["id"]
            action = "已创建"
        conn.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))
        conn.commit()
    # 全新安装还没走过 setup 时，界面会一直显示「初始化」页；此时已有管理员，
    # 再点初始化只会 409。factory-reset 既然建好了账号，就要把 setup_done 一起置位。
    # 直接写数据库：l-ui 用系统 python3 跑这个脚本，系统环境不一定装了 FastAPI，
    # 不能为了一个设置去 import common。
    try:
        with db.connect() as conn:
            conn.execute(
                "INSERT INTO settings(key, value, updated_at) VALUES ('setup_done', '1', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
                (security.iso_now(),),
            )
            conn.commit()
    except Exception as e:
        print(f"[!] 管理员已重置，但无法更新初始化标记：{e}", file=sys.stderr)
    print(f"[+] {action}应急管理员：用户名 {FACTORY_USER}")
    print(f"    一次性密码：{password}")
    print("[!] 这串密码只显示这一次，请立即登录后台并改成你自己的强密码：")
    host = admin_host()
    if host:
        print(f"      1. 浏览器打开 https://{host}/ 并登录")
    else:
        print("      1. 浏览器打开管理后台并登录")
    print("      2. 进入 设置 →「修改我的密码」设为强密码（或在 账号管理 里重置）")
    return 0


def _main() -> int:
    args = sys.argv[1:]
    if args and args[0] in ("--factory-reset", "factory-reset", "--default"):
        return factory_reset()
    if args:
        print("[x] 不支持通过命令行参数传密码（会泄露到 shell history / ps）。")
        print("    请直接运行本脚本，按提示用 getpass 输入；忘记密码可用 --factory-reset。")
        return 1
    try:
        username = input("管理员用户名 [admin]: ").strip() or "admin"
        password = getpass.getpass("新密码（至少 8 位）: ").strip()
        confirm = getpass.getpass("再输入一次: ").strip()
    except (EOFError, KeyboardInterrupt):
        print()
        print("[x] 输入已中断，未做任何修改")
        return 1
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
    db.init_db()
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


def main() -> int:
    if not _drop_root_to_app_user():
        return 1
    return _main()


if __name__ == "__main__":
    sys.exit(main())
