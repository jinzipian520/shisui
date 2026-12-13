"""应用图标：绿色圆角方块 + 白色「记录卡」。
   形状简单、面积大，缩到 16px 仍可辨认（之前的麦穗在 16px 会糊成一个白点）。"""
from PIL import Image, ImageDraw

GREEN = (30, 91, 77, 255)
WHITE = (240, 246, 243, 255)


def draw_icon(size=256):
    s = size / 256.0
    im = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)

    def r(v): return int(round(v * s))

    d.rounded_rectangle([r(8), r(8), r(248), r(248)], radius=r(58), fill=GREEN)
    d.rounded_rectangle([r(52), r(42), r(204), r(214)], radius=r(20), fill=WHITE)
    for y, w in ((84, 122), (120, 122), (156, 78)):
        d.rounded_rectangle([r(72), r(y), r(72 + w), r(y + 20)], radius=r(10), fill=GREEN)
    return im


if __name__ == "__main__":
    im = draw_icon(256)
    im.save("app.ico", sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)])
    im.save("E:/WorkBuddy/2026-12-11-13-16-06/_icon_final.png")
    print("app.ico 已生成")
