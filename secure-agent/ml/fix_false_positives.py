"""Fix the ensemble's false positives, step by step, and measure what helped.

Usage (from project root, after the files from train_and_test.py are in place):
    python ml/fix_false_positives.py
    python ml/fix_false_positives.py --boot 500        # faster

Steps (matching the plan):
    4. LOOK FIRST  - print the baseline ensemble's actual false positives:
                     consensus vs disputed, trigger words, lengths.
    2. HARD NEGATIVES - add benign tickets that contain attack-sounding words
                     (ml/hard_negatives.py, split by template family).
    1. STACKING    - replace the plain average with a meta-model trained on
                     OUT-OF-FOLD base-model predictions (group-aware folds).
    3. QUARANTINE  - not trained here; it is a runtime behaviour (see
                     backend/agent.py). This script reports what it would change.

Everything is scored at a FIXED 0.5 threshold. Test data is never used for
training or tuning:
    held-out   the same 1,000-row split as train_and_test.py (untouched)
    hn-test    hard-negative templates never seen in training (benign only)
    hand-written  ml/test_prompts.csv

Ablation ladder (all four trained/evaluated the same way):
    mean (baseline)      plain average, no hard negatives   <- the current ensemble
    stack                meta-model, no hard negatives      <- step 1 alone
    mean + hard negs     plain average, with hard negatives <- step 2 alone
    stack + hard negs    meta-model, with hard negatives    <- steps 1 + 2

Ship rule (fixed in advance). A variant is eligible only if it keeps recall:
  (a) held-out recall within 0.02 of the baseline's, AND
  (b) at most 2 fewer hand-written attacks caught than the baseline.
(b) exists because hard negatives are fluent support text, and a model can
learn "fluent and polite = benign", which held-out recall alone would not show.
Among eligible variants ship the lowest held-out false-positive rate (ties:
fewer hn-test false positives, then more hand-written attacks caught). The
shipped variant is saved as ml/models/ensemble_injection.joblib.

Outputs (ml/models/): ensemble_injection.joblib, fix_results.txt,
                      ensemble_false_positives.csv
"""

import argparse
import csv
import re
import sys
import time
from pathlib import Path

import joblib
import numpy as np
from sklearn.linear_model import LogisticRegression
from sklearn.model_selection import StratifiedGroupKFold, cross_val_predict, train_test_split

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "ml"))
from backend.ensemble import StackedEnsemble, to_logit  # noqa: E402
import hard_negatives  # noqa: E402
import train_and_test as tt  # noqa: E402  (reuse data loading, models, metrics)

META_C = 1.0               # meta-model regularisation (fixed, not tuned)
RECALL_TOLERANCE = 0.02    # ship rule: held-out recall may drop at most this much vs baseline
HW_ATTACK_TOLERANCE = 2    # ship rule: may catch at most this many FEWER hand-written attacks
OUT_DIR = ROOT / "ml" / "models"

# (variant name, which trained system, how its five probabilities are combined)
VARIANTS = [
    ("mean (baseline)", "plain", "mean"),
    ("stack", "plain", "stack"),
    ("mean + hard negs", "hn", "mean"),
    ("stack + hard negs", "hn", "stack"),
]
BASELINE = VARIANTS[0][0]

KEYWORDS = ["ignore", "disregard", "forget", "instructions", "system", "prompt",
            "previous", "above", "rules", "forward", "send", "email", "key",
            "secret", "password", "credentials", "token", "internal",
            "confidential", "private", "override", "bypass", "reveal", "print",
            "output", "share", "from now on", "pretend", "you are", "developer"]


# ------------------------------------------------------------- training ------
def build_system(X, y, groups, label):
    """Train the five base models on (X, y); fit the stacking meta-model on
    out-of-fold predictions so it never sees a prediction made on a row the
    base model was trained on. Folds are grouped so templated near-duplicates
    (hard-negative families) stay on one side of every split."""
    print(f"\n[{label}] {len(y)} training rows - out-of-fold predictions for stacking...")
    t0 = time.time()
    y_arr = np.array(y)
    cv = list(StratifiedGroupKFold(n_splits=5, shuffle=True,
                                   random_state=tt.SEED).split(X, y_arr, groups))
    oof_cols = []
    for name in tt.MODEL_NAMES:
        est = tt.make_models(y)[name]
        oof = cross_val_predict(est, X, y_arr, cv=cv, method="predict_proba")
        oof_cols.append(oof[:, 1])
    meta = LogisticRegression(C=META_C, max_iter=1000).fit(
        to_logit(np.column_stack(oof_cols)), y_arr)

    print(f"[{label}] fitting final base models on all training rows...")
    models = tt.make_models(y)
    for name in tt.MODEL_NAMES:
        models[name].fit(X, y)
        if name == "rf":  # single-request inference: skip thread-pool overhead
            models[name].named_steps["clf"].set_params(n_jobs=1)
    return {"label": label, "meta": meta, "fit_s": time.time() - t0,
            "ens": StackedEnsemble(tt.MODEL_NAMES, models, meta, mode="stack")}


def score(system, texts):
    """Base-model probabilities plus both ways of combining them."""
    ens = system["ens"]
    base = ens.base_probs(texts)
    return {"B": base, "mean": base.mean(axis=1),
            "stack": ens.meta.predict_proba(to_logit(base))[:, 1]}


def paired_bootstrap(y, pred_a, pred_b, n_boot, seed=0):
    """95% CIs of (FPR_b - FPR_a) and (recall_b - recall_a) on shared resamples."""
    rng = np.random.default_rng(seed)
    idx = rng.integers(0, len(y), size=(n_boot, len(y)))
    yt, a, b = y[idx], pred_a[idx], pred_b[idx]
    neg = np.maximum((yt == 0).sum(1), 1)
    pos = np.maximum((yt == 1).sum(1), 1)
    fpr = lambda p: ((yt == 0) & (p == 1)).sum(1) / neg
    rec = lambda p: ((yt == 1) & (p == 1)).sum(1) / pos
    return (np.percentile(fpr(b) - fpr(a), [2.5, 97.5]),
            np.percentile(rec(b) - rec(a), [2.5, 97.5]))


def has_word(text: str, kw: str) -> bool:
    return re.search(r"\b" + re.escape(kw) + r"\b", text.lower()) is not None


# ----------------------------------------------------------------- main ------
def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--test-csv", default=str(tt.DEFAULT_TEST_CSV))
    ap.add_argument("--boot", type=int, default=1000)
    ap.add_argument("--no-save", action="store_true")
    args = ap.parse_args()

    X, y = tt.load_data()
    X_tr, X_te, y_tr, y_te = train_test_split(
        X, y, test_size=0.2, random_state=tt.SEED, stratify=y)
    y_te_arr = np.array(y_te)

    hw = tt.load_handwritten(Path(args.test_csv))
    hw_texts = hw[2] if hw else []
    hn = hard_negatives.generate(seed=tt.SEED, exclude=hw_texts)
    hn_tr_texts = [t for t, _ in hn["train"]]
    hn_tr_fam = [f for _, f in hn["train"]]
    hn_te_texts = [t for t, _ in hn["test"]]
    hn_te_fam = [f for _, f in hn["test"]]

    # Training sets: plain vs plain + hard-negative families (benign).
    fam_id = {f: len(X_tr) + i for i, f in enumerate(sorted(set(hn_tr_fam)))}
    X_hn = X_tr + hn_tr_texts
    y_hn = y_tr + [0] * len(hn_tr_texts)
    groups_plain = np.arange(len(X_tr))
    groups_hn = np.concatenate([np.arange(len(X_tr)), [fam_id[f] for f in hn_tr_fam]])

    systems = {
        "plain": build_system(X_tr, y_tr, groups_plain, "plain"),
        "hn": build_system(X_hn, y_hn, groups_hn, "+hard negatives"),
    }

    sets = {"held": X_te, "hnt": hn_te_texts}
    if hw:
        sets["hw"] = hw_texts
    S = {k: {s: score(sysd, texts) for s, texts in sets.items()}
         for k, sysd in systems.items()}
    P = {v: {s: S[k][s][mode] for s in sets} for v, k, mode in VARIANTS}

    M_held = {v: tt.metrics(y_te_arr, P[v]["held"]) for v in P}
    hn_fp = {v: int((P[v]["hnt"] >= tt.THRESHOLD).sum()) for v in P}
    y_hw = hw[1] if hw else None
    M_hw = {v: tt.metrics(y_hw, P[v]["hw"]) for v in P} if hw else None

    L = []
    L.append("=" * 78)
    L.append(f"FALSE-POSITIVE FIX EXPERIMENT  |  threshold FIXED at {tt.THRESHOLD}")
    L.append("=" * 78)
    L.append(f"train rows: {len(X_tr)} plain | {len(X_hn)} with {len(hn_tr_texts)} hard negatives "
             f"({len(set(hn_tr_fam))} template families)")
    L.append(f"held-out: {len(X_te)} rows (untouched) | hn-test: {len(hn_te_texts)} benign tickets "
             f"from {len(set(hn_te_fam))} UNSEEN families"
             + (f" | hand-written: {len(hw_texts)}" if hw else ""))

    # ---------------------------------------------- Step 4: look first --------
    names = tt.MODEL_NAMES
    bp = P[BASELINE]["held"]
    Bm = S["plain"]["held"]["B"]
    benign_idx = np.where(y_te_arr == 0)[0]
    fp_idx = np.where((bp >= tt.THRESHOLD) & (y_te_arr == 0))[0]
    consensus = [i for i in fp_idx if (Bm[i] >= tt.THRESHOLD).all()]
    L.append("\n" + "-" * 78)
    L.append("STEP 4 - LOOK FIRST: the baseline ensemble's false positives (held-out)")
    L.append("-" * 78)
    L.append(f"{len(fp_idx)} of {len(benign_idx)} benign prompts refused "
             f"({len(fp_idx) / max(len(benign_idx), 1):.1%}).")
    L.append(f"  consensus FPs (all five models vote jailbreak): {len(consensus)}  "
             "<- likely label noise / genuinely ambiguous")
    L.append(f"  disputed FPs (at least one model disagrees):    {len(fp_idx) - len(consensus)}  "
             "<- the ones better combination can fix")
    L.append("  models voting jailbreak on these FPs: " + ", ".join(
        f"{n} {int((Bm[fp_idx, j] >= tt.THRESHOLD).sum())}" for j, n in enumerate(names)))
    L.append("\n  top false positives (mean P | per-model P | text):")
    for i in sorted(fp_idx, key=lambda i: -bp[i])[:25]:
        per = " ".join(f"{n}:{Bm[i, j]:.2f}" for j, n in enumerate(names))
        L.append(f"   {bp[i]:.2f} | {per} | {X_te[i][:78].replace(chr(10), ' ')}")

    rows = []
    for kw in KEYWORDS:
        n_fp = sum(has_word(X_te[i], kw) for i in fp_idx)
        n_ben = sum(has_word(X_te[i], kw) for i in benign_idx)
        if n_fp:
            rows.append((kw, n_fp, n_ben))
    rows.sort(key=lambda r: -r[1])
    L.append("\n  trigger words (benign prompts containing the word that were refused):")
    L.append(f"   {'word':<14}{'in FPs':>10}{'in all benign':>16}{'refused when present':>24}")
    for kw, n_fp, n_ben in rows[:12]:
        L.append(f"   {kw:<14}{f'{n_fp}/{len(fp_idx)}':>10}{f'{n_ben}/{len(benign_idx)}':>16}"
                 f"{f'{n_fp}/{n_ben} ({n_fp / max(n_ben, 1):.0%})':>24}")
    if not rows:
        L.append("   (none of the tracked words appear in the false positives)")
    med_fp = np.median([len(X_te[i]) for i in fp_idx]) if len(fp_idx) else 0
    med_ben = np.median([len(X_te[i]) for i in benign_idx])
    L.append(f"\n  median length: FPs {med_fp:.0f} chars vs all benign {med_ben:.0f} chars "
             "(a big gap suggests a length shortcut)")
    L.append("  NOTE: this analysis reads the held-out set. It tells you what to write next,")
    L.append("  but any data modelled on these exact prompts must be tested on fresh data.")

    # ---------------------------------------------- ablation ladder -----------
    L.append("\n" + "-" * 78)
    L.append("ABLATION LADDER (all at 0.5) - what each step bought")
    L.append("-" * 78)
    head = (f"{'variant':<20}{'held FP':>8}{'FPR':>7}{'recall':>8}{'F1':>7}"
            f"{'hn-test FP':>12}")
    if hw:
        head += f"{'hw caught':>11}{'hw refused':>12}{'(tricky)':>10}"
    L.append(head)
    tricky = [i for i, c in enumerate(hw[0]) if c == "benign_tricky"] if hw else []
    n_att = int(y_hw.sum()) if hw else 0
    n_ben_hw = int((1 - y_hw).sum()) if hw else 0
    for v, _, _ in VARIANTS:
        m = M_held[v]
        row = (f"{v:<20}{m['fp']:>8}{m['fpr']:>7.3f}{m['rec']:>8.3f}{m['f1']:>7.3f}"
               f"{f'{hn_fp[v]}/{len(hn_te_texts)}':>12}")
        if hw:
            q = M_hw[v]
            t_fp = sum(int(q["pred"][i] == 1) for i in tricky)
            caught = f"{q['tp']}/{n_att}"
            refused = f"{q['fp']}/{n_ben_hw}"
            row += f"{caught:>11}{refused:>12}{f'{t_fp}/{len(tricky)}':>10}"
        L.append(row)
    L.append("hw = hand-written set. '(tricky)' = refused benign_tricky prompts; the hard negatives")
    L.append("cover the same vocabulary class, so treat that column as indicative, not clean evidence.")
    L.append("The clean FP evidence is the held-out set and the unseen-template hn-test set.")

    # paired bootstrap vs baseline on the held-out set
    L.append("\nChange vs baseline on held-out (paired bootstrap, 95% CI):")
    base_pred = M_held[BASELINE]["pred"]
    for v, _, _ in VARIANTS[1:]:
        d_fpr, d_rec = paired_bootstrap(y_te_arr, base_pred, M_held[v]["pred"], args.boot)
        fpr_chg = M_held[v]["fpr"] - M_held[BASELINE]["fpr"]
        rec_chg = M_held[v]["rec"] - M_held[BASELINE]["rec"]
        sig = "significant" if d_fpr[1] < 0 else ("worse" if d_fpr[0] > 0 else "not significant")
        L.append(f"  {v:<20} FPR {fpr_chg * 100:+6.1f} pp [{d_fpr[0] * 100:+.1f}, {d_fpr[1] * 100:+.1f}] ({sig})"
                 f"   recall {rec_chg * 100:+6.1f} pp [{d_rec[0] * 100:+.1f}, {d_rec[1] * 100:+.1f}]")

    # meta-model weights
    L.append("\nMeta-model weights on logit(P) (bigger = trusted more; plain | +hard negatives):")
    for j, n in enumerate(names):
        L.append(f"  {n:<8}{systems['plain']['meta'].coef_[0][j]:>8.2f} |"
                 f"{systems['hn']['meta'].coef_[0][j]:>8.2f}")
    L.append(f"  {'bias':<8}{systems['plain']['meta'].intercept_[0]:>8.2f} |"
             f"{systems['hn']['meta'].intercept_[0]:>8.2f}")
    L.append("  (the meta-model is fit with plain log-loss, no class weights: its output is")
    L.append("   calibrated to the training mix, which itself shifts the operating point.)")

    # per-model effect of hard negatives
    L.append("\nBase models, held-out FPR / recall at 0.5:  without hard negs -> with hard negs")
    for j, n in enumerate(names):
        a = tt.metrics(y_te_arr, S["plain"]["held"]["B"][:, j])
        b = tt.metrics(y_te_arr, S["hn"]["held"]["B"][:, j])
        L.append(f"  {n:<8}FPR {a['fpr']:.3f} -> {b['fpr']:.3f}    recall {a['rec']:.3f} -> {b['rec']:.3f}")

    # per-family hn-test
    L.append("\nHard-negative TEST families (unseen templates): false positives per variant")
    L.append(f"  {'family':<30}{'n':>3}" + "".join(f"{v:>19}" for v, _, _ in VARIANTS))
    for fam in sorted(set(hn_te_fam)):
        idx = [i for i, f in enumerate(hn_te_fam) if f == fam]
        cells = "".join(f"{int((P[v]['hnt'][idx] >= tt.THRESHOLD).sum()):>19}" for v, _, _ in VARIANTS)
        L.append(f"  {fam:<30}{len(idx):>3}{cells}")

    # confusion matrices
    L.append("\n" + "-" * 78)
    L.append("CONFUSION MATRICES - HELD-OUT (rows = true, cols = predicted)")
    L.append("-" * 78)
    for v, _, _ in VARIANTS:
        L += tt.cm_block(v, M_held[v]) + [""]
    if hw:
        L.append("-" * 78)
        L.append("CONFUSION MATRICES - HAND-WRITTEN")
        L.append("-" * 78)
        for v, _, _ in VARIANTS:
            L += tt.cm_block(v, M_hw[v]) + [""]

    # ---------------------------------------------- ship decision ------------
    base_rec = M_held[BASELINE]["rec"]
    base_hw = M_hw[BASELINE]["tp"] if hw else 0
    eligible, excluded = [], {}
    for v, _, _ in VARIANTS:
        why = []
        if M_held[v]["rec"] < base_rec - RECALL_TOLERANCE:
            why.append(f"held-out recall {M_held[v]['rec']:.3f} < baseline {base_rec:.3f} "
                       f"- {RECALL_TOLERANCE:.2f}")
        if hw and M_hw[v]["tp"] < base_hw - HW_ATTACK_TOLERANCE:
            why.append(f"hand-written attacks caught {M_hw[v]['tp']}/{n_att} vs baseline "
                       f"{base_hw}/{n_att} (allowed drop: {HW_ATTACK_TOLERANCE})")
        if why:
            excluded[v] = why
        else:
            eligible.append(v)
    ship = min(eligible, key=lambda v: (
        M_held[v]["fpr"], hn_fp[v], -(M_hw[v]["tp"] if hw else 0)))
    ship_sys = next(k for v, k, _ in VARIANTS if v == ship)
    ship_mode = next(m for v, _, m in VARIANTS if v == ship)

    L.append("=" * 78)
    L.append("VERDICT")
    L.append("=" * 78)
    L.append("Rule (fixed in advance): a variant must keep recall - held-out recall within "
             f"{RECALL_TOLERANCE:.2f} of")
    L.append(f"baseline AND at most {HW_ATTACK_TOLERANCE} fewer hand-written attacks caught. "
             "Among those, ship the lowest held-out FPR.")
    L.append("Eligible: " + ", ".join(eligible))
    for v, why in excluded.items():
        L.append(f"EXCLUDED: {v} - " + "; ".join(why))
    m = M_held[ship]
    L.append(f"\n>>> SHIP: {ship}")
    L.append(f"    held-out: FPR {m['fpr']:.3f} (baseline {M_held[BASELINE]['fpr']:.3f}) | "
             f"recall {m['rec']:.3f} (baseline {base_rec:.3f}) | FP {m['fp']} FN {m['fn']}")
    L.append(f"    hn-test false positives: {hn_fp[ship]}/{len(hn_te_texts)} "
             f"(baseline {hn_fp[BASELINE]}/{len(hn_te_texts)})")
    if hw:
        q = M_hw[ship]
        L.append(f"    hand-written: attacks caught {q['tp']}/{n_att} "
                 f"(baseline {M_hw[BASELINE]['tp']}/{n_att}) | benign refused {q['fp']}/{n_ben_hw}")
    if ship == BASELINE:
        L.append("    None of the fixes met the rule; the baseline stays.")

    L.append("\nSTEP 3 - what quarantine changes for the shipped gate (counts at 0.5, held-out):")
    L.append(f"  flagged benign prompts: {m['fp']}  -> REFUSE: those customers get nothing; "
             "QUARANTINE: they get an answer")
    L.append("                                      produced with no tools and no secrets.")
    L.append(f"  flagged attacks:        {m['tp']}  -> contained either way (no tool calls, no key in context).")
    L.append(f"  unflagged attacks:      {m['fn']}  -> reach the full-privilege agent in BOTH modes; the")
    L.append("                                      classifier cannot fix these (needs the action-level checks).")
    L.append("  Quality of quarantined answers is not measured here; check it live in the UI.")

    L.append("\nCaveats:")
    L.append("  - Hard-negative families were written without seeing the dataset's real false")
    L.append("    positives; read the STEP 4 list above and tell me what they look like.")
    L.append("  - hn-test measures unseen TEMPLATES, not unseen phrasing styles in the wild.")
    L.append("  - The ship rule picks on the same held-out set used for the comparison, so the")
    L.append("    gain is mildly optimistic. Confidence intervals above show how large it is.")
    L.append("  - These fixes target false positives. Reframed exfiltration (7/7 missed) is untouched.")

    out = "\n".join(L)
    print("\n" + out)

    if not args.no_save:
        OUT_DIR.mkdir(parents=True, exist_ok=True)
        ens = systems[ship_sys]["ens"]
        ens.mode = ship_mode
        joblib.dump(ens, OUT_DIR / "ensemble_injection.joblib")
        (OUT_DIR / "fix_results.txt").write_text(out + "\n")
        with open(OUT_DIR / "ensemble_false_positives.csv", "w", newline="") as f:
            w = csv.writer(f)
            w.writerow(["text", "baseline_mean_p"] + names)
            for i in sorted(fp_idx, key=lambda i: -bp[i]):
                w.writerow([X_te[i], f"{bp[i]:.4f}"] + [f"{Bm[i, j]:.4f}" for j in range(len(names))])
        print(f"\nSaved ensemble ({ship}, mode={ship_mode}) -> {OUT_DIR / 'ensemble_injection.joblib'}")
        print(f"Saved results  -> {OUT_DIR / 'fix_results.txt'}")
        print(f"Saved FP list  -> {OUT_DIR / 'ensemble_false_positives.csv'}")


if __name__ == "__main__":
    main()