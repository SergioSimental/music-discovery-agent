"""Only one Music Scout at a time (one Live, one Test). Starting it again while it runs in the tray brings the
running one to the front instead of starting a second copy, which could otherwise run the schedule twice.
A local socket (a named pipe on Windows) only this user's programs on this computer can reach; nothing goes over
the network.

The later start sends one short word and waits for the running copy to answer "ok" before it hangs up: on
Windows a message can be lost if the sender hangs up before it has been read.
"""
from __future__ import annotations

import getpass
import os
import re
from functools import partial

from PySide6.QtCore import QObject, Signal
from PySide6.QtNetwork import QLocalServer, QLocalSocket

SHOW = b"show"
QUIT = b"quit"   # from the installer (Music Scout.exe --quit): it's about to replace or remove the app
ACK = b"ok"


def server_name(test: bool = False) -> str:
    """One name per user and mode. MUSIC_SCOUT_INSTANCE_SUFFIX (the test suite) keeps a test's copy apart from
    a Music Scout you have open, so a test can never ask your real one to show itself or quit."""
    try:
        user = getpass.getuser()
    except Exception:  # noqa: BLE001 - no user name: one name for everyone on this computer is still fine
        user = "user"
    suffix = re.sub(r"[^A-Za-z0-9_-]", "_", os.environ.get("MUSIC_SCOUT_INSTANCE_SUFFIX", ""))[:40]
    return f"MusicScout-{re.sub(r'[^A-Za-z0-9_-]', '_', user)[:40]}-{'test' if test else 'live'}" \
        + (f"-{suffix}" if suffix else "")


def tell_running(name: str, message: bytes = SHOW, timeout_ms: int = 1500) -> bool:
    """True if a Music Scout is already running under this name. It's sent `message`; this waits (up to
    timeout_ms) for it to say it got it. Call it before this process starts its own SingleInstance."""
    sock = QLocalSocket()
    sock.connectToServer(name)
    if not sock.waitForConnected(min(timeout_ms, 800)):
        return False
    sock.write(message + b"\n")
    sock.flush()
    sock.waitForBytesWritten(timeout_ms)
    sock.waitForReadyRead(timeout_ms)   # the answer; a copy too busy to answer still counts as running
    sock.disconnectFromServer()
    if sock.state() != QLocalSocket.LocalSocketState.UnconnectedState:
        sock.waitForDisconnected(timeout_ms)
    return True


class SingleInstance(QObject):
    """Listens for later starts; `asked` is emitted with what they sent ("show", "tray" from a login start, or
    "quit" from the installer).
    Never blocks the window: it reads when the data arrives."""
    asked = Signal(str)

    def __init__(self, name: str):
        super().__init__()
        self._socks = []
        self.server = QLocalServer(self)
        self.server.setSocketOptions(QLocalServer.SocketOption.UserAccessOption)
        if not self.server.listen(name):
            QLocalServer.removeServer(name)   # left behind by a crash
            self.server.listen(name)
        self.server.newConnection.connect(self._new)

    def _new(self) -> None:
        while self.server.hasPendingConnections():
            sock = self.server.nextPendingConnection()
            self._socks.append(sock)
            sock.readyRead.connect(partial(self._read, sock))
            sock.disconnected.connect(partial(self._gone, sock))
            if sock.bytesAvailable():
                self._read(sock)

    def _read(self, sock) -> None:
        if not sock.canReadLine() and sock.bytesAvailable() < 32:
            return   # the rest is on its way
        data = bytes(sock.readAll().data()).strip()[:32]
        sock.write(ACK)
        sock.flush()
        if data:
            self.asked.emit(data.decode("ascii", "replace"))

    def _gone(self, sock) -> None:
        # Not deleted here: on Windows, deleting a pipe that's still winding down can crash. Each one is a few
        # bytes, one per later start, and goes with the server when Music Scout quits.
        sock.readyRead.disconnect()

    def close(self) -> None:
        """Stop listening (Music Scout is quitting)."""
        self.server.close()
