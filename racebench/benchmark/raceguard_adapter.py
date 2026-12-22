"""Convert `raceguard scan app --format json` output into evaluator predictions.

    raceguard scan app --format json --fail-on never > scan.json
    python -m benchmark.raceguard_adapter scan.json > results/raceguard_findings.json
"""

import json
import sys


def convert(scan: dict, prefix: str = "app/") -> dict:
    findings = []
    for f in scan["scan"]["findings"]:
        if f.get("suppressed"):
            continue
        sites = [s for s in (f["read_site"], f.get("decision_site"), f["write_site"]) if s]
        findings.append(
            {
                "file_path": prefix + f["read_site"]["file"],
                "function_name": f["handler"].rsplit(":", 1)[1],
                "line_start": min(s["start_line"] for s in sites),
                "line_end": max(s["end_line"] for s in sites),
                "bug_class": f["pattern"],
                "confidence": f["confidence"],
                # A static finding is a suspicion; only `raceguard verify` confirms.
                "confirmed": False,
            }
        )
    return {"tool": "raceguard scan", "findings": findings}


if __name__ == "__main__":
    print(json.dumps(convert(json.load(open(sys.argv[1]))), indent=2))
