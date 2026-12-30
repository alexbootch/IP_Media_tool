"""Manual Windows entry point for the IP Media Tool web control service."""

import argparse
import asyncio
from contextlib import suppress
from dataclasses import dataclass
from ipaddress import ip_address
import json
import logging
import os
from pathlib import Path
import ssl
import subprocess

from converter.platform_layout import RELEASE_ROOT


LOGGER = logging.getLogger("uvicorn.error")
CERTIFICATE_CHECK_SECONDS = 30


@dataclass(frozen=True, slots=True)
class LanCertificate:
    """The managed certificate and the Windows LAN addresses in use now."""

    path: Path
    addresses: tuple[str, ...]
    fingerprint: str


def ensure_certificate():
    """Ask the same Windows helper used by the installer to create or reuse the certificate."""
    helper = RELEASE_ROOT / "tools" / "install" / "ensure-windows-tls.ps1"
    if not helper.is_file():
        helper = Path(os.environ["ProgramFiles"]) / "IP Media Tool" / "runtime" / helper.name
    if not helper.is_file():
        raise RuntimeError("Windows TLS helper is missing. Run the Windows installer again.")
    powershell = Path(os.environ["SystemRoot"]) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    result = subprocess.run(
        [str(powershell), "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(helper)],
        capture_output=True, encoding="utf-8", errors="replace", timeout=60, creationflags=subprocess.CREATE_NO_WINDOW,
    )
    if result.returncode:
        raise RuntimeError("Windows TLS provisioning failed: " + (result.stderr.strip()[-1600:] or f"exit {result.returncode}"))
    state = json.loads(result.stdout)
    return LanCertificate(Path(state["certificate"]), tuple(state["addresses"]), state["fingerprint"])


def log_addresses(certificate, host, port):
    """Report the currently usable URLs and the fingerprint a LAN client can verify."""
    addresses = certificate.addresses or ("127.0.0.1",)
    if not host.is_unspecified:
        addresses = (str(host),)
    LOGGER.info("IP Media Tool HTTPS: %s", ", ".join(f"https://{address}:{port}" for address in addresses))
    LOGGER.info("HTTPS certificate SHA-256: %s", certificate.fingerprint)


async def serve_managed(config, managed, host, port, *, server=None):
    """Use a fresh TLS context for new handshakes when Windows changes IPv4 addresses."""
    import uvicorn

    config.load()
    listener_context = context = config.ssl

    def select_certificate(connection, _server_name, _initial_context):
        """Select the active context even when clients connect by IP without a DNS SNI name."""
        if connection.context is not context:
            connection.context = context

    listener_context.sni_callback = select_certificate

    async def refresh():
        """Update only future handshakes, preserving live web connections."""
        nonlocal managed, context
        while True:
            await asyncio.sleep(CERTIFICATE_CHECK_SECONDS)
            try:
                current = await asyncio.to_thread(ensure_certificate)
                if current.fingerprint != managed.fingerprint:
                    replacement = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
                    replacement.load_cert_chain(current.path)
                    context = replacement
                if current != managed:
                    log_addresses(current, host, port)
                managed = current
            except (OSError, ValueError, KeyError, RuntimeError, subprocess.SubprocessError) as error:
                LOGGER.warning("Windows HTTPS certificate refresh failed: %s", error)

    log_addresses(managed, host, port)
    monitor = asyncio.create_task(refresh())
    try:
        await (server if server is not None else uvicorn.Server(config)).serve()
    finally:
        monitor.cancel()
        with suppress(asyncio.CancelledError):
            await monitor


def main():
    """Serve HTTPS on Windows with managed TLS or an explicitly supplied certificate."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="0.0.0.0", type=ip_address)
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
    if arguments.host.version != 4 and not arguments.tls_cert:
        parser.error("Managed certificates support IPv4. For IPv6, supply --tls-cert and --tls-key.")

    managed = None
    if arguments.tls_cert:
        if not (arguments.tls_cert.is_file() and arguments.tls_key.is_file()):
            parser.error("The TLS certificate and private key must be existing files.")
        tls = {"ssl_certfile": str(arguments.tls_cert), "ssl_keyfile": str(arguments.tls_key)}
    else:
        try:
            managed = ensure_certificate()
        except (OSError, ValueError, KeyError, RuntimeError, subprocess.SubprocessError) as error:
            parser.error(str(error))
        tls = {"ssl_certfile": str(managed.path)}
    os.environ["IP_MEDIA_TOOL_COOKIE_SECURE"] = "true"

    import uvicorn
    from converter.control.windows_nodes import windows_application

    config = uvicorn.Config(windows_application(), host=str(arguments.host), port=arguments.port,
                            workers=1, proxy_headers=False, access_log=False, limit_concurrency=32,
                            timeout_graceful_shutdown=5, **tls)
    if managed is None:
        uvicorn.Server(config).run()
    else:
        asyncio.run(serve_managed(config, managed, arguments.host, arguments.port))


if __name__ == "__main__":
    main()
