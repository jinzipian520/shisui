#!/usr/bin/env python3
"""
拾穗 · 抖音 PC 客户端采集器 v0.1

原理：不做注入、不抓包、不读控件树（那三条路都验证过不可行）。
      用 PW_RENDERFULLCONTENT 截取抖音窗口画面 + Windows 内置 OCR，
      读三样东西：标题、作者、进度条上的 "03:34 / 12:50"。
      有了播放位置，才能算出「看了多久 / 看完没有 / 拖回去没有」。

限制（必须知道）：
  · 只在抖音窗口处于前台且可见时采样，否则不计时（避免挂机算认真看）
  · 采样间隔 1 秒，位置精度 ±1 秒；比浏览器版的 ±0.1 秒粗
  · OCR 会认错字，标题偶有错别字，进度数字做了纠错处理

单独测试：
  python douyin_pc.py --watch          只打印，不入库
  python douyin_pc.py --run            采样并写入本地服务
"""
import ctypes
import ctypes.wintypes as wt
import difflib
import hashlib
import scoring
import json
import os
import re
import sys
import threading
import time
import urllib.request

# ---------- 窗口抓取 ----------
u32 = ctypes.windll.user32
g32 = ctypes.windll.gdi32
try:
    ctypes.windll.shcore.SetProcessDpiAwareness(2)
except Exception:
    u32.SetProcessDPIAware()


# 句柄是 64 位的：不声明 argtypes，ctypes 会按 c_int 转换，
# 偶尔碰到 > 2^31 的句柄就抛 OverflowError（表现为「采样异常」偶发丢一帧）。
_HDC = wt.HDC
u32.GetWindowDC.argtypes = [wt.HWND]
u32.GetWindowDC.restype = _HDC
u32.GetDC.argtypes = [wt.HWND]
u32.GetDC.restype = _HDC
u32.ReleaseDC.argtypes = [wt.HWND, _HDC]
u32.PrintWindow.argtypes = [wt.HWND, _HDC, wt.UINT]
u32.PrintWindow.restype = wt.BOOL
u32.GetWindowRect.argtypes = [wt.HWND, ctypes.POINTER(wt.RECT)]
u32.GetClientRect.argtypes = [wt.HWND, ctypes.POINTER(wt.RECT)]
u32.GetForegroundWindow.restype = wt.HWND
u32.GetAncestor.argtypes = [wt.HWND, wt.UINT]
u32.GetAncestor.restype = wt.HWND
u32.IsWindow.argtypes = [wt.HWND]
u32.IsWindow.restype = wt.BOOL
u32.IsIconic.argtypes = [wt.HWND]
u32.IsIconic.restype = wt.BOOL
u32.IsWindowVisible.argtypes = [wt.HWND]
u32.IsWindowVisible.restype = wt.BOOL
g32.CreateCompatibleDC.argtypes = [_HDC]
g32.CreateCompatibleDC.restype = _HDC
g32.CreateCompatibleBitmap.argtypes = [_HDC, ctypes.c_int, ctypes.c_int]
g32.CreateCompatibleBitmap.restype = wt.HBITMAP
g32.SelectObject.argtypes = [_HDC, wt.HGDIOBJ]
g32.SelectObject.restype = wt.HGDIOBJ
g32.GetDIBits.argtypes = [_HDC, wt.HBITMAP, wt.UINT, wt.UINT, ctypes.c_void_p,
                          ctypes.c_void_p, wt.UINT]
g32.GetDIBits.restype = ctypes.c_int
g32.DeleteObject.argtypes = [wt.HGDIOBJ]
g32.DeleteDC.argtypes = [_HDC]


class _BMIH(ctypes.Structure):
    _fields_ = [("biSize", wt.DWORD), ("biWidth", ctypes.c_long), ("biHeight", ctypes.c_long),
                ("biPlanes", wt.WORD), ("biBitCount", wt.WORD), ("biCompression", wt.DWORD),
                ("biSizeImage", wt.DWORD), ("biXPelsPerMeter", ctypes.c_long),
                ("biYPelsPerMeter", ctypes.c_long), ("biClrUsed", wt.DWORD), ("biClrImportant", wt.DWORD)]


def _proc_name(pid):
    """不用 subprocess：无控制台程序里 spawn 子进程既慢又容易失败"""
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    k32 = ctypes.windll.kernel32
    h = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    if not h:
        return ""
    try:
        buf = ctypes.create_unicode_buffer(1024)
        size = wt.DWORD(1024)
        if k32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
            return os.path.basename(buf.value).lower()
    finally:
        k32.CloseHandle(h)
    return ""


def find_douyin_window():
    """返回 (hwnd, rect)，挑面积最大、可见的那个。"""
    hits = []
    EnumProc = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)

    def cb(hwnd, lp):
        if not u32.IsWindowVisible(hwnd):
            return True
        cls = ctypes.create_unicode_buffer(64)
        u32.GetClassNameW(hwnd, cls, 64)
        if cls.value != "Chrome_WidgetWin_1":
            return True
        pid = wt.DWORD()
        u32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if _proc_name(pid.value) != "douyin.exe":
            return True
        r = wt.RECT()
        u32.GetWindowRect(hwnd, ctypes.byref(r))
        w, h = r.right - r.left, r.bottom - r.top
        if w < 500 or h < 400:
            return True
        hits.append((w * h, hwnd, r))
        return True

    u32.EnumWindows(EnumProc(cb), 0)
    if not hits:
        return None, None
    hits.sort(reverse=True)
    return hits[0][1], hits[0][2]


def _pid_of(hwnd):
    pid = wt.DWORD()
    u32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return int(pid.value)


_LAST_WIN = {"hwnd": 0, "seen": False}   # 最近一次找到的抖音主窗口，给浮窗做廉价探活


def window_gone():
    """抖音窗口还在不在？给浮窗用，必须廉价（浮窗每 150ms 问一次）。

    不走 EnumWindows：采集器每次采样都把主窗口句柄记下来，这里只对那个句柄问三句
    —— IsWindow（关掉了吗）、IsIconic（最小化到任务栏了吗）、IsWindowVisible
    （被收进托盘了吗）。都是常数时间，不会因为开着一堆窗口而变慢。

    "none" 只用来区分「还没采过样、没有判断依据」，绝不能当成「不在」：
    否则启动那一瞬间会把浮窗误收掉。采过样但没找到窗口，就是真的没了。
    """
    if not _LAST_WIN["seen"]:
        return "none"
    h = _LAST_WIN["hwnd"]
    if not h:
        return "gone"           # 采过样了却没窗口：关掉了 / 收进托盘了
    try:
        if not u32.IsWindow(h):
            return "gone"       # 窗口已销毁
        if u32.IsIconic(h):
            return "minimized"  # 最小化：画面是空的，浮窗留着没意义
        if not u32.IsWindowVisible(h):
            return "gone"       # 收进托盘 = 隐藏
    except Exception:
        return "none"
    return ""


def same_app_window(fg, hwnd):
    """前台窗口算不算「抖音自己的窗口」。

    抖音的选集卡片、弹幕浮层都是**独立顶层窗口**，不属于主窗口：卡片弹出来那几秒
    GetAncestor(fg, 2) 找不到主窗口，以前就判成「不在前台」整段跳过采样。实测日志里
    是「pos=24 → 不在前台 → pos=27」，中间那 3 秒的进度直接断掉，而且卡片反复弹出时
    采样会被切成碎片。所以放宽：只要前台窗口和主窗口是同一个进程，就认为人还在抖音里。
    """
    try:
        if not fg or not hwnd:
            return False
        a, b = _pid_of(fg), _pid_of(hwnd)
        return bool(a) and a == b
    except Exception:
        return False


# ---------- 当前视频 id（读客户端自己的 Local Storage） ----------
# 抖音 PC 端是 Chromium 内核，把「当前播到哪」写在自己的 Local Storage（leveldb）里：
#   键 CurrentVideoProgress → {"awemeType":0,"itemId":"7715…","preItemDuration":764937,…}
# itemId 就是 aweme_id；preItemDuration 是**这条视频**的总时长（毫秒，名字起得有误导），
# 拿它跟采集器读到的时长对一下，就能确认这条 id 确实属于当前这条视频，不用猜。
LS_DIR = os.path.join(os.environ.get("APPDATA") or "", "douyin", "Local Storage", "leveldb")
_REF = {"sig": None, "ref": None}
_HIST = {}          # {时长毫秒: 链接}，跨采样累积；leveldb 压缩后仍能认领
_LINK_CACHE = os.path.join(os.environ.get("APPDATA") or "", "Glean", "link_cache.json")


def _load_link_cache():
    try:
        with open(_LINK_CACHE, encoding="utf-8") as f:
            d = json.load(f)
        for k, v in d.items():
            _HIST.setdefault(int(k), v)
    except Exception:
        pass


def _save_link_cache():
    try:
        os.makedirs(os.path.dirname(_LINK_CACHE), exist_ok=True)
        tmp = _LINK_CACHE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({str(k): v for k, v in list(_HIST.items())[-500:]}, f, ensure_ascii=False)
        os.replace(tmp, _LINK_CACHE)
    except Exception:
        pass


_load_link_cache()


def _ls_files():
    """按「先旧后新」排好，让后面的覆盖前面的。

    leveldb 里 *.ldb 是已经落盘的旧快照，*.log 是正在写的 memtable。
    只有 .log 里才是最新写入；按文件名数字混排会让旧快照压过它（实测当前在播 318s，
    却读出上一条 327s 的 id），所以固定成「.ldb 升序 → .log 升序」。
    """
    out = []
    try:
        for n in os.listdir(LS_DIR):
            if not n.endswith((".ldb", ".log")):
                continue
            p = os.path.join(LS_DIR, n)
            try:
                st = os.stat(p)
            except OSError:
                continue
            num = int(re.sub(r"\D", "", n) or 0)
            out.append((num, p, st.st_mtime, st.st_size))
    except OSError:
        return []
    out.sort(key=lambda x: (1 if x[1].endswith(".log") else 0, x[0]))
    return out


def recent_refs():
    """列出 leveldb 里出现过的所有 (item_id, aweme_type, duration_ms)。

    调用方按时长去认领当前这条 —— 抖音会在开播前把**下一条**的条目也写进来
    （preItemProgress=10000，几乎是 0 进度），按「最后一条」取会取错。
    返回顺序：旧的在前、新的在后，同一 id 只保留最后一次。
    """
    files = _ls_files()
    if not files:
        return []
    sig = tuple((os.path.basename(p), m, s) for _, p, m, s in files)
    if _REF["sig"] == sig and _REF["ref"]:
        return _REF["ref"]
    seen, out = {}, []
    for _, p, _m, _s in files:
        try:
            b = open(p, "rb").read()
        except OSError:
            continue
        for m in re.finditer(rb'awemeType"?\s*:\s*(\d{1,3})[^{}]{0,260}', b):
            chunk = m.group(0)
            iid_m = re.search(rb'itemId"?\s*:\s*"?(\d{8,25})', chunk)
            dur_m = re.search(rb'preItemDuration"?\s*:\s*(\d{1,9})', chunk)
            if not iid_m:
                continue
            iid = iid_m.group(1).decode()
            seen[iid] = (iid, int(m.group(1)), int(dur_m.group(1)) if dur_m else 0)
    out = list(seen.values())
    for iid, atype, d_ms in out:
        if d_ms:
            _HIST[int(d_ms)] = video_url((iid, atype, d_ms))
    if len(_HIST) > 400:
        for k in list(_HIST)[:150]:
            _HIST.pop(k, None)
    if out:
        _save_link_cache()
    _REF["sig"], _REF["ref"] = sig, out
    return out


def known_links():
    """时长 → 链接，含 leveldb 当前窗口 + 进程内历史（补链接接口用它）。"""
    recent_refs()
    return dict(_HIST)


def current_video_ref():
    """返回最后写入的那条 (item_id, aweme_type, duration_ms)；读不到返回 None。"""
    refs = recent_refs()
    return refs[-1] if refs else None
def video_url(ref):
    """拼成浏览器能打开的链接。图文（awemeType 不为 0）走 /note/，其余走 /video/。"""
    if not ref or not ref[0]:
        return ""
    return "https://www.douyin.com/%s/%s" % ("note" if ref[1] else "video", ref[0])


def clipboard_link():
    """读剪贴板里的抖音链接（用户自己点「分享 → 复制链接」时会有）。

    只认 douyin.com 的三种形态：v.douyin.com 短链、/video/、/note/。
    不做任何自动化点击，纯被动 —— 用户分享过就白捡一条确切链接。
    """
    try:
        u32.GetClipboardData.restype = ctypes.c_void_p
        u32.GetClipboardData.argtypes = [ctypes.c_uint]
        if not u32.OpenClipboard(None):
            return ""
        try:
            h = u32.GetClipboardData(13)                 # CF_UNICODETEXT
            if not h:
                return ""
            k32 = ctypes.windll.kernel32
            k32.GlobalLock.restype = ctypes.c_void_p
            k32.GlobalLock.argtypes = [ctypes.c_void_p]
            k32.GlobalUnlock.argtypes = [ctypes.c_void_p]
            h = ctypes.c_void_p(h)
            ptr = k32.GlobalLock(h)
            if not ptr:
                return ""
            try:
                txt = ctypes.wstring_at(ptr)
            finally:
                k32.GlobalUnlock(h)
        finally:
            u32.CloseClipboard()
    except Exception:
        return ""
    m = re.search(r"https?://(?:v\.douyin\.com/[\w-]+|(?:www\.)?douyin\.com/(?:video|note)/\d+)", txt or "")
    return m.group(0) if m else ""


def grab(hwnd, rect):
    """返回 (bgra_bytes, w, h)"""
    w, h = rect.right - rect.left, rect.bottom - rect.top
    hdc = u32.GetWindowDC(hwnd)
    mdc = g32.CreateCompatibleDC(hdc)
    bmp = g32.CreateCompatibleBitmap(hdc, w, h)
    g32.SelectObject(mdc, bmp)
    u32.PrintWindow(hwnd, mdc, 2)  # PW_RENDERFULLCONTENT
    bi = _BMIH()
    bi.biSize = ctypes.sizeof(_BMIH)
    bi.biWidth = w
    bi.biHeight = -h
    bi.biPlanes = 1
    bi.biBitCount = 32
    bi.biCompression = 0
    buf = ctypes.create_string_buffer(w * h * 4)
    g32.GetDIBits(mdc, bmp, 0, h, buf, ctypes.byref(bi), 0)
    g32.DeleteObject(bmp)
    g32.DeleteDC(mdc)
    u32.ReleaseDC(hwnd, hdc)
    return buf.raw, w, h


# ---------- OCR ----------
class Ocr:
    def __init__(self):
        import asyncio
        from winrt.windows.media.ocr import OcrEngine
        from winrt.windows.globalization import Language
        self.engine = (OcrEngine.try_create_from_language(Language("zh-Hans"))
                       or OcrEngine.try_create_from_user_profile_languages())
        if not self.engine:
            raise RuntimeError("系统没有可用的中文 OCR 引擎")
        self.loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self.loop.run_forever, daemon=True)
        self._thread.start()

    def recognize(self, bgra, w, h):
        """在独立事件循环线程里跑，返回 [(text, x, y, w2, h2), ...]"""
        import asyncio
        from winrt.windows.graphics.imaging import SoftwareBitmap, BitmapPixelFormat, BitmapAlphaMode
        from winrt.windows.storage.streams import DataWriter

        async def _go():
            dw = DataWriter()
            dw.write_bytes(bgra)
            sb = SoftwareBitmap.create_copy_from_buffer(
                dw.detach_buffer(), BitmapPixelFormat.BGRA8, w, h, BitmapAlphaMode.PREMULTIPLIED)
            res = await self.engine.recognize_async(sb)
            out = []
            for line in res.lines:
                r = line.words[0].bounding_rect
                out.append((line.text, r.x, r.y, r.width, r.height))
            return out

        fut = asyncio.run_coroutine_threadsafe(_go(), self.loop)
        return fut.result(timeout=10)


def crop_bgra(bgra, w, h, x0, y0, x1, y1):
    """从整幅 BGRA 里裁一块，返回 (bytes, cw, ch)"""
    x0 = max(0, int(x0)); y0 = max(0, int(y0))
    x1 = min(w, int(x1)); y1 = min(h, int(y1))
    cw, ch = x1 - x0, y1 - y0
    rows = []
    for y in range(y0, y1):
        off = (y * w + x0) * 4
        rows.append(bgra[off: off + cw * 4])
    return b"".join(rows), cw, ch


# ---------- 解析 ----------
TIME_RE = re.compile(r"(\d{1,2})\s*[:：]\s*(\d{2})(?:\s*[:：]\s*(\d{2}))?")


def squeeze(s):
    """Windows OCR 会在汉字之间插空格，先压掉"""
    return re.sub(r"\s+", "", s or "")


def norm(s):
    """OCR 常见误读纠正：全角标点、空格、易混字符"""
    s = s.replace("：", ":").replace("／", "/").replace("，", ",")
    s = re.sub(r"\s+", "", s)
    return s


def parse_progress(lines):
    """从若干文本行里找 'mm:ss / mm:ss'，返回 (pos, dur) 或 None"""
    for text, *_ in lines:
        t = norm(text)
        t = t.replace("《", "").replace("〈", "").replace("(", "").replace(")", "")
        # 位置 / 总长
        m = re.search(r"(\d{1,2}[:：]\d{2}(?:[:：]\d{2})?)\s*/\s*(\d{1,2}[:：]\d{2}(?:[:：]\d{2})?)", t)
        if not m:
            # OCR 把 / 丢了的情况：两个时间连着出现
            parts = TIME_RE.findall(t)
            if len(parts) >= 2 and "/" in t:
                m = None
            else:
                continue
        def to_sec(x):
            p = [int(v) for v in re.split(r"[:：]", x) if v.isdigit()]
            return p[0] * 3600 + p[1] * 60 + p[2] if len(p) == 3 else p[0] * 60 + p[1]
        try:
            pos, dur = to_sec(m.group(1)), to_sec(m.group(2))
        except Exception:
            continue
        if dur <= 0 or pos < 0 or pos > dur + 5:
            continue
        return pos, dur
    return None


LEAD_PUNCT = re.compile(r"^[，、。·．：；（）【\[]")
TAIL_DATE = re.compile(r"([·•．.]?\s*\d{1,2}\s*月\s*\d{1,2}\s*[日号]?"
                       r"|\d+\s*(小时|分钟|天)前)\s*[)）”’\"]?$")
UI_CHROME = re.compile(r"(关注支持|已关注|粉丝|点赞|评论|收藏|分享|私信|作者声明|下载抖音|打开抖音|"
                       r"音乐|汽水|人在玩|弹幕|清屏|连播|倍速|识别画面|评分高达|万人在玩|"
                       r"内容由\s*AI\s*生成|发一条友好的|免下载|立即玩|再抽一次|抽一次|加倍|"
                       r"购物|商品|橱窗|小黄车|优惠|包邮|下单|券后|"
                       r"仅供参考|个人在观|人观看|个人观看|全屏观看|头条新闻|热点)")

# ---- 多人共创（左下角多一排头像 + 名字条）----
# 这种视频的作者行后面会多一个「N 人共创」徽标，再下面一排圆头像，头像下面各自一个名字。
# OCR 会把头像之间的空隙读成「，，，」，于是「林树，，，天霸，，，Z9M」这种名字条
# 看起来比真标题更靠上、更像标题，直接把真标题顶掉 —— 必须单独认出来。
COLLAB_RE = re.compile(r"[（(〔\[]?\s*(\d{1,2})\s*人\s*(?:共创|合作|共创者|联合创作)\s*[）)〕\]]?")
# 徽标被 OCR 读花的样子：03人共创 / 3人共剏 / 3人共 创
COLLAB_LOOSE = re.compile(r"(\d{1,2})\s*人\s*共\s*(?:创|剏|剑)")
_SEP = r"[，,、·•．.|丨“”‘’\"'「」『』…—~]"
_DUP_EDGE = re.compile(_SEP + "{2,}")
_DUP_EDGE3 = re.compile(_SEP + "{3,}")


def take_collab(t):
    """从一行里摘掉「N 人共创」徽标，返回 (剩余文本, 人数|None)。"""
    m = COLLAB_RE.search(t) or COLLAB_LOOSE.search(t)
    if not m:
        return t, None
    rest = (t[:m.start()] + "  " + t[m.end():]).strip(" 　·•，,、()（）〔〕[]|丨")
    return rest, int(m.group(1))


def name_strip(t):
    """认出「共创名字条」并返回其中的名字，否则 None。

    判据：2~4 个短词，中间被一串顿号/逗号/点隔开（OCR 把头像之间的空隙读成了符号）。
    真实标题几乎不会长这样，但「林树，，，天霸，，，Z9M」这种头像下的名字行一定长这样。
    单分隔符 + 两个短词的普通句子（「泰裤辣，兄弟」）不算，避免误伤。
    """
    if re.search(r"[#＃]", t or ""):
        return None
    trim = " 　“”‘’\"'「」『』…—~.,，、·•|丨"
    seg = [p.strip(trim) for p in _DUP_EDGE3.split(t) if p.strip(trim)]
    if len(seg) == 2 and max(len(p) for p in seg) <= 8 and sum(map(len, seg)) <= 20:
        return seg
    seg = [p.strip(trim) for p in _DUP_EDGE.split(t) if p.strip(trim)]
    if 3 <= len(seg) <= 4 and max(len(p) for p in seg) <= 8 and sum(map(len, seg)) <= 28:
        return seg
    seg = [p.strip(trim) for p in re.split(r"[，,、·•|丨]", t) if p.strip(trim)]
    if len(seg) >= 3 and max(len(p) for p in seg) <= 6 and sum(map(len, seg)) <= 24:
        return seg
    return None


def title_quality(t):
    """同一位置出现好几条候选时，用它判谁更像标题：实字多、符号少、没有重复片段。

    原来同票时按长度取胜，结果「河购物|脆升升…脆升升…」这种重复两遍的噪声总是赢，
    越长越像标题是反的。
    """
    t = t or ""
    n = max(1, len(t))
    han = sum(1 for c in t if "\u4e00" <= c <= "\u9fff")
    alpha = sum(1 for c in t if c.isascii() and c.isalpha())
    junk = sum(1 for c in t if c in "，,、．.。;；:：·|丨/\\_~`^\"'“”‘’()（）[]【】<>《》")
    rep = 0.0
    s = re.sub(r"[\s·•，,、|丨/\\]+", "", t)
    if len(s) >= 6:
        for k in range(len(s) // 2, max(3, len(s) // 2 - 5) - 1, -1):
            if s[:k] == s[k:2 * k]:
                rep = 0.35
                break
    q = (han + alpha) / n - 0.10 * (junk / n) - rep + 0.004 * min(n, 40)
    # 抖音左上角那个「某某 推荐」浮层徽章：字少、总以「推荐」结尾、常驻不动，
    # 位置稳定所以票数最高，以前会一路赢成标题（截图里的「尽恣翩推荐」）
    if t.endswith("推荐") and n <= 14:
        q -= 1.2
    if re.match(r"^第\s*\d+\s*集", t) or t.startswith(("【", "《")):
        q += 0.6
    return q



AUTHOR_JUNK = re.compile(r"(人在玩|评分|游戏|免下载|立即玩|汽水|音乐|识别画面|粉丝团|关注|"
                         r"点赞|评论|收藏|分享|[)）]|\d)")


def author_ok(a):
    a = (a or "").strip()
    if not (2 <= len(a) <= 24):
        return False
    return not AUTHOR_JUNK.search(a)


def _tag_key(s):
    """只留汉字/字母/数字，用来判断两个 tag 是不是同一个东西。"""
    s = (s or "").lstrip("#＃")
    return re.sub(r"[^\u4e00-\u9fffA-Za-z0-9]", "", s)


def _tag_sane(s):
    """短乱码 tag 挡掉：#/的、#/0、#up1 这种。"""
    k = _tag_key(s)
    han = sum(1 for c in k if "\u4e00" <= c <= "\u9fff")
    if han >= 2:
        return True
    return sum(1 for c in k if c.isalpha()) >= 4


_LATIN_RUN = re.compile(r"[A-Za-z]{3,}")
_BAD_CLUSTER = re.compile(r"[BCDFGHJKLMNPQRSTVWXZbcdfghjklmnpqrstvwxz]{4,}")


def latin_ok(t):
    """英文字母段像不像真词。

    Microsoft OCR 在小字号英文上会吐出 PFhNFn / FhNFn 这类东西：
    大小写乱跳、连续辅音堆成串。真词很少这样，用两条经验规则挡掉。
    """
    for run in _LATIN_RUN.findall(t or ""):
        upper = sum(1 for c in run if c.isupper())
        if upper >= 3 and not run.isupper():          # PFhNFn 那种乱跳的大小写
            return False
        if _BAD_CLUSTER.search(run):                  # 四个以上连续辅音
            return False
    return True


def text_ok(t):
    """这条像不像人写的文字：汉字占比够高，或者是足够长的纯英文。

    每秒采一次之后，过渡帧/浮层会灌进来大量乱码（"1〈0omon'-'emo在岖一名敝^"），
    光靠 junk 词表挡不住，得看字符构成。
    """
    t = (t or "").strip()
    if len(t) < 2:
        return False
    if not latin_ok(t):
        return False
    punct = sum(1 for c in t if c in "〈〉<>{}\\/|^~`'\"_-=+*&%$#@")
    if punct >= 3:
        return False                                  # 标点堆成串 = 乱码
    han = sum(1 for c in t if "\u4e00" <= c <= "\u9fff")
    alpha = sum(1 for c in t if c.isascii() and c.isalpha())
    if han >= 2:                                      # 中英混排：「第3集：Python」也要算合格
        return han / max(1, len(t)) >= 0.25 or alpha >= 4
    return alpha >= 3


def caption_rows(lines, x0=0, y0=0):
    """把 OCR 行整理成 [(text, x, y, w, h)]：坐标加回裁剪偏移，同一行的碎片合并。
    说明文字常被切成几段，且右侧浮层会混进来，这层是后面所有解析的共同基础。"""
    S = squeeze
    rows = []
    for text, x, y, w2, h2 in lines:
        t = S(text)
        if not t:
            continue
        rows.append([t, x + x0, y + y0, w2 or 0, h2 or 0])
    rows.sort(key=lambda r: (r[2], r[1]))
    merged = []
    for t, x, y, w2, h2 in rows:
        if merged:
            py, px_end, ph = merged[-1][2], merged[-1][1] + merged[-1][3], merged[-1][4]
            if (abs(y - py) <= 8 and -6 <= (x - px_end) <= 46
                    and abs(h2 - ph) <= max(6, ph * 0.5)):
                merged[-1][0] += t
                merged[-1][3] = (x + w2) - merged[-1][1]
                continue
        merged.append([t, x, y, w2, h2])
    return [(t, x, y, w2, h2) for t, x, y, w2, h2 in merged]


LABEL_KEYS = ("游戏", "评分高达", "人在玩", "作者声明", "内容由", "免下载", "立即玩", "合集", "更新至")


def merge_caption(c, cap):
    """把一次解析结果并进 c：作者/共创人数、标签并集、简介取更完整的那次。

    同一份画面用不同预处理读出来的结果，也用这个合并 —— 单路必然丢字，
    每一路丢的地方不一样（灰度的标签准、顶帽的标题准），合起来才全。
    """
    if not cap:
        return c
    if not c.get("author") and cap.get("author"):
        c["author"] = cap["author"]
    if not c.get("posted") and cap.get("posted"):
        c["posted"] = cap["posted"]
    cc = cap.get("collection") or {}
    if cc.get("name") or cc.get("count"):
        cur = c.setdefault("collection", {"name": "", "count": 0})
        if cc.get("name") and len(cc["name"]) > len(cur.get("name") or ""):
            cur["name"] = cc["name"]
        cur["count"] = max(int(cur.get("count") or 0), int(cc.get("count") or 0))
    if cap.get("collab"):
        c["collab"] = max(int(c.get("collab") or 0), int(cap["collab"]))
    for n in cap.get("collab_names") or []:
        if n and n not in c.setdefault("collab_names", []):
            c["collab_names"].append(n)
    if len(c.get("collab_names") or []) > 6:
        c["collab_names"] = c["collab_names"][:6]
    t = (cap.get("text") or "").strip()
    if t and (len(t) > len(c.get("text") or "") or
              (len(t) == len(c.get("text") or "") and not c.get("text"))):
        c["text"] = t
    for k, limit in (("tags", 16), ("labels", 10), ("lines", 60),
                     ("raw_lines", 24), ("desc", 3)):
        pool = c.setdefault(k, [])
        for v in cap.get(k) or []:
            v = (v or "").strip()
            if not v or v in pool:
                continue
            if k in ("tags", "labels") and not _tag_sane(v):
                continue                       # #/的、#/0 这种短乱码
            # 多帧并集会把同一个 tag 的几种 OCR 变体都收进来（#校园生活 / #校园生：/#校园生）
            # 前缀相同或相似度高的视为同一条，留更完整的那次
            merged = False
            for i, old_v in enumerate(pool):
                a, b = _tag_key(old_v), _tag_key(v)
                if not b:
                    continue
                # 只合并「同一个 tag 的 OCR 变体」：长度接近、前缀一致或整体相似。
                # 不能因为 a 被 b 包含就合并（#第五人格 是独立标签，不该被 #就这个第五人格爽 吃掉）
                same = (a == b
                        or (abs(len(a) - len(b)) <= 2 and (a.startswith(b) or b.startswith(a)))
                        or (abs(len(a) - len(b)) <= 3
                            and difflib.SequenceMatcher(None, a, b).ratio()
                                > (0.7 if min(len(a), len(b)) <= 6 else 0.82)))
                if same:
                    if len(b) > len(a):
                        pool[i] = v
                    merged = True
                    break
            if not merged and len(pool) < limit:
                pool.append(v)
    return c


def title_same(a, b):
    """投票用的严格「同一句」判定。

    similar() 是按字符集合算的包含度，宽 —— 给镜头切换判定用正好（宁可认为没换条），
    拿来投票就出事了：三路读出来的三段完全不同的乱码，字符集重合度也能过 0.6，
    于是互相「印证」成 2 票，真读数反而输。这里改成按序列相似度。
    """
    a, b = squeeze(a or ""), squeeze(b or "")
    if not a or not b:
        return False
    if a == b:
        return True
    if len(a) < 6 or len(b) < 6:
        return a in b or b in a
    if (a in b or b in a) and min(len(a), len(b)) / max(len(a), len(b)) >= 0.7:
        return True
    return difflib.SequenceMatcher(None, a, b).ratio() >= 0.72


def clean_tags(c):
    """这一路读出来的标签里，有几条是“像样的” —— 低对比时标签最先变成乱码。"""
    out = []
    for x in (c or {}).get("tags") or []:
        if len(_tag_key(x)) >= 2 and text_ok(x):
            out.append(x)
    return out


def pick_by_vote(items, key=lambda p: p[1]):
    """多路预处理各自的解析结果里挑一份用。

    两路以上读到**同一句**标题 → 直接采信：这是最硬的证据。低对比画面经常只有一两路
    读得出，但只要有两路对得上，基本就不会错。
    读不到两路一致时，看「这一路的结构完整度」：认出作者、标签干净、标题像话。
    读残的那一路通常是「有标题没作者」，或者标签全是乱码 —— 光比标题长度是分不出来的
    （乱码往往更长，这正是以前「越长越像标题」的老毛病）。
    """
    best, best_key = None, None
    for item in items:
        c, t, a = item[0], item[1], item[2]
        n = sum(1 for o in items if t and title_same(t, o[1]))
        tags = clean_tags(c)
        st = ((8 if a else 0) + 3 * min(len(tags), 5) + (2 if t else 0)
              + title_quality(t) + min(len(t or ""), 30) / 60.0)
        k = (1 if n >= 2 else 0, round(st, 4), title_quality(t), len(t or ""))
        if best_key is None or k > best_key:
            best, best_key = item, k
    return best


def _badge_like(t):
    """像不像抖音的浮层徽章：「尽恣翩 推荐」「XX 的推荐」这类短句。"""
    t = (t or "").strip()
    if len(t) <= 14 and re.search(r"推荐$", t):
        return True
    return False


def parse_caption(lines, h_img, w_img, x0=0, y0=0):
    """把左下角那一块的**所有**文字结构化下来。

    用户要的是「原始信息别丢」：作者、简介、#tag、平台标签（游戏/连载/声明）全部留档，
    标题只是其中一条。识别不稳的帧也照样存，多帧合并后信息只会越来越全。
    返回 dict: {author, text, tags, labels, lines}
    """
    rows = caption_rows(lines, x0, y0)
    left_max = (w_img or 0) * 0.62 if w_img else 1e9
    left_min = (w_img or 0) * 0.22 if w_img else 0
    bottom_max = (h_img or 0) * 0.97 if h_img else 1e9
    big_h = (h_img or 0) * 0.042

    author, tags, labels, texts, raw = "", [], [], [], []
    collab, collab_names = 0, []
    y_author = None
    for t, x, y, w2, h2 in rows:
        if x > left_max:
            continue                                   # 右侧栏：点赞、音乐组件、弹幕
        if left_min and x > left_min:
            continue                                   # 居中的字幕不是说明文字
        if bottom_max and y > bottom_max:
            continue                                   # 弹幕输入框 / 进度条
        if h2 > big_h > 0:
            continue                                   # 大字：视频字幕
        if TIME_RE.search(t) or t.startswith("发一条"):
            continue                                   # 进度条 / 弹幕输入框

        clean, cn = take_collab(t.strip(" 　"))
        if cn:
            collab = max(collab, cn)
        clean = clean.strip(" 　")
        if not clean:
            raw.append(t.strip(" 　"))
            continue

        # 共创名字条：「林树，，，天霸，，，Z9M」——它不是标题，是头像下面的人名
        strip = name_strip(clean)
        if strip:
            for n in strip:
                if n not in collab_names:
                    collab_names.append(n)
            raw.append(clean)
            continue

        # 作者行：@ 可能不在行首，前面常粘着 OCR 杂字；
        # 但「游戏|第五人格@898万人在玩」这种行里的 @ 是 OCR 把 · 认错了，不能当作者
        if ("@" in clean and (y > (h_img or 0) * 0.02)
                and not any(k in clean for k in ("人在玩", "评分", "游戏", "免下载"))):
            cand = re.sub(r"^[^@]*", "", clean)
            cand = re.sub(r"[·•，,、.]?\s*\d+\s*(小时|分钟|天|周|月|年)前?.*$", "", cand)
            cand = re.sub(r"[（(].*?[)）]", "", cand)
            cand = re.sub(r"[·•．.]?\s*\d+\s*前\s*$", "", cand)
            cand = re.sub(r"[·•．.，,、．《》〈〉“”\"'「」【】（）()]{1,}$", "", cand).strip()
            cand = re.split(r"[#＃]", cand)[0]
            cand = cand.strip("·•．.，,、：:；;")
            if author_ok(cand) and not author:
                author = cand
                y_author = y
            raw.append(clean)
            continue

        # #tag
        found = re.findall(r"[#＃]([^#＃\s]{1,24})", clean)
        if found:
            for f in found:
                f = f.strip("·，,、。：:；;-—_ ")[:24]
                if f and _tag_sane(f) and ("#" + f) not in tags:
                    tags.append("#" + f)
            rest = re.sub(r"[#＃][^#＃\s]*", "", clean).strip(" 　·•，,、：:")
            if len(rest) >= 2:
                texts.append((y, x, rest))
            raw.append(clean)
            continue

        # 平台标签：游戏、连载、AI 声明…（音乐/弹幕/按钮只进 lines，不算标签）
        if any(k in clean for k in LABEL_KEYS):
            labels.append(clean)
            raw.append(clean)
            continue
        if UI_CHROME.search(clean) and len(clean) <= 14:
            raw.append(clean)
            continue

        # 剩下的是简介正文
        if 2 <= len(clean) <= 120 and not LEAD_PUNCT.match(clean):
            # 作者行以上的东西不是说明文字：那里是「某某 推荐」之类的浮层徽章
            if y_author is not None and y < y_author - 4:
                raw.append(clean)
                continue
            if _badge_like(clean):
                raw.append(clean)
                continue
            texts.append((y, x, clean))
        raw.append(clean)

    # 简介：抖音版式里「标题」是紧贴作者行下面的那一条，但它会和标签混在一行。
    # 以前取「最靠上、最靠左」，结果一行标签被 OCR 切成两段时，后半段（比如
    # 「从我开始用豆包工作」）会顶掉真正的标题 —— 现在多给两条判据：
    #   ① 以「第N集 / 【…】/ 《…》」开头的优先
    #   ② 其次取非标签文字里最长的（标题通常比碎片长）
    texts.sort(key=lambda p: (int(p[0]) // 14, p[1]))
    cleaned = []
    for _, _, t in texts:
        t2 = t.strip("·•．.，,、。;；:： ")
        if len(t2) >= 2:
            cleaned.append(t2)

    def _title_score(t):
        sc = len(t)
        if re.match(r"^第\s*\d+\s*集", t):
            sc += 60
        if t.startswith(("【", "《", "「")):
            sc += 30
        if re.search(r"[。！？!?]$", t):        # 像一句话结尾的多半是简介
            sc -= 10
        return sc

    text = max(cleaned, key=_title_score) if cleaned else ""

    # 整块原始文字：按从上到下、从左到右的顺序全留着（作者、简介、标签、合集说明都在）
    raw_lines, seen_line = [], set()
    bottom_raw = (h_img or 0) * 0.985 if h_img else 1e9
    for row in rows:
        t = (row[0] or "").strip(" 　")
        if not t or t in seen_line:
            continue
        if row[1] > left_max or (left_min and row[1] > left_min):
            continue                                # 右侧栏 / 居中字幕不算左下角文字
        if bottom_raw and row[2] > bottom_raw:
            continue
        if t.startswith(("发一条", "发弹幕", "善语结善缘")):
            continue                                # 弹幕输入框的占位提示
        if big_h and row[4] > big_h:
            continue                                # 视频大字幕
        if TIME_RE.search(t) or t.startswith("发一条"):
            continue
        seen_line.add(t)
        raw_lines.append(t)

    # 合集：「合集 · 开源项目 | 更新至第 312 集」——名字和集数分开存，
    # 报告里就能看出「这个系列你追到第几集」
    coll_name, coll_count = "", 0
    for t in raw_lines:
        if "合集" in t or "更新至" in t:
            m2 = re.search(r"合集\s*[·•:：|｜]?\s*([^|｜]{1,20}?)\s*(?:[|｜]|$)", t)
            if m2:
                cand2 = m2.group(1).strip(" ·•:：|｜")
                if cand2 and len(cand2) >= 2:
                    coll_name = cand2
            m3 = re.search(r"更新至第?\s*(\d+)\s*集", t)
            if m3:
                coll_count = int(m3.group(1))
            break

    # 发布时间藏在作者行里（「@某某 · 3天前」「@某某 · 11月23日」），原样留一份
    posted = ""
    for row in rows:
        if "@" in row[0]:
            m2 = re.search(r"[·•．.]\s*(\d+\s*(?:秒|分钟|小时|天|周|月|年)前|\d{1,2}月\d{1,2}日)", row[0])
            if m2:
                posted = m2.group(1).replace(" ", "")
                break

    return {"author": author, "text": text, "tags": tags[:12], "labels": labels[:8],
            "collab": collab, "collab_names": collab_names[:6], "lines": raw[:40],
            "raw_lines": raw_lines[:24],
            "desc": [t for t in cleaned if t != text][:3],
            "posted": posted,
            "collection": {"name": coll_name, "count": coll_count}}


def parse_meta(lines, h_img, w_img, x0=0, y0=0):
    """标题/作者。全屏和窗口模式的排版不同，但规律一致：
    「作者行」在上面、「标签行」在下面，标题夹在中间的那一两行里。

    关键约束（之前踩过的坑）：
      * 坐标是裁剪图的，必须加回 x0 换算成窗口坐标，否则右边栏、居中字幕都会被当成标题；
      * 大字号的行是视频字幕/大字标题，不是说明文字，按行高剔掉；
      * 没有 @ 时用「N 万人在玩」或日期行当锚点，别让整块区域裸奔。
    """
    ww = w_img or 0
    hh = h_img or 0
    left_max = ww * 0.62 if ww else 1e9          # 右侧栏（点赞/音乐组件/弹幕）在这一列之外
    left_min = ww * 0.22 if ww else 0            # 说明文字贴左；居中字幕从更右边起头
    bottom_max = hh * 0.94 if hh else 1e9        # 弹幕输入框 / 进度条在更下面
    big_h = (h_img * 0.042) if h_img else 1e9    # 大字幕；OCR 行高不可靠时靠左边界兜

    bad_prefix = ("#", "合集", "更新至", "下一集", "下载抖音", "选集", "共", "展开")
    junk = ("相关搜索", "搜索", "展开", "收起", "人推荐", "全屏", "倍速", "弹幕", "清屏", "连播",
            "音乐", "汽水", "识别画面", "再抽一次", "加倍", "万人在玩", "人在玩", "粉丝团",
            "购物", "商品", "发送", "分享", "收藏", "评论", "点赞", "听抖音", "搜索你感兴趣")

    rows = caption_rows(lines, x0, y0)

    # ---- 作者：优先 @ 开头的行 ----
    author, y_author = "", None
    for t, x, y, w2, h2 in rows:
        if "@" not in t:
            continue
        if (left_min and x > left_min) or (bottom_max and y > bottom_max):
            continue                                   # 居中的字幕、弹幕输入框
        if any(k in t for k in ("人在玩", "评分", "游戏", "免下载", "汽水", "音乐",
                                "弹幕", "发一条")):
            continue
        a = re.sub(r"[·•，,、.]?\s*\d+\s*(小时|分钟|天|周|月|年)前?.*$", "", t)
        a = re.sub(r"^[^@]*", "", a)                 # 丢掉 @ 之前的杂字
        a = re.sub(r"[（(].*?[)）]", "", a)
        a = re.sub(r"[·•．.]?\s*\d+\s*前\s*$", "", a)          # 「·1前」（小时被 OCR 吃掉）
        a = re.sub(r"[·•．.，,、．《》〈〉“”\"'「」【】（）()]{1,}$", "", a).strip()
        a = re.split(r"[#＃]", a)[0]                 # 行合并时标签会粘在作者后面
        a = a.replace("）", "").replace(")", "").strip()
        if 2 <= len(a) <= 24 and author_ok(a) and (y_author is None or len(a) > len(author)):
            author, y_author = a, y

    # ---- 锚点：没有 @ 就用「N 万人在玩 / 日期」那一行 ----
    anchor = y_author
    if anchor is None:
        for t, x, y, w2, h2 in rows:
            if "人在玩" in t or re.match(r"^游戏\s*[|·丨丨]", t) or "免下载" in t:
                anchor = y
                break
    if anchor is None:
        for t, x, y, w2, h2 in rows:
            if re.search(r"\d{1,2}\s*月\s*\d{1,2}\s*日", t) and y > (h_img or 0) * 0.55:
                anchor = y - (h2 or 0)
                break

    cands = []
    for t, x, y, w2, h2 in rows:
        if x > left_max:
            continue                                   # 右侧栏
        if left_min and x > left_min:
            continue                                   # 居中的字幕：说明文字永远贴左
        if bottom_max and y > bottom_max:
            continue                                   # 弹幕输入框 / 进度条
        if h2 and h2 > big_h:
            continue                                   # 字幕/大字
        t, _cn = take_collab(t)
        if name_strip(t):
            continue                                   # 共创头像下的名字条，不是标题
        if len(t) < 2 or len(t) > 80:
            continue
        if LEAD_PUNCT.match(t) or TAIL_DATE.search(t):
            continue                                   # 日期碎片、标点开头的残句
        if UI_CHROME.search(t) and len(t) <= 14:
            continue                                   # 界面浮层只认短行；长行里的「评论/音乐」是正文
        if _badge_like(t):
            continue                                   # 「某某 推荐」浮层徽章
        if TIME_RE.search(t):
            continue                                   # 进度条 / 时间轴文字，不是标题
        if t.startswith(bad_prefix):
            continue
        # 抖音常把「标题 + 标签」压在同一行：把标签拆掉，剩下的才是标题
        t = re.sub(r"[#＃][^#＃\s]*", "", t).strip(" 　·•，,、")
        if len(t) < 2:
            continue
        if any(k in t for k in junk) and len(t) <= 14:
            continue                                   # 界面词只挡短行（长标题里出现「评论」是正文）
        if "〉" in t or "›" in t:
            continue
        if re.match(r"^[\d\s:/.．·]+$", t):
            continue
        if not text_ok(t):
            continue                                   # 符号/乱码串，不是标题
        if anchor is not None and y <= anchor + 4:
            continue                                   # 必须落在作者行下方
        cands.append((y, x, t))


    off = anchor if anchor is not None else 0
    cand_list = [(int(y - off), t) for y, x, t in cands]
    title = ""
    if cands:
        pool = [(y - off, x, t) for y, x, t in cands]
        near = [c for c in pool if 0 <= c[0] <= 140]
        pool = near or pool
        # 取「作者行下方最近的一行」；同一高度上取最左边那一列
        #（抖音版式：作者 → 标题 → 标签，说明文字贴左，浮层在右）
        title = sorted(pool, key=lambda p: (int(p[0]) // 14, p[1]))[0][2]
    title = title.strip("·•．.，,、。;；:： ")
    return title, author, cand_list


# ---------- 会话状态机（与浏览器版同构） ----------
POL = dict(skip=3, minMedia=6, minCompletion=0.2, short=20, high=0.68, mid=0.42)


def verdict_of(media_played, completion, visible_ratio, attention, dur):
    need = POL["minMedia"] if not dur else min(POL["minMedia"], max(1.5, dur * 0.5))
    if media_played < POL["skip"] and media_played < need:
        v = "skipped"
    elif media_played < need or (dur and completion < POL["minCompletion"]) or visible_ratio < 0.8:
        v = "weak"
    elif attention >= POL["high"]:
        v = "high"
    elif attention >= POL["mid"]:
        v = "mid"
    else:
        v = "weak"
    if v == "weak" and dur and completion >= 0.92 and media_played >= 8:
        v = "mid"
    return v


def consensus(samples):
    """同一行采样多次，OCR 每次丢的字不一样。

    不按位拼（不同长度会错位、拼出缝合怪），而是取「最长的那次读数」：
    背景逐帧变化，总有几帧 OCR 能读全；读全的那次信息量最大。
    """
    from collections import Counter
    samples = [x for x in samples if x]
    if not samples:
        return ""
    L = max(len(x) for x in samples)
    longest = [x for x in samples if len(x) == L]
    if len(longest) == 1:
        return longest[0]
    return Counter(longest).most_common(1)[0][0]


def similar(a, b):
    """OCR 每次都会错几个字，用字符集合重合度容忍抖动"""
    if not a or not b:
        return True
    a, b = squeeze(a), squeeze(b)
    if a == b:
        return True
    if a in b or b in a:
        return True
    inter = len(set(a) & set(b))
    # 用包含度而不是 Jaccard：OCR 常只读到半行，截断版应视为同一标题
    return inter / max(min(len(set(a)), len(set(b))), 1) >= 0.6


class Session:
    def __init__(self, title, author, dur):
        self.title = title
        self.author = author
        self.duration = dur
        self.item_id = "pc:" + hashlib.md5((title + "|" + author).encode("utf-8")).hexdigest()[:12]
        self.url = ""             # 客户端 Local Storage 里读到的真实视频链接（读不到就空）
        self.media = 0.0
        self.wall = 0.0
        self.visible = 0.0
        self.max_pos = 0.0
        self.loops = 0
        self.rewinds = 0
        self.segments = []
        self.last_pos = None
        self.last_t = time.time()
        self.started = time.time()
        self.caption = {"author": "", "text": "", "tags": [], "labels": [], "lines": [],
                        "raw_lines": [], "desc": [], "posted": "",
                        "collection": {"name": "", "count": 0},
                        "collab": 0, "collab_names": []}
        self._title_samples = []
        self._author_samples = []
        self._cands = []          # [(offset, text), ...] 跨帧累积
        self.bridged = 0.0        # 控件不可见时按壁钟补的秒数（标注为估算）
        self.liked = 0            # 这条视频用户点了赞（检测到心跳红）
        self.liked_at = None      # 点赞发生在播到第几秒
        self._like_hits = 0       # 连续命中次数：抖一帧不算，连续两帧才算
        self._observe(title, author)

    def _seg(self, p):
        if not self.segments or p > self.segments[-1][1] + 3.0 or p < self.segments[-1][0] - 1.0:
            self.segments.append([p, p])
        elif p > self.segments[-1][1]:
            self.segments[-1][1] = p

    def observe_caption(self, cap):
        """整块文字的多帧合并：标签取并集、简介取更完整的那次。

        单帧 OCR 必然丢字，但每一帧丢的地方不一样，合并几次之后就相当完整。
        """
        merge_caption(self.caption, cap)

    def _observe(self, t, a=""):
        t = squeeze(t)
        if t and len(t) >= 4:
            self._title_samples.append(t)
            if len(self._title_samples) > 60:
                self._title_samples.pop(0)
        a = squeeze(a)
        if a and len(a) >= 2:
            self._author_samples.append(a)
            if len(self._author_samples) > 60:
                self._author_samples.pop(0)

    def _observe_cands(self, cands):
        if cands:
            self._cands.append(list(cands))
            if len(self._cands) > 40:
                self._cands.pop(0)

    def best_title(self):
        """标题在每帧里的「相对作者行偏移」是固定的，字幕会到处跑。
        先按 20px 分箱找出最稳定的那条位置，再在这一箱里取出现最多的文本。"""
        from collections import Counter
        bins = Counter()
        for frame in self._cands:
            for off, txt in frame:
                bins[off // 20] += 1
        if not bins:
            return consensus(self._title_samples) or self.title
        best_bin = bins.most_common(1)[0][0]
        pool = [txt for frame in self._cands for off, txt in frame if off // 20 == best_bin]
        if not pool:
            return consensus(self._title_samples) or self.title
        # 在这一箱里：票数高的赢；同票按「像不像标题」打分（实字多、符号少、无重复片段），
        # 最后才比长度。原来直接按长度取胜，结果重复两遍的 OCR 噪声总赢。
        good = [x for x in pool if text_ok(x)]
        cnt = Counter(good or pool)
        top = max(cnt.items(), key=lambda kv: (kv[1] + title_quality(kv[0]), kv[1], len(kv[0])))
        return top[0]

    def best_author(self):
        good = [a for a in self._author_samples if author_ok(a)]
        return consensus(good) or consensus(self._author_samples) or self.author

    def same_as(self, title, dur, pos=None):
        """判定仍属于同一条视频。
        优先看时长和播放位置的连续性 —— 标题每次都 OCR 不一样，不能拿它当身份。"""
        if dur and self.duration and abs(dur - self.duration) > max(3.0, self.duration * 0.03):
            return False
        if pos is not None and self.last_pos is not None:
            if pos < 3 and self.last_pos > 15:      # 回到开头：换了一条
                return False
        if title and self.title and not similar(title, self.title):
            # 标题差异大，但时长与位置都对得上 → 仍然认为是同一条
            if dur and self.duration and abs(dur - self.duration) <= 1.0 and pos is not None \
               and self.last_pos is not None and abs(pos - self.last_pos) <= 6:
                return True
            return False
        return True

    def feed(self, pos, dt):
        if self.last_pos is None:
            self.last_pos = pos
            self._seg(pos)
            self.max_pos = max(self.max_pos, pos)
            return
        d = pos - self.last_pos
        if 0 < d <= 3.0:
            self.media += d
            self._seg(pos)
        elif d > 3.0:
            self._seg(pos)          # 向前拖，不计时
        elif d < 0:
            dur = self.duration or 0
            if dur and self.last_pos > dur * 0.55 and pos < dur * 0.45:
                self.loops += 1
            elif d < -0.8:
                self.rewinds += 1
            self._seg(pos)
        self.last_pos = pos
        self.max_pos = max(self.max_pos, pos)

    def bridge(self, dt, cap=120.0):
        """进度读不到、但窗口在前台且画面在动 → 认为还在播，按壁钟推进。
        这部分会计入 bridged，最终记录里标明是估算的，不假装精确。"""
        if self.bridged + dt > cap:
            return False
        self.media += dt
        self.bridged += dt
        self.wall += dt
        self.visible += dt
        if self.last_pos is not None:
            self.last_pos += dt
            self._seg(self.last_pos)
            self.max_pos = max(self.max_pos, self.last_pos)
        return True

    def add_wall(self, dt):
        self.wall += dt
        self.visible += dt

    def finalize(self):
        dur = self.duration or 0
        merged = []
        for s, e in sorted(self.segments):
            if merged and s <= merged[-1][1] + 0.5:
                merged[-1][1] = max(merged[-1][1], e)
            else:
                merged.append([s, e])
        covered = sum(e - s for s, e in merged)
        if dur:
            covered = min(covered, dur)
        completion = covered / dur if dur else 0
        visible_ratio = min(1.0, self.visible / self.wall) if self.wall else 0
        # 标题始终读不出来（被字幕盖住/画面里就没有）：用作者 + 第一个 tag 占位，
        # 至少能搜到、能对上号，不留下一条「未识别标题」
        title = self.best_title()
        if not (title or "").strip() or title == "(未识别标题)":
            alt = " ".join(x for x in (self.best_author(),
                                       (self.caption.get("tags") or [None])[0]) if x).strip()
            if alt:
                title = alt[:40]
                self.caption["provisional_title"] = 1

        # 与浏览器端共用同一套模型（scoring.py），保证两路数据可比
        attention, verdict = scoring.score(
            self.media, dur, completion, self.loops, self.rewinds, visible_ratio)
        return {
            "session_seq": 0,
            "item_id": self.item_id,
            "title": title,
            "author": self.best_author(),
            "url": self.url or "",
            "kind": "note" if (self.url or "").find("/note/") > 0 else "video",
            "source": "douyin-pc",
            "duration": round(dur, 1),
            "media_played": round(self.media, 1),
            "wall_clock": round(self.wall, 1),
            "visible_seconds": round(self.visible, 1),
            "visible_ratio": round(visible_ratio, 2),
            "max_position": round(self.max_pos, 1),
            "completion": round(completion, 3),
            "loops": self.loops,
            "avg_rate": 1.0,
            "muted_ratio": 0.0,
            "rewinds": self.rewinds,
            "skipped_head": 0,
            "exit_position": round(self.last_pos or 0, 1),
            "union_played": round(covered, 1),
            "attention": round(attention, 3),
            "verdict": verdict,
            "segments": [[round(a, 1), round(b, 1)] for a, b in merged],
            "started_at": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(self.started)),
            "ended_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "bridged_seconds": round(self.bridged, 1),
            "liked": int(self.liked),
            "liked_at": round(self.liked_at, 1) if self.liked_at is not None else None,
            "flush_reason": "switch",
            "caption": json.dumps(self.caption, ensure_ascii=False),
        }



# ---------- 帧差（跳读）----------
def frame_sig(crop, step=6):
    """把取区降采样成一个粗指纹：一样就说明这一帧不用再 OCR。

    抖音的说明文字是静态的，只有字幕和视频在动。取区里文字没变时重做三路 OCR
    完全是浪费——这正是「采集慢」的主要来源。
    """
    data, cw, ch = crop
    if not cw or not ch:
        return 0
    h_val = 0
    for y in range(0, ch, step):
        row = y * cw * 4
        for x in range(0, cw, step):
            i = row + x * 4
            v = (data[i] * 11 + data[i + 1] * 59 + data[i + 2] * 30) >> 8
            h_val = (h_val * 131 + v) & 0xFFFFFFFF
    return h_val


# ---------- 点赞检测 ----------
# 右侧栏点赞心的位置（相对窗口的归一化坐标）。抖音 PC 全屏时这一竖列位置固定。
LIKE_BOX = (0.952, 0.998, 0.440, 0.512)


def like_pixels(bgra, w, h):
    """框内命中「抖音 UI 红」的像素数。

    用的是窄带而不是「看着红就算」：抖音的点赞心是 #DC2E55 一类的纯 UI 色，
    实测均值 (220,46,85)、标准差只有 1.3；视频画面里的红彩度低、分布散，
    落到这个窄带里的像素很少。这样才不会把「红衣服/红血条」当成点过赞。
    """
    x0, x1, y0, y1 = LIKE_BOX
    count = 0
    for y in range(int(h * y0), int(h * y1), 2):
        row = y * w * 4
        for x in range(int(w * x0), int(w * x1), 2):
            i = row + x * 4
            b, g, r = bgra[i], bgra[i + 1], bgra[i + 2]
            if 190 <= r and 25 <= g <= 78 and 58 <= b <= 120 and (r - g) > 120:
                count += 1
    return count


def liked_now(bgra, w, h, threshold=60):
    """这一帧看起来是不是已点赞（阈值 60 是按实测 293 与 0 的空隙取的）。"""
    return like_pixels(bgra, w, h) >= threshold


# ---------- 采集循环 ----------
class Collector:
    CAP_EVERY = 0.5          # 与采样 tick 对齐；帧没变就直接跳读，实际 OCR 只在文字变化时发生

    def __init__(self, port=8731, on_record=None, verbose=False, post=True, debug=False, logger=None):
        self.debug = debug
        self.logger = logger or (lambda m: print(m, flush=True))
        self.port = port
        self.on_record = on_record
        self.post = post
        self.verbose = verbose
        self.ocr = Ocr()
        self.session = None
        self.session_seq = 0
        self.running = False
        self.last_status = ""
        self._cap_at = 0.0          # 上次读左下角文字的时刻
        self._next_cap = 0.0        # 下一次该读的时刻（按固定栅格排程，不被采样间隔量化）
        self._cap_sig = None        # 上一次真正 OCR 的那帧的粗指纹（一样就跳读）
        self._cap_skip = 0          # 跳过了多少次（说明文字没变）
        self._cap_cache = None
        self._cap_sig = None        # 上次真读那帧的指纹（一样就跳读）
        self._cur_crop = None       # 本条视频「文字最完整」的那块取区（收尾时再认一遍）
        self._cur_score = -1
        self._cap_n = 0             # 左下角文字累计读了多少次
        self._cap_since = 0         # 上一行日志之后读了几次
        self._cap_span = 0.0        # 上一行日志之后累计花了多少秒
        self._cur_url = ""          # 从客户端 Local Storage 读到的当前视频链接
        self._ref_seen = {}         # {总时长毫秒: 链接}：客户端条目晚到/快划走时才写，先攒着

    def _post(self, rec):
        if self.on_record:
            self.on_record(rec)
        if rec and not rec.get("url") and (rec.get("duration") or 0) > 0:
            # 客户端写 id 常比我们入库晚：入库后隔几秒再去「补链接」，最多试 30 秒
            threading.Thread(target=self._claim_later, args=(rec,), daemon=True).start()
        if not self.post:
            return
        try:
            req = urllib.request.Request(
                "http://127.0.0.1:%d/ingest" % self.port,
                data=json.dumps(rec, ensure_ascii=False).encode("utf-8"),
                headers={"Content-Type": "application/json"})
            urllib.request.urlopen(req, timeout=3).read()
        except Exception as e:
            self.last_status = "上报失败: %s" % e

    def _claim_later(self, rec):
        """入库时没有链接的记录，过一会儿再去问一次服务端（服务端会读 leveldb 按时长认领）。"""
        title, dur = rec.get("title") or "", float(rec.get("duration") or 0)
        for _ in range(10):
            time.sleep(3)
            try:
                req = urllib.request.Request(
                    "http://127.0.0.1:%d/api/link/claim" % self.port,
                    data=json.dumps({"title": title, "duration": dur}).encode("utf-8"),
                    headers={"Content-Type": "application/json"})
                d = json.loads(urllib.request.urlopen(req, timeout=3).read().decode("utf-8"))
                if d.get("ok") and d.get("url"):
                    if self.verbose:
                        self.logger("[pc] 补到链接 → %s | %s" % (d["url"], title[:18]))
                    return
            except Exception:
                return

    def _second_pass(self, s):
        """收尾前的「重复采集」：用同一块取区换五种预处理各认一遍。

        单次 OCR 必然丢字，但每路丢的地方不一样：彩色偏清晰、灰度抗彩色干扰、
        顶帽把笔画从同色背景里剥出来、局部对比抓同色系的彩色字。各路**分别解析**
        （不能把五路的行倒进一个池子里再解析 —— 不同放大率的行高、行距不一样，
        混在一起会把「最近的一行」判错），然后按「几路互相印证」投票取标题，
        标签取并集。取的是这条视频里「文字最完整」的那一帧，不是当前帧。
        """
        best = getattr(s, "best", None)
        if not best:
            return 0
        data, cw, ch, x0, h_img, w_img, y0 = best
        crop = (data, cw, ch)
        variants = []
        for k in (2.2, 3.0):
            try:
                variants.append(self._ocr_scaled(crop, k))
            except Exception:
                pass
        for fn in (lambda: self._ocr_gray(crop, 2.6),
                   lambda: self._ocr_hat(crop, 2.2, dark=True),
                   lambda: self._ocr_hat(crop, 2.2),
                   lambda: self._ocr_local(crop, 2.4)):
            try:
                variants.append(fn())
            except Exception:
                pass
        parsed, total = [], 0
        for ls in variants:
            ls = [(t, x, y, w2, h2) for t, x, y, w2, h2 in ls if text_ok(t)]
            if not ls:
                continue
            total += len(ls)
            c = parse_caption(ls, h_img, w_img, x0, y0)
            t2, a2, c2 = parse_meta(ls, h_img, w_img, x0, y0)
            parsed.append((c, t2 or c.get("text") or "", a2 or c.get("author") or "", c2))
        if not parsed:
            return 0
        chosen = pick_by_vote(parsed, key=lambda p: p[1])
        for other in parsed:
            if other is not chosen:
                merge_caption(chosen[0], other[0])
        s.observe_caption(chosen[0])
        if chosen[1] or chosen[2]:
            s._observe(chosen[1], chosen[2])
        if chosen[3]:
            s._observe_cands(chosen[3])
        return total

    def flush(self, reason="switch"):
        if not self.session:
            return
        s = self.session
        self.session = None
        # 收尾时按时长认领链接：这一条到底是不是它，时长能自证。
        # 客户端是「切走那一刻」才把这条的进度写进 leveldb，常常比我们慢半拍，
        # 所以这里重读几次（每次约 0.2 秒），等它落盘。
        try:
            for attempt in range(4):
                try:
                    for iid, atype, d_ms in recent_refs():
                        if d_ms:
                            self._ref_seen.setdefault(int(d_ms),
                                                      video_url((iid, atype, d_ms)))
                except Exception:
                    pass
                ref = current_video_ref()
                if ref and s.duration and abs(ref[2] / 1000.0 - s.duration) <= 2:
                    s.url = video_url(ref)
                    break
                if not s.url and s.duration:
                    for d_ms, u in self._ref_seen.items():
                        if abs(d_ms / 1000.0 - s.duration) <= 2:
                            s.url = u
                            break
                if s.url or attempt == 3:
                    break
                time.sleep(0.2)
            if not s.url and s.duration:
                # 兜底：客户端开播前会预取这条，键里的时间戳≈会话开始时刻。
                # 只接受「±12 秒窗口内恰好一个候选」的情况，多了就不猜。
                try:
                    t0 = s.started * 1000.0
                    cand = [iid for iid, ts in precache_refs() if abs(ts - t0) <= 12000]
                    if len(cand) == 1:
                        s.url = "https://www.douyin.com/video/%s" % cand[0]
                        s.caption["url_src"] = "precache"
                        if self.verbose:
                            self.logger("[pc] 预缓存时间窗命中 → %s" % s.url)
                except Exception:
                    pass
            self._ref_seen = {}
            # 这条的链接不能带到下一条：下一条开播时 _cur_url 还留着上一条的 id，
            # 会被当成新会话的链接（实测会把三条不同视频记成同一个 id）
            self._cur_url = ""
            if self.verbose and s.url:
                self.logger("[pc] 链接 → %s" % s.url)
        except Exception as e:
            self.logger("[pc] 取链接失败: %r" % (e,))
        # 采集完成后，再对「最好的一帧」重认一次，提高标题/标签的准确率
        try:
            n2 = self._second_pass(s)
            if self.verbose and n2:
                self.logger("[pc] 二次采集 +%d 行 | %s" % (n2, (s.best_title() or "")[:24]))
        except Exception as e:
            self.logger("[pc] 二次采集失败: %r" % (e,))
        self._cap_cache = None
        self._cap_sig = None        # 新视频第一帧必须真读一次，不能沿用上一条的跳读结果
        self._cap_at = 0.0
        self._next_cap = 0.0
        self._cur_crop = None
        self._cur_score = -1
        self._cap_n, self._cap_span, self._cap_since = 0, 0.0, 0
        # 无标题 + 不到 2 秒 = 快速划过的噪音，不入库（既认不出是什么，也谈不上看过）
        if s.media < 2.0 and not (s.title or "").strip():
            return
        if s.media < 0.5:
            return
        rec = s.finalize()
        rec["flush_reason"] = reason
        rec["session_seq"] = self.session_seq
        if self.verbose:
            self.logger("[入库] %s | 看 %.0fs / %ds (%.0f%%) | %s | A=%.2f"
                        % (rec["title"][:26], rec["media_played"], rec["duration"],
                           rec["completion"] * 100, rec["verdict"], rec["attention"]))
        self._post(rec)

    _sig = None

    def _frame_moved(self):
        return getattr(self, "_moved", False)

    def _sig_of(self, bgra, step=997):
        """取几十个采样点的亮度和做指纹，判断画面是否变化"""
        n = len(bgra)
        acc = 0
        for i in range(0, n, step):
            acc = (acc + bgra[i]) & 0xFFFFFFFF
        moved = self._sig is not None and abs(acc - self._sig) > 2000
        self._sig = acc
        self._moved = bool(moved)
        return self._moved

    def _ocr_gray(self, crop, k=2.0):
        """灰度 + 自动对比度再认一次：视频里的彩色小字（绿字、半透明字）彩色通道常常糊成一片。"""
        data, cw, ch = crop
        try:
            from PIL import Image, ImageOps
            im = Image.frombytes("RGBA", (cw, ch), bytes(data))
            r, g, b, a = im.split()
            im = Image.merge("RGBA", (b, g, r, a)).convert("L")
            im = ImageOps.autocontrast(im, cutoff=1)
            im = im.resize((int(cw * k), int(ch * k)), Image.LANCZOS)
            rgb = Image.merge("RGBA", (im, im, im, Image.new("L", im.size, 255)))
            r2, g2, b2, a2 = rgb.split()
            rgb = Image.merge("RGBA", (b2, g2, r2, a2))
            lines = self.ocr.recognize(rgb.tobytes(), rgb.width, rgb.height)
        except Exception:
            return []
        return [(t, x / k, y / k, w2 / k, h2 / k) for t, x, y, w2, h2 in lines]

    def _ocr_hat(self, crop, k=2.2, dark=False, size=7):
        """顶帽变换：原图 − 腐蚀(原图)。

        抖音的左下角文字是白字带一圈深色描边，压在什么背景上都读得到 —— 除了背景
        本身也是浅色（白墙、亮窗帘、雪地、浅色衣服）。这时候对比度只剩阴影那一点，
        灰度/彩色两条路都糊。顶帽把「大块的背景」整体减掉，只留下比周围亮一圈的
        细笔画，等于把 5% 的对比度放大成 100%，再二值化交给 OCR。
        dark=True 反过来：用膨胀当背景，抓的是深色字/那圈描边（白字压在白底上时，
        描边往往比字本身还清楚）。
        """
        data, cw, ch = crop
        try:
            from PIL import Image, ImageFilter, ImageOps, ImageChops
            im = Image.frombytes("RGBA", (cw, ch), bytes(data))
            r, g, b, a = im.split()
            im = Image.merge("RGBA", (b, g, r, a)).convert("L")
            if dark:
                bg = im.filter(ImageFilter.MaxFilter(size))
                hat = ImageChops.subtract(bg, im)
            else:
                bg = im.filter(ImageFilter.MinFilter(size))
                hat = ImageChops.subtract(im, bg)
            hat = ImageOps.autocontrast(hat, cutoff=0)
            # 二值化成「白底黑字」——Windows OCR 对这种输入最稳；阈值放低一点，
            # 宁可多留一点笔画（糊字比缺字好办，parse 层有闸门会筛）
            hat = hat.point(lambda v: 0 if v >= 26 else 255)
            hat = hat.resize((int(cw * k), int(ch * k)), Image.LANCZOS)
            rgba = Image.merge("RGBA", (hat, hat, hat, Image.new("L", hat.size, 255)))
            r2, g2, b2, a2 = rgba.split()
            bgra = Image.merge("RGBA", (b2, g2, r2, a2))
            lines = self.ocr.recognize(bgra.tobytes(), bgra.width, bgra.height)
        except Exception:
            return []
        return [(t, x / k, y / k, w2 / k, h2 / k) for t, x, y, w2, h2 in lines]

    def _ocr_local(self, crop, k=2.4):
        """局部对比拉伸：先用大半径模糊估出背景亮度，相减后再拉对比。

        和顶帽互补 —— 顶帽只认「比周围亮的细线」，这个认的是任意方向的局部差异，
        彩色字和背景一个色系（绿字压草地、粉字压皮肤）时更管用。
        """
        data, cw, ch = crop
        try:
            from PIL import Image, ImageFilter, ImageOps, ImageChops
            im = Image.frombytes("RGBA", (cw, ch), bytes(data))
            r, g, b, a = im.split()
            im = Image.merge("RGBA", (b, g, r, a)).convert("L")
            bg = im.filter(ImageFilter.GaussianBlur(radius=max(3, int(min(cw, ch) * 0.02))))
            diff = ImageChops.difference(im, bg)
            diff = ImageOps.autocontrast(diff, cutoff=1)
            diff = diff.resize((int(cw * k), int(ch * k)), Image.LANCZOS)
            rgba = Image.merge("RGBA", (diff, diff, diff, Image.new("L", diff.size, 255)))
            r2, g2, b2, a2 = rgba.split()
            bgra = Image.merge("RGBA", (b2, g2, r2, a2))
            lines = self.ocr.recognize(bgra.tobytes(), bgra.width, bgra.height)
        except Exception:
            return []
        return [(t, x / k, y / k, w2 / k, h2 / k) for t, x, y, w2, h2 in lines]

    @staticmethod
    def _merge_lines(base, extra):
        """按文本去重合并（同一条文字被两种预处理都读到时不重复计票）。"""
        seen = {t for t, *_ in base}
        for ln in extra:
            if ln[0] and ln[0] not in seen:
                base.append(ln)
                seen.add(ln[0])
        return base

    def _ocr_scaled(self, crop, k=1.7):
        """把取区放大再 OCR：字幕那么小的字，1.7 倍后识别率差别很大。
        返回的行坐标会除回原尺寸，调用方拿到的还是裁剪图坐标。"""
        data, cw, ch = crop
        try:
            from PIL import Image
            im = Image.frombytes("RGBA", (cw, ch), bytes(data))
            r, g, b, a = im.split()
            im = Image.merge("RGBA", (b, g, r, a))          # BGRA -> PIL 的 RGBA
            im = im.resize((int(cw * k), int(ch * k)), Image.LANCZOS)
            lines = self.ocr.recognize(im.tobytes(), im.width, im.height)
        except Exception:
            return self.ocr.recognize(data, cw, ch)
        return [(t, x / k, y / k, w2 / k, h2 / k) for t, x, y, w2, h2 in lines]

    def sample_once(self):
        hwnd, rect = find_douyin_window()
        _LAST_WIN["seen"] = True
        if not hwnd:
            _LAST_WIN["hwnd"] = 0
            self.last_status = "没找到抖音窗口"
            return None
        _LAST_WIN["hwnd"] = hwnd
        fg = u32.GetForegroundWindow()
        if fg != hwnd and u32.GetAncestor(fg, 2) != hwnd and not same_app_window(fg, hwnd):
            self.last_status = "抖音不在前台，暂停采样"
            return None

        bgra, w, h = grab(hwnd, rect)
        self._sig_of(bgra)
        # 点赞：在**同一张**已抓好的帧上取样，不额外付出截图成本
        try:
            self._like_n = like_pixels(bgra, w, h)
        except Exception:
            self._like_n = 0
        # 只 OCR 两条关键区域，省 CPU
        # 取区放宽到 5%~60%：竖屏全屏时进度条在 30% 左右，宽窗口/半屏时会偏到 45% 上下。
        # 窄取区一旦落空，就会读到别处的数字（实测有人 pos 一直卡在 1），整场观看都记成 0 秒。
        pbar = crop_bgra(bgra, w, h, int(w * 0.05), int(h * 0.90), int(w * 0.60), int(h * 0.985))
        meta_x0 = int(w * 0.09)
        meta = crop_bgra(bgra, w, h, meta_x0, int(h * 0.700), int(w * 0.85), int(h * 0.935))
        prog = parse_progress(self.ocr.recognize(*pbar))
        if not prog:
            prog = parse_progress(self.ocr.recognize(bgra, w, h))
        if not prog:
            self.last_status = "没读到进度条（时间文字不可见）"
            return None
        pos, dur = prog

        # 客户端自己记着「现在播的是哪条」：读 id，再用时长核对一遍是不是这一条
        # （切条瞬间 leveldb 里可能还是上一条，时长对不上就别用，免得把链接记串）
        try:
            refs = recent_refs()
            for iid, atype, d_ms in refs:
                if d_ms:
                    # 客户端写得慢：条目常常晚几秒才出现，甚至只在快划走时才写。
                    # 所以把「时长 → 链接」都记下来，收尾时再按时长认领。
                    self._ref_seen[int(d_ms)] = video_url((iid, atype, d_ms))
            for iid, atype, d_ms in refs:
                if dur and d_ms and abs(d_ms / 1000.0 - dur) <= 2:
                    self._cur_url = video_url((iid, atype, d_ms))
                    break
            if len(self._ref_seen) > 60:
                self._ref_seen.clear()               # 表太大说明客户端换了很多条，重来
        except Exception:
            pass

        # 左下角整块文字：**固定每秒读一次**。两次读之间沿用上一秒的结果，
        # 切片判定照样有标题可用，又不至于每秒做 2.5 次 OCR。
        now = time.time()
        # 取区：右端原来切到 55%，作者/标签常被切开；底部 96.5% 又常压着标签行
        cap_x0, cap_y0 = int(w * 0.004), int(h * 0.70)
        cap = crop_bgra(bgra, w, h, cap_x0, cap_y0, int(w * 0.66), int(h * 0.975))
        # 允许提前 0.18s 落读：采样 tick 是 0.5s 一档，卡太死会整档跳到 1.5s
        if self._cap_cache is not None and now < self._next_cap - 0.18:
            t_, a_, c_, cap_, _ = self._cap_cache
            self.last_status = "pos=%.0f/%ds" % (pos, dur)
            return pos, dur, t_, a_, c_, cap_, False

        # 这一帧的文字区跟上一次读过的一样 → 直接沿用结果，一次 OCR 都不做。
        # 静态说明文字占绝大多数时间，这一步把「每秒三次识别」降到「变了才识别」。
        sig = frame_sig(cap)
        if self._cap_cache is not None and sig == self._cap_sig:
            t_, a_, c_, cap_, _ = self._cap_cache
            self._cap_skip += 1
            self.last_status = "pos=%.0f/%ds" % (pos, dur)
            return pos, dur, t_, a_, c_, cap_, False
        self._cap_sig = sig

        t_ocr = time.time()
        cap_lines = self._ocr_scaled(cap, 1.7)          # 彩色：正常画面这一路最准
        passes = [(cap_lines, "color")]
        # 彩色这一路已经读出「像话的标题 + 作者 + 至少两个标签」就不再跑另外两路：
        # 多跑两路是为了救低对比画面，画面正常时它们只是白花 250ms
        _quick = parse_caption(cap_lines, h, w, cap_x0, cap_y0)
        _qt, _qa, _ = parse_meta(cap_lines, h, w, cap_x0, cap_y0)
        _good = (len(_qt or "") >= 5 and (_qa or _quick.get("author"))
                 and len(_quick.get("tags") or []) >= 2)
        if not _good:
        # 灰度 + 顶帽(描边)：每帧都跑。字压在浅色背景上、或者字色和背景一个色系时，
        # 彩色那一路会把笔画和背景糊成一片，只有这两路还能把笔画从背景里剥出来。
            for name, fn in (("gray", lambda: self._ocr_gray(cap, 2.0)),
                             ("hat_dark", lambda: self._ocr_hat(cap, 2.2, dark=True))):
                try:
                    passes.append((fn(), name))
                except Exception as e:
                    self.logger("[pc] %s 重读失败: %r" % (name, e))

        def _parse_v(lines):
            c = parse_caption(lines, h, w, cap_x0, cap_y0)
            mt_, ma_, cd_ = parse_meta(lines, h, w, cap_x0, cap_y0)
            return (c, mt_ or c.get("text") or "", ma_ or c.get("author") or "", cd_)

        parsed = [_parse_v(ls) for ls, _ in passes if ls]
        # 每一路都读残了（没标题 / 标题两三个字 / 没作者）→ 再补「亮笔画顶帽」和「局部对比」
        weak = (not parsed) or all((not p[1]) or len(p[1]) < 5 or not p[2] for p in parsed)
        if weak and time.time() - t_ocr < 1.1:
            # 只补「局部对比」这一路：亮笔画顶帽实测最弱（白字压亮背景时它反而读不出），
            # 多跑一路就要多花 150ms，采样节奏会被拖到 1.5s
            try:
                ls = self._ocr_local(cap, 2.2)
                passes.append((ls, "local"))
                if ls:
                    parsed.append(_parse_v(ls))
            except Exception as e:
                self.logger("[pc] local 重读失败: %r" % (e,))
        if not parsed:
            parsed = [_parse_v([])]
        # 标题按「几路互相印证 + 质量分」挑，不是取最长的；标签/共创人数取各路并集
        chosen = pick_by_vote(parsed, key=lambda p: p[1])
        caption, title, author, cands = chosen
        for other in parsed:
            if other is not chosen:
                merge_caption(caption, other[0])
        caption["text"] = title                       # 简介以经过闸门的标题为准
        caption["author"] = author
        if not title:
            # 窄区什么都没读到（版面不同 / 画面被遮）：退回整块取区兜一次
            f_title, f_author, f_cands = parse_meta(self.ocr.recognize(*meta), h, w, meta_x0)
            if f_title and len(f_title) >= 4 and not re.search(r"\d", f_title):
                title, author, cands = f_title, author or f_author, f_cands
        # 本帧「文字完整度」：标题长度 + 标签/平台标签/作者各计一点
        score = (len(title) + 6 * len(caption.get("tags") or [])
                 + 4 * len(caption.get("labels") or []) + (8 if author else 0))
        if score > self._cur_score:
            self._cur_score = score
            self._cur_crop = (bytes(cap[0]), cap[1], cap[2], cap_x0, h, w, cap_y0)
        self._cap_n += 1
        if self._cap_at:                 # 第一读取没有「上一次」，别把它算进平均值（否则会显示 0.9x）
            self._cap_since += 1
            self._cap_span += now - self._cap_at
        self._cap_at = now
        # 在固定 1 秒栅格上推进（而不是「本次 + 1 秒」）：读晚了不会把整条节奏累积拖偏
        self._next_cap = (self._next_cap or now) + self.CAP_EVERY
        if self._next_cap <= now:
            self._next_cap = now + self.CAP_EVERY
        self._cap_cache = (title, author, cands, caption, True)
        self.last_status = "pos=%.0f/%ds" % (pos, dur)
        # 每 10 次报一次，顺手把实测间隔带上：一眼能看出是不是真的 1 秒一次
        if self.verbose and self._cap_since >= 10:
            # 平均值要按「上一行日志之后」的区间算，不能用累计次数当分母
            self.logger("[pc] 采集 ×%d（跳读 %d）· %.2fs/次 | %s | #tag×%d %s"
                        % (self._cap_since, self._cap_skip,
                           self._cap_span / max(1, self._cap_since),
                           (title or "(无标题)")[:22],
                           len(caption.get("tags") or []), (author or "")[:12]))
            self._cap_span = 0.0
            self._cap_since = 0
            self._cap_skip = 0
        return pos, dur, title, author, cands, caption, True

    def loop(self, interval=1.0):
        self.running = True
        prev_t = time.time()
        miss = 0
        n = 0
        while self.running:
            t0 = time.time()
            r = None
            try:
                r = self.sample_once()
            except Exception as e:
                self.last_status = "采样异常: %r" % e
            if self.debug:
                # 同样的状态不再每 5 秒刷一行：以前「没找到抖音窗口」占了几十万行，
                # 日志被撑到 75MB，真正有用的信息反而被埋了
                st = self.last_status or ""
                now_t = time.time()
                if st != getattr(self, "_log_st", None) or now_t - getattr(self, "_log_at", 0) > 120:
                    self._log_st, self._log_at = st, now_t
                    self.logger("[pc] %s | %s" % (st, r[:2] if r else "-"))
            n += 1

            now = time.time()
            dt = now - prev_t
            prev_t = now

            if r:
                miss = 0
                self._miss_t0 = 0.0
                pos, dur, title, author, cands, caption, fresh = r
                if self.session and not self.session.same_as(title, dur, pos):
                    # 强证据（时长明显不同 / 跳回开头）一次就切；只有标题抖动才等第二次
                    strong = False
                    sd = self.session.duration or 0
                    if dur and sd and abs(dur - sd) > max(3.0, sd * 0.03):
                        strong = True
                    elif pos < 3 and (self.session.last_pos or 0) > 8:
                        strong = True
                    self._pending = getattr(self, "_pending", 0) + 1
                    if strong or self._pending >= 2:
                        self.flush("switch")
                        self._pending = 0
                else:
                    self._pending = 0
                if not self.session:
                    self.session_seq += 1
                    self.session = Session(title or "(未识别标题)", author, dur)
                    self.session.url = self._cur_url or ""
                if not self.session.url and self.session.duration:
                    # 只认「本条视频在播期间客户端写下的、时长对得上的」那条记录。
                    # 不沿用上一条的 _cur_url —— 那会把三条不同视频记成同一个 id。
                    for d_ms, u in self._ref_seen.items():
                        if abs(d_ms / 1000.0 - self.session.duration) <= 2:
                            self.session.url = u
                            break
                if dur and not self.session.duration:
                    self.session.duration = dur
                # 剪贴板兜底：用户如果在客户端点了「分享 → 复制链接」，这里就能白捡一条确切链接
                cl = clipboard_link()
                if cl and cl != getattr(self, "_clip_last", ""):
                    self._clip_last = cl
                    if self.session is not None and not self.session.url:
                        self.session.url = cl
                        if self.verbose:
                            self.logger("[pc] 从剪贴板拿到链接 → %s" % cl)
                    try:                                 # 也可能是刚才「取链接」让用户点的复制
                        req = urllib.request.Request(
                            "http://127.0.0.1:%d/api/link/paste" % self.port,
                            data=json.dumps({"url": cl}).encode("utf-8"),
                            headers={"Content-Type": "application/json"})
                        urllib.request.urlopen(req, timeout=2).read()
                    except Exception:
                        pass

        # 点赞：连续两帧都命中才算数，单帧抖动/过渡动画不算
                if int(getattr(self, "_like_n", 0)) >= 60:
                    self.session._like_hits += 1
                    if self.session._like_hits >= 2 and not self.session.liked:
                        self.session.liked = 1
                        self.session.liked_at = float(self.session.last_pos or 0)
                        if self.verbose:
                            self.logger("[pc] 检测到点赞 @%.0fs" % (self.session.liked_at or 0))
                else:
                    self.session._like_hits = 0

                if fresh:
                    # 只有真读过的那一秒才做合并：节流期间沿用缓存，别把同一帧算成两次
                    self.session._observe(title, author)
                    self.session._observe_cands(cands)
                    self.session.observe_caption(caption)
                    if self._cur_score > getattr(self.session, "best_score", -1):
                        self.session.best = self._cur_crop
                        self.session.best_score = self._cur_score
                # 位置没动有两种可能，必须分开处理：
                #   a) 真暂停/缓冲 —— 画面也不动，不计时
                #   b) OCR 没读到新进度（版式不同、数字被遮挡）—— 画面在动，说明在播，
                #      这时候要按壁钟补秒，否则整场观看的 media 都是 0，最后全被丢掉。
                moved = pos != (self.session.last_pos if self.session.last_pos is not None else pos)
                playing_look = (not moved) and self._frame_moved()
                if playing_look and self.session.bridge(min(dt, 2.0)):
                    # 画面在动但进度没变 → 按壁钟补（bridge 已经记了 media/wall/visible）
                    self._still, self._still_s = 0, 0.0
                    self._pending = 0
                else:
                    if moved:
                        self._still, self._still_s = 0, 0.0
                    else:
                        self._still = getattr(self, "_still", 0) + 1
                        self._still_s = getattr(self, "_still_s", 0.0) + dt
                    if moved or self._still <= 2:
                        self.session.add_wall(dt)
                self.session.feed(pos, dt)
                # 暂停超过 90 秒视为看完这一段，立刻结算，不用等切下一条
                if getattr(self, "_still_s", 0.0) > 90 and self.session:
                    self.flush("paused")
                    self._still, self._still_s = 0, 0.0
            else:
                miss += 1
                # 按「连续错过多少秒」结算，不按次数：抖音不在前台时采样是空转，
                # 循环一秒能转几百圈，按次数算的话 25 次 ≈ 25 毫秒就结算一次，
                # 每条观看都被切成碎片、media 归零，最后一条都入不了库。
                if not getattr(self, "_miss_t0", 0.0):
                    self._miss_t0 = now
                idle = now - self._miss_t0
                st = self.last_status
                # 窗口不在前台 / 没窗口 → 真的没在看，正常结算
                # 只是读不到进度条 → 人在看，按壁钟桥接，别把一条观看切碎
                if self.session and ("进度条" in st or "时间" in st) and self._frame_moved():
                    self.session.bridge(min(dt, 2.0))
                limit = 120 if "进度条" in st else 25
                if idle > limit and self.session:
                    self.flush("idle")
                    miss = 0
                    self._miss_t0 = 0.0
            time.sleep(max(0.05, interval - (time.time() - t0)))


def main():
    watch = "--watch" in sys.argv
    port = 8731
    for a in sys.argv:
        if a.startswith("--port="):
            port = int(a.split("=")[1])

    col = Collector(port=port, verbose=True, post=(not watch))
    print("采集器启动（Ctrl+C 停止）")
    try:
        col.loop()
    except KeyboardInterrupt:
        col.flush("exit")
        print("\n已停止")


if __name__ == "__main__":
    main()

# ---------- 按需取链接：模拟「分享 → 复制链接」 ----------
# 右侧栏的位置会随「全屏 / 窗口」两种模式变（实测全屏 x≈0.97、窗口模式 x≈0.92），
# 所以不能写死坐标：先用 OCR 找到右栏那列数字（点赞数/评论数/收藏数/分享数），
# 分享箭头就在「分享数」上方一点。找不到就放弃，绝不盲点。
COPY_WORDS = ("复制链接", "复制此链接")


def _locate_share(ocr, bgra, w, h):
    """返回分享箭头位置 (x, y)；定位不到就返回 None。

    右栏自上而下是：点赞数、评论数、收藏数、分享数。OCR 不一定四条都读得到
    （实测「收藏数」常丢），所以不写死「第 4 条」：用读到的几条算出图标间距，
    再要求最后一条至少比第一条低 2.5 个间距 —— 这样才能确认它是「分享数」而不是
    「收藏数」，避免把收藏当成分享点下去。
    """
    lines = ocr.recognize(bgra, w, h)
    rows = []
    for text, x, y, w2, h2 in lines:
        t = squeeze(text)
        if x < w * 0.85 or not t:
            continue
        if sum(c.isdigit() for c in t) < 2:
            continue                                   # 右栏计数：7096 / 1.2万 这种
        rows.append((y, x + (w2 or 0) / 2))
    if len(rows) < 2:
        return None
    rows.sort()
    merged = []
    for y, cx in rows:
        if merged and abs(y - merged[-1][0]) < 12:
            merged[-1] = ((merged[-1][0] + y) / 2, (merged[-1][1] + cx) / 2)
            continue
        merged.append((y, cx))
    if len(merged) < 2:
        return None
    gaps = [b[0] - a[0] for a, b in zip(merged, merged[1:])]
    gap = min(g for g in gaps if g > 0) if any(g > 0 for g in gaps) else 0
    if gap < h * 0.02:
        return None
    y_last, x_last = merged[-1]
    if (y_last - merged[0][0]) < gap * 2.5:            # 只到「收藏」就不敢点
        return None
    return int(x_last), int(y_last - h * 0.042)


def _click_at(hwnd, x, y):
    """在窗口客户区坐标点一下。先激活窗口，否则点击落在别的窗口上。"""
    x, y = int(x), int(y)
    u32.SetForegroundWindow(hwnd)
    time.sleep(0.12)
    u32.SetCursorPos(x, y)
    time.sleep(0.05)
    u32.mouse_event(0x0002, 0, 0, 0, 0)          # LEFTDOWN
    time.sleep(0.04)
    u32.mouse_event(0x0004, 0, 0, 0, 0)          # LEFTUP
    time.sleep(0.35)


def _find_text_pos(hwnd, rect, words, ocr=None):
    """在窗口画面里找某段文字的位置，返回中心点（窗口客户区坐标）或 None。

    只用于「复制链接」这种明确的按钮文字：找不到就放弃，绝不盲点。
    """
    ocr = ocr or Ocr()
    bgra, w, h = grab(hwnd, rect)
    lines = ocr.recognize(bgra, w, h)
    best = None
    for text, x, y, w2, h2 in lines:
        t = squeeze(text)
        for word in words:
            if word and word in t:
                # 取最靠下/最右的那个（分享面板通常在右侧）
                cx, cy = x + (w2 or 0) // 2, y + (h2 or 0) // 2
                if best is None or (cx + cy) > (best[0] + best[1]):
                    best = (cx, cy, t)
    return best


def grab_share_link(hwnd=None, rect=None, logger=None):
    """点开分享面板 → 复制链接 → 读剪贴板，返回确切链接（失败返回空串）。

    这是「一定要拿到链接」的兜底：leveldb 里没有 id 时用它。
    整个过程约 1.5 秒，会真的点两下鼠标，所以只在用户主动要求时调用。
    """
    hwnd, rect = (hwnd, rect) if hwnd else find_douyin_window()
    if not hwnd:
        return "", "没找到抖音窗口"
    if rect is None:
        return "", "缺少窗口位置"
    w, h = rect.right - rect.left, rect.bottom - rect.top
    before = clipboard_link()
    ocr = Ocr()

    # 1) 定位并点开分享面板。视频在切、右栏位置会变，点一次没出来就重新定位再试
    hit = None
    for attempt in range(2):
        bgra, w, h = grab(hwnd, rect)
        pos = _locate_share(ocr, bgra, w, h)
        if not pos:
            if attempt:
                break
            time.sleep(0.3)
            continue
        _click_at(hwnd, rect.left + pos[0], rect.top + pos[1])
        time.sleep(0.45)
        hit = _find_text_pos(hwnd, rect, COPY_WORDS, ocr)
        if hit:
            break
        u32.keybd_event(0x1B, 0, 0, 0)
        u32.keybd_event(0x1B, 0, 2, 0)
        time.sleep(0.25)
    if not hit:
        return "", "没找到「复制链接」按钮（可能不是竖屏全屏播放，或分享面板没弹出）"

    cx, cy, label = int(hit[0]), int(hit[1]), hit[2]
    _click_at(hwnd, rect.left + cx, rect.top + cy)
    time.sleep(0.3)

    # 3) 读剪贴板（复制有延迟，最多等 1 秒）
    for _ in range(6):
        link = clipboard_link()
        if link and link != before:
            u32.keybd_event(0x1B, 0, 0, 0)      # 关掉分享面板
            u32.keybd_event(0x1B, 0, 2, 0)
            return link, ""
        time.sleep(0.2)
    # 实测：抖音的「复制链接」是延迟渲染（先占住剪贴板、面板随即关闭），
    # 关窗后数据就没了，所以自动点这一下读不到内容。退而求其次：
    # 面板已经开着，让用户自己点一下「复制链接」，我们负责接住并回填。
    return "", ("panel_open", "分享面板已打开：点一下「复制链接」，我来接住")


def open_share_panel(hwnd=None, rect=None):
    """只把分享面板点开（不点复制），留给用户自己点一下「复制链接」。"""
    hwnd, rect = (hwnd, rect) if hwnd else find_douyin_window()
    if not hwnd or rect is None:
        return False
    bgra, w, h = grab(hwnd, rect)
    pos = _locate_share(Ocr(), bgra, w, h)
    if not pos:
        return False
    _click_at(hwnd, rect.left + pos[0], rect.top + pos[1])
    return True


def precache_refs():
    """从 leveldb 的 _PRE_CACHE__KEYS 里读 (时间戳ms, aweme_id)。

    客户端开播前会预取这条视频，键长这样：`1797093162227$7713946641388220137#h266#MP4`。
    这是**不用碰界面**就能拿到的第二个来源；时间戳能对上「会话开始时刻」，
    所以只在「窗口内只有一个候选」时才采用，宁可漏也不猜错。
    """
    files = _ls_files()
    out = {}
    for _, p, _m, _s in files:
        try:
            b = open(p, "rb").read()
        except OSError:
            continue
        for ts, iid in re.findall(rb"(\d{13})\$(\d{15,25})", b):
            try:
                out[iid.decode()] = int(ts)
            except Exception:
                continue
    return sorted(out.items(), key=lambda kv: kv[1])
