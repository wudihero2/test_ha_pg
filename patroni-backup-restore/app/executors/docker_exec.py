"""docker compose / plain Docker: nodes are containers carrying a label; its value is the cluster name."""
import time

import docker
from docker.utils.socket import frames_iter

from . import Executor, ExecResult


class DockerExecutor(Executor):
    kind = "docker"

    def __init__(self, label):
        self.label = label
        self.client = docker.from_env()

    def clusters(self):
        out = {}
        for c in self.client.containers.list(all=True, filters={"label": self.label}):
            out.setdefault(c.labels.get(self.label) or "-", []).append(c.name)
        return {k: sorted(v) for k, v in sorted(out.items())}

    def run(self, node, script, timeout=60):
        try:
            c = self.client.containers.get(node)
            if c.status != "running":
                return ExecResult(125, f"container {node} is {c.status}")
            rc, out = c.exec_run(self.wrap(script, timeout), user="postgres", demux=False)
            return ExecResult(rc, (out or b"").decode("utf-8", "replace"))
        except docker.errors.DockerException as e:
            return ExecResult(125, f"docker: {e}")

    def run_input(self, node, script, payload, timeout=60):
        sock = None
        try:
            api = self.client.api
            command = api.exec_create(node, self.wrap(script, timeout), user="postgres", stdin=True)
            sock = api.exec_start(command["Id"], socket=True)
            transport = getattr(sock, "_sock", sock)
            transport.settimeout(timeout + 15)
            transport.sendall(payload.encode("utf-8"))
            out = b"".join(data for _, data in frames_iter(sock, tty=False))
            return ExecResult(api.exec_inspect(command["Id"])["ExitCode"], out.decode("utf-8", "replace"))
        except Exception:
            return ExecResult(125, "docker input command failed")
        finally:
            if sock is not None:
                response = getattr(sock, "_response", None)
                if response is not None:
                    response.close()
                else:
                    sock.close()

    def logs(self, node, since_seconds, tail=2000):
        try:
            c = self.client.containers.get(node)
            since = int(time.time() - since_seconds)
            return c.logs(since=since, tail=tail).decode("utf-8", "replace")
        except docker.errors.DockerException as e:
            return f"docker: {e}"
