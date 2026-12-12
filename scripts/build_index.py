"""
Build the intelligent-feature layer (run after loading data; build_dataset.py calls it automatically).

    python scripts/build_index.py

Steps:
  1. near-duplicate detection (MinHash + LSH) -> Paper.canonical_id
  2. author entity resolution -> PaperAuthor.author_id for unresolved mentions
  3. PageRank on the citation graph -> Paper.pagerank
  4. learn the LSA concept space and build the keyword (BM25) and semantic indexes (data/index/)
"""
import os
import sys
import time

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app import app  # noqa: E402
from modules import dedup, entity_resolution, ranking, search  # noqa: E402


def main():
    with app.app_context():
        t = time.time()
        print("1/4 Near-duplicate detection (MinHash + LSH)...")
        print("   ", dedup.apply_dedup())
        print("2/4 Author entity resolution...")
        print("   ", entity_resolution.apply_entity_resolution())
        print("3/4 PageRank on the citation graph...")
        pr = ranking.compute_pagerank()
        print(f"    nodes={pr['nodes']} edges={pr['edges']}")
        for title, score in pr.get("top", []):
            print(f"      {score:7.2f}x average  {title}")
        print("4/4 Search index (BM25 keyword + LSA semantic)...")
        search.rebuild_index(log=lambda m: print("   ", m))
        print(f"Done in {time.time() - t:.1f}s")
    return 0


if __name__ == "__main__":
    sys.exit(main())
