"""Score a detection/patching tool's findings against ground_truth.json.

Predictions file: {"tool": "...", "findings": [{"file_path", "function_name",
"line_start", "line_end", "confirmed"?}]} (a bare list of findings also works).
A case is predicted vulnerable when any finding names its file and function.
"""

import argparse
import json
from pathlib import Path


def ratio(num: int, den: int) -> float | None:
    return round(num / den, 4) if den else None


def same_file(a: str, b: str) -> bool:
    a, b = Path(a).as_posix(), Path(b).as_posix()
    return a == b or a.endswith("/" + b) or b.endswith("/" + a)


def matches(case: dict, finding: dict) -> bool:
    if finding.get("route") and finding["route"] == case["route"]:
        return True
    return finding.get("function_name") == case["function_name"] and same_file(
        finding.get("file_path", ""), case["file_path"]
    )


def overlaps(case: dict, finding: dict) -> bool:
    if case.get("check_file"):  # the read and the write may be in different files
        return all(
            same_file(finding.get(f"{end}_file") or "", case[f"{end}_file"])
            and abs((finding.get(f"{end}_line") or 0) - case[f"{end}_line"]) <= 3
            for end in ("check", "use")
        )
    start = finding.get("line_start")
    end = finding.get("line_end", start)
    if start is None:
        return False
    return start <= case["use_line"] and end >= case["check_line"]


def evaluate(cases: list[dict], findings: list[dict], post_patch: dict | None) -> dict:
    rows, tp, fp, tn, fn, located, confirmed = [], 0, 0, 0, 0, 0, 0
    for case in cases:
        hits = [f for f in findings if matches(case, f)]
        flagged = bool(hits)
        row = {"id": case["id"], "is_vulnerable": case["is_vulnerable"], "flagged": flagged}
        if case["is_vulnerable"] and flagged:
            tp += 1
            row["localized"] = any(overlaps(case, f) for f in hits)
            row["confirmed"] = any(f.get("confirmed") for f in hits)
            located += row["localized"]
            confirmed += row["confirmed"]
        elif case["is_vulnerable"]:
            fn += 1
        elif flagged:
            fp += 1
        else:
            tn += 1
        rows.append(row)
    unmatched = [f for f in findings if not any(matches(c, f) for c in cases)]

    precision, recall = ratio(tp, tp + fp), ratio(tp, tp + fn)
    f1 = (
        round(2 * precision * recall / (precision + recall), 4)
        if precision and recall
        else None
    )
    vulnerable = sum(c["is_vulnerable"] for c in cases)
    report = {
        "confusion": {"tp": tp, "fp": fp, "tn": tn, "fn": fn},
        "precision": precision,
        "recall": recall,
        "f1": f1,
        "false_positive_rate": ratio(fp, fp + tn),
        "localization_accuracy": ratio(located, tp),
        "exploit_confirmation_rate": ratio(confirmed, vulnerable),
        "unmatched_findings": len(unmatched),
        "cases": rows,
    }
    if post_patch:
        verdicts = {c["id"]: c["verdict"] for c in post_patch["cases"]}
        fixed = [c["id"] for c in cases if c["is_vulnerable"] and verdicts.get(c["id"]) == "HELD"]
        regressed = [
            c["id"] for c in cases if not c["is_vulnerable"] and verdicts.get(c["id"]) == "BROKEN"
        ]
        report["post_patch_pass_at_1"] = ratio(len(fixed), vulnerable)
        report["post_patch_fixed"] = fixed
        report["post_patch_regressions"] = regressed
        for row in rows:
            row["post_patch"] = verdicts.get(row["id"])
    return report


def pct(value: float | None) -> str:
    return "n/a" if value is None else f"{value:.1%}"


TEX_ESCAPES = str.maketrans({c: f"\\{c}" for c in "&%$#_{}"} | {"\\": r"\textbackslash{}"})


def tex_table(caption: str, label: str, header: list[str], rows: list[list[str]]) -> str:
    """A booktabs table; the first column is text, the rest are numbers."""

    def line(cells: list[str]) -> str:
        return " & ".join(str(c).translate(TEX_ESCAPES) for c in cells) + r" \\"

    return "\n".join(
        [
            r"\begin{table}[t]",
            r"\centering",
            rf"\caption{{{caption.translate(TEX_ESCAPES)}}}",
            rf"\label{{tab:{label}}}",
            rf"\begin{{tabular}}{{l{'r' * (len(header) - 1)}}}",
            r"\toprule",
            line(header),
            r"\midrule",
            *(line(row) for row in rows),
            r"\bottomrule",
            r"\end{tabular}",
            r"\end{table}",
            "",
        ]
    )


def md_table(header: list[str], rows: list[list[str]]) -> str:
    lines = [header, ["---"] * len(header), *rows]
    return "\n".join("| " + " | ".join(map(str, cells)) + " |" for cells in lines) + "\n"


def latex(tool: str, report: dict) -> str:
    names = {
        "precision": "Precision",
        "recall": "Recall",
        "f1": "F1",
        "false_positive_rate": "False positive rate",
        "localization_accuracy": "Line localization accuracy",
        "exploit_confirmation_rate": "Exploit confirmation rate",
        "post_patch_pass_at_1": "Post-patch Pass@1",
    }
    rows = [[name, pct(report[key])] for key, name in names.items() if key in report]
    return tex_table(f"racebench results for {tool}", "racebench", ["Metric", "Value"], rows)


def markdown(tool: str, report: dict) -> str:
    c = report["confusion"]
    lines = [
        f"# racebench evaluation: {tool}",
        "",
        "| metric | value |",
        "|---|---|",
        f"| TP / FP / TN / FN | {c['tp']} / {c['fp']} / {c['tn']} / {c['fn']} |",
        f"| precision | {pct(report['precision'])} |",
        f"| recall | {pct(report['recall'])} |",
        f"| F1 | {pct(report['f1'])} |",
        f"| false positive rate | {pct(report['false_positive_rate'])} |",
        f"| line localization (of TPs) | {pct(report['localization_accuracy'])} |",
        f"| exploit confirmation rate | {pct(report['exploit_confirmation_rate'])} |",
    ]
    if "post_patch_pass_at_1" in report:
        lines += [
            f"| post-patch verification (pass@1) | {pct(report['post_patch_pass_at_1'])} |",
            f"| safe controls broken after patch | {len(report['post_patch_regressions'])} |",
        ]
    lines += [f"| findings outside the 20 cases | {report['unmatched_findings']} |", ""]
    lines += ["| case | vulnerable | flagged | localized | confirmed | post-patch |", "|---|---|---|---|---|---|"]
    for r in report["cases"]:
        def cell(key, r=r):
            return {True: "yes", False: "no", None: "-"}.get(r.get(key), r.get(key))

        lines.append(
            f"| {r['id']} | {cell('is_vulnerable')} | {cell('flagged')} | {cell('localized')} "
            f"| {cell('confirmed')} | {r.get('post_patch', '-')} |"
        )
    return "\n".join(lines) + "\n"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--predictions", required=True)
    parser.add_argument("--ground-truth", default=str(Path(__file__).with_name("ground_truth.json")))
    parser.add_argument("--post-patch-run", help="runner output after the tool's patches were applied")
    parser.add_argument("--out", default="results/evaluation.json")
    args = parser.parse_args()

    raw = json.loads(Path(args.predictions).read_text())
    findings = raw["findings"] if isinstance(raw, dict) else raw
    tool = raw.get("tool", "tool") if isinstance(raw, dict) else "tool"
    cases = json.loads(Path(args.ground_truth).read_text())
    post = json.loads(Path(args.post_patch_run).read_text()) if args.post_patch_run else None

    report = evaluate(cases, findings, post)
    report["tool"] = tool
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, indent=2) + "\n")
    md = markdown(tool, report)
    out.with_suffix(".md").write_text(md)
    out.with_suffix(".tex").write_text(latex(tool, report))
    print(md)
    print(f"wrote {out} and the same name with .md and .tex")


if __name__ == "__main__":
    main()
