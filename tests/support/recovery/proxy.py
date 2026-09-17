"""Plaintext PostgreSQL test proxy: drop COMMIT acknowledgement by backend PID.

Only used with the owned, sslmode=disable test database. The server's actual
CommandComplete(COMMIT) is intercepted before any of its bytes reach the app.
An independent connection must additionally witness the committed row.
"""
from __future__ import annotations

import socket
import struct
import threading
import time

from psycopg.conninfo import conninfo_to_dict, make_conninfo


def receive(sock, length):
    parts = bytearray()
    while len(parts) < length:
        data = sock.recv(length-len(parts))
        if not data:
            raise EOFError
        parts.extend(data)
    return bytes(parts)


class CommitProxy:
    def __init__(self, database_url):
        info = conninfo_to_dict(database_url)
        assert info.get("sslmode") == "disable"
        self.target = (info["host"], int(info["port"]))
        self.listener = socket.socket()
        self.listener.bind(("127.0.0.1", 0))
        self.listener.listen()
        self.listener.settimeout(0.2)
        self.url = make_conninfo(database_url, port=self.listener.getsockname()[1])
        self.stopped = threading.Event()
        self.dropped = threading.Event()
        self.target_pid = None
        self.evidence = None
        self.sockets = []
        self.thread = threading.Thread(target=self.accept, daemon=True)
        self.thread.start()

    def accept(self):
        while not self.stopped.is_set():
            try:
                client, _ = self.listener.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            threading.Thread(target=self.bridge, args=(client,), daemon=True).start()

    def arm(self, backend_pid):
        self.target_pid = backend_pid

    def bridge(self, client):
        try:
            server = socket.create_connection(self.target, timeout=5)
            server.settimeout(None)
        except OSError:
            client.close()
            return
        self.sockets.extend((client, server))
        client.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        server.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        def uplink():
            try:
                while data := client.recv(65536):
                    server.sendall(data)
            except OSError:
                pass
            finally:
                self.shutdown(server)
        threading.Thread(target=uplink, daemon=True).start()
        pid = None
        try:
            while True:
                header = receive(server, 5)
                size = struct.unpack("!I", header[1:])[0]
                body = receive(server, size-4)
                if header[:1] == b"K":
                    pid = struct.unpack("!I", body[:4])[0]
                if pid == self.target_pid and header[:1] == b"C" and body == b"COMMIT\0":
                    self.evidence = {"backend_pid": pid, "server_message": "CommandComplete(COMMIT)",
                                     "acknowledgement_delivered": False, "at": time.monotonic()}
                    self.dropped.set()
                    return
                client.sendall(header + body)
        except (OSError, EOFError):
            pass
        finally:
            self.shutdown(client)
            self.shutdown(server)

    @staticmethod
    def shutdown(sock):
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        sock.close()

    def close(self):
        self.stopped.set()
        self.listener.close()
        for sock in self.sockets:
            self.shutdown(sock)
        self.thread.join(timeout=2)
