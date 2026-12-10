"""Small network helpers of the protocol layer."""

from __future__ import annotations

import socket


def primary_local_ip() -> str:
    """Return the IPv4 address the host uses to reach the Internet.

    Opens a UDP socket and "connects" it without sending anything, which only
    makes the OS choose its default route.
    """
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        try:
            sock.connect(("8.8.8.8", 80))
            return sock.getsockname()[0]
        except OSError:
            return "127.0.0.1"
