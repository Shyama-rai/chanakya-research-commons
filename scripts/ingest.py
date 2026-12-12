"""
F4 ingestion command-line tool.

    python scripts/ingest.py refresh                  # incremental fetch from all sources + export
    python scripts/ingest.py refresh --sources openalex,rss --per-topic 40
    python scripts/ingest.py rebuild                  # reload the DB from data/raw (no internet needed)
    python scripts/ingest.py export                   # rewrite data/processed/*.parquet
    python scripts/ingest.py status                   # recent runs and watermarks

Run `refresh` again at any time: watermarks make it fetch only new items.
"""
import argparse
import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app import app  # noqa: E402
from models import IngestionRun, IngestionWatermark, Paper, PaperSource, db  # noqa: E402
from modules import ingestion  # noqa: E402
from modules.catalog import all_topics  # noqa: E402

ALL_SOURCES = ["openalex", "arxiv", "semantic_scholar", "rss"]


def cmd_refresh(args):
    sources = [s.strip() for s in args.sources.split(",") if s.strip()]
    unknown = set(sources) - set(ALL_SOURCES)
    if unknown:
        print("Unknown source(s):", ", ".join(unknown), "| choose from", ", ".join(ALL_SOURCES))
        return 1
    topics = all_topics()
    if args.topics:
        wanted = set(args.topics.split(","))
        topics = [t for t in topics if t[1] in wanted]
    before = Paper.query.count()
    ingestion.refresh(sources=sources, per_topic=args.per_topic, arxiv_per_topic=args.arxiv_per_topic,
                      s2_per_topic=args.s2_per_topic, topics=topics,
                      expand_top=0 if args.no_expand else args.expand_top)
    print(f"\nPapers/articles in database: {before} -> {Paper.query.count()}")


def cmd_rebuild(_args):
    ingestion.rebuild_from_raw()
    ingestion.export_processed()
    print("Papers/articles in database:", Paper.query.count())


def cmd_export(_args):
    ingestion.export_processed()


def cmd_status(_args):
    print("Records by source:")
    for source, n in db.session.query(PaperSource.source, db.func.count()).group_by(PaperSource.source):
        print(f"  {source:18s} {n}")
    print("\nLast 15 ingestion runs:")
    for r in IngestionRun.query.order_by(IngestionRun.id.desc()).limit(15):
        print(f"  #{r.id:<4} {r.started_at:%Y-%m-%d %H:%M} {r.source:16s} {str(r.scope)[:30]:30s} "
              f"{r.status:12s} fetched={r.records_fetched or 0} new={r.records_new or 0} {r.message or ''}"[:160])
    print("\nWatermarks (newest item already fetched):")
    for w in IngestionWatermark.query.filter(IngestionWatermark.source != "rss").order_by(
            IngestionWatermark.source, IngestionWatermark.scope):
        print(f"  {w.source:10s} {w.scope:30s} {w.last_value}")


def main(argv=None):
    parser = argparse.ArgumentParser(description="Chanakya Research Commons ingestion (F4)")
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("refresh", help="incremental fetch + load + export")
    p.add_argument("--sources", default=",".join(ALL_SOURCES))
    p.add_argument("--topics", default="", help="comma-separated topic slugs (default: all)")
    p.add_argument("--per-topic", type=int, default=40, help="OpenAlex works per topic per run")
    p.add_argument("--arxiv-per-topic", type=int, default=15)
    p.add_argument("--s2-per-topic", type=int, default=10)
    p.add_argument("--expand-top", type=int, default=150, help="most-cited missing works to add")
    p.add_argument("--no-expand", action="store_true", help="skip citation expansion")
    p.set_defaults(func=cmd_refresh)
    sub.add_parser("rebuild", help="reload database from data/raw").set_defaults(func=cmd_rebuild)
    sub.add_parser("export", help="write data/processed parquet").set_defaults(func=cmd_export)
    sub.add_parser("status", help="show runs and watermarks").set_defaults(func=cmd_status)
    args = parser.parse_args(argv)
    with app.app_context():
        return args.func(args) or 0


if __name__ == "__main__":
    sys.exit(main())
