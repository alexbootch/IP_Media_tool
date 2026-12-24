"""Manual Windows entry point for the IP Media Tool web control service."""

import argparse
from ipaddress import ip_address
import os
from pathlib import Path


def main():
    """Serve local HTTP or HTTPS with the administrator's supplied certificate."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1", type=ip_address)
    parser.add_argument("--port", default=8080, type=int)
    parser.add_argument("--tls-cert", type=Path)
    parser.add_argument("--tls-key", type=Path)
    arguments = parser.parse_args()
    if os.name != "nt":
        parser.error("This entry point requires Windows.")
    if not 1 <= arguments.port <= 65535:
        parser.error("--port must be between 1 and 65535.")
    if bool(arguments.tls_cert) != bool(arguments.tls_key):
        parser.error("Supply both --tls-cert and --tls-key.")
    if not arguments.host.is_loopback and not arguments.tls_cert:
        parser.error("A non-loopback address requires --tls-cert and --tls-key.")

    tls = {}
    if arguments.tls_cert:
        if not (arguments.tls_cert.is_file() and arguments.tls_key.is_file()):
            parser.error("The TLS certificate and private key must be existing files.")
        tls = {"ssl_certfile": str(arguments.tls_cert), "ssl_keyfile": str(arguments.tls_key)}
        os.environ["IP_MEDIA_TOOL_COOKIE_SECURE"] = "true"

    import uvicorn

    uvicorn.run("converter.control.app:app", host=str(arguments.host), port=arguments.port,
                workers=1, proxy_headers=False, access_log=False, limit_concurrency=32,
                timeout_graceful_shutdown=5, **tls)


if __name__ == "__main__":
    main()
