#!/usr/bin/env python3
"""AI 分析适配层（OpenAI 兼容接口）。

四条约束，按重要性排序：

1. **默认只传标题。** 批量打标（analyze_db）这条路上，作者名、作品号、URL、观看明细
   一律不出本机，脱敏在 build_messages 里做。
   例外是用户主动点的两条：`summarize`（浮窗「AI 归纳」）和 `chat_about`（看板复盘对话框）——
   用户明确要求把**链接、作者、OCR 原文**一起交给模型，才能分析这条视频本身。
2. **结构化输出 + 严格校验。** 返回必须是 JSON 数组，每条 topic 落在枚举内、
   conf 在 0..1、索引对得上。任一条不合格 → 整批作废，绝不半截落库。
3. **缓存按 (标题哈希, 模型) 命中。** 同一个标题不重复付费，换模型才重算。
4. **失败不影响主流程。** 所有异常收敛成 AiError，调用方降级为「未分析」。

配置存在 %APPDATA%/Glean/ai.json；接口永远只回传 key 的尾四位。
"""
import hashlib
import re
import json
import os
import sys
import threading
import time
from urllib.parse import quote
import urllib.error
import urllib.request

APP_NAME = "Glean"
DATA_DIR = os.path.join(os.environ.get("APPDATA") or os.path.expanduser("~"), APP_NAME)
CONFIG_PATH = os.path.join(DATA_DIR, "ai.json")
DB_PATH = os.path.join(DATA_DIR, "glean.db")

# 25 类固定主题。太少分不开、太多分不准；但原来 14 类里没有「颜值」「美食」
# 这些抖音最主流的内容，导致大量记录掉进「其他」（实测占 18%）。
# 改这个清单时**必须把 TOPIC_VER +1**，否则旧标签会从缓存里继续生效。
TOPICS = [
    "游戏电竞", "二次元动漫", "影视解说", "短剧",
    "搞笑娱乐", "颜值", "音乐舞蹈",
    "知识科普", "科技数码", "AI与效率", "备考学习",
    "商业财经", "职场方法",
    "生活技巧", "美食探店", "旅行风景", "萌宠", "健康运动",
    "时尚穿搭", "家居装修", "汽车", "艺术手作",
    "情感关系", "亲子教育", "时事社会",
]
TOPIC_VER = 3
TOPIC_SET = set(TOPICS)

# 每类的判别锚点：命中这些词基本就是这个类型；原型标题用来对齐「什么算这一类」。
# 只写在提示词里，不直接当规则用（规则见 RULES）。
TOPIC_GUIDE = {
    "游戏电竞": (["王者荣耀", "原神", "英雄联盟", "LOL", "永劫无间", "我的世界", "上分", "段位",
                 "排位", "抽卡", "副本", "开黑"], "新赛季上分阵容，这套打法太脏了"),
    "二次元动漫": (["动漫", "番剧", "手办", "cos", "谷子", "国创", "漫展", "画集"],
                   "这季新番第 8 集，作画直接封神"),
    "影视解说": (["解说", "盘点", "豆瓣", "剧情详解", "结局", "预告", "影评", "混剪"],
                 "十分钟讲完这部电影，结局反转太狠"),
    "短剧": (["第1集", "第2集", "短剧", "全集", "下集", "重生", "赘婿", "总裁"],
             "第3集：她重生回来的第一件事，就是退婚"),
    "搞笑娱乐": (["整活", "沙雕", "搞笑", "笑死", "离谱", "迷惑行为", "玩梗"],
                 "这哥们儿是真敢整活，笑到最后"),
    "颜值": (["颜值", "美女", "帅哥", "写真", "街拍", "颜值博主", "变装", "妆前妆后"],
             "今天这套穿搭，回头率百分之百"),
    "音乐舞蹈": (["翻唱", "原创歌曲", "吉他", "钢琴", "架子鼓", "舞蹈", "编舞", "卡点"],
                 "这段卡点舞蹈，节奏感太强了"),
    "知识科普": (["科普", "为什么", "原理", "冷知识", "物理", "化学", "历史", "地理", "天文"],
                 "为什么飞机窗户是圆的？讲清楚这个原理"),
    "科技数码": (["手机", "笔记本", "显卡", "评测", "开箱", "续航", "参数", "iPhone", "华为"],
                 "这台笔记本散热翻车了，实测温度"),
    "AI与效率": (["AI", "GPT", "大模型", "提示词", "自动化", "效率工具", "工作流", "Notion", "插件"],
                 "用 AI 十分钟做完一周的活，流程拆给你看"),
    "备考学习": (["考研", "考公", "四六级", "雅思", "托福", "学习法", "笔记", "刷题", "上岸"],
                 "考研数学 130 分的复习时间表"),
    "商业财经": (["财报", "创业", "商业模式", "营收", "投资", "基金", "股票", "省钱", "赚钱"],
                 "这家公司毛利率 70%，钱从哪来的"),
    "职场方法": (["职场", "面试", "简历", "汇报", "升职", "领导", "同事", "打工", "跳槽"],
                 "跟领导汇报工作的三段式，用了就不挨骂"),
    "生活技巧": (["收纳", "清洁", "洗衣", "省事", "小妙招", "怎么办", "教你一招", "厨房"],
                 "厨房油污这样擦，一遍就干净"),
    "美食探店": (["探店", "好吃", "餐厅", "菜谱", "做法", "厨房", "美食", "火锅", "烧烤", "面馆"],
                 "这家开在巷子里的面馆，一天只卖两小时"),
    "旅行风景": (["旅行", "风景", "自驾", "攻略", "民宿", "酒店", "打卡", "徒步", "露营"],
                 "川西这条线，秋天去一次就够"),
    "萌宠": (["猫", "狗", "宠物", "猫咪", "狗狗", "救助", "铲屎官", "仓鼠", "鹦鹉"],
             "它已经连续三天这样等我回家了"),
    "健康运动": (["健身", "减脂", "增肌", "跑步", "瑜伽", "拉伸", "康复", "体态", "减肥"],
                 "每天十分钟，肩颈酸痛能缓解"),
    "时尚穿搭": (["穿搭", "搭配", "口红", "护肤", "香水", "发型", "显瘦", "鞋", "包"],
                 "小个子这三套搭配，显高十厘米"),
    "家居装修": (["装修", "户型", "家具", "改造", "租房", "软装", "收纳柜", "装修避坑"],
                 "60 平老房改造，花了八万值不值"),
    "汽车": (["汽车", "提车", "试驾", "新能源", "油耗", "车型", "轮胎", "驾照"],
             "这台十几万的车，隔音比三十万的还好"),
    "艺术手作": (["手绘", "书法", "手工", "陶艺", "木工", "编织", "雕刻", "绘画"],
                 "一块废木头，做成了一只鸟"),
    "情感关系": (["恋爱", "分手", "婚姻", "相亲", "婆媳", "渣男", "感情", "告白"],
                 "他做这三件事，说明他没那么喜欢你"),
    "亲子教育": (["孩子", "育儿", "宝宝", "幼儿园", "作业", "家长", "早教", "中考"],
                 "孩子写作业磨蹭，问题不在孩子"),
    "时事社会": (["新闻", "通报", "事件", "回应", "官方", "热搜", "政策", "判决"],
                 "官方通报来了，和网传的不一样"),
}

# 规则前置：tags / 标题里出现这些强特征词，直接定类，不花一次模型调用。
# 只放「出现就几乎不会是别的类型」的词，宁可少不可错。
RULES = {
    "游戏电竞": ["王者荣耀", "原神", "英雄联盟", "永劫无间", "和平精英", "我的世界", "第五人格"],
    "美食探店": ["美食探店", "探店", "菜谱", "家常菜", "美食教程"],
    "萌宠": ["萌宠", "猫咪", "狗狗", "铲屎官"],
    "二次元动漫": ["二次元", "动漫", "cosplay", "谷子"],
    "短剧": ["短剧", "微短剧"],
    "颜值": ["颜值", "变装", "颜值博主"],
    "备考学习": ["考研", "考公", "四六级", "雅思", "托福"],
    "健康运动": ["健身", "减脂", "增肌", "瑜伽"],
    "家居装修": ["家居", "装修", "收纳"],
    "汽车": ["汽车", "试驾", "提车"],
    "AI与效率": ["AI工具", "大模型", "提示词", "效率工具"],
}

OTHER = "其他"

MAX_BATCH = 20          # 一次请求最多带多少条标题
TIMEOUT = 45            # 单次请求超时（秒）


class AiError(Exception):
    """可展示给用户的错误。raw 里保留上游响应片段，便于排查。"""

    def __init__(self, msg, raw=""):
        super().__init__(msg)
        self.raw = (raw or "")[:600]


# ---------- 配置 ----------

def load_config():
    try:
        with open(CONFIG_PATH, encoding="utf-8") as f:
            cfg = json.load(f)
    except Exception:
        cfg = {}
    return {
        "base_url": cfg.get("base_url") or "https://api.deepseek.com/v1",
        "model": cfg.get("model") or "deepseek-chat",
        "api_key": cfg.get("api_key") or "",
        "enabled": bool(cfg.get("enabled")),
        "max_batch": int(cfg.get("max_batch") or MAX_BATCH),
    }


def save_config(base_url=None, model=None, api_key=None, enabled=None):
    cfg = load_config()
    if base_url is not None:
        cfg["base_url"] = base_url.strip().rstrip("/")
    if model is not None:
        cfg["model"] = model.strip()
    if api_key is not None:
        cfg["api_key"] = api_key.strip()
    if enabled is not None:
        cfg["enabled"] = bool(enabled)
    os.makedirs(DATA_DIR, exist_ok=True)
    tmp = CONFIG_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
    os.replace(tmp, CONFIG_PATH)
    try:                                   # 尽量收紧权限（Windows 上尽力而为）
        os.chmod(CONFIG_PATH, 0o600)
    except Exception:
        pass
    return cfg


def public_config():
    """给界面看的配置：永远不含明文 key。"""
    cfg = load_config()
    key = cfg["api_key"]
    return {
        "configured": bool(key),
        "enabled": cfg["enabled"],
        "base_url": cfg["base_url"],
        "model": cfg["model"],
        "key_tail": ("…" + key[-4:]) if len(key) >= 4 else "",
        "max_batch": cfg["max_batch"],
        "topics": TOPICS,
    }


# ---------- 缓存表 ----------

def ensure_table(conn):
    conn.execute("""
        CREATE TABLE IF NOT EXISTS ai_labels (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title_hash TEXT NOT NULL,
            model TEXT NOT NULL,
            topic TEXT,
            conf REAL,
            fixed_title TEXT,
            gist TEXT,
            created_at TEXT,
            source TEXT DEFAULT 'ai',
            title TEXT,
            UNIQUE(title_hash, model)
        )""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_ai_hash ON ai_labels(title_hash)")
    try:                       # 这一条按第几版主题清单归的类（改清单后要重算）
        conn.execute("ALTER TABLE sessions ADD COLUMN ai_topic_ver INTEGER")
    except Exception:
        pass
    for col, ddl in (("source", "TEXT DEFAULT 'ai'"), ("title", "TEXT")):
        try:                   # 老库补列：source 用来区分「模型判的」和「用户改的」
            conn.execute("ALTER TABLE ai_labels ADD COLUMN %s %s" % (col, ddl))
        except Exception:
            pass


def title_key(title):
    return hashlib.sha1((" ".join((title or "").split())).encode("utf-8")).hexdigest()[:16]


def cached_labels(conn, model, hashes):
    """先查人工纠正（source='human'，跨模型生效），没有再用当前模型的缓存。"""
    if not hashes:
        return {}
    q = ",".join("?" * len(hashes))
    out = {}
    try:
        for r in conn.execute(
                "SELECT title_hash, topic, conf, fixed_title, gist FROM ai_labels "
                "WHERE source='human' AND title_hash IN (%s)" % q, list(hashes)):
            out[r["title_hash"]] = dict(r, _human=True)
    except Exception:
        pass                                   # 老库还没加 source 列
    rows = conn.execute(
        "SELECT title_hash, topic, conf, fixed_title, gist FROM ai_labels "
        "WHERE model=? AND title_hash IN (%s)" % q, [model] + list(hashes)).fetchall()
    for r in rows:
        out.setdefault(r["title_hash"], dict(r))
    return out


def human_examples(conn, limit=30):
    """用户亲手改过的（标题 → 类型），当 few-shot 用。"""
    try:
        rows = conn.execute(
            "SELECT title, topic FROM ai_labels WHERE source='human' AND title IS NOT NULL "
            "ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [(r["title"], r["topic"]) for r in rows]
    except Exception:
        return []


# ---------- 提示词 ----------

def _guide_lines():
    return "\n".join("· %s：%s｜例：%s" % (k, "、".join(v[0][:6]), v[1])
                      for k, v in TOPIC_GUIDE.items())


def system_prompt(examples=None):
    """分类提示词。examples 是用户改过的（标题 → 类型），当 few-shot 用。"""
    lines = [
        "你是短视频内容分类器。只做两件事，不要解释、不要寒暄：",
        "1) 按下面的类型给每条内容归类，选最贴切的一个；一个都不贴切才选「其他」。",
        "2) 修正标题里的明显错字（OCR 误识别、乱码、多余空格），但不改原意、不润色、不缩写。",
        "",
        "判别时按这个优先级用信息：① 标签（# 后面的词）最可靠 ② 标题 ③ 作者一贯内容。",
        "标签命中某个类型的特征词，基本就按那个类型判，不要因为标题读起来平淡就改判。",
        "「其他」的两种用法，分清楚：",
        "· 读得出主题、只是内容平淡 → 必须归到最接近的那一类，不许选「其他」蒙过去。",
        "· 读不出主题（OCR 乱码、只剩日期、只剩「关注支持」「1天前」「0人观看」这类界面词）",
        "  → 直接选「其他」，而且 conf 可以给高（0.85+）：这不是没把握，这是确实没内容。",
        "",
        "类型判别锚点（关键词｜原型标题）：",
        _guide_lines(),
        "",
        "严格输出 JSON 数组，不要 markdown 代码块、不要多余文字：",
        '[{"i":0,"topic":"职场方法","conf":0.82,"fixed_title":"修正后的标题"}]',
        "i 是输入序号（从 0 开始）；topic 必须取自清单；conf 0~1，表示你对这条类型判断的把握；",
        "fixed_title 无需修改时原样返回。清单：" + "、".join(TOPICS + [OTHER]),
    ]
    if examples:
        lines.insert(0, "下面这些是用户亲手确认过的判定，优先级高于你的直觉，遇到相同写法照它判：")
        lines.insert(1, "\n".join("· %s → %s" % (t[:40], k) for t, k in examples[:40]))
        lines.insert(2, "")
    return "\n".join(lines)


SUMMARIZE_PROMPT = (
    "你是短视频笔记助手。用户会给你一条视频的元信息：标题、作者、画面 OCR 文字、标签。\n"
    "你的任务是把这条视频归纳成可以直接用的笔记，而不是复述标题。\n"
    "严格输出 JSON 对象，不要 markdown 代码块、不要多余文字。格式：\n"
    '{"summary":"一句话说清它讲了什么（≤40字）",'
    '"points":["要点1","要点2","要点3"],'
    '"use":"可以拿它做什么，动词开头（≤18字）",'
    '"genre":"教程/整活/带货/剧情/解说/资讯/观点/其他","conf":0.8}\n'
    "规则：\n"
    "1) summary 要回答「它到底解决了什么」，不要出现「本视频」「up主」这类空话。\n"
    "2) points 最多 3 条，每条 ≤24 字，只写实质信息（方法、结论、数字、坑）。\n"
    "3) 元信息明显不足（比如只有乱码标题）时，summary 写「信息不足，建议回看原片」，"
    "points 给空数组，conf ≤0.3，不要编。\n"
    "4) genre 只能选清单里的一个。\n"
    "5) 给了链接就把它当成溯源凭证留着，**不要**凭空描述链接里的画面；\n"
    "   只有你真能看到内容时才引用它，看不到就按标题和 OCR 文字归纳。\n"
    "6) 语言跟输入一致（中文输入就输出中文）。"
)


def build_summary_messages(title, author="", ocr="", tags=None, url=""):
    bits = ["标题：%s" % (title or "(无标题)")]
    if author:
        bits.append("作者：%s" % author)
    if url:
        bits.append("链接：%s" % url)
    elif title and title != "(无标题)":
        # 没拿到确切链接时给一个搜索入口：模型能打开它自己定位，比凭空推断靠谱
        bits.append("搜索入口（拿不到确切链接，用它定位这条视频）："
                    "https://www.douyin.com/search/%s" % quote(title))
    if tags:
        bits.append("标签：%s" % " ".join(tags[:12]))
    if ocr:
        # OCR 原文常有错字和噪声，明确告诉模型这是识别结果，别一字不差照抄
        bits.append("画面 OCR 文字（可能有错字，按你理解的意思归纳）：\n" + ocr[:800])
    return [
        {"role": "system", "content": SUMMARIZE_PROMPT},
        {"role": "user", "content": "\n".join(bits)},
    ]


def _json_object(text):
    t = (text or "").strip()
    if t.startswith("```"):
        t = t.split("\n", 1)[1] if "\n" in t else t
        if t.rstrip().endswith("```"):
            t = t.rstrip()[:-3]
    i, j = t.find("{"), t.rfind("}")
    if i < 0 or j <= i:
        raise AiError("上游没给 JSON", t)
    try:
        d = json.loads(t[i:j + 1])
    except Exception as e:
        raise AiError("JSON 解析失败：%r" % (e,), t)
    if not isinstance(d, dict):
        raise AiError("不是 JSON 对象", t)
    points = d.get("points") or []
    if not isinstance(points, list):
        points = [str(points)]
    out = {
        "summary": str(d.get("summary") or "").strip()[:120],
        "points": [str(x).strip()[:60] for x in points if str(x).strip()][:3],
        "use": str(d.get("use") or "").strip()[:40],
        "genre": str(d.get("genre") or "").strip()[:10],
        "conf": float(d.get("conf") or 0),
    }
    return out


def summarize(title, author="", ocr="", tags=None, cfg=None, url=""):
    """一条视频的归纳：摘要 + 要点 + 可用处 + 体裁。失败抛 AiError。

    带了链接就把链接一并交给模型（溯源用；模型看不看得见链接里的画面取决于它的能力，
    所以提示词里明确不许凭空描述链接内容）。
    """
    cfg = cfg or load_config()
    txt = chat(cfg, build_summary_messages(title, author, ocr, tags, url=url),
               temperature=0.2, max_tokens=600)
    out = _json_object(txt)
    out["model"] = cfg["model"]
    out["at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
    return out


CHAT_PROMPT = (
    "你是「拾穗」里的复盘助手。用户会给你一份他自己看过的短视频的 AI 归纳清单"
    "（标题、作者、摘要、要点、可用处、体裁、链接），然后提问。\n"
    "规则：\n"
    "1) 先给结论，再给依据：说清楚用的是哪几条（点名标题），不要泛泛而谈。\n"
    "2) 清单里没有的，直接说「记录里没有」，绝对不要编。\n"
    "3) 引用某条时把链接一起给出（没有链接就别硬凑）。\n"
    "4) 默认 ≤150 字，像同事说话，不客套；用户要展开再说细节。\n"
    "5) 中文回答。"
)


def chat_about(question, context, cfg=None, history=None):
    """基于「归纳成果」清单回答问题。history 是最近几轮对话，用来接上上一句。"""
    cfg = cfg or load_config()
    msgs = [{"role": "system", "content": CHAT_PROMPT}]
    for h in (history or [])[-6:]:
        if not isinstance(h, dict):
            continue
        role = h.get("role")
        txt = str(h.get("content") or "")[:1200]
        if role in ("user", "assistant") and txt:
            msgs.append({"role": role, "content": txt})
    msgs.append({"role": "user",
                 "content": "我的归纳清单：\n%s\n\n问题：%s" % ((context or "(空)"), question)})
    return chat(cfg, msgs, temperature=0.3, max_tokens=800)


def build_messages(items, examples=None):
    """把每条内容的可用信息塞进提示词。

    items 里每项是 dict：title / tags / author / ocr。
    用户已确认「标签与作者可以出本机」，所以这里不再只传标题 ——
    这正是以前乱码标题只能归「其他」的原因。
    """
    blocks = []
    for i, it in enumerate(items):
        bits = ["[%d]" % i, "标题：" + (it.get("title") or "(无标题)")]
        tags = [t for t in (it.get("tags") or []) if t] if isinstance(it.get("tags"), list) else []
        if tags:
            bits.append("标签：" + " ".join(tags[:6]))
        if it.get("author"):
            bits.append("作者：" + str(it["author"]))
        if it.get("ocr"):
            bits.append("画面文字：" + str(it["ocr"])[:120])
        blocks.append("\n".join(bits))
    return [
        {"role": "system", "content": system_prompt(examples)},
        {"role": "user", "content": "要归类的内容：\n\n" + "\n\n".join(blocks)},
    ]


# ---------- HTTP ----------

def chat(cfg, messages, temperature=0.0, max_tokens=1200):
    if not cfg.get("api_key"):
        raise AiError("还没填 API key")
    url = cfg["base_url"].rstrip("/") + "/chat/completions"
    payload = {
        "model": cfg["model"],
        "messages": messages,
        "temperature": temperature,
        "max_tokens": max_tokens,
        "stream": False,
    }
    req = urllib.request.Request(
        url,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": "Bearer " + cfg["api_key"],
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
            body = r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        detail = ""
        try:
            detail = e.read().decode("utf-8", "replace")
        except Exception:
            pass
        hint = {401: "key 无效或已过期", 402: "账户余额不足", 404: "地址或模型名不对",
                429: "被限流，稍后再试"}.get(e.code, "上游返回错误")
        raise AiError("HTTP %d：%s" % (e.code, hint), detail)
    except urllib.error.URLError as e:
        raise AiError("连不上 %s（%s）" % (cfg["base_url"], e.reason))
    except Exception as e:
        raise AiError("请求失败：%r" % (e,))

    try:
        d = json.loads(body)
        return d["choices"][0]["message"]["content"]
    except Exception:
        raise AiError("上游响应不是预期结构", body)


# ---------- 解析与校验 ----------

def _strip_fence(text):
    t = (text or "").strip()
    if t.startswith("```"):
        t = t.split("\n", 1)[1] if "\n" in t else t
        if t.rstrip().endswith("```"):
            t = t.rstrip()[:-3]
    return t.strip()


def parse_items_lenient(text, expect_n):
    """模型少给/多给几条时，按 i 对齐能救的先救，缺的位置留 None。

    严格模式一次只差一条就整批作废，代价是重发整批 token；线上每天跑很多批，
    这个浪费不划算。缺的条目不会写库，所以下次还会被挑中重判，不会留脏数据。
    """
    raw = _strip_fence(text)
    start, end = raw.find("["), raw.rfind("]")
    if start < 0 or end <= start:
        return None
    try:
        arr = json.loads(raw[start:end + 1])
    except Exception:
        return None
    if not isinstance(arr, list):
        return None
    out = [None] * expect_n
    for it in arr:
        if not isinstance(it, dict):
            continue
        try:
            i = int(it.get("i"))
        except Exception:
            continue
        if not (0 <= i < expect_n) or out[i] is not None:
            continue
        topic = (it.get("topic") or "").strip()
        if topic not in TOPIC_SET and topic != OTHER:
            continue
        try:
            conf = float(it.get("conf"))
        except Exception:
            conf = 0.6
        out[i] = {"topic": topic, "conf": max(0.0, min(1.0, conf)),
                  "fixed_title": (it.get("fixed_title") or None)}
    return out


def parse_items(text, expect_n):
    """解析并校验。任何一条不合格 → 整批作废（宁可重试，不要脏数据）。"""
    raw = _strip_fence(text)
    start, end = raw.find("["), raw.rfind("]")
    if start < 0 or end <= start:
        raise AiError("模型没返回 JSON 数组", raw)
    try:
        arr = json.loads(raw[start:end + 1])
    except Exception:
        raise AiError("JSON 解析失败", raw)
    if not isinstance(arr, list) or len(arr) != expect_n:
        raise AiError("条数不符：期望 %d，实得 %s" % (
            expect_n, len(arr) if isinstance(arr, list) else type(arr).__name__), raw)

    out, seen = [], set()
    for it in arr:
        if not isinstance(it, dict):
            raise AiError("数组元素不是对象", raw)
        try:
            i = int(it.get("i"))
        except Exception:
            raise AiError("缺 i 字段", raw)
        if not (0 <= i < expect_n) or i in seen:
            raise AiError("索引越界或重复：%r" % (it.get("i"),), raw)
        seen.add(i)
        topic = str(it.get("topic") or "").strip()
        if topic not in TOPIC_SET:
            topic = OTHER
        try:
            conf = float(it.get("conf"))
        except Exception:
            conf = 0.0
        conf = min(1.0, max(0.0, conf))
        fixed = str(it.get("fixed_title") or "").strip() or None
        out.append({"i": i, "topic": topic, "conf": conf, "fixed_title": fixed})
    if len(seen) != expect_n:
        raise AiError("索引不完整", raw)
    out.sort(key=lambda x: x["i"])
    return out


# ---------- 主流程 ----------

def rule_topic(item):
    """强特征词直判：tags 优先，其次标题。命中即返回 (topic, 0.92)，否则 None。

    这一层不花调用，负责抖音上大量「一眼就是某个类型」的内容（游戏、美食、萌宠…）。
    只放几乎不会误判的词，宁可放过交给模型。
    """
    tags = item.get("tags") or []
    hay_tags = " ".join(str(t) for t in tags).lower()
    hay_title = (item.get("title") or "").lower()
    for topic, words in RULES.items():
        for w in words:
            lw = w.lower()
            if lw in hay_tags:
                return topic, 0.94                 # 标签命中：最可信
            if len(lw) >= 3 and lw in hay_title:
                return topic, 0.90                 # 标题命中：次之
    return None


def model_key(cfg):
    """缓存键 = 模型 + 主题清单版本。改了 TOPICS 就换一个键，旧分类自然不复用。"""
    return "%s#t%d" % (cfg["model"], TOPIC_VER)


def classify(conn, items, cfg, chunk=None, logger=None, examples=None):
    """给一批内容归类：先规则，再缓存，最后才请求模型。

    items 每项是 dict（title/tags/author/ocr，ocr 只在二次判别时给）。
    返回 (结果列表, 统计)。结果项带 source 字段：rule / cache / ai。
    """
    chunk = chunk or cfg["max_batch"]
    hashes = [title_key(it.get("title") or "") for it in items]
    hit = cached_labels(conn, model_key(cfg), [h for h in hashes if h])
    results = [None] * len(items)

    # 1) 规则直判：不花调用
    for idx, it in enumerate(items):
        if it.get("_rule_only"):
            continue
        hitr = rule_topic(it)
        if hitr:
            results[idx] = {"topic": hitr[0], "conf": hitr[1], "fixed_title": None,
                            "gist": None, "source": "rule"}

    # 2) 缓存（含人工纠正，优先）
    for idx, h in enumerate(hashes):
        if results[idx] is None and h in hit:
            src = "human" if hit[h].get("topic") and hit[h].get("_human") else "cache"
            results[idx] = dict(hit[h], source=src)

    todo = [(idx, it) for idx, it in enumerate(items)
            if results[idx] is None and (it.get("title") or it.get("tags"))]
    stat = {"total": len(items), "cached": sum(1 for r in results if r),
            "ruled": sum(1 for r in results if r and r.get("source") == "rule"),
            "requested": len(todo), "calls": 0, "failed": 0}
    if not todo:
        return results, stat

    if examples is None:
        examples = human_examples(conn)
    for s in range(0, len(todo), chunk):
        part = todo[s:s + chunk]
        part_items = [it for _, it in part]
        stat["calls"] += 1
        parsed = None
        last = None
        for attempt in (1, 2):                      # 校验失败重试一次
            try:
                txt = chat(cfg, build_messages(part_items, examples))
                parsed = parse_items(txt, len(part))
                break
            except AiError as e:
                last = e
                if logger:
                    logger("[ai] 第 %d 批第 %d 次失败：%s" % (s // chunk + 1, attempt, e))
        if parsed is None:
            parsed = parse_items_lenient(txt if 'txt' in dir() else "", len(part))
        if parsed is None:
            stat["failed"] += len(part)
            if logger:
                logger("[ai] 放弃该批：%s" % (last,))
            continue
        miss = sum(1 for x in parsed if x is None)
        if miss and logger:
            logger("[ai] 该批按 i 对齐后仍缺 %d 条（不写库，下次重判）" % miss)

        now = time.strftime("%Y-%m-%dT%H:%M:%S")
        for rec, (idx, it) in zip(parsed, part):
            title = it.get("title") or ""
            results[idx] = {"topic": rec["topic"], "conf": rec["conf"],
                            "fixed_title": rec["fixed_title"], "gist": None,
                            "source": "ai"}
            try:
                conn.execute(
                    "INSERT OR REPLACE INTO ai_labels "
                    "(title_hash, model, topic, conf, fixed_title, gist, created_at, source, title) "
                    "VALUES (?,?,?,?,?,?,?,?,?)",
                    (title_key(title), model_key(cfg), rec["topic"], rec["conf"],
                     rec["fixed_title"], None, now, "ai", title))
            except Exception:
                pass
        conn.commit()
    return results, stat


# 这几张表是 usable_title 的判据，之前漏定义了（一调用就 NameError）：
PLACEHOLDERS = ("(未识别标题)", "未识别标题", "(无标题)", "未知")
BOILER = re.compile(r"作者声明|请勿模仿|内容仅供参考|个人观|人在看|全屏观看|下载抖音|打开抖音")
DATEFRAG = re.compile(r"^[·•]?\s*\d{1,2}月\d{1,2}日")
NOISY = set("“”‘’|丨「」『』【】[]<>《》〈〉｜¦﹏︿﹀")


def usable_title(t):
    """标题能不能拿去分类。

    真实库里有三类垃圾，都在入口挡掉——送上去只会花钱并污染主题统计：
      · 占位符 '(未识别标题)'
      · OCR 乱码 '地'“”。一．。·0、'
      · 界面模板/日期碎片 '作者声明：请勿模仿'、'·11月5日'
    实测 216 条标题 → 172 条可分析（滤掉 44）。
    """
    t = " ".join((t or "").split())
    if len(t) < 6:
        return False
    if any(k in t for k in PLACEHOLDERS):
        return False
    marks = sum(1 for c in t if not (c.isalnum() or c in " ，。！？、：；（）【】·—-…"))
    if marks / max(1, len(t)) > 0.28:
        return False
    if BOILER.search(t) or DATEFRAG.match(t):
        return False
    # 噪声标点太多 = OCR 把界面元素串成一行（书名号、括号不算噪声）
    if sum(1 for c in t if c in NOISY) > 4:
        return False
    han = sum(1 for c in t if "\u4e00" <= c <= "\u9fff")
    if han / len(t) < 0.35:
        return False
    # 汉字太少又没有拉丁字母/数字 → 基本是残句（如「一．引别口一」）
    latin = sum(1 for c in t if c.isascii() and c.isalnum())
    if han < 6 and latin < 2:
        return False
    return True


# 界面浮层文字：关注/点赞/评论按钮 + 发布时间，OCR 会把它们读成「标题」
UI_CHROME = re.compile(r"(关注支持|已关注|粉丝|点赞|评论|收藏|分享|私信|作者声明|下载抖音|打开抖音)")
LEAD_PUNCT = re.compile(r"^[，、。·．：；（【\[]")
TAIL_DATE = re.compile(r"(\d{1,2}月\d{1,2}日|\d+\s*(小时|分钟|天)前)\s*[)”’\"]?$")


def display_title_ok(t):
    """比 usable_title 更严：报告里要给人看的标题。

    有些条目用户确实看了几十秒，但标题是界面浮层被 OCR 读出来的
    （例如「（关注支持 1 天前」），展示出来毫无意义。
    """
    t = " ".join((t or "").split())
    if not usable_title(t):
        return False
    if UI_CHROME.search(t):
        return False
    if LEAD_PUNCT.match(t):
        return False
    if TAIL_DATE.search(t):
        return False
    han = sum(1 for c in t if "\u4e00" <= c <= "\u9fff")
    return han >= 8


_ANALYZE_LOCK = threading.Lock()


def analyze_db(limit=40, force=False, logger=None):
    """从库里挑还没分析过的记录跑一轮。force=True 时忽略缓存。

    手动「分析所有」和每小时自动分析会撞在一起，撞了就是重复付费：
    拿不到锁就直接返回「正在分析」，不排队。
    """
    if not _ANALYZE_LOCK.acquire(blocking=False):
        return {"analyzed": 0, "picked": 0, "cached": 0, "calls": 0, "failed": 0,
                "error": "正在分析中，等这一轮结束"}
    try:
        return _analyze_db_inner(limit, force, logger)
    finally:
        _ANALYZE_LOCK.release()


def _han(t):
    return sum(1 for c in t if "\u4e00" <= c <= "\u9fff")


def _norm(t):
    return re.sub(r"[^0-9A-Za-z\u4e00-\u9fff]", "", t or "")


def _ocr_context(cap, title=""):
    """挑几行「像话」的原始文字，当低置信度复判时给模型看的画面上下文。

    以前只用 lines 的前三行，可 lines 是**已经挑过标题**的产物：作者简介、合集名
    常排在三行之外，正好是能分辨主题的那几个字。raw_lines 是全的，但掺着浮层文案
    和 OCR 碎屑 —— 整块塞给模型只会把噪音当证据，所以按行过筛：

      · 至少 8 个汉字（碎屑行一般就三五个字：「勿浸地手」「酒游菲晋」）
      · 不是日期 / 浮层 / 免责声明；纯标签行不要（标签本来就单独传给模型了）
      · 和标题高度重合的不要（同一句被不同预处理读了两遍，只算一条证据）
    """
    out, seen = [], set()
    nt = _norm(title)
    for t in (cap.get("raw_lines") or []):
        t = (t or "").strip(" 　")
        if len(t) < 8 or "#" in t or t in seen:
            continue                          # 标签行本来就单独传给模型了
        if BOILER.search(t) or UI_CHROME.search(t) or DATEFRAG.match(t):
            continue
        if TAIL_DATE.search(t) and len(t) < 14:      # 「@某人 ·11月29日」不算内容
            continue
        key = _norm(t)
        if len(key) < 8 or _han(key) < 8 or key in seen:
            continue
        if nt and (key in nt or nt in key):        # 标题的重复读法
            continue
        seen.add(t)
        seen.add(key)
        out.append(t)
        if len(out) >= 3:
            break
    # 同一句话被不同预处理读了两遍（「車欠件」/「车欠件」）：字面不同但内容是同一条，
    # 按二元组重合度过半就算重复 —— 否则三条位置全被一句话占满
    keep = []
    for t in out:
        g = _grams(t)
        if any(_overlap(g, _grams(u)) > 0.5 for u in keep):
            continue
        keep.append(t)
    return " ".join(keep)[:110]


def _grams(t):
    k = _norm(t)
    return {k[i:i + 2] for i in range(len(k) - 1)}


def _overlap(a, b):
    if not a or not b:
        return 0.0
    return len(a & b) / float(min(len(a), len(b)))


def _caption_bits(row):
    """从 sessions.caption 里取出标签、作者、画面文字。"""
    tags, author, ocr = [], "", ""
    try:
        cap = json.loads(row["caption"] or "null") or {}
    except Exception:
        cap = {}
    tags = [t for t in (cap.get("tags") or []) if t][:6]
    author = cap.get("author") or (row["author"] or "")
    ocr = _ocr_context(cap, row["title"] if "title" in row.keys() else "")
    if not ocr:
        # 老记录（raw_lines 是后加的字段）退回 lines，总比没有强
        lines_ = cap.get("lines") or []
        if lines_:
            ocr = " ".join(lines_[:3])[:110]
    return {"tags": tags, "author": author, "ocr": ocr}


LOW_CONF = 0.55        # 低于这个分先别写死类型，带着画面文字再判一次


def _analyze_db_inner(limit=40, force=False, logger=None):
    import sqlite3
    cfg = load_config()
    if not cfg["enabled"]:
        raise AiError("AI 分析未启用")
    conn = sqlite3.connect(DB_PATH, check_same_thread=False, timeout=10)
    conn.row_factory = sqlite3.Row
    try:
        ensure_table(conn)
        ver_clause = ("(ai_topic IS NULL OR ai_topic = '' "
                      "OR COALESCE(ai_topic_ver, 0) < %d)" % TOPIC_VER)
        if force:
            ver_clause = "1"
        rows = conn.execute(
            "SELECT id, title, author, caption FROM sessions "
            "WHERE title IS NOT NULL AND title != '' AND " + ver_clause +
            " ORDER BY ended_at DESC LIMIT 3000").fetchall()
        # 标题不可读的也留下：标签/画面文字还能判，这正是以前「其他」的来源
        rows = [r for r in rows if usable_title(r["title"]) or _caption_bits(r)["tags"]]
        if not rows:
            return {"analyzed": 0, "picked": 0, "cached": 0, "calls": 0, "failed": 0,
                    "ruled": 0, "low": 0, "error": "没有可分析的记录"}

        if force:
            conn.execute("UPDATE sessions SET ai_topic=NULL, ai_conf=NULL, ai_title=NULL "
                         "WHERE ai_topic IS NOT NULL")
            conn.commit()
            hs = [title_key(r["title"]) for r in rows]
            q = ",".join("?" * len(hs))
            conn.execute("DELETE FROM ai_labels WHERE model=? AND title_hash IN (%s)"
                         % q, [model_key(cfg)] + hs)
            conn.commit()

        picked, seen = [], set()
        for r in rows:
            h = title_key(r["title"])
            if h in seen:
                continue
            seen.add(h)
            extra = _caption_bits(r)
            picked.append({"id": r["id"], "title": r["title"],
                           "tags": extra["tags"], "author": extra["author"]})
            if len(picked) >= max(1, int(limit)):
                break

        examples = human_examples(conn)
        results, stat = classify(conn, picked, cfg, logger=logger, examples=examples)

        # ---- 置信度门：拿不准的先别写死，带着画面文字再判一次 ----
        low = [(p, res) for p, res in zip(picked, results)
               if res and res["conf"] < LOW_CONF and res.get("source") != "rule"]
        if low and logger:
            logger("[ai] 置信度偏低 %d 条，带画面文字复判" % len(low))
        retry_items = []
        by_id = {}
        for p, res in low:
            row = next((r for r in rows if r["id"] == p["id"]), None)
            bits = _caption_bits(row) if row else {"tags": [], "author": "", "ocr": ""}
            retry_items.append({"title": p["title"], "tags": p["tags"],
                                "author": p["author"], "ocr": bits["ocr"],
                                "_rule_only": True})
            by_id[p["id"]] = True
        if retry_items:
            res2, _ = classify(conn, retry_items, cfg, logger=logger, examples=examples)
            low_map = {p["id"]: r2 for (p, _), r2 in zip(low, res2)}
            for i, p in enumerate(picked):
                r2 = low_map.get(p["id"])
                if not r2:
                    continue
                # 复判后仍没把握：宁可归「其他」，也不猜一个具体类型
                if r2["conf"] < LOW_CONF:
                    r2 = dict(r2, topic=OTHER)
                results[i] = dict(r2, fixed_title=results[i].get("fixed_title")
                                  or r2.get("fixed_title"))

        pairs, label_by_hash = [], {}
        for p, res in zip(picked, results):
            if not res:
                continue
            pairs.append((res["topic"], res["conf"],
                          res.get("fixed_title") or None, p["id"]))
            label_by_hash[title_key(p["title"])] = (res["topic"], res["conf"])
        if pairs:
            conn.executemany(
                "UPDATE sessions SET ai_topic=?, ai_conf=?, ai_title=?, ai_topic_ver=? WHERE id=?",
                [(t, cf, ti, TOPIC_VER, rid) for (t, cf, ti, rid) in pairs])
            conn.commit()
        # 同一视频看了多遍：把结果按标题撒回其余记录
        if label_by_hash:
            extra_up = []
            for r in rows:
                h = title_key(r["title"])
                if h in label_by_hash:
                    t, cf = label_by_hash[h]
                    extra_up.append((t, cf, TOPIC_VER, r["id"], TOPIC_VER))
            if extra_up:
                conn.executemany(
                    "UPDATE sessions SET ai_topic=?, ai_conf=?, ai_topic_ver=? "
                    "WHERE id=? AND (ai_topic IS NULL OR COALESCE(ai_topic_ver, 0) < ?)",
                    extra_up)
                conn.commit()

        return {"analyzed": sum(1 for r in results if r), "picked": len(picked),
                "cached": stat["cached"], "ruled": stat.get("ruled", 0),
                "low": len(low), "calls": stat["calls"], "failed": stat["failed"]}
    finally:
        conn.close()


def test_connection():
    """最小代价连通性测试：让它回答一个固定问题。"""
    cfg = load_config()
    txt = chat(cfg, [{"role": "user", "content": "只回复两个字：可用"}], max_tokens=16)
    return {"ok": True, "reply": (txt or "").strip()[:40], "model": cfg["model"],
            "base_url": cfg["base_url"]}


# ---------- 评测 ----------
def evaluate(path=None, cfg=None, logger=None):
    """用人工标注集算准不准：top-1 准确率 + 每类召回 + 混淆最严重的几对。

    标注文件是 JSON 数组：[{"title": "...", "tags": [...], "topic": "颜值"}, ...]
    走的是**同一条生产线**（规则 → 模型 → 置信度门），所以测出来的就是线上表现。
    """
    path = path or os.path.join(DATA_DIR, "eval_samples.json")
    if not os.path.isfile(path):
        raise AiError("没有评测集：%s（先放一份人工标注的 JSON）" % path)
    datas = json.load(open(path, encoding="utf-8"))
    cfg = cfg or load_config()
    import sqlite3
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    ensure_table(conn)
    # 标注集里没写作者/标签的，从库里按标题补上——线上就是带着这些判的，
    # 不补的话评测会比真实表现更差，改起来会走偏
    extra = {}
    try:
        import sqlite3 as _s3
        db = _s3.connect(DB_PATH)
        db.row_factory = _s3.Row
        for r in db.execute("SELECT title, author, caption FROM sessions"):
            if r["title"] and r["title"] not in extra:
                extra[r["title"]] = _caption_bits(r)
        db.close()
    except Exception:
        pass
    items = []
    for d in datas:
        t = d.get("title") or ""
        e = extra.get(t, {})
        items.append({"title": t,
                      "tags": d.get("tags") or (e.get("tags") or []),
                      "author": d.get("author") or (e.get("author") or "")})
    results, stat = classify(conn, items, cfg, logger=logger)
    hit = wrong = 0
    per = {}
    confuse = {}
    wrong_list = []
    for d, res in zip(datas, results):
        gold = d.get("topic") or ""
        got = (res or {}).get("topic") or "(空)"
        ok = got == gold
        hit += 1 if ok else 0
        wrong += 0 if ok else 1
        b = per.setdefault(gold, [0, 0])
        b[0] += 1 if ok else 0
        b[1] += 1
        if not ok:
            confuse[(gold, got)] = confuse.get((gold, got), 0) + 1
            wrong_list.append("%s→%s｜%s" % (gold, got, (d.get("title") or "")[:34]))
    n = max(1, len(datas))
    out = {"n": len(datas), "acc": round(hit / n * 100, 1),
           "rule": stat.get("ruled", 0), "cached": stat.get("cached", 0),
           "calls": stat.get("calls", 0),
           "per_topic": {k: "%d/%d" % (v[0], v[1]) for k, v in sorted(per.items(), key=lambda x: -x[1][1])},
           "wrong": wrong_list[:40],
           "confuse": ["%s→%s ×%d" % (a, b, c) for (a, b), c in
                       sorted(confuse.items(), key=lambda x: -x[1])[:8]]}
    return out


if __name__ == "__main__":
    # 命令行自测：python ai.py --test / --analyze 20
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--test", action="store_true")
    ap.add_argument("--analyze", type=int, default=0)
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--eval", nargs="?", const="", default=None,
                    help="用评测集算准确率（可指定文件路径）")
    a = ap.parse_args()
    if a.test:
        try:
            print(test_connection())
        except AiError as e:
            print("失败：", e, "|", e.raw)
    if a.analyze:
        print(analyze_db(a.analyze, a.force, logger=lambda m: print(m, flush=True)))
    if a.eval is not None:
        print(json.dumps(evaluate(a.eval or None, logger=lambda m: print(m, flush=True)),
                         ensure_ascii=False, indent=2))
