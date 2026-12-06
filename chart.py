"""Image du récap — style « poster imprimé » NEVO : aplats, grain papier, typo massive, tampons.

make_recap_chart(cards, date_label, out_path)
cards = [{"name", "price", "pct", "ohlc": [(o, h, l, c), ...], "dec": 0|2}, ...]  (8 bougies)
"""
import os

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
from matplotlib.font_manager import FontProperties
from matplotlib.patches import FancyBboxPatch, PathPatch, Rectangle
from matplotlib.textpath import TextPath
from matplotlib.transforms import Affine2D

HERE = os.path.dirname(os.path.abspath(__file__))
FONTS = os.path.join(HERE, "assets", "fonts")
GREEN, GREEN_DARK, PAPER, INK, WHITE = "#3BCE8F", "#1C7A50", "#CFE9D9", "#000707", "#F9F9F9"
W, H = 1200, 630

ANTON = FontProperties(fname=os.path.join(FONTS, "Anton-Regular.ttf"))
INTER = FontProperties(fname=os.path.join(FONTS, "Inter-Regular.otf"))
INTER_B = FontProperties(fname=os.path.join(FONTS, "Inter-Bold.otf"))
MONO_B = FontProperties(fname=os.path.join(FONTS, "JetBrainsMono-Bold.ttf"))


def _fmt(x, dec):
    return f"{x:,.{dec}f}".replace(",", " ").replace(".", ",")


def put_text(ax, x, y, s, fp, size, fill=INK, outline=False, anchor="l", z=6, lw=2.2):
    """Texte dessiné en tracé vectoriel. (x, y) = bas du texte. Renvoie (largeur, hauteur de l'encre)."""
    tp = TextPath((0, 0), s, size=size, prop=fp)
    bb = tp.get_extents()
    dx = {"l": -bb.x0, "c": -(bb.x0 + bb.x1) / 2, "r": -bb.x1}[anchor]
    tr = Affine2D().translate(dx, 0).scale(1, -1).translate(x, y) + ax.transData
    ax.add_patch(PathPatch(tp, transform=tr, fc="none" if outline else fill,
                           ec=fill if outline else "none", lw=lw if outline else 0, zorder=z))
    return bb.width, bb.height


def stamp(ax, x, y, w, h, z=3, shadow=8):
    """Tampon : fond papier plein + ombre portée dure (aucun dégradé)."""
    ax.add_patch(FancyBboxPatch((x + shadow, y + shadow), w, h, boxstyle="round,pad=0,rounding_size=6",
                                fc=INK, ec="none", zorder=z))
    ax.add_patch(FancyBboxPatch((x, y), w, h, boxstyle="round,pad=0,rounding_size=6",
                                fc=PAPER, ec="none", zorder=z + 0.1))


def text_stamp(ax, x_right, y_mid, s, fp, size, margin=15, z=4):
    """Tampon centré sur l'encre du texte, même marge des 4 côtés."""
    tp = TextPath((0, 0), s, size=size, prop=fp)
    bb = tp.get_extents()
    w, h = bb.width + 2 * margin, bb.height + 2 * margin
    x0, y0 = x_right - w, y_mid - h / 2
    stamp(ax, x0, y0, w, h, z=z, shadow=6)
    put_text(ax, x0 + margin, y0 + margin + bb.height, s, fp, size, anchor="l", z=z + 1)
    return w


def sticker_logo(ax, x, y, size, path):
    from PIL import Image
    im = Image.open(path).convert("RGBA")
    ax.add_patch(FancyBboxPatch((x + 6, y + 6), size, size, boxstyle="round,pad=0,rounding_size=10",
                                fc=INK, ec="none", zorder=4))
    ax.imshow(im, extent=[x, x + size, y + size, y], zorder=5, interpolation="lanczos")


def candles(ax, x0, x1, y0, y1, ohlc, z=6):
    """Bougies « clôture à clôture » : le corps va de la clôture précédente à la clôture de la période
    (la 1re bougie part de son ouverture). Ainsi la couleur et le sens de chaque bougie sont toujours
    ceux de la variation affichée : blanche = a clôturé au-dessus de la précédente, noire = en dessous."""
    rows, prev_close = [], None
    for o, h, l, c in ohlc:
        start = o if prev_close is None else prev_close
        rows.append((start, max(h, start, c), min(l, start, c), c))
        prev_close = c
    arr = np.array(rows, dtype=float)
    lo, hi = arr[:, 2].min(), arr[:, 1].max()
    span = (hi - lo) or 1.0
    py = lambda v: y1 - (v - lo) / span * (y1 - y0)
    n = len(arr)
    step = (x1 - x0) / n
    bw = step * 0.56
    for i, (o, h, l, c) in enumerate(arr):
        cx = x0 + step * (i + 0.5)
        ax.plot([cx, cx], [py(h), py(l)], color=INK, lw=2.4, solid_capstyle="butt", zorder=z)
        top, bot = py(max(o, c)), py(min(o, c))
        if bot - top < 10:  # corps trop fin : le contour noir masquerait le remplissage blanc
            mid = (top + bot) / 2
            top, bot = mid - 5, mid + 5
        up = c >= o
        ax.add_patch(Rectangle((cx - bw / 2, top), bw, bot - top, fc=WHITE if up else INK,
                               ec=INK, lw=2.4, zorder=z + 0.1))


def hatch_strip(ax, x, y, w, h, z=6):
    ax.add_patch(Rectangle((x, y), w, h, fc="none", ec=INK, lw=0, zorder=z))
    step = 12
    for k in np.arange(-h, w, step):
        xa, xb = max(x, x + k), min(x + w, x + k + h)
        if xb <= xa:
            continue
        ya, yb = y + h - (xa - (x + k)), y + h - (xb - (x + k))
        ax.plot([xa, xb], [ya, yb], color=INK, lw=2.2, solid_capstyle="butt", zorder=z)


def make_recap_chart(cards, date_label, out_path, title="RÉCAP DE MARCHÉ",
                     footer="NEVO  ·  Information uniquement, pas un conseil financier  ·  Données Yahoo Finance",
                     logo_path=None):
    fig = plt.figure(figsize=(W / 100, H / 100), dpi=100, facecolor=GREEN)
    ax = fig.add_axes([0, 0, 1, 1])
    ax.set_xlim(0, W); ax.set_ylim(H, 0); ax.axis("off")
    ax.add_patch(Rectangle((0, 0), W, H, fc=GREEN, ec="none", zorder=0))

    # grille légère + graduations verticales (axe de prix) sur le bord droit
    for gx in range(0, W + 1, 60):
        ax.plot([gx, gx], [0, H], color=GREEN_DARK, lw=0.8, alpha=0.22, zorder=1)
    for gy in range(0, H + 1, 60):
        ax.plot([0, W], [gy, gy], color=GREEN_DARK, lw=0.8, alpha=0.22, zorder=1)
    for i, ty in enumerate(range(0, H + 1, 15)):
        L = 22 if i % 5 == 0 else 11
        ax.plot([W - L, W], [ty, ty], color=INK, lw=1.4, zorder=2)

    # titre massif plein + écho en contour seul (coupé par les tampons)
    put_text(ax, 48, 100, title, ANTON, 72, INK, z=3)
    put_text(ax, 48, 100 + 68, title, ANTON, 72, INK, outline=True, z=2, lw=2.2)

    # date (tampon) et logo
    right = W - 48
    if logo_path and os.path.exists(logo_path):
        sticker_logo(ax, right - 72, 34, 72, logo_path)
        right -= 72 + 30
    text_stamp(ax, right, 70, date_label, MONO_B, 24)

    gx, gy, gap = 48, 196, 26
    cw, ch = (W - 2 * gx - gap - 8) / 2, 174
    for i, c in enumerate(cards[:4]):
        x0 = gx + (i % 2) * (cw + gap)
        y0 = gy + (i // 2) * (ch + gap)
        up = c["pct"] >= 0
        stamp(ax, x0, y0, cw, ch, z=4)
        put_text(ax, x0 + 28, y0 + 42, c["name"], INTER_B, 20, INK, z=7)
        put_text(ax, x0 + 28, y0 + 96, _fmt(c["price"], c.get("dec", 2)), MONO_B, 40, INK, z=7)
        sign = "▲ +" if up else "▼ −"
        put_text(ax, x0 + 28, y0 + 138, f"{sign}{abs(c['pct']):.2f} %".replace(".", ","), MONO_B, 24, INK, z=7)
        candles(ax, x0 + cw * 0.50, x0 + cw - 28, y0 + 22, y0 + ch - 40, c["ohlc"], z=7)
        # trait de pied : plein = hausse, hachures = baisse
        if up:
            ax.add_patch(Rectangle((x0 + 28, y0 + ch - 24), cw - 56, 8, fc=INK, ec="none", zorder=7))
        else:
            hatch_strip(ax, x0 + 28, y0 + ch - 24, cw - 56, 8, z=7)

    put_text(ax, W / 2, H - 18, footer, INTER, 13, INK, anchor="c", z=6)

    # grain papier
    rng = np.random.default_rng(11)
    n = rng.normal(0, 1, (H, W))
    g = np.zeros((H, W, 4))
    g[..., :3] = np.where(n[..., None] > 0, 0.0, 1.0)
    g[..., 3] = np.clip(np.abs(n) - 0.6, 0, None) * 0.055
    ax.imshow(g, extent=[0, W, H, 0], zorder=20, aspect="auto", interpolation="nearest")

    os.makedirs(os.path.dirname(out_path) or ".", exist_ok=True)
    fig.savefig(out_path, facecolor=GREEN, dpi=100)
    plt.close(fig)
    return out_path


def _fake_ohlc(closes):
    rng = np.random.default_rng(3)
    out, prev = [], closes[0] * 0.995
    for c in closes:
        hi = max(prev, c) * (1 + abs(rng.normal(0, 0.004)))
        lo = min(prev, c) * (1 - abs(rng.normal(0, 0.004)))
        out.append((prev, hi, lo, c)); prev = c
    return out


if __name__ == "__main__":
    cards = [
        {"name": "NASDAQ", "price": 23200.5, "pct": 0.42, "dec": 0,
         "ohlc": _fake_ohlc([22500, 22650, 22580, 22800, 22700, 22850, 22910, 23200])},
        {"name": "S&P 500", "price": 6812.3, "pct": 0.31, "dec": 2,
         "ohlc": _fake_ohlc([6700, 6720, 6690, 6740, 6735, 6770, 6790, 6812])},
        {"name": "OR", "price": 4215.0, "pct": -0.55, "dec": 2,
         "ohlc": _fake_ohlc([4320, 4300, 4310, 4280, 4290, 4262, 4238, 4215])},
        {"name": "BITCOIN", "price": 91200.0, "pct": -1.9, "dec": 0,
         "ohlc": _fake_ohlc([97000, 95800, 96200, 94200, 93100, 93500, 92900, 91200])},
    ]
    make_recap_chart(cards, "VEN. 05.12", "/home/claude/out/recap_chart_poster.png",
                     logo_path=os.path.join(HERE, "assets", "logo_sur_vert.png"))
    print("ok")
