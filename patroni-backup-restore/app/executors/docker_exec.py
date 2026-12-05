"""docker compose / plain Docker: nodes are containers carrying a label; its value is the cluster name."""
import time

import docker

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

    def logs(self, node, since_seconds, tail=2000):
        try:
            c = self.client.containers.get(node)
            since = int(time.time() - since_seconds)
            return c.logs(since=since, tail=tail).decode("utf-8", "replace")
        except docker.errors.DockerException as e:
            return f"docker: {e}"
