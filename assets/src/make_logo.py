"""Meetchi logo: builds SVGs (text converted to outlines) and PNG/ICO/ICNS from them."""
import math, os, io, base64
import uharfbuzz as hb
from fontTools.ttLib import TTFont
from fontTools.pens.svgPathPen import SVGPathPen
from fontTools.pens.transformPen import TransformPen
import cairosvg
from PIL import Image

OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "out")
os.makedirs(OUT, exist_ok=True)
TEAL_D, TEAL, MINT, AMBER, INK = "#0A3A42", "#12707A", "#E6F4F1", "#F5A524", "#0A3A42"


def text_path(text, font_file, size, x, y, letter_spacing=0):
    """Shape text with HarfBuzz (needed for Tamil) and return an SVG path at baseline (x, y)."""
    blob = hb.Blob.from_file_path(font_file)
    face = hb.Face(blob)
    font = hb.Font(face)
    buf = hb.Buffer()
    buf.add_str(text)
    buf.guess_segment_properties()
    hb.shape(font, buf, {"kern": True, "liga": True})
    tt = TTFont(font_file)
    gs = tt.getGlyphSet()
    order = tt.getGlyphOrder()
    upm = tt["head"].unitsPerEm
    s = size / upm
    pen = SVGPathPen(gs)
    cx = 0
    for info, pos in zip(buf.glyph_infos, buf.glyph_positions):
        name = order[info.codepoint]
        tp = TransformPen(pen, (s, 0, 0, -s, x + (cx + pos.x_offset) * s, y - pos.y_offset * s))
        gs[name].draw(tp)
        cx += pos.x_advance + letter_spacing * upm / size
    return pen.getCommands(), cx * s


def arc_point(cx, cy, r, deg):
    a = math.radians(deg)
    return cx + r * math.cos(a), cy - r * math.sin(a)


def mark(cx=256, cy=256, scale=1.0):
    """The symbol: a drive platter wrapped by a returning arrow."""
    k = scale
    R = 176 * k              # arrow radius
    w = 40 * k               # arrow thickness
    start, end = 112, -198   # degrees, counter clockwise maths angles; arrow runs clockwise
    x0, y0 = arc_point(cx, cy, R, start)
    x1, y1 = arc_point(cx, cy, R, end)
    # clockwise from start to end: large arc, sweep flag 1 in SVG (y down)
    x1, y1 = arc_point(cx, cy, R, end + 4)          # stop the line just under the arrowhead
    arc = '<path d="M %.1f %.1f A %.1f %.1f 0 1 1 %.1f %.1f" fill="none" stroke="%s" stroke-width="%.1f" stroke-linecap="round"/>' % (
        x0, y0, R, R, x1, y1, AMBER, w)
    # arrowhead at the end of the arc, pointing on in the clockwise direction
    ang = math.radians(end)
    tx, ty = math.sin(ang), math.cos(ang)            # clockwise tangent, screen coordinates
    nx, ny = -ty, tx                                 # normal
    L, half = 70 * k, 46 * k
    bx, by = x1 - tx * 6 * k, y1 - ty * 6 * k
    head = '<path d="M %.1f %.1f L %.1f %.1f L %.1f %.1f Z" fill="%s" stroke="%s" stroke-width="%.1f" stroke-linejoin="round"/>' % (
        bx + tx * L, by + ty * L, bx + nx * half, by + ny * half, bx - nx * half, by - ny * half, AMBER, AMBER, 6 * k)
    platter = ('<circle cx="%.1f" cy="%.1f" r="%.1f" fill="%s"/>' % (cx, cy, 112 * k, MINT) +
               '<path d="M %.1f %.1f L %.1f %.1f A %.1f %.1f 0 0 1 %.1f %.1f Z" fill="%s" opacity="0.9"/>' % (
                   cx, cy, *arc_point(cx, cy, 112 * k, 90), 112 * k, 112 * k, *arc_point(cx, cy, 112 * k, 30), AMBER) +
               '<circle cx="%.1f" cy="%.1f" r="%.1f" fill="none" stroke="%s" stroke-width="%.1f" opacity="0.35"/>' % (
                   cx, cy, 78 * k, TEAL, 5 * k) +
               '<circle cx="%.1f" cy="%.1f" r="%.1f" fill="%s"/>' % (cx, cy, 30 * k, TEAL_D) +
               '<circle cx="%.1f" cy="%.1f" r="%.1f" fill="%s"/>' % (cx, cy, 10 * k, MINT))
    return platter + arc + head


def icon_svg(size=512, rounded=True):
    bg = ('<defs><linearGradient id="g" x1="0" y1="0" x2="1" y2="1">'
          '<stop offset="0" stop-color="%s"/><stop offset="1" stop-color="%s"/></linearGradient></defs>'
          '<rect x="0" y="0" width="512" height="512" rx="%d" fill="url(#g)"/>' % (TEAL, TEAL_D, 112 if rounded else 0))
    return ('<svg xmlns="http://www.w3.org/2000/svg" width="%d" height="%d" viewBox="0 0 512 512">%s%s</svg>'
            % (size, size, bg, mark()))


POP = "/usr/share/fonts/truetype/google-fonts/Poppins-SemiBold.ttf"
if not os.path.exists(POP):
    POP = "/usr/share/fonts/truetype/google-fonts/Poppins-Bold.ttf"
TAM = "/usr/share/fonts/truetype/noto/NotoSansTamil-Bold.ttf"


def wordmark_svg(dark=False):
    ink = "#F2FBF9" if dark else INK
    p1, w1 = text_path("Meetchi", POP, 150, 0, 0)
    p2, w2 = text_path("மீட்சி", TAM, 58, 0, 0)
    W = 300 + max(w1, w2) + 40
    word = '<path transform="translate(300 175)" d="%s" fill="%s"/>' % (p1, ink)
    tamil = '<path transform="translate(306 262)" d="%s" fill="%s"/>' % (p2, AMBER)
    icon = '<g transform="translate(0 20) scale(0.5)">%s</g>' % icon_svg().split(">", 1)[1].rsplit("</svg>", 1)[0]
    return ('<svg xmlns="http://www.w3.org/2000/svg" width="%d" height="300" viewBox="0 0 %d 300">%s%s%s</svg>'
            % (W, W, icon, word, tamil)), W


def social_svg():
    p1, w1 = text_path("Meetchi", POP, 150, 0, 0)
    p2, w2 = text_path("மீட்சி", TAM, 60, 0, 0)
    p3, w3 = text_path("Free data recovery for hard drives, SSDs, USB sticks and memory cards",
                       "/usr/share/fonts/truetype/google-fonts/Poppins-Regular.ttf"
                       if os.path.exists("/usr/share/fonts/truetype/google-fonts/Poppins-Regular.ttf") else POP, 30, 0, 0)
    icon = '<g transform="translate(110 150) scale(0.62)">%s</g>' % icon_svg().split(">", 1)[1].rsplit("</svg>", 1)[0]
    return ('<svg xmlns="http://www.w3.org/2000/svg" width="1280" height="640" viewBox="0 0 1280 640">'
            '<rect width="1280" height="640" fill="#F4FAF9"/>%s'
            '<path transform="translate(470 330)" d="%s" fill="%s"/>'
            '<path transform="translate(476 418)" d="%s" fill="%s"/>'
            '<path transform="translate(%d 560)" d="%s" fill="#3D5A5E"/></svg>'
            % (icon, p1, INK, p2, AMBER, (1280 - w3) / 2, p3))


def png(svg, w, h=None):
    return cairosvg.svg2png(bytestring=svg.encode(), output_width=w, output_height=h or w)


if __name__ == "__main__":
    ic = icon_svg()
    open(f"{OUT}/meetchi-icon.svg", "w").write(ic)
    wm, W = wordmark_svg()
    open(f"{OUT}/meetchi-logo.svg", "w").write(wm)
    wmd, _ = wordmark_svg(dark=True)
    open(f"{OUT}/meetchi-logo-dark.svg", "w").write(wmd)
    sp = social_svg()
    open(f"{OUT}/meetchi-social.svg", "w").write(sp)
    open(f"{OUT}/meetchi-social.png", "wb").write(png(sp, 1280, 640))
    open(f"{OUT}/meetchi-icon-512.png", "wb").write(png(ic, 512))
    open(f"{OUT}/meetchi-logo.png", "wb").write(png(wm, int(W), 300))
    sizes = [16, 24, 32, 48, 64, 128, 256]
    imgs = {s: Image.open(io.BytesIO(png(ic, s))).convert("RGBA") for s in sizes + [512, 1024]}
    imgs[256].save(f"{OUT}/meetchi.ico", sizes=[(s, s) for s in sizes], append_images=[imgs[s] for s in sizes])
    imgs[1024].save(f"{OUT}/meetchi.icns")
    # small preview sheet
    sheet = Image.new("RGBA", (16 + 24 + 32 + 48 + 64 + 128 + 8 * 10, 140), "white")
    x = 5
    for s in sizes[:-1]:
        sheet.paste(imgs[s], (x, 5), imgs[s]); x += s + 10
    sheet.save(f"{OUT}/sizes.png")
    # window icon, base64 for embedding in the script
    b = io.BytesIO(); imgs[64].save(b, "PNG", optimize=True)
    open(f"{OUT}/icon64.b64", "w").write(base64.b64encode(b.getvalue()).decode())
    print("done", W, len(b.getvalue()))
