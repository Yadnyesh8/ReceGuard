"""Builds the website's documentation from the repository's own Markdown.

    python web/build_docs.py

Writes ``docs/cli.md`` from the CLI, then one page per entry in ``PAGES`` to
``web/static/docs``. The output is committed, because Vercel serves
``web/static`` as it is and runs no build. ``tests/test_site.py`` fails when a
page no longer matches its source.
"""

from __future__ import annotations

import posixpath
import re
from html import escape
from pathlib import Path

import typer
from markdown_it import MarkdownIt

from raceguard.cli import app

REPO = Path(__file__).resolve().parent.parent
STATIC = REPO / "web" / "static"
GITHUB = "https://github.com/Yadnyesh8/ReceGuard/blob/main/"

# (group, [(page, link text, source)]). Left out on purpose: the internal CI and
# MCP spec, the implementation plan and the presenter's demo script.
PAGES = [
    (
        "Start",
        [
            ("index", "Get started", "README.md"),
            ("example", "The example shop", "examples/shop/README.md"),
        ],
    ),
    (
        "Use it",
        [
            ("cli", "Commands", "docs/cli.md"),
            ("configuration", "Configuration", "docs/configuration.md"),
            ("ci", "CI", "docs/ci.md"),
            ("mcp", "MCP server", "docs/mcp.md"),
        ],
    ),
    (
        "Findings",
        [
            ("guards", "Recognised guards", "docs/guards.md"),
            ("remediation", "Fixes", "docs/remediation.md"),
            ("hygiene", "Hygiene rules", "docs/hygiene.md"),
            ("suppression", "Suppression", "docs/suppression.md"),
            ("reproduction-rate", "Reproduction rate", "docs/reproduction-rate.md"),
        ],
    ),
    (
        "Project",
        [
            ("security", "Sandbox and limits", "docs/security.md"),
            ("security-policy", "Security policy", "SECURITY.md"),
            ("contributing", "Contributing", "CONTRIBUTING.md"),
            ("changelog", "Changelog", "CHANGELOG.md"),
        ],
    ),
]
FLAT = [page for _, pages in PAGES for page in pages]
URLS = {source: f"/docs/{'' if page == 'index' else page + '.html'}" for page, _, source in FLAT}


# ------------------------------------------------------------------ docs/cli.md


def _row(*cells: str) -> str:
    return "| " + " | ".join(cell.replace("|", "\\|") for cell in cells) + " |"


def _command(name: str, command) -> list[str]:
    usage = f"raceguard {name}"
    arguments = [p for p in command.params if p.param_type_name == "argument"]
    options = [p for p in command.params if p.param_type_name == "option"]
    for argument in arguments:
        label = argument.name.upper() + ("..." if argument.nargs == -1 else "")
        usage += f" {label}" if argument.required else f" [{label}]"
    out = [f"## {name}", "", *command.help.strip().splitlines(), "", "```"]
    out += [usage + (" [OPTIONS]" if options else ""), "```", ""]
    if arguments or options:
        out += ["| Option | Default | Meaning |", "|---|---|---|"]
    for argument in arguments:
        default = f"`{argument.default}`" if argument.default else ""
        out.append(_row(f"`{argument.name.upper()}`", default, argument.help or ""))
    for option in options:
        flags = ", ".join(f"`{flag}`" for flag in [*option.opts, *option.secondary_opts])
        default = option.default
        if isinstance(default, bool):
            default = {True: "on", False: ""}[default]
        elif default not in (None, "", [], ()):
            default = f"`{default}`"
        out.append(_row(flags, str(default or ""), option.help or ""))
    return [*out, ""]


def cli_markdown() -> str:
    root = typer.main.get_command(app)
    out = [
        "<!-- Generated from the CLI by web/build_docs.py. Do not edit. -->",
        "",
        "# Command reference",
        "",
        "`raceguard COMMAND --help` prints the same text. Every command exits with",
        "`0` when nothing is above the gate, `1` on findings or violations, `2` on a",
        "configuration error, `3` when Docker or the network failed, and `4` when",
        "interrupted.",
        "",
    ]
    for name, command in root.commands.items():
        if hasattr(command, "commands"):
            for child, sub in command.commands.items():
                out += _command(f"{name} {child}", sub)
        else:
            out += _command(name, command)
    return "\n".join(out).rstrip() + "\n"


# ------------------------------------------------------------------------ pages


def slug(text: str) -> str:
    """GitHub's heading ids, so one ``#anchor`` works in both places."""
    return re.sub(r"[^\w\- ]", "", text.lower()).replace(" ", "-")


def _link(href: str, source: str) -> str:
    """A repository link, pointed at its page here or at the file on GitHub."""
    if re.match(r"[a-z]+:|#", href):
        return href
    path, _, anchor = href.partition("#")
    target = posixpath.normpath(posixpath.join(posixpath.dirname(source), path))
    if target not in URLS and not (REPO / target).exists():
        raise SystemExit(f"{source} links to {href}, which does not exist")
    return URLS.get(target, GITHUB + target) + (f"#{anchor}" if anchor else "")


def _article(markdown: str, source: str) -> tuple[str, str, list[tuple[str, str]]]:
    """(title, html, [(id, h2 text)])"""
    md = MarkdownIt("commonmark", {"html": False}).enable("table")
    tokens = md.parse(markdown)
    title, sections = "", []
    labels: list[str] = []
    column = 0
    for i, token in enumerate(tokens):
        if token.type == "thead_open":
            labels = []
        elif token.type == "th_open":
            labels.append(tokens[i + 1].content.replace("`", ""))
        elif token.type == "tr_open":
            column = 0
        elif token.type == "td_open":
            # Small screens stack the cells, and each one then needs its heading.
            token.attrSet("data-label", labels[column])
            column += 1
        if token.type == "heading_open":
            text = "".join(t.content for t in tokens[i + 1].children if t.type != "image")
            token.attrSet("id", slug(text))
            if token.tag == "h1":
                title = text
            elif token.tag == "h2":
                sections.append((slug(text), text))
        for child in token.children or []:
            if child.type == "link_open":
                child.attrSet("href", _link(str(child.attrGet("href")), source))
    html = md.renderer.render(tokens, md.options, {})
    html = re.sub(r"<pre>(.*?)</pre>", r'<div class="copy"><pre tabindex="0">\1</pre></div>', html, flags=re.S)  # fmt: skip
    html = re.sub(r"<table>(.*?)</table>", r'<div class="wide" tabindex="0"><table>\1</table></div>', html, flags=re.S)  # fmt: skip
    return title, html, sections


def _source(source: str) -> str:
    text = re.sub(r"\A<!--.*?-->\s*", "", (REPO / source).read_text(encoding="utf-8"))
    if source == "README.md":
        # Badges and the diagram are for GitHub, and the sidebar is the index.
        text = re.sub(r"^\[!\[.*\n", "", text, flags=re.M)
        text = re.sub(r"^## Documentation\n.*?(?=^## |\Z)", "", text, flags=re.M | re.S)
    return text


def _shell() -> tuple[str, str]:
    """The header and footer, taken from a page that already has them."""
    page = (STATIC / "ai.html").read_text(encoding="utf-8")
    page = page.replace(' aria-current="page"', "").replace('href="./', 'href="/')
    page = page.replace('href="ai.html"', 'href="/ai.html"')
    page = page.replace('<a href="/docs/">Docs</a>', '<a href="/docs/" aria-current="page">Docs</a>', 1)  # fmt: skip
    header = re.search(r"<header.*?</header>", page, re.S)
    footer = re.search(r"<footer.*?</footer>", page, re.S)
    assert header and footer
    return header[0], footer[0]


def _sidebar(current: str, sections: list[tuple[str, str]]) -> str:
    out = ['<nav class="pages" id="pages" aria-label="Documentation">']
    for group, pages in PAGES:
        out += [f"  <h2>{group}</h2>", "  <ul>"]
        for page, label, source in pages:
            here = ' aria-current="page"' if page == current else ""
            out.append(f'    <li><a href="{URLS[source]}"{here}>{label}</a>')
            if here and sections:
                links = "".join(f'<li><a href="#{i}">{escape(t)}</a></li>' for i, t in sections)
                out.append(f"      <ul>{links}</ul>")
            out.append("    </li>")
        out.append("  </ul>")
    return "\n".join([*out, "</nav>"])


def build() -> dict[Path, str]:
    """Every generated file and its contents."""
    cli = cli_markdown()
    header, footer = _shell()
    out = {REPO / "docs" / "cli.md": cli}
    for n, (page, label, source) in enumerate(FLAT):
        title, article, sections = _article(
            re.sub(r"\A<!--.*?-->\s*", "", cli) if page == "cli" else _source(source), source
        )
        if page == "index":
            article = article.replace(f">{title}</h1>", f">{label}</h1>", 1)
        following = ""
        if n + 1 < len(FLAT):
            _, after, target = FLAT[n + 1]
            following = f'<a class="next" href="{URLS[target]}"><span>Next</span>{after}</a>'
        out[STATIC / "docs" / f"{page}.html"] = f"""<!doctype html>
<html lang="en">
<!-- Generated from {source} by web/build_docs.py. Do not edit. -->
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{label} | RaceGuard docs</title>
<meta name="description" content="RaceGuard documentation: {label}.">
<meta name="theme-color" content="#17191a">
<link rel="icon" href="/mark.svg" type="image/svg+xml">
<link rel="preload" href="/Lineal-Bold.woff2" as="font" type="font/woff2" crossorigin>
<link rel="stylesheet" href="/style.css">
<script src="/shared.js" type="module"></script>
</head>
<body>
<a class="skip" href="#main">Skip to content</a>

{header}

<div class="docs">
{_sidebar(page, sections)}
<main id="main">
<a class="all" href="#pages">All documentation pages</a>
<article>
{article}</article>
<p class="turn">{following}<a href="{GITHUB}{source}">This page on GitHub</a></p>
</main>
</div>

{footer}
</body>
</html>
"""
    return out


if __name__ == "__main__":
    for path, text in build().items():
        path.parent.mkdir(exist_ok=True)
        path.write_text(text, encoding="utf-8")
        print(path.relative_to(REPO))
