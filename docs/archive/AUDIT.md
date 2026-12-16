# 全仓代码审计报告

- 审计日期：2026-12-09
- 基线：`main` @ `5298976`（第二轮复核；第一轮基线 `91eee18`）
- 审计方式：逐文件静态审阅 + Python / JavaScript 静态检查 + `TestClient` 接口实测 + `jsdom` 前台路由冒烟 + 真实备份导入导出演练
- 结论：**未发现可远程利用的认证绕过、SQL 注入、路径穿越或存储型 XSS**；两轮共确认 **14 个真实缺陷**（第一轮 8 个、第二轮 6 个），均已在本分支修复并做了回归验证。第二轮另有 13 项复核结论为设计取舍 / 已知限制，列在文末，避免后续重复报告。

---

## 一、缺陷总览

| ID | 级别 | 问题 | 位置 | 状态 |
| --- | --- | --- | --- | --- |
| C-01 | 高 | 自己导出的整站备份超过 20MB 就无法导入 | `admin_core.import_backup` / `import_from_telegram` | 已修复 |
| C-02 | 高 | `PUT /api/admin/posts/{id}` 只改标题会把正文、摘要、自定义 CSS/JS 静默清空 | `admin_posts.update_post` | 已修复 |
| C-03 | 中 | 整站备份不包含留言板开关 / 限流 / 人机验证设置，换机恢复后全部回默认 | `admin_core.build_backup_payload` | 已修复 |
| C-04 | 中 | 开启「接口人机验证」后，相册缩略图也计入 40 次/分钟限流，相册多时必然裂图 | `main.TurnstileMiddleware` | 已修复 |
| C-05 | 中 | 未登录的 Passkey `login/begin` 无任何限制，可无限写 challenge 表 | `admin_passkeys.login_begin` / `passkeys._store_challenge` | 已修复 |
| C-06 | 中 | 存储迁移任务在初始化（读绑定 / 读媒体表）异常时永远停在 `running`，之后所有迁移都被 409 拒绝 | `storage_migrate._run` | 已修复 |
| C-07 | 低 | 相册恢复只按 `image/%` 放行，SVG / TIFF 等非展示格式也能进入相册 | `community.restore_album` | 已修复 |
| C-08 | 低 | 备份里的 `visible: "0"` / `"false"` 被当成真值，隐藏留言导入后会公开 | `admin_core.restore_from_bundle` | 已修复 |
| C-09 | 中 | 整站备份的 `settings` 接受任意键，可写入 `geo_lookup` / `server_public_ip` 等内部开关 | `admin_core.restore_from_bundle` | 已修复 |
| C-10 | 中 | 导入备份时 `posts.post_css` / `post_js` 绕过文章自定义代码清洗 | `admin_core.restore_from_bundle` | 已修复 |
| C-11 | 低 | 登录时用户名不存在会短路 PBKDF2，可据响应时间枚举管理员账号 | `admin_core.login` / `security` | 已修复 |
| C-12 | 低 | 健康页在 async 路由里同步扫盘，且同一次请求重复扫描 cache/media/backup 目录 | `admin_health.health` / `build_health` | 已修复 |
| C-13 | 中 | `/site/test` 可把公网测试指向 localhost / 内网域名，并跟随 302 跳转（SSRF） | `admin_site._check_public` | 已修复 |
| C-14 | 低 | 客户端 IP 未规范化，`[::ffff:1.2.3.4]` 之类地址可绕过 IPv4 封禁 | `common.client_ip_from_parts` / `security` | 已修复 |

> 级别说明：高 = 会造成用户数据丢失 / 核心功能不可用；中 = 特定配置下的明显故障或滥用入口；低 = 边界数据 / 低概率场景。

---

## 二、缺陷详情与复现

### C-01 整站备份超过 20MB 无法导入（高）

**现象**

后台导出的整站备份可以正常下载，但文件超过 20MB 时，再通过「导入整站备份」上传会返回：

```json
{"detail":"备份文件太大（上限 20MB）"}
```

这是应用拒绝自己的备份，不是浏览器或反向代理限制。

**根因**

`build_backup_payload()` 导出时没有大小限制；`import_backup()` 和 `import_from_telegram()` 却把上限硬编码成 `20 * 1024 * 1024`。文章正文、媒体索引、留言等数据一多，导出文件自然超过 20MB。

**实测**

构造 11 篇正文各约 2MB 的文章：

- 导出文件：`22,008,105` 字节
- 修复前导入：`400` + `备份文件太大（上限 20MB）`
- 修复后导入：`200`，返回 `posts: 11`

**修复**

- 新增 `MAX_BACKUP_IMPORT_BYTES`，默认 64MB；
- 可用环境变量 `MYBLOG_MAX_BACKUP_MB` 调整（1–512）；
- 本地导入和 Telegram 导入统一使用同一上限，错误信息显示实际上限；
- README 同步说明。

**说明**：64MB 仍是内存保护上限，不是无限导入。超过 64MB 的站点可调高环境变量；Telegram Bot API 的 `getFile` 本身还存在约 20MB 的下载限制，超大备份从 TG 拉回仍可能受 Telegram 限制。

---

### C-02 只改标题会清空文章正文和自定义样式（高）

**现象**

对一个已有文章执行：

```http
PUT /api/admin/posts/{id}
{"title": "只改标题"}
```

返回 200，但文章正文、摘要、`post_css`、`post_js` 全部变成空字符串。实测：

```text
修复前：content=''  post_css=''  excerpt=''
修复后：content='ORIGINAL'  post_css='.a{}'  excerpt='ORIGINAL'
```

**根因**

该接口对封面、标签、置顶已经采用「字段没传就保持原值」的语义（用 `model_fields_set` 判断），但正文、摘要、CSS、JS 仍直接使用 Pydantic 默认值：

```python
excerpt = _normalize_excerpt(payload.excerpt, payload.content_md)
post_css = _clean_post_css(payload.post_css)
post_js = _clean_post_js(payload.post_js, user)
...
UPDATE posts SET content_md = payload.content_md ...
```

`content_md` / `post_css` / `post_js` 的默认值都是 `""`，于是省略字段等于显式清空。

**修复**

- 统一用 `model_fields_set` 判断字段是否出现；
- 省略 `content_md` 时保留数据库原正文；
- 省略 `excerpt` 且正文也没改时保留原摘要；正文改了才按新正文重新生成摘要；
- 省略 `post_css` / `post_js` 时保留原值；
- 显式传空字符串仍然可以清空，保持原有「主动清空」能力；
- FTS 索引同步使用最终生效的正文，而不是请求里的默认空串。

**验证**

- 只传 `title`：正文和 CSS 保留；
- 显式传 `content_md: ""`、`post_css: ""`：可以正常清空；
- 编辑器原有「不能修改管理员自定义 JS」的权限逻辑不受影响；
- 完整 CRUD 冒烟全部 200。

---

### C-03 整站备份丢留言板设置（中）

**现象**

导出一份整站备份，`settings` 里没有任何 `comments_*` 键。恢复后：

- 留言板可能从「开」变回默认值；
- 留言限流次数 / 窗口、留言 Turnstile 开关全部丢失；
- 换机迁移后需要重新手动配置。

**根因**

`build_backup_payload()` 使用白名单 `safe_settings` 收集设置，白名单里只有广告、Turnstile 全局、备案、CORS 等，没有留言板的四个键：

```text
comments_enabled
comments_turnstile
comments_rate_limit
comments_rate_window_minutes
```

它们没有密钥，完全应该进入整站备份。

**修复**

- 把四个键加入整站备份白名单；
- 同时确认它们在 `SETTINGS_EXPORT_KEYS` 和 `_SETTINGS_SWITCHES` 中，导入时会走同一套清洗；
- 处理默认值边界：`comments_enabled` 的默认语义是「开」，而备份中的空字符串恢复时会被清洗成 `0`。导出时把未设置过的值写成显式 `"1"`，避免一份默认配置的备份恢复后反而把留言板关掉。

**验证**

```text
设置：enabled=false, turnstile=true, rate=0, window=120
导出 → 备份 settings 含四个键
改成 enabled=true, turnstile=false, rate=5, window=10
导入 → 恢复为 false / true / 0 / 120
```

另测「默认配置导出 → 关闭留言 → 导入」：留言恢复为开启。

---

### C-04 相册缩略图被人机验证限流误伤（中）

**现象**

开启「接口高频挑战」（`turnstile_api_guard`）但不开启「博客入口验证」时，公开相册页/首页侧栏的缩略图会在第 41 次请求开始返回 403。相册页一页 24–60 张图，必然裂图。

实测修复前，未验证访客连续请求 `GET /api/album/999999/thumb` 45 次：

```text
Counter({404: 40, 403: 5})
```

**根因**

- 公开缩略图 URL 是 `/api/album/{photo_id}/thumb`，落在 `GATED_PREFIXES` 的 `/api/album` 前缀内；
- 中间件对所有 `/api/album/*` 请求调用 `turnstile.api_rate_exceeded(ip, 40)`；
- 40 次/分钟是给「公开数据接口」设计的，不适合页面里的图片资源；
- 后台相册早已用 `/api/admin/album/{id}/thumb` 绕开这个问题，公开接口没有对应处理。

**修复**

在 Turnstile 中间件中识别精确路径 `^/api/album/\d+/thumb$`，不把缩略图计入接口高频计数。入口验证（`blog_gate`）仍然照常拦截，因为那是整站入口策略，不属于「接口高频」。

**验证**

- 45 次缩略图请求：全部 `404`（媒体不存在），不再出现 403；
- 同一客户端 45 次 `/api/albums`：`200 × 40` 后 `403 × 5`，限流仍然有效；
- 后台缩略图路径不受影响。

---

### C-05 Passkey 登录挑战可被匿名刷爆（中）

**现象**

`POST /api/admin/passkeys/login/begin` 是未登录可访问的公开接口，每次调用都会向 `passkey_challenges` 插入一条记录。旧实现没有单 IP 限流，也没有表上限；攻击者可以持续写 SQLite，造成：

- 数据库 / WAL 持续增长；
- 每次 `begin` 都做一次 `DELETE expired`，写放大；
- 正常登录挑战被挤压。

**修复**

- 路由层：按 IP 60 秒滑动窗口限制 30 次，超过返回 429「操作太频繁」；
- 存储层：`passkey_challenges` 只保留最新 5000 条未过期记录，即使攻击者换 IP 也有磁盘上界；
- 正常用户一次登录只会调用 1 次 `begin`，30 次/分钟不会误伤。

**验证**

```text
连续 32 次 POST /api/admin/passkeys/login/begin
→ 200 × 30，429 × 2
```

---

### C-06 存储迁移初始化失败后任务永久卡在 running（中）

**现象**

开始一次「Telegram → 磁盘」或「磁盘 → Telegram」迁移后，如果读取 Telegram 绑定或读取媒体列表时抛异常（数据库损坏、权限、连接问题），后台任务直接退出：

- `job.state` 永远保持 `running`；
- 后续所有迁移请求都返回 409「已有迁移任务正在进行中」；
- 只能重启进程恢复。

**根因**

`_run()` 的 `try` 从 `for row in rows` 才开始，而：

```python
token, chat_id = _tg_binding()
rows = _media_rows(...)
client = TelegramClient(token) if token else None
```

都在 `try` 之外。异常直接冒出 `asyncio.Task`，`_consume_task` 只消费异常，不会更新任务状态。

**修复**

把绑定读取、媒体表查询、客户端创建全部移入 `try`；初始化失败时进入统一的异常分支，设置 `state = "failed"`、`summary = "迁移中断：..."` 并清空 `current`。

**验证**

用 monkeypatch 让 `_media_rows` 抛 `RuntimeError("db down")`：

```text
迁移前 state=running
_run() 后 state=failed, summary=迁移中断：db down
```

---

### C-07 相册恢复接受 SVG / TIFF（低）

**现象**

备份中的 `album_photos` 条目只要对应媒体的 MIME 以 `image/` 开头且不是 SVG，就会被恢复进相册。TIFF、BMP 等不属于 `DISPLAY_IMAGE_MIMES` 的格式也能进入，公开相册会拿到浏览器无法展示的图片 URL。

**根因**

`community.restore_album()` 使用：

```sql
mime LIKE 'image/%' AND mime NOT LIKE 'image/svg%'
```

而正常相册上传和公开查询使用 `image_types.DISPLAY_IMAGE_MIMES` 白名单。

**修复**

改用同一份 `DISPLAY_IMAGE_MIMES_SQL` 白名单，并用 `LOWER(mime)` 兼容大小写。

**验证**

构造三条媒体：JPEG、SVG、TIFF，调用 `restore_album`：

```text
恢复数量 = 1（仅 JPEG）
```

---

### C-08 备份中的字符串 `"0"` 会把隐藏留言变成公开（低）

**现象**

导入 JSON 备份时，如果某条留言的 `visible` 是字符串 `"0"` 或 `"false"`（例如人工编辑过备份、旧工具导出），旧代码用：

```python
1 if val(c, "visible", 1) else 0
```

非空字符串在 Python 中为真，结果所有 `"0"` / `"false"` 都被存成 `visible = 1`，隐藏留言重新公开。

**修复**

对字符串做显式解析：`"1" / "true" / "yes" / "on"` 为显示，其余为隐藏；布尔 / 数字仍按真值处理。

**验证**

备份中把留言 `visible` 改成 `"0"` 后导入：

- 后台「隐藏」筛选能看到该留言；
- 公开 `/api/comments` 的 `total = 0`。

---

### C-09 整站备份可写入任意设置键（中）

**现象**

上传一份把 `settings` 改成如下内容的备份：

```json
{"geo_lookup": "0", "server_public_ip": "203.0.113.9", "xray_autostart": "1"}
```

导入返回 200，三个键都进入 `settings`。其中 `server_public_ip` 会被 `security._setting_ips()` 当成「服务器自己的 IP」，该地址此后不记访客日志、不参与恶意评分，也不会被自动封禁；`geo_lookup=0` 会关闭 IP 归属地识别；`xray_autostart=1` 会让下次启动尝试拉起 Xray。

**根因**

`restore_from_bundle()` 对白名单内的键调用 `_sanitize_setting()`，但对未知键直接：

```python
else:
    cleaned = str(value)[:4000]
```

然后写入 `settings`。这绕过了后台 `put_settings` 的键校验。

**修复**

- 只接受 `SETTINGS_EXPORT_KEYS` 里的键；未知键跳过并返回 `settings_skipped` / `settings_skipped_keys`；
- 已知键继续走 `_sanitize_setting`，非法值仍跳过；
- 导入完成后按实际写入的键失效 `site_guard` / `turnstile` / `cors` 缓存。

**验证**

备份里同时带 `geo_lookup=0`、`server_public_ip=1.2.3.4`、`site_title=新标题`、`proxy_cache_mb=abc`：

```text
result.settings = 1（只写入 site_title）
result.settings_skipped = 2（两个未知键）
settings 表中无 geo_lookup / server_public_ip
```

---

### C-10 备份导入绕过文章自定义 CSS / JS 清洗（中）

**现象**

后台保存文章时，`post_css` / `post_js` 会拒绝 `</`、`@import`、危险的 JS API 和花括号不配平；但把带这些内容的自定义代码写进整站备份再导入，旧代码只做长度截断，不检查任何规则。

实际渲染时前台通过 `styleEl.textContent` 写入 CSS，因此 `</style>` 不会直接变 HTML；但 `@import` 可以从未知来源加载样式，未配平的花括号也可能影响 `#readerBody` 之外的元素，属于绕过既有安全边界。管理员导入时 `post_js` 同样应过 `JS_FORBIDDEN`，不能借备份写入 `document.cookie` / `fetch` 等被后台禁止的 API。

**修复**

新增 `_safe_import_post_css()` / `_safe_import_post_js()`：分别与 `_clean_post_css()` / `_clean_post_js()` 使用同一组硬规则；不合法时丢弃该字段而不是让整包导入失败。非管理员导入时 `post_js` 仍强制为空。

**验证**

导入 `post_css="</style><script>alert(1)</script>@import url(https://evil/x.css)"`、`post_js="document.cookie"` 后：

```text
posts.post_css = ""
posts.post_js = ""
```

---

### C-11 登录响应时间可枚举管理员账号（低）

**现象**

请求 `POST /api/admin/login` 时，不存在的用户名在数据库中查不到记录，旧代码 `if row is None or not security.verify_password(...)` 直接短路，不执行 210,000 次 PBKDF2；真实用户名会执行完整哈希。两者响应时间有明显差异，可用来枚举管理员用户名。

**修复**

- `security` 模块启动时生成一个随机密码的 PBKDF2 占位哈希（不用于任何真实账号）；
- 用户不存在时也对该占位哈希执行一次 `verify_password`；
- 之后才根据 `row is None or not password_ok` 返回统一的「用户名或密码错误」。

**验证**

用 monkeypatch 统计 `verify_password` 调用次数：未知用户请求也恰好调用一次，且传入的是 `security.dummy_password_hash()`；真实用户登录仍返回 200。

---

### C-12 健康页同步扫盘阻塞事件循环（低）

**现象**

`GET /api/admin/health` 是 async 路由，却直接调用同步的 `build_health()`。`build_health()` 里的 `_dir_size()` 用 `rglob` 最多遍历 2 万个文件，并在同一次请求里对 cache / media / backup 目录各扫两遍（计算 `data_bytes` 时一遍，返回字段时又一遍）。大媒体库上打开健康页会让整个进程的事件循环停顿。

**修复**

- 路由改为 `await asyncio.to_thread(build_health)`；
- `build_health()` 每个目录只扫一次，复用 `db_bytes` / `cache_bytes` / `media_bytes` / `backup_bytes`。

**验证**

`build_health()` 正常返回；TestClient 登录后 `GET /api/admin/health` 为 200 且包含 `warnings`。

---

### C-13 `/site/test` 可被用作 SSRF（中）

**现象**

`site_config.validate_host()` 显式允许 `localhost`，并允许任意形如域名的输入。`/api/admin/site/test` 的 `_check_public()` 用 `httpx` 请求 `https://{host}/healthz`，且 `follow_redirects=True`。拥有 `site` 权限的账号可以：

- 把域名填成 `localhost`，让服务器请求本机；
- 填 `127.0.0.1.nip.io` 这类解析到回环地址的域名；
- 让一个公网域名 302 到 `169.254.169.254` 等云 metadata 地址。

虽然只读状态码和响应头，仍属于服务端请求伪造，且可用于探测内网服务。

**修复**

- 新增 `_public_host_check()`：对目标域名做 `getaddrinfo`，任一解析结果不是 `is_global` 公网地址就拒绝；`localhost` 直接拒绝；
- `_check_public()` 在发请求前先做上述检查；
- `httpx` 改为 `follow_redirects=False`，不再跟随公网域名的跳转。

**验证**

```text
_public_host_check("localhost") -> False, "localhost 不是公网地址..."
_public_host_check("127.0.0.1.nip.io") -> False, "...非公网地址 127.0.0.1..."
_check_public("localhost", ...) -> ok=False，未发出 HTTP 请求
```

**残余风险**：检查与 `httpx` 实际连接之间仍存在 DNS rebinding 窗口；要彻底消除需把连接固定到已解析 IP，成本较高。当前已挡住常见的回环 / 内网 / metadata 与跳转利用。

---

### C-14 客户端 IP 未规范化，IPv4 封禁可绕过（低）

**现象**

`common.client_ip_from_parts()` 在采用 `cf-connecting-ip` 时返回原始字符串；`security.ip_is_blocked()` 直接 `ipaddress.ip_address(ip)`。如果上游给出 `[::ffff:1.2.3.4]`，`ipaddress` 解析失败，`1.2.3.4/32` 的封禁不生效；IPv4-mapped IPv6 也会因为版本不同而不匹配 IPv4 网段。`_addr()` 虽然处理了 mapped 地址，但没有去掉方括号。

**修复**

- `common` 新增 `_canonical_ip()`：去空白 / zone id / 方括号，IPv4-mapped IPv6 转回 IPv4；
- peer、XFF、`cf-connecting-ip` 在返回前尽量规范化；非法 XFF 保持原样，避免回退成本机 peer 绕过风控；
- `security._addr()` 也去掉方括号；`ip_is_blocked()` 改走 `_addr()`。

**验证**

```text
client_ip_from_parts("172.64.0.1", {"x-forwarded-for":"1.2.3.4",
                                     "cf-connecting-ip":"[::ffff:5.6.7.8]"}) == "5.6.7.8"
ip_is_blocked("[::ffff:1.2.3.4]") 对 1.2.3.4/32 返回 True
```

---

## 三、测试与检查结果

### 后端

- `python3 -m compileall -q server/app`：通过
- `ruff check --select E9,F63,F7,F82 server/app`：通过（无未定义名、语法错误、无效导入）
- 全量 `ruff check`：仍有 125 条既有风格 / 安全规则提示（B904、S110、S608、S324、S104、S501、S310、B008、PLW0603、S603、ASYNC 等），属于既有代码风格或误报，不是本次确认缺陷；详见「非 bug」章节。
- `TestClient` 全接口冒烟：
  - 登录、状态、仪表盘、设置、文章、标签、媒体、留言、友链、相册、访客、封禁、账号、会话、安全审计、健康、存储、Xray、Cloudflare、站点、归档、Passkey 列表：全部 200；
  - 文章创建 / 更新 / 置顶 / 草稿切换 / 公开阅读 / 搜索：全部 200；
  - 媒体上传、缩略图、原图：全部 200；
  - 留言创建 / 公开列表 / 后台列表 / 隐藏 / 显示：全部 200；
  - 友链与相册 CRUD：全部 200。
- 备份专项：
  - 22MB 备份下载 → 导入 200；
  - 留言设置导出 / 恢复正确；
  - 默认配置备份恢复后留言仍为开启；
  - `visible: "0"` 导入后为隐藏。
- 安全专项：
  - 45 次缩略图请求无 403；`/api/albums` 仍按 40 次限流；
  - Passkey begin 30 次后 429；
  - 存储迁移初始化异常后状态为 failed；
  - 相册恢复拒绝 SVG / TIFF。
- 第二轮回归（`/tmp/test_round2.py`，全新 `MYBLOG_HOME`）：
  - 备份只写入白名单设置：`settings=1`、`settings_skipped=2`，`geo_lookup` / `server_public_ip` 未落库；
  - 恶意 `post_css` 导入后为空；
  - `[::ffff:5.6.7.8]` → `5.6.7.8`；`ip_is_blocked("[::ffff:1.2.3.4]")` 对 `1.2.3.4/32` 为 True；
  - `_public_host_check("localhost")` 与 `127.0.0.1.nip.io` 均拒绝，未发出公网请求；
  - 未知用户名登录也调用一次 `verify_password`（占位哈希），真实用户登录 200；
  - `GET /api/admin/health` 登录后 200，`build_health()` 正常返回。

### 前端

- ESLint（`/tmp/jscheck`，eslint 8.57.1）：仅 4 条既有无害错误（`blog.js:1844`、`icons.js:73/80`、`video-link.js:21`）与 2 个未使用变量；无新增错误。
- jsdom 冒烟：
  - 首屏渲染正常；
  - `#/comments` 正常显示 `#viewComments`、`.comment-page-grid`、`#commentForm`；
  - `#/album` 正常显示相册视图；
  - 无 `jsdomError` / 未捕获异常。
- 管理后台 JS 未做完整浏览器自动化，但已做静态审阅与 ESLint；关键接口均有 TestClient 覆盖。

### Shell

- `shellcheck` 仍有既有警告（`install.sh`、`scripts/l-ui.sh`、`uninstall.sh`），未发现由本次改动引入的新问题；这些警告主要是 SC2154 / SC2034 等未使用变量或环境变量引用。

---

## 四、已判定非 bug / 请勿重复报告

以下项目在审计中被检查过，结论是「设计取舍」「低风险已知限制」或「静态检查误报」，不是本次需要修的真实缺陷：

### 路径 / 认证 / 注入

- `_safe_join` 的边界判断正确：`/static/..`、编码后的 `%2e%2e`、`/static/.` 等路径均返回 404；`/admin`、`/post/...` 走 SPA 回退是预期行为，不是目录穿越。
- 未匹配的 `/api/*` 返回 404 JSON，不会回退到 SPA。
- 页面上的用户内容（留言、友链、相册说明、文章标题）均经过转义；未发现存储型 XSS。
- 管理员填写的 HTML 广告位 / 第三方脚本会执行，这是产品明确能力（需要管理员权限），不是普通用户可利用的 XSS。
- `javascript:` / `data:` / `//evil` 广告链接和友链头像均有协议 / 主机校验。
- 文章自定义 CSS 会拒绝 `</` 与 `@import`；自定义 JS 只有管理员可改。
- 密码、会话、Passkey、Turnstile、Telegram Token 均未出现在整站备份 / 设置导出中。
- `viewer` 角色调用无权限的 `POST /api/admin/posts` 返回 422（请求体先被校验）而不是 403，信息泄露极小；不是权限绕过。
- 权限矩阵：admin 8 项、manager 除 accounts、editor 仅 content、viewer 为空；非法角色归一到 viewer，符合预期。

### 接口契约

- 留言：最多 7 张图、单图 ≤8MB、正文 ≤2000、回复 ≤1000、名字 ≤40、邮箱 ≤120；公开列表 `per_page ≤20`、后台 ≤100。
- 相册：相册上限 200、公开每页 ≤60 / 后台 ≤100、无缩略图 307 回退 `/media/{id}`。
- 文章列表 `per_page ≤50`、公开文章只返回已发布内容。
- 超大 ID / 畸形 JSON / 非法搜索词：36 个超大 ID 请求、搜索特殊字符、20 个设置项 × 12 种类型、10 份畸形备份均返回 4xx / 2xx，未复现 500。
- 限流夹取：`comments_rate_limit` 的 `0/1/100/101/-1` 最终为 `0/1/100/100/0`，符合上下界。

### 已确认的低风险 / 已知限制

- `delete_media()` 不删除 `album_photos` 引用：公开查询是 `JOIN media`，不会展示破图；会留下孤儿行，属于既有数据清理取舍。
- 后台「恢复默认设置」的「全部」只覆盖外观 + 安全两组，留言板设置不在其中；UI 文案已明确写的是这两组，未按 bug 处理。
- `admin_health.build_health()` 同步 `rglob` 扫缓存 / 媒体 / 备份目录；大目录下会慢，但只是后台健康页，且 `_dir_size` 有 2 万文件上限。
- `xray.status()` 会同步访问 GitHub 查版本，但 `admin_net` 已用 `asyncio.to_thread` 隔离；`xray.install()` 的解压阶段仍有同步 IO，属于可优化项。
- `main.py` 仍使用 FastAPI 弃用的 `on_event`；不影响运行。
- `_snapshot_db_file` 使用 `utcnow()`；时间语义轻微不统一。
- `read_post` 每次阅读都写 `view_count`，属于视图统计设计。
- `purge_self_visits` 逐 IP 独立事务；清理量大时慢，但不会数据错乱。
- `cors` 对 `*.x.com` 通配会放行裸域；属于 CORS 规则表达取舍。
- `cloudflare.upsert_record` 不动同名多余记录；需要用户手动清理。
- `thumbs.for_local()` 没有淘汰策略；缓存目录可能增长，属于已知磁盘限制。
- `admin_posts` 的自动备份在 8MB 正文以上会跳过，健康页会提示；属于内存保护。
- 前台 `settleMobileNav` 未 `cancel()` 动画、`loadAlbumGroups()` 无 in-flight 守卫等，属于低概率 UI 竞争，不影响数据。
- `passkey` 登录路由以前无限制，已在本分支补上；`request_context` 对 Origin 的 scheme 判断仍较宽松，但 WebAuthn 的 RP ID / Origin 校验由库负责，风险低。
- `ruff` 的 S608（SQL 字符串拼接）均为内部白名单 / 占位符拼接，未发现把用户输入直接拼进 SQL；S324（md5）等属于非安全用途。
- `shellcheck` 的 SC2154 / SC2034 多为安装脚本从环境读取的变量，或未使用变量，未发现会导致安装失败的新问题。

---

## 五、本次修改文件

```text
AUDIT.md
README.md
server/app/admin_core.py
server/app/admin_health.py
server/app/admin_passkeys.py
server/app/admin_posts.py
server/app/admin_site.py
server/app/common.py
server/app/community.py
server/app/main.py
server/app/passkeys.py
server/app/security.py
server/app/storage_migrate.py
```

## 六、剩余风险

1. 整站备份导入仍有 64MB 默认上限；更大的站点需要设置 `MYBLOG_MAX_BACKUP_MB`。这不是无界导入，避免小内存 VPS 被大 JSON 拖垮。
2. Telegram Bot API 的 `getFile` 约 20MB 下载限制仍在，超大备份从 Telegram 拉回可能失败；本地文件导入不受此限制。
3. 设置导入对 `author_avatar` / `favicon_url` 只做字符串清洗，没有校验「媒体库中确实存在且是可展示图片」。指向不存在的站内媒体会显示破图，但不会造成路径穿越或代码执行；属于低风险数据完整性问题。
4. 整站备份中的媒体 `id` / `local_path` 允许畸形值进入数据库；`safe_local_media_path` 会阻止越界路径，访问时返回 404，不会读系统文件，但可能留下坏媒体记录。
5. 本轮没有引入完整单元测试框架；上述回归均为脚本化实测，后续若增加 CI，建议把「22MB 备份往返」「只改标题保留正文」「45 张缩略图不限流」「Passkey begin 429」固化成自动测试。

---

## 七、第二轮复核：13 项设计取舍 / 已知限制

以下项目在第二轮通读中逐项检查过，结论是「当前设计可接受」或「需要产品级改造，不能在本轮安全修复里偷偷改变行为」。记录在此，避免后续重复报告：

| ID | 结论 | 说明 |
| --- | --- | --- |
| A-01 | 设计取舍 | `cors.same_origin()` 只比较主机名，端口只在两边都写明时比较，也不比较协议。这样反代改写 Host / 端口后仍能识别本站同源；代价是同一主机不同端口/协议会被当作同源。CORS 白名单本身需要管理员显式开启，且 `/api/admin/*` 永远不走 CORS，未按漏洞处理。 |
| A-02 | 设计取舍 | 自定义头像框 CSS 只检查出现 `avatar-frame-host` 子串，`.avatar-frame-host{}body{...}` 这类写法能通过。该功能只有管理员能写，影响的是管理员自己的前台样式，不是提权；要做严格 CSS 作用域解析需要引入解析器，本轮不改。 |
| A-03 | 已知限制 | `/media/{id}` 按 ID 公开媒体库文件，未关联文章的图片也能被枚举访问。这是媒体库「上传即可公开引用」的既有产品语义；管理员不应把私密文件上传到媒体库。要加访问控制需要引入媒体归属 / 签名 URL，属于产品改造。 |
| A-04 | 已知限制 | `/api/admin/storage/export` 是流式 tar.gz，不预先计算 `Content-Length`。导出中途失败时生成器会抛错，HTTP 分块传输不会正常结束，客户端会得到不完整下载；没有「静默成功」的假备份。 |
| A-05 | 低风险 | `telegram._safe_error()` 用「精确替换代理字符串」打码；httpx 若输出百分号编码后的代理地址，仍可能漏掉密码。Bot Token 本身单独替换，且错误只回显给管理员。 |
| A-06 | 设计取舍 | `favicon.ico` 在管理员配置外部 `http(s)` 图标时会 302 到外部地址。这是自定义站点图标功能；目标由管理员填写，不构成普通访客可利用的开放重定向。 |
| A-07 | 设计取舍 | 未登录的 `GET /api/admin/status` 会返回 `setup_done` 和博客/后台域名，用于登录页和首次安装判断；域名不是密钥，管理后台仍要求登录。 |
| A-08 | 残余风险 | `/site/test` 仍会请求 `127.0.0.1:{app_port}/healthz` 和 Caddy 监听端口（`Host` 为目标域名）。`app_port` 是后台配置，目标路径固定为 `/healthz`，只回显状态码；C-13 已阻断可指向任意内网地址的公网探测。 |
| A-09 | 设计取舍 | 整站备份包含留言的 `email` 与 `ip_mask` 明文，这是为了让换机恢复后留言数据完整；备份文件本身必须按敏感数据保管，不放进公开仓库。 |
| A-10 | 角色设计 | `viewer` 可以读取仪表盘、健康页和内容列表，但不能写；这是「只读管理员」的既定权限模型，写接口都额外 `require_cap`。 |
| A-11 | 已知限制 | 防扒站基于 UA / Referer / Sec-Fetch-Site，UA 可以伪造；它的目标是提高批量镜像成本，不是认证或访问控制。 |
| A-12 | 低风险 | Turnstile 通行 Cookie 和后台会话 Cookie 的 `Secure` 属性会参考 `Origin` / `X-Forwarded-Proto`，以兼容证书未生效时的 HTTP 访问。浏览器跨站请求不能伪造 `Origin`；能控制这些头的攻击者已经能直接访问 HTTP 源站。 |
| A-13 | 本地开发保留 | `site_config.validate_host()` 允许 `localhost`，用于本机安装 / 开发；`/site/test` 的公网测试现在会拒绝 localhost（C-13），保存本地域名仍可用。 |

---

## 八、第二轮修改文件

```text
AUDIT.md
server/app/admin_core.py
server/app/admin_health.py
server/app/admin_site.py
server/app/common.py
server/app/security.py
```

---

## 九、第三轮复核：相册相框与侧栏精简

本轮复核范围是 PR #82 合并后的相册相框、侧栏「最近照片」移除，以及相关接口和文档。结论：未发现新的高危安全漏洞；修复 3 个文档 / 性能 / 维护问题，并补了一处可访问性细节。

### 9.1 已修复

| ID | 类型 | 问题 | 处理 |
| --- | --- | --- | --- |
| D-01 | 文档 | `README.md` 仍写着「侧边栏友链与『最近照片』」，但友链已是独立页面，最近照片块也已移除 | 改为「独立友链页与相册页」；同步更新 `main.py` 里的首帧注释 |
| P-01 | 性能 | `/api/stats`、`/api/site/meta` 和 SSR 首帧仍调用 `get_album_summary()` 生成最多 6 条最近照片；前台已不再渲染这些数据，30 秒统计轮询会重复白查 | 三处改为 `get_album_summary(preview=0)`；`preview <= 0` 时只查总数，不再查照片列表 |
| M-01 | 维护 | 侧栏块移除后，`.side-block` / `.side-block-head` 已无任何节点使用 | 删除对应死样式 |
| A-14 | 可访问性 | 相册卡片同时把 caption 写进 `img.alt` 和下方 `.album-cap`，屏幕阅读器会重复读 | 有 caption 时 `img.alt = ''`，交给可见说明文字命名；无 caption 时保留「相册照片」 |

P-01 的公开 JSON 仍保留 `album.preview` 字段（空数组），只减少查询和传输量，不改变字段结构。

### 9.2 已知限制 / 本轮不处理

- **相册图片布局抖动（低）**：`albumCard` 仍保留 `width=480 height=360` 作为加载前的占位比例，但相框已改为按图片原始比例展示。竖图或超宽图加载完成后高度会变化，可能产生轻微 CLS。彻底修复需要在上传时保存图片宽高并让接口返回，属于数据模型改动。
- **不等高网格**：照片保留原始比例后，同一行卡片高度可能不同，行下方会留白。这是「不裁切照片」的设计取舍；若要整齐网格，需要统一裁切或改成瀑布流。
- 前两轮记录的 A-01～A-13 仍按原结论保留，未在本轮重复处理。

### 9.3 验证

- `python3 -m compileall -q server/app` 通过。
- `server/static` 下全部 JS `node --check` 通过。
- `install.sh`、`scripts/*.sh` 的 `bash -n` 通过。
- `blog.css` 经 PostCSS + selector parser 解析，无坏选择器。
- `git diff --check` 通过。
- FastAPI TestClient（临时空库 + 1 条相册照片）：`/api/stats` 与 `/api/site/meta` 均为 `200`，`album.count=1`、`album.preview=[]`；`/api/album` 仍返回 1 条照片；SSR 首帧 `__SITE_BOOT__` 中预览为空。
- `get_album_summary(6)` 仍返回 1 条预览，兼容旧的预览调用；`get_album_summary(0)` 返回计数且不查照片列表。

### 9.4 本轮修改文件

```text
AUDIT.md
README.md
server/app/community.py
server/app/main.py
server/app/public.py
server/static/blog/blog.css
server/static/blog/blog.js
server/static/blog/index.html
```

---

## 十、第四轮：管理后台入口收敛

复核确认：博客域名 + `/admin` 能打开后台登录页，本身不是鉴权漏洞，但会让独立管理域名的隔离效果变弱，也会扩大登录页在公网博客域名上的暴露面。

### 10.1 调整

- 配置了独立 `admin_host` 时，博客域名上的 `/admin`、`/admin/...` 使用 `307` 跳转到管理域名对应路径，并保留 query string。
- 单域名部署（未配置 `admin_host`）保持原行为：`/admin` 直接提供后台登录页。
- 服务器本机 `http://localhost` / `http://127.0.0.1` / `[::1]` 仍保留后台页面，用于管理域名 DNS / 证书故障时通过 SSH 隧道应急登录。
- 后台 API `/api/admin/*` 的鉴权、登录限流、Origin 校验、Passkey / Turnstile 能力不变；本调整只收敛后台页面的入口来源。
- `README.md` 同步更新应急登录说明（本机或 SSH 隧道，而不是公网博客域名）。

### 10.2 结论

- 知道 `/admin` 仍然不能直接进入后台；真正的权限边界仍是登录会话 + `require_cap`。
- 该调整把「公网博客 origin 上的后台登录页」收敛为「管理域名 origin」，降低同源 XSS / CDN 规则差异带来的会话暴露面。
- 单域名部署不受影响；独立管理域名部署需要管理员知道本机应急入口。
- `GET /api/admin/status` 的未登录信息暴露（A-07）仍保留，属于登录页需要的低风险信息。

### 10.3 验证

- FastAPI TestClient（`admin_host` 已配置）：
  - `https://blog.example.com/admin` → `307`，`Location: https://admin.example.com/admin`
  - `https://blog.example.com/admin/?x=1&y=2` → `307`，query 完整保留
  - `https://admin.example.com/admin` → `200 text/html`
  - `http://127.0.0.1:8080/admin` → `200 text/html`
  - `https://blog.example.com/api/admin/status` → `200`（API 不受页面跳转影响）
- 单域名部署（未配置 `admin_host`）：`https://blog.example.com/admin` → `200 text/html`。
- `python3 -m compileall -q server/app` 通过。

### 10.4 本轮修改文件

```text
AUDIT.md
README.md
server/app/main.py
```

---

## 十一、IP 脱敏开关与智能自动封禁

本轮把「后台永远只看脱敏 IP」和「单请求评分 ≥ 6 就自动封禁」两处硬编码改成可配置、可解释的运行时行为。两项功能都默认保持保守：脱敏默认开启，智能自动封禁默认关闭。

### 11.1 IP 脱敏可关闭

- 新增设置 `ip_mask_enabled`（默认 `1`）。后台「存储、隐私与自动封禁」卡片提供开关，和原有的自动备份 / 自动封禁一起保存。
- `visit_log.ip_mask` 仍然**始终**保存脱敏值；关闭脱敏只在后台读取接口时返回完整 IP：
  - `/api/admin/visits` 增加 `ip_display` 与顶层 `ip_masked`，`ip_mask` 保持脱敏值以兼容旧客户端；
  - 后台访客表按开关显示「IP（脱敏）」或「IP（完整）」，并切换顶部提示 chip；
  - 封禁 API 仍只按 `visit_log.id` / `ip_raw` 查找，不受展示层影响。
- 留言新增 `comments.ip_raw` 列：关闭脱敏时新留言同时保存完整 IP，后台按当前开关决定显示完整 / 脱敏；重新开启脱敏后仍能隐藏。历史留言（本轮之前）只保存了脱敏值，无法还原，属于不可逆的既有数据。
- 设置导出 / 整站备份白名单、开关清洗集合、`SettingsPayload`、GET / PUT 全部同步；整站备份在键为空时写入显式默认 `1`，避免恢复默认备份后把脱敏静默关掉。

### 11.2 智能自动封禁

旧逻辑：`malicious and score >= 6` 的单请求启发式，容易被一个扫描请求触发，也挡不住低频慢速目录扫描。

新逻辑（`security.assess_ip`）：

1. 每个通过 `VisitGuardMiddleware` 记录的非静态请求先进入进程内滑动窗口；
2. 同一 IP 至少 6 次请求后才做第一次库内聚合，之后最多 5 秒评估一次，避免被高频请求拖成每个请求一条 SQL；
3. 聚合最近 15 分钟的 `visit_log`，按以下信号累计风险分：
   - 请求数（12 / 30 / 80 / 200 次分别加分）；
   - 敏感路径命中（`/.env`、`/.git`、`/wp-login` 等）与脚本后缀探测；
   - 路径分散度；
   - 扫描器 UA、空 UA 比例；
   - 风险请求数、404 / 4xx 比例；
   - `visit_geo` 中的机房 / 代理 / 移动网络画像：机房 +3、代理 +2，移动网络且非机房 -1。
4. 常规条件是「窗口内至少 12 次请求、风险分 ≥ 10、且至少有一种明确攻击性信号（敏感路径 / 脚本探测 / 扫描器 UA / 多个风险请求 / 多个 4xx）」；另外「扫描器 UA + 至少 3 次敏感路径」「至少 6 次敏感路径」或「至少 6 次脚本后缀 + 至少 3 次 4xx」是极高置信度组合，达到对应次数即可封禁，避免快速打完 6~11 个请求就停的扫描器溜掉。正常读者短时间刷新、搜索引擎正常抓取、仅有高频但没有攻击信号的访问不会封禁。
5. 封禁原因写入 `ip_blocks.reason`，包含窗口请求数、敏感路径次数、扫描器 / 机房 / 代理信号和风险分，后台可直接看到「为什么封」。仍然只封 `/32` 或 `/128`，不自动扩大到网段；本机 / 内网永远不参与。

机房 / 家宽画像来自 `geo` 模块：`visit_geo` 新增 `is_hosting`、`is_proxy`、`is_mobile`、`asn`、`org`、`details_at`。优先用 ipapi.co 的国家 / ASN / org 关键词近似判断；失败时回退 ip-api.com 的 `hosting` / `proxy` / `mobile` 布尔字段。可疑 IP 会进入单线程、有上限的补查队列，不阻塞响应；`geo_lookup=0` 时完全不查外网，智能封禁只使用本地日志信号。

### 11.3 默认值与兼容性

- `ip_mask_enabled` 默认 `1`：升级后行为与旧版一致，后台仍显示脱敏 IP。
- `auto_block` 默认仍是 `0`：不打开开关就不会自动封禁；打开后从旧单请求逻辑切换为智能评估。
- `visit_log` 增加 `(ip_raw, ts)` 索引；老库启动时自动补 `visit_geo` / `comments` 列，不需要手工迁移。
- 新增 `ip_mask_enabled` 到设置导出、整站备份、开关清洗与设置页；旧备份没有该键时按「脱敏开启」处理。

### 11.4 已知限制 / 可接受风险

- 机房 / 家宽判断是**启发式**：ipapi.co 没有布尔 `hosting` 字段时依赖 ASN / org 关键词，可能把少数云厂商的转售 IP 判成家宽，或把企业专线判成机房；它只作为辅助加分，不是封禁的唯一依据。`geo_lookup=0` 时该信号缺失，不影响其他信号工作。
- 自动封禁是 IP 级别，不处理 NAT / 共享出口；同一出口后的其他访客可能被一起封禁。这是避免慢速扫描的必要取舍，管理员仍可在「IP 封禁管理」里立即解封。
- 关闭脱敏后，完整 IP 会出现在后台页面和留言数据中；这是管理员主动选择的行为，管理后台仍受登录、权限点和同源校验保护。历史留言无法还原完整 IP。
- 关闭脱敏时新留言的完整 IP 会随留言长期保存（不适用访客日志的 48 小时保留期），直到留言被删除；介意长期保存可保持默认脱敏。
- 整站备份仍只导出 `comments.ip_mask`，不额外导出 `comments.ip_raw`；恢复后留言按脱敏值显示，避免备份文件成为完整 IP 的泄露渠道。
- 进程内滑动窗口在服务重启后清空；重启后的前 6 次请求不会触发聚合评估，但下一次达到条件后仍会读取数据库里的最近 15 分钟日志，不会丢失证据。

### 11.5 验证

- `python3 -m compileall -q server/app` 通过。
- `server/static` 下全部 JS `node --check` 通过。
- 临时空库 + 老库迁移：`visit_geo` / `comments` 新列自动补齐，`idx_visit_ip_ts` 存在。
- 直接调用 `security.assess_ip`：
  - 100 次正常文章访问 → `block=False`；
  - 12 次敏感路径 + 扫描器 UA + 机房画像 → `block=True`，原因包含敏感路径 / 扫描器 / 机房；
  - 单次敏感路径 → `block=False`。
- 直接调用 `admin_sec.list_visits`：脱敏开启时 `ip_display` 为 `198.51.*.*`，关闭后为完整 `198.51.100.12`，`ip_mask` 字段始终脱敏。
- 直接调用 `admin_core.get_settings` / `put_settings`：`ip_mask_enabled` 默认 `True`，PUT 后落库为 `"0"` / `"1"`。
- 直接调用 `comments.admin_list_comments`：关闭脱敏时显示 `comments.ip_raw`，重新开启后显示 `ip_mask`。
- `VisitGuardMiddleware` 模拟 6 次 `/.env` 扫描请求（扫描器 UA）：生成 `created_by='auto'`、CIDR 为 `/32` 的智能封禁记录；100 次正常文章访问不封禁。
- `git diff --check` 通过。

### 11.6 本轮修改文件

```text
AUDIT.md
README.md
server/app/admin_core.py
server/app/admin_sec.py
server/app/comments.py
server/app/db.py
server/app/geo.py
server/app/main.py
server/app/security.py
server/static/admin/admin.js
server/static/admin/index.html
```

## 十二、国产平台扫描器与链接预览识别加固

### 12.1 背景

第十一章的风控已经能识别 sqlmap / nuclei / nmap 这类英文扫描器，也能用「无 Cookie、无 Accept-Language、`Accept` 为空或 `*/*`」区分微信 / QQ 的一次性链接预览。但仍然存在三个缺口：

1. 国产安全扫描、云厂商巡检和网络空间测绘的 UA 没有进 `SCANNER_UA_SIGNS`，`score_request` 里还有一份更短的 UA 内联清单，容易与常量漂移；
2. 国产 App 不只微信 / QQ 会预取链接，钉钉、飞书、微博、抖音 / 头条、知乎、支付宝、夸克、百度 App 也会；其中 `DingTalkBot-LinkService/1.0` 和社区实测的 `QQ-URL-Preview/1.0` 属于链接预览，`DingTalkBot-SecurityService/1.0` 属于安全扫描，分开归档；
3. 扫描器可以故意在微信 / QQ UA 上补 Cookie、Accept-Language，绕过只靠请求头的预览判断，然后去扫 `/.env`、`/wp-login.php`。

本轮只做「高精度识别 + 可解释日志 + 开关可控」，不改变正常读者和搜索引擎的访问。

### 12.2 三类判定

| 档位 | 典型 UA / 特征 | 默认行为 | 日志理由 |
| --- | --- | --- | --- |
| 明确扫描器 | `AliyunSecBot/Aliyun`、`AliyunSecBot/Nutch-*`、`Alibaba.Security.Heimdall`、`DingTalkBot-SecurityService/1.0`、`Baidu-YunGuanCe-ScanBot`、`Goby`、`afrog`、`Vulmap`、`pocassist`、`crawlergo`、`xray`、`FOFA`、`Shodan`、`Censys`、`Quake`、`ZoomEye`、`DayDayMap`、`0.zone` | `risk_scan_block=1` 时 403 | `扫描器 UA：<特征>` |
| 明确国产预览 bot | `QQ-URL-Preview/1.0`、`DingTalkBot-LinkService/1.0` | `risk_preview_block=0` 时只记录；开启后 403 | `链接预览抓取：QQ / 钉钉` |
| 国产 App 内置浏览器 | 微信 `MicroMessenger`、QQ `MQQBrowser` + `QQ/`、企业微信 `wxwork`、钉钉 `DingTalk`、飞书 `Lark/` / `ChannelName/Feishu`、微博 `Weibo (`、抖音 `aweme_` / `ByteDanceWebView`、头条 `NewsArticle/`、知乎 `ZhihuHybrid`、支付宝 `AlipayClient`、夸克 `Quark/`、百度 App `baiduboxapp` | 无 Cookie、无 Accept-Language，且满足「`Accept` 为空 / `*/*`」或「没有 `Sec-Fetch-*` / `Sec-CH-UA`」才视为预览；`risk_preview_block=0` 时只记录 | `链接预览抓取：微信/QQ` 等 |

搜索引擎不在扫描器清单里：`Baiduspider`、`Sogou web spider`、`360Spider` / `HaosouSpider`、`YisouSpider`、`PetalBot` / `AspiegelBot`、`ToutiaoSpider`、`QuarkBot`、`KuaishouSpider` 等正常抓取不会被 `RiskGuardMiddleware` 拦截，也不会因为 UA 被自动封禁；`site_guard.SEARCH_BOT_TOKENS` 同步补上 `HaosouSpider`、`ToutiaoSpider`、`QuarkBot`、`KuaishouSpider`，防扒站会按搜索引擎放行。`Bytespider` 仍按普通爬虫处理，不加入搜索放行名单。

### 12.3 伪装扫描

新增 `security.detect_inapp_scanner(headers, path)`：

- 先看路径，命中 `_SUSPICIOUS_PATHS`（`/.env`、`/.git`、`/wp-login`、`/phpmyadmin`、`/actuator` 等）、脚本后缀（`.php` / `.asp` / `.aspx` / `.jsp` / `.cgi`）或 `..` / `%2e%2e` 才继续；
- 再看 UA 是否属于微信 / QQ / 钉钉 / 飞书 / 微博 / 字节 / 知乎 / 支付宝 / 夸克 / 百度 App 家族；
- 命中后写入 `扫描器 UA：伪装<平台>访问敏感路径`，受 `risk_scan_block` 控制。

这样即使扫描器给微信 UA 补上 Cookie 和 Accept-Language，只要它去扫敏感路径，仍然会被识别；正常读者访问文章页不会命中路径规则。

### 12.4 单一 UA 来源

`security.score_request()` 原来内联了一份更短的扫描器 UA 列表，和 `SCANNER_UA_SIGNS` 不一致。现在改为直接遍历 `SCANNER_UA_SIGNS`，`detect_scanner`、`assess_ip`、`score_request` 三处共用同一份名单，避免以后只加一处导致日志评分和拦截行为不一致。

### 12.5 开关与兼容性

- `risk_scan_block` 默认 `1`：明确扫描器和「伪装 App UA + 敏感路径」默认拦。
- `risk_preview_block` 默认 `0`：国产 / 通用链接预览默认只记录，不拦；需要时在后台「设置 → 验证与风控 → 拦截国产平台链接预览抓取」打开。
- 两个开关仍然走原来的 `turnstile` 设置保存链路，导出 / 导入 / 整站备份 / 设置重置都已包含这两个键，不需要数据库迁移。
- `RiskGuardMiddleware` 继续跳过 `/static`、`/media`、`/favicon`、`/healthz`、`/robots`、`/api/admin`、`/admin*` 和管理域名，后台不会被自己的风控挡住。

### 12.6 验证

- 直接调用 `security.detect_scanner()`：`AliyunSecBot`、`Alibaba.Security.Heimdall`、`DingTalkBot-SecurityService`、`Goby`、`afrog`、`Vulmap`、`Quake`、`ZoomEye` 命中；普通 Chrome、`curl/8` 不命中。
- 直接调用 `security.detect_preview()`：
  - 微信 UA + 无 Cookie / 无 Accept-Language + `Accept: */*` → `tencent`；
  - 微信 UA + `Accept: text/html` 且没有 `Sec-Fetch-*` / `Sec-CH-UA` → `tencent`（覆盖只发 text/html 的预览）；
  - 同一微信 UA + Cookie、Accept-Language 或 `Sec-Fetch-Mode` → `None`；
  - `QQ-URL-Preview/1.0`、`DingTalkBot-LinkService/1.0` 即使带 Accept-Language 也命中；`DingTalkBot-SecurityService/1.0` 走扫描器判定，不被预览开关重复拦截；
  - 钉钉、飞书、微博、抖音 / 头条、知乎、支付宝、夸克、百度 App UA 在无请求头时分别命中对应标签；
  - 普通 Chrome 不命中。
- 直接调用 `security.detect_inapp_scanner()`：微信 UA + `/.env` 命中；微信 UA + `/post/hello` 不命中；普通 Chrome + `/.env` 不命中。
- `TestClient` + 临时空库：
  - `risk_scan_block=1`、`risk_preview_block=0`：微信 UA 访问 `/.env` → 403，理由含 `扫描器 UA：伪装微信/QQ`；访问 `/post/hello` → 200；
  - `risk_preview_block=1`：微信 UA 访问 `/post/hello` 且无 Cookie / Accept-Language → 403，理由为 `微信/QQ 链接预览抓取`；补上 Cookie 或 Accept-Language → 200；
  - 普通 Chrome 访问 `/.env` 和 `/post/hello` 均不被风控 403（仍按正常访问日志评分）；
  - `Baiduspider`、`Sogou`、`360Spider`、`HaosouSpider`、`YisouSpider`、`ToutiaoSpider`、`QuarkBot`、`KuaishouSpider` 访问 `/` 均不 403。
- `python3 -m compileall -q server/app`、`server/static` 下全部 JS `node --check`、`git diff --check` 通过。

### 12.7 已知限制

- 微信 / QQ / 微博 / 抖音 / 飞书等平台**没有公开、稳定的独立预览抓取 UA**，只能靠「App 家族 UA + 请求头特征」判断；平台改版后可能漏判，需持续观察访客日志。
- `QQ-URL-Preview/1.0` 来自社区实测而非腾讯官方文档；`DingTalkBot-LinkService/1.0` 有公开 UA 库记录，但平台也可能随时更换。
- UA 可以伪造，本文的识别不是认证，也不是访问控制；它的目标是提高批量扫描 / 预览抓取的成本，并让管理员能从日志里看懂「为什么拦」。
- 没有做 IP 反向解析或云厂商 IP 段校验；搜索爬虫的伪造风险仍由原有防扒站 / 自动封禁策略处理，本轮没有把搜索引擎 UA 加入扫描器名单。
- 预览开关默认关闭，打开后仍可能把极少数「不带 Cookie 的 App 内置浏览器首次访问」当成预览；拿不准时保持关闭，或只开扫描器拦截。

### 12.8 本轮修改文件

```text
AUDIT.md
README.md
server/app/main.py
server/app/security.py
server/app/site_guard.py
server/static/admin/index.html
```

## 十三、第三轮沙箱实测：管理域名绕过闸门修复（2026-12-14）

本轮在既往结论（无可远程利用的认证绕过 / SQL 注入 / 路径穿越 / 存储型 XSS）之上，用隔离 venv + FastAPI TestClient / ASGI scope 直测做了 9 轮沙箱实测（认证、权限、CSRF、SQL 注入、路径穿越、XSS、上传、备份导入、限流、性能、安全头），累计 230+ 项检查，并跑 `bandit`、`pip-audit`、Python/JS/Shell 语法检查。静态扫描无新问题（`pip-audit` 无已知漏洞；bandit 告警逐项复核仍为既有判定，见 SECURITY_REVIEW 的 B501/B324/B608 结论）。新确认 2 个缺陷并已修复：

### 13.1 F-1（中）：管理域名 / Host 头绕过封禁、维护模式与风控闸门

**现象**：`VisitGuardMiddleware`（IP 封禁）、`SiteGuardMiddleware`（维护模式 + 防扒站）、`RiskGuardMiddleware`（扫描器 / 预览抓取）都以「请求 Host 判定为后台域名」为由整体放行全部路径。攻击者直接访问管理域名（或直连源站自设 `Host: admin.<域名>`）即可：

- 被封 IP 继续读取 `/api/posts`、`/api/search`、`/api/tags`、`/api/stats`、`/api/site/meta`、`/api/comments`、`/api/albums` 等全部公开数据接口，还能 `POST /api/comments` 继续发留言（封禁形同虚设）；
- 维护模式开启期间照常读取博客全部内容接口（维护页只是前台装饰）；
- 扫描器 / 镜像工具（sqlmap、HTTrack 等）绕过 RiskGuard 与防扒站批量抓取。

**根因**：三道闸门把「管理域名」当成整体豁免，而 `TurnstileMiddleware` 的类注释早已明确正确策略——「后台页面和 /api/admin 不拦；但后台域名上的公开数据接口仍受入口验证，避免用 Host 头或管理域名绕过验证直接读文章 / 标签 / 统计」。四套策略不一致，Turnstile 之外的三道闸门留了绕行通道。

**修复**（`server/app/main.py`）：新增 `_public_data_api(path)`——`/api/` 下除 `/api/admin`、`/api/turnstile` 之外的公开数据接口在**任何域名**上都受各闸门约束；管理域名只豁免后台操作面（面板页面、`/static`、`/media`、后台与人机验证接口），与 Turnstile 的后台域名资产策略完全一致：

- 封禁：被封 IP 在管理域名上公开数据接口 403，面板 / `/api/admin` / 静态 / 媒体保持可达（自救解封链路不变，含博客域名 `/admin` 307 跳转）；
- 维护模式：管理域名公开数据接口返回 503；面板 / 静态 / 媒体可用（后台媒体库需要），熔断时管理员能进后台关掉；
- 风控 / 防扒站：扫描器与镜像工具在管理域名上访问公开数据接口同样 403；面板页与静态 / 媒体不拦；搜索引擎放行策略不变。

**已知取舍**：`/media/<id>` 在管理域名上对被封 IP 仍可读（后台媒体库依赖同源媒体资源；与 Turnstile 的后台域名 `/media` 豁免一致）。拿到媒体需先知道 ID（ID 来自已被拦截的公开接口），残余风险低，接受为运维可用性让步。

### 13.2 F-2（低）：`_host_scope` 单域名前缀误判

**现象**：`_host_scope()` 在未配置博客域名时用 `host.startswith("admin")` 判定后台，`adminx.example.com`、`administrator.example.com` 等任意主机名会被误判为后台域名，进而跳过三道闸门（F-1 修复前还会把后台面板页面暴露在任意主机名下）。配置了 `admin_host` 但未配置 `blog_host` 时同样误判。

**修复**：配置了任一域名时一律精确匹配，不做前缀猜测；两个域名都未配置（开发 / 端口直连）时只把 `admin.` 子域当后台入口。攻击者再伪造 `Host: adminx.*` 会按博客侧正常受闸门约束。

### 13.3 复核结清的既往疑问

- **首页 boot JSON 含原始字符串**：`window.__SITE_BOOT__` 由 `json.dumps(...).replace("</", "<\\/")` 生成，`</script>` 无法逃逸（HTML 注释序列在 `</` 全量转义下也无法闭合脚本）；前端 `applySiteInfo` 全部经 `textContent` 消费，头像 URL 经 `_safe_avatar_url` + 显示图片 MIME 白名单校验。判定：非漏洞。
- **`site_config.save` 后 `CONFIG` 不同步**：设计如此。`data/site_config.json` 是 desired state，root 助手应用成功后才写 `config.json`，进程按 mtime 热加载（每请求 + 3s 循环）。测试断言前提不成立，非漏洞。
- **`admin_site.py` TLS `verify=False`**：`_check_through_caddy` 只连固定的 `127.0.0.1:<port>` 本机 Caddy（internal/origin 模式证书本就可能不被系统信任），`_pinned_healthcheck` 只连预解析固定的 IP 且只读状态行，目标不可由请求参数控制。维持 SECURITY_REVIEW 既有判定，非漏洞。
- **`/static/../` 归一化后落 SPA 兜底返回 200**：请求路径在进入路由前被客户端/协议栈归一化成 `/app/main.py` 之类，落入 SPA 兜底返回首页 HTML；`_safe_join` 对真正的穿越请求（如 `%2e%2e`）返回 404，无源码泄露。信息级，不改。
- **测试数据陷阱（记录以免误报）**：`203.0.113.x` 等 RFC 5737 文档地址被 Python `is_private` 归为内网，`is_self_ip` 直接跳过，用它测封禁永远不会命中；`python-httpx` 默认 UA 命中防扒站的 `httpx/` 抓取工具词，裸 TestClient/httpx 请求会被防扒站先拦。沙箱测试须用公网 IP + 显式浏览器 UA。

### 13.4 回归验证

新增回归套件（60 项，全部通过）：F-1/F-2 修复有效性（封禁 / 维护 / 风控 / 防扒站 × 博客 / 管理域名 × 公开接口 / 面板 / 静态 / 媒体矩阵，含被封 IP 自救解封链路、Turnstile 策略一致性）+ 核心功能冒烟（setup、登录、文章 CRUD、公开列表 / 详情 / 搜索、留言、仪表盘、CSRF 跨站 Origin 403、媒体、备份导出、Passkey、首页 SSR、管理域名面板渲染）。既往 7 套审计脚本全部重跑，差异仅两类：① 断言「绕过存在」的用例按预期翻转（修复生效）；② 既有测试数据 / 前提问题（13.3 所列）与修复前 A/B 完全一致，无新增回归。`compileall` / `node --check` / `bash -n` / `git diff --check` 通过。

### 13.5 本轮修改文件

```text
AUDIT.md
server/app/main.py
```

## 十四、全仓复查：事件循环阻塞与建号竞态专项（2026-12-14）

本轮在既往 13 轮结论（无可远程利用的认证绕过 / SQL 注入 / 路径穿越 / 存储型 XSS）之上做全仓复查，工具面：`compileall` / `node --check`（全部 JS）/ `bash -n`（全部脚本）全绿；`ruff --select F82,B` 无未定义名（F82=0），B 系告警均为 B904/B008 风格项；`bandit` 95 条与既往判定一致（B501/B324/B608/B603 维持 SECURITY_REVIEW 结论）；`pip-audit` 无已知漏洞。手工复查覆盖 `thumbs`（解码炸弹 64MB/60Mpx 双上限+并发信号量）、`media_store`（流式落盘+大小闸+MIME 归一）、`telegram`（token/代理密码打码）、`frontend_export`、`admin_cf`、`geo`（urlopen 仅固定 ipapi.co 主机、线程池内）、`xray`（subprocess 参数数组、sleep 均在 `_xray_call`/to_thread 内）、前端 `innerHTML` 注入点（blog.js/admin.js 全部 `esc()` 或纯数字）、ReDoS 嵌套量词（0 处）、重定向目标（favicon=白名单设置值、`/admin` 跳转=固定 admin_base 拼接，无开放重定向）。新确认缺陷 5 项，全部修复：

### 14.1 G-1（中）：批量重置密码仍持写锁逐个 PBKDF2（PR#100 修复回归）

PR#100 为 `bulk_action_accounts` 加了「事务外批量预计算哈希」，但因同一文件的并行编辑竞态，循环体的替换丢失：预计算成了死代码（`reset_pw` 建好没人用），循环里仍是 `security.hash_password(new_pw)` 逐个计算——最多 1000 账号 ≈ 200 秒 `BEGIN IMMEDIATE` 写锁 + 事件循环假死的原始缺陷仍在。本轮补上循环体替换（`new_pw, new_hash = reset_pw[uid]`），并实测 20 账号批量重置 1.4s、事件循环不再阻塞。

### 14.2 G-2（中）：PBKDF2 全面移出事件循环

登录 / setup / 批量重置之外，还有 5 处 PBKDF2（每处 ~0.2s/次）在 async handler 里同步执行，撞库脚本或大站批量操作会把整个后台冻住：

| 位置 | 原状 | 修复 |
| --- | --- | --- |
| `admin_sec.change_password` | 校验旧密码 + 生成新哈希 ~0.4s 全在事件循环 | 两次 `asyncio.to_thread`；校验失败不白算新哈希 |
| `admin_sec.create_account` | 建号哈希在事件循环 | 哈希先算好再进写事务 |
| `admin_sec.create_accounts_bulk` | **逐行**哈希（100KB 文本 ≈ 数百行 = 分钟级冻结） | 解析→线程池批量哈希→写事务只做检查+插入 |
| `admin_sec.update_account` | 哈希在 `BEGIN IMMEDIATE` 写锁内 | 哈希先于事务 |
| `admin_passkeys.password_finish` | 重置密码哈希在事件循环 | `asyncio.to_thread` |

同批修复：`build_backup_payload()`（整库 JSON 序列化，大站几十 MB）与 `restore_from_bundle()`（64MB 解析 + 快照 + 整库替换）从 4 个调用点（备份下载 / 发 TG / 自动备份 / 迁移导出流 / 两个导入接口）全部移入线程池——原先导入一份 64MB 备份会把全站冻结数十秒。

### 14.3 G-3（低）：同名建号竞态

`create_account` / `create_accounts_bulk` 的「查重 + 插入」原先没有事务包裹：并发建同名账号时两个请求都可能通过查重，其一以 IntegrityError 500 收场（或绕过查重）。现按 setup（P1-1）的同款方案加 `BEGIN IMMEDIATE`，检查+插入原子。并发实测 6 线程建同名账号：1×200 + 5×409。

### 14.4 G-4（低）：改密 / 重置密码的会话保留漏影子 cookie

`change_password` / `update_account` / `password_finish` 的「保留当前会话」只认单个 cookie 值：浏览器带同名影子 cookie 时会把「当前会话」误删（表现：改完密码立刻被踢回登录页）。统一改为 `common.session_tokens()` 全量保留。

### 14.5 结清的上轮待办与误报

- 上轮记录的「媒体 MD5 标签 `check_file()` 每 5 秒全量重算」：**代码中不存在**（记忆误报，全仓检索无 `check_file`/MD5 去重逻辑），撤销该待办。
- 其余低优先待办维持 SECURITY_REVIEW 5.3/5.4 既有取舍（`post_js` 沙箱、媒体签名 URL、相册全表 COUNT、change-password 单次哈希——最后一项本轮已修）。

### 14.6 回归验证

4 套沙箱回归全绿：`test_regress.py` 64 项（PR#100 基线重建）、`test_login_fixes.py` 22 项（DNS 不阻塞 / 影子 cookie / 第二次登录）、`test_r14_fixes.py` 33 项（本轮修复验证 + 15 组边界模糊无 5xx）、`test_r14_race.py` 9 项（并发 setup / 并发同名建号 / 并发改密登录）。`compileall` / `node --check` / `bash -n` 通过。

### 14.7 本轮修改文件

```text
AUDIT.md
server/app/admin_core.py
server/app/admin_passkeys.py
server/app/admin_posts.py
server/app/admin_sec.py
server/app/storage_migrate.py
```
