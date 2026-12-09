# 我的博客 · 一键部署系统

> 一条命令，在你的 VPS 上部署一个完整的博客：HTTPS 自动签发、全自动配置、`Material 3` 双主题响应式 UI（博客前台 + 管理后台分离部署），支持把图片/视频落到 Telegram 机器人存储，为小磁盘 VPS 而生。

仓库地址：<https://github.com/elysianki4225-png/blog-l-ui>

```bash
curl -fsSL https://raw.githubusercontent.com/elysianki4225-png/blog-l-ui/main/install.sh | sudo bash
```

---

## 功能一览

### 部署与证书
- 支持 **Debian 11 / Debian 13（兼容 12）· Ubuntu 22.04（兼容 24.04 / 26.04）· Rocky Linux 8 / 9**
- **全自动 HTTPS**：Caddy 按 **Let's Encrypt → BuyPass（免费 CA，无需注册）→ ZeroSSL（可选）** 顺序签发并自动回退，证书自动签发、自动续期；**Let's Encrypt 限流/不可达时自动换 CA，不中断部署**
- **IP 也能 HTTPS**：不想用域名？回车即用 `<随机前缀>.<你的公网IP>.nip.io`，系统自动分配两个独立域名（博客 + 管理后台），各自独立证书
- 也可以输入自己的域名（默认 `admin.<你的域名>` 作为管理端，可自定义）
- 自动探测公网 IP、自动检测 DNS 解析、自动写 Caddyfile、自动配置防火墙（firewalld/ufw）、自动安装 systemd 服务

### 博客前台（用户界面）
- 干净的 Material 3（M3 / Material You）界面，**就叫「我的博客」**，不堆砌不浮夸
- **主题与外观面板**：显示模式（亮色 / 自动 / 暗色）+ **6 套 Monet 风配色**（深海蔚蓝 / 紫雾暮光 / 松柏林翠 / 琥珀暖阳 / 绯红印记 / 黛青碧波），默认浅蓝 + 白；右上角按钮仍是**点一下快速切换**（亮 → 暗 → 跟随设备）；切换时新主题从**右上角以圆形扩散**揭开（浏览器不支持 View Transitions 时用同样的圆形遮罩降级，尊重「减少动态效果」设置）
- **浅蓝 + 白的配色**（Google 风）与**毛玻璃**点缀：顶栏、搜索框、资料卡、文章卡、后台侧栏都是半透明磨砂质感
- **电脑端与手机端分别设计**：桌面是常驻玻璃侧栏（头像 / 名字 / 简介 / 三格统计 / 导航）+ 右侧文章流（宽屏两列）；手机是顶栏 + 可滑出抽屉侧栏 + 吸顶搜索 + 单列轻卡片
- **每篇文章单独的封面**：在编辑器里从媒体库选一张图（或当场上传），列表卡与正文开头都会出现；不设封面就按原来的纯文字卡片显示
- **每篇文章单独的自定义 CSS / JS**：写在文章自己的面板里，CSS 自动包在 `#readerBody { … }` 作用域内（可以写 `& .callout{}` 这种嵌套），不会影响整站；JS 只有**管理员**能保存，服务端会拦掉 `document.cookie`、`localStorage`、`fetch(`、`eval(`、`window.open` 等外泄/跳转写法，前端执行时再套一层「影子变量」把 cookie、存储、网络请求、页面跳转全部关死，所以拿不到访客的登录态。两个框留空即为原行为
- **B站 / YouTube 内嵌播放**：正文里单独一行贴 `https://www.bilibili.com/video/BV…`、`https://youtu.be/…`、`https://www.youtube.com/watch?v=…`，或写 `@bilibili(BV号)` / `@youtube(视频ID)`，就会渲染成带封面的播放卡；**默认不加载 iframe**，访客点了播放才加载（省流量，也不拖慢首屏），B站走 `player.bilibili.com`，YouTube 走 `youtube-nocookie.com`
- **秒级全文搜索**：SQLite FTS5（trigram 分词，中文可搜子串），上万篇文章毫秒级返回
- 文章阅读页：Markdown 渲染（代码高亮基础、图片、列表、引用），阅读量统计
- 文章列表支持**翻页**：上一页 / 下一页、带省略号的页码（1 … 4 5 6 … 20）、直接输入页码跳转；页码写进地址栏（`#/page/3`），刷新 / 分享都停在那一页。另有「关于」页展示管理员资料与站点数据
- 侧栏展示**管理员头像 / 名字 / 个人简介**（后台「外观与资料 → 管理员信息」里随时改；没上传头像时自动使用内置插画占位图，头像上传失败也会自动回退）
- **正方形头像**：头像用圆角方形（不再是圆的），个人资料卡、关于页、后台预览三处一致
- **数据导出 / 导入**：一份 JSON 带走文章、媒体索引、站点设置、访问统计、IP 封禁（不含密码、Token 与代理地址）；可下载到本地或推送到 TG，导入时先自动快照当前数据库（`data/backups/pre-import-*.db`），支持从上传文件或「TG 里最近一次备份」恢复
- **设置单独导出 / 导入（JSON）**：「设置 → 备份与数据」里可以把**只含设置**的 JSON 导出/导入 —— 外观、管理员资料、安全开关、存储偏好、Xray 下载地址等；不含文章、媒体、密码、Token、代理地址，也不含域名 / 端口（换机器不会把自己锁在门外）。导入只覆盖文件里出现的同名项，其他设置保持不动；也可以直接选一份**整站备份文件**，只取其中的 `settings` 部分
- **恢复默认设置**：按「外观与资料 / 安全与验证 / 全部」三档一键还原，不会动管理员账号、文章、媒体和封禁
- **站点与访问**：博客域名与后台域名独立配置、互不影响；源站端口、对外 HTTP/HTTPS 端口都能改；**四种 TLS 模式**覆盖 Cloudflare 三种 SSL 设置 + 直连 —— ①HTTP + Flexible ②自签 HTTPS + Full ③自动证书（Let's Encrypt）+ Full (strict) 或直连 ④**Cloudflare Origin CA 源站证书** + Full (strict)（粘贴 PEM 或选文件即可，先校验证书与私钥配对，私钥落盘 0600、不回显、快到期会提醒）；套了小黄云后自动按 CF 官方 IP 段还原访客真实 IP（`CF-Connecting-IP`），限流 / 封禁 / 日志不会只看到 CF 边缘 IP；支持小黄云（端口自动校验 + 测试时检查 cf-ray）；内置「测试是否可用」体检（DNS / 应用 / 证书 / 源站证书 / Caddy 路由 / 公网 / 小黄云），改完由 root 助手校验并热重载 Caddy，失败自动回滚
- **Cloudflare 域名绑定（小黄云）**：填一个 API Token（`Zone:Read` + `DNS:Edit`，要顺手改 SSL 再加 `Zone Settings:Edit`）就能在后台把博客 / 后台域名一键指向本机 —— 自动探测公网 IP，也可以手填 IPv4 / IPv6 / CNAME；可开 / 关小黄云（橙云 / 灰云），还能顺带把 Zone 的 SSL 模式设成 Flexible / Full / Full (strict) 并开启 Always Use HTTPS。只改这两个主机名的 A / AAAA / CNAME 记录，其它 DNS 记录一条都不碰；Token 只存本机、回显打码、不参与导出
- **跨域访问（白名单 / 黑名单）**：把前台放到别的域名（例如 Cloudflare Pages）时，浏览器会跨域请求本站接口。后台「站点与访问 → 跨域访问」里打开开关，选白名单（只放行列出的来源）或黑名单（只拦列出的来源），支持 `https://*.example.com` 通配；同域名始终放行，后台接口永远不开放跨域
- **导出台前端（Cloudflare Pages 直传）**：后台一键下载 `myblog-frontend-*.zip`，里面就是 Pages 要的结构（`index.html` + `static/` + `_headers` + `_redirects` + 说明），接口地址按当前站点自动填好，拖进 Cloudflare 的 Direct Upload 就能上线；媒体仍由本站提供
- **可选 Cloudflare Turnstile**（免费、点一下就好，不用拼图）：一个总开关 + 三个独立场景 —— ①后台登录失败累计到阈值后要求验证；②博客入口验证（没验证过的访客先看到一页「正在进行安全验证」，过了才进站并默认 120 分钟免验）；③公开接口高频挑战（同 IP 一分钟刷 40 次以上就要求验证，防无脑调用）。没配密钥时自动跳过，不会把站点锁死
- **风控拦截**：高精度识别扫描器 UA（sqlmap / nuclei / nmap / fofa…）直接 403 并记进访客日志；另有可选的「微信 / QQ 链接预览抓取」拦截 —— 只认「没有 Cookie、没有 Accept-Language」的一次性预览请求，正常微信/QQ 浏览器不受影响，两个开关都在后台
- **头像框**：后台「外观与资料 → 管理员信息」里可以选「无」或「自定义」；内置装饰款已经去掉，想要什么效果自己写一小段 CSS（面板里带写法说明、示例、实时预览，保存前后端都会校验，必须限定在头像框作用域内）
- 侧栏**三格统计**（文章 / 总访问 / 今日），导航只有「首页 / 搜索 / 关于」三个真实入口；页脚只留站点名
- 所有图片视频**经你的 VPS 中转**（`/media/<id>`），绝不暴露 `t.me` 链接，国内可正常浏览
- 原生 JS、无框架开销；动画克制，图标是内联 SVG（不依赖 CDN 与在线字体，国内可直接打开）

### 管理后台
- **四级账号权限**：管理员（全部）/ 副管理员（日常运营全部，不能管账号）/ 编辑（只能写文章、传媒体）/ 只读（只能看）。左侧菜单和按钮会按等级自动隐藏，服务端每个接口都按权限点校验（直接调接口也会 403），账号页可直接下拉改角色，批量建号也能指定角色
- **把「设置」拆成多个面板**：外观与资料 / 广告与备案 / 站点与访问 / 安全与登录 / 存储与备份 / 网络与代理，各有独立入口，不再一股脑塞在一页里
- **后台安全加固**：写操作校验 Origin（跨站表单 / fetch 直接 403）· 后台页面 `X-Frame-Options: DENY` + CSP + `no-store` + `Referrer-Policy: no-referrer` · 登录审计（成功 / 失败 / 锁定原因都能查）· 同一 IP + 账号连错 6 次锁 15 分钟 · 「登录设备」可查看 IP / 浏览器并单独下线或一键下线其它设备
- **备案信息（可开关）**：给中国大陆部署用，填 `京ICP备…号-1` 这类备案号并打开开关，博客页脚就出现备案号（跳转工信部备案系统）；首帧服务端直出，不用等 JS
- **博客广告（可开关）**：支持自己写 HTML 广告，也支持接入第三方联盟 —— 列表页 / 文章页两个广告位 + 一个「全站第三方脚本」框；关掉总开关后前台完全不加载广告代码
- **阻止广告拦截器（可开关）**：开启后检测访客的 AdBlock / uBlock，被拦截时用一层提示挡住内容，直到关闭或把本站加入白名单（只在广告开启时生效，正常访客无感）
- **首次进入**管理后台即引导设置管理员账号密码（仅此一次）
- 仪表盘：发布数 / 总访问 / 今日访问 / 近 14 天访问柱状图 / 48h 恶意请求 / 媒体占用 / 系统状态
- 手机端：侧边栏是**可开关的抽屉**（点左上角 ☰ 打开，点遮罩或按 Esc 关闭，背景锁滚动），不挤压、不溢出屏幕
- 文章管理：写、存草稿、发布下线、Markdown 实时预览、图片/视频一键上传插入、**全文秒搜**、分页
- 媒体库：上传/删，`TG`/`磁盘` 双存储徽标，大小统计；「设置 → 媒体存储位置」可选择<b>自动 / 始终 Telegram / 始终服务器磁盘</b>，并支持<b>一键互相迁移（含进度条）</b>：迁移成功后来源侧数据自动删除；TG→磁盘迁移前做磁盘空间检查，空间不够会明确提示无法迁移，并可<b>打包下载全部数据到设备</b>（媒体 + 文章 JSON，`.tar.gz` 流式导出，不占服务器磁盘）
- **Telegram 机器人存储**：绑定 Bot Token + 存储会话（频道）后：
  - 图片/视频/文件自动落到 TG（不占 VPS 磁盘）
  - 访客读取时由 VPS 代理中转，带 LRU 磁盘缓存（容量可设，默认 64MB）
  - 每次发布/更新可**自动把文章备份推送到 TG**（可关）
  - 一键「下载备份 JSON / 发送到 TG」
  - ≤ 20MB 走 Bot API 落 TG；> 20MB 自动切成 16MB 分片落 TG（单文件最大 2GB），访客按需拉取分片 Range 流式重组、全程不落盘（无需额外配置）
- **网络出口（Telegram 代理 / 可选 Xray，默认关闭）**：Telegram Bot API 被阻断时，可在「设置 → 网络与代理」给机器人单独设置 **SOCKS5 / SOCKS5H / HTTP / HTTPS** 代理（`socks5h://127.0.0.1:10808`、`http://user:pass@host:port`），只影响本站发出的 Telegram 请求（上传媒体、备份、测试连接），不影响访客访问；留空就是直连，行为和以前完全一致。若当地网络受限，还可以**按需安装 Xray**（默认**不安装**、不联网、不占磁盘）：面板里下载**官方 latest 版**（可填镜像地址，面板会显示「已安装版本 / 官方最新版」，随时可点「更新到最新版」）→ 粘贴自己的节点 → 启动 → 一键「让 Telegram 走本机 Xray」；只监听 `127.0.0.1`，不对外提供服务，随时可「卸载」把程序和配置一起删干净。安装前必须勾选免责声明。
  - **节点支持**：`vless://`、`vmess://`、`trojan://`、`ss://`（SIP002 / 2022）、`socks://`、`http(s)://`、`hysteria2://`（`hy2://`）、`wireguard://` 分享链接；也可以直接粘贴 Xray 的 **outbound JSON**（自定义 MASQUE 等高级协议）。
  - **传输与安全**：RAW、WebSocket、gRPC、HTTPUpgrade、XHTTP（含 splithttp）、mKCP，TLS / REALITY / 无加密，VLESS 的 `flow`（XTLS Vision）与 VLESS Encryption、gRPC multiMode、mKCP seed、hysteria2 认证等参数都会从链接里读出来；QUIC / 旧 h2 这类新版 Xray 已移除的传输会明确提示改用 XHTTP。
  - 生成配置后会先跑 `xray run -test` 自检，配置不合法直接拒绝导入，不会把坏配置写进运行目录。
  > ⚠️ **免责声明**：代理 / Xray 只用于在 Telegram 机器人 API 或部分网络被阻断时恢复你自己的正常访问。在部分国家和地区，使用代理、VPN 或类似工具可能**违反当地法律**或被限制；是否使用完全由你决定并自行承担全部后果。本项目不提供任何节点、不代理任何第三方流量，也不对因此产生的任何责任负责。
- **IP 安全中心**（隐私优先）：
  - 访客 IP **脱敏展示**（IPv4 仅显示前两段如 `203.0.*.*`，IPv6 同理），外加每日轮换的匿名访客标记
  - **48 小时**访客日志（含恶意评分、扫描特征、UA 指纹），到期自动删除
  - 一键封禁：单 IP（/32·/128）或所在网段（IPv4 /24 · IPv6 /48）
  - **支持 IPv4 / IPv6 / CIDR 段、单条或批量**（粘贴列表即批量封禁），可导出清单
  - 命中封禁 → 博客返回 403 拦截页（管理后台不受影响，避免自锁）
  - 可选「恶意 IP 自动封禁」开关
- **账号批量管理**：批量建号（`用户名` 或 `用户名:密码`，缺省自动生成随机密码）、批量禁用/启用/删除/重置密码、角色区分（管理员 / 副管理员 / 编辑 / 只读）
- 登录：用户名+密码，可勾选<b>「保持登录」</b>（30 天免登录，浏览器关闭也有效）；支持<b>安全密钥（Passkey / WebAuthn）免密登录</b>——手机、电脑都能用（指纹 / 面容 / Windows Hello / USB 安全钥匙），登录页可直接「使用安全密钥登录」，无需先输用户名。服务器只存公钥，密钥不出你的设备，钓鱼也偷不走
- 设置：Telegram 绑定与测试（>20MB 自动分片存 TG）、<b>媒体存储位置选择与互迁（TG ↔ 磁盘）</b>、<b>安全密钥管理（添加 / 删除）</b>、代理缓存容量、自动备份开关、自动封禁开关、博客名称、**管理员信息（头像上传 / 名字 / 简介）**、<b>修改我的密码（支持「用安全密钥重置」——不需要旧密码）</b>。忘记密码但面板仍在登录时，用安全密钥即可重置账号密码。首次写文章且未绑定 TG 时会主动询问是否绑定（明确提示：不绑定则图片/视频/文件落服务器磁盘），点“不再提示”的继续写不会被打扰

---

## 一键安装

### 方式一：交互式（推荐）

```bash
curl -fsSL https://raw.githubusercontent.com/elysianki4225-png/blog-l-ui/main/install.sh | sudo bash
```

脚本会依次询问：

1. **博客域名** —— 直接回车 → 自动探测公网 IP，分配 `blog-xxxxxx.<IP>.nip.io` 与 `admin-xxxxxx.<IP>.nip.io`（独立双证书）
2. **（自定义域名时）管理后台域名** —— 默认 `admin.<你的域名>`
3. **Let's Encrypt 通知邮箱**（可留空）
4. **Telegram Bot Token**（可留空，以后在后台「设置」里绑定）
5. 确认后开始全自动部署（约 1–3 分钟）

### 方式二：全自动（非交互）

```bash
curl -fsSL .../install.sh | sudo BLOG_DOMAIN=blog.example.com ADMIN_DOMAIN=admin.example.com \
  LE_EMAIL=ops@example.com TG_BOT_TOKEN=123456:ABC TG_CHAT_ID=-1001234567890 bash
```

留空 `BLOG_DOMAIN` 即自动使用 nip.io 方案。`MYBLOG_ASSUME_YES=1` 跳过所有确认。

### 环境变量

| 变量 | 作用 |
| --- | --- |
| `BLOG_DOMAIN` / `ADMIN_DOMAIN` | 指定博客 / 管理后台域名（留空 = nip.io 自动分配） |
| `LE_EMAIL` | Let's Encrypt 通知邮箱 |
| `TG_BOT_TOKEN` / `TG_CHAT_ID` | 安装时预绑定 Telegram 存储 |
| `MYBLOG_PORT` | 后端端口（默认 `8080`） |
| `MYBLOG_STATUS_PORT` | 部署进度页端口（默认 `80`；切换到 Caddy 前自动迁移到 `8088`；设为 `0` 关闭进度页） |
| `ZEROSSL_EAB_KID` / `ZEROSSL_EAB_HMAC_KEY` | 可选：追加 ZeroSSL 作为第三 ACME 签发源（需先在 ZeroSSL 免费注册获取 EAB） |
| `MYBLOG_ASSUME_YES=1` | 跳过确认提示 |
| `MYBLOG_DRY_RUN=1` | 仅演练，不做任何系统改动 |
| `FORCE_PORTS=1` | 80/443 被占用时自动停用冲突服务（nginx/httpd/apache2/caddy） |
| `PIP_INDEX_URL` | 自定义 PyPI 源（官方源失败时自动回退清华镜像） |
| `REPO_TARBALL` | 自定义代码包地址（可指向 fork/分支） |

### 部署进度页（断线也能看）

脚本对断线做了双层保护：

1. **管道模式自动落盘**：如果你是用 `curl … | sudo bash` 的方式安装，检测到是管道时，脚本会先把自身完整下载到 `/tmp/myblog-install.*.sh` 再 `exec` 重新执行——之后即使 SSH 中断，脚本也已经「站在磁盘上」，不会因管道断流而停止。
2. **确认后彻底忽略挂断信号**：确认「开始安装」后，脚本启动一个独立的进度页（默认占用 80 端口），并忽略 SIGHUP/SIGPIPE/SIGINT/SIGTERM/SIGQUIT——之后关闭终端、断开 SSH（包括手机 SSH）都不会中断部署，只是终端里看不到输出；部署过程照常写入 `/var/log/myblog-install.log`。

- 打开 `http://<你的服务器IP>/`（端口见上方确认页，默认 `80`；若 80 被占用自动改用 `8081`）即可看到实时进度：当前步骤、每步状态、已用时、完整日志，失败时显示红色原因、成功时直接出现「打开博客」按钮。
- 进度页是零依赖的 Python 标准库小服务，断线保护与安装主流程无关；**部署成功后它会自动关闭，端口交给 Caddy**；失败时会保留以便查看原因（修复后重跑脚本即可，重跑会自动清理残留进度页）。
- 手机 SSH 断线后想确认部署是否还在：直接用手机浏览器打开上面的地址刷新即可，或 `cat /var/log/myblog-install.log`。
- 说明：进度页无需登录，知道 IP 即可打开；部署完成后即失效，不会长期暴露。如果你非常在意，也可以用 `MYBLOG_STATUS_PORT=0 sudo bash install.sh` 关闭它。

### 管理命令：l-ui

部署完成后，在 SSH 终端直接输入 `l-ui` 即可打开交互式管理台（**不论大小写都能识别**：`l-ui` / `L-ui` / `l-Ui` / `l-uI` / `L-Ui` / `L-uI` / `l-UI` / `L-UI`）：

```
╭────────────────────────────────────╮
│   我的博客 · l-ui 管理台  v1.2.0      │
│   不论大小写输入 l-ui 都能打开        │
╰────────────────────────────────────╯
myblog ● 运行中   caddy ● 运行中
博客前台  https://blog-xxxx.1.2.3.4.nip.io/
管理后台  https://admin-xxxx.1.2.3.4.nip.io/

1) 查看详细状态（服务 / HTTPS / 健康检查）
2) 启动服务
3) 停止服务
4) 重启服务
5) 查看最近日志
6) 查询博客地址
7) 查询管理后台地址
8) 查看部署进度（断线 / 没看到网址时用）
9) 修改管理员密码（终端交互）
10) 恢复默认账号 root / 12345678（公开默认值，仅应急）
11) 彻底重装（清空数据后重新安装）
12) 卸载
0) 退出
```

也可以带参数非交互执行：`l-ui status` / `start` / `stop` / `restart` / `logs` / `blog` / `admin` / `urls` / `deploy` / `password` / `factory-reset` / `uninstall --keep|--purge` / `help`。

- 停止服务、卸载、彻底重装都会先确认；彻底重装需输入 `PURGE`；`l-ui factory-reset` 需输入 `RESET`（`L_UI_ASSUME_YES=1` 时跳过）。
- `l-ui` 由安装脚本注册到 `/usr/local/bin/`（指向 `/opt/myblog/scripts/l-ui.sh`），每次全新部署时自动刷新，卸载时自动移除。
- 也可用环境变量 `MYBLOG_HOME` 指向其他安装目录（默认 `/opt/myblog`）。

#### 部署中断后找不到网址？

部署输出消失在手机 SSH 断线里时：

```bash
l-ui deploy   # 显示部署状态（进行中 / 已完成 / 失败于哪一步）、每步状态、已用时、网址与日志尾部
l-ui blog     # 只查博客地址（附带 HTTPS 是否就绪）
l-ui admin    # 只查管理后台地址（附带 HTTPS 是否就绪）
```

#### 忘记管理员密码？

三种方式任选：

1. **面板内自助**：登录后进入 **设置 →「修改我的密码」**（当前密码 + 新密码，至少 8 位；修改后其他设备自动退出，当前会话保留）
2. **终端重置**：`l-ui password`（或 `sudo python3 /opt/myblog/scripts/reset_admin_password.py 用户名 新密码`）
3. **应急恢复默认**：`l-ui factory-reset` —— 把账号恢复为公开默认的 `root` / `12345678`（仅用于登录后立即修改；任何人都知道这个默认密码，请登录后马上到面板「设置 → 修改我的密码」改成强密码）

### 安装完成后

```
博客前台（HTTPS） https://blog-xxxxxx.1.2.3.4.nip.io   （或你的域名）
管理后台（HTTPS） https://admin-xxxxxx.1.2.3.4.nip.io  （或 admin.你的域名）
```

**首次打开管理后台 → 设置管理员用户名和密码 → 进入后台 → 「设置」里绑定 Telegram Bot（可选）→ 开始写文章。**

常用运维命令：

```bash
systemctl status myblog     # 后端状态
journalctl -u myblog -f     # 后端实时日志
systemctl reload caddy      # 重载 HTTPS 配置
sudo bash scripts/uninstall.sh --purge  # 卸载（默认保留数据）
# 本发行版按「每次改动全新重装」设计：改完代码 → 卸载 → 重新跑 install.sh
```

---

## 架构说明

```
用户 → 443 (Caddy, 全自动 HTTPS：Let's Encrypt → BuyPass 自动回退，两域名各一张证书)
        ├─ blog 域名  → 127.0.0.1:8080 →  FastAPI（博客 SPA + /api + /media 代理）
        └─ admin 域名 → 127.0.0.1:8080 →  FastAPI（管理 SPA + /api/admin）
```

- **后端**：Python 3.9+ · FastAPI · SQLite（WAL 模式）+ FTS5 全文索引
- **前端**：原生 HTML/CSS/JS（无构建步骤）· Material 3 设计系统 · 内联 SVG 图标 · 零外部依赖（国内网络友好）
- **存储**：文章/账号/统计 → SQLite（几 MB）；媒体 → Telegram 频道（VPS 仅做 ≤64MB 的 LRU 中转缓存；> 缓存容量时按 HTTP Range 直接从 TG 逐片流式中转，不落盘）。≤20MB 走 Bot API，>20MB 走分片 Bot API（每片 ≤16MB），均落 TG、绝不静默落盘
- **安全**：PBKDF2-SHA256 密码哈希 · HttpOnly + SameSite Cookie 会话 · 登录限流（12 次/5 分钟，同一 IP + 账号连错 6 次锁 15 分钟）· 后台 CSRF 同源校验 + CSP / 禁止被嵌套 · 登录审计与设备下线 · IP 脱敏 · 48h 日志 · 统一封禁中间件

### IP 与隐私模型

| 数据 | 保存 | 说明 |
| --- | --- | --- |
| 访客原始 IP | **仅 48 小时** | 仅用于封禁；到期由后台任务自动删除 |
| 脱敏展示 | 永久（聚合） | IPv4 显示为 `203.0.*.*`；附带每日轮换匿名标记 `~a1b2c3d4` |
| 访问统计 | 永久 | 只存 `stats_daily` 每日计数与总计数，不含任何 IP |
| 封禁列表 | 永久 | 管理员显式添加的 IP/CIDR |

管理员**看不到**访客完整 IP；可以当前 48h 日志一键封禁某个（不可见的）IP 或其网段。

### 恶意请求评分

自动识别并标记：扫描特征路径（`.env`、`/wp-admin`、`.git`…）、扫描器 UA（sqlmap/nmap/…）、高频 404 探测、脚本后缀探测。评分 ≥ 4 标记为「恶意」（后台可筛选查看），≥ 6 且开启「自动封禁」开关时自动加入黑名单。

---

## 常见问题

### Rocky / RHEL 上卡在安装 Caddy？

Rocky 官方源与 EPEL **都没有** Caddy 包（这正是旧版脚本看似「卡死」的原因：`dnf -y install caddy` 报 `No match for argument: caddy`，随后 epel 元数据下载又极慢）。新版脚本的安装顺序是：系统源 → **COPR 官方源 `@caddy/caddy`**（Rocky 官方文档推荐做法）→ **Cloudsmith Caddy 官方 RPM 源** → 清华 TUNA / GitHub 官方二进制兜底，且每一步都有超时限制，不会再无限期悬停。期间请以进度页（`http://<IP>/`）或 `/var/log/myblog-install.log` 为准，不要反复 Ctrl+C。

**Q：证书签发失败 / Let's Encrypt 限流怎么办？**
Caddy 会按 **Let's Encrypt → BuyPass →（可选 ZeroSSL）** 顺序自动回退签发：主 CA 报错、限流（HTTP 429 / `rateLimited` / “duplicate certificate” 等）时，**自动改由下一家 CA 签发，部署不会中断**。等待证书期间进度页会实时播报（切换到 Caddy 后进度页自动迁到 `http://<IP>:8088/`）；签发失败时最终页与 `l-ui deploy` 会明确提示原因并附排查命令。
排查顺序：1) `journalctl -u caddy -n 80 --no-pager` 看具体报错；2) 确认 A/AAAA 记录指向本机（`ping 域名`）；3) 云安全组/防火墙放行 80 与 443；4) nip.io 是多人共用的解析服务，多次重装很容易触发 LE 频率上限（同名 5 张/周、同注册域名 50 张/周），限流后通常 1 小时内自动恢复，也可**直接改用自己的域名**重装；仍失败可设置 `ZEROSSL_EAB_KID` / `ZEROSSL_EAB_HMAC_KEY` 后重跑脚本，追加 ZeroSSL 第三签发源。
**注意**：这是 Caddy 内置的多机构自动回退，不属于“硬闯限流”；脚本不会、也不应该通过重复注册账号等方式触碰 LE 的限制规则。

**Q：国内访问博客慢/图片打不开？**
所有图片视频经本机 VPS 中转（`https://你的域名/media/<id>`），不引用 t.me 或任何被墙域名。只要 VPS 能出海即可正常加载。VPS 本身无法连接 `api.telegram.org` 时，请在安装时或后台不填 TG Token —— 媒体自动存服务器磁盘，不受影响。

**Q：Telegram 20MB 限制怎么解决？**
Bot API `getFile` 下载上限 20MB，是 Bot 能力的硬限制，不能直接绕过。本项目的做法是：**> 20MB 的文件自动切成 16MB 分片**（每片是一条独立的 `sendDocument` 消息）存进你的 TG 存储会话，媒体记录里保存分片索引；访客读取时按 HTTP Range 只拉取需要的那几片并现场重组（支持视频拖动进度条）。文件 ≤20MB 走单文件直传。两种方式文件都只存 TG、VPS 不落盘；超过代理缓存容量（默认 64MB）时整个中转过程不写磁盘、内存常量级。代价是：大文件在频道里会出现多条 `xxx.part0001` 形式的分片消息（删除媒体仅删除索引，分片消息保留）。单文件最大 2GB。未绑定 TG 时，>20MB 的上传会被明确拒绝并提示（不会静默落盘）。

**Q：小磁盘 VPS 够用吗？**
博客文章全文 + 索引每万篇约 10–30 MB。媒体走 TG 时 VPS 磁盘占用趋近 0；代理缓存上限默认 64MB（可调为 0）。

**Q：忘记管理员密码？**
```bash
sudo python3 /opt/myblog/scripts/reset_admin_password.py admin 你的新密码   # 忘记时可用：scripts/reset_admin_password.py --factory-reset（恢复 root/12345678）
```
（不带参数进入交互模式。工具会同时解除禁用并清空该账号的所有登录会话。）也可以登录任一仍可用的管理员，在「账号管理」里重置。

**Q：能备份吗？**
后台 → 设置 →「下载备份 JSON」或「发送到 TG」。开启「自动备份到 TG」后，每次发布/更新文章都会把全文备份推送进你的 TG 存储会话。需要把<b>媒体原文件</b>也带走时（例如 TG→磁盘迁移发现磁盘不够），用设置页的「打包下载」：得到的是 <code>myblog-export-日期.tar.gz</code>，含全部媒体文件 + <code>posts.json</code> + <code>media-index.json</code>，流式生成、不落服务器磁盘。

---

## 目录结构

```
install.sh            # 一键部署脚本（支持 apt / dnf 系）
scripts/uninstall.sh  # 卸载（默认保留数据；--purge 连数据一起清空）
scripts/l-ui.sh       # l-ui 管理命令（安装后可在 SSH 里直接输入 l-ui）
server/
  app/                # FastAPI 后端（public / admin_core / admin_posts / admin_sec）
  static/
    shared/           # M3 设计系统 CSS · 内联 SVG 图标库 · 安全 Markdown 渲染器
                    # world.svg（Simplemaps CC BY 4.0，世界地图）· geo-names.js（国家/地区中文名与国旗 emoji）
    blog/             # 博客前台（UI + 逻辑）
    admin/            # 管理后台（UI + 逻辑）
```

## 许可

MIT
