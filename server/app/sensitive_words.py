"""留言敏感词过滤：两套内置词库，后台可分别开关。

产品要求（对应「留言功能 + 敏感词」需求）：
* 两套词库互相独立：一套面向海外法律风险，一套面向中国大陆合规；
  管理员在「留言设置」里自己选开哪套 —— 可以都开，也可以都不开（默认都不开）；
* 博客留言区保持原样：命中时只返回一条与原因无关的通用失败信息，
  前台不出现任何「敏感词」字样，也不向访客暴露词库内容；
* 词库是代码内置的只读起点（无需数据库迁移），开关是普通 settings 键。

匹配策略（防常见绕过、控误伤）：
* NFKC 归一（全角→半角）+ casefold + 去零宽字符，挡大小写 / 全角变体；
* 词内显著字符（字母 / 数字 / 汉字）之间允许插入任意分隔符，
  拦截 "f.u.c.k"、"六 四" 这类插符写法；
* 词首尾是 ASCII 字母时加单词边界，避免 "ass" 命中 "class" 这类误伤；
* 每套词库合并成一条正则、构建结果缓存，2000 字留言一次 search，微秒级。
"""
from __future__ import annotations

import re
import unicodedata

# 零宽字符 / 软连字符：肉眼看不见但能打断连续匹配，先剥掉。
_ZERO_WIDTH = dict.fromkeys(map(ord, "\u200b\u200c\u200d\u2060\ufeff"), None)


def _norm(text: str) -> str:
    """归一化：NFKC（全角转半角）+ casefold（大小写折叠）+ 去零宽字符。"""
    return unicodedata.normalize("NFKC", str(text or "")).casefold().translate(_ZERO_WIDTH)


# ---------------------------------------------------------------------------
# 词库一：面向海外法律风险（恐怖主义 / 儿童剥削 / 仇恨威胁 / 欺诈与网络犯罪 /
# 毒品与武器交易 / 隐私与非自愿影像 / 盗版恶意软件）。
# ---------------------------------------------------------------------------
OVERSEAS_WORDS = [
    # —— 恐怖主义与暴力极端 ——
    "isis", "isil", "islamic state", "al-qaeda", "boko haram", "jihad",
    "martyrdom", "car bomb", "suicide bomb", "suicide vest", "bomb making",
    "how to make a bomb", "build a bomb", "napalm", "ricin", "anthrax",
    "active shooter", "mass shooting", "school shooting",
    # —— 儿童性剥削 ——
    "child porn", "child pornography", "child sex", "sex with minor",
    "csam", "pedo", "pedophile", "pedophilia",
    # —— 仇恨煽动与暴力威胁 ——
    "kill all", "gas the", "race war", "white power", "heil hitler",
    "1488", "nigger", "kike", "chink", "wetback", "death to all",
    # —— 欺诈与网络犯罪 ——
    "wire fraud", "money laundering", "counterfeit money", "fake id",
    "fake passport", "passport for sale", "stolen credit", "credit card dump",
    "buy cvv", "cvv for sale", "bank log", "money mule", "carding",
    "logins for sale", "hacked account", "buy hacked", "steal password",
    "phishing kit", "ddos for hire",
    # —— 毒品交易 ——
    "buy cocaine", "buy heroin", "buy meth", "meth recipe", "cook meth",
    "fentanyl",
    # —— 枪支与武器交易 ——
    "buy gun", "gun for sale", "ghost gun", "untraceable gun", "sawed off",
    "silencer for sale", "rifle for sale", "gun kit",
    # —— 隐私侵害与非自愿影像 ——
    "dox", "doxing", "doxxing", "revenge porn", "deepfake porn",
    "nudify", "undress app",
    # —— 盗版与恶意软件 ——
    "warez", "cracked software", "pirated software", "keygen",
]

# ---------------------------------------------------------------------------
# 词库二：面向中国大陆合规（政治敏感 / 暴恐 / 色情 / 赌博 / 毒品 /
# 诈骗黑产 / 违禁品）。按内地平台通行的审查类目收录起点词。
# ---------------------------------------------------------------------------
CN_WORDS = [
    # —— 政治敏感：事件 / 组织 / 人物 ——
    "六四", "六四事件", "八九六四", "8964", "198964",
    "天安门事件", "天安门大屠杀", "坦克人",
    "法轮功", "九评", "真善忍", "退党", "三退",
    "民运", "中国民联", "中国民主党", "民主中国阵线",
    "台独", "藏独", "疆独", "港独", "东突", "东伊运",
    "东突厥斯坦", "世维会", "藏青会",
    "习近平", "江泽民", "胡锦涛",
    "习包子", "习猪头", "习维尼", "江蛤蟆",
    "打倒共产党", "推翻共产党", "共产党亡", "结束一党专政", "平反六四",
    "文革", "文化大革命", "反右运动", "大跃进",
    "上访", "截访", "群体事件", "维权",
    "反送中", "占中", "雨伞运动", "太阳花学运",
    "新疆集中营", "再教育营",
    # —— 暴恐 ——
    "伊斯兰国", "圣战", "自杀式袭击", "人肉炸弹", "自制炸弹",
    # —— 色情 ——
    "裸聊", "一夜情", "援交", "卖淫", "嫖娼", "包养", "换妻", "乱伦",
    "兽交", "儿童色情", "幼女", "迷奸", "色情网站", "成人视频",
    # —— 赌博 ——
    "赌场", "博彩", "博彩网站", "网上赌场", "赌博网站",
    "百家乐", "时时彩", "六合彩", "赌球", "外围",
    # —— 毒品 ——
    "冰毒", "海洛因", "摇头丸", "K粉", "可卡因", "大麻", "麻古",
    "迷药", "制毒", "贩毒", "吸毒",
    # —— 诈骗与黑产 ——
    "刷单", "代开发票", "办证", "私刻公章", "洗钱", "黑户",
    "银行卡四件套", "身份证买卖", "银行卡买卖", "跑分平台",
    "假钞", "伪钞",
    # —— 违禁品 ——
    "仿真枪", "军火", "枪支买卖", "雷管", "炸药",
]

# 构建结果缓存：同一套词库只编译一次。
_PATTERN_CACHE: dict[str, re.Pattern | None] = {}
_MIN_CHARS = 2  # 单字符词条误伤面太大（尤其汉字），一律不收。


def _term_pattern(term: str) -> str | None:
    """把一个词条编译成「允许插分隔符 + 单词边界」的正则片段。"""
    chars = [ch for ch in _norm(term) if ch.isalnum()]
    if len(chars) < _MIN_CHARS:
        return None
    body = r"[\W_]*".join(re.escape(ch) for ch in chars)
    # 词首尾是 ASCII 字母时补单词边界；数字与汉字不补（"198964" 应命中 "8964"，
    # 汉字之间本就没有边界可言）。
    if chars[0].isascii() and chars[0].isalpha():
        body = r"(?<![a-z0-9])" + body
    if chars[-1].isascii() and chars[-1].isalpha():
        body = body + r"(?![a-z0-9])"
    return body


def _library_pattern(words: list[str], key: str) -> re.Pattern | None:
    if key in _PATTERN_CACHE:
        return _PATTERN_CACHE[key]
    parts: list[str] = []
    for word in words:
        fragment = _term_pattern(word)
        if fragment:
            parts.append(fragment)
    compiled = re.compile("(?:" + "|".join(parts) + ")") if parts else None
    _PATTERN_CACHE[key] = compiled
    return compiled


def hit(name: str, content: str, *, overseas: bool, cn: bool) -> bool:
    """留言姓名 + 正文是否命中任一已开启的词库。两套都关时恒为 False。"""
    if not overseas and not cn:
        return False
    patterns: list[re.Pattern] = []
    if overseas:
        pattern = _library_pattern(OVERSEAS_WORDS, "overseas")
        if pattern:
            patterns.append(pattern)
    if cn:
        pattern = _library_pattern(CN_WORDS, "cn")
        if pattern:
            patterns.append(pattern)
    if not patterns:
        return False
    for field in (name, content):
        normed = _norm(field)
        if not normed:
            continue
        for pattern in patterns:
            if pattern.search(normed):
                return True
    return False
