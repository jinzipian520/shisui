"""观看质量判定：浏览器端和客户端共用同一套模型，保证两路数据可比。

设计依据（来自真实数据）：用户刷的内容时长中位数在 200~300 秒，
   所以「完播率」不能当主信号 —— 看 60 秒的 5 分钟视频会被算成 20% 完播而误判为 weak。
   主信号改为「看了多少媒体秒」的对数深度，完播率只做加成（长视频权重低）。
"""
import math

SKIP_SECONDS = 3.0        # 低于此视为划过
MIN_VISIBLE = 0.8         # 可见占比下限（挡住挂机）
HIGH = 0.68
MID = 0.42


def depth(media_seconds):
    """观看深度的对数曲线：3s→0.24, 8s→0.42, 15s→0.53, 30s→0.68, 60s→0.82, 120s+→1.0"""
    m = max(0.0, media_seconds or 0.0)
    return min(1.0, math.log10(1.0 + m) / math.log10(1.0 + 120.0))


def score(media_seconds, duration, completion, loops=0, rewinds=0, visible_ratio=1.0):
    d = depth(media_seconds)
    short = duration and duration < 60
    w_finish = 0.35 if short else 0.15      # 完播率只对短视频有意义
    replay = min(min(loops, 2) / 2.0, 1.0)
    rewind = 1.0 if rewinds else 0.0
    attention = 0.65 * d + w_finish * (completion or 0.0) + 0.10 * replay + 0.05 * rewind
    attention = min(1.0, attention)

    if (media_seconds or 0) < SKIP_SECONDS:
        verdict = "skipped"
    elif visible_ratio < MIN_VISIBLE:
        verdict = "weak"
    elif attention >= HIGH:
        verdict = "high"
    elif attention >= MID:
        verdict = "mid"
    else:
        verdict = "weak"
    return round(attention, 3), verdict
