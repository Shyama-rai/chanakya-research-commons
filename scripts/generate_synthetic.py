"""
Generate synthetic university activity (members, posts, comments, saves, views, searches...).

    python scripts/generate_synthetic.py                 # seed 42, default sizes
    python scripts/generate_synthetic.py --seed 7
    python scripts/generate_synthetic.py --replace       # delete previous synthetic data first

Requires papers in the database (run scripts/ingest.py first). Ground-truth labels
are written to data/ground_truth/ground_truth.json, NOT to the database.
Synthetic members log in with the password in .env (SYNTHETIC_PASSWORD).
"""
import argparse
import json
import os
import secrets
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app import app  # noqa: E402
from modules import synthetic  # noqa: E402


def main(argv=None):
    parser = argparse.ArgumentParser(description="Synthetic university activity generator")
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--replace", action="store_true", help="remove existing synthetic data first")
    parser.add_argument("--posts", type=int)
    parser.add_argument("--comments", type=int)
    parser.add_argument("--views", type=int)
    parser.add_argument("--searches", type=int)
    parser.add_argument("--saves", type=int)
    args = parser.parse_args(argv)

    cfg = synthetic.SynthConfig(seed=args.seed)
    for name in ("posts", "comments", "views", "searches", "saves"):
        if getattr(args, name) is not None:
            setattr(cfg, name, getattr(args, name))

    with app.app_context():
        if args.replace:
            users, dups = synthetic.clear_synthetic()
            print(f"Removed {users} synthetic members and {dups} planted duplicate papers.")
        password = app.config.get("SYNTHETIC_PASSWORD")
        generated_password = not password
        if generated_password:
            password = secrets.token_urlsafe(9)
        gt_path = os.path.join(app.config["GROUND_TRUTH_DIR"], "ground_truth.json")
        try:
            summary, _ = synthetic.generate(cfg, password, gt_path)
        except RuntimeError as exc:
            print("ERROR:", exc)
            return 1
        admin_email = synthetic.ensure_demo_admin(password).email
    print(json.dumps(summary, indent=2))
    print(f"\nGround truth written to {os.path.relpath(gt_path)}")
    print(f"Demo administrator: {admin_email} (same password as the synthetic members)")
    if generated_password:
        print(f"Synthetic members' password (shown once; set SYNTHETIC_PASSWORD in .env to choose your own): {password}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
