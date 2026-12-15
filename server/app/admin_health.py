"""后台「运行状态与提醒」：磁盘、数据库、功能组合冲突检查。

小 VPS 上最容易出问题的不是代码，而是几件事凑在一起：选了 TG 存储却没绑
Bot、广告开着但三个广告位都是空的、开了人机验证却没填密钥……这里把能自动
判断的都算出来，界面直接给出「去处理」的入口。
"""
from __future__ import annotations

import asyncio
import shutil
from pathlib import Path

from fastapi import APIRouter, Request

from . import ads, archive_sync, common, cors, db, public, site_config, site_guard
from .config import DATA_DIR

router = APIRouter()

CACHE_DIR = DATA_DIR / "proxycache"
MEDIA_DIR = DATA_DIR / "localmedia"
BACKUP_DIR = DATA_DIR / "backups"


def _dir_size(path: Path, limit_files: int = 20000) -> int:
    total = 0
    if not path.exists():
        return 0
    try:
        for i, item in enumerate(path.rglob("*")):
            if i > limit_files:
                break
            if item.is_file():
                try:
                    total += item.stat().st_size
                except OSError:
                    continue
    except OSError:
        pass
    return total


def _db_size() -> int:
    total = 0
    for suffix in ("", "-wal", "-shm"):
        try:
            total += (Path(str(db.DB_PATH) + suffix)).stat().st_size
        except OSError:
            continue
    return total


def build_health() -> dict:
    s = common.get_settings_dict([
        "turnstile_enabled", "turnstile_login", "turnstile_blog_gate", "turnstile_site_key",
        "turnstile_secret", "turnstile_api_guard", "ads_enabled", "ads_slot_top", "ads_slot_post", "ads_script",
        "ads_home", "ads_post", "ads_rotate_seconds",
        "antiscrape_enabled", "archive_enabled", "archive_interval_hours",
        "log_retention_hours", "maintenance_enabled", "maintenance_message",
        "adblock_block", "icp_enabled", "icp_number", "media_storage", "tg_bot_token",
        "tg_chat_id", "auto_backup", "cors_enabled", "cors_mode", "cors_origins",
        "comments_enabled", "comments_turnstile", "comments_rate_limit",
        "comments_sw_overseas", "comments_sw_cn", "announcement_enabled", "announcement_text",
        "proxy_cache_mb",
    ])
    with db.connect() as conn:
        # 与 admin_posts 的自动备份判断保持一致：按 UTF-8 字节数，而不是字符数
        content_bytes = conn.execute(
            "SELECT COALESCE(SUM(length(CAST(content_md AS BLOB))), 0) FROM posts"
        ).fetchone()[0]
        posts = conn.execute("SELECT COUNT(*) FROM posts").fetchone()[0]
        published = conn.execute("SELECT COUNT(*) FROM posts WHERE status = 'published'").fetchone()[0]
        media = conn.execute("SELECT COUNT(*) FROM media").fetchone()[0]
    try:
        usage = shutil.disk_usage(DATA_DIR)
        disk = {"available": True, "total": usage.total, "free": usage.free,
                "used_pct": round((usage.used / usage.total) * 100, 1) if usage.total else 0}
    except OSError:
        disk = {"available": False, "total": None, "free": None, "used_pct": None}
    # 这几个目录可能各有上万文件；只扫一遍并复用结果。原实现在这里扫一次、
    # 返回时又各扫一次，打开健康页要同步走五遍目录树。
    db_bytes = _db_size()
    cache_bytes = _dir_size(CACHE_DIR)
    media_bytes = _dir_size(MEDIA_DIR)
    backup_bytes = _dir_size(BACKUP_DIR)
    data_bytes = db_bytes + cache_bytes + media_bytes + backup_bytes

    warnings: list[dict] = []

    def add(level: str, title: str, detail: str, target: str = "") -> None:
        warnings.append({"level": level, "title": title, "detail": detail, "target": target})

    ts_key = bool((s["turnstile_site_key"] or "").strip() and (s["turnstile_secret"] or "").strip())
    ts_on = s["turnstile_enabled"] == "1"
    ts_modes = any(s[k] == "1" for k in ("turnstile_login", "turnstile_blog_gate", "turnstile_api_guard"))
    comments_on = (s["comments_enabled"] or "1") == "1"
    comments_ts = s["comments_turnstile"] == "1"
    comments_ts_active = comments_on and comments_ts
    if not ts_on and ts_modes:
        add("warn", "Turnstile 子开关已选，但总开关关闭",
            "登录、博客入口和接口保护当前都不会触发验证；如需使用，请在「安全与登录」开启总开关并配置密钥。", "security")
    if comments_ts_active and not ts_on:
        add("warn", "留言 Turnstile 已开启，但全局总开关关闭",
            "留言验证目前不会生效；请开启全局 Turnstile 并配置完整密钥，或关闭留言验证开关。", "comments")
    ts_used = ts_on and (ts_modes or comments_ts_active)
    if ts_used and not ts_key:
        add("error", "Turnstile 保护已启用但密钥不完整",
            "受保护的登录、访客入口、接口或留言请求会失败；请补齐 Site Key 与 Secret Key，或关闭对应保护开关。", "security")
    if ts_on and not ts_modes and not comments_ts_active:
        add("info", "Turnstile 总开关已开启，但没有选择保护场景",
            "当前没有登录、入口、接口或留言验证规则会使用它；如有需要，请选择至少一个保护场景。", "security")
    if ts_on and s["turnstile_blog_gate"] == "1":
        add("info", "入口验证与静态托管不兼容",
            "如果前台导出去放在 Cloudflare Pages，访客无法完成入口验证；这种部署方式建议关掉入口验证。", "security")

    ads_on = s["ads_enabled"] == "1"
    # 用前台同一套规则判断：图片已被删掉的广告等于没展示，别让健康检查误以为广告位有内容
    with db.connect() as ad_conn:
        def _ad_image_ok(media_id: int) -> bool:
            row = ad_conn.execute("SELECT mime FROM media WHERE id = ?", (media_id,)).fetchone()
            return bool(row and ads.image_mime_ok(row["mime"]))

        structured_ads = bool(
            ads.for_public(s["ads_home"], _ad_image_ok) or ads.for_public(s["ads_post"], _ad_image_ok)
        )
    has_extra_ads = any(bool((v or "").strip()) for v in (
        s["ads_slot_top"], s["ads_slot_post"], s["ads_script"],
    ))
    has_any_ads = bool(structured_ads or has_extra_ads)
    if ads_on and not has_any_ads:
        add("warn", "广告开关开着，但广告位是空的", "至少填一个广告位或第三方脚本，否则开关不起作用。", "ads")
    elif not ads_on and has_any_ads:
        add("info", "广告内容已配置，但广告总开关关闭", "已配置的图片、文字或第三方广告脚本目前都不会显示；如这是预期状态可忽略。", "ads")
    if s["adblock_block"] == "1" and not ads_on:
        add("info", "阻止广告拦截器不会生效", "广告总开关是关的，这项设置在广告打开后才有意义。", "ads")
    elif s["adblock_block"] == "1" and not has_any_ads:
        add("info", "阻止广告拦截器没有可拦截的广告", "当前没有可展示的广告，拦截守卫不会启动，访客不会看到提示。", "ads")
    if not comments_on and (comments_ts or s["comments_sw_overseas"] == "1" or s["comments_sw_cn"] == "1"):
        add("info", "留言板已关闭，留言保护规则暂不生效",
            "Turnstile 与留言敏感词库已启用，但留言板关闭期间不会处理访客留言；重新开放留言后这些规则才会生效。", "comments")
    elif comments_on and (s["comments_rate_limit"] or "5").strip() == "0":
        add("info", "留言频率限制已关闭",
            "每个 IP 的留言条数不受频率限制；如留言可能被滥用，可在留言设置中恢复限制。", "comments")

    if s["icp_enabled"] == "1" and not s["icp_number"]:
        add("warn", "备案开关开着但没有备案号", "填上备案号后页脚才会显示；没填时前台不会出现备案信息。", "site")
    elif s["icp_enabled"] == "1" and not public.is_valid_icp_number(s["icp_number"]):
        add("warn", "备案号格式不对，前台不会显示", f"请改成：{public.ICP_FORMAT_HINT}。", "site")
    if s["announcement_enabled"] == "1" and not (s["announcement_text"] or "").strip():
        add("warn", "公告开关已开启，但公告内容为空", "首页不会显示公告；请填写内容，或关闭公告开关。", "site")
    if s["maintenance_enabled"] == "1":
        add("warn", "维护模式开着", "现在所有访客（包括搜索引擎和互联网档案馆）看到的是维护页；处理完记得关掉。", "site")
    if s["archive_enabled"] == "1" and s["maintenance_enabled"] == "1":
        add("info", "维护模式会暂停自动归档同步", "维护模式开启期间，定时任务不会提交首页和文章到互联网档案馆；关闭维护模式后会在下一个周期继续。", "site")
    if s["archive_enabled"] == "1" and not archive_sync.public_base():
        add("info", "互联网档案馆同步开着，但还没配置博客域名", "配好博客域名后会用新域名自动同步，不用重新保存这一项。", "site")
    try:
        retain = int(s["log_retention_hours"] or site_guard.DEFAULT_LOG_RETENTION_HOURS)
    except (TypeError, ValueError):
        retain = site_guard.DEFAULT_LOG_RETENTION_HOURS
    if retain > 24 * 90:
        add("info", "访客日志保留时间较长", f"当前保留 {retain} 小时，日志表会一直变大；小磁盘建议 48–720 小时。", "site")

    tg_ready = bool(s["tg_bot_token"] and s["tg_chat_id"])
    storage = (s["media_storage"] or "auto").lower()
    if storage == "telegram" and not tg_ready:
        add("warn", "选了「始终用 Telegram」，但还没绑 Bot", "现在上传会失败；先绑定 Bot 与存储频道，或把存储位置改回自动 / 磁盘。", "storage")
    if s["auto_backup"] == "1" and not tg_ready:
        add("info", "自动备份不会执行", "自动备份需要 Telegram 存储；没绑定时发布文章不会推送备份。", "storage")
    if s["auto_backup"] == "1" and tg_ready and content_bytes > 8 * 1024 * 1024:
        add("info", "自动备份会被跳过", "正文总量已超过 8MB，自动备份为保护内存会跳过；需要备份时请手动导出。", "storage")

    cors_cfg = cors.snapshot()
    if cors_cfg.get("enabled") and cors_cfg.get("mode") == "whitelist" and not cors_cfg.get("origins"):
        add("warn", "跨域白名单是空的", "白名单为空时，除本站外的来源都会被拒绝；要放行哪个域名就加进去。", "site")
    elif cors_cfg.get("enabled") and cors_cfg.get("mode") == "blacklist" and not cors_cfg.get("origins"):
        add("warn", "跨域黑名单是空的", "黑名单为空时所有跨域来源都会被允许；添加要拦截的域名，或改用白名单模式。", "site")

    try:
        site = site_config.load()
        for _key, label, domain in site.domains():
            if domain.cf_proxy and (domain.tls_mode or "auto") == "off":
                add("info", f"{label}：Cloudflare 到源站是明文", "小黄云开着但 TLS 是「HTTP 明文」，Cloudflare 回源这一段没有加密；建议换成自签 HTTPS 或源站证书。", "site")
    except Exception:
        pass

    if db.fts_mode() == "none":
        add("warn", "全文搜索退化为模糊匹配", "当前 SQLite 不支持 FTS5，搜索会变慢；升级系统自带的 SQLite 后重启即可。", "")
    if not disk["available"]:
        add("warn", "无法读取磁盘空间", "系统未能读取数据目录所在磁盘的容量；请检查挂载状态与服务权限。", "storage")
    elif disk["total"] and disk["free"] < 300 * 1024 * 1024:
        add("error", "磁盘快满了", "剩余不足 300MB，先清理媒体缓存或旧备份，否则写入会失败。", "storage")
    elif disk["total"] and disk["free"] < 1024 * 1024 * 1024:
        add("warn", "磁盘剩余不多", "剩余不到 1GB，建议把媒体存到 Telegram，或调小代理缓存上限。", "storage")
    if disk["available"]:
        try:
            cache_cap_mb = max(0, int(s["proxy_cache_mb"] or 64))
        except (TypeError, ValueError):
            cache_cap_mb = 64
        cache_growth_bytes = max(0, cache_cap_mb * 1024 * 1024 - cache_bytes)
        if cache_growth_bytes > disk["free"]:
            growth_mb = (cache_growth_bytes + 1024 * 1024 - 1) // (1024 * 1024)
            add("warn", "代理缓存仍可增长到超过当前磁盘余量",
                f"缓存上限为 {cache_cap_mb}MB，按当前缓存用量还可增长约 {growth_mb}MB。继续填满缓存前磁盘就可能耗尽；请调低缓存上限或释放空间。", "storage")

    # 还能写多少篇：每篇按 20KB 正文 + FTS 索引估算 40KB
    room_posts = int(disk["free"] / (40 * 1024)) if disk["available"] and disk["free"] else 0
    return {
        "disk": disk,
        "db_bytes": db_bytes,
        "data_bytes": data_bytes,
        "cache_bytes": cache_bytes,
        "media_bytes": media_bytes,
        "posts": posts,
        "published": published,
        "media_count": media,
        "fts_mode": db.fts_mode(),
        "room_posts": room_posts,
        "warnings": warnings,
    }


@router.get("/health")
async def health(request: Request):
    common.require_admin(request)
    # 目录扫描是同步 IO，不能直接放在 async 路由里阻塞事件循环。
    return await asyncio.to_thread(build_health)
