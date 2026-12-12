# 全仓代码审计报告

- 审计日期：2026-12-09
- 基线：`main` @ `91eee18`
- 审计方式：逐文件静态审阅 + Python / JavaScript 静态检查 + `TestClient` 接口实测 + `jsdom` 前台路由冒烟 + 真实备份导入导出演练
- 结论：**未发现可远程利用的认证绕过、SQL 注入、路径穿越或存储型 XSS**；共确认 **8 个真实缺陷**，均已在本分支修复并做了回归验证。另有一批低风险 / 设计取舍项列在文末，避免后续重复报告。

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
server/app/admin_passkeys.py
server/app/admin_posts.py
server/app/community.py
server/app/main.py
server/app/passkeys.py
server/app/storage_migrate.py
```

## 六、剩余风险

1. 整站备份导入仍有 64MB 默认上限；更大的站点需要设置 `MYBLOG_MAX_BACKUP_MB`。这不是无界导入，避免小内存 VPS 被大 JSON 拖垮。
2. Telegram Bot API 的 `getFile` 约 20MB 下载限制仍在，超大备份从 Telegram 拉回可能失败；本地文件导入不受此限制。
3. 设置导入对 `author_avatar` / `favicon_url` 只做字符串清洗，没有校验「媒体库中确实存在且是可展示图片」。指向不存在的站内媒体会显示破图，但不会造成路径穿越或代码执行；属于低风险数据完整性问题。
4. 整站备份中的媒体 `id` / `local_path` 允许畸形值进入数据库；`safe_local_media_path` 会阻止越界路径，访问时返回 404，不会读系统文件，但可能留下坏媒体记录。
5. 本轮没有引入完整单元测试框架；上述回归均为脚本化实测，后续若增加 CI，建议把「22MB 备份往返」「只改标题保留正文」「45 张缩略图不限流」「Passkey begin 429」固化成自动测试。
