"""Suggest new thresholds from your approve/reject history.

    python scripts/tune_thresholds.py [--config config.yaml]

Looks at every clip you approved or rejected in the dashboard and asks:
- min_virality: what's the lowest writer score among clips you approved? Raising the bar to just
  under that would have hidden the junk you rejected without losing the ones you liked.
- spike_zscore: same idea for the detector's spike score.
It only prints suggestions; edit config.yaml yourself.
"""
from __future__ import annotations

import argparse
import statistics
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from clipbot import db  # noqa: E402
from clipbot.config import load_config  # noqa: E402

MIN_DECISIONS = 10


def best_cutoff(approved: list[float], rejected: list[float]) -> tuple[float, int, int]:
    """Pick the cutoff that keeps the most approved and drops the most rejected clips.
    Returns (cutoff, approved_kept, rejected_dropped)."""
    candidates = sorted(set(approved + rejected))
    best = (candidates[0], len(approved), 0)
    best_score = len(approved)
    for c in candidates:
        kept = sum(a >= c for a in approved)
        dropped = sum(r < c for r in rejected)
        if kept + dropped > best_score:
            best, best_score = (c, kept, dropped), kept + dropped
    return best


def report(name: str, current: float, approved: list[float], rejected: list[float]) -> None:
    print(f"\n{name} (current: {current})")
    if not approved or not rejected:
        print("  need both approved and rejected clips to suggest anything")
        return
    print(f"  approved: n={len(approved)} median={statistics.median(approved):.2f} min={min(approved):.2f}")
    print(f"  rejected: n={len(rejected)} median={statistics.median(rejected):.2f} max={max(rejected):.2f}")
    cut, kept, dropped = best_cutoff(approved, rejected)
    print(f"  suggested: {cut:.2f}  (keeps {kept}/{len(approved)} approved, "
          f"filters {dropped}/{len(rejected)} rejected)")


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--config", default="config.yaml")
    cfg = load_config(p.parse_args().config)
    db.init_db(cfg.db_path)

    with db.connect(cfg.db_path) as conn:
        rows = conn.execute(
            """SELECT f.decision, c.virality_score, c.spike_score
               FROM feedback f JOIN clips c ON c.id = f.clip_id
               WHERE f.decision IN ('approved', 'rejected')"""
        ).fetchall()

    print(f"{len(rows)} decisions in {cfg.db_path}")
    if len(rows) < MIN_DECISIONS:
        print(f"Review at least {MIN_DECISIONS} clips in the dashboard first.")
        return

    def col(decision: str, i: int) -> list[float]:
        return [r[i] for r in rows if r[0] == decision and r[i] is not None]

    report("min_virality", cfg.thresholds.min_virality, col("approved", 1), col("rejected", 1))
    report("spike_zscore", cfg.thresholds.spike_zscore, col("approved", 2), col("rejected", 2))
    print("\nNote: clips the writer auto-rejected never reach you, so min_virality can only be "
          "suggested upward from here. Lower it manually if the queue feels too empty.")


if __name__ == "__main__":
    main()
