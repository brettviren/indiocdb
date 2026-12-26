# SPDX-FileCopyrightText: 2026 Brett Viren
# SPDX-License-Identifier: GPL-3.0-or-later

"""The web UI (section 10.2): server-rendered pages for one user, on their own computer.

What keeps others out (section 12), after WCKB's ``web``: it listens on 127.0.0.1; every client must have
the token, given once in the URL and then kept in a cookie; the ``Host`` header must name this computer
(against DNS rebinding); and every form has a CSRF field.  Only feeds go without the token: each has an
address of its own that nobody can guess.

Everything a site said is escaped by the templates.  Pages work without JavaScript, and have none.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import secrets
from collections import OrderedDict
from pathlib import Path
from urllib.parse import urlencode

from flask import Flask, abort, g, redirect, render_template, request

from .. import IndiocdbError, UsageError
from ..config import Config
from ..service import Service

log = logging.getLogger(__name__)

HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
#: Of our own pages.  Files have a stricter one (``pages.file``).
POLICY = ("default-src 'none'; style-src 'self'; img-src 'self' data:; form-action 'self'; frame-ancestors 'none'; "
          "base-uri 'none'")


def service() -> Service:
    """This request's service: SQLite connections stay within a thread."""
    if "service" not in g:
        from flask import current_app
        g.service = Service(current_app.config["LOAD"]())
    return g.service


def create_app(config: Config | None = None, token: str | None = None) -> Flask:
    """The app.  Without ``token`` a new one is made: ``app.config["TOKEN"]``."""
    from .. import config as configuration
    here = Path(__file__).parent
    app = Flask("indiocdb.web", template_folder=str(here / "templates"), static_folder=str(here / "static"))
    app.config.update(
        TOKEN=token or secrets.token_urlsafe(24), CSRF=secrets.token_urlsafe(24), MAX_CONTENT_LENGTH=4 * 1024 * 1024,
        # settings may change while it runs, by `indiocdb site add`
        LOAD=lambda: config or configuration.load(), UNDO=OrderedDict())
    app.jinja_env.trim_blocks = app.jinja_env.lstrip_blocks = True
    # cookies don't tell ports apart: each running server has a name of its own
    cookie = "indiocdb-" + hashlib.sha256(app.config["TOKEN"].encode()).hexdigest()[:10]

    @app.before_request
    def guard():
        host = request.host
        name = host[1:].partition("]")[0] if host.startswith("[") else host.partition(":")[0]
        if name.lower() not in HOSTS:
            log.warning("refused a request for host %s", host)
            abort(400, "This server answers only to 127.0.0.1 and localhost.")
        if request.endpoint in ("pages.feed", "static"):
            return None
        given = request.args.get("token")
        if given is not None:
            if not _same(given, app.config["TOKEN"]):
                abort(403, "The token in this address is not the one of the server that runs now.")
            rest = urlencode([(k, v) for k, v in request.args.items(multi=True) if k != "token"])
            answer = redirect(_local(request.path) + ("?" + rest if rest else ""))
            answer.set_cookie(cookie, given, httponly=True, samesite="Lax")
            return answer
        if not _same(request.cookies.get(cookie, ""), app.config["TOKEN"]):
            abort(403, "Open the address that `indiocdb web` printed: it ends in ?token=…")
        if request.method not in ("GET", "HEAD") and not _same(request.form.get("csrf", ""), app.config["CSRF"]):
            abort(400, "The form is too old, or came from another site. Reload the page and try again.")
        return None

    @app.after_request
    def harden(answer):
        answer.headers.setdefault("Content-Security-Policy", POLICY)
        answer.headers["X-Content-Type-Options"] = "nosniff"
        answer.headers["Referrer-Policy"] = "no-referrer"
        answer.headers["Cross-Origin-Resource-Policy"] = "same-origin"
        if request.endpoint != "static":
            answer.headers["Cache-Control"] = "no-store" if request.endpoint != "pages.feed" else "private, no-cache"
        return answer

    @app.teardown_appcontext
    def close(exc):
        if (s := g.pop("service", None)) is not None:
            s.close()

    @app.errorhandler(IndiocdbError)
    def told(exc):
        code = 400 if isinstance(exc, UsageError) else 500
        return render_template("error.html", message=str(exc), code=code), code

    for code in (400, 403, 404, 405, 413):
        @app.errorhandler(code)
        def refused(exc, code=code):
            return render_template("error.html", message=exc.description, code=code), code

    @app.context_processor
    def common():
        return {"csrf": app.config["CSRF"]}

    from . import pages
    pages.install(app)
    app.register_blueprint(pages.bp)
    return app


def _same(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode(), b.encode())


def _local(path: str) -> str:
    """A path to redirect to that cannot lead to another host (``//evil``, ``/\\evil``)."""
    if not path.startswith("/") or path[1:2] in ("/", "\\") or "\\" in path or any(ord(c) < 32 for c in path):
        return "/"
    return path
