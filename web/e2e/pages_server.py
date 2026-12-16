"""The hosted-pages routes of the real bot, for the browser test (``e2e/pages.spec.ts``).

    uv run --project ../bot python e2e/pages_server.py --port 9433 [--home DIR]

It runs ``PageHost`` (``bot/src/claude_assistant/pages.py``) on a store of
its own, with one agent (``main``) and its deck already published, on
loopback. Cloudflare Access is played by a cookie: every path but the page
files (``/app/pages/v/``, the Bypass application) and ``/_test`` needs
``CF_Authorization=signed-in``, and the Origin check is v2's own
(``refuse_foreign_origin``). ``/_test/*`` stands for the agent: ``GET
/_test/page`` names the deck, ``GET /_test/state`` is ``page_state()`` and
``POST /_test/action {name, args}`` is ``page_action``
and ``POST /_test/republish`` is ``publish_page`` of the deck again.
"""
from __future__ import annotations

import argparse
import contextlib
import tempfile
from pathlib import Path

import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from claude_assistant.app_v2.request import Refusal, refuse_foreign_origin
from claude_assistant.layout import Layout
from claude_assistant.pages import PageError, PageHost
from claude_assistant.store import Store

DECK = """<!doctype html>
<html><head><meta charset="utf-8"><title>Test deck</title>
<style>body { font: 32px sans-serif; } </style></head>
<body>
<h1 id="slide"></h1>
<script>
  const total = 3;
  let index = 0;
  function show(i) {
    index = Math.max(0, Math.min(total - 1, i));
    document.getElementById("slide").textContent = "Slide " + (index + 1);
    claub.state({ slide: index + 1, of: total });
    return index + 1;
  }
  claub.action("next", () => show(index + 1), "next slide");
  claub.action("prev", () => show(index - 1), "previous slide");
  claub.action("fail", () => { throw new Error("no such slide"); });
  claub.action("restore", (s) => show(s.slide - 1), "back to where the tab was");
  document.addEventListener("keydown", (e) => {
    if (e.key === "ArrowRight") show(index + 1);
    if (e.key === "ArrowLeft") show(index - 1);
  });
  show(0);
</script>
</body></html>
"""


def build(port: int, home: Path) -> Starlette:
    store = Store.open(home / "data" / "claub.sqlite3")
    layout = Layout.open(home, store)
    if store.topics.by_agent("main") is None:
        store.topics.create_top_level("Main", actor="seed")
    url = f"http://127.0.0.1:{port}"
    host = PageHost(store, home / "data" / "pages", url, workspace=layout.workspace_dir,
                    roots=layout.agent_file_roots)
    deck = layout.agent_dir("main") / "deck"
    deck.mkdir(parents=True, exist_ok=True)
    (deck / "index.html").write_text(DECK)
    (deck / "notes.md").write_text("# Notes")
    published: dict = {}

    async def authorize(headers) -> None:
        refuse_foreign_origin(headers, url)
        if "CF_Authorization=signed-in" not in headers.get("cookie", ""):
            raise Refusal(401, "unauthorized", "Sign in through Cloudflare Access.")

    async def page(request: Request) -> JSONResponse:
        return JSONResponse(published)

    async def state(request: Request) -> JSONResponse:
        try:
            return JSONResponse(host.state("main"))
        except PageError as exc:
            return JSONResponse({"error": str(exc)}, status_code=409)

    async def republish(request: Request) -> JSONResponse:
        (deck / "index.html").write_text(DECK.replace("</h1>", "</h1><p id=\"again\">republished</p>"))
        return JSONResponse(await host.publish("main", "c_e2e", str(deck)))

    async def action(request: Request) -> JSONResponse:
        body = await request.json()
        try:
            return JSONResponse(await host.act("main", body["name"], body.get("args")))
        except PageError as exc:
            return JSONResponse({"error": str(exc)}, status_code=409)

    @contextlib.asynccontextmanager
    async def lifespan(app):
        published.update(await host.publish("main", "c_e2e", str(deck)))
        yield

    return Starlette(routes=[
        Route("/_test/page", page), Route("/_test/state", state), Route("/_test/action", action, methods=["POST"]),
        Route("/_test/republish", republish, methods=["POST"]),
        *host.routes(authorize),
    ], lifespan=lifespan)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=9433)
    parser.add_argument("--home", help="the instance's folder; a restart on the same one keeps the page's id")
    args = parser.parse_args()
    home = Path(args.home) if args.home else Path(tempfile.mkdtemp(prefix="claub-pages-e2e-"))
    uvicorn.run(build(args.port, home), host="127.0.0.1", port=args.port, log_level="warning")
