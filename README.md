# 我的博客

**把一个完整的中文自托管博客，变成一条命令就能部署的事。**

项目面向个人站长与小型内容站：用 **FastAPI + SQLite + 原生 HTML/CSS/JavaScript + Caddy** 构成一套轻量、可审计、可自己掌控的数据栈。安装器负责系统依赖、HTTPS、反向代理、systemd 与首次启动；你不必先搭 Docker 集群、不必手工拼 Nginx 配置，也不需要 Node 前端构建链。

安全方面，我们不靠一句「绝对安全」营销：从网络入口、账号权限、会话、浏览器安全头、滥用控制到文件权限和备份，各层尽量采用保守默认值。**很安全，不等于没有风险；很简单，也不等于免维护。** README 会把能力和边界都讲清楚，方便你决定是否适合自己的站点。

- 仓库：<https://github.com/elysianki4225-png/blog-l-ui>
- 许可：[MIT](LICENSE)
- 数据目录默认 `/opt/myblog/data/`
- 不提供后台在线热更新；升级重跑安装器，数据与站点配置保留

---

## 为什么用它

- **从零部署少操心**：安装脚本引导填写博客域名、管理域名、邮箱和 Telegram 配置，自动准备依赖、服务、Caddy 与证书。没有域名也可使用 nip.io 临时域名。
- **博客和后台分开入口**：可使用两个独立域名，但仍由同一个应用和账号体系管理。博客域名访问 `/admin` 会转去后台域名。
- **小型 VPS 也能跑**：Python 应用 + SQLite，无需 Redis、MySQL、消息队列或常驻 Node 服务；文章正文不塞进媒体数据库 BLOB，大文件可交给 Telegram 存储。
- **不用先学前端工具链**：前后台是原生 HTML/CSS/JS，源码直接部署，无 npm install、打包和前端构建产物。
- **有完整日常运维入口**：`l-ui` 管理命令、systemd 日志、健康状态、备份恢复、密码应急重置和安装进度页，不必每次都手改系统配置。
- **安全是多层设计，不是万能承诺**：TLS、专用服务用户、服务端权限校验、登录防护、Passkey、Turnstile、CSP、安全头、IP 管理、数据备份等互相补位；会在后文列出已知限制。

---

## 30 秒快速开始

在一台有 root 权限、80/443 端口可用的 Debian/Ubuntu 或 Rocky Linux VPS 上执行：

```bash
curl -fsSL https://raw.githubusercontent.com/elysianki4225-png/blog-l-ui/main/install.sh | sudo bash
```

按提示输入域名（留空可走 nip.io 方案），确认安装后等待完成。安装器会输出博客与后台地址，以及首次管理员初始化用的 8 位数字授权码；打开后台创建管理员时输入该授权码即可开始写文章。授权码只应保存在可信的终端/密码管理器中，不要贴到公开日志或聊天里。

> 生产环境建议先检查安装脚本内容和版本，再执行；域名解析及云厂商安全组也要允许 80、443 入站。安装完成后请立即做一次备份并妥善保存管理员凭据。

### 环境要求

- Debian / Ubuntu（apt 系）或 Rocky Linux（dnf 系）；具体支持版本以 `install.sh` 当前说明为准。
- root 权限，至少可用的 80 与 443 端口；如用 Cloudflare 橙云，请确保 DNS、回源端口和 SSL 模式相互匹配。
- 自有域名，或安装时留空由脚本探测公网 IP 并生成 `<随机前缀>.<IP>.nip.io` 地址。
- 磁盘空间取决于数据库、日志和本地媒体；选择 Telegram 媒体存储可以显著减少 VPS 对象文件占用，但仍会使用有限缓存和数据库空间。

### 交互式安装

```bash
curl -fsSL https://raw.githubusercontent.com/elysianki4225-png/blog-l-ui/main/install.sh | sudo bash
```

脚本会询问博客域名、管理后台域名、Let's Encrypt 邮箱和可选 Telegram Bot Token。自有博客域名通常可使用 `admin.<博客域名>` 作为管理域名。确认后自动安装并启动服务。

安装器会缓存自身后继续运行；SSH 断线通常不会中断正在执行的安装。部署进度页默认提供带随机令牌的临时地址，显示步骤、状态、耗时和日志；成功后关闭。可用 `MYBLOG_STATUS_PORT=0` 关闭进度页。

### 无交互安装

```bash
curl -fsSL https://raw.githubusercontent.com/elysianki4225-png/blog-l-ui/main/install.sh \
  | sudo BLOG_DOMAIN=blog.example.com \
         ADMIN_DOMAIN=admin.example.com \
         LE_EMAIL=ops@example.com \
         MYBLOG_ASSUME_YES=1 bash
```

无自有域名时可省略 `BLOG_DOMAIN` 和 `ADMIN_DOMAIN`，使用 nip.io。已有安装上重跑时必须显式指定 `MYBLOG_ALLOW_REINSTALL=1`，避免误覆盖现有站点。

### 安装变量

| 变量 | 默认 / 作用 |
| --- | --- |
| `BLOG_DOMAIN` / `ADMIN_DOMAIN` | 博客与后台域名；留空自动采用 nip.io 方案 |
| `LE_EMAIL` | ACME 证书通知邮箱，可留空 |
| `TG_BOT_TOKEN` / `TG_CHAT_ID` | 安装时预绑定 Telegram 媒体存储，可之后在后台配置 |
| `MYBLOG_HOME` | 安装目录，默认 `/opt/myblog` |
| `MYBLOG_PORT` | FastAPI 本机监听端口，默认 `8080` |
| `MYBLOG_STATUS_PORT` | 临时安装进度页端口，默认 `80`；`0` 表示关闭 |
| `MYBLOG_STATUS_TOKEN` | 可选自定义进度页令牌（32–128 位字母、数字、`_`、`-`）；默认生成 256 位随机令牌。自定义值也应使用高熵且不要复用密码 |
| `MYBLOG_SELF_IPS` | 追加服务器自身 IP，逗号分隔，避免本机访问被记为访客 |
| `MYBLOG_MAX_BACKUP_MB` | 整站 JSON 导入上限，默认 `64` MB，最高 `512` MB |
| `MYBLOG_MAX_BACKUP_JSON_TOKENS` / `MYBLOG_MAX_BACKUP_JSON_DEPTH` | 备份 JSON 结构复杂度上限，默认 `1,000,000` 个结构 token / `128` 层；大型站点按内存情况调整，分别最高 `5,000,000` / `256`。数组记录逐条解析，不再把整个备份展开成 Python 对象树；单条记录不能超过 `MYBLOG_MAX_BACKUP_MB` 上限 |
| `MYBLOG_ASSUME_YES=1` | 跳过安装确认提示 |
| `MYBLOG_DRY_RUN=1` | 只演练安装流程，不修改系统 |
| `MYBLOG_ALLOW_REINSTALL=1` | 允许在已有安装上重跑，保留数据目录和域名配置 |
| `FORCE_PORTS=1` | 80/443 被占用时停止冲突服务；可能影响同机其他网站，谨慎使用 |
| `ZEROSSL_EAB_KID` / `ZEROSSL_EAB_HMAC_KEY` | 可选 ZeroSSL ACME 账户参数 |
| `CADDY_VERSION` | 指定 Caddy 版本 |
| `PIP_INDEX_URL` | 自定义 Python 包索引源，必须使用 HTTPS；地址从进程参数中隐藏 |
| `REPO_TARBALL` | 自定义源码包地址，例如 fork 或特定分支 |
| `MYBLOG_RAW_URL` | 管道模式下安装器缓存自身时使用的地址 |
| `REPO_SHA256` | 自定义 `REPO_TARBALL` 时必需：提供 64 位 SHA-256 才会解压；默认本仓库源码包仍通过 HTTPS 下载，建议发布时也固定哈希 |
| `CADDY_SHA256` | 可选：指定 Caddy 下载文件 SHA-256 |

---

## 安装完成后

安装器会输出类似地址：

```text
博客前台  https://blog.example.com
管理后台  https://admin.example.com
```

首次打开后台，先输入安装器显示的一次性 8 位数字授权码，再按页面引导创建管理员账号。若丢失授权码，可在服务器执行 `sudo python3 -c 'import json; print(json.load(open("/opt/myblog/config.json"))["setup_token"])'` 查看。建议第一时间：

1. 设置强且唯一的管理员密码，保存到密码管理器。
2. 到「站点与访问」检查博客域名、后台域名、HTTPS 与 Cloudflare 状态。
3. 到「安全与登录」检查登录保护、会话和 IP 管理选项；启用 Turnstile 前先配置 Site Key 与 Secret Key。
4. 到「存储与备份」绑定 Telegram（如需要），并制作一次整站备份。
5. 新建其他管理员前先规划角色，只授予工作需要的最小权限。

### 管理域名故障时的应急入口

如果后台域名的 DNS、证书或 Caddy 路由暂时异常，可在 VPS 本机或 SSH 隧道访问：

```text
http://127.0.0.1:8080/admin/
```

建立 SSH 隧道示例：

```bash
ssh -L 8080:127.0.0.1:8080 用户名@服务器地址
```

然后在本机浏览器打开 `http://127.0.0.1:8080/admin/`。这是同一后端的应急入口，不是额外的一套账号。**不要把应用端口改成公网监听来替代 SSH 隧道。**

---

## 博客功能

### 访客前台

- 中文阅读体验：暖纸与墨色视觉，桌面侧栏、手机抽屉及触控滑动；支持亮色、暗色、跟随系统和多套配色。
- 尊重系统「减少动态效果」偏好。
- SQLite FTS5 全文搜索，支持标题、正文和标签；标签筛选、分页和页码直达。
- Markdown 文章、代码块、封面、图片、音频播放器；可嵌入 B 站和 YouTube 视频，点击后再加载播放器 iframe。
- 首页公告、广告位、ICP 备案号、关于页、访问统计；关于页支持个人资料、邮箱、网站与社交链接。
- 友链页与相册页；相册支持分组筛选、分页加载、原图灯箱和排序。
- 文章阅读计数会按文章与客户端 IP 在一段时间内去重，避免重复刷新持续写入计数。

### 管理后台

- **四级角色**：管理员、副管理员、编辑、只读。角色能力由后端 API 执行校验，不依赖前端是否显示按钮。
- **文章管理**：Markdown 编辑与预览、草稿/发布、置顶、标签、封面、媒体插入、AI 起草提示词；可识别 B 站和 YouTube 分享链接、短链、手机分享文本与 iframe 片段。
- **媒体库**：本地或 Telegram 存储、相互迁移、批量下载；媒体可用于文章，也可由相册引用。
- **友链与相册**：排序、启用/停用、多相册分组、说明和照片管理。
- **站点配置**：博客/后台域名、端口、TLS 与 Cloudflare、小黄云、CORS、前端静态导出和互联网档案馆同步。
- **安全与登录**：登录审计、会话管理与设备下线、Passkey/WebAuthn、Turnstile、维护模式、IP 封禁和自动风控。
- **网络与代理**：Telegram 请求可选 SOCKS5 / HTTP(S) 代理；可选安装 Xray（默认不安装）。代理/VPN 的使用需遵守当地法律与服务条款，本项目不提供节点。
- **运行状态**：磁盘、数据库、缓存、可写文章估算和配置冲突提示。
- **备份**：整站 JSON、仅设置 JSON、Telegram 推送备份、导入前数据库快照，以及流式打包媒体。

### Telegram 媒体存储

媒体可选择自动、始终 Telegram 或始终服务器磁盘：

- 未绑定 Telegram 时，小文件可以按策略保存到本地；大文件不会静默写满磁盘，会明确提示配置存储。
- Bot API 下载限制附近的文件按项目策略处理；大于 20 MB 的文件切成 16 MB 分片存储，单文件上限 2 GB。
- 访客始终通过本站 `/media/<id>` 读取，后端按需从磁盘或 Telegram 取回，不把 Telegram 文件地址作为站点媒体 URL。
- 小文件可以进入有容量上限的本地 LRU 缓存；大文件支持按 HTTP Range 分片流式中转，减少完整文件临时落盘需求。
- 后台可在本地和 Telegram 之间迁移；成功迁移后清除来源侧数据。迁移前仍建议备份重要内容。

---

## 安全设计：层层设防，边界说清楚

我们的目标不是宣传「永不被攻破」，而是让常见风险有对应的控制点，并尽量避免单一组件故障就悄悄放行。以下说明描述的是项目设计，不替代服务器操作系统、域名账户、Cloudflare 账户和管理员自身的安全责任。

### 1. 网络与部署边界

- **TLS 由 Caddy 处理**：按域名路由到应用并自动申请、续期证书。博客和后台可使用独立域名，分别检测 DNS、TLS、路由和公网可达性。
- **FastAPI 默认只监听回环地址**：公网流量经 Caddy 转发，减少直接暴露应用端口的机会。生产环境应保留此设计，并用防火墙/云安全组限制不必要的入站端口。
- **专用服务账户**：systemd 以 `myblog` 用户运行，限制服务的系统写入范围；数据目录按服务运行需要设置权限。密码重置工具会在 root 操作数据库后尽力恢复数据文件所有者。
- **管理域名是逻辑隔离，不是物理隔离**：博客和后台共用应用进程、数据库、机器和账号体系。独立域名能减少后台入口曝光，但不能防止已攻陷 VPS、DNS 或管理员账户。
- **可信代理要正确配置**：使用 Cloudflare 等反代时，真实 IP 依赖受信代理链和部署设置；不要无条件信任来自任意公网客户端的转发头。

### 2. 认证、会话与授权

- 管理密码使用 **PBKDF2-SHA256 派生哈希**，数据库不保存明文密码。
- 管理会话使用 HttpOnly、SameSite Cookie；HTTPS 请求使用 Secure 属性。未勾选「保持登录」时使用浏览器会话 Cookie，服务端仍有过期时间兜底。
- 登录失败和限流采用 SQLite 共享窗口计数，保证多进程部署场景下计数不是每个进程各算一份；登录失败达到配置阈值后可触发 Turnstile。
- API 服务端逐请求检查用户身份、角色与能力；只读账号不能因手工调用接口而获得写权限。应将账号权限限制在工作所需范围。
- 修改密码、禁用或删除账号会撤销关联会话；支持审计、查看会话和主动下线。
- Passkey/WebAuthn 提供额外的公钥认证方式。RP ID 与 Origin 校验依赖站点 Host、HTTPS 配置和浏览器 Origin，部署反代时应保持域名与协议设置正确。
- `l-ui password` 通过交互输入密码；密码重置脚本拒绝命令行密码参数，降低密码进入 shell 历史和 `ps` 参数列表的风险。
- `l-ui factory-reset` 创建/重置应急 `root` 管理账号并生成随机一次性密码，只显示一次；登录后应立即修改，并安全保存输出。

### 3. 请求完整性、浏览器和内容

- 后台写操作校验请求来源上下文；会话 Cookie 的 SameSite 属性也提供浏览器侧的额外保护。
- 博客与后台响应分别提供 CSP、安全响应头和适当缓存策略；后台页面设置防 iframe 嵌套策略。管理 API 与用户数据避免被共享缓存意外长期保存。
- CSP 限制脚本、连接和其他资源来源；博客允许 HTTPS 图片/视频及 HTTPS iframe，以支持常见外部媒体；后台只为必要的 Turnstile 流程开放 Cloudflare 来源。
- 头像框 CSS 在浏览器和服务端双重校验：规则必须限定在头像框容器内，仅放行约定的 `my-frame-*` 动画名，不接受任意全局选择器或 `@media` 等全站规则。
- 文章自定义 JS 是创作者功能，会在受限执行环境中运行；它不是抵御恶意文章作者的强安全沙箱。不要把文章发布权限授予不可信用户，也不要把自定义 JS 当成可运行任意不可信代码的隔离容器。
- 外站图片、视频、字体或 iframe 会引入第三方可用性与隐私因素；访问者浏览器可能直接连接相应第三方。请只嵌入可信来源，并按你的隐私告知义务处理。

### 4. Turnstile 与滥用治理

- Turnstile 可用于博客入口、公开 API 高频挑战和管理员登录挑战。配置明确开启而 Site Key/Secret Key 缺失时，受保护流程返回配置错误（fail-closed），不会把缺密钥误当成验证通过。
- IP 封禁支持 IPv4、IPv6、CIDR、批量粘贴与清单导出；后台自身入口不因访客封禁规则而失去管理能力。
- 自动封禁默认关闭；启用后基于一段时间内的访问频率、敏感路径探测、扫描器特征与错误请求等聚合信号判定，尽量不因一个孤立请求就封禁。可识别特征不等于能识别所有攻击者，也可能有误判，应定期检查封禁记录。
- 本机、回环、内网和配置的服务器自身 IP 不作为普通访客统计/自动封禁对象。自动风控计数遇到存储错误会记日志并跳过辅助判定，避免计数故障将普通请求变成应用错误。
- 安装进度页使用令牌校验；令牌不会放进 URL 以外的外部上报，仍建议只在可信网络查看，并在不需要时关闭临时页面。

### 5. 隐私、文件和备份

- 访客日志原始 IP 默认保留 48 小时，可调整；后台默认脱敏展示。关闭脱敏后，新留言可保存完整 IP，直到留言删除，不受访客日志保留期清理。请根据所在地法律、站点隐私政策和实际需要决定是否关闭。
- 删除媒体会清理文章封面、留言图片与相册引用；后台周期任务会清理超过期限且没有被留言引用的孤儿评论图片。
- 整站 JSON 备份不包含密码与敏感 Token，但包含文章、设置等站点数据；它依然是敏感文件。导入前会创建数据库快照。备份请加密保存、限制访问，并定期测试恢复流程。
- 本地媒体备份与数据库备份是两回事：请使用后台媒体打包下载，或单独备份 `data/localmedia/`。Telegram 存储也不等同于完整备份，重要数据应保留独立副本。
- 安装器拒绝未通过官方 checksum 或 `CADDY_SHA256` 校验的 Caddy 二进制；自定义 `REPO_TARBALL` 必须提供匹配的 `REPO_SHA256` 才会解压。默认本仓库源码仍跟随 `main` 通过 HTTPS 下载；生产部署建议固定源码版本与校验和，并通过可信渠道获取校验值。

### 必须知道的安全限制

- **CSP 不是完美沙箱**：为兼容内联脚本和文章自定义 JS，当前仍保留 `unsafe-inline` / `unsafe-eval`。如果你的威胁模型要求完全禁止内联执行，需要先移除相关兼容功能并调整 CSP。
- **公开媒体 ID 不是访问控制**：公开媒体路径使用可枚举 ID。媒体链接不应承载机密文件；敏感资料请勿上传到公开博客媒体库，或采用外部私有存储与访问控制。
- **自托管意味着你负责主机安全**：应用无法替代系统安全更新、SSH 密钥保护、DNS/Cloudflare 账户保护、备份保管和漏洞响应。
- 因此我们可以说「默认配置尽可能安全、日常操作尽可能简单」，但不会声称「绝对安全」或「零维护」。这比一句“军工级、永不被黑”诚实，也更能帮你做正确的安全决策。

---

## Cloudflare 与 HTTPS

- Caddy 按 Let's Encrypt → BuyPass →（可选 ZeroSSL）尝试签发证书并自动续期；证书签发仍要求域名解析、端口和 CA 策略满足条件。
- 支持多种 Cloudflare SSL 回源模式：HTTP + Flexible、自签 HTTPS + Full、自动证书 + Full (strict)、Origin CA 源站证书。请优先选择与实际回源证书匹配的严格模式。
- 套用 Cloudflare 橙云后，应用根据 Cloudflare 官方 IP 段还原客户端 IP；每个域名可独立配置橙云/灰云与回源端口。
- 后台可分别测试博客入口、管理入口，检查 DNS、证书、Caddy 路由、公网访问与 `cf-ray` 等信息。

---

## 管理命令与常用操作

安装后 SSH 登录服务器，运行 `l-ui` 打开交互式管理台。命令大小写不敏感。

| 命令 | 作用 |
| --- | --- |
| `l-ui` | 交互菜单 |
| `l-ui status` | 服务、健康检查与 HTTPS 状态 |
| `l-ui start` / `stop` / `restart` | 启停服务 |
| `l-ui logs` | 查看应用日志 |
| `l-ui blog` / `admin` / `urls` | 查询站点地址 |
| `l-ui deploy` | 查看部署进度 |
| `l-ui password` | 交互式重置管理员密码 |
| `l-ui factory-reset` | 创建应急管理员并生成一次性随机密码 |
| `l-ui uninstall --keep` | 卸载程序但保留数据 |
| `l-ui uninstall --purge` | 删除程序与数据（不可恢复） |
| `l-ui help` | 显示帮助 |

常用系统命令：

```bash
systemctl status myblog
journalctl -u myblog -f
systemctl status caddy
journalctl -u caddy -n 100 --no-pager
systemctl reload caddy
```

### 忘记密码

1. 有权限登录时，在后台「设置 → 修改我的密码」更改。
2. 有服务器 SSH/root 权限时运行 `l-ui password`，按提示输入账号和新密码。
3. 需要应急管理员时运行 `l-ui factory-reset`，记下屏幕上的一次性随机密码，登录后立刻更换。

密码重置会解除目标账号禁用状态并撤销其现有会话。不要把一次性密码发到公开工单、聊天群或日志系统。

### 升级

项目不在后台自动拉取或热替换代码。升级前先备份数据，再从仓库拉取最新安装脚本重跑（或在单独的 git 克隆目录中先 `git pull` 再执行 `bash install.sh`）：

```bash
sudo tar czf ~/myblog-data-$(date +%F).tar.gz -C /opt/myblog data
curl -fsSL https://raw.githubusercontent.com/elysianki4225-png/blog-l-ui/main/install.sh | sudo MYBLOG_ALLOW_REINSTALL=1 bash
```

> 说明：直接执行 `sudo MYBLOG_ALLOW_REINSTALL=1 bash /opt/myblog/install.sh` 会保留现有代码并跳过拉取，仅用于重装依赖与修复 systemd/Caddy 服务配置。

重跑会保留数据目录和 `config.json`。生产环境建议先阅读发布说明，在维护窗口操作，并在升级后检查后台状态与备份。

### 卸载

```bash
l-ui uninstall --keep
l-ui uninstall --purge
```

或执行 `sudo bash /opt/myblog/scripts/uninstall.sh --keep` / `--purge`。`--purge` 会删除站点数据，不可逆；执行前确认备份可用。

---

## 数据布局、备份和恢复

默认数据位于 `/opt/myblog/data/`：

| 路径 | 内容 | 注意事项 |
| --- | --- | --- |
| `data/blog.db` | SQLite 数据库：文章、账号、设置、会话、统计等 | 使用 WAL；做文件级备份时宜停服务或使用 SQLite 一致性备份方式 |
| `data/localmedia/` | 本地存储媒体原文件 | 数据库备份不会自动包含全部原始媒体 |
| `data/proxycache/` | Telegram 媒体本地 LRU 缓存 | 可重建缓存，不应当作唯一原件 |
| `data/backups/` | 导入前快照，自动保留最近两份 | 快照也含站点敏感数据，应限制读取权限 |
| `data/secret_key` | 实例密钥 | 迁移实例时必须一并妥善迁移，避免签名数据失效 |
| `config.json` | 域名、端口和安装配置 | 与 `data/` 一起备份，检查其中是否包含敏感配置 |

后台「备份与数据」支持：

- 导出/导入整站 JSON（文章、媒体索引、设置、统计、封禁等；不包含密码和敏感 Token）。整站 JSON 导入上限默认 64 MB，可通过服务端环境变量 `MYBLOG_MAX_BACKUP_MB` 调整（1–512 MB）；导出不设同样的输入上限。
- 仅导出/导入设置。
- 导入前自动创建当前数据库快照。
- 流式打包下载媒体与文章/媒体索引为 `.tar.gz`，尽量避免把整包临时写入服务器磁盘。
- 可将备份推送到 Telegram。

**建议至少保留两类独立副本：数据库/配置备份 + 媒体原件备份。** 定期在隔离环境验证恢复，而不是只确认“备份文件存在”。

---

## 技术架构

```text
                           ┌──────────────────────┐
浏览器 ── HTTPS ──► Caddy │ TLS / 域名 / 反向代理 │
                           └──────────┬───────────┘
                                      │ 仅本机回环
                                      ▼
                         FastAPI / ASGI（systemd）
                      ┌───────────────┼────────────────┐
                      │               │                │
                   博客 SPA        管理 SPA         公共/管理 API
                      │               │                │
                      └───────────────┼────────────────┘
                                      │
                       SQLite WAL / FTS5 + 媒体索引
                                      │
               ┌──────────────────────┴─────────────────────┐
               ▼                                            ▼
        本地媒体目录                           Telegram Bot API / 分片存储
               │                                            │
               └────────────── /media/<id> 代理读取 ────────┘
```

### 技术栈与职责

| 层 | 技术 | 主要职责 |
| --- | --- | --- |
| Web 入口 | Caddy | TLS 终止、证书申请/续期、按 Host 路由、反代 |
| 应用运行时 | Python、FastAPI、ASGI | REST/HTML 路由、业务规则、中间件、安全检查 |
| 数据库 | SQLite、WAL、FTS5 | 结构化数据、事务、全文搜索、跨进程限流窗口 |
| 前端 | 原生 HTML/CSS/JavaScript | 博客展示、响应式管理后台；无 Node 构建运行时 |
| 进程管理 | systemd | 专用用户、启动/重启、日志收集、服务生命周期 |
| 媒体存储 | 本地文件、Telegram Bot API | 大对象存储、媒体代理、Range/分片读取、迁移 |

应用默认以单机、单 worker 形态运行。SQLite WAL 让读请求与写事务更好地并行，但并不等于无限并发或多机数据库；这套架构优先简洁、低资源和容易备份，适合个人博客与小型内容站。若成为高流量平台，应基于真实负载评估缓存、数据库与多机架构，而不是盲目加 worker。

### 一次页面/API 请求如何处理

1. 浏览器访问博客或管理域名的 HTTPS 地址，Caddy 终止 TLS 并按 Host 转发到 `127.0.0.1:<端口>`。
2. ASGI 中间件依据路径、方法、Host 和配置处理安全响应头、缓存策略、访问风控、Turnstile 与管理入口规则。
3. 管理路由检查会话有效性，再由服务端检查角色/能力；不能靠隐藏按钮代替授权。
4. 业务层读取 SQLite。文章列表按需读取摘要；搜索调用 FTS5；限流窗口保存在 SQLite，避免只依赖单个 Python 进程内存。
5. 媒体请求查询媒体索引，再从本地或 Telegram 取数据；缓存受容量限制，Range 请求可按需转发，不需要把所有远程大文件完整下载到临时目录。
6. 应用根据响应类型设置安全头和缓存控制，返回浏览器。媒体仍由本站 URL 提供，访客不直接拿到 Telegram 原始文件地址。

### 关键部署组件

| 组件/路径 | 作用 | 排查入口 |
| --- | --- | --- |
| `myblog` systemd 服务 | 运行 FastAPI 应用 | `systemctl status myblog`、`journalctl -u myblog -f` |
| Caddy | HTTPS、反代和域名路由 | `systemctl status caddy`、`journalctl -u caddy` |
| `/opt/myblog/data/blog.db` | SQLite 数据库 | 后台备份；文件级备份应考虑 WAL 一致性 |
| `/opt/myblog/data/localmedia/` | 本地媒体 | 后台媒体打包或独立文件备份 |
| `/opt/myblog/data/proxycache/` | 远程媒体缓存 | 可重建，不是唯一媒体副本 |
| `l-ui` | 常用运维包装命令 | `l-ui help` |

刻意不引入 Redis、MySQL、Kubernetes 和消息队列：少几个常驻组件，就少几份配置、升级和故障排查负担。反过来说，这是**单机优先**的架构，不是为横向扩展型大规模业务设计。

---

## 常见问题

### 证书签发失败或遇到 CA 限流怎么办？

检查域名 A/AAAA 记录、云安全组、防火墙和 80/443 端口：

```bash
journalctl -u caddy -n 100 --no-pager
l-ui deploy
```

Caddy 会按 Let's Encrypt → BuyPass →（可选 ZeroSSL）尝试。nip.io 是公共解析服务，反复重装可能碰到 CA 限流；优先使用自己的域名，或配置 ZeroSSL EAB 参数后重试。

### 博客能打开，但管理后台打不开？

检查管理域名 DNS、证书、Caddy 日志；再从 VPS 本机或 SSH 隧道访问 `http://127.0.0.1:8080/admin/`：

- 本机正常：应用基本可用，重点排查后台域名与反代。
- 本机也失败：运行 `l-ui status`，检查 `myblog` 服务日志。

### Telegram 文件大小限制怎么处理？

Bot API 的下载能力存在大小限制。项目对较大文件使用 16 MB 分片并按需读取，单文件上限为 2 GB；未绑定 Telegram 时，大文件会明确拒绝，不会悄悄占满 VPS 磁盘。请勿把 Telegram 当作独立备份的替代品。

### 没有域名能安装吗？

可以。安装时留空域名，安装器会探测公网 IP 并生成 nip.io 主机名；证书能否签发仍取决于公网解析、端口可达和证书机构策略。

### 如何迁移到另一台服务器？

在旧机器备份 `data/`、`config.json` 与媒体原件；在新机器安装后停服务，再恢复文件并确保 `myblog` 用户拥有数据目录。也可使用后台 JSON 备份恢复结构化数据；本地媒体需单独打包/恢复。迁移前后核对 `data/secret_key`，不要把备份放到公开目录。

### 如何开发与验证？

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r server/requirements.txt

MYBLOG_HOME="$PWD/data/devhome" MYBLOG_DEV=1 PYTHONPATH=server \
  uvicorn app.main:app --reload --host 127.0.0.1 --port 8080
```

打开 `http://127.0.0.1:8080/admin/` 初始化本地开发站点；数据写入 `data/devhome/`，不会覆盖生产 `/opt/myblog`。开发环境不要绑定 `0.0.0.0` 暴露到不可信网络。

常用静态检查与测试：

```bash
python -m compileall -q server/app scripts
find server/static -name '*.js' -print0 | xargs -0 -n1 node --check
bash -n install.sh scripts/*.sh
git diff --check
ruff check server/app scripts tests
pytest
```

---

## 目录结构

```text
install.sh                 # 安装、依赖与部署流程
pyproject.toml             # Ruff（兼容 Python 3.9）与 Pytest 配置
docs/
  archive/                 # 历史审计与安全复查报告归档
scripts/
  l-ui.sh                  # SSH 运维命令
  reset_admin_password.py  # 交互式密码重置 / 应急恢复
  uninstall.sh             # 卸载
  site_apply.sh            # root 助手：应用域名与 TLS 配置
server/
  app/                     # FastAPI 应用、路由、中间件与业务模块
  static/
    admin/                 # 后台界面
    blog/                  # 博客前台
    shared/                # 共用样式、脚本、图标、字体
  requirements.txt         # Python 依赖清单
tests/                     # 后端与静态资源自动化测试
data/                      # 运行时数据，已加入 gitignore
config.json                # 安装器生成的站点配置，已加入 gitignore
```

---

## 许可与致谢

项目代码使用 [MIT](LICENSE)。

- 正文字体 **霞鹜文楷 Lite**（LXGW WenKai Lite）以 SIL Open Font License 1.1 授权；项目使用子集化 WOFF2，许可全文见 `server/static/shared/fonts/OFL.txt`。
- 前台视觉语言参考 [One Among Us](https://github.com/one-among-us/web)（MIT），并根据本站的文章列表、侧栏和阅读页重新实现。
