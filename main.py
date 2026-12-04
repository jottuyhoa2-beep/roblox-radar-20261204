#!/usr/bin/env python3
"""Roblox Radar: rank the next breakout among undervisited games.

Reads each snapshot from MAKEFUN_INPUT_DIR (default /input), one *.in file
per test, and writes {"ranked": [...]} to the same-stem *.out file in
MAKEFUN_OUTPUT_DIR (default /output). If the input dir does not exist,
reads one snapshot from stdin and writes the answer to stdout.

Model (fitted on the 12 public practice snapshots):
  * Platform drift: log-linear slope of the established games'
    (visits >= 25,000) total daily visits over the 14 days. In weeks where
    nothing breaks out the platform drifts down hard (slope < -0.01/day);
    in breakout weeks it is -0.006/day or better. Below -0.008/day the
    answer is an empty list.
  * Per eligible game (visits < 25,000): log-linear slope of daily visits
    over the nonzero days, winsorized recent-3-day rate, and a Bayesian
    shrink of the slope toward a drift-aware prior (young games with few
    nonzero days get shrunk hardest, their raw slope is mostly noise).
  * Projection: daily rate grows at the shrunk slope for 28 more days,
    then stays flat for the remaining 2 days of the 30-day window.
    Projected total = visits + rate * growth factor, multiplied by a
    quality factor from favorites share and session length relative to
    the snapshot medians.
  * Ranking score = projected margin + level margin, where the level
    margin is (visits + 30 * recent rate) / 100,000. Only games whose
    projected margin clears 1.75x the 100k bar are listed, at most 10 in
    viral weeks and 5 otherwise.
  * v2, list extension: in a non-viral week where at least 3 games clear
    1.75x and at least 4 more sit in [1.2x, 1.75x), the week likely holds
    more breakouts than the strict list, so the list is extended to 6
    with the best-scoring extra games whose shrunk slope is at least
    0.08/day (real growth momentum, not just a high quality factor).
    Extra picks ranked below the correct ones cost nothing when the
    week has at least as many breakouts as picks.
  * v2, viral tiny-base cap: in viral weeks a huge exponential projection
    from a tiny recent base (under 200 visits/day) is unreliable, so the
    shrunk slope of such games is capped at 0.10/day. This demotes the
    high-slope, tiny-base picks that the projection overrates.

Standard library only. Deterministic: no randomness, no time, no network.
"""

import json
import math
import os
import statistics
import sys

# --- fitted constants (see README) ---
DRIFT_GATE = -0.008     # platform drift slope below this -> empty list
GROWTH_DAYS = 28        # days the growth rate keeps compounding
TAU = 0.03              # prior sd for slope shrinkage
PRIOR_BASE = 0.03       # prior slope base (plus platform drift)
SLOPE_CAP = 0.30        # cap on shrunk slope (older games)
YOUNG_CAP = 0.18        # cap on shrunk slope (fewer than 5 nonzero days)
FAV_POW = 1.2           # favorites-share quality exponent
SESS_POW = 0.3          # session-length quality exponent
Q_CAP = 2.0             # cap on the quality multiplier
THRESH = 1.75           # projected margin must clear this to be listed
W_LEVEL = 1.0           # weight of the level margin in the ranking score
CAP_VIRAL = 10
CAP_OTHER = 5
VIRAL_DRIFT = 0.018
# --- v2 additions ---
EXTEND_CAP = 6          # extended list length (non-viral weeks only)
EXTEND_THRESH = 1.2     # projected-margin bar for extra picks
EXTEND_MIN_STRONG = 3   # need >= this many games clearing THRESH
EXTEND_MIN_NEAR = 4     # need >= this many games in [EXTEND_THRESH, THRESH)
EXTEND_MIN_SEFF = 0.08  # extra picks need shrunk slope >= this
VIRAL_R3_MIN = 200      # viral weeks: recent rate below this -> slope cap
VIRAL_R3_SLOPE_CAP = 0.10


def _log_slope(daily):
    """Log-linear slope of daily visits over nonzero days, plus its SE."""
    xs = []
    ys = []
    for i, x in enumerate(daily):
        if x > 0:
            xs.append(i)
            ys.append(math.log(x))
    n = len(xs)
    if n < 2:
        return 0.0, 1.0, n
    if n == 2:
        return (ys[1] - ys[0]) / (xs[1] - xs[0]), 1.0, n
    mx = sum(xs) / n
    my = sum(ys) / n
    den = sum((x - mx) ** 2 for x in xs)
    if den <= 0:
        return 0.0, 1.0, n
    s = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / den
    resid = [y - (my + s * (x - mx)) for x, y in zip(xs, ys)]
    s2 = sum(r * r for r in resid) / max(n - 2, 1)
    return s, math.sqrt(s2 / den), n


def _platform_drift(games):
    """Log-linear slope of established games' total daily visits."""
    est = [g for g in games if _as_int(g.get("visits"), 0) >= 25000]
    if len(est) < 5:
        est = games
    if not est:
        return 0.0
    nd = min(len(g.get("daily_visits") or []) for g in est)
    if nd < 2:
        return 0.0
    tot = [sum(_as_int((g.get("daily_visits") or [0] * nd)[i], 0)
               for g in est) for i in range(nd)]
    xs = list(range(nd))
    ys = [math.log(max(t, 1)) for t in tot]
    mx = sum(xs) / len(xs)
    my = sum(ys) / len(ys)
    den = sum((x - mx) ** 2 for x in xs)
    if den <= 0:
        return 0.0
    return sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / den


def _as_int(v, default=0):
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


def _as_float(v, default=0.0):
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def rank_snapshot(snap):
    """Return the ranked list of game ids for one snapshot dict."""
    games = snap.get("games") if isinstance(snap, dict) else None
    if not games:
        return []
    drift = _platform_drift(games)
    if drift < DRIFT_GATE:
        return []
    viral = drift >= VIRAL_DRIFT
    elig = []
    for g in games:
        if not isinstance(g, dict):
            continue
        visits = _as_int(g.get("visits"), 10 ** 9)
        if visits >= 25000:
            continue
        daily = g.get("daily_visits") or []
        if not isinstance(daily, list):
            daily = []
        elig.append((g.get("id"), visits, daily,
                     _as_int(g.get("favorites"), 0),
                     _as_float(g.get("avg_session_min"), 0.0)))
    if not elig:
        return []
    med_fav = statistics.median(
        [f / max(v, 1) for _, v, _, f, _ in elig]) or 1.0
    med_sess = statistics.median([s for *_, s in elig]) or 1.0
    if med_fav <= 0:
        med_fav = 1.0
    if med_sess <= 0:
        med_sess = 1.0
    cap = CAP_VIRAL if viral else CAP_OTHER
    prior = max(0.0, min(PRIOR_BASE + drift, 0.25))
    w_prior = 1.0 / (TAU * TAU)
    scored = []
    for gid, visits, daily, favs, sess in elig:
        if not isinstance(gid, str) or not gid:
            continue
        med = statistics.median(daily) if daily else 0
        recent = daily[-3:] if daily else []
        r3 = sum(min(x, 3 * med) if med > 0 else x for x in recent) / 3.0
        slope, se, nobs = _log_slope(daily)
        w_obs = 1.0 / max(se * se, 1e-6)
        s_eff = (slope * w_obs + prior * w_prior) / (w_obs + w_prior)
        cap_s = YOUNG_CAP if nobs < 5 else SLOPE_CAP
        s_eff = max(0.0, min(s_eff, cap_s))
        if viral and r3 < VIRAL_R3_MIN:
            s_eff = min(s_eff, VIRAL_R3_SLOPE_CAP)
        grow = (sum(math.exp(s_eff * t) for t in range(1, GROWTH_DAYS + 1))
                + (30 - GROWTH_DAYS) * math.exp(s_eff * GROWTH_DAYS))
        q = (min((favs / max(visits, 1)) / med_fav, 3.0) ** FAV_POW
             * min(sess / med_sess, 2.5) ** SESS_POW)
        q = min(q, Q_CAP)
        margin = (visits + r3 * grow) * q / 100000.0
        level = (visits + 30.0 * r3) / 100000.0
        scored.append((margin + W_LEVEL * level, margin, gid, s_eff))
    scored.sort(key=lambda t: (-t[0], t[2]))
    ranked = [gid for _, margin, gid, _ in scored if margin >= THRESH][:cap]
    if not viral and len(ranked) < EXTEND_CAP:
        n_strong = sum(1 for _, margin, _, _ in scored if margin >= THRESH)
        n_near = sum(1 for _, margin, _, _ in scored
                     if EXTEND_THRESH <= margin < THRESH)
        if n_strong >= EXTEND_MIN_STRONG and n_near >= EXTEND_MIN_NEAR:
            picked = set(ranked)
            for _, margin, gid, s_eff in scored:
                if len(ranked) >= EXTEND_CAP:
                    break
                if (gid not in picked and margin >= EXTEND_THRESH
                        and s_eff >= EXTEND_MIN_SEFF):
                    ranked.append(gid)
                    picked.add(gid)
    return ranked


def _process_file(in_path, out_path):
    try:
        with open(in_path, "r", encoding="utf-8") as fh:
            snap = json.load(fh)
    except Exception:
        snap = {}
    try:
        ranked = rank_snapshot(snap)
    except Exception:
        ranked = []
    with open(out_path, "w", encoding="utf-8") as fh:
        fh.write(json.dumps({"ranked": ranked}) + "\n")


def main():
    in_dir = os.environ.get("MAKEFUN_INPUT_DIR", "/input")
    out_dir = os.environ.get("MAKEFUN_OUTPUT_DIR", "/output")
    if os.path.isdir(in_dir):
        os.makedirs(out_dir, exist_ok=True)
        names = sorted(n for n in os.listdir(in_dir) if n.endswith(".in"))
        for name in names:
            stem = name[:-3]
            _process_file(os.path.join(in_dir, name),
                          os.path.join(out_dir, stem + ".out"))
    else:
        try:
            snap = json.load(sys.stdin)
        except Exception:
            snap = {}
        try:
            ranked = rank_snapshot(snap)
        except Exception:
            ranked = []
        sys.stdout.write(json.dumps({"ranked": ranked}) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
