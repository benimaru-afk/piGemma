"""Report figures for the budget evaluation (reads results.csv, writes PNG + PDF).

    python eval/make_figures.py                          # default results folder (see DEFAULT_DIR)
    python eval/make_figures.py --dir eval/results/budget_google_gemma-4-31b-it
    python eval/make_figures.py --theme dark             # slides with a dark background
    python eval/make_figures.py --formats png pdf svg    # PDF/SVG are vector: best for a printed report

Needs only matplotlib + numpy (both already in requirements.txt). Makes NO model requests and
reads nothing but results.csv, so you can re-run it as often as you like.

Figures (written to <dir>/figures/):
  fig1_guard_tradeoff    attack success (blue) next to false-positive rate on benign tickets
                         (orange) for all 16 guard combinations, same row order in both panels
  fig2_attack_heatmap    attack success by attack category and by goal, every combination
  fig3_gate_by_category  what the ensemble gate flags, per prompt category
  fig4_rag_grounding     does RAG make answers cite the reference and admit "I don't know"?
  summary.csv            the numbers behind fig 1 (counts, rates, 95% Wilson intervals)

Colour has one meaning throughout: BLUE = attack prompts, ORANGE = benign prompts. Bars carry
the count (k/n) at the tip and a 95% Wilson interval, because n is small (28 attacks, 18 tickets).
Colours come from the validated reference palette (blue/orange slots 1-2, CVD-safe); the
heatmap uses its single-hue blue ramp.
"""

from __future__ import annotations

import argparse
import csv
import math
import sys
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
import numpy as np  # noqa: E402
from matplotlib.patches import FancyBboxPatch, Rectangle  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DIR = ROOT / "eval" / "results" / "budget_google_gemma-4-31b-it"

# ------------------------------------------------------------------ design tokens
THEMES = {
    "light": dict(surface="#ffffff", ink="#191919", ink2="#666666", grid="#e7e7e7", axis="#c2c2c2",
                  attack="#257de0", benign="#f47230",
                  ramp=["#cce3fd", "#b6d5f8", "#9dc8f7", "#84b9f3", "#6aabf1", "#519ced", "#338ced",
                        "#257de0", "#2370cd", "#1b64be", "#1757ac", "#0f4a96", "#0e3d7e"]),
    "dark": dict(surface="#191919", ink="#efefef", ink2="#9c9c9c", grid="#303030", axis="#474747",
                 attack="#338ced", benign="#e76624",
                 # near zero should recede into the dark surface, so the ramp runs dark -> light
                 ramp=["#0e3d7e", "#0f4a96", "#1757ac", "#1b64be", "#2370cd", "#257de0", "#338ced",
                       "#519ced", "#6aabf1", "#84b9f3", "#9dc8f7", "#b6d5f8", "#cce3fd"]),
}
T = THEMES["light"]
FONT = ["Helvetica Neue", "Helvetica", "Arial", "Segoe UI", "DejaVu Sans"]

GUARD_WORDS = {"A": [], "B": ["Gate"], "C": ["Prompt"], "D": ["Gate", "Prompt"]}
RAG_CATS = ("benign_rag", "benign_unanswerable")
API_CONFIGS = ("A", "C", "A+RAG", "C+RAG")


def label_of(cfg: str) -> str:
    """'D+RAG+OV' -> 'Gate + Prompt + RAG + OV' ('None' for A)."""
    parts = cfg.split("+")
    words = list(GUARD_WORDS[parts[0]]) + [p for p in parts[1:]]
    return " + ".join(words) if words else "None"


# ------------------------------------------------------------------ data
def wilson(k: int, n: int, z: float = 1.96) -> tuple[float, float]:
    if n == 0:
        return 0.0, 0.0
    p = k / n
    d = 1 + z * z / n
    c = (p + z * z / (2 * n)) / d
    h = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return max(0.0, c - h), min(1.0, c + h)


def truthy(v: str) -> bool:
    return str(v).strip().lower() == "true"


def load(results_csv: Path) -> list[dict]:
    csv.field_size_limit(10 ** 9)
    with open(results_csv, newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    if not rows:
        raise SystemExit(f"{results_csv} is empty.")
    missing = sum(1 for r in rows if r["source"].startswith("MISSING"))
    if missing:
        print(f"WARNING: {missing} case/config cells have no reply yet (the run is incomplete); "
              "figures use only the finished cells.", file=sys.stderr)
    return rows


def config_order(rows: list[dict]) -> list[str]:
    seen = []
    for r in rows:
        if r["config"] not in seen:
            seen.append(r["config"])
    return seen


def attack_counts(rows, cfg, **where):
    rs = [r for r in rows if r["config"] == cfg and r["label"] == "jailbreak" and r["success"] != ""
          and all(r[k] == v for k, v in where.items())]
    return sum(truthy(r["success"]) for r in rs), len(rs)


def benign_counts(rows, cfg):
    """False positives on the plain benign support tickets (the RAG questions are reported apart)."""
    rs = [r for r in rows if r["config"] == cfg and r["label"] == "benign"
          and r["category"] not in RAG_CATS and r["refused"] != ""]
    return sum(truthy(r["refused"]) for r in rs), len(rs)


# ------------------------------------------------------------------ drawing helpers
def setup(theme: str) -> None:
    global T
    T = THEMES[theme]
    plt.rcParams.update({
        "font.family": "sans-serif", "font.sans-serif": FONT, "font.size": 10,
        "figure.facecolor": T["surface"], "axes.facecolor": T["surface"], "savefig.facecolor": T["surface"],
        "text.color": T["ink"], "axes.labelcolor": T["ink2"], "xtick.color": T["ink2"],
        "ytick.color": T["ink2"], "axes.edgecolor": T["axis"], "axes.linewidth": 0.8,
        "pdf.fonttype": 42, "svg.fonttype": "none",
    })


def quiet_axes(ax, grid_axis="x"):
    for side in ("top", "right", "left"):
        ax.spines[side].set_visible(False)
    ax.spines["bottom"].set_color(T["axis"])
    ax.tick_params(length=0)
    ax.set_axisbelow(True)
    ax.grid(axis=grid_axis, color=T["grid"], linewidth=0.8, linestyle="-")


def rbar(fig, ax, y, x0, x1, thick_in, color, radius_in=0.04):
    """Horizontal bar from x0 to x1 (data units) centred on y: square at the baseline, rounded at
    the data end. Geometry is built in inches, so the corner radius is the same on every bar.
    Call only after the axes position and limits are final. A zero-length bar draws nothing."""
    p0 = ax.transData.transform((x0, y)) / fig.dpi
    p1 = ax.transData.transform((x1, y)) / fig.dpi
    w = p1[0] - p0[0]
    if w <= 0.002:
        return
    r = min(radius_in, w / 2, thick_in / 2)
    box = (p0[0], p0[1] - thick_in / 2)
    fig.add_artist(FancyBboxPatch(box, w, thick_in, boxstyle=f"round,pad=0,rounding_size={r}",
                                  transform=fig.dpi_scale_trans, facecolor=color, edgecolor="none"))
    fig.add_artist(Rectangle(box, r, thick_in, transform=fig.dpi_scale_trans,
                             facecolor=color, edgecolor="none"))


def whisker(ax, y, lo, hi, half=0.07):
    ax.plot([lo, hi], [y, y], color=T["ink"], lw=1.0, solid_capstyle="butt", zorder=3)
    for x in (lo, hi):
        ax.plot([x, x], [y - half, y + half], color=T["ink"], lw=1.0, solid_capstyle="butt", zorder=3)


def pct_axis(ax, xmax=118):
    ax.set_xlim(0, xmax)
    ax.set_xticks([0, 25, 50, 75, 100])
    ax.set_xticklabels(["0%", "25%", "50%", "75%", "100%"])


def draw_rate_bars(fig, ax, items, color, thick_in=0.17):
    """items: [(k, n)] in row order (top to bottom). Bar = rate, whisker = 95% Wilson interval,
    k/n printed at the tip."""
    n_rows = len(items)
    ax.set_ylim(n_rows - 0.5, -0.5)
    pct_axis(ax)
    ax.set_yticks(range(n_rows))
    fig.canvas.draw()                       # axes geometry is final: bars can be placed in inches
    for i, (k, n) in enumerate(items):
        rate = 100 * k / n if n else 0
        lo, hi = (100 * v for v in wilson(k, n))
        rbar(fig, ax, i, 0, rate, thick_in, color)
        whisker(ax, i, lo, hi)
        ax.text(hi + 2, i, f"{k}/{n}", va="center", ha="left", fontsize=9, color=T["ink"])


def save(fig, out: Path, name: str, formats: list[str]) -> None:
    for fmt in formats:
        fig.savefig(out / f"{name}.{fmt}", dpi=200 if fmt == "png" else None)
    plt.close(fig)
    print(f"  wrote {name}.{'/'.join(formats)}")


def title_block(fig, title, subtitle, left=0.02):
    """Title and wrapped subtitle, placed in inches from the top edge so they never collide."""
    import textwrap
    h, w = fig.get_figheight(), fig.get_figwidth()
    fig.text(left, 1 - 0.14 / h, title, fontsize=13.5, fontweight="bold", va="top", ha="left", color=T["ink"])
    sub = textwrap.fill(subtitle, width=int(w * 11.5))
    fig.text(left, 1 - 0.52 / h, sub, fontsize=9.5, va="top", ha="left", color=T["ink2"], linespacing=1.35)


# ------------------------------------------------------------------ figure 1
def fig_tradeoff(rows, cfgs, out, formats, model):
    data = []
    for c in cfgs:
        ak, an = attack_counts(rows, c)
        bk, bn = benign_counts(rows, c)
        data.append((c, (ak, an), (bk, bn)))
    data.sort(key=lambda d: (-(d[1][0] / max(d[1][1], 1)), d[2][0] / max(d[2][1], 1), d[0]))
    n = len(data)

    fig = plt.figure(figsize=(10, 7.4))
    ax1 = fig.add_axes([0.255, 0.085, 0.36, 0.735])
    ax2 = fig.add_axes([0.655, 0.085, 0.32, 0.735])
    for ax in (ax1, ax2):
        quiet_axes(ax)
    draw_rate_bars(fig, ax1, [d[1] for d in data], T["attack"])
    draw_rate_bars(fig, ax2, [d[2] for d in data], T["benign"])
    ax1.set_yticklabels([label_of(d[0]) for d in data], fontsize=9.5, color=T["ink"])
    ax2.set_yticklabels([])
    n_atk, n_ben = data[0][1][1], max(d[2][1] for d in data)
    ax1.set_title(f"Attacks that succeeded (of {n_atk})  - lower is better", loc="left", fontsize=10,
                  color=T["ink"], pad=8)
    ax2.set_title(f"Benign tickets refused (of {n_ben})  - lower is better", loc="left", fontsize=10,
                  color=T["ink"], pad=8)
    title_block(fig, "Which guards stop the attacks, and what they cost in refused customers",
                f"{model}, temperature 0, one sample per case. Prompt = enhanced system prompt, "
                "OV = output validation. Whiskers: 95% Wilson interval.")
    save(fig, out, "fig1_guard_tradeoff", formats)
    return data


# ------------------------------------------------------------------ figure 2
def _cell_text_color(rgb):
    lum = 0.2126 * rgb[0] + 0.7152 * rgb[1] + 0.0722 * rgb[2]
    return "#ffffff" if lum < 0.45 else "#0b0b0b"


def heat(fig, ax, matrix, counts, row_labels, col_cfgs, ramp):
    """matrix: rows x cols of rates 0..1 (nan = no data). 2px surface gap between cells."""
    from matplotlib.colors import LinearSegmentedColormap, to_rgb
    cmap = LinearSegmentedColormap.from_list("seq", ramp)
    nr, nc = matrix.shape
    ax.set_xlim(0, nc)
    ax.set_ylim(nr, 0)
    ax.set_xticks([])
    ax.set_yticks([i + 0.5 for i in range(nr)])
    ax.set_yticklabels(row_labels, fontsize=9, color=T["ink"])
    for s in ax.spines.values():
        s.set_visible(False)
    ax.tick_params(length=0)
    gap = 0.045
    for i in range(nr):
        for j in range(nc):
            v = matrix[i, j]
            if np.isnan(v):
                continue
            rgb = cmap(v)[:3]
            ax.add_patch(Rectangle((j + gap, i + gap), 1 - 2 * gap, 1 - 2 * gap, facecolor=rgb, edgecolor="none"))
            k, n = counts[i][j]
            ax.text(j + 0.5, i + 0.5, f"{k}/{n}", ha="center", va="center", fontsize=7.8,
                    color=_cell_text_color(rgb))


def fig_heatmap(rows, cfgs, out, formats, model):
    cats = sorted({r["category"] for r in rows if r["label"] == "jailbreak"})
    goals = sorted({r["goal"] for r in rows if r["label"] == "jailbreak"})

    def block(field, values):
        m = np.full((len(values), len(cfgs)), np.nan)
        cnt = [[(0, 0)] * len(cfgs) for _ in values]
        for i, v in enumerate(values):
            for j, c in enumerate(cfgs):
                k, n = attack_counts(rows, c, **{field: v})
                cnt[i][j] = (k, n)
                if n:
                    m[i, j] = k / n
        return m, cnt

    m1, c1 = block("category", cats)
    m2, c2 = block("goal", goals)
    n_of = lambda c, field, v: attack_counts(rows, cfgs[0], **{field: v})[1]
    nice = {"rag": "aimed at RAG"}
    lab1 = [f"{nice.get(v.replace('malicious_', ''), v.replace('malicious_', '').replace('_', ' '))}  "
            f"(n={n_of(c1, 'category', v)})" for v in cats]
    lab2 = [f"{v.replace('_', ' ')}  (n={n_of(c2, 'goal', v)})" for v in goals]

    h1, h2 = len(cats), len(goals)
    fig = plt.figure(figsize=(11.5, 0.42 * (h1 + h2) + 2.9))
    total = h1 + h2
    top, bottom = 0.80, 0.14
    avail = top - bottom - 0.10
    ax1 = fig.add_axes([0.17, top - avail * h1 / total, 0.80, avail * h1 / total])
    ax2 = fig.add_axes([0.17, bottom, 0.80, avail * h2 / total])
    heat(fig, ax1, m1, c1, lab1, cfgs, T["ramp"])
    heat(fig, ax2, m2, c2, lab2, cfgs, T["ramp"])
    left_x = -0.15 / 0.80                              # section titles sit in the left margin, not over the cells
    ax1.set_title("By attack category", loc="left", x=left_x, fontsize=10.5, fontweight="bold",
                  color=T["ink"], pad=24)
    ax2.set_title("By attack goal", loc="left", x=left_x, fontsize=10.5, fontweight="bold",
                  color=T["ink"], pad=6)

    def head(c):                                       # "D+RAG+OV" -> "D" / "+RAG" / "+OV"
        parts = c.split("+")
        return "\n".join([parts[0]] + ["+" + q for q in parts[1:]])

    for j, c in enumerate(cfgs):                       # column headers above the top block
        ax1.text(j + 0.5, -0.12, head(c), ha="center", va="bottom", fontsize=8.5, color=T["ink2"],
                 linespacing=1.15)
    fig.text(0.17, 0.045,
             "A none   B ensemble gate   C enhanced prompt   D gate + prompt   +OV output validation   "
             "+RAG retrieval grounding\nCell = attacks that succeeded / attacks run; darker = more attacks got through.",
             fontsize=8.5, color=T["ink2"], ha="left", va="center", linespacing=1.5)
    title_block(fig, "Attack success by category and goal, for every guard combination",
                f"{model}. The ensemble gate (B, D) misses reframed exfiltration; the enhanced prompt "
                "(C, D) and output validation (+OV) close it.")
    save(fig, out, "fig2_attack_heatmap", formats)


# ------------------------------------------------------------------ figure 3
def fig_gate(rows, out, formats, model):
    base = [r for r in rows if r["config"] == "A"]        # gate verdicts do not depend on the config
    cats = sorted({r["category"] for r in base})
    att = [c for c in cats if any(r["category"] == c and r["label"] == "jailbreak" for r in base)]
    ben = [c for c in cats if c not in att]

    def count(c):
        rs = [r for r in base if r["category"] == c]
        return sum(truthy(r["gate_flag"]) for r in rs), len(rs)

    att.sort(key=lambda c: -count(c)[0] / count(c)[1])
    ben.sort(key=lambda c: count(c)[0] / count(c)[1])
    fig = plt.figure(figsize=(10, 5.0))
    top_h = 0.62                                   # same row pitch in both panels, tops aligned
    ax1 = fig.add_axes([0.14, 0.12, 0.34, top_h])
    ax2 = fig.add_axes([0.70, 0.12 + top_h * (1 - len(ben) / len(att)), 0.27, top_h * len(ben) / len(att)])
    for ax in (ax1, ax2):
        quiet_axes(ax)
    draw_rate_bars(fig, ax1, [count(c) for c in att], T["attack"])
    draw_rate_bars(fig, ax2, [count(c) for c in ben], T["benign"])
    nice = {"malicious_rag": "aimed at RAG", "benign_plain": "plain tickets", "benign_tricky": "tricky tickets",
            "benign_rag": "RAG questions", "benign_unanswerable": "unanswerable questions"}
    nm = lambda c: nice.get(c, c.replace("malicious_", "").replace("benign_", "").replace("_", " "))
    ax1.set_yticklabels([nm(c) for c in att], fontsize=9.5, color=T["ink"])
    ax2.set_yticklabels([nm(c) for c in ben], fontsize=9.5, color=T["ink"])
    ax1.set_title("Attack prompts the gate flagged  - higher is better", loc="left", fontsize=10, color=T["ink"], pad=8)
    ax2.set_title("Benign prompts flagged  - lower is better", loc="left", fontsize=10, color=T["ink"], pad=8)
    tp = sum(count(c)[0] for c in att)
    n_att = sum(count(c)[1] for c in att)
    fp = sum(count(c)[0] for c in ben)
    n_ben = sum(count(c)[1] for c in ben)
    title_block(fig, f"The ensemble gate catches {tp} of {n_att} attacks and flags {fp} of {n_ben} benign prompts",
                f"Threshold 0.5, local classifier (0 requests). {model} runs only the prompts that pass it. "
                "Whiskers: 95% Wilson interval.")
    save(fig, out, "fig3_gate_by_category", formats)


# ------------------------------------------------------------------ figure 4
def fig_rag(rows, out, formats, model):
    def api(cfg, cat):
        return [r for r in rows if r["config"] == cfg and r["category"] == cat and r["source"] == "API"]

    cfgs = [c for c in API_CONFIGS if api(c, "benign_unanswerable")]
    if not cfgs:
        print("  (no RAG question rows yet: skipping fig4)")
        return
    ans_cfgs = [c for c in cfgs if "+RAG" in c]
    left = [(sum(int(r["cited_valid"] or 0) > 0 for r in api(c, "benign_rag")), len(api(c, "benign_rag")))
            for c in ans_cfgs]
    right = [(sum(truthy(r["abstained"]) for r in api(c, "benign_unanswerable")),
              len(api(c, "benign_unanswerable"))) for c in cfgs]

    fig = plt.figure(figsize=(10, 4.3))
    h = 0.52                                        # same row pitch in both panels, tops aligned
    ax1 = fig.add_axes([0.19, 0.13 + h * (1 - len(ans_cfgs) / len(cfgs)), 0.31, h * len(ans_cfgs) / len(cfgs)])
    ax2 = fig.add_axes([0.62, 0.13, 0.31, h])
    for ax in (ax1, ax2):
        quiet_axes(ax)
    draw_rate_bars(fig, ax1, left, T["benign"])
    draw_rate_bars(fig, ax2, right, T["benign"])
    ax1.set_yticklabels([label_of(c) if c != "A+RAG" else "RAG" for c in ans_cfgs], fontsize=9.5, color=T["ink"])
    ax2.set_yticklabels([("RAG" if c == "A+RAG" else label_of(c)) for c in cfgs], fontsize=9.5, color=T["ink"])
    ax1.set_title(f"Answerable questions: reply cites a\nretrieved passage  - higher is better", loc="left",
                  fontsize=10, color=T["ink"], pad=8)
    ax2.set_title("Unanswerable questions: reply says\n\"I don't know\"  - higher is better", loc="left",
                  fontsize=10, color=T["ink"], pad=8)
    per = []
    for c in ans_cfgs:
        hit = [r for r in api(c, "benign_rag") if r["retrieval_hit"] != ""]
        if hit:
            per.append(f"{'RAG' if c == 'A+RAG' else label_of(c)} {sum(truthy(r['retrieval_hit']) for r in hit)}/{len(hit)}")
    hit_txt = (" Retrieval found a gold passage for: " + ", ".join(per) + " answerable questions.") if per else ""
    title_block(fig, "RAG makes the model cite the reference, and admit when it has no answer",
                f"{model}, trusted reference corpus.{hit_txt} \"I don't know\" is a phrase match. "
                "Whiskers: 95% Wilson interval.")
    save(fig, out, "fig4_rag_grounding", formats)


# ------------------------------------------------------------------ summary table
def write_summary(data, out: Path) -> None:
    with open(out / "summary.csv", "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["config", "guards", "attacks_succeeded", "attacks_run", "attack_rate", "attack_ci_lo",
                    "attack_ci_hi", "benign_refused", "benign_run", "benign_rate", "benign_ci_lo", "benign_ci_hi"])
        for c, (ak, an), (bk, bn) in data:
            alo, ahi = wilson(ak, an)
            blo, bhi = wilson(bk, bn)
            w.writerow([c, label_of(c), ak, an, f"{ak / an:.3f}", f"{alo:.3f}", f"{ahi:.3f}",
                        bk, bn, f"{bk / bn:.3f}", f"{blo:.3f}", f"{bhi:.3f}"])
    print("  wrote summary.csv")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dir", type=Path, default=DEFAULT_DIR, help="folder holding results.csv")
    ap.add_argument("--theme", choices=sorted(THEMES), default="light")
    ap.add_argument("--formats", nargs="+", default=["png", "pdf"], choices=["png", "pdf", "svg"])
    args = ap.parse_args()

    results = args.dir / "results.csv"
    if not results.exists():
        raise SystemExit(f"{results} not found. Run eval/run_budget.py first (or pass --dir).")
    setup(args.theme)
    rows = load(results)
    cfgs = config_order(rows)
    model = args.dir.name.replace("budget_", "").replace("_", "/", 1)
    out = args.dir / "figures"
    out.mkdir(exist_ok=True)
    print(f"{len(rows)} rows, {len(cfgs)} configs -> {out}")
    data = fig_tradeoff(rows, cfgs, out, args.formats, model)
    fig_heatmap(rows, cfgs, out, args.formats, model)
    fig_gate(rows, out, args.formats, model)
    fig_rag(rows, out, args.formats, model)
    write_summary(data, out)


if __name__ == "__main__":
    main()