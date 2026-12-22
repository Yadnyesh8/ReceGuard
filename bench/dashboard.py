"""Render bench/results.json and the frozen racebench scores as a dashboard.

python bench/dashboard.py          -> bench/dashboard.html and bench/dashboard.png
"""

import html
import json
import subprocess
from pathlib import Path

BENCH = Path(__file__).resolve().parent
ROOT = BENCH.parent
SNAPSHOTS = ROOT / "racebench/results/snapshots"
CORE = "2026-12-23-core-after-fixes"
HARD_FIRST = "2026-12-22-hard-first-run"
HARD_AFTER = "2026-12-23-hard-after-fixes"
CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
FONT = "../web/static/Lineal-Bold.woff2"

STEP_TEXT = {
    "fix": "patch could not be applied",
    "propose": "no patch generated for this shape",
    "reverify": "patch rejected: race still reproduced",
}


def cell(ok: bool, label: str = "") -> str:
    cls = "u on" if ok else "u off"
    return f'<i class="{cls}" title="{html.escape(label)}"></i>'


def strip(cases: list[dict], key: str) -> str:
    shop = "".join(cell(c[key], c["target"]) for c in cases if c["app"] == "shop")
    real = "".join(cell(c[key], c["target"]) for c in cases if c["app"] == "realworld")
    return f'<div class="strip"><span>{shop}</span><span>{real}</span></div>'


def stage(cases, key, label, sub=""):
    n = sum(c[key] for c in cases)
    return (
        f'<div class="stage"><div class="big">{n}<em>/{len(cases)}</em></div>'
        f'<div class="lbl">{label}</div>{strip(cases, key)}<div class="sub">{sub}</div></div>'
    )


def outcome(c: dict) -> tuple[bool, str]:
    if c["holds_after"]:
        after = c["after"] if "trials" in c["after"] else "held; trial count not recorded"
        return True, after
    if not c["proven"]:
        return False, c["note"] or "race not reproduced before the fix"
    return False, STEP_TEXT.get(c["failed_step"], c["failed_step"] or "not applied")


def rows(cases: list[dict]) -> str:
    out = []
    for app, title in (
        ("shop", "shop · development set"),
        ("realworld", "realworld · held out, rebuilt from public bug reports"),
    ):
        out.append(f'<tr class="grp"><td colspan="5">{title}</td></tr>')
        for c in (c for c in cases if c["app"] == app):
            ok, text = outcome(c)
            said = ", ".join(c["patterns"]) or "nothing"
            match = "" if c["label_match"] else ' <b class="warn">label differs</b>'
            mark = '<i class="g on"></i>' if ok else '<i class="g off"></i>'
            out.append(
                f"<tr><td class=t>{c['target']}</td>"
                f"<td>{c['expected']}<div class=dim>scanner: {said}{match}</div></td>"
                + (
                    f"<td class=num>{c['before'].split(' trials')[0]}<div class=dim>trials broke</div></td>"
                    if "trials" in c["before"]
                    else "<td class=num>-<div class=dim>not reproduced</div></td>"
                )
                + f"<td>{c['strategy'] or '-'}</td>"
                f'<td class="res {"ok" if ok else "bad"}">{mark}{html.escape(text)}</td></tr>'
            )
    return "\n".join(out)


def full_system(snapshot: str) -> dict:
    """The full system's detection scores in one frozen ablation run."""
    summary = json.loads((SNAPSHOTS / snapshot / "ablation_summary.json").read_text())
    return summary["modes"]["full_system"]["detection"]


def names(ids: list[str]) -> str:
    return ", ".join(ids) or "none"


def racebench_panel() -> str:
    core, first, after = (full_system(s) for s in (CORE, HARD_FIRST, HARD_AFTER))
    base = json.loads((SNAPSHOTS / CORE / "baseline_run.json").read_text())
    s, cm = base["summary"], core["confusion"]

    def state(r):
        if r["is_vulnerable"]:
            return ("caught", "u on") if r["flagged"] else ("missed", "u off")
        return ("false alarm", "u fa") if r["flagged"] else ("quiet, correct", "u ok")

    def cells(cases):
        return "".join(
            f'<span class="cc"><i class="{state(r)[1]}" title="{r["id"]} {state(r)[0]}"></i>'
            f"<small>{r['id'][1:]}</small></span>"
            for r in cases
        )

    def missed(cases):
        return names([r["id"] for r in cases if r["is_vulnerable"] and not r["flagged"]])

    def alarms(cases):
        return names([r["id"] for r in cases if not r["is_vulnerable"] and r["flagged"]])

    def pct(v):
        return "n/a" if v is None else f"{v * 100:.1f}"

    def found(d):
        c = d["confusion"]
        return f"{c['tp']} of {c['tp'] + c['fn']}"

    return f"""
<section class="panel rb">
  <h2>racebench, standard suite</h2>
  <p class="lead">{len(core["cases"])} endpoints. The runner broke {s["vulnerable_broken"]} of
  {s["vulnerable"]} vulnerable ones and {s["safe_held"]} of {s["safe"]} safe controls held,
  {base["runs_per_case"]} runs each, no added delay.</p>
  <div class="kpis">
    <div><b>{pct(core["precision"])}</b><span>precision %</span></div>
    <div><b>{pct(core["recall"])}</b><span>recall %</span></div>
    <div><b>{pct(core["f1"])}</b><span>F1 %</span></div>
    <div><b>{pct(core["false_positive_rate"])}</b><span>false-positive rate %</span></div>
  </div>
  <div class="conf">TP {cm["tp"]} · FP {cm["fp"]} · TN {cm["tn"]} · FN {cm["fn"]}
    <span class="dim">· lines located {pct(core["localization_accuracy"])}% of hits</span></div>
  <div class="cases"><div class="row">{cells(core["cases"])}</div>
    <div class="axis"><span>V01 to V14 vulnerable</span><span>S01 to S06 safe</span></div></div>
  <p class="note">Missed: {missed(core["cases"])}. False alarms: {alarms(core["cases"])}.</p>
  <h2 class="next">Hard suite, first run</h2>
  <p class="lead">{found(first)} races found on code the scanner had not seen.
  {found(after)} after it was changed because of these cases.</p>
  <div class="cases hard"><div class="row">{cells(first["cases"])}</div>
    <div class="axis"><span>H01 to H10 vulnerable</span><span>H11 to H15 safe</span></div></div>
  <ul class="key">
    <li><i class="u on"></i>caught</li><li><i class="u off"></i>missed</li>
    <li><i class="u ok"></i>safe, left alone</li><li><i class="u fa"></i>false alarm</li>
  </ul>
  <p class="note">Missed: {missed(first["cases"])}. False alarms: {alarms(first["cases"])}.</p>
</section>"""


def stops(cases: list[dict]) -> str:
    """Where the targets that were not fixed stopped, and what the run says caused it."""
    why = {
        "patch could not be applied": "routes with two findings; the second patch no longer fits the rewritten file",
        "no patch generated for this shape": "the codemod for the chosen strategy does not recognise this handler",
        "patch rejected: race still reproduced": "optimistic_version did not close the window; reverify caught it",
    }
    counts: dict[str, list[str]] = {}
    for c in cases:
        ok, text = outcome(c)
        if not ok:
            counts.setdefault(text, []).append(c["target"])
    if not counts:
        return ""
    top = max(len(v) for v in counts.values())
    bars = "".join(
        f'<div class="bar"><div class="track"><div class="fill" style="width:{len(t) / top * 100:.0f}%"></div></div>'
        f"<b>{len(t)}</b><div class=why><span style='color:var(--text)'>{html.escape(k)}</span>: "
        f"{html.escape(f'{why[k]} (' + ', '.join(t) + ')' if k in why else ', '.join(t))}</div></div>"
        for k, t in sorted(counts.items(), key=lambda kv: -len(kv[1]))
    )
    return f"""<section class="panel"><h2>Where the other {sum(map(len, counts.values()))} stopped</h2>
<p class="lead">The scanner found {sum(c["detected"] for c in cases)} of {len(cases)}; these stopped later in the pipeline.</p><div class="bars">{bars}</div></section>"""


def page(data: dict) -> str:
    cases, meta = data["cases"], data["meta"]
    fp = data["summary"]["all"]
    return f"""<!doctype html><html><head><meta charset="utf-8"><style>
@font-face {{ font-family: Lineal; src: url("{FONT}") format("woff2"); font-weight: 700; }}
:root {{ --bg:#17191a; --sunk:#101213; --lift:#1f2224; --high:#292c2d; --edge:#303234;
  --text:#fff; --muted:#aaacad; --blue-text:#8ea8f6; --green-text:#a5dac8;
  --pass:#3e9e80; --fail:#d4705e; }}
* {{ box-sizing:border-box; margin:0; padding:0 }}
body {{ width:1600px; background:var(--bg); color:var(--text);
  font:15px/1.45 system-ui,-apple-system,sans-serif; padding:56px 64px 48px; }}
h1 {{ font:700 52px/1 Lineal,system-ui; letter-spacing:.01em }}
h1 span {{ color:var(--muted) }}
.meta {{ color:var(--muted); margin-top:14px; font-size:16px; max-width:1180px }}
.ver {{ color:var(--muted); font-size:13px; margin-top:6px }}
.stages {{ display:grid; grid-template-columns:repeat(5,minmax(0,1fr)); gap:14px; margin:40px 0 18px }}
.stage {{ background:var(--lift); border-radius:14px; padding:22px 22px 18px;
  box-shadow:inset 0 1px 0 rgba(255,255,255,.04) }}
.big {{ font:700 56px/1 Lineal,system-ui; font-variant-numeric:tabular-nums }}
.big em {{ font-style:normal; color:var(--muted); font-size:28px; margin-left:4px }}
.lbl {{ margin:10px 0 16px; font-size:16px }}
.sub {{ color:var(--muted); font-size:13px; margin-top:10px; min-height:19px }}
.strip {{ display:flex; gap:9px }} .strip span {{ display:flex; gap:3px }}
.stage .u {{ width:12px; height:20px; border-radius:3px }}
.u {{ display:inline-block; width:15px; height:22px; border-radius:4px }}
.u.on {{ background:var(--pass) }}
.u.off {{ box-shadow:inset 0 0 0 1.5px var(--fail);
  background:linear-gradient(135deg,transparent 46%,var(--fail) 46% 54%,transparent 54%) }}
.u.ok {{ background:#5b6163 }}
.u.fa {{ background:var(--fail) }}
.legend {{ color:var(--muted); font-size:13px; display:flex; gap:22px; align-items:center; margin-bottom:34px }}
.legend i {{ vertical-align:-6px; margin-right:7px }}
.grid {{ display:grid; grid-template-columns:1fr 470px; gap:20px; align-items:stretch }}
.side {{ display:grid; gap:20px; grid-template-rows:auto 1fr }}
.bars {{ display:grid; gap:14px; margin-top:16px }}
.bar {{ display:grid; grid-template-columns:1fr 28px; gap:4px 12px; align-items:center }}
.bar .track {{ height:10px; border-radius:5px; background:var(--high) }}
.bar .fill {{ height:100%; border-radius:5px; background:var(--fail) }}
.bar b {{ font-variant-numeric:tabular-nums; text-align:right }}
.bar .why {{ grid-column:1/-1; color:var(--muted); font-size:13px }}
.panel {{ background:var(--lift); border-radius:16px; padding:28px 30px }}
h2 {{ font:700 24px/1.1 Lineal,system-ui; margin-bottom:6px }}
.lead {{ color:var(--muted); margin-bottom:16px }}
table {{ width:100%; border-collapse:collapse }}
td {{ padding:14px 12px 14px 0; vertical-align:top; border-top:1px solid var(--high) }}
tr.grp td {{ border:0; padding:22px 0 6px; color:var(--blue-text); font-size:14px }}
tr.grp:first-child td {{ padding-top:4px }}
td.t {{ font-family:ui-monospace,"SF Mono",Menlo,monospace; font-size:14px; width:150px }}
td.num {{ font-variant-numeric:tabular-nums; width:116px }}
.dim {{ color:var(--muted); font-size:13px }}
b.warn {{ font-weight:500; color:#e6b98a }}
td.res {{ width:300px }} td.res.ok {{ color:var(--green-text) }} td.res.bad {{ color:#f0b3a8 }}
.g {{ display:inline-block; width:10px; height:16px; border-radius:3px; margin-right:9px; vertical-align:-3px }}
.g.on {{ background:var(--pass) }} .g.off {{ box-shadow:inset 0 0 0 1.5px var(--fail);
  background:linear-gradient(135deg,transparent 44%,var(--fail) 44% 56%,transparent 56%) }}
.kpis {{ display:grid; grid-template-columns:repeat(2,1fr); gap:10px; margin:6px 0 14px }}
.kpis div {{ background:var(--high); border-radius:12px; padding:14px 16px }}
.kpis b {{ display:block; font:700 38px/1 Lineal,system-ui; font-variant-numeric:tabular-nums }}
.kpis span {{ color:var(--muted); font-size:13px }}
.conf {{ font-variant-numeric:tabular-nums; margin-bottom:20px }}
.cases .row {{ display:flex; gap:3px }}
.cc {{ display:flex; flex-direction:column; align-items:center; gap:4px }}
.cc:nth-child(14), .hard .cc:nth-child(10) {{ margin-right:10px }}
.hard .cc:nth-child(14) {{ margin-right:0 }}
h2.next {{ margin-top:34px }}
.cc small {{ color:var(--muted); font-size:10px; font-variant-numeric:tabular-nums }}
.cases .u {{ width:17px; height:26px }}
.axis {{ display:flex; gap:10px; color:var(--muted); font-size:12px; margin-top:6px }}
.axis span:first-child {{ width:280px }} .hard .axis span:first-child {{ width:200px }}
.key {{ list-style:none; display:flex; flex-wrap:wrap; gap:8px 18px; margin:18px 0 0; color:var(--muted); font-size:13px }}
.key i {{ width:11px; height:16px; vertical-align:-4px; margin-right:6px }}
.note {{ color:var(--muted); font-size:13px; margin-top:14px }}
.foot {{ color:var(--muted); font-size:13px; margin-top:24px; max-width:1100px }}
</style></head><body>
<h1>RaceGuard <span>benchmark</span></h1>
<p class="meta">Each target ran in a fresh copy of its app: scan, prove the race with concurrent requests
against real PostgreSQL, apply the fix, run the app's tests, then try the race again.</p>
<p class="ver">v{meta["version"]} · {meta["date"]} · {meta["platform"]}</p>
<div class="stages">
  {stage(cases, "detected", "detected by the scanner")}
  {stage(cases, "proven", "race proven live", "invariant broken in every trial")}
  {stage(cases, "applied", "fix applied", "patched, reverified, tests passed")}
  {stage(cases, "holds_after", "race gone after the fix", "end-to-end fix rate")}
  <div class="stage"><div class="big">{fp["false_positives"]}<em>/{fp["correct_endpoints"]}</em></div>
    <div class="lbl">correct endpoints flagged</div>
    <div class="strip"><span>{'<i class="u fa"></i>' * fp["false_positives"]}{'<i class="u ok"></i>' * (fp["correct_endpoints"] - fp["false_positives"])}</span></div>
    <div class="sub">{"no false alarms" if not fp["false_positives"] else "false alarms"}</div></div>
</div>
<div class="legend"><span><i class="u on"></i>passed</span><span><i class="u off"></i>failed</span>
  <span>each cell is one target: {data["summary"]["shop"]["targets"]} shop, then {data["summary"]["realworld"]["targets"]} held-out realworld</span></div>
<div class="grid">
<section class="panel"><h2>Every target</h2>
<p class="lead">Fixes that fail are thrown away automatically; nothing broken is kept.</p>
<table>{rows(cases)}</table></section>
<div class="side">{racebench_panel()}{stops(cases)}</div>
</div>
<p class="foot">"Race gone" means the same harness could not reproduce it in 20 to 30 trials:
evidence bounded by trials, seed and concurrency, not a proof of correctness.</p>
<script>document.body.dataset.h = document.documentElement.scrollHeight</script>
</body></html>"""


def main() -> None:
    data = json.loads((BENCH / "results.json").read_text())
    out = BENCH / "dashboard.html"
    out.write_text(page(data))
    png = BENCH / "dashboard.png"
    dom = subprocess.run(
        [CHROME, "--headless=new", "--dump-dom", "--window-size=1600,1000", out.as_uri()],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    height = int(dom.split('data-h="')[1].split('"')[0])
    subprocess.run(
        [
            CHROME,
            "--headless=new",
            "--disable-gpu",
            "--hide-scrollbars",
            "--force-device-scale-factor=2",
            f"--screenshot={png}",
            f"--window-size=1600,{height}",
            out.as_uri(),
        ],
        check=True,
        capture_output=True,
    )
    print(f"wrote {out} and {png}")


if __name__ == "__main__":
    main()
