#!/usr/bin/env python3
"""边刷边标记的浮窗（纯 Win32，不依赖 tkinter / 浏览器窗口）。

为什么不用浏览器窗口：Edge 的 app 窗口由 msedge 进程拥有，
跨进程 SetWindowPos 会被拒（返回 0），置顶压不住全屏的抖音。
自己 CreateWindowEx 出来的窗口归本进程，置顶、无边框、不抢焦点都可靠。

四个动作，按信息价值排序：
  ★ 留下   —— 这条值得回头提炼
  ✎ 记一句 —— 顺手写一句话，比事后回忆便宜十倍
  ⏱ 打点   —— 记住当前播放位置，长视频回头能直接跳过去
  ✕ 划掉   —— 负反馈，用来纠正判定，比删记录更有信息量

拖动走 WM_NCHITTEST 返回 HTCAPTION，交给系统处理，不用自己算鼠标。
"""
import ctypes
import ctypes.wintypes as wt
import json
import os
import threading
import time
import urllib.request

APP_NAME = "Glean"
DATA_DIR = os.path.join(os.environ.get("APPDATA") or os.path.expanduser("~"), APP_NAME)
GEO_PATH = os.path.join(DATA_DIR, "overlay.json")

u32 = ctypes.windll.user32
g32 = ctypes.windll.gdi32
k32 = ctypes.windll.kernel32

# 逻辑尺寸（96dpi）。真实窗口按 dpi_scale 放大，所有坐标都要过 _s()
W, H = 204, 88            # 态 1：只放标题 + 存下 + ⋯，存在感压到最低
H_COMMIT = 216            # 态 2：一次决定（动作 2×3 / 一句话 / 期限），只有高度变、宽度不变
H_DONE = 76               # 态 3：排进之后的确认，1.4 秒后回到态 1
H_MENU = 276              # ⋯ 菜单（六项：继续看 / 只看过 / 记一句 / 复制 / 看板 / 收起）
H_NOTE = 122              # 记一句（从 ⋯ 进来）
COMMIT_ACTIONS = ["实用工具", "实用技巧", "待学习", "好物购入", "试一次", "跑通"]
COMMIT_SCOPES = [("tonight", "今晚完成"), ("weekend", "周末完成")]
# 每个动作在兑现时到底要做什么（v1.1 §03 / §05），态 3 和兑现单共用同一套说法
INTENT_LINE = {"实用工具": "记下它能干什么、什么时候用", "实用技巧": "记下这个技巧，哪天用上",
               "待学习": "记下要学的点，排进学习时间", "好物购入": "记下它值不值、要不要买",
               "试一次": "今天就找机会用一次", "跑通": "15 分钟内跑起来一次"}
MENU_TOP = 70             #菜单第一行的 y（逻辑坐标）
MENU_ROW = 32
PAD = 12                  # 8pt 栅格：12 的留白
TOPBAR = 34               # 标题 + 副标题
BTN_H = 32                # 命中区够大，鼠标不费劲
GAP = 6
RADIUS = 12                # 规范 lg：浮动卡片 12

# 两套调色板（COLORREF 是 BGR）。浮窗跟着看板的主题走，不自己拍脑袋。
# Linear DESIGN.md 的浮窗映射（COLORREF 是 BGR 字节序）：
# 画布 surface-1 #0f1011 / surface-2 #141516 / surface-3 #18191a，
# 唯一 accent lavender #5e6ad2，文字 ink #f7f8f8 与 ink-subtle #8a8f98。
PALETTE = {
    "dark": dict(bg=0x11100F, bg2=0x161514, hover=0x1A1918, press=0x1F1D1C, line=0x2A2523,
                 fg=0xF8F8F7, fg2=0x988F8A, accent=0xD26A5E, tint=0x331D1B, tint_hover=0x4A2A26,
                 warn=0x36A3E2),
    "light": dict(bg=0xFFFFFF, bg2=0xF6F6F5, hover=0xF2F0EE, press=0xE8E5E3, line=0xDAD8D6,
                  fg=0x0A0908, fg2=0x76706B, accent=0xD26A5E, tint=0xFFEEEC, tint_hover=0xFFE5E2,
                  warn=0x006AB2),
}

COL_BG = PALETTE["dark"]["bg"]        # 兼容旧引用：默认深色
COL_BG2 = 0x222417         # #172422 次级填充（按钮、输入框）
COL_HOVER = 0x2D3020       # #20302d 悬停
COL_PRESS = 0x1A1D15       # 按下
COL_LINE = 0x2C3021        # 分隔线 / 描边
COL_FG = 0xEFECF2          # 主文字
COL_FG2 = 0x9EA494         # 次文字
COL_ACCENT = 0xA8C76F      # 品牌绿
COL_ACC_TINT = 0x293012    # 品牌绿的极暗底（主操作按钮）
COL_WARN = 0x63AEDF        # 警示

BUTTONS = [
    ("save", "存下", True),        # 唯一主位：点了就必须做一次决定（v1.1 §04）
    ("more", "⋯", False),          # 次要动作全部下沉到这里
]

MENU_ITEMS = [
    ("point", "◎  下次从这里继续"),   # 打点语义升级：回看从这里接上（v1.1 §06）
    ("seen", "○  只标记看过"),        # 不绑定动作，直接归档，不计欠账
    ("note", "✎  记一句"),
    ("copy", "▤  复制标题"),
    ("open", "↗  打开看板"),
    ("hide", "▽  收起浮窗"),
]

WM_DESTROY = 0x0002
WM_PAINT = 0x000F
WM_CLOSE = 0x0010
WM_NCHITTEST = 0x0084
WM_ERASEBKGND = 0x0014
WM_CTLCOLOREDIT = 0x0133
WM_MOUSEMOVE = 0x0200
WM_LBUTTONDOWN = 0x0201
WM_MOUSELEAVE = 0x02A3
WM_APP_DONE = 0x8000 + 2
WM_APP_NOTICE = 0x8000 + 5
WM_GETTEXT = 0x000D
WM_LBUTTONUP = 0x0202
WM_KEYDOWN = 0x0100
WM_APP_TICK = 0x8001
HTCLIENT, HTCAPTION = 1, 2
GWL_EXSTYLE = -20
WS_EX_NOACTIVATE = 0x08000000
WS_EX_LAYERED = 0x00080000
LWA_ALPHA = 0x00000002
ALPHA_IDLE = 96           # 常态：内容都在，但整块压到 ~38% 通透
ALPHA_HOVER = 250         # 鼠标移上来才「显形」
GLASS_IDLE_ALPHA = 150    # 空闲时玻璃底板的自身不透明度（0-255），比内容更实一点才像块料

LRESULT = ctypes.c_ssize_t
WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)

class PAINTSTRUCT(ctypes.Structure):
    _fields_ = [("hdc", wt.HDC), ("fErase", wt.BOOL), ("rcPaint", wt.RECT),
                ("fRestore", wt.BOOL), ("fIncUpdate", wt.BOOL),
                ("rgbReserved", ctypes.c_byte * 32)]


class TRACKMOUSEEVENT(ctypes.Structure):
    _fields_ = [("cbSize", wt.DWORD), ("dwFlags", wt.DWORD),
                ("hwndTrack", wt.HWND), ("dwHoverTime", wt.DWORD)]


class WNDCLASS(ctypes.Structure):
    _fields_ = [("style", wt.UINT), ("lpfnWndProc", WNDPROC),
                ("cbClsExtra", ctypes.c_int), ("cbWndExtra", ctypes.c_int),
                ("hInstance", wt.HINSTANCE), ("hIcon", wt.HICON),
                ("hCursor", wt.HANDLE), ("hbrBackground", wt.HBRUSH),
                ("lpszMenuName", wt.LPCWSTR), ("lpszClassName", wt.LPCWSTR)]

# ctypes 默认把 LPARAM 当有符号大整数处理，不声明签名会在部分消息上抛 OverflowError
u32.DefWindowProcW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
u32.DefWindowProcW.restype = LRESULT
u32.CallWindowProcW.argtypes = [ctypes.c_void_p, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
u32.CallWindowProcW.restype = LRESULT
u32.SendMessageW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
u32.SendMessageW.restype = LRESULT
u32.SetWindowLongPtrW.argtypes = [wt.HWND, ctypes.c_int, ctypes.c_void_p]
u32.SetWindowLongPtrW.restype = ctypes.c_void_p

# 句柄类返回值必须是 c_void_p：默认 c_int 会在 64 位把 HDC/HFONT 截断，GDI 直接崩
u32.BeginPaint.argtypes = [wt.HWND, ctypes.POINTER(PAINTSTRUCT)]
u32.BeginPaint.restype = wt.HDC
u32.EndPaint.argtypes = [wt.HWND, ctypes.POINTER(PAINTSTRUCT)]
u32.GetWindowDC.argtypes = [wt.HWND]
u32.GetWindowDC.restype = wt.HDC
u32.GetClientRect.argtypes = [wt.HWND, ctypes.POINTER(wt.RECT)]
u32.GetWindowRect.argtypes = [wt.HWND, ctypes.POINTER(wt.RECT)]
u32.InvalidateRect.argtypes = [wt.HWND, ctypes.POINTER(wt.RECT), wt.BOOL]
u32.ShowWindow.argtypes = [wt.HWND, ctypes.c_int]
u32.SetWindowPos.argtypes = [wt.HWND, wt.HWND, ctypes.c_int, ctypes.c_int,
                             ctypes.c_int, ctypes.c_int, wt.UINT]
u32.SetTimer.argtypes = [wt.HWND, wt.UINT, wt.UINT, ctypes.c_void_p]
class ACCENTPOLICY(ctypes.Structure):
    _fields_ = [("AccentState", ctypes.c_int), ("AccentFlags", ctypes.c_int),
                ("GradientColor", ctypes.c_uint), ("AnimationId", ctypes.c_int)]


class WINCOMPATTRDATA(ctypes.Structure):
    _fields_ = [("Attribute", ctypes.c_int), ("Data", ctypes.c_void_p),
                ("SizeOfData", ctypes.c_size_t)]


u32.SetWindowCompositionAttribute.argtypes = [wt.HWND, ctypes.POINTER(WINCOMPATTRDATA)]
u32.SetWindowCompositionAttribute.restype = wt.BOOL
u32.SetLayeredWindowAttributes.argtypes = [wt.HWND, wt.DWORD, ctypes.c_ubyte, wt.DWORD]
u32.SetLayeredWindowAttributes.restype = wt.BOOL
u32.RedrawWindow.argtypes = [wt.HWND, ctypes.c_void_p, wt.HRGN, wt.UINT]
u32.TrackMouseEvent.argtypes = [ctypes.POINTER(TRACKMOUSEEVENT)]
u32.TrackMouseEvent.restype = wt.BOOL
u32.GetWindowLongPtrW.argtypes = [wt.HWND, ctypes.c_int]
u32.GetWindowLongPtrW.restype = ctypes.c_void_p
u32.SetForegroundWindow.argtypes = [wt.HWND]
u32.SetForegroundWindow.restype = wt.BOOL
u32.keybd_event.argtypes = [ctypes.c_ubyte, ctypes.c_ubyte, wt.DWORD, ctypes.c_void_p]
u32.DestroyWindow.argtypes = [wt.HWND]
u32.SetFocus.argtypes = [wt.HWND]
u32.GetWindowTextW.argtypes = [wt.HWND, wt.LPWSTR, ctypes.c_int]
u32.LoadCursorW.argtypes = [wt.HINSTANCE, ctypes.c_void_p]
u32.LoadCursorW.restype = wt.HANDLE
u32.RegisterClassW.argtypes = [ctypes.POINTER(WNDCLASS)]
u32.CreateWindowExW.argtypes = [
    wt.DWORD, wt.LPCWSTR, wt.LPCWSTR, wt.DWORD, ctypes.c_int, ctypes.c_int,
    ctypes.c_int, ctypes.c_int, wt.HWND, wt.HMENU, wt.HINSTANCE, ctypes.c_void_p]
u32.CreateWindowExW.restype = wt.HWND
u32.GetMessageW.argtypes = [ctypes.POINTER(wt.MSG), wt.HWND, wt.UINT, wt.UINT]
u32.TranslateMessage.argtypes = [ctypes.POINTER(wt.MSG)]
u32.DispatchMessageW.argtypes = [ctypes.POINTER(wt.MSG)]

g32.CreateSolidBrush.argtypes = [wt.DWORD]
g32.CreateSolidBrush.restype = wt.HBRUSH
g32.CreatePen.argtypes = [ctypes.c_int, ctypes.c_int, wt.DWORD]
g32.CreatePen.restype = wt.HPEN
g32.CreateFontW.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                            ctypes.c_int, wt.DWORD, wt.DWORD, wt.DWORD, wt.DWORD,
                            wt.DWORD, wt.DWORD, wt.DWORD, wt.DWORD, wt.LPCWSTR]
g32.CreateFontW.restype = wt.HFONT
g32.CreateCompatibleDC.argtypes = [wt.HDC]
g32.CreateCompatibleDC.restype = wt.HDC
g32.CreateCompatibleBitmap.argtypes = [wt.HDC, ctypes.c_int, ctypes.c_int]
g32.CreateCompatibleBitmap.restype = wt.HBITMAP
g32.BitBlt.argtypes = [wt.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                       wt.HDC, ctypes.c_int, ctypes.c_int, wt.DWORD]
g32.DeleteDC.argtypes = [wt.HDC]
g32.SelectObject.argtypes = [wt.HDC, wt.HGDIOBJ]
g32.SelectObject.restype = wt.HGDIOBJ
g32.DeleteObject.argtypes = [wt.HGDIOBJ]
g32.SetBkMode.argtypes = [wt.HDC, ctypes.c_int]
g32.SetBkColor.argtypes = [wt.HDC, wt.DWORD]
g32.SetBkColor.restype = wt.DWORD
g32.SetTextColor.argtypes = [wt.HDC, wt.DWORD]
u32.DrawTextW.argtypes = [wt.HDC, wt.LPCWSTR, ctypes.c_int, ctypes.POINTER(wt.RECT), wt.UINT]
u32.FillRect.argtypes = [wt.HDC, ctypes.POINTER(wt.RECT), wt.HBRUSH]
u32.FillRect.restype = ctypes.c_int
g32.RoundRect.argtypes = [wt.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                          ctypes.c_int, ctypes.c_int, ctypes.c_int]
g32.Rectangle.argtypes = [wt.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int]
g32.CreateRoundRectRgn.argtypes = [ctypes.c_int] * 6
g32.CreateRoundRectRgn.restype = wt.HRGN
u32.SetWindowRgn.argtypes = [wt.HWND, wt.HRGN, wt.BOOL]
u32.SetWindowRgn.restype = ctypes.c_int
g32.GetStockObject.argtypes = [ctypes.c_int]
g32.GetStockObject.restype = wt.HGDIOBJ




class Overlay:
    def __init__(self, port=8731, state_fn=None, logger=None, win_fn=None):
        self.port = port
        self.state_fn = state_fn or (lambda: None)
        # 抖音窗口的「在不在」探活：返回 "" 正常、"gone" 关了 / 收进托盘、"minimized" 最小化。
        # 单独给一个回调，是因为 _refresh 700ms 才跳一次 —— 关窗要等这么久才收，太钝了。
        self.win_fn = win_fn or (lambda: "")
        self.log = logger or (lambda m: None)
        self.hwnd = None
        self.collapsed = False
        self.visible = False
        self.hidden = False
        self.btn_rects = []
        self._proc = WNDPROC(self._wndproc)
        self._edit = None
        self._edit_proc = None
        self._old_edit_proc = None
        self._thread = None
        self.pinned_until = 0.0      # 用户动过手之后的一段时间里，别因为「抖音不在前台」把浮窗收走
        self.ai_busy = False        # 「AI 帮我写」正在起草（按钮显示进度）
        self._over = False          # 鼠标是否在浮窗上：空闲态不画按钮，靠它判断「该显形了」
        self._reveal = 0.0          # 0=只有玻璃，1=按钮完全显形
        self._rev_from = 0.0        # 本次动画的起点/终点/起始时刻（按时间算缓动）
        self._rev_to = 0.0
        self._rev_t0 = 0.0
        self._anim_on = False        # 过渡线程是否在跑
        self._ex_idle = None         # 打开输入框前的扩展样式，提交后还原
        self._fg_before = None       # 打开输入框前的前台窗口，提交后还回去
        self._edit_brush = None      # EDIT 的底色刷子（WM_CTLCOLOREDIT 返回）
        self._edit_ph = None         # 正在显示的灰色占位文字（一敲字就清掉）
        self.theme = "dark"          # 实际生效的浅/深（auto 会解析成其中一个）
        self.theme_pref = "auto"     # 看板里的选择：auto / light / dark
        self.pal = dict(PALETTE["dark"])
        self._theme_at = 0.0
        self.notice = ("", 0.0)      # 临时一行提示（正在归纳… / ✓ 已归纳）
        self.menu_open = False
        self.commit_open = False
        self.commit_rects = []
        self.commit_done = False
        self.commit_intent = "实用工具"
        self.commit_scope = "tonight"
        self._edit_mode = "note"
        self.hover = -2              # -1=关闭，0..3=动作，10..13=菜单行，-2=没有
        self.press = -2
        self._tracking = False

    # ---------- 窗口过程 ----------
    def _wndproc(self, hwnd, msg, wp, lp):
        if msg == WM_PAINT:
            self._paint(hwnd)
            return 0
        if msg == WM_ERASEBKGND:
            hdc = wp
            rr = wt.RECT()
            u32.GetClientRect(hwnd, ctypes.byref(rr))
            self._fill(hdc, rr, self.pal["bg"])
            return 1
        if msg == WM_CTLCOLOREDIT:
            hdc = wp
            # 占位文字用次文字色，真输入用主文字色
            g32.SetTextColor(hdc, self.pal["fg2"] if self._ph_showing() else self.pal["fg"])
            g32.SetBkColor(hdc, self.pal["bg2"])
            if not self._edit_brush:
                self._edit_brush = g32.CreateSolidBrush(self.pal["bg2"])
            return self._edit_brush
        if msg == WM_NCHITTEST:
            x = ctypes.c_short(lp & 0xFFFF).value
            y = ctypes.c_short((lp >> 16) & 0xFFFF).value
            r = wt.RECT()
            u32.GetWindowRect(hwnd, ctypes.byref(r))
            cx, cy = x - r.left, y - r.top
            # 右上角 ✕ 必须返回 HTCLIENT：整条标题栏返回 HTCAPTION 的话，
            # 系统会把这一下当成拖拽吃掉，WM_LBUTTONUP 永远到不了窗口过程 —— 这就是「叉点不动」
            # 顶上那条默认当标题栏用于拖动；但落在这条里的按钮（✕、‹ 返回）必须先判可点，
            # 否则系统会把这一下当拖拽吃掉，WM_LBUTTONUP 永远到不了窗口过程
            if self._close_hit(cx, cy) or self._hit_index(cx, cy) != -2:
                return HTCLIENT
            return HTCAPTION if cy < self._s(TOPBAR) else HTCLIENT
        if msg == WM_MOUSEMOVE:
            self._on_move(lp)
            return 0
        if msg == WM_MOUSELEAVE:
            # 只标记追踪结束，**不改 _over**：分层窗口 + 圆角 region 下这条消息会误报，
            # 一改就会和 40ms 的光标轮询打架，过渡来回翻（表现为抖动）。交给轮询判。
            self._tracking = False
            return 0
            u32.InvalidateRect(hwnd, None, True)
            return 0
        if msg == WM_LBUTTONDOWN:
            self.press = self.hover
            u32.InvalidateRect(hwnd, None, True)
            return 0
        if msg == WM_LBUTTONUP:
            self.press = -2
            self._click(lp)                 # 坐标在 lParam（wParam 是 MK_* 标志位）
            return 0
        if msg == WM_CLOSE:
            self.hidden = True
            u32.ShowWindow(hwnd, 0)
            return 0
        if msg == WM_DESTROY:
            u32.PostQuitMessage(0)
            return 0
        if msg == WM_APP_DONE:
            if self.commit_done:
                self._close_commit()
            return 0
        if msg == WM_APP_NOTICE:
            u32.InvalidateRect(hwnd, None, True)      # 后台线程算完，让界面重画
            return 0
        if msg == WM_APP_TICK:
            self._refresh()
            return 0
        return u32.DefWindowProcW(hwnd, msg, wp, lp)

    # ---------- 绘制 ----------
    def _font(self, h, size, bold=False):
        px = max(9, int(round(size * getattr(self, "dpi_scale", 1.0))))
        return g32.CreateFontW(-px, 0, 0, 0, 600 if bold else 400, 0, 0, 0, 134, 0, 0, 0, 0,
                               "Microsoft YaHei")

    @staticmethod
    def _blend(a, b, t):
        """两个 BGR 颜色按 t 插值：t=0 全是 a，t=1 全是 b。按钮淡入用。"""
        out = 0
        for i in range(3):
            ca, cb = (a >> (8 * i)) & 0xFF, (b >> (8 * i)) & 0xFF
            out |= int(ca + (cb - ca) * t) << (8 * i)
        return out

    @staticmethod
    def _mix(color, delta):
        """BGR 颜色整体提亮/压暗（delta 为负则压暗）。做玻璃高光和内阴影用。"""
        b = max(0, min(255, (color & 0xFF) + delta))
        g = max(0, min(255, ((color >> 8) & 0xFF) + delta))
        r = max(0, min(255, ((color >> 16) & 0xFF) + delta))
        return (b | (g << 8) | (r << 16))

    def _grad_fill(self, hdc, r, top, bottom):
        """竖向双色渐变：玻璃要有厚薄感，纯色填出来是块塑料。"""
        try:
            class TRIVERTEX(ctypes.Structure):
                _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long),
                            ("Red", ctypes.c_ushort), ("Green", ctypes.c_ushort),
                            ("Blue", ctypes.c_ushort), ("Alpha", ctypes.c_ushort)]

            class GRADIENT_RECT(ctypes.Structure):
                _fields_ = [("UpperLeft", ctypes.c_ulong), ("LowerRight", ctypes.c_ulong)]

            def vert(c):
                return (c & 0xFF) << 8, ((c >> 8) & 0xFF) << 8, ((c >> 16) & 0xFF) << 8, 0xFF00

            b, g, rr, a = vert(top)
            b2, g2, r2, a2 = vert(bottom)
            vs = (TRIVERTEX * 2)()
            vs[0].x, vs[0].y = 0, 0
            vs[0].Red, vs[0].Green, vs[0].Blue, vs[0].Alpha = rr, g, b, a
            vs[1].x, vs[1].y = r.right, r.bottom
            vs[1].Red, vs[1].Green, vs[1].Blue, vs[1].Alpha = r2, g2, b2, a2
            gr = GRADIENT_RECT(0, 1)
            ok = g32.GradientFill(hdc, ctypes.byref(vs), 2, ctypes.byref(gr), 1, 1)
            if not ok:
                self._fill(hdc, r, top, radius=0)
        except Exception:
            self._fill(hdc, r, top, radius=0)

    def _fill(self, hdc, rect, color, radius=0):
        brush = g32.CreateSolidBrush(color)
        if radius:
            pen = g32.CreatePen(0, 1, color)
            g32.SelectObject(hdc, brush)
            g32.SelectObject(hdc, pen)
            g32.RoundRect(hdc, rect.left, rect.top, rect.right, rect.bottom, radius, radius)
            g32.DeleteObject(pen)
        else:
            u32.FillRect(hdc, ctypes.byref(rect), brush)
        g32.DeleteObject(brush)

    def _text(self, hdc, s, rect, color, size=12, bold=False, align=0x00000000):
        g32.SetBkMode(hdc, 1)
        g32.SetTextColor(hdc, color)
        f = self._font(hdc, size, bold)
        old = g32.SelectObject(hdc, f)
        # 0x0020=DT_SINGLELINE；不能再带 0x0008(DT_BOTTOM)，否则 DT_VCENTER 失效、文字贴边
        u32.DrawTextW(hdc, s, -1, ctypes.byref(rect), align | 0x0020)
        g32.SelectObject(hdc, old)
        g32.DeleteObject(f)

    def _s(self, v):
        """逻辑坐标 -> 物理像素。窗口按 dpi 放大后，所有几何/圆角都要过这里，否则会错位。"""
        return int(round(v * self.dpi_scale))

    def _paint_bar(self, hdc, r, S, pad, st, faint=False):
        """底部进度条：3px，圆头，知道自己看到哪儿了。两条绘制路径共用。

        faint=True 是空闲玻璃态：只用比底色深一点的一条，不画品牌色——
        这一条是「这里有块玻璃」的唯一线索，不能完全没有，也不能抢眼。
        """
        pal = self.pal
        try:
            frac = max(0.0, min(1.0, float(st.get("position") or 0) / float(st.get("duration") or 0)))
        except Exception:
            frac = 0.0
        bar_y = r.bottom - (S(8) if faint else S(12))
        bar = wt.RECT(pad, bar_y, r.right - pad, bar_y + S(2 if faint else 3))
        self._fill(hdc, bar, self._mix(pal["bg"], 12 if self.theme == "dark" else -12), radius=S(2))
        if frac > 0.01 and not faint:
            self._fill(hdc, wt.RECT(bar.left, bar.top,
                                    bar.left + max(S(3), int((bar.right - bar.left) * frac)),
                                    bar.bottom), pal["accent"], radius=S(2))
        elif frac > 0.01:
            self._fill(hdc, wt.RECT(bar.left, bar.top,
                                    bar.left + max(S(3), int((bar.right - bar.left) * frac)),
                                    bar.bottom),
                       self._mix(pal["bg"], 34 if self.theme == "dark" else -28), radius=S(2))

    def _text_glass_edge(self, hdc, r, S):
        """玻璃厚度：上沿一条亮线、下沿一条暗线，2px，不抢内容。"""
        pal = self.pal
        hi = self._mix(pal["bg"], 26 if self.theme == "dark" else 12)
        self._fill(hdc, wt.RECT(S(14), S(1), r.right - S(14), S(2)), hi, radius=0)
        lo = self._mix(pal["bg"], -10 if self.theme == "dark" else -14)
        self._fill(hdc, wt.RECT(S(14), r.bottom - S(2), r.right - S(14), r.bottom - S(1)), lo, radius=0)

    def _paint_commit(self, hdc, r, S, pad):
        """态 2：一次决定。态 3：排进之后的确认（一句话，不啰嗦）。"""
        pal = self.pal
        self.commit_rects = []

        if self.commit_done:
            scope = "今晚 22:00" if self.commit_scope == "tonight" else "周末 10:00"
            self._text(hdc, "已排进" + scope, wt.RECT(pad, S(6), r.right - S(28), S(26)),
                       pal["fg"], 11.5, True, 0x00000000 | 0x8000)
            self._text(hdc, "%s · %s" % (self.commit_intent, INTENT_LINE.get(self.commit_intent, "")),
                       wt.RECT(pad, S(28), r.right - pad, S(46)),
                       pal["fg2"], 9.5, False, 0x00000000 | 0x8000)
            self._text(hdc, "到点我叫你", wt.RECT(pad, S(48), r.right - pad, S(64)),
                       pal["accent"], 10, False, 0x00000000)
            cr = self._close_rect(r.right)
            self._text(hdc, "✕", wt.RECT(cr.left, cr.top, cr.right, cr.bottom),
                       pal["fg2"], 10, False, 0x00000001 | 0x00000004)
            return

        # 顶栏：‹ 返回 + ✕（两个出口都要能点，靠 WM_NCHITTEST 放行）
        back = wt.RECT(pad, S(4), pad + S(52), S(28))
        if self.hover == 99:
            self._fill(hdc, back, pal["hover"], radius=S(8))
        self._text(hdc, "‹ 返回", wt.RECT(back.left + S(6), back.top, back.right, back.bottom),
                   pal["fg"] if self.hover == 99 else pal["fg2"], 10.5, False,
                   0x00000001 | 0x00000004)
        self.commit_rects.append((99, back))
        cr = self._close_rect(r.right)
        if self.hover == -1:
            self._fill(hdc, wt.RECT(cr.left - S(2), cr.top - S(2), cr.right + S(2), cr.bottom + S(2)),
                       pal["hover"], radius=S(8))
        self._text(hdc, "✕", wt.RECT(cr.left, cr.top, cr.right, cr.bottom),
                   pal["fg"] if self.hover == -1 else pal["fg2"], 10, False,
                   0x00000001 | 0x00000004)

        # 问题 + 「AI 帮我写」：问题短一句就够，右边给按钮留干净的间距
        self._text(hdc, "用它做什么？", wt.RECT(pad, S(30), r.right - pad - S(72), S(46)),
                   pal["fg"], 11, True, 0x00000000 | 0x8000)
        ai = wt.RECT(r.right - pad - S(64), S(29), r.right - pad, S(47))
        self._fill(hdc, ai, pal["tint_hover"] if self.hover == 40 else pal["tint"], radius=S(7))
        self._stroke(hdc, ai, pal["accent"], radius=S(7))
        self._text(hdc, "起草中…" if self.ai_busy else "AI 帮我写",
                   wt.RECT(ai.left, ai.top, ai.right, ai.bottom),
                   pal["accent"], 9.5, False, 0x00000001 | 0x00000004)
        self.commit_rects.append((40, ai))

        # 四个动作排成 2×2：挤在一行的四个字读起来像标签墙，也不好点
        gap = S(GAP)
        bw2 = (r.right - pad * 2 - gap) // 2
        for i, act in enumerate(COMMIT_ACTIONS):
            col, row = i % 2, i // 2
            x0 = pad + col * (bw2 + gap)
            top = S(50) + row * S(29)
            br = wt.RECT(x0, top, x0 + bw2, top + S(26))
            on = (act == self.commit_intent)
            bg = pal["tint_hover"] if on and self.hover == 20 + i else (
                pal["tint"] if on else (pal["press"] if self.hover == 20 + i else pal["hover"]))
            fg = pal["accent"] if on else pal["fg"]
            self._fill(hdc, br, bg, radius=S(7))
            self._stroke(hdc, br, pal["accent"] if on else pal["line"], radius=S(7))
            self._text(hdc, act, wt.RECT(br.left, br.top, br.right, br.bottom), fg, 10.5,
                       on, 0x00000001 | 0x00000004)
            self.commit_rects.append((20 + i, br))

        # 一句话：整宽，空着时才画占位
        field = wt.RECT(pad, S(141), r.right - pad, S(167))
        self._fill(hdc, field, pal["bg2"], radius=S(7))
        self._stroke(hdc, field, pal["accent"] if self._edit else pal["line"], radius=S(7))
        if not self._edit:
            self._text(hdc, "备注",
                       wt.RECT(field.left + S(8), field.top, field.right - S(6), field.bottom),
                       pal["fg2"], 9.5, False, 0x00000004)

        # 期限 = 提交
        for i, (scope, label) in enumerate(COMMIT_SCOPES):
            x0 = pad + i * (bw2 + gap)
            br = wt.RECT(x0, S(181), x0 + bw2, S(207))
            on = (self.commit_scope == scope)
            bg = pal["tint_hover"] if on and self.hover == 30 + i else (
                pal["tint"] if on else (pal["press"] if self.hover == 30 + i else pal["hover"]))
            fg = pal["accent"] if on else pal["fg"]
            self._fill(hdc, br, bg, radius=S(7))
            self._stroke(hdc, br, pal["accent"] if on else pal["line"], radius=S(7))
            self._text(hdc, label, wt.RECT(br.left, br.top, br.right, br.bottom), fg, 10.5, False,
                       0x00000001 | 0x00000004)
            self.commit_rects.append((30 + i, br))


    def _stroke(self, hdc, rect, color, radius=0, width=1):
        """只描边不填充：按钮和高光用，避免再套一层底色。"""
        pen = g32.CreatePen(0, max(1, width), color)
        brush = g32.GetStockObject(5)                 # NULL_BRUSH
        old_pen = g32.SelectObject(hdc, pen)
        old_br = g32.SelectObject(hdc, brush)
        if radius:
            g32.RoundRect(hdc, rect.left, rect.top, rect.right, rect.bottom, radius, radius)
        else:
            g32.Rectangle(hdc, rect.left, rect.top, rect.right, rect.bottom)
        g32.SelectObject(hdc, old_pen)
        g32.SelectObject(hdc, old_br)
        g32.DeleteObject(pen)

    def _paint(self, hwnd):
        """双缓冲：先画到内存位图，最后一次 BitBlt 贴上去。

        原来直接画到窗口 DC，换标题/首次显示时会看到「先擦成一块底色、再出现文字」
        的一帧 —— 这就是「每刷一个视频闪一下」的来源。
        """
        ps = PAINTSTRUCT()
        hdc = u32.BeginPaint(hwnd, ctypes.byref(ps))
        r = wt.RECT()
        u32.GetClientRect(hwnd, ctypes.byref(r))
        W, H = max(1, r.right), max(1, r.bottom)
        mem = bmp = None
        old_obj = None
        try:
            mem = g32.CreateCompatibleDC(hdc)
            bmp = g32.CreateCompatibleBitmap(hdc, W, H)
            if mem and bmp:
                old_obj = g32.SelectObject(mem, bmp)
                self._paint_into(mem, hwnd, r)
                g32.BitBlt(hdc, 0, 0, W, H, mem, 0, 0, 0x00CC0020)
            else:
                self._paint_into(hdc, hwnd, r)
        finally:
            if mem and old_obj:
                g32.SelectObject(mem, old_obj)
            if bmp:
                g32.DeleteObject(bmp)
            if mem:
                g32.DeleteDC(mem)
            u32.EndPaint(hwnd, ctypes.byref(ps))

    def _paint_into(self, hdc, hwnd, r):
        S = self._s
        pad = S(PAD)
        editing = self._edit is not None
        st = self.state_fn() or {}

        # ---- 底板：一块「液态玻璃」----
        # 低不透明度的亚克力已经把背景糊开了，这里再叠三样东西让它像块玻璃：
        #   1) 很薄的染色层（深色主题偏暖黑、浅色偏白）
        #   2) 顶部一道从亮到透明的内高光（模拟光线在玻璃边缘的折射）
        #   3) 1px 描边：上亮下暗，等于给玻璃描了一圈厚度
        pal = self.pal
        # 圆角由窗口 region 裁，所以这里可以放心铺满整块矩形再描边
        dark = self.theme == "dark"
        self._grad_fill(hdc, r,
                        self._mix(pal["bg"], 26 if dark else 14),
                        self._mix(pal["bg"], -14 if dark else -8))
        self._stroke(hdc, wt.RECT(0, 0, r.right - 1, r.bottom - 1),
                     self._mix(pal["line"], 14 if dark else -4), radius=S(RADIUS))
        self._text_glass_edge(hdc, r, S)

        # ---- 标题区：一行标题 + 一行副标题（作者 · 进度） ----
        title = st.get("title") or "未在播放"
        self._text(hdc, title, wt.RECT(pad, S(8), r.right - S(30), S(24)),
                   pal["fg"], 12.5, True, 0x00000000 | 0x8000)

        flash = self._flash > time.time()
        notice = self.notice[0] if time.time() < self.notice[1] else ""
        if notice:
            self._text(hdc, notice, wt.RECT(pad, S(24), r.right - S(30), S(37)),
                       pal["accent"], 10.5, False, 0x00000000 | 0x8000)
        elif flash:
            self._text(hdc, "✓ 已记下", wt.RECT(pad, S(24), r.right - S(30), S(37)),
                       pal["accent"], 9.5, False, 0x00000000)
        else:
            bits = []
            if st.get("author"):
                a = str(st["author"]).strip()
                bits.append(a if a.startswith("@") else "@" + a)
            if st.get("collab"):
                bits.append("%d人共创" % int(st["collab"]))
            try:
                pos, dur = float(st.get("position") or 0), float(st.get("duration") or 0)
                if dur > 0:
                    bits.append("%d:%02d / %d:%02d" % (pos // 60, pos % 60, dur // 60, dur % 60))
            except Exception:
                pass
            self._text(hdc, "  ·  ".join(bits) if bits else " ",
                       wt.RECT(pad, S(24), r.right - S(30), S(37)),
                       pal["fg2"], 10.5, False, 0x00000000 | 0x8000)

        # ---- 关闭：22×22 圆形热区，悬停才有底色 ----
        cr = self._close_rect(r.right)
        if self.hover == -1:
            self._fill(hdc, wt.RECT(cr.left - S(2), cr.top - S(2), cr.right + S(2), cr.bottom + S(2)),
                       pal["hover"], radius=S(8))
        self._text(hdc, "✕", wt.RECT(cr.left, cr.top, cr.right, cr.bottom),
                   pal["fg"] if self.hover == -1 else pal["fg2"], 10, False,
                   0x00000001 | 0x00000004)

        # ---- 输入框：编辑器只画内圈，外圈描边归我们 ----
        # 只在态 1 的「记一句」里画；态 2 有它自己的输入框，两个都画就会出现两个框
        if editing and not self.commit_open:
            field = wt.RECT(pad, S(40), r.right - pad, S(70))
            self._fill(hdc, field, pal["bg2"], radius=S(8))
            self._stroke(hdc, field, pal["accent"], radius=S(8))

        self.btn_rects = []

        # ---- 态 2 / 态 3：存下之后的「一次决定」，盖住主按钮区 ----
        if self.commit_open:
            # 先盖掉主界面的标题/副标题，否则「‹ 返回」会和标题叠在一起
            self._fill(hdc, wt.RECT(0, 0, r.right, S(38)), pal["bg"])
            self._paint_commit(hdc, r, S, pad)
            # 决定页和确认页不画进度条：这里要的是「做决定」，不是「看进度」
            return

        gap = S(GAP)
        n = max(1, len(BUTTONS))
        # 主按钮吃满剩余宽度，「⋯」只占一个图标位——两个等宽的按钮会让主次分不清
        if n == 2 and BUTTONS[-1][0] == "more":
            widths = [max(S(40), r.right - pad * 2 - gap - S(34)), S(34)]
        else:
            bw = (r.right - pad * 2 - gap * (n - 1)) // n
            widths = [bw] * n
        top = S(76) if editing else S(40)
        bot = top + S(BTN_H)
        x_cursor = pad
        for i, (kind, label, primary) in enumerate(BUTTONS):
            br = wt.RECT(x_cursor, top, x_cursor + widths[i], bot)
            x_cursor += widths[i] + gap
            if primary:
                bg = pal["tint"] if self.hover != i else pal["tint_hover"]
                fg = pal["accent"]
            else:
                # 次级按钮：细描边 + 透明底（Linear 的 outline 按钮）
                bg = pal["bg"] if self.hover != i else pal["hover"]
                fg = (pal["fg"] if self.hover == i else pal["fg2"])
            if self.press == i and self.hover == i:
                bg = pal["press"]
            if kind == "more" and self.menu_open:
                bg = pal["press"]
            self._fill(hdc, br, bg, radius=S(8))
            if not primary:
                self._stroke(hdc, br, pal["line"], radius=S(8))
            self._text(hdc, label, wt.RECT(br.left, br.top, br.right, br.bottom),
                       fg, 11, False, 0x00000001 | 0x00000004 | 0x8000)
            self.btn_rects.append((kind, br))

        # ---- 二级菜单：破坏性动作收在这里，不占主面板 ----
        if self.menu_open:
            sep_y = S(MENU_TOP) - S(6)
            self._fill(hdc, wt.RECT(pad, sep_y, r.right - pad, sep_y + max(1, S(1))), pal["line"])
            for i, (kind, label) in enumerate(MENU_ITEMS):
                y0 = S(MENU_TOP) + i * S(MENU_ROW)
                rr = wt.RECT(pad, y0, r.right - pad, y0 + S(MENU_ROW))
                if self.hover == 10 + i:
                    self._fill(hdc, rr, pal["hover"], radius=S(8))
                fg = pal["fg2"] if kind == "drop" else pal["fg"]
                self._text(hdc, label, wt.RECT(rr.left + S(10), rr.top, rr.right - S(8), rr.bottom),
                           fg, 11, False, 0x00000004)

        self._paint_bar(hdc, r, S, pad, st)

    # ---------- 交互 ----------
    def _close_rect(self, client_w):
        """右上角 ✕ 的点击区域，与绘制用同一份几何。"""
        S = self._s
        return wt.RECT(client_w - S(28), S(7), client_w - S(8), S(26))

    def _close_hit(self, cx, cy):
        r = wt.RECT()
        u32.GetClientRect(self.hwnd, ctypes.byref(r))
        b = self._close_rect(r.right)
        return b.left <= cx <= b.right and b.top <= cy <= b.bottom

    def _hit_index(self, cx, cy):
        if self._close_hit(cx, cy):
            return -1
        for i, (kind, br) in enumerate(self.btn_rects):
            if br.left <= cx <= br.right and br.top <= cy <= br.bottom:
                return i
        for idx, br in getattr(self, "commit_rects", []):
            if br.left <= cx <= br.right and br.top <= cy <= br.bottom:
                return idx
        if self.menu_open:
            for i in range(len(MENU_ITEMS)):
                y0 = self._s(MENU_TOP) + i * self._s(MENU_ROW)
                if self._s(PAD) <= cx <= self._s(W) - self._s(PAD) \
                        and y0 <= cy <= y0 + self._s(MENU_ROW):
                    return 10 + i
        return -2

    def _on_move(self, lp):
        cx = ctypes.c_short(lp & 0xFFFF).value
        cy = ctypes.c_short((lp >> 16) & 0xFFFF).value
        if not self._tracking:                       # 才能收到 WM_MOUSELEAVE
            tme = TRACKMOUSEEVENT()
            tme.cbSize = ctypes.sizeof(TRACKMOUSEEVENT)
            tme.dwFlags = 2                          # TME_LEAVE
            tme.hwndTrack = self.hwnd
            try:
                u32.TrackMouseEvent(ctypes.byref(tme))
                self._tracking = True
            except Exception:
                pass
        h = self._hit_index(cx, cy)
        if not self._over:
            # 空闲态的玻璃上没有按钮，靠这一个标志才知道鼠标进来了 ——
            # 否则 hover 一直是 -2，永远不会「显形」
            self._over = True
            self._apply_alpha()
            u32.InvalidateRect(self.hwnd, None, False)
        if h != self.hover:
            self.hover = h
            self._apply_alpha()
            u32.InvalidateRect(self.hwnd, None, False)

    def _system_theme(self):
        """auto：跟 Windows 的「应用模式」。读不到就当深色（浮窗压视频，深色更稳）。"""
        try:
            import winreg
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                                r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize") as k:
                v, _ = winreg.QueryValueEx(k, "AppsUseLightTheme")
                return "light" if v else "dark"
        except Exception:
            return "dark"

    def _set_theme(self, pref):
        self.theme_pref = pref or "auto"
        eff = self._system_theme() if self.theme_pref == "auto" else self.theme_pref
        if eff == self.theme:
            return False
        self.theme = eff
        self.pal = dict(PALETTE[eff])
        self._edit_brush = None                  # 旧刷子作废，下次 CTLCOLOR 重建
        if self._edit:
            u32.InvalidateRect(self._edit, None, False)
        u32.InvalidateRect(self.hwnd, None, False)
        return True

    def _sync_theme(self):
        """每 2.5 秒问一次后端：看板里换了主题，浮窗要跟着换。"""
        if time.time() - self._theme_at < 2.5:
            return
        self._theme_at = time.time()
        try:
            with urllib.request.urlopen("http://127.0.0.1:%d/api/theme" % self.port,
                                        timeout=0.4) as r:
                pref = (json.loads(r.read().decode("utf-8")) or {}).get("theme") or "auto"
        except Exception:
            return
        if pref != self.theme_pref:
            self._set_theme(pref)
        elif pref == "auto":
            self._set_theme(pref)                # 系统切换浅/深也能跟上

    def _acrylic(self):
        """给整窗加上「亚克力」背景模糊：这是「液态玻璃」的底子。

        Win32 没有公开的模糊 API，SetWindowCompositionAttribute 是 DWM 里那条
        未公开的口子（Win10 1803+ / Win11 都在用）。它只糊窗口**背后**的东西，
        再叠一层极淡染色；我们的圆角裁剪依然生效，所以边缘还是圆的。
        失败（老系统 / 被策略禁掉）就静默降级成纯半透明，不影响使用。
        """
        try:
            tint = 0x33000000 if self.theme == "dark" else 0x33FFFFFF
            # GradientColor 是 ABGR：透明度和色调都由它决定
            policy = ACCENTPOLICY(4, 0, tint, 0)                 # 4 = ACRYLICBLURBEHIND
            data = WINCOMPATTRDATA(19, ctypes.cast(ctypes.byref(policy), ctypes.c_void_p),
                                   ctypes.sizeof(policy))
            ok = u32.SetWindowCompositionAttribute(self.hwnd, ctypes.byref(data))
            self._acrylic_ok = bool(ok)
        except Exception as e:
            self._acrylic_ok = False
            self.log("acrylic failed: %r" % (e,))

    def _apply_alpha(self):
        """整窗不透明度：平时淡淡一层，鼠标进来或展开菜单才实。"""
        # 过渡动画进行中就让动画独占 alpha，否则 _refresh 每 700ms 这一下
        # 会把值先顶到 250，动画再往回带，看起来就是一跳一降的抖动
        if (not (self.menu_open or self.commit_open or self._edit is not None)
                and abs(self._reveal - (1.0 if self._over else 0.0)) > 0.02):
            return
        busy = (self._over or self.menu_open or self.commit_open or (self._edit is not None)
                or time.time() < self.notice[1] or self._flash > time.time())
        a = ALPHA_HOVER if busy else ALPHA_IDLE
        if getattr(self, "_alpha", None) == a:
            return
        self._alpha = a
        try:
            if not u32.SetLayeredWindowAttributes(self.hwnd, 0, a, LWA_ALPHA):
                err = k32.GetLastError()
                if err and err != 5:                 # 5=拒绝访问，某些全屏独占时会短暂出现
                    self.log("alpha failed: err=%d alpha=%d" % (err, a))
        except Exception as e:
            self.log("alpha failed: %r" % (e,))

    def _set_notice(self, text, secs=6.0):
        self.notice = (text or "", time.time() + secs)
        u32.InvalidateRect(self.hwnd, None, False)

    def _pin(self, secs=15.0):
        """用户刚动过手：这段时间里即使抖音失焦也保持显示。"""
        self.pinned_until = time.time() + secs

    def _click(self, lp):
        # WM_LBUTTONUP 的 lParam 已经是客户区坐标，不能再减窗口原点
        cx = ctypes.c_short(lp & 0xFFFF).value
        cy = ctypes.c_short((lp >> 16) & 0xFFFF).value
        self._pin()
        idx = self._hit_index(cx, cy)
        if idx == -1:                                     # 右上角：收起
            if self._edit:
                self._note_commit()
            self.hidden = True
            self.pinned_until = 0.0
            u32.ShowWindow(self.hwnd, 0)
            self._save_geo()
            return
        if 0 <= idx < len(self.btn_rects):
            kind = self.btn_rects[idx][0]
            if kind == "save":
                self._close_menu()
                # 没有可存的这条就别开态 2：否则用户做完决定才发现存不上（比不让存更糟）
                st0 = self.state_fn() or {}
                if not (st0.get("title") or "").strip():
                    self._set_notice("还没认出这条，等它读出来再存", 4)
                    return
                self._open_commit()
            elif kind == "summarize":
                self._close_menu()
                self._summarize()
            elif kind == "note":
                self._close_menu()
                self._open_note()
            elif kind == "more":
                self._toggle_menu()
            else:
                self._mark(kind)
            return
        if idx == 99:                     # 承诺面板左上角「‹ 返回」
            self._close_commit()
            return
        if 20 <= idx <= 25:               # 态 2 的六个动作
            self.commit_intent = COMMIT_ACTIONS[idx - 20]
            u32.InvalidateRect(self.hwnd, None, False)
            return
        if idx == 40:                     # 态 2 的「AI 帮我写」
            self._ai_draft()
            return
        if 30 <= idx <= 31:               # 期限 = 提交（选期限就是做决定的那一刻）
            self.commit_scope = COMMIT_SCOPES[idx - 30][0]
            self._commit_submit()
            return
        if idx >= 10:                     # ⋯ 菜单
            kind = MENU_ITEMS[idx - 10][0]
            self._close_menu()
            if kind == "note":
                self._open_note()
            elif kind == "seen":
                self._mark_seen()
            elif kind == "copy":
                self._copy_title()
            elif kind == "open":
                self._open_dashboard()
            elif kind == "hide":
                self.hidden = True
                self.pinned_until = 0.0
                u32.ShowWindow(self.hwnd, 0)
                self._save_geo()
            else:
                self._mark(kind)

    def _mark_seen(self):
        """只标记看过：直接归档，不绑动作、不排期，因此不进兑现单、不计欠账（v1.1 §03）。"""
        st = self.state_fn() or {}
        if not st.get("title"):
            return
        body = {"title": st.get("title"), "author": st.get("author"),
                "item_id": st.get("item_id"), "duration": st.get("duration"),
                "position": st.get("position"), "media": st.get("media"),
                "intent": "只看过", "note": "", "scope": "none"}
        try:
            req = urllib.request.Request(
                "http://127.0.0.1:%d/api/commit" % self.port,
                data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
                headers={"Content-Type": "application/json"})
            urllib.request.urlopen(req, timeout=3).read()
            self._set_notice("记下了：看过，不欠账", 4)
        except Exception as e:
            self.log("seen failed: %r" % (e,))
            self._set_notice("没记上，服务没响应", 4)

    def _open_commit(self):
        """态 2：存下之后必须做一次决定——用它做什么、什么时候、那句话是什么。"""
        if self.commit_open:
            return
        if self._edit:
            self._close_note()
        self.menu_open = False
        self.commit_open = True
        self.commit_done = False
        # 快照：存下的对象是「按下存下那一刻在看的那条」，不是「提交时正在播的那条」
        self.commit_snap = dict(self.state_fn() or {})
        self._resize(H_COMMIT)
        self._apply_alpha()
        self._open_field(141, 167, "commit", "一句话：它解决了什么…")
        u32.InvalidateRect(self.hwnd, None, False)


    def _close_commit(self):
        if not self.commit_open:
            return
        if self._edit:
            u32.DestroyWindow(self._edit)
            self._edit = None
        self.commit_open = False
        self.commit_done = False
        self._edit_mode = "note"
        self._release_keyboard()
        self._apply_alpha()
        self._resize(H)
        u32.InvalidateRect(self.hwnd, None, False)

    def _commit_submit(self):
        if not self.commit_open or self.commit_done:
            return
        st = dict(getattr(self, "commit_snap", None) or (self.state_fn() or {}))
        note = ""
        if self._edit:
            n = u32.GetWindowTextLengthW(self._edit) + 1
            buf = ctypes.create_unicode_buffer(n)
            u32.GetWindowTextW(self._edit, buf, n)
            note = "" if buf.value == (self._edit_ph or "") else buf.value.strip()
            u32.DestroyWindow(self._edit)
            self._edit = None
        body = {"title": st.get("title"), "author": st.get("author"),
                "item_id": st.get("item_id"), "duration": st.get("duration"),
                "position": st.get("position"), "media": st.get("media"),
                "intent": self.commit_intent, "note": note,
                "scope": self.commit_scope, "resume_at": st.get("position")}
        ok = False
        try:
            req = urllib.request.Request(
                "http://127.0.0.1:%d/api/commit" % self.port,
                data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
                headers={"Content-Type": "application/json"})
            resp = json.loads(urllib.request.urlopen(req, timeout=4).read().decode("utf-8"))
            ok = bool(resp.get("ok"))
            if not ok:
                self.log("commit rejected: %s" % (resp.get("error"),))
        except Exception as e:
            self.log("commit failed: %r" % (e,))
        if not ok:
            # 没存上就别演「已排进」：留在态 2，给一句人话
            self._set_notice("没存上，再试一次", 4)
            u32.InvalidateRect(self.hwnd, None, False)
            return
        self.commit_done = True
        self._release_keyboard()
        self._resize(H_DONE)                     # 态 3：只留一句确认
        u32.InvalidateRect(self.hwnd, None, False)
        threading.Timer(1.4, lambda: u32.PostMessageW(self.hwnd, WM_APP_DONE, 0, 0)).start()

    def _ai_draft(self):
        """AI 帮我写：让看板里那个模型读这条视频，把 summary 填进「一句话」输入框。

        空输入框在这时候没人愿意填；让模型起草、人只负责改，才是可用的形态。
        """
        if self.ai_busy:
            return
        st = dict(getattr(self, "commit_snap", None) or (self.state_fn() or {}))
        if not (st.get("title") or st.get("url")):
            self._set_notice("还没读到标题，起草不了", 4)
            return
        self.ai_busy = True
        u32.InvalidateRect(self.hwnd, None, False)
        body = json.dumps({"title": st.get("title") or "", "author": st.get("author") or "",
                           "url": st.get("url") or ""}, ensure_ascii=False).encode("utf-8")

        def work():
            text = ""
            try:
                req = urllib.request.Request(
                    "http://127.0.0.1:%d/api/ai/summarize" % self.port, data=body,
                    headers={"Content-Type": "application/json"})
                d = json.loads(urllib.request.urlopen(req, timeout=60).read().decode("utf-8"))
                if d.get("ok"):
                    text = ((d.get("summary") or {}).get("summary") or "").strip()
                else:
                    text = ""
                    self.log("ai draft failed: %s" % (d.get("error"),))
            except Exception as e:
                self.log("ai draft error: %r" % (e,))
            if text and self._edit:
                buf = ctypes.create_unicode_buffer(text[:60])
                u32.SetWindowTextW(self._edit, buf)
                u32.SendMessageW(self._edit, 0x00B6, 0, -1)      # EM_SETSEL 到末尾，光标在句尾
            self.ai_busy = False
            u32.PostMessageW(self.hwnd, WM_APP_NOTICE, 0, 0)
            if not text:
                self._set_notice("模型没给出草稿，自己写一句吧", 5)

        threading.Thread(target=work, daemon=True).start()

    def _toggle_menu(self):
        if self.menu_open:
            self._close_menu()
            return
        if self._edit:
            self._close_note()                   # 输入框和菜单不共存
        self.menu_open = True
        self._resize(H_MENU)
        self._apply_alpha()

    def _close_menu(self):
        if not self.menu_open:
            return
        self.menu_open = False
        self._apply_alpha()
        if self._edit is None:
            self._resize(H)

    def _clipboard(self, text):
        """写系统剪贴板（CF_UNICODETEXT 要的是 GlobalAlloc 出来的内存，不能直接传本地缓冲）。"""
        k32 = ctypes.windll.kernel32
        k32.GlobalAlloc.argtypes = [wt.UINT, ctypes.c_size_t]
        k32.GlobalAlloc.restype = wt.HGLOBAL
        k32.GlobalLock.argtypes = [wt.HGLOBAL]
        k32.GlobalLock.restype = ctypes.c_void_p
        k32.GlobalUnlock.argtypes = [wt.HGLOBAL]
        u32.OpenClipboard.argtypes = [wt.HWND]
        u32.SetClipboardData.argtypes = [wt.UINT, wt.HANDLE]
        u32.SetClipboardData.restype = wt.HANDLE
        data = (text or "").encode("utf-16-le") + b"\x00\x00"
        h = k32.GlobalAlloc(0x0042, len(data))          # GMEM_MOVEABLE | GMEM_ZEROINIT
        if not h:
            return False
        p = k32.GlobalLock(h)
        ctypes.memmove(p, data, len(data))
        k32.GlobalUnlock(h)
        if not u32.OpenClipboard(None):
            return False
        try:
            u32.EmptyClipboard()
            u32.SetClipboardData(13, h)               # CF_UNICODETEXT
        finally:
            u32.CloseClipboard()
        return True

    def _copy_title(self):
        st = self.state_fn() or {}
        if self._clipboard(st.get("title") or ""):
            self._flash = time.time() + 1.2
            self.hwnd and u32.InvalidateRect(self.hwnd, None, False)

    def _summarize(self):
        """把这条的视频链接丢给看板里接入的模型去分析，结果落在这条记录上。"""
        st = self.state_fn() or {}
        title = (st.get("title") or "").strip()
        url = (st.get("url") or "").strip()
        if (not title or title == "未在播放") and not url:
            self._set_notice("这条还没读到标题和链接，归纳不了", 4)
            return
        self._set_notice("已丢给模型，正在归纳…", 45)
        body = {"title": title, "author": st.get("author") or "", "url": url,
                "duration": st.get("duration") or 0, "item_id": st.get("item_id") or ""}
        payload = json.dumps(body, ensure_ascii=False).encode("utf-8")

        def work():
            try:
                req = urllib.request.Request("http://127.0.0.1:%d/api/ai/summarize" % self.port,
                                             data=payload,
                                             headers={"Content-Type": "application/json"})
                d = json.loads(urllib.request.urlopen(req, timeout=60).read().decode("utf-8"))
            except Exception as e:
                u32.PostMessageW(self.hwnd, WM_APP_NOTICE, 0, 0)
                self._set_notice("归纳失败：服务没响应", 6)
                self.log("summarize failed: %r" % (e,))
                return
            u32.PostMessageW(self.hwnd, WM_APP_NOTICE, 0, 0)
            if not d.get("ok"):
                self._set_notice("归纳失败：" + str(d.get("error") or "")[:28], 7)
                return
            s = d.get("summary") or {}
            head = (s.get("summary") or "已归纳")[:34]
            self._set_notice("✓ " + head, 7)

        threading.Thread(target=work, daemon=True).start()

    def _open_dashboard(self):
        import webbrowser
        try:
            webbrowser.open("http://127.0.0.1:%d/#report" % self.port)
        except Exception as e:
            self.log("open dashboard failed: %r" % (e,))

    def _grab_keyboard(self):
        """临时去掉 NOACTIVATE 并抢一次前台：否则输入法/按键会全送到抖音那边。"""
        try:
            ex = u32.GetWindowLongPtrW(self.hwnd, GWL_EXSTYLE) or 0
            if ex & WS_EX_NOACTIVATE:
                self._ex_idle = ex
                # 只去掉 NOACTIVATE，LAYERED 要留着，否则透明度和玻璃一起失效
                u32.SetWindowLongPtrW(self.hwnd, GWL_EXSTYLE,
                                      (ex & ~WS_EX_NOACTIVATE) | 0x00080000)
            self._fg_before = u32.GetForegroundWindow()
            u32.keybd_event(0x12, 0, 0, 0)
            u32.keybd_event(0x12, 0, 2, 0)
            u32.SetForegroundWindow(self.hwnd)
        except Exception as e:
            self.log("grab keyboard failed: %r" % (e,))

    def _release_keyboard(self):
        """还原窗口样式，并把前台还给原来那个窗口（抖音继续被采集）。"""
        try:
            if self._ex_idle is not None:
                u32.SetWindowLongPtrW(self.hwnd, GWL_EXSTYLE, self._ex_idle)
                self._ex_idle = None
            if self._fg_before and u32.IsWindow(self._fg_before):
                u32.SetForegroundWindow(self._fg_before)
            self._fg_before = None
            self._bump_topmost()
        except Exception as e:
            self.log("release keyboard failed: %r" % (e,))

    def _open_field(self, y0, y1, mode, hint):
        """在指定高度带里放一个 EDIT。note 和 commit 两种模式共用。"""
        if self._edit:
            u32.SetFocus(self._edit)
            return
        S = self._s
        self._edit_mode = mode
        # 灰色占位「备注」：EM_SETCUEBANNER 有焦点时不显示，只能自己塞一段灰字进去，
        # 敲第一个字符就被清掉（见 _edit_wndproc）
        self._edit_ph = "备注" if mode == "commit" else None
        w_field = S(W - 2 * PAD) - S(8)
        # 高度按传入的框算（原来写死 22，会把面板画的下边框整个盖住，
        # 看起来就像输入框和下面的按钮长在一起了）
        edit_h = max(S(16), S(y1 - y0 - 8))
        self._edit = u32.CreateWindowExW(
            0, "EDIT", "", 0x50000000 | 0x00000004 | 0x00000080,
            S(PAD) + S(4), S(y0) + S(4), w_field, edit_h,
            self.hwnd, 1, None, None)
        u32.SendMessageW(self._edit, 0x00C5, 80, 0)      # EM_SETLIMITTEXT
        if self._edit_ph:
            u32.SetWindowTextW(self._edit, ctypes.create_unicode_buffer(self._edit_ph))
        try:                                            # EM_SETRECT：给文字留出内边距
            er = wt.RECT(S(9), S(4), S(W - 2 * PAD) - S(14), S(y1 - y0 - 12))
            u32.SendMessageW(self._edit, 0x00B2, 0,
                             ctypes.cast(ctypes.byref(er), ctypes.c_void_p).value)
        except Exception:
            pass
        try:                                            # EM_SETCUEBANNER
            cue = ctypes.create_unicode_buffer(hint)
            u32.SendMessageW(self._edit, 0x1501, 1, ctypes.cast(cue, ctypes.c_void_p).value)
        except Exception:
            pass
        try:                                            # 默认字体在高 DPI 下小得看不清
            f = self._font(None, 12)
            u32.SendMessageW(self._edit, 0x0030, f, 1)  # WM_SETFONT, redraw=1
        except Exception:
            pass
        if not self._edit_proc:
            self._edit_proc = WNDPROC(self._edit_wndproc)
        self._old_edit_proc = u32.SetWindowLongPtrW(
            self._edit, -4, ctypes.cast(self._edit_proc, ctypes.c_void_p))
        self._grab_keyboard()
        u32.SetFocus(self._edit)
        self._pin(600)
        u32.InvalidateRect(self.hwnd, None, False)

    def _open_note(self):
        """记一句：独立的小输入栏，回车保存为 note 标记。"""
        if self._edit:
            u32.SetFocus(self._edit)
            return
        self._resize(H_NOTE)                    # 先长高，输入栏和按钮都放得下
        self._open_field(40, 70, "note", "记一句…  回车保存 · Esc 取消")

    def _ph_showing(self):
        """占位文字还在（用户还没打字）。"""
        if not self._edit_ph or not self._edit:
            return False
        n = u32.GetWindowTextLengthW(self._edit) + 1
        buf = ctypes.create_unicode_buffer(n)
        u32.GetWindowTextW(self._edit, buf, n)
        return buf.value == self._edit_ph

    def _ph_clear(self):
        """清掉占位，把颜色换回正常：真正的第一个字符从空框开始。"""
        if not self._ph_showing():
            return False
        self._edit_ph = None
        u32.SetWindowTextW(self._edit, ctypes.create_unicode_buffer(""))
        u32.InvalidateRect(self._edit, None, False)
        return True

    def _edit_wndproc(self, hwnd, msg, wp, lp):
        # 占位期间：
        #   鼠标点进来 → 直接清掉（此时没有输入法在组词）
        #   按第一个键 → 只「全选」不清空，让这个字符（英文或输入法的第一个字母）
        #     直接替换掉占位。以前在 WM_KEYDOWN 里清空，会把输入法的第一个字母一起吃掉
        if msg == 0x0201 and self._ph_showing():
            self._ph_clear()
        if msg == WM_KEYDOWN and self._ph_showing():
            if wp not in (0x0D, 0x1B):          # Enter / Esc 不算输入
                u32.SendMessageW(self._edit, 0x00B1, 0, -1)   # EM_SETSEL 0,-1
        if msg == WM_KEYDOWN:
            if wp == 0x0D:                                # Enter
                if self._edit_mode == "commit":
                    self._commit_submit()
                else:
                    self._note_commit()
                return 0
            if wp == 0x1B:                                # Esc
                if self._edit_mode == "commit":
                    self._close_commit()
                else:
                    self._close_note()
                return 0
        return u32.CallWindowProcW(self._old_edit_proc, hwnd, msg, wp, lp)

    def _close_note(self):
        if self._edit:
            u32.DestroyWindow(self._edit)
            self._edit = None
        self._edit_ph = None
        self._release_keyboard()
        self._resize(H)                          # 收回到原高度
        u32.InvalidateRect(self.hwnd, None, False)

    def _note_commit(self):
        if not self._edit:
            return
        n = u32.GetWindowTextLengthW(self._edit) + 1
        buf = ctypes.create_unicode_buffer(n)
        u32.GetWindowTextW(self._edit, buf, n)
        text = buf.value.strip()
        self._close_note()
        if text:
            self._mark("note", text)
        u32.InvalidateRect(self.hwnd, None, False)

    def _mark(self, kind, gist=None):
        st = self.state_fn() or {}
        if not st.get("title"):
            return                       # 没有会话才真的不能记；失去前台不算
        body = {"kind": kind, "title": st.get("title"), "author": st.get("author"),
                "item_id": st.get("item_id"), "duration": st.get("duration"),
                "position": st.get("position"), "media": st.get("media"), "gist": gist}
        try:
            req = urllib.request.Request(
                "http://127.0.0.1:%d/api/mark" % self.port,
                data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
                headers={"Content-Type": "application/json"})
            urllib.request.urlopen(req, timeout=3).read()
        except Exception as e:
            self.log("mark failed: %r" % (e,))
            return
        # 闪一下反馈
        self._flash = time.time() + 1.4
        u32.InvalidateRect(self.hwnd, None, False)

    _flash = 0.0

    # ---------- 主循环 ----------
    def _create(self):
        hinst = k32.GetModuleHandleW(None)
        cls = "GleanOverlay"
        wc = WNDCLASS()
        wc.lpfnWndProc = self._proc
        wc.hInstance = hinst
        wc.lpszClassName = cls
        wc.hbrBackground = None      # 背景自己刷（要跟着主题变），见 WM_ERASEBKGND
        wc.hCursor = u32.LoadCursorW(None, ctypes.c_void_p(32512))   # IDC_ARROW
        if not u32.RegisterClassW(ctypes.byref(wc)):
            err = k32.GetLastError()
            if err != 1410:                              # 已注册
                raise OSError("RegisterClass failed: %d" % err)

        geo = self._load_geo()
        self.dpi_scale = 1.0
        # 必须有 WS_EX_LAYERED，否则 SetLayeredWindowAttributes 直接失败（返回 0，不抛异常），
        # 整窗透明度这一套就一直是空转：玻璃、显形都不会有
        ex = 0x00080000 | 0x00000008 | 0x08000000 | 0x00000080   # LAYERED|TOPMOST|NOACTIVATE|TOOLWINDOW
        self.hwnd = u32.CreateWindowExW(
            ex, cls, "拾穗标记", 0x80000000 | 0x10000000 | 0x02000000 | 0x00080000,  # +WS_EX_LAYERED
            geo["x"], geo["y"], W, H, 0, 0, hinst, None)
        if not self.hwnd:
            raise OSError("CreateWindowEx failed: %d" % k32.GetLastError())

        # GDI 不会自动按 DPI 放大字号，所以窗口按物理像素重开一遍，绘制里再统一乘 dpi_scale
        try:
            dpi = u32.GetDpiForWindow(self.hwnd) or 96
        except Exception:
            dpi = 96
        scale = max(1.0, dpi / 96.0)
        pw, ph = int(round(W * scale)), int(round(H * scale))
        self.dpi_scale = scale
        # 位置必须按物理尺寸夹回屏内，否则放大后右下角会被屏幕裁掉
        sw, sh = u32.GetSystemMetrics(0), u32.GetSystemMetrics(1)
        x = min(max(0, geo["x"]), max(0, sw - pw - 8))
        y = min(max(0, geo["y"]), max(0, sh - ph - 8))
        u32.SetWindowPos(self.hwnd, None, x, y, pw, ph, 0x0004 | 0x0010)  # NOZORDER|NOACTIVATE
        try:
            with open(GEO_PATH, "w", encoding="utf-8") as f:
                json.dump({"x": x, "y": y}, f)
        except Exception:
            pass
        self.log("overlay dpi %.0f -> %dx%d @ %d,%d" % (dpi, pw, ph, x, y))

        self._shape()
        self._alpha = None
        self._apply_alpha()
        u32.SetTimer(self.hwnd, 1, 700, None)
        u32.SetTimer(self.hwnd, 2, 40, None)           # 只读光标位置，40ms 跟手更紧
        u32.ShowWindow(self.hwnd, 0)                     # 先藏起来，等有视频再显示
        self.visible = False
        u32.InvalidateRect(self.hwnd, None, False)

    def _load_geo(self):
        try:
            with open(GEO_PATH, encoding="utf-8") as f:
                g = json.load(f)
            return {"x": int(g["x"]), "y": int(g["y"])}
        except Exception:
            return {"x": u32.GetSystemMetrics(0) - W - 24,
                    "y": u32.GetSystemMetrics(1) - H - 130}

    def _shape(self):
        """用窗口区域把外形裁成圆角：四角真正属于窗口，不会漏出底下的旧像素。"""
        try:
            r = wt.RECT()
            u32.GetClientRect(self.hwnd, ctypes.byref(r))
            d = 2 * self._s(RADIUS)
            rgn = g32.CreateRoundRectRgn(0, 0, r.right + 1, r.bottom + 1, d, d)
            u32.SetWindowRgn(self.hwnd, rgn, True)
        except Exception as e:
            self.log("shape failed: %r" % (e,))

    def _resize(self, h_logical):
        """只改高度：展开输入框时不挤压按钮，整块往下长一点。"""
        S = self._s
        r = wt.RECT()
        u32.GetWindowRect(self.hwnd, ctypes.byref(r))
        pw = int(round(W * self.dpi_scale))
        ph = int(round(h_logical * self.dpi_scale))
        cur = wt.RECT()
        u32.GetWindowRect(self.hwnd, ctypes.byref(cur))
        if (cur.right - cur.left, cur.bottom - cur.top) == (pw, ph):
            return                                   # 尺寸没变，别动窗口（动一下就闪）
        sw, sh = u32.GetSystemMetrics(0), u32.GetSystemMetrics(1)
        x = min(max(0, r.left), max(0, sw - pw - 8))
        y = min(max(0, r.top), max(0, sh - ph - 8))
        u32.SetWindowPos(self.hwnd, None, x, y, pw, ph, 0x0004 | 0x0010)
        self._shape()
        # RDW_INVALIDATE|RDW_ERASE|RDW_ALLCHILDREN：拉高时整块重画，别留残影
        u32.RedrawWindow(self.hwnd, None, None, 0x0001 | 0x0004 | 0x0080)
        u32.InvalidateRect(self.hwnd, None, False)

    def _save_geo(self):
        r = wt.RECT()
        u32.GetWindowRect(self.hwnd, ctypes.byref(r))
        try:
            with open(GEO_PATH, "w", encoding="utf-8") as f:
                json.dump({"x": r.left, "y": r.top}, f)
        except Exception:
            pass

    def _bump_topmost(self):
        """已经在顶层的窗口再调 TOPMOST 不改变叠放顺序（Windows 的 topmost 分层），
        所以先降到 NOTOPMOST 再抬回 TOPMOST，才能在抖音全屏时压上去。"""
        SWP = 0x0001 | 0x0002 | 0x0010
        u32.SetWindowPos(self.hwnd, -2, 0, 0, 0, 0, SWP)   # HWND_NOTOPMOST
        u32.SetWindowPos(self.hwnd, -1, 0, 0, 0, 0, SWP)   # HWND_TOPMOST

    def _start_reveal(self, target):
        """开始一次透明度过渡。

        不走 WM_TIMER：定时器消息会被系统合并到 ~15.6ms 一档，而这块屏是 239Hz，
        等于每 4 帧才变一次 alpha —— 那才是「不顺畅」的真正来源。这里用一个 4ms 的
        独立线程推进，刚好跟得上屏幕刷新。
        """
        if abs(self._reveal - target) < 0.005:
            self._reveal = target
            return
        if self._anim_on and abs(target - self._rev_to) < 0.01:
            return                       # 已经在往同一个目标走，别重开一程
        self._rev_from = self._reveal
        self._rev_to = target
        self._rev_t0 = time.perf_counter()
        if not self._anim_on:
            self._anim_on = True
            threading.Thread(target=self._anim_loop, daemon=True).start()

    def _anim_loop(self):
        while self._anim_on:
            dur = 0.26 if self._rev_to > self._rev_from else 0.20
            p = (time.perf_counter() - self._rev_t0) / dur
            if p >= 1.0:
                self._reveal = self._rev_to
                self._anim_on = False
                self._set_window_alpha(ALPHA_HOVER if self._rev_to > 0.5 else ALPHA_IDLE, force=True)
                break
            e = p * p * (3 - 2 * p)                  # smoothstep：两端缓、中间快
            self._reveal = self._rev_from + (self._rev_to - self._rev_from) * e
            a = int(round(ALPHA_IDLE + (ALPHA_HOVER - ALPHA_IDLE) * self._reveal))
            self._set_window_alpha(a)
            time.sleep(0.004)

    def _set_window_alpha(self, a, force=False):
        """改整窗不透明度。过渡状态优先，菜单/输入框展开时不允许被动画抢走。"""
        if not force and (self.menu_open or self.commit_open or self._edit is not None):
            return False
        if self._alpha is not None and abs(a - self._alpha) < 1:
            return False
        self._alpha = a
        try:
            u32.SetLayeredWindowAttributes(self.hwnd, 0, a, LWA_ALPHA)
        except Exception:
            pass
        return True

    def _poll_hover(self):
        """每 150ms 问一次「光标在不在浮窗上」。

        分层窗口 + 圆角 region 组合下，WM_MOUSEMOVE/WM_MOUSELEAVE 会时有时无，
        靠它做「移上去才显形」会一阵一阵地闪。直接读光标位置最稳。
        """
        if not self.visible:
            if self._over:
                self._over = False
            return
        # 抖音窗口没了（关掉 / 最小化 / 收进托盘）→ 立刻收窗，不等 700ms 的状态判定。
        # 这里只问一个保存好的句柄，成本是常数时间；返回 "none"（还没采过样）时不动，
        # 免得启动瞬间把浮窗误收掉。
        if self._win_gone() and not (self.commit_open or self.menu_open or self._edit is not None):
            self._hide_now("窗口已关/最小化")
            return
        pt = wt.POINT()
        if not u32.GetCursorPos(ctypes.byref(pt)):
            return
        r = wt.RECT()
        u32.GetWindowRect(self.hwnd, ctypes.byref(r))
        inside = r.left <= pt.x < r.right and r.top <= pt.y < r.bottom
        h = self._hit_index(pt.x - r.left, pt.y - r.top) if inside else -2
        if inside != self._over or h != self.hover:
            self._over = inside
            self.hover = h
            if self.commit_open or self.menu_open or self._edit is not None:
                self._apply_alpha()                  # 这些状态要立刻实，不能等动画
            else:
                self._start_reveal(1.0 if inside else 0.0)

    def _win_gone(self):
        try:
            return (self.win_fn() or "") in ("gone", "minimized")
        except Exception:
            return False

    def _hide_now(self, why=""):
        """把浮窗收掉：和 _refresh 里那条收窗分支做的事一样，只是不等累积计数。"""
        if not self.visible:
            return
        try:
            if self.menu_open:
                self._close_menu()
            if self.commit_open:
                self._close_commit()
        except Exception:
            pass
        u32.ShowWindow(self.hwnd, 0)
        self.visible = False
        self._hidden_at = time.time()
        self._want_miss = 99          # 让 _refresh 那边也知道「已经收过了」
        self.hover = -1
        self._over = False
        self.log("overlay hide (%s)" % (why or "now"))
        self._save_geo()

    def _refresh(self):
        """每 700ms：按状态显示/隐藏，并更新标题。"""
        self._sync_theme()
        self._apply_alpha()
        st = self.state_fn() or {}
        keep = (self._edit is not None) or (time.time() < self.pinned_until)
        # 窗口已经没了：不只「现在收掉」，还要挡住后面的「又弹出来」。
        # 否则关掉抖音之后，采集器那边还留着会话（状态是「没找到抖音窗口」，
        # 不算「不在前台」），浮窗会被一直判成该显示，收掉又弹回来、来回抽搐。
        gone = self._win_gone()
        want = (bool(st.get("watching")) or keep) and not self.hidden and not gone
        # 切条那一瞬间状态会抖一帧（新视频进度还没读到），立刻收窗就会闪一下：
        # 连续几个 tick 都不想显示才真的收（1.4s → 2.8s，刷得快也不至于收窗）
        self._want_miss = 0 if want else getattr(self, "_want_miss", 0) + 1
        if want and not self.visible:
            u32.ShowWindow(self.hwnd, 4)                 # SW_SHOWNOACTIVATE
            # 刚收起来不到 8 秒又被叫起来：这是换条，不是用户切回来。
            # 这时再 NOTOPMOST→TOPMOST 会把窗口整层重新合成一次，看着就是闪一下。
            if time.time() - getattr(self, "_hidden_at", 0) > 8:
                self._bump_topmost()
                self._bump_at = time.time()
            self.visible = True
            self.log("overlay show (miss=%d)" % self._want_miss)
            u32.InvalidateRect(self.hwnd, None, False)
        elif self._want_miss >= 4 and self.visible:
            if self._edit:
                self._note_commit()
            if self.menu_open:
                self._close_menu()
            if self.commit_open:
                self._close_commit()
            u32.ShowWindow(self.hwnd, 0)
            self.visible = False
            self._hidden_at = time.time()
            self.log("overlay hide (miss=%d)" % self._want_miss)
            self._save_geo()
        if want and self.visible and time.time() - getattr(self, "_bump_at", 0) > 20:
            self._bump_topmost()                         # 隔很久才重压一次，避免 z 序抖动
            self._bump_at = time.time()
        if not st.get("watching"):
            self.hidden = False                          # 换下一个视频时重新出现
        u32.InvalidateRect(self.hwnd, None, False)

    def run(self):
        self._create()
        msg = wt.MSG()
        while u32.GetMessageW(ctypes.byref(msg), 0, 0, 0) > 0:
            if msg.message == 0x0113:                    # WM_TIMER
                if msg.wParam == 2:
                    self._poll_hover()                   # 150ms：只看光标，不动窗口
                else:
                    self._refresh()
                continue
            u32.TranslateMessage(ctypes.byref(msg))
            u32.DispatchMessageW(ctypes.byref(msg))

    def start(self):
        try:
            # 默认系统定时器精度是 15.6ms：动画定时器会被取整成 15/31ms 交替，
            # 这就是「动起来一顿一顿」的根因。要 1ms 精度才能 10ms 一跳。
            ctypes.windll.winmm.timeBeginPeriod(1)
        except Exception:
            pass
        self._thread = threading.Thread(target=self.run, daemon=True)
        self._thread.start()
        return self


def start(port=8731, state_fn=None, logger=None, win_fn=None):
    return Overlay(port=port, state_fn=state_fn, logger=logger, win_fn=win_fn).start()
