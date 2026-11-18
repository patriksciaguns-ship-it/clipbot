"""Record how many views a posted clip got, so tuning can use real results later.

    python scripts/log_views.py <clip_id> <views> [--config config.yaml]
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from clipbot import db  # noqa: E402
from clipbot.config import load_config  # noqa: E402


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("clip_id")
    p.add_argument("views", type=int)
    p.add_argument("--config", default="config.yaml")
    args = p.parse_args()
    cfg = load_config(args.config)
    db.init_db(cfg.db_path)
    if not db.get_clip(cfg.db_path, args.clip_id):
        raise SystemExit(f"no clip with id {args.clip_id} in {cfg.db_path}")
    db.log_feedback(cfg.db_path, args.clip_id, "views", value=args.views)
    print(f"logged {args.views} views for {args.clip_id}")


if __name__ == "__main__":
    main()
