"""Adapt the two inherited, private Electron channels on Windows.

libuv gives the child CRT pipe descriptors on Windows. They are not Winsock
sockets. Keep all existing framing and timeouts on the application side.
"""
import os
import socket
import stat
import threading
from contextlib import suppress


def prepare_descriptors():
    if os.name != "nt":
        return
    import msvcrt
    for fd in (3, 4, 5):
        try:
            info = os.fstat(fd)
        except OSError:
            if fd == 3:
                raise RuntimeError("缺少桌面启动通道") from None
            continue
        if not stat.S_ISFIFO(info.st_mode):
            if fd == 3:
                raise RuntimeError("无效的桌面启动通道")
            continue
        os.set_handle_inheritable(msvcrt.get_osfhandle(fd), False)
        msvcrt.setmode(fd, os.O_BINARY)


def _relay(fd, stack):
    # No listener or externally supplied address. Check both endpoints before
    # handling any data, including Python builds that emulate socketpair.
    client, peer = socket.socketpair()
    stack.callback(peer.close)
    if peer.getsockname() != client.getpeername() or client.getsockname() != peer.getpeername():
        client.close()
        raise RuntimeError("无效的本机通道")
    client.set_inheritable(False)
    peer.set_inheritable(False)

    def stop():
        with suppress(OSError):
            peer.shutdown(socket.SHUT_RDWR)

    def receive():
        try:
            while block := os.read(fd, 65536):
                peer.sendall(block)
        except OSError:
            pass
        finally:
            stop()

    def send():
        try:
            while block := peer.recv(65536):
                view = memoryview(block)
                while view:
                    count = os.write(fd, view)
                    if count <= 0:
                        return
                    view = view[count:]
        except OSError:
            pass
        finally:
            stop()

    stack.callback(stop)
    for fn in (receive, send):
        threading.Thread(target=fn, name="desktop-pipe", daemon=True).start()
    return client.detach()


def channel(fd, stack):
    if os.name != "nt":
        return fd
    if not stat.S_ISFIFO(os.fstat(fd).st_mode):
        raise RuntimeError("缺少桌面私有通道")
    return _relay(fd, stack)
