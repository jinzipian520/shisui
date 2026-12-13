#!/usr/bin/env python3
"""
拾穗 · 桌面端 v0.2

双击即启动：常驻托盘、自动拉起本地采集服务、点托盘打开看板。
关闭窗口不算退出，数据一直在后台收（只要浏览器扩展在跑）。

开发运行： python app.py
打包运行： Glean.exe
"""
import json
import os
import socket
import subprocess
import sys
import threading
import time
import urllib.request

import server  # 顶层导入，确保 PyInstaller 一定把它打进包

APP_NAME = "Glean"
# WebView2 在本机实测渲染不出任何内容（连最小 HTML 都是全白），
# 所以默认不用它；只有显式设 GLEAN_USE_WEBVIEW=1 时才尝试。
try:
    import webview as _webview
    HAVE_WEBVIEW = os.environ.get("GLEAN_USE_WEBVIEW") == "1"
except Exception:
    _webview = None
    HAVE_WEBVIEW = False

WIN = {}   # 原生窗口句柄（托盘和主流程共用）
PORTS = list(range(8731, 8741))
DATA_DIR = os.path.join(os.environ.get("APPDATA") or os.path.expanduser("~"), APP_NAME)
LOG_PATH = os.path.join(DATA_DIR, "glean.log")


_LOG_N = 0
LOG_MAX = 8 * 1024 * 1024   # 超过 8MB 就只留最后 3000 行


def _rotate_log():
    """日志自我瘦身。

    实测：老版本的状态行没去重时，一天能写到 300MB 以上 —— 用户传给我都传不动，
    真正的诊断信息也被埋在 500 万行重复文字里。所以不能只在写的时候去重，
    还要兜一道「文件太大就截断」，免得哪条路径漏了去重又把盘撑满。
    """
    try:
        if not os.path.exists(LOG_PATH) or os.path.getsize(LOG_PATH) < LOG_MAX:
            return
        with open(LOG_PATH, "rb") as f:
            f.seek(-2 * 1024 * 1024, os.SEEK_END)
            tail = f.read().decode("utf-8", "replace").splitlines()[-3000:]
        tmp = LOG_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write("[日志超过 8MB，已自动截断，以下为最近 3000 行]\n")
            f.write("\n".join(tail) + "\n")
        os.replace(tmp, LOG_PATH)
    except Exception:
        pass


def log(msg):
    global _LOG_N
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write("[%s] %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg))
        _LOG_N += 1
        if _LOG_N % 200 == 0:
            _rotate_log()
    except Exception:
        pass


def already_running():
    """找已经跑着的**打包版**实例。
    源码模式起的调试服务不算——否则开发时一开 exe 就会被它截走。"""
    for p in PORTS:
        try:
            with urllib.request.urlopen("http://127.0.0.1:%d/api/ping" % p, timeout=0.6) as r:
                d = json.load(r)
                if d.get("app") == "glean" and d.get("frozen"):
                    return p
        except Exception:
            continue
    return None


def port_free(p):
    # Windows 上 SO_REUSEADDR 会允许绑定已被占用的地址，所以用「能否连上」来判断
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(0.25)
    try:
        s.connect(("127.0.0.1", p))
        return False
    except OSError:
        return True
    finally:
        s.close()


def free_port():
    for p in PORTS:
        if port_free(p):
            return p
    return None


APP_TITLE = "拾穗 · 采集看板"


def _is_cloaked(hwnd):
    """DWM 遮蔽：窗口在另一个虚拟桌面上时 IsWindowVisible 依然是 True，
    但屏幕上看不到——只靠可见性判断会把「打不开看板」误判成已经打开了。"""
    import ctypes
    from ctypes import wintypes as wt
    v = wt.DWORD(0)
    try:
        ctypes.windll.dwmapi.DwmGetWindowAttribute(
            hwnd, 14, ctypes.byref(v), ctypes.sizeof(v))   # DWMWA_CLOAKED
    except Exception:
        return False
    return bool(v.value)


def _find_app_window():
    """找到已打开的看板窗口（app 模式下窗口标题就是页面标题）。
    评分：未遮蔽的 > 遮蔽的，可见的 > 不可见的。"""
    import ctypes
    from ctypes import wintypes as wt
    u32 = ctypes.windll.user32
    hits = []

    @ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
    def cb(hwnd, lp):
        n = u32.GetWindowTextLengthW(hwnd) + 1
        b = ctypes.create_unicode_buffer(n)
        u32.GetWindowTextW(hwnd, b, n)
        if not b.value.startswith(APP_TITLE):
            return True
        r = wt.RECT()
        u32.GetWindowRect(hwnd, ctypes.byref(r))
        iconic = bool(u32.IsIconic(hwnd))
        # 最小化的窗口 rect 会跑到 -32000，但它是可以 restore 回来的，不能因为尺寸就漏掉
        if (r.right - r.left > 400 and r.bottom - r.top > 300) or iconic:
            score = (2 if not _is_cloaked(hwnd) else 0) + (0 if iconic else 1)
            hits.append((score, hwnd))
        return True

    u32.EnumWindows(cb, 0)
    hits.sort(reverse=True)
    return hits[0][1] if hits else None


def _focus(hwnd):
    """把已存在的看板窗口拉出来。返回是否真的能在屏幕上看到。

    Chrome 的 app 窗口可能被最小化、隐藏、或者留在另一个虚拟桌面上（DWM 遮蔽），
    只调 SetForegroundWindow 是不够的——必须先 restore + 解前台锁 + 短暂置顶，
    最后用「可见 && 非最小化 && 未遮蔽 && 位置在屏内」确认，否则界面等于消失了。
    """
    import ctypes
    from ctypes import wintypes as wt
    u32 = ctypes.windll.user32
    k32 = ctypes.windll.kernel32
    u32.SetWindowPos.argtypes = [wt.HWND, wt.HWND, ctypes.c_int, ctypes.c_int,
                                 ctypes.c_int, ctypes.c_int, wt.UINT]
    u32.SetWindowPos.restype = wt.BOOL
    u32.SetForegroundWindow.argtypes = [wt.HWND]

    fg = u32.GetForegroundWindow()
    tf = u32.GetWindowThreadProcessId(fg, None)
    tm = k32.GetCurrentThreadId()
    u32.AttachThreadInput(tm, tf, True)
    u32.ShowWindow(hwnd, 9)                     # SW_RESTORE：从最小化/隐藏恢复
    u32.SetWindowPos(hwnd, 0, 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0040)   # HWND_TOP + SHOWWINDOW
    u32.ShowWindow(hwnd, 5)                     # SW_SHOW
    # 前台锁：先模拟一次 ALT，SetForegroundWindow 才会真的生效
    u32.keybd_event(0x12, 0, 0, 0)
    u32.keybd_event(0x12, 0, 2, 0)
    u32.SetForegroundWindow(hwnd)
    u32.BringWindowToTop(hwnd)
    u32.AttachThreadInput(tm, tf, False)
    # 全屏播放器（抖音）会把画面压在最上层，所以先置顶几秒，让窗口真的被看见
    u32.SetWindowPos(hwnd, -1, 0, 0, 0, 0, 0x0001 | 0x0002)          # HWND_TOPMOST
    threading.Timer(5.0, lambda: u32.SetWindowPos(hwnd, -2, 0, 0, 0, 0,
                                                  0x0001 | 0x0002)).start()   # NOTOPMOST
    r = wt.RECT()
    u32.GetWindowRect(hwnd, ctypes.byref(r))
    return (bool(u32.IsWindowVisible(hwnd)) and not u32.IsIconic(hwnd)
            and not _is_cloaked(hwnd) and r.left > -10000 and r.top > -10000)



def _nudge_dashboard(delay=2.5):
    """新开的窗口有时会以最小化/屏外状态起来，等它出来再拉一次。"""
    def run():
        time.sleep(delay)
        h = _find_app_window()
        if h:
            _focus(h)
    threading.Thread(target=run, daemon=True).start()


def open_dashboard(port):
    # 带 #report：打开就落在报告页（深链写在 URL 里，切页行为可预期）
    url = "http://127.0.0.1:%d/#report" % port

    # 已经开着就只提到前台，不重复开窗
    hwnd = _find_app_window()
    if hwnd and _focus(hwnd):
        return                      # 救回来了就不再开新窗

    g = load_geo()
    args_extra = ["--window-size=%d,%d" % (g["w"], g["h"])]
    if g.get("x") is not None and g.get("y") is not None:
        args_extra.append("--window-position=%d,%d" % (g["x"], g["y"]))

    # Edge/Chrome 的 app 模式：没有地址栏和标签页，任务栏图标取自页面 favicon
    for exe in (
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    ):
        if os.path.isfile(exe):
            try:
                subprocess.Popen(
                    [exe, "--app=" + url, "--no-first-run", "--no-default-browser-check"] + args_extra,
                    close_fds=True)
                _nudge_dashboard()
                return
            except Exception:
                pass
    import webbrowser
    webbrowser.open(url)
    _nudge_dashboard()


# ---------- 浏览器扩展：单文件版自己解压出来 ----------
def extension_dir():
    return os.path.join(DATA_DIR, "extension")


def ensure_extension(force=False):
    """把打包在 exe 里的 extension 解压到 %APPDATA%/Glean/extension。
    浏览器只认磁盘上的真实文件夹，所以这一步绕不过去。"""
    import shutil
    src = os.path.join(getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__))), "extension")
    if not os.path.isdir(src):
        return None
    dst = extension_dir()
    try:
        with open(os.path.join(src, "manifest.json"), encoding="utf-8") as f:
            want = json.load(f).get("version", "0")
    except Exception:
        want = "0"
    marker = os.path.join(dst, ".installed")
    got = ""
    try:
        with open(marker, encoding="utf-8") as f:
            got = f.read().strip()
    except Exception:
        pass
    if force or got != want or not os.path.isdir(dst):
        os.makedirs(dst, exist_ok=True)
        shutil.copytree(src, dst, dirs_exist_ok=True)
        with open(marker, "w", encoding="utf-8") as f:
            f.write(want)
        log("extension unpacked v%s -> %s" % (want, dst))
    return dst


def open_extension_setup():
    dst = ensure_extension(True)
    if not dst:
        return
    try:
        os.startfile(dst)
    except Exception:
        pass
    try:
        import ctypes
        ctypes.windll.user32.MessageBoxW(
            0,
            "浏览器扩展已解压到：\n%s\n\n接下来：\n"
            "1) 打开 chrome://extensions （或 Edge 的 edge://extensions）\n"
            "2) 右上角打开「开发者模式」\n"
            "3) 点「加载已解压的扩展程序」，选择上面这个文件夹\n\n"
            "装好后工具栏会出现拾穗图标，点开应显示「已连接」。\n"
            "这个文件夹不要删、不要移动。" % dst,
            "拾穗 · 安装浏览器扩展", 0x40)
    except Exception as e:
        log("msgbox failed %r" % e)


FIRST_NOTICE = {"text": ""}
SINGLETON = {"h": None}    # 单实例互斥体句柄（活着就代表本进程是唯一实例）


def show_first_notice():
    """启动完成之后再弹：放主线程前面会把服务启动卡住（实测：整个程序停在对话框上）。"""
    t = FIRST_NOTICE.get("text")
    if not t:
        return
    FIRST_NOTICE["text"] = ""
    try:
        import ctypes
        ctypes.windll.user32.MessageBoxW(0, t, "拾穗 · 首次运行", 0x40)
    except Exception as e:
        log("first notice failed: %r" % (e,))


def _browser_exes():
    """本机可用的 Chromium 系浏览器（Edge 优先：Windows 上人人都有）。"""
    out = []
    for name, path in (
        ("Edge", r"C://Program Files (x86)//Microsoft//Edge//Application//msedge.exe"),
        ("Edge", r"C://Program Files//Microsoft//Edge//Application//msedge.exe"),
        ("Chrome", r"C://Program Files//Google//Chrome//Application//chrome.exe"),
        ("Chrome", r"C://Program Files (x86)//Google//Chrome//Application//chrome.exe"),
    ):
        if os.path.isfile(path):
            out.append((name, path))
    return out


def extension_installed():
    """浏览器里是不是已经装过这个扩展（装过就不再打扰）。

    判断依据：Chromium 的 Preferences 里会留下扩展的安装路径；卸载后消失。
    只读文件，不改浏览器任何东西。
    """
    ext = extension_dir()
    if not ext:
        return False
    tail = os.path.basename(ext)          # "extension"
    roots = []
    names = ("Microsoft" + os.sep + "Edge" + os.sep + "User Data",
             "Google" + os.sep + "Chrome" + os.sep + "User Data")
    for base in (os.environ.get("LOCALAPPDATA") or "",):
        for name in names:
            roots.append(os.path.join(base, name))
    for root in roots:
        if not os.path.isdir(root):
            continue
        for prof in os.listdir(root):
            pref = os.path.join(root, prof, "Preferences")
            if not os.path.isfile(pref):
                continue
            try:
                with open(pref, encoding="utf-8", errors="ignore") as f:
                    txt = f.read()
            except Exception:
                continue
            if ext.replace("\\", "\\\\") in txt or ('"%s"' % tail) in txt and "Glean" in txt:
                return True
    return False


def open_browser_with_extension(url="https://www.douyin.com"):
    """用「带插件的浏览器窗口」打开抖音：等于临时装好了插件，但只在这个窗口有效。

    Chromium 从很早的版本起就封掉了静默安装扩展（安全策略），
    这是唯一能做到「用户什么都不用点就能开始采集」的办法。
    """
    ext = ensure_extension()
    if not ext:
        return False
    args = ["--load-extension=" + ext, "--disable-extensions-except=" + ext,
            "--no-first-run", "--no-default-browser-check"]
    for name, exe in _browser_exes():
        proc_name = os.path.basename(exe).lower()
        running = any(proc_name == p.name().lower() for p in _psutil_procs())
        # 已经开着的浏览器会忽略 --load-extension（新进程只是把网址转给老实例），
        # 这时必须用独立配置目录另起一个实例；代价是首次要在那个窗口登录一次抖音。
        extra = []
        if running:
            prof = os.path.join(DATA_DIR, "browser")
            os.makedirs(prof, exist_ok=True)
            extra = ["--user-data-dir=" + prof]
            log("%s is already running; using a dedicated profile at %s" % (name, prof))
        try:
            subprocess.Popen([exe] + args + extra + [url], close_fds=True)
            log("opened %s with extension loaded (%s)" % (name, "dedicated" if extra else "default profile"))
            return True
        except Exception as e:
            log("load-extension with %s failed: %r" % (name, e))
    return False


def _psutil_procs():
    """不用 psutil：直接枚举进程，判断「浏览器是否已经在跑」。"""
    import ctypes
    from ctypes import wintypes as wt

    class P:
        def __init__(self, name):
            self._n = name

        def name(self):
            return self._n

    out = []
    k32 = ctypes.windll.kernel32
    arr = (wt.DWORD * 2048)()
    need = wt.DWORD()
    k32.K32EnumProcesses(ctypes.byref(arr), ctypes.sizeof(arr), ctypes.byref(need))
    cnt = need.value // ctypes.sizeof(wt.DWORD)
    for i in range(cnt):
        pid = arr[i]
        h = k32.OpenProcess(0x1000, False, pid)
        if not h:
            continue
        try:
            buf = ctypes.create_unicode_buffer(260)
            sz = wt.DWORD(260)
            if k32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(sz)):
                out.append(P(os.path.basename(buf.value)))
        finally:
            k32.CloseHandle(h)
    return out


def first_run_setup(port=None):
    """第一次在这台机器上运行时调用一次：准备并尽量自动装好浏览器扩展。

    顺序：已装 → 什么都不做；没装 → 用带插件的窗口打开抖音（立即可用），
    并在看板里留一条提示，告诉用户想长期用怎么一键装。
    """
    marker = os.path.join(DATA_DIR, ".firstrun")
    if os.path.isfile(marker):
        return
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        ensure_extension()
        if not extension_installed():
            if open_browser_with_extension():
                log("first run: extension not installed, opened a browser session with it loaded")
                FIRST_NOTICE["text"] = (
                    "第一次运行，已经帮你准备好了浏览器插件。\n\n"
                    "我刚打开了一个「拾穗采集窗口」（独立配置，不影响你平时的浏览器）：\n"
                    "  在这个窗口里打开抖音网页版刷视频，就会被记录下来。\n"
                    "  第一次需要在里面登录一次抖音，之后会记住。\n\n"
                    "想把插件装进你平时用的浏览器、长期生效：\n"
                    "  托盘图标右键 →「安装浏览器扩展…」，按提示两步即可。")
        else:
            log("first run: extension already installed")
        with open(marker, "w", encoding="utf-8") as f:
            f.write(time.strftime("%Y-%m-%dT%H:%M:%S"))
    except Exception as e:
        log("first run setup failed: %r" % e)


# ---------- 抖音客户端采集（截图 + OCR） ----------
PC = {"col": None}


def pc_start(port):
    if PC["col"] is not None:
        return True
    try:
        import douyin_pc
        col = douyin_pc.Collector(port=port, verbose=True, debug=True, logger=log)
        def _run():
            try:
                col.loop(0.5)      # 位置 0.5s 一采（观看时长要准）；左下角文字内部按 1s 排程
            except Exception:
                import traceback
                log("pc loop died: " + traceback.format_exc())
        threading.Thread(target=_run, daemon=True).start()
        PC["col"] = col
        log("pc collector started")
        return True
    except Exception as e:
        log("pc collector unavailable: %r" % e)
        return False


def pc_stop():
    col = PC.get("col")
    if col is None:
        return
    col.running = False
    try:
        col.flush("exit")
    except Exception:
        pass
    PC["col"] = None
    log("pc collector stopped")


def geo_path():
    return os.path.join(DATA_DIR, "window.json")


def load_geo():
    try:
        with open(geo_path(), encoding="utf-8") as f:
            g = json.load(f)
        if g.get("w", 0) >= 900 and g.get("h", 0) >= 600:
            return g
    except Exception:
        pass
    return {"w": 1120, "h": 760, "x": None, "y": None}


def save_geo(win):
    try:
        g = {"w": int(win.width), "h": int(win.height), "x": int(win.x), "y": int(win.y)}
        with open(geo_path(), "w", encoding="utf-8") as f:
            json.dump(g, f)
    except Exception:
        pass


def run_native_window(port, ready):
    """主线程跑原生窗口；托盘在工作线程里，两者互不阻塞。"""
    g = load_geo()
    win = _webview.create_window(
        "拾穗 · 采集看板", "http://127.0.0.1:%d/" % port,
        width=g["w"], height=g["h"], x=g.get("x"), y=g.get("y"),
        min_size=(900, 560), background_color="#F6F4EE",
    )
    WIN["w"] = win

    def on_closing():
        save_geo(win)
        win.hide()          # 关窗口 = 收起，采集继续
        return False

    try:
        win.events.closing += on_closing
    except Exception:
        pass

    ready.wait(3)
    # 不传 icon：WinForms 后端会把 PNG 当 Icon 解析并抛 CLR 异常，直接终止进程。
    # 窗口/任务栏图标由 exe 自身的图标负责，已经够用。
    _webview.start()
    log("window closed")


# ---------- 浮窗（纯 Win32，本进程自建窗口） ----------
OVERLAY = {"on": True}


def overlay_state():
    """给浮窗看的状态。关掉开关或没有会话时返回 None，浮窗自己隐藏。"""
    if not OVERLAY["on"]:
        return None
    col = PC.get("col")
    if col is None:
        return None
    st = getattr(col, "last_status", "") or ""
    sess = getattr(col, "session", None)
    if sess is None:
        # 换条的那一瞬间：flush() 先把 session 清掉，二次采集（对最好的一帧重认一次）
        # 还要跑几百毫秒。这期间如果直接返回 None，浮窗会「收起 → 再弹出」，
        # 用户看到的就是「每刷一个视频闪一次」。所以把上一帧的状态沿用几秒。
        prev = OVERLAY.get("last")
        if prev and "不在前台" not in st and time.time() - OVERLAY.get("last_at", 0) < 6:
            out = dict(prev)
            out["stale"] = True
            return out
        return None
    # 浮窗显示「累积出来的最好标题」，而不是第一条帧里那个（常常是空的）
    title = (sess.best_title() or "").strip()
    if title == "(未识别标题)":
        title = ""
    author = (sess.best_author() or "").strip()
    tag = ((sess.caption.get("tags") or [None])[0] or "").strip()
    if not title:
        title = " ".join(x for x in (author, tag) if x).strip()   # 至少让用户看出是哪条
    out = {
        "watching": "不在前台" not in st,
        "title": title,
        "author": author,
        "tag": tag,
        "collab": int(sess.caption.get("collab") or 0),
        "url": sess.url or getattr(col, "_cur_url", "") or "",
        "duration": col.session.duration,
        "position": col.session.last_pos,
        "media": round(col.session.media, 1),
        "item_id": col.session.item_id,
    }
    OVERLAY["last"] = dict(out)
    OVERLAY["last_at"] = time.time()
    return out


def _close_stale_overlay_windows():
    """关掉旧版本（Edge 窗口版）留下的浮窗，别在桌面上留残骸。"""
    import ctypes
    from ctypes import wintypes as wt
    u32 = ctypes.windll.user32

    @ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
    def cb(hwnd, lp):
        n = u32.GetWindowTextLengthW(hwnd) + 1
        b = ctypes.create_unicode_buffer(n)
        u32.GetWindowTextW(hwnd, b, n)
        if b.value.startswith("拾穗 · 标记"):
            u32.PostMessageW(hwnd, 0x0010, 0, 0)      # WM_CLOSE
        return True

    try:
        u32.EnumWindows(cb, 0)
    except Exception:
        pass


def start_overlay(port):
    if os.environ.get("GLEAN_NO_OVERLAY") == "1":
        return
    try:
        _close_stale_overlay_windows()
        import overlaywin
        import douyin_pc
        server.OVERLAY["state"] = overlay_state
        # win_fn：浮窗每 150ms 问一句「抖音还开着吗」，关了/最小化/收进托盘就立刻收窗，
        # 不用等 700ms 的状态刷新攒够 4 次（以前要 2.8 秒才消失）。
        overlaywin.start(port=port, state_fn=overlay_state, logger=log,
                         win_fn=douyin_pc.window_gone)
        log("overlay started (win32)")
    except Exception as e:
        log("overlay failed: %r" % (e,))


def autostart_path():
    return r"Software\Microsoft\Windows\CurrentVersion\Run"


def autostart_enabled():
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, autostart_path()) as k:
            winreg.QueryValueEx(k, APP_NAME)
            return True
    except Exception:
        return False


def set_autostart(on, port):
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, autostart_path(), 0, winreg.KEY_SET_VALUE) as k:
            if on:
                exe = sys.executable
                if getattr(sys, "frozen", False):
                    cmd = '"%s"' % exe
                else:
                    cmd = '"%s" "%s"' % (exe, os.path.abspath(__file__))
                winreg.SetValueEx(k, APP_NAME, 0, winreg.REG_SZ, cmd)
            else:
                try:
                    winreg.DeleteValue(k, APP_NAME)
                except FileNotFoundError:
                    pass
        return True
    except Exception as e:
        log("autostart error %s" % e)
        return False


# ---------- 托盘 ----------
def make_icon():
    import branding
    return branding.draw_icon(64)


def main():
    # 必须在创建任何窗口之前声明 DPI 感知，否则浮窗尺寸会被系统按缩放折算（248×104 → 142×59）
    try:
        import ctypes
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass
    os.makedirs(DATA_DIR, exist_ok=True)
    # 无控制台运行时 stdout/stderr 为 None，任何 print/traceback 都会炸，先兜住
    if sys.stdout is None or sys.stderr is None:
        f = open(LOG_PATH, "a", encoding="utf-8", buffering=1)
        sys.stdout = sys.stdout or f
        sys.stderr = sys.stderr or f
    log("start, frozen=%s" % getattr(sys, "frozen", False))

    # 第一次在这台机器上运行：准备并尽量自动装好浏览器扩展（只做一次）
    try:
        first_run_setup()
    except Exception as e:
        log("first run skipped: %r" % (e,))

    # 单实例锁：多开会各自起采集器、各自写日志（实测 4 个实例 → 75MB 日志、重复采集）
    try:
        import ctypes
        SINGLETON["h"] = ctypes.windll.kernel32.CreateMutexW(None, False, "Local\\Glean-SingleInstance")
        if ctypes.windll.kernel32.GetLastError() == 183:      # ERROR_ALREADY_EXISTS
            log("another instance is running; focusing dashboard")
            port = already_running()
            if port:
                open_dashboard(port)
            return
    except Exception as e:
        log("singleton check failed: %r" % (e,))

    running = already_running()
    if running:
        log("already running on %d, opening dashboard" % running)
        open_dashboard(running)
        return

    threading.Thread(target=lambda: (time.sleep(2.5), show_first_notice()), daemon=True).start()

    port = free_port()
    if port is None:
        log("no free port in 8731-8740")
        try:
            import ctypes
            ctypes.windll.user32.MessageBoxW(0, "端口 8731–8740 都被占用，无法启动采集服务。", "拾穗", 0x10)
        except Exception:
            pass
        return

    # 延迟导入，方便 server.py 独立运行
    import server
    server.PORT = port
    try:
        server.init_db()
    except Exception as e:
        log("db init failed %s" % e)

    from http.server import ThreadingHTTPServer
    httpd = ThreadingHTTPServer(("127.0.0.1", port), server.Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    log("server on %d, db=%s" % (port, server.DB_PATH))

    try:
        import pystray
        from pystray import MenuItem as Item, Menu
    except Exception as e:
        log("no pystray: %s" % e)
        open_dashboard(port)
        try:
            while True:
                time.sleep(3600)
        except KeyboardInterrupt:
            return

    def on_open(icon=None, item=None):
        if WIN.get("w"):
            try:
                WIN["w"].show()
                return
            except Exception:
                pass
        open_dashboard(port)

    def on_folder(icon=None, item=None):
        try:
            os.startfile(DATA_DIR)
        except Exception:
            pass

    def on_pc_toggle(icon, item):
        if PC["col"] is None:
            if not pc_start(port):
                log("pc start failed")
        else:
            pc_stop()

    def on_autostart(icon, item):
        set_autostart(not autostart_enabled(), port)

    def on_quit(icon, item):
        log("quit")
        pc_stop()          # 退出前结算正在采的那条
        try:
            httpd.shutdown()
        except Exception:
            pass
        try:
            if WIN.get("w"):
                save_geo(WIN["w"])
                WIN["w"].destroy()
        except Exception:
            pass
        # 记下 Edge app 窗口的位置与大小，下次开在同一个地方
        try:
            hwnd = _find_app_window()
            if hwnd:
                import ctypes
                from ctypes import wintypes as wt
                r = wt.RECT()
                ctypes.windll.user32.GetWindowRect(hwnd, ctypes.byref(r))
                with open(geo_path(), "w", encoding="utf-8") as f:
                    json.dump({"w": r.right - r.left, "h": r.bottom - r.top,
                               "x": r.left, "y": r.top}, f)
        except Exception:
            pass
        icon.stop()
        if not HAVE_WEBVIEW:
            os._exit(0)

    menu = Menu(
        Item("打开看板", on_open, default=True),
        Item("打开数据文件夹", on_folder),
        Item("安装浏览器扩展…", lambda i, it: open_extension_setup()),
        Item("用带插件的浏览器打开抖音", lambda i, it: open_browser_with_extension()),
        Item("采集抖音客户端", on_pc_toggle, checked=lambda i: PC["col"] is not None),
        Item("显示标记浮窗", lambda i, it: OVERLAY.update(on=not OVERLAY["on"]),
             checked=lambda i: OVERLAY["on"]),
        Menu.SEPARATOR,
        Item("开机自动启动", on_autostart, checked=lambda i: autostart_enabled()),
        Menu.SEPARATOR,
        Item("退出", on_quit),
    )

    # 默认打开客户端采集（找不到窗口时它只是空转，不报错）
    threading.Thread(target=lambda: (time.sleep(2.0), pc_start(port)), daemon=True).start()

    icon = pystray.Icon(APP_NAME, make_icon(), "拾穗 · 采集服务 (: %d)" % port, menu)

    def warm():
        time.sleep(1.0)
        if HAVE_WEBVIEW:
            return                      # 原生窗口本来就是开着的
        # main 里已经开过一次；这里只补「启动后窗口没起来」的情况
        if not _find_app_window():
            open_dashboard(port)

    def tonight_ping():
        """22:00 提一句「今晚 N 条，各 20 秒」。只提醒一次，不追踪欠账。"""
        import urllib.request as _u
        fired = set()
        while True:
            time.sleep(90)
            try:
                now = time.localtime()
                if now.tm_hour < 22 or now.tm_min > 10:
                    continue
                key = time.strftime("%Y-%m-%d")
                if key in fired:
                    continue
                d = json.loads(_u.urlopen("http://127.0.0.1:%d/api/commits?scope=today&limit=5"
                                          % port, timeout=3).read().decode("utf-8"))
                n = len(d.get("items") or [])
                if not n:
                    fired.add(key)
                    continue
                try:
                    icon.notify("今晚 %d 条，各 20 秒。点开看板开始。" % n, "拾穗 · 兑现")
                except Exception:
                    pass
                log("tonight ping: %d items" % n)
                fired.add(key)
            except Exception as e:
                log("tonight ping failed: %r" % (e,))

    def weekly_ping():
        """周六 10:00 提一句「本周还有 N 条没兑现」，让二选一真的发生。"""
        import urllib.request as _u
        fired = set()
        while True:
            time.sleep(120)
            try:
                now = time.localtime()
                if now.tm_wday != 5 or now.tm_hour != 10 or now.tm_min > 10:
                    continue
                key = time.strftime("%Y-%m-%d")
                if key in fired:
                    continue
                d = json.loads(_u.urlopen("http://127.0.0.1:%d/api/commits?scope=week&limit=60"
                                          % port, timeout=3).read().decode("utf-8"))
                n = len(d.get("items") or [])
                fired.add(key)
                if not n:
                    continue
                try:
                    icon.notify("本周还有 %d 条没兑现，来做个决定：排期或删掉。" % n, "拾穗 · 本周兑现")
                except Exception:
                    pass
                log("weekly ping: %d items" % n)
            except Exception as e:
                log("weekly ping failed: %r" % (e,))

    def hourly_analyze():
        """每小时把还没归类的标题送去归类一次：看板不用开着，报告页的主题分布自己会更新。"""
        import urllib.request as _u
        while True:
            time.sleep(3600)
            try:
                cfg = server.ai.load_config() if hasattr(server, "ai") else {}
                if not cfg.get("api_key"):
                    log("hourly analyze: 没配模型，跳过")
                    continue
                req = _u.Request("http://127.0.0.1:%d/api/ai/analyze" % port,
                                 data=json.dumps({"limit": 0}).encode("utf-8"),
                                 headers={"Content-Type": "application/json"})
                d = json.loads(_u.urlopen(req, timeout=900).read().decode("utf-8"))
                log("hourly analyze: %s 条，调用 %s 次%s" % (
                    d.get("analyzed"), d.get("calls"),
                    ("（" + d["error"] + "）") if d.get("error") else ""))
            except Exception as e:
                log("hourly analyze failed: %r" % (e,))

    threading.Thread(target=weekly_ping, daemon=True).start()
    threading.Thread(target=tonight_ping, daemon=True).start()
    threading.Thread(target=hourly_analyze, daemon=True).start()
    threading.Thread(target=warm, daemon=True).start()
    threading.Thread(target=lambda: (time.sleep(1.5), ensure_extension(False)), daemon=True).start()

    ready = threading.Event()

    def tray_worker():
        ready.set()
        icon.run()

    threading.Thread(target=tray_worker, daemon=True).start()

    if HAVE_WEBVIEW:
        try:
            run_native_window(port, ready)   # 主线程跑窗口，阻塞到窗口销毁
            log("main window destroyed, exiting")
            return
        except Exception as e:
            log("native window failed, fallback to browser: %r" % e)

    open_dashboard(port)
    threading.Thread(target=lambda: (time.sleep(1.5), start_overlay(port)), daemon=True).start()

    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        return


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        log("fatal %r" % e)
        raise
