"""Owned, disposable PostgreSQL. Never restart a user-supplied database."""
from __future__ import annotations

import json
import secrets
import socket
import subprocess
import time
import uuid
from dataclasses import dataclass

import psycopg
from psycopg.conninfo import make_conninfo


def docker(*args: str) -> str:
    completed = subprocess.run(["docker", *args], capture_output=True, text=True, timeout=45)
    if completed.returncode:
        # Do not echo environment assignments or connection credentials.
        raise RuntimeError(f"Docker {args[0]} failed: {completed.stderr.strip()}")
    return completed.stdout.strip()


@dataclass
class IsolatedPostgres:
    image: str = "postgres:17-alpine"
    container_id: str | None = None
    volume: str | None = None
    url: str = ""
    owner: str = ""

    def __enter__(self):
        self.owner = uuid.uuid4().hex
        label = f"tdtech.recovery.owner={self.owner}"
        self.volume = "tdtech-recovery-" + self.owner
        docker("image", "inspect", self.image)  # Explicit image; no implicit pull.
        docker("volume", "create", "--label", label, self.volume)
        try:
            password = secrets.token_hex(24)
            with socket.socket() as listener:
                listener.bind(("127.0.0.1", 0))
                port = str(listener.getsockname()[1])
            self.container_id = docker("run", "--detach", "--label", label,
                "--name", "tdtech-recovery-" + self.owner,
                "--publish", f"127.0.0.1:{port}:5432", "--env", "POSTGRES_PASSWORD=" + password,
                "--mount", f"type=volume,src={self.volume},dst=/var/lib/postgresql/data",
                self.image, "-c", "fsync=on", "-c", "synchronous_commit=on", "-c", "full_page_writes=on",
                "-c", "max_connections=160")
            details = json.loads(docker("inspect", self.container_id))[0]
            port = details["NetworkSettings"]["Ports"]["5432/tcp"][0]["HostPort"]
            self.url = make_conninfo(host="127.0.0.1", port=port, dbname="postgres", user="postgres",
                                     password=password, sslmode="disable", connect_timeout=2)
            self.wait_ready()
            return self
        except BaseException:
            self.close()
            raise

    def wait_ready(self):
        deadline = time.monotonic() + 35
        while time.monotonic() < deadline:
            try:
                with psycopg.connect(self.url) as connection:
                    connection.execute("SELECT 1")
                return
            except psycopg.OperationalError:
                time.sleep(0.1)  # Readiness polling, never a fault-injection trigger.
        raise TimeoutError("Isolated PostgreSQL did not become ready")

    def _owned(self, kind: str, identifier: str):
        details = json.loads(docker(*( ["volume", "inspect", identifier] if kind == "volume" else ["inspect", identifier])))[0]
        labels = details.get("Labels") if kind == "volume" else details["Config"].get("Labels")
        if not labels or labels.get("tdtech.recovery.owner") != self.owner:
            raise RuntimeError("Refusing to mutate a resource not owned by this test session")

    def crash_restart(self):
        assert self.container_id
        self._owned("container", self.container_id)
        docker("kill", "--signal", "KILL", self.container_id)
        docker("start", self.container_id)
        self.wait_ready()

    def settings(self):
        with psycopg.connect(self.url) as connection:
            settings = {name: connection.execute("SHOW " + name).fetchone()[0]
                        for name in ("server_version", "fsync", "synchronous_commit", "full_page_writes")}
        assert all(settings[name] == "on" for name in ("fsync", "synchronous_commit", "full_page_writes"))
        settings["image_id"] = docker("image", "inspect", self.image, "--format", "{{.Id}}")
        return settings

    def close(self):
        if self.container_id:
            self._owned("container", self.container_id)
            docker("rm", "--force", self.container_id)
            self.container_id = None
        if self.volume:
            self._owned("volume", self.volume)
            docker("volume", "rm", self.volume)
            self.volume = None

    def __exit__(self, *_):
        self.close()
