"""Run the daily checks once and print the summary. Stores nothing, changes nothing.

    python -m monitor.run_once
"""
import json

from .daily import run_daily

if __name__ == "__main__":
    summary, findings = run_daily()
    print(json.dumps(summary, indent=2))
    for f in findings[:15]:
        print(f"[{f['severity']}] {f['title']}")
    if len(findings) > 15:
        print(f"... and {len(findings) - 15} more")
