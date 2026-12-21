"""Build deck/FIN556_results.pptx from the figures in pcap/plots/.   python deck/make_deck.py

Plain, neutral layout: white slides, Calibri, one figure per slide with a few bullets of context.
"""
import datetime
import os

from PIL import Image
from pptx import Presentation
from pptx.dml.color import RGBColor
from pptx.enum.text import MSO_ANCHOR, PP_ALIGN
from pptx.util import Emu, Inches, Pt

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
PLOTS = os.path.join(ROOT, "pcap", "plots")
OUT = os.path.join(HERE, "FIN556_results.pptx")

INK, MUTED, PANEL = RGBColor(0x22, 0x22, 0x22), RGBColor(0x66, 0x66, 0x66), RGBColor(0xF2, 0xF2, 0xF2)
FONT = "Calibri"
W, H = 13.333, 7.5
M = 0.6                                   # side margin

prs = Presentation()
prs.slide_width, prs.slide_height = Inches(W), Inches(H)
BLANK = prs.slide_layouts[6]


def text(slide, x, y, w, h, paras, size=16, color=INK, bold=False, bullets=False, anchor=MSO_ANCHOR.TOP,
         align=PP_ALIGN.LEFT, space=8, name=None):
    """paras: list of strings, or (string, dict(size=, color=, bold=)) tuples."""
    tb = slide.shapes.add_textbox(Inches(x), Inches(y), Inches(w), Inches(h))
    if name:
        tb.name = name
    tf = tb.text_frame
    tf.word_wrap = True
    tf.vertical_anchor = anchor
    tf.margin_left = tf.margin_right = tf.margin_top = tf.margin_bottom = 0
    for i, p in enumerate(paras):
        s, o = (p, {}) if isinstance(p, str) else p
        para = tf.paragraphs[0] if i == 0 else tf.add_paragraph()
        para.alignment = align
        para.space_after = Pt(o.get("space", space))
        if bullets and not o.get("nobullet"):
            pPr = para._p.get_or_add_pPr()
            pPr.set("marL", str(Emu(Inches(0.25))))
            pPr.set("indent", str(-Emu(Inches(0.25))))
            bu = pPr.makeelement("{http://schemas.openxmlformats.org/drawingml/2006/main}buChar", {"char": "•"})
            pPr.append(bu)
        r = para.add_run()
        r.text = s
        f = r.font
        f.name, f.size, f.bold = FONT, Pt(o.get("size", size)), o.get("bold", bold)
        f.color.rgb = o.get("color", color)
    return tb


def title(slide, s, sub=None):
    text(slide, M, 0.45, W - 2 * M, 0.7, [s], size=30, bold=True, name="Title")
    if sub:
        text(slide, M, 1.1, W - 2 * M, 0.4, [sub], size=15, color=MUTED, name="Subtitle")


def picture(slide, name, x, y, max_w, max_h, center=False):
    path = os.path.join(PLOTS, name)
    pw, ph = Image.open(path).size
    w = min(max_w, max_h * pw / ph)
    h = w * ph / pw
    if center:
        x = x + (max_w - w) / 2
    pic = slide.shapes.add_picture(path, Inches(x), Inches(y), Inches(w), Inches(h))
    pic.name = name
    return w, h


def fig_side(t, name, bullets, sub=None):
    """Figure on the left, bullets on the right."""
    s = prs.slides.add_slide(BLANK)
    title(s, t, sub)
    top = 1.5
    w, h = picture(s, name, M, top, 8.4, H - top - 0.45)
    bx = M + w + 0.45
    text(s, bx, top + 0.1, W - M - bx, h, bullets, size=16, bullets=True, space=12, name="Notes")
    return s


def fig_below(t, name, bullets, sub=None, max_h=4.0):
    """Wide figure across the top, bullets in two columns under it."""
    s = prs.slides.add_slide(BLANK)
    title(s, t, sub)
    top = 1.65
    w, h = picture(s, name, M, top, W - 2 * M, max_h, center=True)
    y = top + h + 0.3
    half = (len(bullets) + 1) // 2
    cw = (W - 2 * M - 0.5) / 2
    text(s, M, y, cw, H - y - 0.4, bullets[:half], size=16, bullets=True, space=10, name="Notes left")
    text(s, M + cw + 0.5, y, cw, H - y - 0.4, bullets[half:], size=16, bullets=True, space=10, name="Notes right")
    return s


def divider(t, lines):
    s = prs.slides.add_slide(BLANK)
    text(s, M, 2.3, W - 2 * M, 1.0, [t], size=36, bold=True, name="Title")
    text(s, M, 3.4, 8.5, 3.0, lines, size=18, color=MUTED, bullets=True, space=10, name="Notes")
    return s


# 1. title -------------------------------------------------------------------------------------
s = prs.slides.add_slide(BLANK)
text(s, M, 2.4, W - 2 * M, 1.2, ["Futures signals and closing auctions on Nasdaq"], size=40, bold=True, name="Title")
text(s, M, 3.6, W - 2 * M, 0.6, ["Backtests on full CME and Nasdaq market data, February–April 2025"], size=20,
     color=MUTED, name="Subtitle")
text(s, M, 6.4, W - 2 * M, 0.4, ["FIN556"], size=14, color=MUTED, name="Course")

# 2. overview ----------------------------------------------------------------------------------
s = prs.slides.add_slide(BLANK)
title(s, "Two questions")
cw, top, ch = (W - 2 * M - 0.5) / 2, 1.5, 4.0
cols = [
    ("Part 1: CME futures → TLT", [
        "Treasury futures (ZB) trade in Chicago; the TLT bond ETF trades on Nasdaq in New Jersey",
        "Futures news reaches New Jersey about 4 ms after it prints",
        "Can a trader use it to trade TLT?",
        ("Answer: no. TLT has mostly moved before the news arrives", dict(bold=True))]),
    ("Part 2: the Nasdaq closing cross", [
        "Before 4PM, Nasdaq publishes the closing auction's buy/sell imbalance every second",
        "Does it predict the closing price well enough to trade?",
        "Tested on 100 Nasdaq-listed stocks and ETFs",
        ("Answer: yes in the last 10 seconds, but after a realistic exit only in a few liquid ETFs, and the edge is small", dict(bold=True))]),
]
for i, (h, items) in enumerate(cols):
    x = M + i * (cw + 0.5)
    box = s.shapes.add_shape(1, Inches(x), Inches(top), Inches(cw), Inches(ch))
    box.fill.solid()
    box.fill.fore_color.rgb = PANEL
    box.line.fill.background()
    box.shadow.inherit = False
    box.name = f"Panel {i + 1}"
    text(s, x + 0.35, top + 0.3, cw - 0.7, 0.5, [h], size=20, bold=True, name=f"Panel {i + 1} heading")
    text(s, x + 0.35, top + 1.0, cw - 0.7, ch - 1.2, items, size=16, bullets=True, space=10,
         name=f"Panel {i + 1} text")
text(s, M, 5.85, W - 2 * M, 0.6,
     ["Data: full CME MDP 3.0 and Nasdaq ITCH packet captures, 58–61 trading days. Models fitted on February, "
      "tested on March–April. Costs: 0.30¢/share taker fee, 0.20¢ maker rebate."], size=13, color=MUTED,
     name="Data note")

# Part 1 ---------------------------------------------------------------------------------------
divider("Part 1: CME futures → TLT", [
    "Built a C++ backtester that replays both exchanges' full order books",
    "Realistic delays: 4 ms Chicago → New Jersey, 20 µs feed and order",
    "Taker orders walk the book; resting orders keep their exact place in the queue",
])

fig_side("Who moves first", "1_race.png", [
    "Every ZB price change over 58 days (668,246 events): how far does TLT move afterwards?",
    "By the time our data arrives (4 ms), TLT has done 24% of its move; by 10 ms, 51%",
    "What's left to capture is about 0.13¢ per share",
    "A round trip (spread + fees) costs about 1.1¢",
])

fig_side("The prediction works, but not by enough", "2_hurdle.png", [
    "A model of TLT's next move from both books, fitted on February",
    "Its predictions are accurate: realized profit tracks predicted edge",
    "But the edge rarely reaches the 1.1¢ needed to pay for the round trip",
    "With no delay, edges above 0.3¢ would be 27× more common; the 4 ms costs most of the signal",
])

fig_below("Profit by day", "3_days.png", [
    "The taker strategy made $308 over 58 days, but three days (Mar 5, Apr 10, Apr 11) made all of it",
    "Without them: −$141. Every positive taker result looked like this",
    "Quoting instead, to earn the rebate, also loses: resting orders fill just before the price moves against them",
], max_h=4.1)

fig_side("One trade up close", "4_microscope.png", [
    "Mar 10: the largest ZB move behind any of our entries",
    "TLT's quotes moved about 2.4 ms after ZB, before the news could reach us from Chicago",
    "Faster traders (or ones with a direct link) had already repriced TLT",
])

# Part 2 ---------------------------------------------------------------------------------------
divider("Part 2: the Nasdaq closing cross", [
    "Nasdaq sets each listed security's closing price in an auction at 4PM",
    "From 15:50 it publishes the auction's buy/sell imbalance, and from 15:55 an indicative price",
    "The order cutoffs: market-on-close by 15:55, limit-on-close by 15:58, then only imbalance-offsetting orders",
    "A first look at TLT was promising; tested here on 100 Nasdaq-listed securities",
])

fig_side("The signal sharpens as 4PM nears", "8_cross_timing.png", [
    "100 Nasdaq-listed securities: 40 heavily traded stocks, 40 mid-size stocks, 20 ETFs; 61 days",
    "The imbalance's sign gets the close's direction right 53% of the time before 15:55, 61% at 15:58, 78% at 15:59:50",
    "Trade: cross the spread in its direction, exit at the close",
    "Only the last seconds pay for the spread, especially when the indicative price is well past it",
])

fig_below("Filtered, the edge holds in every month", "9_cross_days.png", [
    "Filtered entry at 15:59:50: +2.4bp per trade after costs, about 22 trades a day",
    "Positive in February, March and April, and in all four groups of securities",
    "Every imbalance at 15:58: swings around and ends slightly negative",
    "This assumes every exit fills at the closing price. The next slide drops that assumption",
], max_h=3.8)

fig_side("The catch: getting out", "11_cross_real_exit.png", [
    "After 15:58, our exit order in the auction fills only if we've already won (71% of trades)",
    "The rest must be sold after 4PM: spreads of 34bp in big stocks, far more in small ones",
    "That wipes out the edge, except in ETFs whose post-close book stays tight",
    "6 such ETFs, picked on February: +3.2bp per trade in March–April",
])

# conclusion -----------------------------------------------------------------------------------
s = prs.slides.add_slide(BLANK)
title(s, "Takeaways")
cw, top, ch = (W - 2 * M - 0.5) / 2, 1.5, 3.5
cols = [
    ("What we found", [
        "Futures → TLT: the 4 ms delay costs the signal; neither taking nor quoting pays",
        "Other bond ETFs and levered ETFs are no better",
        "Closing cross: the imbalance does predict the close, but a realistic exit erases the edge in stocks",
    ]),
    ("What's left", [
        "A small edge in 6 liquid ETFs (QQQ, TQQQ, IBIT, TLT, IEF, SHY): +3.2bp per trade, t ≈ 2.8",
        "About 2 trades a day, roughly $40 a day at up to $100k per trade",
        "Real but too small to build on; a longer history would confirm or kill it",
    ]),
]
for i, (h, items) in enumerate(cols):
    x = M + i * (cw + 0.5)
    box = s.shapes.add_shape(1, Inches(x), Inches(top), Inches(cw), Inches(ch))
    box.fill.solid()
    box.fill.fore_color.rgb = PANEL
    box.line.fill.background()
    box.shadow.inherit = False
    box.name = f"Panel {i + 1}"
    text(s, x + 0.35, top + 0.3, cw - 0.7, 0.5, [h], size=20, bold=True, name=f"Panel {i + 1} heading")
    text(s, x + 0.35, top + 1.0, cw - 0.7, ch - 1.2, items, size=16, bullets=True, space=10,
         name=f"Panel {i + 1} text")
text(s, M, 5.35, W - 2 * M, 0.8,
     ["Lessons: use exchange send times, not trade times; check every result by day and by month; "
      "read the exchange's order rules before trusting an exit."], size=14, color=MUTED,
     name="Lessons")

cp = prs.core_properties                     # python-pptx's template carries its own author and 2013 dates
cp.title, cp.author, cp.last_modified_by, cp.comments = "FIN556 results", "", "", ""
cp.created = cp.modified = datetime.datetime.now()
cp.revision = 1
prs.save(OUT)
print("wrote", OUT, len(prs.slides), "slides")
