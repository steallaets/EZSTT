"""Only the explicit download and forwarding workers may use Python sockets."""
import sys
import threading
from contextlib import contextmanager

_permission = threading.local()


@contextmanager
def outbound():
    previous = getattr(_permission, "active", False)
    _permission.active = True
    try:
        yield
    finally:
        _permission.active = previous


def guard(event, args):
    if event in ("socket.connect", "socket.getaddrinfo", "socket.sendto", "socket.gethostbyname"):
        if not getattr(_permission, "active", False):
            raise PermissionError("Network access disabled")


def install():
    sys.addaudithook(guard)
