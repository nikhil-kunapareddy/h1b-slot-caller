"""Draws docs/architecture.svg, the system diagram in the README. Standard library only.

    python3 docs/diagram.py            # rewrites docs/architecture.svg
    python3 docs/diagram.py out.svg    # writes somewhere else

The diagram is drawn from the point of view of someone who clones the repo: what they set up once,
and what then runs 24/7 in their own accounts. Edit the layout below, run it, and commit the SVG.
"""

import sys
from pathlib import Path
from xml.sax.saxutils import escape

W, H = 1600, 1160
FONT = "Helvetica Neue, Helvetica, Arial, sans-serif"
BOX_FILL, BOX_STROKE = "#FCDCB8", "#C8823F"
CYL_FILL, CYL_TOP, CYL_STROKE = "#93CBF6", "#C3E2FB", "#2F7FC1"
INK, NOTE = "#141414", "#555555"

out: list = []


def text(x, y, s, *, size=15, weight="normal", anchor="middle", fill=INK, halo=True, extra=""):
    halo_attr = ' stroke="#ffffff" stroke-width="5" stroke-linejoin="round" paint-order="stroke"' if halo else ""
    out.append(
        f'<text x="{x}" y="{y}" font-size="{size}" font-weight="{weight}" text-anchor="{anchor}" '
        f'fill="{fill}"{halo_attr}{extra}>{escape(s)}</text>'
    )


def caps(x, y, s, *, anchor="start", fill="#5a5a5a", size=14):
    text(x, y, s, size=size, weight="bold", anchor=anchor, fill=fill, halo=False, extra=' letter-spacing="3"')


def badge(cx, cy, n):
    """A numbered step marker: what the person does, in order."""
    out.append(f'<circle cx="{cx}" cy="{cy}" r="12" fill="#1f1f1f"/>')
    text(cx, cy + 5, str(n), size=14, weight="bold", fill="#ffffff", halo=False)


def step(x, y, n, s, **kw):
    """Badge, then text starting just after it. (x, y) is the text baseline start."""
    badge(x - 16, y - 5, n)
    text(x, y, s, anchor="start", **kw)


def box(x, y, w, h, title, sub, *, title_size=19):
    out.append(
        f'<rect x="{x}" y="{y}" width="{w}" height="{h}" fill="{BOX_FILL}" stroke="{BOX_STROKE}" stroke-width="2"/>'
    )
    for bx in (x + 14, x + w - 14):
        out.append(f'<line x1="{bx}" y1="{y}" x2="{bx}" y2="{y + h}" stroke="{BOX_STROKE}" stroke-width="2"/>')
    cx, cy = x + w / 2, y + h / 2
    text(cx, cy - 2, title, size=title_size, weight="bold", halo=False)
    text(cx, cy + 20, sub, size=14.5, fill="#333", halo=False)


def group(x, y, w, h):
    """A dashed outline around everything that lives in one account."""
    out.append(
        f'<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="14" fill="#FFF9F2" stroke="#C8823F" '
        f'stroke-width="2" stroke-dasharray="10 6"/>'
    )


def cylinder(x, y, w, h, title=None, sub=None):
    rx, ry = w / 2, h * 0.13
    out.append(
        f'<path d="M{x},{y + ry} L{x},{y + h - ry} A{rx},{ry} 0 0 0 {x + w},{y + h - ry} '
        f'L{x + w},{y + ry} A{rx},{ry} 0 0 0 {x},{y + ry} Z" fill="{CYL_FILL}" stroke="{CYL_STROKE}" stroke-width="2"/>'
    )
    out.append(
        f'<ellipse cx="{x + rx}" cy="{y + ry}" rx="{rx}" ry="{ry}" fill="{CYL_TOP}" stroke="{CYL_STROKE}" stroke-width="2"/>'
    )
    if title:
        cy = y + h / 2 + ry / 2
        text(x + rx, cy - 2, title, size=19, weight="bold", halo=False)
        text(x + rx, cy + 20, sub, size=14.5, fill="#333", halo=False)


def stacked_cylinder(x, y, w, h, title, sub, offset=18):
    cylinder(x + 2 * offset, y - 2 * offset, w, h)
    cylinder(x + offset, y - offset, w, h)
    cylinder(x, y, w, h, title, sub)


def line(points, *, head=True, both=False, dashed=False):
    d = " ".join(f"{'M' if i == 0 else 'L'}{px},{py}" for i, (px, py) in enumerate(points))
    dash = ' stroke-dasharray="9 7"' if dashed else ""
    start = ' marker-start="url(#head)"' if both else ""
    end = ' marker-end="url(#head)"' if head else ""
    out.append(f'<path d="{d}" fill="none" stroke="{INK}" stroke-width="2.4"{dash}{start}{end}/>')


def arrow(points, **kw):
    line(points, **kw)


def person(x, y, color, outline, *, flip=False):
    """A seated figure facing right (or left with flip), about 110 x 150, top-left at (x, y)."""
    transform = f"translate({x + 110},{y}) scale(-1,1)" if flip else f"translate({x},{y})"
    g = [f'<g transform="{transform}" stroke-linecap="round" stroke-linejoin="round">']
    g.append('<path d="M16,58 L16,122 L70,122" fill="none" stroke="#5f5f5f" stroke-width="9"/>')  # chair
    g.append('<path d="M44,122 L44,146 M20,148 L68,148" fill="none" stroke="#5f5f5f" stroke-width="8"/>')

    def limb(d):  # a dark stroke, then the colour on top, so each limb gets an outline
        g.append(f'<path d="{d}" fill="none" stroke="{outline}" stroke-width="19"/>')
        g.append(f'<path d="{d}" fill="none" stroke="{color}" stroke-width="13"/>')

    limb("M44,108 L92,112 L96,142 L110,144")  # thigh, shin, foot
    g.append(
        f'<path d="M30,62 Q34,44 54,44 Q72,46 72,64 L66,114 L36,114 Z" fill="{color}" stroke="{outline}" stroke-width="3"/>'
    )  # torso
    limb("M58,62 L76,88 L102,80")  # arm
    g.append(f'<circle cx="58" cy="20" r="18" fill="{color}" stroke="{outline}" stroke-width="3"/>')
    g.append("</g>")
    out.extend(g)


def monitor(cx, y):
    w, h = 150, 108
    x = cx - w / 2
    out.append(
        f'<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="8" fill="#e4e4e4" stroke="#4a4a4a" stroke-width="2.5"/>'
    )
    out.append(
        f'<rect x="{x + 11}" y="{y + 11}" width="{w - 22}" height="{h - 26}" rx="3" fill="url(#screen)" '
        f'stroke="#3a3a3a" stroke-width="1.5"/>'
    )
    out.append(
        f'<rect x="{cx - 10}" y="{y + h}" width="20" height="14" fill="#cfcfcf" stroke="#4a4a4a" stroke-width="2"/>'
    )
    out.append(
        f'<rect x="{cx - 44}" y="{y + h + 13}" width="88" height="12" rx="5" fill="#dedede" stroke="#4a4a4a" stroke-width="2"/>'
    )


# ================= top lane: what you set up, once =================
caps(W - 30, 42, "SET UP · ONCE, ON YOUR COMPUTER · ABOUT 15 MIN", anchor="end")

# 1. clone the public repo
box(25, 50, 270, 72, "GitHub repo", "public · h1b-slot-caller")
monitor(480, 40)
arrow([(295, 86), (402, 86)])
step(334, 72, 1, "git clone")

# 3. run setup on your computer
person(55, 150, "#F4CB3B", "#5a4708")
text(110, 328, "You", size=19, weight="bold", halo=False)
text(110, 352, "needs git + Python 3.9+", size=14, fill=NOTE)
arrow([(185, 221), (338, 221)])
step(220, 207, 3, "run setup")
text(262, 245, "paste keys")

box(340, 185, 280, 72, "Your computer", "python3 -m slotwatch setup")
text(470, 290, "settings saved locally", size=14, fill=NOTE)
text(470, 311, "keys never touch disk", size=14, fill=NOTE)

# 2. accounts you create; their keys go into setup
badge(790, 87, 2)
caps(808, 92, "ACCOUNTS YOU CREATE", size=13)
box(760, 110, 300, 72, "Twilio", "phone number · SID · auth token")
box(760, 230, 300, 72, "Cloudflare", "free account · API token")
box(760, 350, 300, 72, "Telegram or ntfy", "optional · error messages")
for y in (146, 266, 386):
    line([(758, y), (700, y)], head=False)
line([(700, 146), (700, 386)], head=False)
arrow([(700, 221), (623, 221)])
text(661, 209, "keys")

# your steps, in one place
caps(40, 420, "YOUR STEPS", size=13)
step(66, 452, 1, "Clone the repo")
step(66, 482, 2, "Create Twilio + Cloudflare accounts")
step(66, 512, 3, "Run setup, paste your keys")
step(66, 542, 4, "Save the number as a favorite")

# the site being watched
stacked_cylinder(1265, 110, 240, 150, "checkvisaslots.com", "public visa pages")
text(1385, 292, "crowdsourced sightings", size=14, fill=NOTE)
text(1385, 313, "one page per visa type", size=14, fill=NOTE)
text(1385, 334, "read without a login", size=14, fill=NOTE)

# ================= lane divider =================
out.append(f'<line x1="30" y1="592" x2="{W - 30}" y2="592" stroke="#b9b9b9" stroke-width="2" stroke-dasharray="3 7"/>')

# ================= bottom lane: what runs 24/7, in your accounts =================
caps(W - 30, 635, "RUNS 24/7 · EVERY MINUTE", anchor="end")

group(40, 662, 870, 470)
caps(62, 692, "YOUR CLOUDFLARE ACCOUNT · FREE PLAN", fill="#9a5f24", size=13)
text(62, 714, "keeps running with your computer off", size=14, fill=NOTE, anchor="start", halo=False)

# setup deploys into your Cloudflare account (crosses the divider)
arrow([(590, 257), (700, 828)], both=True)
text(660, 505, "setup deploys code, keys", anchor="start")
text(660, 525, "and the 1-minute schedule", anchor="start")
text(660, 545, "status and logs come back", anchor="start")

box(80, 735, 260, 72, "Cron Trigger", "every minute")
arrow([(340, 782), (538, 855)])
text(405, 788, "starts a run", anchor="start")

box(540, 830, 320, 84, "Python Worker", "worker.py · slotwatch/core.py", title_size=22)

cylinder(85, 870, 250, 120, "Workers KV", "what it has seen")
arrow([(538, 895), (337, 895)], both=True)
text(438, 883, "state")
text(438, 919, "seen · calls")
text(210, 1022, "last sighting per post,", size=14, fill=NOTE)
text(210, 1043, "so old slots never ring", size=14, fill=NOTE)

box(540, 1040, 320, 70, "Secrets + settings", "Twilio keys · visa types · posts", title_size=17)
arrow([(700, 1038), (700, 916)], dashed=True)

# worker -> the site
arrow([(850, 828), (1262, 230)])
text(1076, 520, "reads each page", anchor="start")
text(1076, 540, "on every run", anchor="start")

# worker -> your Twilio number -> your phone
box(1010, 836, 290, 72, "Your Twilio number", "voice call · SMS")
arrow([(862, 872), (1008, 872)], both=True)
text(935, 860, "places the call")
text(935, 896, "call outcome")

person(1420, 790, "#E03B3B", "#5c0d0d", flip=True)
text(1475, 968, "You (phone)", size=19, weight="bold", halo=False)
arrow([(1302, 872), (1412, 872)])
text(1357, 841, "rings you,")
text(1357, 860, "reads posts 3×")

# worker -> error channel -> your phone
box(1010, 680, 290, 72, "Error messages", "Telegram · ntfy · SMS")
arrow([(862, 846), (1008, 734)])
text(945, 812, "on problems", anchor="start")
arrow([(1302, 716), (1475, 716), (1475, 786)])
text(1388, 704, "texts you")

badge(1336, 1000, 4)
text(1352, 1005, "save the number as a", anchor="start")
text(1352, 1025, "favorite, so it rings through", anchor="start")
text(1352, 1045, "Do Not Disturb", anchor="start")

svg = f"""<svg xmlns="http://www.w3.org/2000/svg" width="{W}" height="{H}" viewBox="0 0 {W} {H}" font-family="{FONT}">
<title>h1b-slot-caller: what you set up, and what runs 24/7</title>
<defs>
  <marker id="head" viewBox="0 0 12 12" refX="11" refY="6" markerWidth="11" markerHeight="11" markerUnits="userSpaceOnUse" orient="auto-start-reverse">
    <path d="M0,0 L12,6 L0,12 Z" fill="{INK}"/>
  </marker>
  <linearGradient id="screen" x1="0" y1="0" x2="1" y2="1">
    <stop offset="0" stop-color="#2D63C8"/><stop offset="0.55" stop-color="#5E93E6"/><stop offset="1" stop-color="#B9D3F6"/>
  </linearGradient>
</defs>
<rect width="{W}" height="{H}" fill="#ffffff"/>
{chr(10).join(out)}
</svg>
"""

target = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(__file__).with_name("architecture.svg")
target.write_text(svg, encoding="utf-8")
print(f"wrote {target}")
