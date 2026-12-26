# SPDX-FileCopyrightText: 2026 Brett Viren
# SPDX-License-Identifier: GPL-3.0-or-later

"""Running the web UI."""

from __future__ import annotations

import logging

import click

from .. import IndiocdbError, config


def serve(port: int | None = None, launch: bool = True) -> None:
    from werkzeug.serving import make_server

    from . import create_app
    logging.getLogger("werkzeug").setLevel(logging.WARNING)  # its request lines would have the token
    port = config.load().port if port is None else port
    app = create_app()
    try:
        server = make_server("127.0.0.1", port, app, threaded=True)
    except (OSError, SystemExit) as exc:
        raise IndiocdbError(f"cannot listen on 127.0.0.1:{port}: {exc}; try --port") from None
    url = f"http://127.0.0.1:{server.server_port}/?token={app.config['TOKEN']}"
    click.echo(url)
    click.echo("Ctrl-C stops it.", err=True)
    if launch:
        click.launch(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
