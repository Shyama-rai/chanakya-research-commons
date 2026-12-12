"""
Run every evaluation and write the reports to reports/.

    python evaluation/run_all.py

Requires the dataset and index: python scripts/build_dataset.py --yes
"""
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPTS = ["eval_dedup.py", "eval_entity_resolution.py", "eval_search.py", "eval_recommendations.py",
           "eval_trends.py", "eval_spam.py", "eval_assistant.py", "eval_analytics.py"]


def main():
    failed = []
    for script in SCRIPTS:
        print(f"\n===== {script} =====")
        if subprocess.call([sys.executable, os.path.join(HERE, script)]) != 0:
            failed.append(script)
    print("\nAll evaluations finished." if not failed else f"\nFailed: {', '.join(failed)}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
