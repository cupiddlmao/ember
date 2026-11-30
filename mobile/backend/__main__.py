"""Start the Ember mobile API with ``python -m mobile.backend``."""
from __future__ import annotations

import logging
import sys
import threading

from .config import ConfigurationError, Settings
from .http_api import VERSION, create_server


def main() -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )
    try:
        settings = Settings.from_env()
    except ConfigurationError as error:
        print(f"Ember API: {error}", file=sys.stderr)
        return 2

    server = create_server(settings)
    logging.getLogger("ember.api").info(
        "Ember API %s listening on %s:%s", VERSION, settings.host, settings.port
    )
    if server.local is not None:
        def warm_scan() -> None:
            try:
                count = server.local.refresh()
                logging.getLogger("ember.api").info("Local library: %d tracks", count)
            except Exception:
                logging.getLogger("ember.api").exception("Initial library scan failed")

        threading.Thread(target=warm_scan, daemon=True, name="library-scan").start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
