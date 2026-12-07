"""Render run_bench.py's JSON as a markdown table: python report.py results.json."""

import json
import sys

data = json.loads(open(sys.argv[1]).read())
print(f"Conditions: {json.dumps(data['conditions'])}\n")
print(
    "| scenario | mode | workers | concurrency | n | tiles/s | p50 ms | p95 ms | errors |"
)
print("|---|---|---|---|---|---|---|---|---|")
for r in data["results"]:
    print(
        f"| {r['scenario']} | {r['mode']} | {r['workers']} | {r['concurrency']} "
        f"| {r['n']} | {r['rps']} | {r['p50_ms']} | {r['p95_ms']} | {r['errors']} |"
    )
