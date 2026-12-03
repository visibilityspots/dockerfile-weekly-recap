"""Weekly recap: a small web page per week, published by an AI agent over MCP.

One MCP tool, publish_report, stores a week's Markdown recap. The web side
renders every stored week as a page. The agent that writes the recap never
gets a key for anything else: its only power is "replace the text of a week".

- /mcp needs a bearer token per client (MCP_TOKEN_SHA256). A missing or wrong
  token gets 403 "forbidden", on purpose not 401: some agent runners read a
  401 status line in a tool result as a lost login.
- Markdown is rendered without raw HTML and without images, and every page is
  served with a Content-Security-Policy that allows no scripts and no remote
  loads. The text is written by a model from logs and task text: untrusted.
- publish_report refuses text with a sign-in phrase and never echoes the text
  back, so the phrase cannot travel further through an agent run.
- The web pages have no auth. Put the service behind an IP allowlist.
"""

import hashlib
import hmac
import html
import logging
import os
import re
import sys
import time
from pathlib import Path

import uvicorn
from markdown_it import MarkdownIt
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from starlette.responses import HTMLResponse, JSONResponse, PlainTextResponse, Response
from starlette.routing import Route

DATA_DIR = Path(os.environ.get("RECAP_DATA_DIR", "/data"))
PUBLIC_URL = os.environ.get("RECAP_PUBLIC_URL", "http://localhost:8080/").rstrip("/") + "/"
SITE_TITLE = os.environ.get("RECAP_TITLE", "weekly recap")
MAX_BYTES = int(os.environ.get("RECAP_MAX_BYTES", str(200 * 1024)))
KEEP_REVISIONS = int(os.environ.get("RECAP_KEEP_REVISIONS", "5"))
# shortcut: bumped by hand together with the git tag; CI passes no build-arg to set it.
VERSION = "0.2.2"
STARTED = time.monotonic()

WEEK_RE = re.compile(r"^(\d{4})-W(0[1-9]|[1-4]\d|5[0-3])$")
REV_RE = re.compile(r"^(\d{4}-W\d{2})\.(\d+)\.md$")

# The sign-in phrases some agent runners treat as a lost login. Built from
# parts so this file never contains one; a superset of the runner's pattern.
_S = r"[\s\u000b\u00a0\u1680\u2000-\u200d\u2028\u2029\u202f\u205f\u2060\u3000\ufeff]+"
AUTH_PHRASE_RE = re.compile(
    "(?i)(?:not" + _S + "logged" + _S + "in|please" + _S + "log" + _S + "in"
    "|please" + _S + "run" + _S + "(?:`?claude" + _S + "login`?|/login)"
    "|login" + _S + "required|requires" + _S + "login|unauthori[sz]ed"
    "|authentication" + _S + "required|invalid" + _S + "api" + _S + "key)"
)

CSP = "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
SECURITY_HEADERS = {
    "Content-Security-Policy": CSP,
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-cache",
}

log = logging.getLogger("weekly-recap")

_md = MarkdownIt("commonmark", {"html": False, "linkify": False, "typographer": False}).enable("table").disable("image")


def _link_open(self, tokens, idx, options, env):
    # Links in a recap open in a new tab, so the recap stays open (Jan, 2026-12-04).
    tokens[idx].attrSet("target", "_blank")
    tokens[idx].attrSet("rel", "noopener noreferrer")
    return self.renderToken(tokens, idx, options, env)


_md.add_render_rule("link_open", _link_open)


# ---- storage ---------------------------------------------------------------

def _path(week: str) -> Path:
    return DATA_DIR / f"{week}.md"


def _weeks() -> list[str]:
    if not DATA_DIR.is_dir():
        return []
    return sorted((p.stem for p in DATA_DIR.glob("*.md") if WEEK_RE.match(p.stem)), reverse=True)


def _store(week: str, text: str) -> None:
    """Write atomically; keep the previous text as <week>.<epoch>.md."""
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    target = _path(week)
    if target.exists():
        target.replace(DATA_DIR / f"{week}.{int(time.time())}.md")
        revs = sorted(
            (p for p in DATA_DIR.iterdir() if (m := REV_RE.match(p.name)) and m.group(1) == week),
            key=lambda p: int(REV_RE.match(p.name).group(2)),
        )
        for old in revs[:-KEEP_REVISIONS] if KEEP_REVISIONS > 0 else revs:
            old.unlink(missing_ok=True)
    tmp = DATA_DIR / f".{week}.tmp"
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(target)


# ---- MCP ---------------------------------------------------------------------

def _host_settings() -> TransportSecuritySettings:
    # The SDK answers every Host other than localhost with 421. Behind a
    # reverse proxy the Host header is the public name: list it in
    # MCP_ALLOWED_HOSTS (comma-separated). "*" switches the check off.
    allowed = [h.strip() for h in os.environ.get("MCP_ALLOWED_HOSTS", "").split(",") if h.strip()]
    if allowed == ["*"]:
        return TransportSecuritySettings(enable_dns_rebinding_protection=False)
    hosts = ["127.0.0.1:*", "localhost:*"]
    for h in allowed:
        hosts += [h] if h.endswith(":*") else [h, f"{h}:*"]
    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=hosts,
        allowed_origins=[f"https://{h}" for h in allowed if not h.endswith(":*")],
    )


mcp = FastMCP(
    "weekly-recap",
    instructions="Publish the weekly recap page. The page is read by a person; write it in your own words.",
    stateless_http=True,
    json_response=True,
    transport_security=_host_settings(),
)


@mcp.tool()
def publish_report(week: str, markdown: str) -> dict:
    """Publish (or replace) the recap of one ISO week as a web page.

    Args:
        week: ISO week, for example 2026-W49.
        markdown: the recap in CommonMark with tables. No raw HTML, no images.
            Never quote log lines; text with a sign-in phrase is refused.

    Returns only the page URL, never the text. Errors are tool errors with a short reason.
    """
    week = str(week).strip()
    text = str(markdown).strip()
    if not WEEK_RE.match(week):
        raise ValueError("week: use the ISO form YYYY-Www, for example 2026-W49")
    if not text:
        raise ValueError("markdown is empty")
    if len(text.encode("utf-8")) > MAX_BYTES:
        raise ValueError(f"markdown is larger than {MAX_BYTES} bytes")
    if AUTH_PHRASE_RE.search(text):
        log.warning("publish refused: sign-in phrase in text (week %s)", week)
        raise ValueError("text contains a sign-in phrase; paraphrase it and publish again")
    try:
        _store(week, text + "\n")
    except OSError as e:
        log.error("publish failed for %s: %s", week, type(e).__name__)
        raise ValueError("could not store the report")
    log.info("published %s (%d bytes)", week, len(text))
    return {"published": True, "week": week, "url": f"{PUBLIC_URL}w/{week}"}


# ---- web -----------------------------------------------------------------

STYLE = """
:root{--bg:#262626;--panel:#313131;--fg:#ee9319;--dim:#b0b0b0;--green:#4bff00;--accent:#da5e00;
--amber:#ffad35;--gold:#c38c07;--hot:#fa7f00;--bright:#ffffff;--line:#444444;--link:#ffad35}
*{box-sizing:border-box}
html{background:var(--bg)}
body{margin:0;padding:2rem 1rem 4rem;color:var(--fg);background:var(--bg);
font:15px/1.6 "0xProto Nerd Font","0xProto",ui-monospace,"JetBrains Mono","Fira Code",Menlo,Consolas,monospace}
main{max-width:58rem;margin:0 auto}
a{color:var(--link);text-decoration:none;border-bottom:1px dotted var(--link)}
a:hover{color:var(--bright);border-color:var(--bright)}
.bar{display:flex;justify-content:space-between;flex-wrap:wrap;gap:.5rem;color:var(--dim);
border-bottom:1px solid var(--line);padding-bottom:.6rem;margin-bottom:1.6rem}
.bar b{color:var(--hot);font-weight:600}
.prompt{color:var(--dim)}.prompt::before{content:"$ ";color:var(--green)}
h1,h2,h3{font-weight:600;line-height:1.3}
h1{color:var(--hot);font-size:1.5rem;margin:.2rem 0 1.2rem}
h1::before{content:"# ";color:var(--accent)}
h2{color:var(--amber);font-size:1.15rem;margin:2.2rem 0 .8rem;padding-top:.6rem;border-top:1px dashed var(--line)}
h2::before{content:"## ";color:var(--dim)}
h3{color:var(--gold);font-size:1rem}h3::before{content:"### ";color:var(--dim)}
strong{color:var(--bright)}
ul{padding-left:1.4rem}li::marker{color:var(--accent)}
code{background:var(--panel);border:1px solid var(--line);padding:0 .3rem;border-radius:3px;color:var(--amber)}
pre{background:var(--panel);border:1px solid var(--line);padding:.8rem;overflow-x:auto;border-radius:4px}
pre code{border:0;padding:0}
blockquote{margin:1rem 0;padding:.2rem 1rem;border-left:3px solid var(--amber);color:var(--dim)}
.tw{overflow-x:auto;margin:1rem 0}
table{border-collapse:collapse;min-width:100%;font-size:.92em}
th,td{border:1px solid var(--line);padding:.35rem .7rem;text-align:left;vertical-align:top}
th{background:var(--panel);color:var(--amber);font-weight:600}
tr:hover td{background:var(--panel)}
.weeks{list-style:none;padding:0}.weeks li{padding:.5rem 0;border-bottom:1px solid var(--line);
display:grid;grid-template-columns:7rem 1fr;gap:1.2rem}.weeks li::marker{content:""}
.weeks .w a{color:var(--amber)}.weeks .t{color:var(--fg)}
.foot{margin-top:3rem;color:var(--dim);font-size:.85em;border-top:1px solid var(--line);padding-top:.6rem}
.cursor{display:inline-block;width:.6em;height:1em;background:var(--green);vertical-align:text-bottom}
@media (max-width:30rem){.weeks li{grid-template-columns:1fr;gap:.1rem}}
"""


def _uptime() -> str:
    s = int(time.monotonic() - STARTED)
    d, s = divmod(s, 86400)
    h, s = divmod(s, 3600)
    m = s // 60
    return "up " + (f"{d}d {h}h" if d else f"{h}h {m}m" if h else f"{m}m")


def _page(title: str, crumb: str, body: str) -> HTMLResponse:
    doc = f"""<!doctype html><html lang="nl"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{html.escape(title)}</title><style>{STYLE}</style></head>
<body><main>
<div class="bar"><span><b>{html.escape(SITE_TITLE)}</b> :: <a href="/">~/weeks</a>{crumb}</span>
<span class="prompt">{_uptime()} · v{VERSION}</span></div>
{body}
<div class="foot">generated by the agents · rendered without scripts <span class="cursor"></span></div>
</main></body></html>"""
    return HTMLResponse(doc, headers=SECURITY_HEADERS)


def _title_of(text: str, week: str) -> str:
    for line in text.splitlines():
        if line.startswith("# "):
            return line[2:].strip()
    return f"Recap {week}"


async def index(request):
    weeks = _weeks()
    if not weeks:
        items = '<p class="prompt">ls weeks/</p><p>Nog geen recaps.</p>'
    else:
        rows = []
        for w in weeks:
            t = _title_of(_path(w).read_text(encoding="utf-8"), w)
            rows.append(f'<li><span class="w"><a href="/w/{w}">{w}</a></span><span class="t">{html.escape(t)}</span></li>')
        items = '<p class="prompt">ls -r weeks/</p><ul class="weeks">' + "".join(rows) + "</ul>"
    return _page(SITE_TITLE, "", f"<h1>{html.escape(SITE_TITLE)}</h1>{items}")


async def week_page(request):
    week = request.path_params["week"]
    if not WEEK_RE.match(week) or not _path(week).is_file():
        return _page("404", "", '<p class="prompt">cat weeks/' + html.escape(week) + ".md</p><p>Niet gevonden.</p>")
    text = _path(week).read_text(encoding="utf-8")
    rendered = _md.render(text).replace("<table>", '<div class="tw"><table>').replace("</table>", "</table></div>")
    weeks = _weeks()
    i = weeks.index(week)
    nav = []
    if i + 1 < len(weeks):
        nav.append(f'<a href="/w/{weeks[i + 1]}">← {weeks[i + 1]}</a>')
    if i > 0:
        nav.append(f'<a href="/w/{weeks[i - 1]}">{weeks[i - 1]} →</a>')
    navhtml = f'<p class="prompt">{" · ".join(nav)}</p>' if nav else ""
    return _page(
        _title_of(text, week), f" / {week}",
        f'<p class="prompt">cat weeks/{week}.md</p>{rendered}{navhtml}',
    )


async def healthz(request):
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        probe = DATA_DIR / ".healthz"
        probe.write_text("ok")
        probe.unlink()
    except OSError:
        return PlainTextResponse("data dir not writable\n", status_code=503)
    return PlainTextResponse("ok\n")


async def metrics(request):
    weeks = _weeks()
    last = max((_path(w).stat().st_mtime for w in weeks), default=0)
    body = (
        "# HELP weekly_recap_reports Stored weekly reports.\n# TYPE weekly_recap_reports gauge\n"
        f"weekly_recap_reports {len(weeks)}\n"
        "# HELP weekly_recap_last_publish_timestamp_seconds Time of the newest publish, 0 if none.\n"
        "# TYPE weekly_recap_last_publish_timestamp_seconds gauge\n"
        f"weekly_recap_last_publish_timestamp_seconds {last:.0f}\n"
    )
    return Response(body, media_type="text/plain; version=0.0.4")


# ---- auth + app ----------------------------------------------------------

def _token_hashes() -> dict[str, bytes]:
    """MCP_TOKEN_SHA256: comma-separated `<client>=<sha256 hex of token>`."""
    hashes = {}
    for item in os.environ.get("MCP_TOKEN_SHA256", "").split(","):
        item = item.strip()
        if not item:
            continue
        name, sep, digest = item.partition("=")
        digest = digest.strip().lower()
        if not sep or not name.strip() or not re.fullmatch(r"[0-9a-f]{64}", digest):
            sys.exit("MCP_TOKEN_SHA256: expected <client>=<64 hex chars>, comma-separated")
        hashes[name.strip()] = bytes.fromhex(digest)
    return hashes


class BearerAuth:
    """Bearer token check for /mcp only; the web pages stay open. Refusals are 403."""

    def __init__(self, app, hashes: dict[str, bytes]):
        self.app = app
        self.hashes = hashes

    def _ok(self, scope) -> bool:
        for key, value in scope.get("headers", []):
            if key == b"authorization":
                scheme, _, token = value.decode("latin-1").partition(" ")
                if scheme.lower() != "bearer" or not token.strip():
                    return False
                presented = hashlib.sha256(token.strip().encode()).digest()
                ok = False
                for digest in self.hashes.values():
                    ok |= hmac.compare_digest(presented, digest)
                return ok
        return False

    async def __call__(self, scope, receive, send):
        path = scope.get("path", "")
        if scope["type"] != "http" or not (path == "/mcp" or path.startswith("/mcp/")) or self._ok(scope):
            return await self.app(scope, receive, send)
        log.warning("refused /mcp request without a valid bearer token")
        await JSONResponse({"error": "forbidden"}, status_code=403)(scope, receive, send)


def build_app():
    hashes = _token_hashes()
    if not hashes:
        sys.exit("set MCP_TOKEN_SHA256: without a token nobody can publish")
    app = mcp.streamable_http_app()  # serves /mcp and runs the session manager
    app.router.routes.extend([
        Route("/", index),
        Route("/w/{week}", week_page),
        Route("/healthz", healthz),
        Route("/metrics", metrics),
    ])
    log.info("bearer auth on for %d client(s): %s", len(hashes), ", ".join(sorted(hashes)))
    return BearerAuth(app, hashes)


def main():
    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(name)s: %(message)s")
    port = int(os.environ.get("PORT", "8080"))
    uvicorn.run(build_app(), host="0.0.0.0", port=port, log_level="info", proxy_headers=False)


if __name__ == "__main__":
    main()
