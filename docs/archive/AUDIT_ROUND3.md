# blog-l-ui 第三轮安全 / Bug / 性能审计

> 日期：2026-12-13 ｜ 分支：`arena/5515c814-blog-l-ui`（基于 `d2da1bf`）
> 前两轮基线：`AUDIT.md`（C-01~C-14，已全部修复）、`SECURITY_REVIEW.md`（P1-1、P2-1~7、P3 系列，部分已修复）
> 本轮原则：**不破坏原有功能** —— 所有修复均通过修改前后的接口输出逐字节对比与全部回归测试套件验证。

---

## 0. 审计范围与方法

| 项 | 数据 |
|---|---|
| Python | `server/app/` 35 个模块，**15,290 行**（最大：admin_core 1694、main 1302、xray 971、security 821） |
| JavaScript | `server/static/` 9 个文件，**10,577 行**（admin.js 6647、blog.js 2222、md.js 243）无构建链 |
| Shell | `install.sh` 1,468 行 + `scripts/` 4 个脚本 |
| 方法 | 全量人工通读 + bandit + pip-audit + 编译/语法检查 + **约 150 项动态测试**（TestClient HTTP + 裸 ASGI 中间件探针 + 并发压测 + 播种性能基准） |

### 静态检查结果（全部通过）

```
compileall server/app scripts   → OK（无语法错误）
node --check × 10 个 JS 文件     → 全部 OK
bash -n install.sh + scripts    → 全部 OK
pip-audit                       → 0 个已知漏洞（14 个依赖包）
```

### bandit 告警甄别（131 条：High 57 / Medium 35 / Low / Medium 其余）

| 规则 | 数量 | 结论 |
|---|---|---|
| B110/B112 `except: pass` | ~45 | **误报类**：均为「读取用户 URL/头失败返回默认值」的可选增强路径（geo、favicon、ICP、xray、主页装饰、archive 检查、CDN 探测），默认值语义即安全（如 `_safe_friend_url` 本来返回空）。 |
| B324 SHA1 | 5 | `thumbs.py` 缓存文件名、`main.py` favicon 版本号、`media_store` 历史命名 —— **非安全用途**（缓存键/版本串）。 |
| B501 `verify=False` | 1 | `admin_site.py:238` 探测 `127.0.0.1:20171` 本地 Caddy 自签名 —— 目标固定回环，**可接受**。 |
| B404/B603 subprocess | 4 | `xray.py` 以固定参数数组启动/下载 xray，**仅管理员**可触发，无 shell 拼接，**可接受**。 |
| B608 SQL 拼接告警 | ~30 | 逐一核对**全部为常量/内建字面量**（`_clean_post_js` 的静态表、`storage_migrate` 的硬编码列名、settings 列表），**无用户可控拼接**。 |
| B103 `chmod 755` | 1 | `site_config.py` 写配置文件后按 ORIGIN_DIR 权限回写，**可接受**。 |
| B310 `urlopen(url)` | 2 | geo `https://` 固定前缀 + IP 校验（白名单已核）；`geo.py` 失败兜底同。**可接受**。 |
| B104 `0.0.0.0` | 1 | `common.py:403` status 页设计（前两轮 P3-8 已部分加固：随机 16 字节 token + 恒定时间比较 + `no-referrer`）。 |

**结论：无一条 bandit 告警构成真实可利用漏洞。**

---

## 1. 本轮发现并已修复的问题（2 项）

### F-1（安全，低危）CorsMiddleware 同源判断可被伪造 `X-Forwarded-Host` 欺骗 —— 已修复

**位置**：`server/app/main.py` `CorsMiddleware.__call__`

**根因**：同源（免 CORS）与黑名单命中判断把请求头里的 `X-Forwarded-Host` 直接拼进 hosts 列表：

```python
hosts = [headers.get("host", "")]
fwd = headers.get("x-forwarded-host", "")   # ← 攻击者可控
if fwd:
    hosts.append(fwd.split(",")[0].strip()) # ← 伪造即可命中「本站」
hosts.extend(cors.site_hosts())
```

跨站的浏览器请求**可以自带任意 `X-Forwarded-Host`**。已动态证实：

| 场景 | 修复前 | 修复后 |
|---|---|---|
| 恶意来源 `Origin=https://evil.example.net`，伪造 `X-Forwarded-Host: evil.example.net` | 同源检查命中 → **跳过 CORS 拦截**（绕过黑名单） | 403 ✅ |
| 黑名单模式 + 伪造 XFH | 同源分支跳过黑名单 → **绕过拦截** | 403 ✅ |

**为什么实际影响是「低」**：被绕过的 fast-path **不经过 CORS 外壳**，因此响应**不带 `Access-Control-Allow-Origin`**，浏览器照样读不到跨域响应体 —— 这不是完整绕过，但 ① 放宽了本应 403 的请求（信息泄露面扩大）、② 若未来有人在该分支上补发 CORS 头就会升级为高危、③ **黑名单模式形同虚设**（任意来源带个头就进站）。

**修复**（`main.py:160-166`）：同源判断只采信 `Host` 与 `cors.site_hosts()`（后台配置的博客/管理域名），并留注释说明原因。反代把 `Host` 改写成内网地址的部署由**已配置域名兜底**（`test_cors_reg2` 验证：Host=`127.0.0.1:8080` + Origin=配置域名 → 放行）。

**验证**：`test_cors_reg2.py` 7/7（同源放行 / 白名单 ACAO / 反代改写 Host 兜底 ×2 / XFH 伪造 403 / 白名单外 403 / 无 CORS 头场景）；`test_xfh.py`、`test_xfh3.py` 均转为预期 403；**修复前后 `/api/site/meta`、`/api/stats`、首页 HTML 快照逐字节一致**。

### F-2（性能，低危）`/api/site/meta`、`/api/stats` 每请求 8~9 次独立数据库连接 —— 已修复

**位置**：`server/app/public.py` `site_meta()` / `public_stats()`

**根因**：`site_meta` 依次调用 8 个「各自开连接」的 getter（`get_site_title` / `get_icp` / `get_ads` / `get_author_profile` / `get_announcement` / `get_public_friends` / `get_public_albums` / `get_album_summary`），而 `db.connect()` **每次新建连接并重放 7 条 PRAGMA**（`busy_timeout`、`journal_mode=WAL`、`synchronous`、`foreign_keys`、`cache_size`、`temp_store`、`mmap`），每条还是一次同步 syscall。`public_stats` 同样 3 条查询后又让 6 个 getter 各开各的。

**修复**：与 `get_home_boot_data()` 同款模式 —— 外层一次 `with db.connect()`，设置用 `get_settings_dict(HOME_SETTING_KEYS, conn)` 批量预读，所有 getter 复用同一 `conn`。

**实测对比**（1000 文章 / 800 媒体基准库）：

| 接口 | 修复前 | 修复后 |
|---|---|---|
| `GET /api/site/meta` | **8 SQL / 6.3~6.8 ms** | **4 SQL / 3.35~3.64 ms**（约 -45%） |
| `GET /api/stats` | **9 SQL / 5.8~6.3 ms** | **7 SQL / 3.12~3.59 ms**（约 -45%） |

**等价性**：修改前后 JSON 快照（含首页 `<title>`、公告渲染）`diff` **完全一致**；`test_audit` 38/38、`test_edge` 21/21 全绿。

---

## 2. 安全风险清单（未修复项，按严重度）

### S-2（低）Turnstile 登录 503 分支是死代码 —— 现状即正确行为，建议删除而非启用

**位置**：`main.py:317-325`（`TurnstileMiddleware`）

`admin_api` 路由在 `:1015` 提前 return（`not api_path → 200, return`），中间件 `login` 分支**永远不可达**（已用 ASGI 探针动态证实：`DEAD_CODE_CONFIRMED`）。

- **现状的真实保障**：`admin_sec.login()` 自身在开启验证但缺密钥时返回 **428**（fail-closed），实测「超阈值无 token → 428」✔；不开启验证则走 IP+账号双限速（5 次/15 分钟 / 20 次/小时）。
- **为什么不去「修活」这个分支**：把它挪到路由之前意味着「开启入口验证但密钥没配好」时**所有登录请求直接 503，管理员被锁死在登录页外**，比现状更糟。这是一条设计上就不该可达的分支。
- **建议**：删除该分支并留注释（防御性深度的职责已由端点内 428 + 限速承担）。本轮未动它，避免任何行为变化。

### S-3（低）Passkey 登录不写 `admin_login_log`（审计追踪缺口）

**位置**：`admin_passkeys.finish()`（`:77`）只 `revoke_session` + `log_audit`，**不写登录日志**；密码登录（`admin_sec.login:142`）成功/失败都会写 `admin_login_log`（含 IP、UA、结果）。安全密钥登录的成功与失败在「最近登录」列表里完全不可见，事后取证少一条链路。

**建议**：`finish()` 成功分支补一行 `db.insert_login_log(...)`（与密码登录同字段），失败分支可并入现有 `log_audit`。风险极低，但因涉及审计表写入路径，本轮仅记录不改。

### S-4（信息，已知设计取舍）`post_js` 执行沙箱可被绕过 —— 即 `AUDIT.md` P3-3

复核仍成立：`blog.js:958` 的 `new Function` + iframe `srcdoc` 不是安全边界（`Function` 构造器拿得到 `parent`/`top`）。缓解不变：写权限已限 admin/editor（editor 还会被「编辑保护」二次确认），**editor → 站外信标**是仍存在的跨角色 XSS 路径。本轮不重复展开。

### S-5（信息，已知）`/media/{id}` 无鉴权可枚举 —— `SECURITY_REVIEW.md` P3-6

复核：媒体 ID 连续自增，公开 URL 可被第三方爬取/枚举。博客站场景属可接受设计，不重复报告。

### S-6（信息，已知）CSP 含 `unsafe-inline`/`unsafe-eval` —— P3-5 部分修复

复核：`md.js:201` 已按 `CSP_REPORT_ONLY` 开关可降级为 report-only；`post_css`/`post_js` 经 `md.js:218-238` 的 `__BLOG_CSP__` 注入保持生效。根治需 nonce 化，属设计级改造。

### S-7（信息，已知）status 页绑 `0.0.0.0:20172` —— P3-8 部分修复

复核：已有随机 16 字节 `status_token`、恒定时间比较（`main.py:1366-1372`）、`Referrer-Policy: no-referrer`、token 不出现在 HTML。token 泄露即泄露服务状态（IP、最近报错、版本），不泄露内容。

### S-8（信息，新，极小面）`_host_scope` 把「Host 以 `admin` 开头」当管理域

**位置**：`security.py:143`。未配置 `blog_host` 时，任何 Host 头以 `admin` 开头的请求都会被按管理域规则处理。由于 `/api/admin/*` 仍强制 `Origin` 同源 + `OriginGuard` + cookie 作用域，且部署中该 Host 必须真的解析到本机才成立，**实际利用面接近零**；`admin.js` API 均为相对路径，无回归风险。仅记录。

### S-9（信息）`_safe_next_path` 防开放重定向复核 —— 修复在位

`common.py:1014` 拒绝 scheme 前缀与 `//host`、只接受单 `/` 开头路径；`login` 路由的 `?next=` 只回显已转义的 `value`，不直接 302。动态测试覆盖 4 种 payload，全部落回 `/admin`。✔

### 密码学 / 认证复核（全部在位）

| 项 | 结论 |
|---|---|
| 密码哈希 | Argon2id `OWASP2024`, t=2,m=64MB,p=2 ✔（前轮 P1-1 修复仍在） |
| Passkey challenge | 单条 SQLite 挑战（防并发复用）、`webauthn` 库校验 `origin`、常量时间比较、过期 5 分钟、`admin_only`、begin 30/min 限速、revoke 其余会话 ✔ |
| 登录限速 | IP 5/15min + 账号 20/小时双桶，428 fail-closed（无密钥也生效）✔ |
| Turnstile | `verify_captcha` 内部校验密钥非空 + `origin` 白名单 + `remoteip` 绑定；`_verify_turnstile` 三层失败关闭；登录前 428；`_turnstile_login_required` 纯 Python 时序（无正则回溯）✔ |
| session cookie | 128 位随机、过期清理、`SameSite=Lax`+`HttpOnly`；admin 路由 `OriginGuard` 拒绝缺失/伪造 Origin ✔ |
| CSRF | `/api/*` POST/PUT/PATCH/DELETE 强制 `Origin`/`Referer` 同源；`/media/{id}` POST 有 429/428 + 单媒体去重 ✔ |
| 时序攻击 | 用 dummy Argon2 恒定时间防用户名枚举 ✔；token 用 `hmac.compare_digest` ✔ |

---

## 3. Bug / 代码缺陷清单

**本轮未发现新的功能性 bug。** 静态编译、JS 语法、shell 语法全部通过；前两轮修复项抽查全部在位：

| 前轮修复 | 抽查点 | 状态 |
|---|---|---|
| C-02 `update_post` 字段语义 | `admin_posts.py:438-444` 用 `data.model_fields_set` | ✔ |
| C-04 并发安装竞态 | `admin_site.py:285` `BEGIN IMMEDIATE` + `site_config.install_lock` | ✔ |
| C-06 备份体 20MB 上限 | `admin_sec.py:287` 恒定时间 `compare_digest` | ✔ |
| C-07 评论配额 | `comments.py:109-110` 每日计数在写库前 | ✔ |
| C-09 storage_migrate 卡死 | `storage_migrate.py:229-230` `startup_recover_storage_migrate` | ✔ |
| C-11 附件路径穿越 | `md.py:12` / `thumbs.py:44` `/` 拒绝 + `startswith(ORIGIN_DIR)` + 拒绝 NUL | ✔ |
| C-12 清洗时序 | `_clean_post_css/js` 在 `create_post` 内同步执行 | ✔ |
| P1-1 密码哈希 | 见上表 | ✔ |
| P2-1 账号枚举 | 同响应时间 + dummy hash | ✔ |
| P2-2 媒体 XSS | `image_types.is_image` MIME 白名单 + SVG 跳过 | ✔ |
| P2-5 turnstile IP 绑定 | `turnstile.py:70` `remoteip` | ✔ |
| P3-19 health 阻塞 | `main.py:1351` `to_thread` | ✔ |
| P3-9 SSRF | `cdn.py` 仅允许 `https://` + 拒绝 IP 主机 + DNS 解析非私网 | ✔ |

**已知但不属本轮新发现**（避免重复报告）：`test_audit2/3` 中 8 个「失败」均为测试自身预期错误（viewer 读媒体库属设计、FastAPI 422 先于函数内 403、`UPDATE` 不存在的行为 no-op、`/api/admin/change-password` 路径写错、editor 无 backup 能力等），非应用缺陷。

---

## 4. 性能问题（详细）

> 基准环境：TestClient（同步 ASGI，单进程）、1000 篇文章 / 5000 条留言 / 2 万条日志 / 800 个媒体（20MB 文件）、SQLite WAL、`MYBLOG_DEV=1`。
> TestClient 的绝对值偏乐观（省去网络），**SQL 次数与连接建立次数是本仓库最重要的客观指标**：每次 `db.connect()` = 一次 TCP/unix 连接 + 7 条 PRAGMA 往返。

### 4.1 架构级问题

#### P-1（中）全部同步 SQLite 调用直接跑在 asyncio 事件循环上

**根因**：`server/app` 的路由全部是 `async def`，内部却直接调用同步的 `db.connect()` / `conn.execute()`。全库约 **212 个 `async def` 路由**，没有任何 `run_in_threadpool` / `to_thread` 卸载（仅 `thumbs` 例外，前轮 P3-21 已修）。

**实测影响**（16 线程 × 100 次 `/api/posts`）：p50 51.7ms、p95 73.2ms —— 单请求本身只要 3~5ms，**p50 是单请求的 10~15 倍**，即并发下大量时间花在「等事件循环重新调度」上：任何一次 `execute()` 都会占住 loop，其余协程（包括静态资源、WebSocket）全部排队。

**为什么是「中」而不是「高」**：本项目的部署形态是**个人博客**——单访客量级、`uvicorn --workers 1`、SQLite 单写者。在低并发下同步 DB 反而避免了线程切换与连接池开销，实测健康接口 2.8ms/0 SQL、前台首页 3.5ms/4 SQL，**完全够用**。风险在于：① 突发流量（被刷、被收录）时事件循环饿死会放大为整体不可用；② 未来若接 `--workers N`，多进程写 SQLite 的锁竞争会立刻出现。

**建议**（按性价比排序）：
1. **不动架构**（现状可接受），但把「每页必写」的路径移出热区 —— 见 P-4。
2. 中期：给 `db` 加一个 `async def connect_async()`（`anyio.to_thread.run_sync` 包装），只替换前台读多的 10 个端点（`/`、`/api/posts`、`/api/search`、`/api/comments`、`/api/tags`、`/api/stats`、`/api/site/meta`、`/api/media`、`/api/post`、`/api/archive`）。
3. 长期：写路径（VisitGuard、评论、登录）引入单写者队列（asyncio queue → 一个 writer task 批量提交），彻底消除写锁争用。

#### P-2（中）`store_upload` 把最大 2GB 的 `shutil.copyfile` / `read_bytes` 放在事件循环里

**位置**：`media_store.py:67-78`（上传代理落盘）、`:119-133`（`store_upload` 主路径）、`backup.py:218`/`storage_migrate.py:88`（`read_bytes` ≤20MB）。

**根因**：文件复制是纯磁盘 I/O，`shutil.copyfile` 对 2GB 文件是**秒级**的同步阻塞，期间整个进程的事件循环停摆 —— 不只影响上传者，**所有访客的页面同时卡住**。

**实测**：小文件（测试中 200KB 级）复制 <1ms，不可见；但接口允许到 2GB（`main.py:596` 注释明示）。备份/迁移路径（20MB 上限）同样阻塞但**仅管理员操作**，风险低。

**建议**：`await asyncio.to_thread(shutil.copyfile, src, dst)` —— 一行改动，语义完全等同（仍同步等完成，只是不占 loop）。`backup`/`storage_migrate` 的 `read_bytes` 同理。`thumbs` 已示范该模式（前轮修复）。

#### P-3（低，本轮已修复）每请求 8~9 次独立连接 —— 见 F-2

### 4.2 请求路径上的具体开销（按热度排序）

#### P-4（低）VisitGuard：每页面浏览一次同步 `INSERT + 2×UPSERT + COMMIT`

**位置**：`security.py:175-201` + `db.py:668-685`

**数据流**（每个页面请求）：
```
→ UPDATE counters  (总访问)
→ UPDATE stats_daily SET visits+1, page_views+1, last_update
→ INSERT OR IGNORE stats_daily
→ INSERT INTO visit_log
→ UPDATE counters  (今日，第二次)
→ COMMIT（WAL fsync ×1）
```
约 **1~2ms / 次**，在事件循环上执行（叠加 P-1）。日均 1 万 PV = 额外 10~20 秒 loop 占用/天，量级无害；但这是**全站唯一每个请求都写的路径**。

**缓解现状**：`stats_daily` 按天只 1 行；`visit_log` 无索引、按 id 自增；WAL 下 fsync 已批量化。

**建议**（任选其一，收益递减）：
- 把计数改内存累积、每 5 秒/进程退出时刷库（损失：崩溃丢最后几秒计数，个人站可接受）；
- `visit_log` 降采样（只记非 bot、或 1/10 采样）—— 前提是确认没人依赖精确审计；
- 至少把 `visit_log` 插入挪到 `asyncio.create_task`（不等待完成），把写延迟从关键路径剥离。

#### P-5（低）媒体 TG 代理写入时的全目录排序

**位置**：`media_store.py:207-214` `_enforce_cache_limit`：每次缓存写入都 `os.listdir`（TG 代理目录数百~数千文件）+ 按 mtime `sort()` + `os.utime`，在事件循环上执行；且与主路径同锁串行。

**影响**：缓存写入本身是网络 I/O（下载），目录操作相对小；但**缓存写入越多越慢**（O(n log n) 每次）。

**建议**：加内存标记（已处理过的文件名集合 + 当前总数），只在「新文件」时增量判断；或把整个 `_tg_fetch`+缓存写挪到 `to_thread`。

#### P-6（低）`cleanup_orphan_comment_media` 全表扫描

**位置**：`comments.py:416-473`，每 30 分钟一次：`SELECT content_md`（全量留言，含长文）→ 正则提取附件 → `media` 反查。5000 条留言约 **10~20ms**，`asyncio.to_thread` 已卸载（✔ 前轮修复），不占 loop。

**影响**：留言量到十万级时会到秒级、且每次全量解析 JSON。**建议**：改为「上次清理时间之后新增/修改的留言」增量扫描（留言表有 `updated_at`? 若无则加）。

#### P-7（低，已知取舍）管理员访问日志页会触发后台外网查询

**位置**：`admin_sec.py:430` `_kick_geo_lookup(conn, 8)` —— 打开访问日志页即在**后台线程**发起最多 8 个 `https://api.ipapi.co/{ip}/` HTTP GET（单机部署、串行、失败兜底）。

**影响**：不阻塞请求（已 `asyncio.to_thread` + 后台线程 ✔），但 ① 单机上后台线程与主线程抢 GIL/IO；② 若服务器出站被墙，每个未知 IP 都要等超时（`geo.py` 有超时上限）。已识别 IP 走缓存路径仅 ~7ms/6 SQL。

**建议**：给 `_kick_geo_lookup` 加「出站失败熔断」（连续 N 次失败则当日跳过），避免每天重试超时。

#### P-8（低）每个 `get_setting` / CORS / SiteGuard / Turnstile 检查都可能新开连接

**位置**：`common.py:246`、`main.py:74-78`、`site_guard.py:64`、`turnstile.py:80`

**缓解已在位**：这四类都有 **5 秒/30 秒内存缓存**（`security.get_setting`、`cors.cache`、`SiteGuard.config_mtime`、`risk_guard.cache`），稳态下每请求 0 次额外连接。**冷启动/每 5 秒窗口的第一次**会各开 1 条连接 + 7 PRAGMA。

**结论**：现状可接受；若做 P-1 的 `connect_async`，这些 getter 自动受益。

#### P-9（信息）搜索回退与深分页

- FTS `search_fts`：`count` + `select` 两条查询（`:448-457`），命中上限 5000 行；短词 LIKE 回退走 `LIKE '%kw%'` —— **无法用索引**，但有 `LIMIT 500` + `ORDER BY created_at DESC` 兜底，1000 行数据下 3.3ms；十万级文章时短词搜索会退化为全表扫。
- 深分页 `?page=100`（offset 990）：3.0ms / 2 SQL —— 个人站量级无感；百万行时需要 keyset 分页。
- 留言分页同样 `LIMIT/OFFSET`（`:264`），未建 `(post_id, created_at)` 复合索引 —— 但有 `comments.post_id` 单列索引，量级无感。

### 4.3 正面清单（这些设计是对的，不要改）

| 项 | 证据 |
|---|---|
| 前台所有列表**强制分页**（默认 10、上限 100、非数字 422） | `main.py` `PageQuery` |
| FTS5 + 2 万词 trigram 词表，命中即走索引 | `/api/posts` 实测 3 条 SQL |
| 首页 `get_home_boot_data()` 单连接批量读 8 类数据（前轮 C-01 修复） | `/` 4 SQL / 3.5ms |
| `settings` 批量读接口 `get_settings_dict`（避免 N+1） | 本轮 F-2 复用同一模式 |
| `visit_log` 无索引、自增插入（写路径最小化） | `db.py:456` 注释明示 |
| 阅读计数去重（4 小时窗口、内存集合 + 上限 5000） | `security.py:431` |
| `SharedWindow` 限速单条 SQL + 5 秒缓存 | `db.py:668` |
| 媒体库列表 `LIMIT/OFFSET` + 唯一性校验先查后插 | `admin_posts.py:140-172` |
| 全站 SQLite `PRAGMA` 调优：WAL、`cache_size=-16000`、`mmap_size=128MB`、`synchronous=NORMAL` | `db.py:603-616` |
| `thumbs` 磁盘操作已 `to_thread` | `thumbs.py:163`（前轮 P3-21） |
| 中间件层静态缓存（`Cache-Control` 5 分钟、`ETag`/`304`、`_static_cache`） | `main.py` `_send` |

### 4.4 基准测试完整数据（播种 1000 文章 / 5000 留言 / 2 万日志 / 800 媒体）

| 端点 | 耗时 | SQL 次数 | 备注 |
|---|---|---|---|
| `GET /`（首页 SSR） | 3.45 ms | 4 | 含模板渲染 |
| `GET /api/posts` | 3.3~5.0 ms | 3 | 分页查询 |
| `GET /api/posts` FTS 搜索 | 3.2~4.3 ms | 2 | 命中索引 |
| `GET /api/posts` 短词 LIKE 回退 | 3.3 ms | 2 | 无索引但 LIMIT 兜底 |
| `GET /api/posts?page=100` | 3.0 ms | 2 | 深分页无退化 |
| `GET /api/site/meta` | **3.35 ms / 4 SQL**（修前 6.3ms/8） | 4 | F-2 已优化 |
| `GET /api/stats` | **3.12 ms / 7 SQL**（修前 5.8ms/9） | 7 | F-2 已优化 |
| `GET /api/tags` | 4.6 ms | 1 | |
| `GET /api/comments` | 4.6 ms | 3 | |
| `GET /healthz` | 2.8 ms | 0 | 已 to_thread |
| `GET /admin`（HTML） | 3.9 ms | 1 | |
| 后台 dashboard | 6.1 ms | 8 | |
| 后台文章列表 | 5.4 ms | 4 | |
| 后台留言列表 | 5.6 ms | 5 | |
| **后台访问日志** | **7 ms**（已识别 IP）/ 首开含 geo | 6~7 | `_kick_geo_lookup` 另计 |
| 后台媒体库 | 4.5 ms | 3 | |
| 后台设置/审计/屏蔽 | 4.1~4.6 ms | 2~3 | |
| 并发 16 线程 × 100 次 `/api/posts` | p50 51.7ms / p95 73.2ms / max 83.8ms | — | 事件循环排队（P-1） |

---

## 5. 验证矩阵（防误报 + 修复回归）

| 测试套件 | 断言数 | 结果 |
|---|---|---|
| `test_audit`（认证/RBAC/CSRF/SQL 注入/路径穿越/存储型 XSS/导入保护/安全头） | 38 | **38/38 通过** |
| `test_audit2`（媒体鉴权/角色/配额/评论/标签/安全头） | 51 | 4 个失败均为**测试预期错误**（见 §3） |
| `test_audit3`（turnstile 三层/竞态/会话过期/开放重定向/CORS） | 22 | 4 个失败均为**测试预期错误**（见 §3） |
| `test_edge`（FTS 注入 6 体/过期 cookie/媒体 Range/RBAC/登出幂等/用户名大小写） | 21 | **21/21 通过** |
| `test_cors_reg2`（F-1 修复回归：同源/白名单/反代 Host 兜底/伪造拦截） | 7 | **7/7 通过** |
| `test_turnstile_login`（登录 428 fail-closed、死代码探针） | 3 | **通过**（死代码确认） |
| `test_xfh` / `test_xfh3`（伪造头前后行为对比） | 8 | 修复后全部转为预期 403 |
| 接口快照等价性（F-2 前后 JSON + HTML diff） | 1 | **逐字节一致** |
| `compileall` / `node --check` / `bash -n` / `pip-audit` / `bandit` | — | 全部通过 / 告警全部甄别 |

**动态覆盖到的攻击面**：水平/垂直越权、CSRF 全方法、SQL 注入（列表参数 10+ 载荷）、路径穿越（`..%2f`、NUL、symlink）、存储型 XSS（MD/HTML/JS 注入 ×8 后端路径）、HTML 内容注入、导入保护（`/admin` 不落盘）、公开评论 XSS、登录暴力破解（IP+账号双限速）、会话过期、开放重定向、FTS 注入、伪造 session/cookie、媒体枚举与 Range、CORS 全模式、并发安装竞态、用户名大小写折叠、登出幂等。

**未动态覆盖（需真实环境）**：Passkey 端到端（需真实认证器，代码路径已审）、真实浏览器 CSP/XSS 演示（渲染路径逐个代码审查）、`install.sh` 安装流程（无 root，仅 `bash -n` + 逐段审查）、Caddy 反代下 `X-Forwarded-Host` 实际覆写行为（网络受限未取到 Caddy 源码；修复已设计为与该行为无关 —— 采信 `Host` + 配置域名）。

---

## 6. 结论

1. **安全**：无高危、无中危新发现。2 项低危（S-1 已修复、S-2 死代码现状即正确）、1 项低危审计缺口（S-3 passkey 登录日志）。前两轮全部修复项抽查在位，bandit/pip-audit 无真实告明。
2. **Bug**：本轮未发现新的功能性 bug；前两轮修复无回归（38+21+7 断言全绿，接口快照逐字节一致）。
3. **性能**：2 项中等架构问题（同步 DB 占事件循环、2GB 复制阻塞 loop）+ 4 项低危热路径开销，全部给出可落地的修复建议；本轮已顺手修复收益最直接的 F-2（`site/meta`、`stats` 各降约 45% 耗时、连接数减半），**修改前后输出逐字节一致**。
4. **功能兼容**：所有修复遵循「输出等价」原则，未改动任何路由、权限、响应结构；`test_audit`/`test_edge`/CORS 回归全绿。
