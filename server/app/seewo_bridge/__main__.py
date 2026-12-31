"""Entry point: ``python -m seewo_bridge``."""

from __future__ import annotations

import logging
import os
import signal
import sys
import threading

from . import __version__, vault
from .config import Config, ConfigError, decode_key, encode_key, load_config
from .http_api import make_server
from .onebot_ws import ReverseWsClient
from .seewo import SeewoClient
from .service import BridgeService
from .session import SessionStore
from .settings import SettingsStore

log = logging.getLogger("seewo_bridge")

KEY_FILE = ".session_key"


def load_or_create_key(config: Config) -> bytes:
    """SESSION_KEY when given; otherwise a random key generated once in the data directory."""
    if config.session_key is not None:
        return config.session_key
    path = os.path.join(config.data_dir, KEY_FILE)
    blob = vault.read_bytes(path)
    if blob is None:
        key = vault.generate_key()
        vault.write_private(path, encode_key(key).encode("ascii"))
        log.info("generated a new session key: %s (set SESSION_KEY to supply your own)", path)
        return key
    return decode_key(blob.decode("ascii"), f"session key file {path}")


def main(argv=None) -> int:
    try:
        config = load_config()
    except ConfigError as err:
        print(f"configuration error: {err}", file=sys.stderr)
        return 2

    logging.basicConfig(
        level=getattr(logging, config.log_level),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        stream=sys.stdout,
    )
    log.info("seewo-bridge %s starting", __version__)
    try:
        os.makedirs(config.data_dir, mode=0o700, exist_ok=True)
        key = load_or_create_key(config)
    except (OSError, ConfigError, ValueError) as err:
        print(f"cannot use data directory {config.data_dir!r}: {err}", file=sys.stderr)
        return 2

    store = SessionStore(config.data_dir, key)
    store.load()
    initial = {
        "ai": {"enabled": bool(config.ai_base_url and config.ai_model), "baseUrl": config.ai_base_url,
               "apiKey": config.ai_api_key, "model": config.ai_model},
        "onebot": {"enabled": bool(config.onebot_api_url), "apiUrl": config.onebot_api_url,
                   "accessToken": config.onebot_access_token},
    }
    settings = SettingsStore(config.data_dir, key, initial=initial)
    client = SeewoClient(timeout=30.0, proxy=config.https_proxy)
    service = BridgeService(
        store,
        client,
        allow_send=config.allow_send,
        probe_interval=config.probe_interval,
        send_min_interval=config.send_min_interval,
        max_image_bytes=config.max_image_bytes,
    )
    service.start()
    ws_client = ReverseWsClient(service, settings)
    try:
        server = make_server(config, service, settings)
    except OSError as err:
        print(f"cannot listen on {config.host}:{config.port}: {err}", file=sys.stderr)
        service.stop()
        return 2
    ws_client.start()

    log.info("listening on http://%s:%d (sending %s, probe every %ds)", config.host, config.port,
             "enabled" if config.allow_send else "disabled", config.probe_interval)
    stopping = threading.Event()

    def _shutdown(signum, frame):  # noqa: ARG001 - signal handler signature
        if not stopping.is_set():
            stopping.set()
            threading.Thread(target=server.shutdown, daemon=True).start()

    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            signal.signal(sig, _shutdown)
        except (ValueError, OSError):
            pass

    try:
        server.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        pass
    finally:
        ws_client.stop()
        ws_client.join(timeout=3.0)
        server.server_close()
        service.stop()
        log.info("stopped")
    return 0


if __name__ == "__main__":
    sys.exit(main())
