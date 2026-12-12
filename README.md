# 我的博客

一个面向小磁盘 VPS 的自托管博客：**FastAPI + SQLite + 原生前端 + Caddy**，一条命令完成部署。博客前台与管理后台使用两个独立域名、同一套后端；媒体可以存到 Telegram，VPS 只负责中转和少量缓存。

- 仓库：<https://github.com/elysianki4225-png/blog-l-ui>
- 许可：[MIT](LICENSE)
- 没有在线热更新：升级时重跑安装脚本，数据目录会保留

```bash
curl -fsSL https://raw.githubusercontent.com/elysianki4225-png/blog-l-ui/main/install.sh | sudo bash
```

---

## 亮点

- **一条命令部署**：自动安装依赖、生成域名（也可用 nip.io 临时域名）、配置 HTTPS、systemd、防火墙和 Caddy。
- **前后台分离**：博客域名与管理域名各用一张证书；配置独立管理域名后，博客域名下的 `/admin` 会跳转到管理域名，管理域名故障时可在服务器本机用 `127.0.0.1:<端口>/admin/` 应急登录。
- **写给中文阅读**：暖纸 + 墨色前台、Material 3 后台、全文搜索、标签、分页、封面、文章级 CSS/JS、音视频与 B 站 / YouTube 内嵌。
- **媒体不占本地磁盘**：可把图片、视频、音频和文件存进 Telegram，访客通过 `/media/<id>` 由 VPS 代理；大文件自动分片。
- **适合低配机器**：SQLite WAL + FTS5，连接用完即关；列表只查摘要，媒体可按需流式读取。
- **可维护**：备份/恢复、导入前快照、账号角色、登录审计、站点自检、Cloudflare 集成、CORS、Turnstile、维护模式。

---

## 快速开始

### 环境要求

- 一台有 root 权限的 VPS，**80 / 443 端口可用**。
- 支持 Debian / Ubuntu（apt 系）和 Rocky Linux（dnf 系）；具体版本以 `install.sh` 头部说明为准。
- 可以准备自己的域名，也可以直接回车使用 `<随机前缀>.<公网IP>.nip.io`。
- 建议先放行云安全组的 80 / 443；安装过程会写入 `/opt/myblog`、Caddy 配置和 `myblog` systemd 服务。

### 交互式安装（推荐）

```bash
curl -fsSL https://raw.githubusercontent.com/elysianki4225-png/blog-l-ui/main/install.sh | sudo bash
```

脚本会依次询问：

| 项目 | 说明 |
| --- | --- |
| 博客域名 | 留空则自动探测公网 IP，分配 nip.io 域名 |
| 管理后台域名 | 使用自有域名时默认 `admin.<博客域名>` |
| Let's Encrypt 邮箱 | 可留空 |
| Telegram Bot Token | 可留空，之后在后台绑定 |

确认后脚本会自动完成部署。安装脚本会把自身先缓存到 `/tmp`，随后忽略挂断信号，因此手机 SSH 断线通常不会中断安装。

### 全自动安装

```bash
curl -fsSL https://raw.githubusercontent.com/elysianki4225-png/blog-l-ui/main/install.sh \
  | sudo BLOG_DOMAIN=blog.example.com \
         ADMIN_DOMAIN=admin.example.com \
         LE_EMAIL=ops@example.com \
         MYBLOG_ASSUME_YES=1 bash
```

留空 `BLOG_DOMAIN` 即使用 nip.io 方案。若在已有安装上重跑，必须加 `MYBLOG_ALLOW_REINSTALL=1`。

### 部署进度页

默认在 `http://<服务器IP>/?token=<一次性令牌>` 提供实时进度页：显示当前步骤、状态、耗时和日志；80 被占用时改用 8081，切到 Caddy 前会迁移到 8088，成功部署后自动关闭。

进度页有一次性令牌保护（安装日志里会打印完整地址，令牌也接受 `MYBLOG_STATUS_TOKEN` 固定）；介意暴露的话可以设置 `MYBLOG_STATUS_PORT=0` 关闭。部署失败时页面会保留，修复后重跑安装即可。

### 环境变量

| 变量 | 作用 |
| --- | --- |
| `BLOG_DOMAIN` / `ADMIN_DOMAIN` | 博客 / 管理后台域名；留空自动使用 nip.io |
| `LE_EMAIL` | Let's Encrypt 通知邮箱 |
| `TG_BOT_TOKEN` / `TG_CHAT_ID` | 安装时预绑定 Telegram 媒体存储 |
| `MYBLOG_HOME` | 安装目录，默认 `/opt/myblog` |
| `MYBLOG_PORT` | 后端监听端口，默认 `8080` |
| `MYBLOG_STATUS_PORT` | 进度页端口，默认 `80`；`0` 表示关闭 |
| `MYBLOG_STATUS_TOKEN` | 固定进度页访问令牌（默认随机） |
| `MYBLOG_SELF_IPS` | 追加「服务器自己的 IP」，逗号分隔；避免访问统计误记本机 |
| `MYBLOG_MAX_BACKUP_MB` | 整站备份导入上限，默认 `64`，最高 `512` |
| `MYBLOG_ASSUME_YES=1` | 跳过确认 |
| `MYBLOG_DRY_RUN=1` | 只演练，不修改系统 |
| `MYBLOG_ALLOW_REINSTALL=1` | 允许在已有安装上重跑，保留 `data/` 和域名配置 |
| `FORCE_PORTS=1` | 80/443 被占用时停止冲突服务（可能影响同机其它站点，慎用） |
| `ZEROSSL_EAB_KID` / `ZEROSSL_EAB_HMAC_KEY` | 可选：追加 ZeroSSL 作为第三 ACME 签发源 |
| `CADDY_VERSION` | 强制指定 Caddy 版本 |
| `PIP_INDEX_URL` | 自定义 PyPI 源 |
| `REPO_TARBALL` | 自定义代码包地址（fork / 分支） |
| `MYBLOG_RAW_URL` | 管道模式下缓存安装脚本的地址 |

---

## 安装之后

部署完成会输出两个地址：

```text
博客前台  https://blog.example.com
管理后台  https://admin.example.com
```

首次打开管理后台会引导创建管理员账号和密码，之后进入：

1. **外观与资料**：站点名、头像、个人资料、主题、备案号。
2. **站点与访问**：域名、端口、TLS / Cloudflare，以及「测试是否可用」。
3. **存储与备份**：Telegram 绑定、媒体存储位置、备份/恢复。
4. **账号与权限**：创建编辑、副管理员或只读账号。

如果管理域名暂时打不开，可在服务器本机（或通过 SSH 隧道）打开：

```text
http://127.0.0.1:8080/admin/
```

例如先在本地终端建立隧道：

```bash
ssh -L 8080:127.0.0.1:8080 用户名@服务器地址
```

然后访问 `http://127.0.0.1:8080/admin/`。这是本机应急入口，和独立管理域名是同一个后端、同一套账号；公网博客域名下的 `/admin` 会跳转到管理域名，单域名部署不受影响。

### 升级

本项目不提供在线热更新，也不会在后台自动拉取 GitHub 代码。

```bash
# 先备份
sudo tar czf ~/myblog-data-$(date +%F).tar.gz -C /opt/myblog data

# 重跑安装脚本，保留 data/ 与 config.json
sudo MYBLOG_ALLOW_REINSTALL=1 bash /opt/myblog/install.sh
```

### 卸载

```bash
# 保留数据
l-ui uninstall --keep

# 连数据一起删除（不可恢复）
l-ui uninstall --purge
```

也可以直接运行 `sudo bash /opt/myblog/scripts/uninstall.sh --keep` 或 `--purge`。

---

## l-ui 管理命令

安装后可直接在 SSH 输入 `l-ui` 打开交互式管理台。命令大小写不敏感。

| 命令 | 作用 |
| --- | --- |
| `l-ui` | 打开交互式菜单 |
| `l-ui status` | 服务、健康检查、HTTPS 状态 |
| `l-ui start` / `stop` / `restart` | 启停后端与 Caddy |
| `l-ui logs` | 查看最近日志 |
| `l-ui blog` / `admin` / `urls` | 查询访问地址 |
| `l-ui deploy` | 查看安装 / 部署进度 |
| `l-ui password` | 交互式重置管理员密码 |
| `l-ui factory-reset` | 创建 / 重置应急账号 `root`，生成一次性随机强密码（仅应急） |
| `l-ui uninstall` | `--keep` 保留数据；`--purge` 连数据一起删除 |
| `l-ui help` | 帮助 |

常用系统命令：

```bash
systemctl status myblog
journalctl -u myblog -f
systemctl reload caddy
```

### 忘记管理员密码

三种方式：

1. 登录后台 → **设置 → 修改我的密码**（需要当前密码）。
2. 终端执行 `l-ui password`，或 `sudo python3 /opt/myblog/scripts/reset_admin_password.py 用户名 新密码`。
3. 执行 `l-ui factory-reset` 创建应急账号 `root` 并记下屏幕显示的一次性随机密码，登录后立刻改密码。

重置密码会同时解除该账号的禁用状态，并清空它的登录会话。

---

## 功能

### 博客前台

- 暖纸 + 墨色视觉，桌面侧栏 / 手机抽屉，支持左右滑动开合手机侧栏。
- 亮色、暗色、跟随设备三种模式，多套配色；尊重系统「减少动态效果」。
- SQLite FTS5 全文搜索，标题、正文、标签都可搜；标签筛选、分页和页码直达。
- 每篇文章可有独立封面、自定义 CSS 和（仅管理员可写的）自定义 JS；可在后台一键置顶，置顶文章会排在博客首页最前面。
- Markdown 渲染、代码块、图片、音频播放器；B 站 / YouTube 视频点击后再加载 iframe。
- 首页公告、广告位、ICP 备案号、关于页、访问统计；关于页可填写长简介、公开邮箱、个人网站和社交链接；一句话签名沿用个人资料里的简介。
- 独立友链页与相册页；相册页支持按相册分组筛选、分页加载和原图灯箱。
- 文章级 JS 会经过服务端和前端双层限制，不能读取 cookie、存储或发起网络请求。

### 管理后台

- 四级角色：管理员、副管理员、编辑、只读；服务端按权限点拦截。
- 文章编辑器：Markdown 实时预览、草稿/发布、置顶、标签、封面、媒体插入、AI 起草提示词；粘贴 B 站 / YouTube 分享链接会自动提取视频 ID（支持短链、手机分享文案与 iframe 片段）。
- 媒体库：本机 / Telegram 双存储，支持互相迁移和打包下载全部媒体。
- 友链与相册：友链可排序、启用/停用；相册支持多个分组，可从设备上传或从媒体库选择，相册上传的照片也会进入媒体库，媒体库上传不会自动加入相册，可写说明和调整排序。
- 站点与访问：博客 / 管理域名独立配置，端口、TLS 模式、Cloudflare 小黄云、CORS、前端导出、互联网档案馆同步。
- 安全与登录：登录审计、会话设备下线、Passkey / WebAuthn、Turnstile、维护模式、IP 封禁；访客 IP 脱敏可关闭，自动封禁按 IP 维度智能评估（均可开关）。
- 网络与代理：Telegram 请求可单独走 SOCKS5 / HTTP(S) 代理；可选安装 Xray，默认不安装。
- 运行状态：磁盘、数据库、缓存、可写文章估算、配置冲突提醒。
- 备份：整站 JSON（含友链、相册与相册分组）、仅设置 JSON、自动推送 Telegram、导入前数据库快照。

### 媒体与 Telegram

- 存储位置可选：**自动 / 始终 Telegram / 始终服务器磁盘**。
- 未绑定 Bot 时自动落本机磁盘；大文件不会静默落盘，会明确提示先绑定 Telegram。
- ≤ 20MB 走 Bot API；> 20MB 自动切成 16MB 分片存 Telegram，单文件上限 2GB。
- 访客读取统一走 `/media/<id>`，不暴露 `t.me` 链接；小文件进可调容量的本地 LRU 缓存，大文件按 HTTP Range 直接从 Telegram 逐片流式中转。
- 可在后台把媒体从本机迁到 Telegram，或反向迁回；迁移成功后删除来源侧数据。

> 代理与 Xray 只用于恢复你自己的正常访问。在部分国家和地区，使用代理、VPN 或类似工具可能受到限制；是否使用由你决定并自行承担后果，本项目不提供节点，也不代理第三方流量。

### 安全与隐私

- PBKDF2-SHA256 密码哈希；HttpOnly、SameSite 会话 Cookie。
- 后台写操作校验 Origin；管理页面禁止被 iframe 嵌入，并附带 CSP、`no-store`、`Referrer-Policy`。
- 登录限流与失败锁定；修改密码、禁用账号、删除账号都会清理会话。
- 访客原始 IP 默认只保留 48 小时（可调），后台默认只显示脱敏 IP 和每日轮换的匿名标记；可在「存储、隐私与自动封禁」里关闭脱敏，关闭后仅后台可见完整 IP（历史留言仍保持当时保存的脱敏值）。
- 关闭脱敏时，新留言的完整 IP 会随留言保存到删除留言为止，不适用访客日志的 48 小时清理；介意长期保存可保持默认脱敏。
- 智能自动封禁默认关闭；开启后按 IP 聚合最近 15 分钟的高频访问、敏感路径 / 脚本探测、扫描器 UA、4xx 比例和机房 / 代理特征，达到阈值才封禁，不再「单请求评分 ≥ 6 就封」。
- 风控拦截默认只拦明确自报的扫描器（含阿里云安全扫描、钉钉安全扫描、Goby / xray / FOFA / Quake / ZoomEye 等），并识别「伪装成微信/QQ/钉钉 UA 扫敏感路径」的请求；国产平台链接预览抓取默认只记录、不拦，可在后台开关。搜索引擎抓取（百度 / 搜狗 / 360 / 神马 / 头条 / 必应 / Google 等）不受影响。
- 本机、内网、回环和服务器自身公网 IP 不计入访客日志、不评分、不自动封禁。
- 支持 IPv4 / IPv6 / CIDR 封禁、批量粘贴、导出清单；管理后台永远不受封禁影响。

### Cloudflare 与 HTTPS

- Caddy 按 **Let's Encrypt → BuyPass →（可选 ZeroSSL）** 自动回退签发，证书自动续期。
- Cloudflare SSL 可分别选择：HTTP + Flexible、自签 HTTPS + Full、自动证书 + Full (strict)、Origin CA 源站证书。
- 套小黄云后按 Cloudflare 官方 IP 段还原访客真实 IP；每个域名可独立选择橙云 / 灰云和回源端口。
- 支持只测试博客入口或只测试管理入口，检测 DNS、证书、Caddy 路由、公网访问和 cf-ray。

---

## 数据与备份

运行时数据默认在 `/opt/myblog/data/`：

| 内容 | 位置 | 说明 |
| --- | --- | --- |
| 文章、账号、设置、统计 | `data/blog.db` | SQLite，WAL 模式 |
| 本地媒体 | `data/localmedia/` | 选择磁盘存储或未绑定 Telegram 时使用 |
| 代理缓存 | `data/proxycache/` | Telegram 媒体的本地 LRU 缓存，可调容量 |
| 备份 | `data/backups/` | 导入前快照，自动保留最近两份 |
| 站点配置 | `config.json` | 域名、端口、进程配置 |
| 实例密钥 | `data/secret_key` | 仅本机使用 |

后台的「备份与数据」可以：

- 下载 / 推送整站 JSON（文章、媒体索引、设置、统计、封禁，不含密码和 Token）。
- 整站 JSON 导入默认上限 64MB（导出不设上限）；站点较大时可用 `MYBLOG_MAX_BACKUP_MB` 调高（最高 512）。
- 只导出 / 导入设置。
- 导入前自动快照当前数据库。
- 打包下载全部媒体 + 文章与媒体索引（`.tar.gz`，流式生成，不占服务器临时磁盘）。

**升级或重装前，务必先备份 `data/`。**

---

## 架构

```text
浏览器
  │
  ├── https://blog.example.com ──┐
  └── https://admin.example.com ─┤ Caddy :443（自动证书 / 按域名反代）
                                  ▼
                        127.0.0.1:8080  FastAPI（单进程）
                          ├── 博客 SPA + /api
                          ├── 管理 SPA + /api/admin
                          ├── /media/<id> → 本地文件 / Telegram 代理
                          └── SQLite（WAL、FTS5）
```

- **后端**：Python + FastAPI + SQLite FTS5。
- **前端**：原生 HTML / CSS / JS，无构建步骤；设计 token 和图标内联，字体自托管。
- **入口**：Caddy 终止 TLS，按 Host 分发到同一个 FastAPI 进程；管理域名与博客域名共用账号体系。
- **媒体**：本机磁盘或 Telegram；VPS 只做代理，不暴露 Telegram 原始链接。

---

## 常见问题

### 证书签发失败 / Let's Encrypt 限流？

Caddy 会按 Let's Encrypt → BuyPass →（可选 ZeroSSL）自动换 CA。排查：

```bash
journalctl -u caddy -n 80 --no-pager
l-ui deploy
```

确认域名 A/AAAA 记录指向本机，云安全组和防火墙放行 80 / 443。nip.io 是公共解析服务，频繁重装容易触发 Let's Encrypt 限流；可以改用自有域名，或配置 `ZEROSSL_EAB_KID` / `ZEROSSL_EAB_HMAC_KEY` 后重跑。

### 博客能打开，管理后台打不开？

先确认管理域名本身；如果管理域名打不开，再在本机（或 SSH 隧道）访问 `http://127.0.0.1:8080/admin/`：

- 本机能打开：后端正常，检查管理域名的 DNS、证书和 Caddy 日志。
- 本机也不能打开：用 `l-ui status` 看服务，`l-ui admin` 看地址和探测结果。

### Telegram 的 20MB 限制怎么处理？

Bot API 单文件下载上限约 20MB。项目把 **> 20MB** 的文件切成 16MB 分片存进 Telegram，播放/下载时按 Range 现场重组；单文件最大 2GB。未绑定 Telegram 时，> 20MB 的上传会被明确拒绝，不会偷偷写满 VPS 磁盘。

### 没有域名可以装吗？

可以。安装时博客域名留空，脚本会探测公网 IP 并分配 `blog-xxxx.nip.io` / `admin-xxxx.nip.io`；证书和 HTTPS 仍会正常工作。

### 数据在哪里？怎么迁移？

先备份 `/opt/myblog/data/`，再到新机器安装，最后恢复 `data/` 或使用后台 JSON 备份。整站 JSON 不含密码、Token 和代理地址；媒体原文件请用后台「打包下载」或直接备份 `data/localmedia/`。

---

## 本地开发

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r server/requirements.txt

MYBLOG_HOME="$PWD/data/devhome" PYTHONPATH=server \
  uvicorn app.main:app --reload --host 127.0.0.1 --port 8080
```

首次打开 `http://127.0.0.1:8080/admin/` 创建管理员账号。开发数据写在 `data/devhome/`，不会影响生产数据。

---

## 目录结构

```text
install.sh                 # 一键部署脚本
scripts/
  l-ui.sh                  # l-ui 管理命令
  reset_admin_password.py  # 密码重置 / 应急恢复
  uninstall.sh             # 卸载
  site_apply.sh            # root 助手：应用站点配置与 TLS
server/
  app/                     # FastAPI 后端
  static/
    admin/                 # 管理后台
    blog/                  # 博客前台
    shared/                # M3 样式、图标、Markdown、主题、字体
data/                      # 运行时数据（已 gitignore）
config.json                # 站点配置（运行时生成）
```

---

## 许可与致谢

项目代码使用 [MIT](LICENSE)。

- 正文字体 **霞鹜文楷 Lite**（LXGW WenKai Lite）以 SIL Open Font License 1.1 授权；本项目只做网页显示用的子集化 WOFF2，许可全文见 `server/static/shared/fonts/OFL.txt`。
- 前台视觉语言参考 [One Among Us](https://github.com/one-among-us/web)（MIT），已按本项目的文章列表、侧栏和阅读页重新实现。
