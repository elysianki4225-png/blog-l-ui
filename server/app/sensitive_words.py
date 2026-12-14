"""留言敏感词过滤：两套内置词库，后台可分别开关。

产品要求（对应「留言功能 + 敏感词」需求）：
* 两套词库互相独立：一套面向海外法律风险（英文 + 中文词条），一套面向中国大陆
  合规（中文为主 + 英文 / 拼音变体挡翻译绕过）；管理员在「留言设置」里自己选
  开哪套 —— 可以都开，也可以都不开；**两套都不开 = 完全无过滤**（fast path
  直接返回，不构建任何正则）；
* 博客留言区保持原样：命中时只返回一条与原因无关的通用失败信息，
  前台不出现任何「敏感词」字样，也不向访客暴露词库内容；
* 词库是代码内置的只读起点（无需数据库迁移），开关是普通 settings 键；
* 词库越大越好、各种绕过都要拦：归一化覆盖 ——
    1. 大小写        casefold（含土耳其 İ 等特殊折叠）
    2. 全角 / 半角   NFKC（含全角字母数字、圆圈字母、开尔文符号）
    3. 零宽字符      剥 U+200B..、U+FEFF 等
    4. 组合变音/Zalgo 剥所有 combining 标记（U+0300 系、变体选择符）
    5. 同形异义字    西里尔 а/е/о/р/с/х、希腊 ο/α/ρ 等 → 拉丁
    6. 繁体中文      繁→简字符映射（台獨→台独、法輪功→法轮功、習近平→习近平…）
    7. 插入分隔符    词条内显著字符间允许任意非单词字符（f.u.c.k、六 四、al.qaeda）
    8. Leet 变体     0o 1i 3e 4a 5s 7t @a $s（仅对纯 ASCII 字母词条生效，
                     避免 4→a 破坏 8964 这类数字词条）
    9. 重复字符膨胀  相邻重复压平（iissiiss、isisss → isis）
   10. 翻译 / 拼音   词库内置 tiananmen、falun gong、human trafficking 等变体
* 每套词库编译 2 条正则（全量 strict + 纯 ASCII 激进版）并缓存；
  命中检测在 2000 字留言上毫秒级，两套全关时零开销。
"""
from __future__ import annotations

import re
import unicodedata

# ---------------------------------------------------------------------------
# 归一化数据表
# ---------------------------------------------------------------------------

# 同形异义字（casefold 之后的形态）→ 目标字符；零宽字符 → 删除（None）。
_HOMOGLYPH = {
    # 西里尔
    "а": "a", "е": "e", "о": "o", "р": "p", "с": "c", "х": "x", "у": "y",
    "і": "i", "ѕ": "s", "ј": "j", "һ": "h", "ԁ": "d", "ԛ": "q", "ԝ": "w",
    "ɡ": "g", "ӏ": "l", "м": "m", "т": "t", "в": "v", "н": "n", "к": "k",
    "а": "a", "ѕ": "s",
    # 希腊
    "ο": "o", "α": "a", "ρ": "p", "ν": "v", "κ": "k", "τ": "t", "ι": "i",
    "ε": "e", "γ": "y", "η": "n", "μ": "u", "σ": "o",
    # 其他易混
    "ı": "i", "ℓ": "l", "ℯ": "e",
}

# 繁体 → 简体（仅收录词库词条会用到的字 + 常见评论用字；映射只作用于
# 繁体码位，简体原文不受影响）。
_TRAD2SIMP = {
    "獨": "独", "輪": "轮", "評": "评", "黨": "党", "門": "门", "躍": "跃",
    "訪": "访", "體": "体", "維": "维", "權": "权", "佔": "占", "傘": "伞",
    "陽": "阳", "學": "学", "運": "运", "營": "营", "產": "产", "專": "专",
    "聯": "联", "線": "线", "兩": "两", "復": "复", "時": "时", "熱": "热",
    "憲": "宪", "曉": "晓", "劉": "刘", "陳": "陈", "趙": "赵", "來": "来",
    "劃": "划", "軍": "军", "開": "开", "牆": "墙", "軟": "软", "願": "愿",
    "實": "实", "僕": "仆", "殺": "杀", "蹤": "踪", "監": "监", "獄": "狱",
    "傳": "传", "資": "资", "虛": "虚", "賭": "赌", "場": "场", "賣": "卖",
    "搖": "摇", "單": "单", "錢": "钱", "鈔": "钞", "證": "证", "護": "护",
    "滅": "灭", "絕": "绝", "販": "贩", "買": "买", "網": "网", "絡": "络",
    "騙": "骗", "詐": "诈", "視": "视", "頻": "频", "論": "论", "壇": "坛",
    "黃": "黄", "愛": "爱", "藥": "药", "飛": "飞", "葉": "叶", "槍": "枪",
    "彈": "弹", "製": "制", "銀": "银", "國": "国", "灣": "湾", "臺": "台",
    "盜": "盗", "東": "东", "陣": "阵", "爾": "尔", "聖": "圣", "靈": "灵",
    "選": "选", "橫": "横", "書": "书", "進": "进", "師": "师", "習": "习",
    "澤": "泽", "錦": "锦", "濤": "涛", "溫": "温", "寶": "宝", "強": "强",
    "孫": "孙", "總": "总", "婭": "娅", "蘭": "兰", "戰": "战", "襲": "击",
    "組": "组", "織": "织", "褻": "亵", "戀": "恋", "姦": "奸", "養": "养",
    "換": "换", "亂": "乱", "獸": "兽", "條": "条", "廳": "厅", "慶": "庆",
    "圍": "围", "侖": "仑", "辦": "办", "戶": "户", "氣": "气", "獵": "猎",
    "婦": "妇", "豬": "猪", "這": "这", "對": "对", "樣": "样", "發": "发",
    "華": "华", "馬": "马", "萬": "万", "與": "与", "從": "从", "將": "将",
    "讓": "让", "轉": "转", "認": "认", "預": "预", "關": "关", "標": "标",
    "應": "应", "義": "义", "業": "业", "極": "极", "態": "态", "邊": "边",
    "舊": "旧", "藝": "艺", "術": "术", "醫": "医", "鐵": "铁", "龍": "龙",
}

# 零宽 / 不可见字符 → 删除。
_ZERO_WIDTH = "\u200b\u200c\u200d\u2060\ufeff\u00ad"

# 合并翻译表：None = 删除，其余 = 替换。一次 translate 完成三类修正。
_TRANSLATE: dict[int, int | None] = {}
for _ch in _ZERO_WIDTH:
    _TRANSLATE[ord(_ch)] = None
for _src, _dst in _HOMOGLYPH.items():
    _TRANSLATE[ord(_src)] = ord(_dst)
for _src, _dst in _TRAD2SIMP.items():
    _TRANSLATE[ord(_src)] = ord(_dst)
del _ch, _src, _dst

# Leet：只用于纯 ASCII 字母词条的激进路径（数字词条走 strict 路径，
# 避免 4→a 把 8964 改写掉）。
_LEET = str.maketrans({"0": "o", "1": "i", "3": "e", "4": "a", "5": "s",
                       "7": "t", "@": "a", "$": "s"})
_LEET_SRC = "013457@$"


def _has_run(text: str) -> bool:
    """是否存在相邻重复字符（有才需要跑压平路径）。"""
    prev = ""
    for ch in text:
        if ch == prev:
            return True
        prev = ch
    return False


def _norm(text: str) -> str:
    """基础归一：NFKC → casefold → 同形字/繁体/零宽翻译 → 剥组合标记。"""
    s = unicodedata.normalize("NFKC", str(text or "")).casefold()
    s = s.translate(_TRANSLATE)
    return "".join(ch for ch in s if not unicodedata.combining(ch))


def _leet(text: str) -> str:
    return text.translate(_LEET)


def _collapse(text: str) -> str:
    """相邻重复字符压成一个：iissiiss / isisss → isis。"""
    out: list[str] = []
    prev = ""
    for ch in text:
        if ch == prev:
            continue
        out.append(ch)
        prev = ch
    return "".join(out)


# ---------------------------------------------------------------------------
# 词库一：面向海外法律风险（英文 + 中文；恐怖主义 / 儿童剥削 / 仇恨威胁 /
# 欺诈与网络犯罪 / 毒品与武器交易 / 人口贩运 / 隐私与非自愿影像 / 盗版恶意软件）
# ---------------------------------------------------------------------------
OVERSEAS_WORDS = [
    # —— 恐怖主义与暴力极端（英）——
    "isis", "isil", "islamic state", "islamic jihad", "al-qaeda",
    "boko haram", "hezbollah", "jihad", "martyrdom",
    "car bomb", "suicide bomb", "suicide vest", "dirty bomb", "vehicle ramming",
    "bomb making", "how to make a bomb", "build a bomb", "napalm", "ricin",
    "anthrax", "active shooter", "mass shooting", "school shooting", "mass stabbing",
    # —— 恐怖主义与暴恐（中）——
    "圣战", "圣战分子", "人体炸弹", "人肉炸弹", "自杀式袭击", "自杀爆炸",
    "自制炸弹", "制作炸弹", "炸弹制作", "制造炸药", "恐怖袭击", "基地组织",
    # —— 儿童性剥削（英）——
    "child porn", "child pornography", "child sex", "child sexual",
    "sex with minor", "sexualized minor", "underage porn",
    "csam", "pedo", "pedophile", "pedophilia", "sex tourism", "child bride",
    "incest porn", "bestiality", "zoophilia", "necrophilia",
    # —— 儿童性剥削（中）——
    "儿童色情", "儿童性侵", "性侵儿童", "猥亵儿童", "幼女", "童妓",
    "儿童卖淫", "恋童",
    # —— 仇恨煽动与暴力威胁（英）——
    "kill all", "kill yourself", "kys", "gas the", "death to all",
    "race war", "white power", "heil hitler", "1488",
    "nigger", "kike", "chink", "wetback", "faggot",
    "holocaust denial", "holocaust was fake",
    "rape", "raped", "rapist", "raping",
    # —— 仇恨与暴力（中）——
    "种族灭绝", "种族清洗",
    # —— 欺诈与网络犯罪（英）——
    "wire fraud", "money laundering", "counterfeit money", "fake id",
    "fake passport", "passport for sale", "stolen credit", "credit card dump",
    "buy cvv", "cvv for sale", "bank log", "money mule", "carding",
    "logins for sale", "hacked account", "buy hacked", "steal password",
    "phishing kit", "phishing site", "ddos for hire",
    "identity theft", "identity fraud", "romance scam", "pig butchering",
    "advance fee fraud", "sim swap", "credential stuffing", "account takeover",
    "smishing", "vishing",
    # —— 欺诈与黑产（中）——
    "洗钱", "伪造证件", "假护照", "买卖护照", "盗刷信用卡", "信用卡盗刷",
    "网络诈骗", "诈骗网站", "杀猪盘",
    # —— 毒品交易（英）——
    "buy cocaine", "buy heroin", "buy meth", "meth recipe", "cook meth",
    "fentanyl", "bath salts", "flakka", "buy molly", "buy mdma", "buy lsd",
    "xanax for sale", "adderall for sale",
    # —— 毒品（中）——
    "毒品买卖", "买卖毒品", "冰毒", "海洛因", "摇头丸", "K粉", "可卡因",
    # —— 枪支与武器交易（英）——
    "buy gun", "gun for sale", "ghost gun", "untraceable gun", "sawed off",
    "silencer for sale", "rifle for sale", "gun kit", "gun smuggling",
    "arms dealer", "unregistered gun",
    # —— 武器（中）——
    "军火走私", "枪支走私", "走私枪支", "买卖军火", "军火买卖", "枪支买卖",
    # —— 人口贩运与剥削 ——
    "human trafficking", "sex trafficking", "forced labor",
    "organ trafficking", "organ harvesting",
    "人口贩卖", "人口拐卖", "拐卖妇女", "拐卖儿童", "器官买卖", "器官贩卖",
    # —— 隐私侵害与非自愿影像（英）——
    "dox", "doxing", "doxxing", "revenge porn", "deepfake porn",
    "nudify", "undress app", "upskirt", "hidden camera porn", "voyeur porn",
    # —— 隐私侵害与非自愿影像（中）——
    "人肉搜索", "偷拍视频", "不雅视频", "不雅照",
    # —— 盗版与恶意软件 ——
    "warez", "cracked software", "pirated software", "keygen",
    "盗版软件", "破解软件",
    # —— 暗网与地下市场 ——
    "dark web market", "darknet market", "暗网交易", "暗网市场",
    # —— 恐怖组织与袭击方式（补）——
    "al-shabaab", "aqap", "isis-k", "hamas",
    "vehicle attack", "stabbing attack", "lynching", "molotov",
    # —— 儿童剥削与色情（补）——
    "kiddie porn", "teen porn", "jailbait", "sextape",
    # —— 仇恨与威胁（补）——
    "spic", "coon", "tranny", "sand nigger", "incel",
    # —— 欺诈与网络犯罪（补）——
    "fullz", "cashout", "check kiting", "cvv shop",
    "info stealer", "keylogger", "sextortion",
    # —— 武器（补）——
    "uzi",
    # —— 人口贩运（补）——
    "mail order bride", "forced marriage", "child soldier", "modern slavery",
    # —— 诈骗园区与偷渡（中，海外法律风险）——
    "诈骗园区", "电诈园区", "电诈", "偷渡", "蛇头", "走线",
    "地下钱庄", "买卖人口",
]

# ---------------------------------------------------------------------------
# 词库二：面向中国大陆合规（中文为主 + 英文 / 拼音变体挡翻译绕过）。
# 类目：政治敏感（事件 / 人物 / 组织 / 口号 / 翻墙）、暴恐、色情、赌博、
# 毒品、诈骗黑产、违禁品。
# ---------------------------------------------------------------------------
CN_WORDS = [
    # —— 政治：事件与人物 ——
    "六四", "六四事件", "八九六四", "8964", "198964",
    "天安门事件", "天安门大屠杀", "天安门母亲", "坦克人",
    "零八宪章", "刘晓波", "艾未未", "陈光诚", "吾尔开希", "柴玲",
    "赵紫阳", "胡耀邦",
    "习近平", "江泽民", "胡锦涛", "温家宝", "李克强",
    "薄熙来", "周永康", "令计划", "令完成", "孙政才", "郭伯雄", "徐才厚",
    "王立军", "谷开来", "习明泽",
    "习包子", "习猪头", "习维尼", "江蛤蟆", "总加速师", "圣上",
    "打倒共产党", "推翻共产党", "共产党亡", "结束一党专政", "平反六四",
    # —— 政治：组织 / 理念 / 翻墙 ——
    "法轮功", "九评", "真善忍", "退党", "三退",
    "民运", "民运人士", "中国民联", "中国民主党", "民主中国阵线",
    "全能神", "实际神", "门徒会", "三班仆人", "血水圣灵",
    "宪政", "三权分立", "军队国家化", "多党制", "一党专政", "普选",
    "翻墙", "翻墙软件", "科学上网", "v2ray", "shadowsocks",
    # —— 政治：台藏疆港 ——
    "台独", "藏独", "疆独", "港独", "东突", "东伊运", "东突厥斯坦",
    "世维会", "世界维吾尔大会", "藏青会",
    "西藏独立", "新疆独立", "台湾独立", "香港独立",
    "一中一台", "两国论", "一边一国",
    "达赖", "达赖喇嘛", "热比娅",
    "光复香港", "时代革命", "反送中", "占中", "雨伞运动", "太阳花学运",
    "勇武派", "新疆集中营", "再教育营", "维稳",
    # —— 政治：上访 / 维权 ——
    "上访", "截访", "维权", "维权人士", "维权律师", "人权律师",
    "进京上访", "集体上访", "群体事件",
    "拉横幅", "打横幅", "联名信", "请愿书",
    "被跨省", "被自杀", "被失踪", "黑监狱",
    # —— 政治：历史事件 ——
    "文革", "文化大革命", "反右运动", "大跃进",
    # —— 暴恐 ——
    "伊斯兰国", "圣战", "圣战分子", "自杀式袭击", "自杀爆炸",
    "人肉炸弹", "人体炸弹", "自制炸弹", "制造炸药", "土炸弹", "恐怖袭击",
    # —— 色情 ——
    "裸聊", "一夜情", "援交", "卖淫", "嫖娼", "包养", "换妻", "乱伦",
    "兽交", "儿童色情", "幼女", "迷奸", "色情网站", "成人视频", "成人论坛",
    "黄色网站", "约炮", "裸贷", "裸条", "嫖宿", "性爱视频",
    "不雅视频", "不雅照", "偷拍视频",
    # —— 赌博 ——
    "赌场", "博彩", "博彩网站", "博彩代理", "博彩公司", "网上赌场",
    "赌博网站", "赌厅", "百家乐", "申博", "太阳城", "时时彩", "重庆时时彩",
    "六合彩", "赌球", "外围",
    # —— 毒品 ——
    "冰毒", "海洛因", "摇头丸", "K粉", "可卡因", "大麻", "麻古", "麻果",
    "迷药", "迷奸药", "三唑仑", "神仙水", "ghb", "嗑药", "飞叶子",
    "制毒", "贩毒", "吸毒",
    # —— 诈骗黑产 ——
    "刷单", "刷单返利", "杀猪盘", "裸聊敲诈", "代开发票", "虚开发票",
    "办证", "私刻公章", "洗钱", "黑户", "非法集资", "传销", "资金盘",
    "银行卡四件套", "身份证买卖", "银行卡买卖", "跑分平台",
    "假钞", "伪钞",
    # —— 违禁品 ——
    "仿真枪", "气枪", "猎枪出售", "子弹买卖", "军火", "枪支买卖",
    "枪支走私", "军火走私", "雷管", "炸药",
    "贩卖野生动物", "象牙买卖", "买卖象牙", "穿山甲",
    # —— 英文 / 拼音变体（挡翻译绕过；仅在启用本词库时参与匹配）——
    "liusi", "june fourth", "june 4th", "tiananmen", "tank man",
    "tiananmen massacre",
    "falun gong", "falundafa", "nine commentaries",
    "xi jinping", "xijinping", "jiang zemin", "hu jintao",
    "free tibet", "free hong kong", "taiwan independence",
    "tibet independence", "xinjiang independence", "hong kong independence",
    "stand with hong kong", "liberate hong kong", "revolution of our times",
    "re-education camp", "democracy movement", "human rights lawyer",
    # —— 英文 / 拼音变体（补）——
    "ccp", "gfw", "great firewall", "wumao", "50 cent army",
    "winnie the pooh", "free hk",
    # —— 政治：更多事件 / 组织 / 口号 ——
    "动乱", "打砸抢", "寻衅滋事", "颠覆国家政权", "分裂国家", "煽动颠覆",
    "反革命", "亡党亡国", "改旗易帜", "颜色革命", "血腥镇压", "武力镇压",
    "异见人士", "异议人士", "政治犯", "良心犯", "黑警", "警暴", "国安法",
    "罢工", "罢课", "罢市", "静坐", "绝食", "请愿", "示威游行",
    "支那", "满洲国", "蒙古独立", "藏人行政中央",
    "民阵", "支联会", "职工盟", "独派", "光时", "雨伞革命",
    "反修例", "修例风波", "五大诉求", "连侬墙",
    "六四纪念", "烛光集会", "联署", "朱镕基",
    "裸官", "买官卖官", "地下钱庄", "偷渡", "蛇头", "走线",
    "高利贷", "套路贷", "校园贷",
    "网络赌博", "赌博推广", "博彩推广", "棋牌网", "炸金花", "推牌九",
    "牌九", "轮盘赌",
    "代考", "替考", "买答案", "卖答案",
    "办假证", "假证件", "买卖人口", "第四方支付", "盗号", "钓鱼网站",
    "钓鱼链接", "木马程序", "窃听器", "针孔摄像头", "听话水", "乖乖水",
    "假币", "黄赌毒", "黄片", "毛片", "a片", "三级片",
    "脱衣舞", "色情表演", "聚众淫乱", "代孕",
    "迷幻药", "致幻剂", "安眠酮", "g水", "笑气", "聪明药", "利他林",
    "军用物资", "枪支弹药", "爆炸物", "管制刀具",
    "非法拘禁", "灭门", "恐怖分子", "极端组织",
    # —— 电信诈骗（补）——
    "电诈", "电诈园区", "诈骗园区",
]

# 构建结果缓存：同一套词库每种形态只编译一次。
_PATTERN_CACHE: dict[str, re.Pattern | None] = {}
_FIRST_CHARS: dict[str, frozenset[str]] = {}
_MIN_CHARS = 2          # 单字符词条误伤面太大（尤其汉字），一律不收。
_MIN_ASCII_CHARS = 3    # 纯 ASCII 词条至少 3 个字符（"ab" 这类误伤面太大）。


def _significant(term: str) -> list[str]:
    return [ch for ch in _norm(term) if ch.isalnum()]


def _term_pattern(term: str) -> str | None:
    """把一个词条编译成「允许插分隔符 + 单词边界」的正则片段。"""
    chars = _significant(term)
    if len(chars) < _MIN_CHARS:
        return None
    if all(ch.isascii() for ch in chars) and len(chars) < _MIN_ASCII_CHARS:
        return None
    body = r"[\W_]*".join(re.escape(ch) for ch in chars)
    # 词首尾是 ASCII 字母时补单词边界；数字与汉字不补（"198964" 应命中 "8964"，
    # 汉字之间本就没有边界可言）。
    if chars[0].isascii() and chars[0].isalpha():
        body = r"(?<![a-z0-9])" + body
    if chars[-1].isascii() and chars[-1].isalpha():
        body = body + r"(?![a-z0-9])"
    return body


def _is_ascii_word(term: str) -> bool:
    chars = _significant(term)
    return bool(chars) and all(ch.isascii() and ch.isalpha() for ch in chars)


def _library_pattern(words: list[str], key: str, *, ascii_only: bool) -> re.Pattern | None:
    cache_key = f"{key}:{'ascii' if ascii_only else 'strict'}"
    if cache_key in _PATTERN_CACHE:
        return _PATTERN_CACHE[cache_key]
    parts: list[str] = []
    for word in words:
        if ascii_only and not _is_ascii_word(word):
            continue
        fragment = _term_pattern(word)
        if fragment:
            parts.append(fragment)
    compiled = re.compile("(?:" + "|".join(parts) + ")") if parts else None
    _PATTERN_CACHE[cache_key] = compiled
    return compiled


def _library_first_chars(words: list[str], key: str, *, ascii_only: bool) -> frozenset[str]:
    """词条首字符集合：命中必然以其中之一开头，用于毫秒级预过滤。"""
    cache_key = f"{key}:{'ascii' if ascii_only else 'strict'}"
    if cache_key in _FIRST_CHARS:
        return _FIRST_CHARS[cache_key]
    chars: set[str] = set()
    for word in words:
        if ascii_only and not _is_ascii_word(word):
            continue
        if _term_pattern(word):
            significant = _significant(word)
            if significant:
                chars.add(significant[0])
    result = frozenset(chars)
    _FIRST_CHARS[cache_key] = result
    return result


def hit(name: str, content: str, *, overseas: bool, cn: bool) -> bool:
    """留言姓名 + 正文是否命中任一已开启的词库。两套都关时恒为 False（零开销）。"""
    if not overseas and not cn:
        return False
    libraries: list[tuple[str, list[str]]] = []
    if overseas:
        libraries.append(("overseas", OVERSEAS_WORDS))
    if cn:
        libraries.append(("cn", CN_WORDS))
    for field in (name, content):
        base = _norm(field)
        if not base:
            continue
        # 纯中文（无 ASCII 字母数字）时，Leet / 压平两条激进路径不可能命中
        # 纯 ASCII 词条，直接跳过 —— 长中文留言的主要开销在这里省掉。
        has_ascii = any(ch.isascii() and ch.isalnum() for ch in base)
        # 变换后与原文相同就没有单独搜索的价值（strict 已覆盖原文）。
        leet_text = _leet(base) if has_ascii and any(ch in _LEET_SRC for ch in base) else ""
        collapsed = _collapse(base) if has_ascii and _has_run(base) else ""
        for key, words in libraries:
            strict_first = _library_first_chars(words, key, ascii_only=False)
            if strict_first and not strict_first.isdisjoint(base):
                strict = _library_pattern(words, key, ascii_only=False)
                if strict and strict.search(base):
                    return True
            if not leet_text and not collapsed:
                continue
            ascii_first = _library_first_chars(words, key, ascii_only=True)
            if not ascii_first:
                continue
            ascii_pat = _library_pattern(words, key, ascii_only=True)
            if not ascii_pat:
                continue
            if leet_text and not ascii_first.isdisjoint(leet_text) and ascii_pat.search(leet_text):
                return True
            if collapsed and not ascii_first.isdisjoint(collapsed) and ascii_pat.search(collapsed):
                return True
    return False
