"""Starts the app: `python -m money.serve app.py --server.port 8501`, as `streamlit run` takes them.

The same as `streamlit run`, plus a few lines of CSS in the page Streamlit serves first. Before the
app's own CSS arrives the browser spends a second or two loading Streamlit's scripts, and showed a
white page with Streamlit's narrow loading skeleton, like a phone's layout, before the dark icon-rail
page (the user's report, 2026-12-14). With PRELOAD_CSS that time is a plain dark page: the page is
the dark look's background, and Streamlit's own content stays hidden until the look's CSS
(theme.CSS, which app.py draws first) shows it. If that never comes, as when the server is down, it
shows anyway after REVEAL_AFTER, so Streamlit's connection error isn't hidden.

Streamlit has no setting for its page's <head>, so this wraps its static-file handler
(streamlit.web.server.starlette.starlette_static_routes, Streamlit 1.67). If a later Streamlit moves
it, the app still starts, as plain `streamlit run`, and says so.
"""

from __future__ import annotations

import sys

from money.theme import DARK_PALETTE

REVEAL_AFTER = "4s"
_MARK = "<!-- money.serve -->"
PRELOAD_CSS = f"""{_MARK}<style>
html, body {{ background: {DARK_PALETTE["bg"]}; }}
#root {{ visibility: hidden; animation: ns-reveal 0s {REVEAL_AFTER} forwards; }}
@keyframes ns-reveal {{ to {{ visibility: visible; }} }}
</style>"""


def inject(html: str) -> str:
    """index.html with PRELOAD_CSS at the end of its <head>, once."""
    if _MARK in html or "</head>" not in html:
        return html
    return html.replace("</head>", PRELOAD_CSS + "\n</head>", 1)


def patch_streamlit() -> bool:
    """Make Streamlit serve its index.html through inject(). False if this Streamlit has no such handler."""
    try:
        from starlette.responses import FileResponse, HTMLResponse
        from streamlit.web.server.starlette import starlette_static_routes as routes
    except ImportError:
        return False
    original = getattr(routes, "create_streamlit_static_handler", None)
    if original is None or getattr(original, "_money_serve", False):
        return original is not None

    def create(directory: str, base_url: str | None):
        handler = original(directory, base_url)
        index_path = getattr(handler, "_index_path", None)
        get_response = handler.get_response

        async def get_response_with_css(path, scope):
            response = await get_response(path, scope)
            if isinstance(response, FileResponse) and index_path and response.path == index_path:
                with open(index_path, encoding="utf-8") as f:
                    page = HTMLResponse(inject(f.read()), status_code=response.status_code)
                page.headers["Cache-Control"] = response.headers.get("Cache-Control", "no-cache")
                return page
            return response

        handler.get_response = get_response_with_css
        return handler

    create._money_serve = True
    routes.create_streamlit_static_handler = create
    return True


def main(argv: list[str]) -> int:
    if not patch_streamlit():
        print("money.serve: this Streamlit serves its page differently; starting without the dark "
              "preload (a white flash on load).", file=sys.stderr)
    from streamlit.web import cli

    sys.argv = ["streamlit", "run", *argv]
    return cli.main()


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
