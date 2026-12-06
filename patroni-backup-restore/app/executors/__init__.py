"""How the console reaches the database nodes.

Everything the console does on a node is a bash script run as the postgres user inside the
node's container (docker exec / kubectl exec). The node keeps running while Patroni is held
stopped (see patroni-image/entrypoint.sh), so the same calls work for status, stop, restore and start.

Clusters are discovered from a label on the nodes (docker: pitr.cluster=<name>,
k8s: cluster-name=<name>), so one console serves every Patroni cluster it can see.
"""
import shlex


class ExecResult:
    def __init__(self, rc, out):
        self.rc = rc
        self.out = out

    @property
    def ok(self):
        return self.rc == 0

    def __repr__(self):
        return f"ExecResult(rc={self.rc}, out={self.out[-200:]!r})"


class Executor:
    kind = "base"

    def clusters(self):
        """{cluster name: [node names, sorted]}"""
        raise NotImplementedError

    def nodes(self, cluster):
        return self.clusters().get(cluster, [])

    def run(self, node, script, timeout=60):
        """Run `script` with bash as postgres on `node`; returns ExecResult (stdout+stderr)."""
        raise NotImplementedError

    def logs(self, node, since_seconds, tail=2000):
        """The node's container output (Patroni + PostgreSQL) of the last `since_seconds`."""
        raise NotImplementedError

    def run_input(self, node, script, payload, timeout=60):
        """Run a command with sensitive input over stdin, never in command arguments."""
        raise NotImplementedError

    @staticmethod
    def wrap(script, timeout):
        return ["timeout", "--kill-after=10", str(int(timeout)), "bash", "-c", script]


def make_executor(cfg):
    if cfg.executor == "docker":
        from .docker_exec import DockerExecutor
        return DockerExecutor(cfg.docker_label)
    if cfg.executor == "k8s":
        from .k8s_exec import K8sExecutor
        return K8sExecutor(cfg.k8s_namespace, cfg.k8s_selector, cfg.k8s_cluster_label, cfg.k8s_container)
    raise ValueError(f"unknown PITR_EXECUTOR={cfg.executor!r} (docker | k8s)")


q = shlex.quote
