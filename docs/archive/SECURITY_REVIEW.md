# blog-l-ui 全量代码审查报告

- 审查日期：2026-12-09
- 审查基线：`main` @ `dfcc3ef`（Merge PR #87）
- 审查分支：`arena/ba65fd22-blog-l-ui`
- 修复分支：`arena/e0dbc7ec-blog-l-ui`（基于 `main` @ `f7b5ba8`，PR #88 合并后）
- 审查范围：`server/app/**`（35 个 Python 模块）、`server/static/**`（博客 / 后台 / 共享 JS、HTML、CSS）、`install.sh`、`scripts/*.sh`、`scripts/reset_admin_password.py`、`server/requirements.txt`
- 审查方式：逐文件静态审阅 + 调用链与数据流复核 + `compileall` / `node --check` / `bash -n` + `bandit` / `pip-audit` + 关键接口最小复现
- 结论：**未发现无需登录即可远程利用的 RCE / SQL 注入 / 路径穿越 / 存储型 XSS**；确认 **1 个 P1、7 个 P2、19 个 P3**。P1 为首次初始化接口的并发竞态，可创建多个管理员；P2 主要集中在匿名留言的磁盘配额、限流只存在于单进程、可选 Xray 的代码执行边界、备份/导出完整性，以及运维脚本的破坏性操作。
- 修复状态：**P1-1、P2-1～P2-7 已全部修复；P3 中除 P3-3 / P3-6（设计取舍）与 P3-5 / P3-8 / P3-14（部分修复）外，其余均已修复**。
- 验证：`compileall`、`node --check`（admin.js / blog.js / avatar-frame.js）、`bash -n`、`git diff --check` 全通过；并用隔离数据库复现了阅读计数去重、viewer 草稿隔离、Turnstile 缺钥 fail-closed、媒体引用清理、Passkey Origin、状态页令牌等关键路径。

> 本报告与仓库现有的 `AUDIT.md` 互补。`AUDIT.md` 的基线是 `main @ 5298976`，记录了当时已修复的 14 个缺陷（C-01～C-14）；本报告基于之后的 `dfcc3ef`，**不重复报告已修复项**，并专门复核了上一轮容易误判的点（见第六章「已排除的误报」）。

### 补充复核：图像依赖漏洞与 DNS rebinding

后续复核对当前依赖解析结果运行 `pip-audit`，发现 `server/requirements.txt` 原先允许 Pillow 12.3.0；该版本存在多项已公开的图像解码缺陷，包括越界读写、进程崩溃风险及特定编码路径的 use-after-free。媒体缩略图会解码用户上传的图片，因此不能仅视为开发工具风险。

- **修复**：依赖改为 Python ≥3.10 时安装 `Pillow>=13,<14`；Python 3.9（Debian 11 等仍可能使用）跳过 Pillow，因为 Pillow 13 不支持该版本，而缩略图模块已把 Pillow 作为可选导入，缺失时回退原图，不影响媒体存取。
- **验证**：当前 Python 3.11 环境安装新依赖后，`pip-audit -r server/requirements.txt` 报告 `No known vulnerabilities found`；Pillow 13 缩略图生成冒烟测试通过。
- 另对 `/site/test` 公网请求修复 DNS rebinding：把已验证的公网 IP 固定用于 socket 连接，同时保留原始 Host / TLS SNI；详见 PR #91。

---

## 〇、风险总览

| ID | 级别 | 问题 | 位置 | 状态 |
| --- | --- | --- | --- | --- |
| P1-1 | **P1** | `/api/admin/setup` 跨事务「先查后写」，并发可创建多个管理员 | `server/app/admin_core.py:143-163` | **已修复** |
| P2-1 | P2 | 匿名留言图片无总量/每日配额，可被用来打满磁盘 | `server/app/comments.py:24-25,225-287`、`media_store.py:48-80` | **已修复**（字节配额） |
| P2-2 | P2 | 登录 / 留言 / 接口挑战 / 自动封禁的限流全部是进程内状态 | `admin_core.py:32`、`comments.py:45`、`admin_passkeys.py:21`、`turnstile.py:167`、`security.py:462` | **已修复** |
| P2-3 | P2 | `manager` 可通过「自定义 HTTPS 地址」安装并运行任意 Xray 二进制 | `admin_net.py:158-173`、`xray.py:244-330` | **已修复**（权限） |
| P2-4 | P2 | `/storage/export` 只导出文章子集 + 媒体，缺标签、自定义代码、封面、设置，不能整站恢复 | `storage_migrate.py:409-488`、`admin_storage.py:58-66` | **已修复**（完整备份） |
| P2-5 | P2 | 删除媒体只删本地/数据库，不删 Telegram 消息，TG 存储会持续累积 | `media_store.py:218-232` | **已修复** |
| P2-6 | P2 | `reset_admin_password.py` 以 root 直接写库/WAL，可能破坏 `myblog` 服务对数据的写权限 | `scripts/reset_admin_password.py:33-83,108-123`、`install.sh:1103-1114` | **已修复** |
| P2-7 | P2 | `uninstall.sh` 对 `MYBLOG_HOME` 不做校验就 `rm -rf` | `scripts/uninstall.sh:5,44-48` | **已修复** |
| P3-1 | P3 | Xray `node.json` / 日志文件默认权限过宽 | `server/app/xray.py:36-38,863-870` | **已修复** |
| P3-2 | P3 | 自定义头像框 CSS 只校验「包含作用域子串」，仍可写全局选择器 | `admin_core.py:330-352`、`public.py:366-381`、`main.py:1132-1134` | **已修复** |
| P3-3 | P3 | `post_js` 的 `new Function` 沙箱不是安全边界，管理员可执行任意 JS | `static/blog/blog.js:937-963`、`admin_posts.py:78-90` | 设计限制 |
| P3-4 | P3 | 应用层安全头只覆盖后台；博客面依赖 Caddy/导出配置 | `main.py:191-230`、`install.sh:1036-1060`、`frontend_export.py:74-83` | **已修复** |
| P3-5 | P3 | CSP 含 `unsafe-inline` / `unsafe-eval`，静态导出还放行任意 `https:` 脚本 | `main.py:65-76`、`frontend_export.py:79-83` | **部分修复** |
| P3-6 | P3 | `/media/{id}` 的 ID 可枚举，公开媒体没有不可猜测令牌 | `public.py:189-220` | 设计取舍 |
| P3-7 | P3 | 删除媒体不清理 `comments.images` / 相册等悬空引用 | `media_store.py:218-232`、`comments.py:181-186` | **已修复** |
| P3-8 | P3 | 安装器下载 Caddy / 源码 tarball 无校验；进度页无鉴权 | `install.sh:485-665,782-803,928-940` | **部分修复** |
| P3-9 | P3 | 密码重置脚本支持 argv 明文密码与公开默认口令 `root/12345678` | `scripts/reset_admin_password.py:6,18-19,90-95`、`scripts/l-ui.sh:321-338` | **已修复** |
| P3-10 | P3 | Geo 查询回退到明文 HTTP `ip-api.com` | `server/app/geo.py:64,92` | **已修复** |
| P3-11 | P3 | `setup_done` 设置与 `admin_users` 双数据源，设置写失败会卡初始化页 | `admin_core.py:150-163`、`common.py:153-154` | **已修复** |
| P3-12 | P3 | Passkey 的 `request_context` 可被 `X-Forwarded-Proto` 影响 | `server/app/passkeys.py:44-57` | **已修复** |
| P3-13 | P3 | Turnstile 未配置密钥时对入口验证 fail-open | `server/app/turnstile.py`（配置与中间件分支） | **已修复** |
| P3-14 | P3 | 每次读文章都写 `view_count`；首页一次请求多次查库 | `public.py:623-630`、`main.py:1085-1145` | **部分修复**（阅读去重；首页设置批量读取并复用单一连接，仍有多条 SELECT） |
| P3-15 | P3 | 相册上限用全表 `COUNT(*)`；迁移取消只在循环检查点生效 | `community.py:608-610`、`admin_storage.py:49-55` | **已修复** |
| P3-16 | P3 | `viewer` 可列全部草稿并读取草稿正文 / 自定义 JS | `admin_posts.py:302-340` | **已修复** |
| P3-17 | P3 | 后台部分 DOM 访问缺 `?.`，异常数据可使页面白屏 | `static/admin/admin.js:1043,6260` | **已修复** |
| P3-18 | P3 | 后台清理循环 / Xray 自启失败被静默吞掉 | `main.py:972-982`、`main.py:871` | **已修复** |
| P3-19 | P3 | 短链解析失败时把 httpx 文本直接回显到 API | `admin_posts.py:256-299` | **已修复** |

级别定义：

- **P1**：未授权远程可利用，或直接导致管理员边界失守 / 全站不可用；
- **P2**：需要特定角色、特定配置或多请求配合，但会造成实质安全 / 数据 / 可用性影响；
- **P3**：低概率、设计取舍、纵深防御或运维体验问题。

---

## 一、P1 详情

### P1-1 `/api/admin/setup` 并发竞态：可创建多个管理员

**位置**

- `server/app/admin_core.py:143-163`（路由与写入）
- `server/app/common.py:153-154`（`setup_done()` 从 settings 读取）
- `server/app/db.py:30-42`（每次 `db.connect()` 都是独立连接，默认 deferred 事务）

**成因**

`setup()` 的顺序是：

1. 在事务外调用 `common.setup_done()`；
2. 新开连接，`SELECT id FROM admin_users`；
3. 确认没有账号后，`hash_password()`；
4. `INSERT INTO admin_users` + `make_session()`；
5. `conn.commit()`；
6. **提交之后**才在另一个事务里 `common.set_setting("setup_done", "1")`。

第 2 步的 `SELECT` 不持有写锁，两个并发请求可以同时读到空表；SQLite 只保证写入串行，不保证「查空 → 插入」整体原子。因此：

- 请求 A 查空、请求 B 也查空；
- A 先插入并提交；
- B 获得写锁后照常插入；
- `admin_users` 出现两个 `role='admin'` 的账号，且两次 `setup_done` 都写成功。

`admin_users.username` 的 `UNIQUE` 只约束用户名，不约束「系统只能有一个初始管理员」。

**影响**

- 在全新实例首次初始化前，任何能访问 `/api/admin/setup` 的人都可以与真实管理员并发提交，获得一个**自己的管理员账号**；
- 即使真实管理员先完成，攻击者只要在窗口内并发成功，也会留下一个长期可用的后台全权限账号；
- 这是**无需登录**的远程竞态，属于管理员边界失守，定为 P1。

**复现（隔离数据目录）**

先确保实例尚未初始化（`setup_done != "1"` 且 `admin_users` 为空），然后并发提交两个不同用户名：

```bash
for u in alice bob; do
  curl -sS -o "/tmp/setup-$u.json" -w "%{http_code}\n" \
    -X POST "http://127.0.0.1:8080/api/admin/setup" \
    -H 'Content-Type: application/json' \
    -d "{\"username\":\"$u\",\"password\":\"Passw0rd!123\"}" &
done
wait
cat /tmp/setup-alice.json /tmp/setup-bob.json

python3 - <<'PY'
import sqlite3
c = sqlite3.connect("data/blog.db")
print(c.execute("select id, username, role from admin_users").fetchall())
print(c.execute("select key, value from settings where key='setup_done'").fetchall())
PY
```

修复前预期（存在竞态时）：两个请求都可能返回 `200`，`admin_users` 中出现 `alice` 与 `bob` 两条 `role='admin'` 记录。

**本次修复（已落地）**

`setup()` 改为 `BEGIN IMMEDIATE` 单事务：在同一个写事务内重查 `setup_done` 与 `admin_users`，同事务插入管理员、建会话并 UPSERT `setup_done`；冲突时 `rollback()` 并返回 409，不再在提交后调用 `common.set_setting()`。并发回归（`alice` / `bob`）结果：`200` + `409`，`admin_users` 只有一行。见 `server/app/admin_core.py:149-176`。

**修复建议**

把「检查是否已初始化 + 检查账号表 + 插入管理员 + 写 `setup_done`」放进**同一个 `BEGIN IMMEDIATE` 事务**，并在事务内重新读取 settings：

```python
with db.connect() as conn:
    conn.execute("BEGIN IMMEDIATE")  # 立刻拿写锁，后续 SELECT 也在同一事务
    done = conn.execute(
        "SELECT 1 FROM settings WHERE key='setup_done' AND value='1'"
    ).fetchone()
    if done or conn.execute("SELECT 1 FROM admin_users LIMIT 1").fetchone():
        conn.rollback()
        raise HTTPException(status_code=409, detail="系统已完成初始化")
    cur = conn.execute(
        "INSERT INTO admin_users(username, password_hash, role, disabled, created_at) "
        "VALUES (?, ?, 'admin', 0, ?)",
        (username, security.hash_password(payload.password), security.iso_now()),
    )
    conn.execute(
        "INSERT INTO settings(key, value, updated_at) VALUES ('setup_done', '1', ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
        (security.iso_now(),),
    )
    token, _ = common.make_session(conn, cur.lastrowid, common.ua_of(request), ip=common.client_ip(request))
    conn.commit()
```

补充：

- 事务内先用 `BEGIN IMMEDIATE`，而不是默认的 deferred；
- `setup_done` 与管理员插入必须同事务提交；不要提交后再 `set_setting()`；
- 失败时不要下发 session cookie；
- 可再加 `admin_users` 仅允许一条初始记录的检查（或在 settings 表用唯一键做幂等锁）。

---

## 二、P2 详情

### P2-1 匿名留言图片没有总量 / 每日配额，可打满磁盘

**位置**

- `server/app/comments.py:24-25`：`MAX_IMAGES = 7`、`MAX_IMAGE_BYTES = 8 * 1024 * 1024`
- `server/app/comments.py:225-287`：公开 `POST /api/comments`
- `server/app/comments.py:250-256`：按「次数」限流
- `server/app/media_store.py:48-80`：文件先落临时文件，按单文件上限截断
- `server/app/limits.py`：滑动窗口只限制次数，不限制字节

**成因**

匿名留言允许一次上传 7 张、每张 8MB，即单请求最多 **56MB**。默认限流是「5 次 / 10 分钟 / IP」，折算一个 IP 每 10 分钟最多 **280MB**。系统没有：

- 单 IP 每日 / 全局每日字节配额；
- `comments` 总量或媒体总量上限；
- 磁盘剩余空间阈值（低于阈值时拒绝新图片）；
- 对 `purpose='comment'` 的媒体做定期清理或 TTL。

Turnstile 默认关闭；修复前未配置密钥时留言侧是 fail-open，攻击者也不需要使用真实浏览器（P3-13 已改为 fail-closed）。

**影响**

- 多 IP / 多请求即可在数小时内写满数据盘；
- SQLite 写失败后，登录、文章、备份、健康检查都会连锁失败；
- 即使服务恢复，垃圾图片仍占用媒体目录；管理员只能手工清理；
- 如果本地磁盘是系统盘，可能影响 Caddy / 系统日志。

**复现思路**

在留言板开启、Turnstile 关闭的默认配置下，用同一 IP 发送 5 次请求，每次 7 个 8MB 的图片文件：

```bash
for i in $(seq 1 5); do
  args=()
  for n in $(seq 1 7); do args+=(-F "images=@/tmp/8mb-$n.jpg"); done
  curl -sS -X POST http://127.0.0.1:8080/api/comments \
    -F 'name=tester' -F 'content=disk test' "${args[@]}"
done
du -sh data/media
```

一个 IP 在 10 分钟内即可写入约 280MB；换 IP 重复即可持续增长。

**本次修复（已落地）**

- 新增 `comment_quota(scope, day, bytes)` 表与 `_reserve_comment_quota()` / `_release_comment_quota()`：上传前按保守大小原子预占，上传后按实际 `size` 退还差额；异常路径退还全部预占。
- 单次留言图片总字节上限 `COMMENT_TOTAL_BYTES`（默认 32MB）；每日全站 `COMMENT_DAILY_BYTES`（默认 256MB）与每 IP `COMMENT_IP_DAILY_BYTES`（默认 64MB），可用 `MYBLOG_COMMENT_TOTAL_MB` / `MYBLOG_COMMENT_DAILY_MB` / `MYBLOG_COMMENT_IP_DAILY_MB` 调整。
- 超过单次总量返回 413，超过每日配额返回 429；已上传的文件会回滚删除。
- 未做：磁盘低水位与 `purpose='comment'` 的 TTL 清理仍建议作为运维层兜底。

**修复建议（至少做前两项）**

1. 增加「每 IP 每日字节」与「全站每日字节」配额，超过后拒绝图片或要求 Turnstile；
2. 设置磁盘低水位：`data/media` 或数据盘剩余低于阈值时，评论只允许文本；
3. 降低匿名图片上限（例如每次 2 张 / 2MB），或让图片上传单独要求 Turnstile；
4. 给 `comments` 媒体加 TTL 清理（例如 7 天未关联可见留言则删除）；
5. 在反向代理/ASGI 层限制 `POST /api/comments` 的请求体总大小（不能只靠 7×8MB 的单文件检查）。

### P2-2 限流全部是进程内状态，多 worker / 多实例时失效

**位置**

- `server/app/admin_core.py:32`：`_login_attempts = SlidingWindow(...)`
- `server/app/comments.py:45`：`_comment_hits`
- `server/app/admin_passkeys.py:21`：`_login_begin_hits`
- `server/app/turnstile.py:167`：`_api_hits`
- `server/app/security.py:462`：`_AUTO_TRAFFIC`

**成因**

这些 `SlidingWindow` / `ExpiringSet` 都是 Python 进程内对象。`install.sh:1107` 默认只启动一个 uvicorn worker，所以默认部署暂时不会暴露；但只要出现以下情况，限流就按进程数成倍放宽：

- 运维手动加 `--workers N`；
- systemd 配多个实例 / 容器副本；
- 前置负载均衡把请求分到多进程；
- 进程重启后计数归零。

登录失败次数虽然有数据库中的 `admin_login_log` 账号锁定，但 IP 级 12 次/5 分钟仍只在单进程内；留言限流则完全依赖 `_comment_hits`。

**影响**

- 攻击者可通过多 worker 放大登录尝试、留言图片上传、Turnstile API 挑战；
- 自动封禁的进程内预筛选也会被绕过（最终 `assess_ip()` 仍查共享 `visit_log`，但触发频率失真）；
- 安全边界依赖「恰好只跑一个进程」这一未写入文档的假设。

**本次修复（部分落地）**

- 新增 `shared_limits.SharedWindow`（SQLite 固定窗口，`BEGIN IMMEDIATE` + UPSERT，顺带清理过期桶）。
- 已改为跨进程共享：登录 IP 限流（12 次/5 分钟）、留言次数限流、Passkey `login/begin`（30 次/分钟）。
- 未改：`turnstile._api_hits` 与 `security._AUTO_TRAFFIC` 仍是进程内计数——前者在远程 Siteverify 前做本地节流，后者在每个请求上做廉价预筛选，改成 SQLite 反而会把读放大到每条请求；它们不是登录/留言的最终边界，但多 worker 时仍会放宽。
- 部署上仍建议保持单 worker；多 worker / 多实例需要外部限流层。

**修复建议**

- 把限流计数落到 SQLite 表 / 共享缓存（Redis 等），至少对登录、留言图片、Passkey `login/begin` 做跨进程计数；
- 或明确把 `--workers 1` 写进 systemd 单元、README 与健康检查，禁止多 worker；
- 多实例部署时使用统一的外部限流层。

### P2-3 `manager` 可安装并运行任意 Xray 二进制

**位置**

- `server/app/common.py:65-69`：`manager` 拥有除 `accounts` 外的全部能力，包括 `network`
- `server/app/admin_net.py:158-173`：`/xray/install` 接受任意 `https://` URL
- `server/app/xray.py:244-330`：下载 zip、只按白名单解压 `xray`、`chmod 755`、替换并启动
- `server/app/xray.py:327-334`：安装后若原本在运行，直接 `start()`

**成因**

`network` 权限包含 Xray 的安装 / 启动。`xray.install()` 对下载地址只要求：

- 最终 URL 是 `https://`；
- zip 中有名为 `xray` 的文件；
- 解压后 ≤300MB。

没有校验 GitHub 官方签名、SHA-256 或发布者。`manager` 可以填一个自己控制的 HTTPS 地址，上传一个伪装成 Xray 的可执行文件；随后 `/xray/start` 会让它以 `myblog` 用户运行。

**影响**

- `manager` 不是 `admin`，但可以借此读取 `data/blog.db`（文章、评论、`settings` 中的 Telegram Bot Token、Turnstile Secret、Cloudflare Token 等）、读取会话表、修改站点数据；
- 等价于从「副管理员」提升到「可接触管理员密钥」；
- 恶意二进制还可以常驻、外联、覆盖应用文件（取决于 systemd 权限；`ReadWritePaths=data` 限制了代码目录，但数据目录仍可写）。

**本次修复（已落地）**

- 后端 `/xray/install`、`/xray/update`、`/xray/uninstall` 改为 `common.require_full_admin(request)`，`manager` 无法再调用；启动/停止与 Telegram 代理仍按 `network` 能力保留。
- 前端 `renderXrayStatus()` 用 `myCaps.has('accounts')` 隐藏安装框、更新与卸载按钮，避免副管理员看到必然 403 的操作。

**修复建议**

- 把 Xray 安装 / 更新 / 启动全部收回到 `admin`（`accounts` 能力）或新增独立的 `xray` 能力，不给 `manager`；
- 只允许官方 `XTLS/Xray-core` 固定 release URL，并校验 SHA-256 / 签名；
- 若必须支持自定义镜像，至少要求管理员输入 SHA-256，并拒绝非官方架构包；
- 考虑让 Xray 以独立低权限用户运行，且不能读取应用 `data` 下的数据库/配置。

### P2-4 `/storage/export` 导出的内容不足以恢复整站

**位置**

- `server/app/storage_migrate.py:409-488`：`_export_entries()`
- `server/app/admin_storage.py:58-66`：`GET /api/admin/storage/export`

**成因**

`_export_entries()` 只生成：

- `myblog-export/posts.json`：`id, title, slug, content_md, excerpt, status, view_count, created_at, updated_at, published_at`；
- `myblog-export/media/<id>-<name>`：本地媒体内容 / Telegram 媒体流；
- `myblog-export/media-index.json`：媒体索引。

**没有**：

- `post_tags`（标签）；
- `cover_media_id`（封面）；
- `pinned_at`（置顶）；
- `post_css` / `post_js`（文章自定义样式与脚本）；
- `settings` / `site_config.json` / `config.json`；
- 评论、友链、相册、统计等业务表；
- 可执行的导入工具或恢复清单。

**影响**

- 用户把「导出」当作迁移/备份使用时，导入新机器后标签、封面、置顶、文章自定义代码全部丢失；
- 博客外观、行为与设置无法还原，属于静默数据丢失；
- 与 `admin_core.build_backup_payload()`（整站备份）的语义不一致，容易误用。

**本次修复（已落地）**

- `posts.json` 补齐 `cover_media_id`、`post_css`、`post_js`、`pinned_at` 与 `tags`（来自 `post_tags`）。
- 新增 `backup.json`：复用 `admin_core.build_backup_payload()`，包含设置、文章、媒体索引、评论、友链、相册、统计等整站数据，可直接走后台「导入整站备份」。
- 新增 `manifest.json`（版本 `1.1.0`、导出时间、文件清单与用途说明）；`posts.json` 版本同步升到 `1.1.0`。
- `backup.json` 生成失败会让导出中止并报错，避免产出「看似完整」的残缺包。

**修复建议**

- 明确命名：`/storage/export` 是「媒体迁移包」，不是整站备份；
- 或在包里加入 `build_backup_payload()` 的完整 JSON（含 tags、post_css/js、settings 等），并提供一个导入端；
- 至少补齐 `posts.json` 的 `tags`、`cover_media_id`、`pinned_at`、`post_css`、`post_js`，并写 `manifest.json`（版本、导出时间、表清单、校验和）；
- 在 UI/README 中写清「整站备份请使用后台备份，不要用存储导出」。

### P2-5 删除媒体不删除 Telegram 消息

**位置**

- `server/app/media_store.py:218-232`：`delete_media()`
- `server/app/media_store.py:201-215`：`_cleanup_media_files()` 只处理本地文件、代理缓存、缩略图

**成因**

`delete_media()` 删除 `media_parts` 和 `media` 行后，只清理本地文件、`PROXY_CACHE_DIR` 与缩略图；没有调用 Telegram Bot API 删除 `tg_message_id`（以及每个分片的 `message_id`）。

**影响**

- 管理员在后台删除媒体后，Telegram 存储频道中的文件仍然存在，占用配额并保留内容；
- 评论图片 / 文章图片删除后，TG 频道可能长期保留用户上传的图片；
- 与「删除」语义不一致，存在隐私与存储成本问题。

**本次修复（已落地）**

- `media_store.delete_media()` 改为 `async`；删除数据库行前先收集 `tg_message_id` 与 `media_parts.message_id`，本地清理后调用 `TelegramClient.delete_message()` 逐个尽力删除。
- Telegram 删除失败只写 warning，不回滚本地删除；所有调用方（后台媒体删除、留言图片清理）已改为 `await`。

**修复建议**

- 在删除数据库行之前，按 `tg_message_id` / `media_parts.message_id` 逐个调用 `deleteMessage`；
- 失败时记录日志并进入重试队列，不要因为 TG 失败而阻止本地删除；
- 对分片媒体删除所有分片消息；
- UI 明确「Telegram 中的副本也会删除」。

### P2-6 `reset_admin_password.py` 以 root 写库，可能破坏服务写权限

**位置**

- `scripts/reset_admin_password.py:33-83`：factory reset
- `scripts/reset_admin_password.py:108-123`：普通重置
- `scripts/l-ui.sh:331`：`run_script ... --factory-reset`
- `scripts/l-ui.sh:355`：`cmd_password`
- `install.sh:1103-1114`：服务以 `User=myblog` 运行，数据目录归 `myblog`

**成因**

脚本要求 root（`l-ui` 也以 root 运行），直接 `db.init_db()` / `db.connect()` 写 SQLite。`db.connect()` 会执行 `PRAGMA journal_mode=WAL`，root 进程可能创建 **root 所有** 的 `blog.db-wal` / `blog.db-shm`；而 `data` 目录是 `myblog:myblog` 700。

即使现有 `blog.db` 本身仍是 `myblog` 所有，root 新建的 WAL/SHM 也可能让随后以 `myblog` 运行的 uvicorn 无法写 WAL，表现为登录、保存设置或评论 500。

**影响**

- 密码重置后服务可能进入「读得到、写不了」状态；
- 需要人工 `chown -R myblog:myblog data` 才能恢复；
- factory reset 曾把公开默认口令 `root/12345678` 写回，若管理员忘记立即改密，等于开放后台（本轮已移除）。

**本次修复（已落地部分）**

- 新增 `_fix_data_owner()`：脚本结束时把 `data/`、`data/blog.db` 及其 `-wal` / `-shm` 交还 `myblog:myblog`；找不到用户或非 root 运行时静默跳过，不影响重置结果。
- 数据库文件名按实际 `db.DB_PATH` 修正为 `blog.db*`。
- ~~仍保留 `root/12345678` 的 factory-reset 默认口令~~：本轮已改为一次性随机密码（P3-9）。

**修复建议**

- 脚本结束后统一 `chown myblog:myblog` 数据库、`-wal`、`-shm` 与 `data` 目录（或用 `sudo -u myblog` 执行）；
- 在脚本开头和结束都检查 `os.stat` 的 uid/gid；
- factory reset 强制要求交互确认（直接运行脚本时也确认），并输出醒目的「立即改密」提示；
- 更稳妥：通过应用的管理 API / 一个受 systemd 约束的 helper 重置，而不是 root 直接开库。

### P2-7 `uninstall.sh` 对 `MYBLOG_HOME` 不做校验就 `rm -rf`

**位置**

- `scripts/uninstall.sh:5`：`INSTALL_DIR="${MYBLOG_HOME:-/opt/myblog}"`
- `scripts/uninstall.sh:44-48`：`--purge` 时 `rm -rf "$INSTALL_DIR"`

**成因**

脚本以 root 运行，只判断 `EUID`，不校验路径：

- `MYBLOG_HOME=/` → 删除根目录；
- `MYBLOG_HOME=/opt` → 删除整个 `/opt`；
- `MYBLOG_HOME=/opt/myblog/..` → 删除父目录；
- 路径以 `-` 开头时 `rm` 还可能把它当选项（这里变量已加引号，仍建议 `--`）。

虽然这是本地 root 操作，但 `l-ui` 会从环境变量/配置调用它，误配置的破坏范围是整机。

**影响**

- 一条错误环境变量即可造成不可恢复的系统级数据删除；
- 比普通「卸载失败」严重得多，且没有二次路径校验。

**本次修复（已落地）**

- `INSTALL_DIR` 先用 `realpath -m` 规范化，拒绝 `/`、`/opt`、`/usr`、`/etc`、`/var`、`/root` 等系统目录。
- 要求目标至少存在 `server/app` 或 `config.json`，否则拒绝卸载，避免环境变量写错时误删无关目录。
- `rm -rf` 增加 `--`，交互确认前即完成校验。

**修复建议**

- 解析 `realpath` 后拒绝 `/`、`/opt`、`/usr`、`/etc` 等系统目录；
- 要求目标目录存在 `server/app` 或 `config.json`，且不是 `/`；
- `rm -rf -- "$INSTALL_DIR"`；
- 交互确认时显示**真实绝对路径**，`--yes` 也必须先做路径校验。

---

## 三、P3 详情

> 以下 P3 条目保留审查时的位置、成因与建议，用于追溯；**修复结果以第五章与风险总览状态列为准**，已修条目不再按「待修」理解。

> P3 以「位置 / 问题 / 影响 / 建议」简表呈现；不涉及远程未授权利用，但属于纵深防御或运维质量问题。

### P3-1 Xray 配置与日志权限（已修复）

- 位置：`server/app/xray.py:36-38`（`NODE`、`LOGFILE`）、`server/app/xray.py:863-870`（`NODE.write_text`）
- 问题：`data/xray/node.json` 与 `xray.log` 未显式 `chmod 600`；`config.json` 已设为 600，但节点元数据/日志仍可能被同机其他用户读取。
- 影响：节点地址、端口、传输/安全类型、运行日志泄露；不包含 UUID/密码（这些在 600 的 config 中）。
- 建议：`NODE`、`LOGFILE`、`PIDFILE` 创建后统一 `chmod 600`；日志轮转并限制大小。

### P3-2 自定义头像框 CSS 的作用域校验偏弱（已修复）

- 位置：`server/app/admin_core.py:330-352`、`server/app/public.py:366-381`、`server/app/main.py:1132-1134`
- 问题：只检查 `avatar-frame-host` 子串、花括号配平和 `</` / `@import`；`avatar-frame-host{...} body{display:none}` 这类「先写一条合法作用域规则，再追加全局规则」仍能通过。
- 影响：拥有 `settings` 的 `manager` 可影响整站样式（隐藏内容、伪造提示、覆盖布局），但无法执行 JS。
- 建议：用真正的 CSS 解析器校验每条选择器都必须以 `.avatar-frame-host...` 开头；或改为只允许 CSS 自定义属性 / 固定模板。

### P3-3 `post_js` 沙箱不是安全边界

- 位置：`server/static/blog/blog.js:937-963`、`server/app/admin_posts.py:78-90`
- 问题：`new Function(..., code)` 的沙箱只遮蔽了部分全局变量；`({}).constructor.constructor('return fetch(...)')()` 等仍可逃逸。服务端 `JS_FORBIDDEN` 是字符串黑名单，不能阻止变形。
- 影响：只有 `admin` 能写 `post_js`，所以不是「编辑员提权」；但管理员账号一旦被钓鱼/会话被盗，恶意 JS 可在所有访客浏览器执行，CSP 也没有 nonce/hash 约束。
- 建议：不要把该沙箱宣传为安全隔离；如要运行不受信 JS，使用 sandboxed iframe + `postMessage` + 独立 origin；或只允许白名单 DSL。

### P3-4 应用层安全头只覆盖后台，博客面依赖 Caddy / 导出配置（已修复）

- 位置：`server/app/main.py:191-230`（`AdminSecurityMiddleware` 只处理 `/admin*` 与 `/api/admin*`）
- 相关：`install.sh:1036-1060` 的 Caddyfile 确实给博客加了 `X-Frame-Options: SAMEORIGIN`、`nosniff`；`frontend_export.py:74-83` 也有 XFO。
- 问题：如果直接暴露 uvicorn、使用自定义反代、或只导出静态页而漏用 `_headers`，博客 HTML 没有应用层 CSP/XFO；`serve_spa()` 也不补这些头。
- 影响：点击劫持、MIME 嗅探等纵深防御缺失；默认 Caddy 部署可缓解。
- 建议：在应用层给博客 HTML 也加 `X-Content-Type-Options`、`Referrer-Policy`、`X-Frame-Options`（或 `frame-ancestors`），不要只依赖反代。

### P3-5 CSP 过宽（部分修复）

- 位置：`server/app/main.py:65-76`（后台 CSP：`script-src 'unsafe-inline'`）；`server/app/frontend_export.py:79-83`（`script-src ... 'unsafe-eval' https:`）
- 问题：后台 CSP 允许内联脚本；静态导出进一步允许任意 HTTPS 脚本与 `unsafe-eval`。
- 影响：一旦出现 HTML 注入，CSP 不能作为有效缓解；`https:` 放行使第三方脚本可被加载。
- 建议：后台改用 nonce/hash；静态导出至少去掉 `https:` 通配，保留确切的 Turnstile/统计域名；评估能否去掉 `unsafe-eval`（`post_js` 的设计需要重新考虑）。

### P3-6 公开媒体 ID 可枚举

- 位置：`server/app/public.py:189-220`
- 问题：`GET /media/{id}` 对公开文章/相册/留言媒体不做额外授权，ID 为自增整数；评论图片也公开。
- 影响：未公开文章的媒体、已删除文章的残留媒体，若 ID 被猜到可直接访问；这是「按 ID 公开」的设计取舍，不是越权读取数据库。
- 建议：对非公开用途的媒体使用不可猜测 token 或签名 URL；至少不要让草稿/后台媒体走公开路径。

### P3-7 删除媒体不清理业务表引用（已修复）

- 位置：`server/app/media_store.py:218-232`（只清 `posts.cover_media_id`）
- 问题：`comments.images`、`album_photos` 等仍可能保留已删除的 media id；前端靠 `_valid_image_ids` 过滤，但数据库层没有外键级联。
- 影响：悬空引用、统计偏差、后台列表出现「图片不存在」。
- 建议：删除前扫描并清理引用，或加 `ON DELETE SET NULL/CASCADE` 的外键（SQLite 已开 `foreign_keys=ON`）。

### P3-8 安装器下载无校验，进度页无鉴权（部分修复）

- 位置：`install.sh:485-665`（进度页 `0.0.0.0:PORT`，`/log` 无鉴权）；`install.sh:782-803`（Caddy 二进制下载）；`install.sh:928-940`（源码 tarball 下载）
- 问题：Caddy / tarball 只走 HTTPS，不校验 checksum/签名；安装期间进度页对公网开放，`/log` 和 `/status.json` 可匿名读取，暴露域名、公网 IP、安装日志与失败信息。
- 影响：供应链中间人（HTTPS 之外的镜像/代理）可替换二进制；安装窗口泄露基础设施信息。
- 建议：对 Caddy / tarball 发布 SHA-256 并校验；进度页只绑定 `127.0.0.1` 或加一次性 token；`/log` 至少要求 token。

### P3-9 密码重置的 argv 明文与公开默认口令（已修复）

- 位置：`scripts/reset_admin_password.py:6,90-95`（`argv` 直接取密码）；`:18-19`（`root/12345678`）；`scripts/l-ui.sh:321-338`
- 问题：`sudo python3 reset_admin_password.py user 'password'` 会把密码暴露在 shell history / `ps`；factory reset 写公开默认口令，依赖管理员立即改密。
- 影响：同机其他用户可读到密码；忘记改密则后台公开。
- 建议：只支持 `getpass`；factory reset 强制交互确认并首次登录强制改密；`l-ui` 输出不要回显密码。

### P3-10 Geo 回退使用明文 HTTP（已修复）

- 位置：`server/app/geo.py:64,92`
- 问题：首选 `ipapi.co`（HTTPS），失败回退 `http://ip-api.com`。
- 影响：访客 IP 与查询内容在明文链路上可见；中间人可污染地理/机房判断，影响自动封禁。
- 建议：只保留 HTTPS 提供方；或使用本地 GeoIP 库；失败时保持未知，不要降级到 HTTP。

### P3-11 `setup_done` 与 `admin_users` 双数据源（已修复）

- 位置：`server/app/admin_core.py:150-163`、`server/app/common.py:153-154`
- 问题：管理员插入与 `setup_done` 写入分两个事务；若第二步失败，账号已存在但状态仍显示「未初始化」，前端停在初始化页，再提交 setup 会 409。
- 影响：首次安装可能卡住，需要手工写 settings。
- 本轮已做：管理员插入与 `setup_done` 改为同一事务（见 P1-1）。仍建议状态查询在 settings 缺失时回退到 `admin_users` 是否存在。

### P3-12 Passkey 请求上下文可被 forwarded 头影响（已修复）

- 位置：`server/app/passkeys.py:44-57`
- 问题：Origin 不匹配时，回退到 `X-Forwarded-Proto` + Host 构造 RP ID / origin；若应用直接暴露或反代未清洗该头，期望 origin 可被影响。
- 影响：WebAuthn 校验上下文不稳定；正常 Caddy 部署会覆盖该头，风险较低。
- 建议：只信任配置的 `site_config` 域名与 `https`；不要从请求头推导 RP ID；严格校验 `Origin`。

### P3-13 Turnstile 未配置时 fail-open（已修复）

- 位置：`server/app/turnstile.py` 配置与中间件分支
- 问题：未配置 site key / secret 时，入口验证按项目惯例放行。
- 影响：开启「入口人机验证」但忘配密钥时，实际没有防护；管理员可能误以为已开启。
- 建议：后台显式显示「未生效」；或开启后未配置密钥直接拒绝启动/保存，而不是静默 fail-open。

### P3-14 读文章写 `view_count`；首页多查询（部分修复）

- 位置：`server/app/public.py:623-630`（每次 GET 都 `UPDATE posts SET view_count=view_count+1`）；`server/app/main.py:1085-1145`（首页一次请求多次 settings/community 查询）
- 问题：热门文章每个 GET 都产生一次写事务，WAL 写放大；首页渲染作者资料、公告、广告、友链、相册等多个查询。
- 影响：高并发读被写放大拖慢；SQLite 写锁竞争。
- 建议：访问计数异步批量落库（如内存聚合 10 秒一次）；首页对公共配置做短 TTL 缓存。

### P3-15 相册全表 COUNT；迁移取消粒度（已修复）

- 位置：`server/app/community.py:608-610`（`SELECT COUNT(*) FROM album_photos`）；`server/app/admin_storage.py:49-55`（取消只置 `cancel_requested`）
- 问题：相册上传前做全表计数；迁移取消只在循环检查点生效，TG 下载中的单步不能中断。
- 影响：大相册上传变慢；用户点取消后仍可能等待一个分片下载完成。
- 建议：用维护计数或 `LIMIT` 判断；在下载分片之间检查取消标志，并给单步超时。

### P3-16 `viewer` 可读草稿正文与自定义 JS（已修复）

- 位置：`server/app/admin_posts.py:302-340`
- 问题：`GET /posts` 与 `GET /posts/{id}` 只要求 `require_admin`（任何登录账号）；`viewer` 无 `content` 能力，但仍可列全部草稿并读取 `content_md`、`post_css`、`post_js`。
- 影响：只读账号能看到未发布内容；若草稿含敏感信息，超出「只读已发布」的预期。
- 建议：草稿列表/详情要求 `content` 能力，或对 `viewer` 只返回已发布字段；把「只读」定义写进权限矩阵。

### P3-17 后台 DOM 访问缺 `?.`（已修复）

- 位置：`server/static/admin/admin.js:1043,6260`
- 问题：对可能不存在的节点直接取属性/调用方法。
- 影响：旧缓存 HTML 或局部渲染失败时，后台 JS 抛错白屏。
- 建议：统一 `?.` / 空值兜底，并在启动时给出可见错误。

### P3-18 后台清理循环 / Xray 自启失败静默（已修复）

- 位置：`server/app/main.py:972-982`、`server/app/main.py:871`
- 问题：`_prune_loop()` 的异常被 `pass`；`xray.autostart` 在线程里失败也没有日志。
- 影响：日志/会话不清理、Xray 未启动都难以发现。
- 建议：至少 `logging.warning` 记录一次；健康页展示最近一次清理/自启结果。

### P3-19 短链解析错误回显 httpx 文本（已修复）

- 位置：`server/app/admin_posts.py:256-299`
- 问题：`resolve_video` 失败时把 `httpx` 异常文本拼进 `detail` 返回。
- 影响：可能回显内部网络错误、目标站响应片段；仅管理员可见。
- 建议：只返回稳定错误码/「解析失败」，详细原因写服务日志。

---

## 四、工具审计附录

### 4.1 已执行的检查

| 检查 | 命令 | 结果 |
| --- | --- | --- |
| Python 语法 | `python3 -m compileall -q server/app scripts` | 通过，无输出 |
| JavaScript 语法 | 对 `server/static/**/*.js`（含 `avatar-frame.js`）逐个 `node --check` | 全部通过 |
| Shell 语法 | `bash -n install.sh scripts/*.sh` | 全部通过 |
| 空白/补丁格式 | `git diff --check` | 通过 |
| Python 静态扫描 | `bandit -r server/app -f json -o /tmp/bandit.json` | 66 条，需人工分级 |
| 依赖漏洞 | `pip-audit -r server/requirements.txt` | 仅报告 `pillow 12.3.0`；当前约束 `pillow<13` |

### 4.2 Bandit 结果解释

`bandit` 共 66 条，**不能直接当缺陷数**：

- **4 条 HIGH**：
  - `admin_site.py:238` 的 `verify=False`：用于证书探测，不携带凭据、不用于业务请求；
  - `main.py:1154`、`thumbs.py:49,100` 的 SHA-1：只用于缓存版本号 / 缩略图文件名，不是密码或签名。
- **大量 MEDIUM 为 B608（SQL 字符串拼接）**：逐条复核后均为常量片段拼接，用户输入走 `?` 占位符；详见第六章。
- **B310（urllib）**：`geo.py` 的 HTTP 回退曾是真实隐私降级；本轮已删除，仅保留 HTTPS 的 `ipapi.co`。
- **B104（绑定 0.0.0.0）**：`install.sh` 的安装进度页，已单列 P3-8；应用本身绑定 `127.0.0.1`。

### 4.3 依赖面

`server/requirements.txt` 只有 7 个直接依赖：`fastapi`、`uvicorn[standard]`、`httpx`、`python-multipart`、`webauthn<4`、`socksio`、`pillow<13`。当前扫描未发现可直接利用的高危漏洞；`pillow<13` 允许安装较旧版本，建议固定到已审计的精确版本并定期跑 `pip-audit`。

### 4.4 动态验证说明

- **修复前**：隔离数据目录 + 并发 `POST /api/admin/setup`，两个不同用户名均可创建 `role='admin'`（P1-1）；
- **修复后**：同一并发脚本（`alice` / `bob`）得到 `200` + `409`，`admin_users` 只有一行，`settings.setup_done = 1`；
- `SharedWindow` 在临时库上验证 `hit` 累计、`count` 与 `clear`；`comment_quota` 预占/退还后余额归零；`_export_entries()` 产出 `posts.json`、`backup.json`、`manifest.json`、`media-index.json`，且 `backup.json` 含 settings/posts/media/comments 等键；
- 本轮新增修复的最小复现：同一 IP 两次 GET 文章 `view_count` 只 +1；viewer 列表只返回已发布、草稿详情 404；Turnstile 开启但缺 key 时 `/api/posts` 返回 503；删除媒体后 `comments.images=[]`、`album_photos` 引用归零；Passkey 在 `X-Forwarded-Proto: http` + HTTPS 配置下仍返回 `https://`；状态页无 token 403、带 token 200；`reset_admin_password.py --factory-reset` 输出随机密码且 argv 密码被拒。
- 限流、留言、媒体、备份的完整浏览器 E2E 未做，仍以静态调用链 + 最小复现为主；
- 本报告不把「扫描器无告警」当作安全证明，所有结论均以代码路径和最小复现为准。

---

## 五、修复状态与后续优先级

### 5.1 已修复（P1 / P2）

1. **P1-1**：`BEGIN IMMEDIATE` 单事务完成「重查 + 插入管理员 + 写 `setup_done`」，并发回归通过。
2. **P2-1**：留言图片单次总量 + 每日全站 / 每 IP 字节配额，预占 / 退还与失败清理；新增磁盘低水位（默认 512 MB）与孤儿评论图片清理。
3. **P2-2**：登录 / 留言 / Passkey begin / Turnstile 接口挑战 / 自动封禁预筛选全部改用 SQLite `SharedWindow`，多 worker 共享计数。
4. **P2-3**：Xray 安装 / 更新 / 卸载收回 `admin`（`accounts`），`manager` UI 不再显示入口。
5. **P2-4**：导出包补 `tags` / 封面 / `pinned_at` / `post_css` / `post_js`，新增 `backup.json` 与 `manifest.json`。
6. **P2-5**：删除媒体时异步删除 Telegram 主消息与分片，失败只记日志。
7. **P2-6**：重置脚本结束后把 `data/` 与 `blog.db*` 交还 `myblog`；默认口令与 argv 明文问题一并移除（见 P3-9）。
8. **P2-7**：卸载脚本 `realpath` + 系统目录黑名单 + 目标特征校验 + `rm -rf --`。

### 5.2 本轮 P3 修复明细

| ID | 修复内容 |
| --- | --- |
| P3-1 | `xray.py` 新增 `_prepare_root()` / `_private()`：`data/xray` 700，`node.json`、`xray.log`、PID 文件 600；所有写入路径都调用。 |
| P3-2 | 新增 `common.css_scope_ok()`：逐条顶层选择器必须以 `.avatar-frame-host` 开头，禁止嵌套规则与非 `my-frame-*` 的 at-rule；服务端保存 / 渲染共用；前端 `avatar-frame.js` 同步实现。 |
| P3-4 | 新增 `BlogSecurityMiddleware` 与 `BLOG_CSP`：博客 HTML 补 CSP、X-Frame-Options、nosniff、Referrer-Policy、Permissions-Policy；后台逻辑不变。 |
| P3-5 | 静态导出 `_headers` 去掉任意 `https:` 脚本，只放行本站与 Turnstile；`unsafe-inline` / `unsafe-eval` 因首屏内联脚本和 `post_js` 仍保留。 |
| P3-7 | `delete_media()` 删除前清理 `posts.cover_media_id`、`comments.images`、`album_photos`；后台清理循环增加超过 1 小时的孤儿评论图片清理。 |
| P3-8 | 进度页所有路径（含 `/status.json`、`/log`）要求一次性 token（`MYBLOG_STATUS_TOKEN` 可固定）；Caddy 下载校验官方 checksums / `CADDY_SHA256`；源码包支持 `REPO_SHA256`。无法取得 checksum 时显式告警后继续（见 5.3）。 |
| P3-9 | 移除 argv 密码入口；`--factory-reset` 改为 `secrets.token_urlsafe(18)` 一次性密码并只显示一次；README / `l-ui` 文案同步。 |
| P3-10 | 删除 `http://ip-api.com` 回退与相关代码；`ipapi.co`（HTTPS）失败即未知，不再明文出境。 |
| P3-11 | `setup_done()` 以 settings 为主，缺失时回退查询 `admin_users` 是否存在，避免初始化页永久卡住。 |
| P3-12 | `passkeys.request_context()` 不再读取 `X-Forwarded-Proto`；非本机 Host 按 `CONFIG["https"]` 决定协议；Origin 仍优先且必须与 Host 主机名一致。 |
| P3-13 | Turnstile 开启但缺 Site/Secret Key 时：入口 / API 返回 503，留言返回 503，后台登录阈值后 fail-closed；不再静默跳过。 |
| P3-14 | 阅读计数按 `文章 ID + 客户端 IP` 做 6 小时进程内去重；首页通过 `get_home_boot_data()` 一次批量读取设置、复用数据库连接，但友链 / 相册 / 媒体校验仍有多条 SELECT。 |
| P3-15 | 迁移取消在 TG→本地分片循环中逐片检查，并新增 `_Cancelled` 以立即结束任务；相册上限改用 `LIMIT 1 OFFSET ALBUM_MAX` 探测，不再全表 `COUNT(*)`。 |
| P3-16 | `viewer` 调用文章列表时强制 `status=published`；读取非已发布文章返回 404，草稿正文 / `post_js` 不再暴露。 |
| P3-17 | `admin.js` 两处顶层 DOM 访问改为 `?.addEventListener`，节点缺失时不再抛异常导致后续脚本中断。 |
| P3-18 | `_prune_loop`、Xray 自启、被拦访客日志写入失败均改为 `logging.exception` / `warning`，不再 `pass`。 |
| P3-19 | 短链解析失败只返回稳定提示，httpx 文本只进服务端日志。 |

### 5.3 保留现状 / 部分修复

- **P3-3（`post_js` 沙箱）**：`new Function` 不是安全边界，但只有拥有 `content` 能力的管理员能写文章 JS；要彻底隔离需把文章渲染放进独立 iframe / 子域，属于产品架构调整，本轮不改，报告保留说明。
- **P3-6（媒体 ID 可枚举）**：`/media/{id}` 是公开文章、相册、留言图片的稳定 URL；改成签名 URL 需要同时改前台、导出、RSS、广告与旧链接，属于兼容性取舍，本轮保留。
- **P3-14（首页查询）**：阅读计数已去重；首页现在批量读取设置、复用单一 SQLite 连接，减少重复连接与设置查询；友链、相册和媒体校验仍使用多条 SELECT，保留为低优先级性能优化。
- **P3-5**：博客首屏 `index.html` 有内联脚本，文章 `post_js` 依赖 `unsafe-eval`；本轮先移除「任意 https 脚本」，没有强行禁用 `unsafe-inline` 以免白屏。
- **P3-8**：源码包默认地址是随 `main` 变化的 tarball，仓库未发布固定 checksum，因此默认只能告警；自定义源可设置 `REPO_SHA256` 强制校验。

### 5.4 仍建议后续处理

1. 把 `post_js` 渲染迁移到隔离 iframe / 独立源，再移除 `unsafe-eval`；
2. 为公开媒体设计签名 URL 或随机 public_id（需兼容导出与旧链接）；
3. 相册计数改维护列 / 触发器，彻底去掉全表 `COUNT(*)`；
4. 将本轮最小复现脚本纳入 CI（阅读去重、viewer 草稿、Turnstile fail-closed、媒体引用清理、Passkey Origin、状态页 token）。

---

## 六、已排除的误报 / 复核结论

以下问题在上一轮或本轮初筛中出现过，但经代码复核**不成立**，不应再作为缺陷提交：

1. **SQL 注入（B608）不成立**：`admin_posts.py:534`、`admin_sec.py:115/393`、`comments.py:343/382/428`、`db.py:264/359/371-390/650-651` 等 f-string 只拼接常量列名/占位符；所有用户值走 `?`。`admin_list_comments`、`list_media` 的 LIKE 还做了 `ESCAPE '\'` 转义。
2. **FTS 注入不成立**：`db.fts_search` 在 `use_fts` 分支把 `"` 双写后构造短语，LIKE 分支转义 `%/_/\`；FTS 报错时递归回退 LIKE 且带 `_force_like=True`，不会死循环。
3. **CORS 短路响应缺头不成立**：Starlette 的 `add_middleware` 是后加先包，`CorsMiddleware` 最后添加，实际在**最外层**；`SiteGuard` 等内层返回的 403/503 仍会经过它的 `send_wrapper`。真正需要注意的是它只处理 `/api/*` 且排除 `/api/admin`，这是设计。
4. **会话 IDOR 不成立**：`admin_sec.list_sessions` 用 `WHERE user_id = ?` 只列当前账号；`revoke_session` 校验 `row["user_id"] == user["id"]`；viewer 不能枚举或踢其他管理员。
5. **健康页重复扫目录不成立**：`admin_health.build_health()` 已用 `asyncio.to_thread`，cache/media/backup 各扫描一次后复用；此前 C-12 已修复。
6. **`limits.py` 无界增长不成立**：`SlidingWindow` 有 `max_keys` + `max_events`，`hit()` 先 prune 再 append；`max_events` 大于后台最大限流值 100，不会「永远达不到阈值」。
7. **`post_css` 作用域逃逸不成立**：`_clean_post_css` 做 `css_brace_scan` 全量配平，前置 `}` 会被拒绝；`blog.js` 用 `#readerBody { ... }` 做 CSS 嵌套，`</style` 也被服务端拒绝。**注意**：自定义头像框 CSS 是另一套逻辑，作用域校验确实偏弱（P3-2）。
8. **`client_ip` 任意伪造 XFF 不成立**：`client_ip_from_parts` 只在 peer 是回环地址或 Cloudflare 网段时才使用 XFF/CF 头，普通直连客户端伪造的 XFF 不生效；`ipv4_mapped` 已归一。
9. **Caddyfile 注入不成立**：`build_caddyfile` 的域名经 `clean_host` + `HOST_RE`，端口经 `_as_int`；`site_config.validate_host` 拒绝非法主机。安装脚本的 `LE_EMAIL` 仍是 root 环境变量直插，属 P3 运维问题，不是远程注入。
10. **`/site/test` SSRF 已修复（C-13）**：`_public_host_check` 对全部解析地址做 `is_global` 校验，且 `follow_redirects=False`；不要再按旧版本报告。
11. **`admin_login_log` 无限增长不成立**：`_audit_login` 每次写后保留最近 500 条；不会无限膨胀。
12. **后台 CSP 缺失不成立（后台面）**：`AdminSecurityMiddleware` 对 `/admin*` 的 `text/html` 响应加 `ADMIN_CSP`、`X-Frame-Options: DENY`、`nosniff`；缺失的是博客面（P3-4）。
13. **`render_blog_index` 存储型 XSS 不成立**：标题、简介、公告、性别、头像、ICP 均经 `_html.escape`；`frame_css` 经 `_safe_frame_css` 拒绝 `</`；`boot_json` 转义 `</`。
14. **`media_proxy` 路径穿越不成立**：本地路径经 `safe_local_media_path`；媒体 ID 经 `safe_row_id`；`/media/../../` 不会落盘到数据目录外。

---

## 七、与 `AUDIT.md` 的关系

- `AUDIT.md`：基线 `5298976`，记录 14 个已修复缺陷（C-01～C-14），包括备份 20MB 限制、部分更新清空正文、Passkey begin 无限制、存储迁移卡 running、`/site/test` SSRF、健康页扫盘等。
- 本报告：基线 `dfcc3ef`，列出审查发现并标注修复状态；C-01～C-14 已逐项避开，不复报。
- 两轮结论一致的部分：SQL 注入、路径穿越、存储型 XSS、认证绕过均未发现；差异在于本报告把「初始化竞态」「匿名留言磁盘配额」「跨进程限流」「Xray 权限边界」「导出完整性」列为新的重点。

---

## 八、审查边界

- 本报告不覆盖第三方依赖自身的 0day、Caddy / Cloudflare 平台配置错误、VPS 系统层加固、DNS 劫持等外部因素；
- 未做持续 fuzzing、浏览器自动化全量回归、Telegram / Cloudflare 真实账号联调；
- P1-1 的并发复现依赖「首次初始化前」和真实并发；本轮已用两个线程同时 setup 回归（一个 200、一个 409、`admin_users` 只有一行），建议把该脚本纳入 CI。

### 2026-12-09 分支复核补充（PR #92 合并后）

本次基于当前代码重新执行全量 Python / JS / Shell 语法检查、`bandit -r server/app -f json`、`pip-audit -r server/requirements.txt`，并复核 Bandit 告警调用点及其数据流。语法检查与 `git diff --check` 通过；依赖审计结果为 `No known vulnerabilities found`。Bandit 有多条启发式告警，但逐项复核后未确认新的可利用 SQL 注入或命令注入：动态 SQL 的标识符/排序片段来自代码内白名单或固定语句，外部值均使用 SQLite 参数绑定；Xray 子进程参数使用参数数组而非 shell，并调用固定本地二进制。

- **B501 `admin_site.py` 的 TLS 校验关闭**：`_check_through_caddy()` 只请求固定的 `127.0.0.1` 和已校验端口，固定 `/healthz` 路径，不跟随重定向，仅在管理员主动触发站点连通性自检时使用。该连接用于检查本机 Caddy 的路由；`internal` / `origin` 模式确实可能使用系统不信任的证书。它不会改变浏览器、业务 HTTP 客户端或公网探测的证书校验，也没有可由请求参数控制的目标地址。判为此受限自检场景的静态告警，不更改为会破坏证书模式兼容性的校验方式。
- **B324 SHA-1**：相关用法只生成媒体缩略图缓存键或 favicon URL 缓存版本，不作身份认证、签名或安全完整性校验；不是弱密码学用于安全决策。
- **B608 动态 SQL**：告警需逐点阅读；当前构造处动态部分为受控列名/字段白名单、数量受限制的占位符列表或固定 SQL 片段，不接受原样拼入 SQL 的用户表达式。
- 本轮没有发现新的、明确可复现且无需改变产品设计的安全缺陷；保留报告中已明确的文章自定义 JS、公开媒体 URL 和安装器远程分发等兼容性/设计取舍，不将其标成已经隔离或消除。
