"""Kubernetes: nodes are the Patroni StatefulSet pods; commands go through pods/exec.

Pods are grouped into clusters by the cluster-name label (Patroni's usual K8s labels).
RBAC needed by the console's ServiceAccount (deploy/k8s/console.yaml): pods get/list, pods/exec create, pods/log get.
"""
from kubernetes import client, config
from kubernetes.stream import stream
import time

from . import Executor, ExecResult


class K8sExecutor(Executor):
    kind = "k8s"

    def __init__(self, namespace, selector, cluster_label="cluster-name", container=""):
        try:
            config.load_incluster_config()
        except config.ConfigException:
            config.load_kube_config()
        self.api = client.CoreV1Api()
        self.ns = namespace
        self.selector = selector
        self.cluster_label = cluster_label
        self.container = container or None
        self._containers = {}       # pod -> container to exec in

    def clusters(self):
        sel = ",".join(x for x in (self.selector, self.cluster_label) if x)
        out = {}
        for p in self.api.list_namespaced_pod(self.ns, label_selector=sel).items:
            name = (p.metadata.labels or {}).get(self.cluster_label) or "-"
            names = [c.name for c in p.spec.containers]
            pick = self.container if self.container in names else (name if name in names else names[0])
            self._containers[p.metadata.name] = pick
            out.setdefault(name, []).append(p.metadata.name)
        return {k: sorted(v) for k, v in sorted(out.items())}

    def _kw(self, node):
        c = self._containers.get(node) or self.container
        return {"container": c} if c else {}

    def run(self, node, script, timeout=60):
        try:
            kw = self._kw(node)
            # stream() swaps the ApiClient's request method while it runs, so a shared client breaks
            # concurrent calls (page loads exec on all pods in parallel): one ApiClient per exec.
            api = client.CoreV1Api(api_client=client.ApiClient())
            resp = stream(api.connect_get_namespaced_pod_exec, node, self.ns,
                          command=self.wrap(script, timeout), stderr=True, stdin=False,
                          stdout=True, tty=False, _preload_content=False, **kw)
            out = []
            while resp.is_open():
                resp.update(timeout=1)
                if resp.peek_stdout():
                    out.append(resp.read_stdout())
                if resp.peek_stderr():
                    out.append(resp.read_stderr())
            resp.close()
            rc = resp.returncode
            return ExecResult(rc if rc is not None else 1, "".join(out))
        except client.exceptions.ApiException as e:
            return ExecResult(125, f"k8s: {e.status} {e.reason}")
        except Exception as e:  # websocket errors etc.
            return ExecResult(125, f"k8s: {e}")

    def run_input(self, node, script, payload, timeout=60):
        resp = None
        try:
            with client.ApiClient() as api_client:
                api = client.CoreV1Api(api_client=api_client)
                resp = stream(api.connect_get_namespaced_pod_exec, node, self.ns,
                              command=self.wrap(script, timeout), stderr=True, stdin=True,
                              stdout=True, tty=False, _preload_content=False, **self._kw(node))
                resp.write_stdin(payload)
                out, deadline = [], time.monotonic() + timeout + 15
                while resp.is_open() and time.monotonic() < deadline:
                    resp.update(timeout=1)
                    if resp.peek_stdout():
                        out.append(resp.read_stdout())
                    if resp.peek_stderr():
                        out.append(resp.read_stderr())
                if resp.is_open():
                    return ExecResult(124, "k8s input command timed out")
                rc = resp.returncode
                return ExecResult(rc if rc is not None else 1, "".join(out))
        except Exception:
            return ExecResult(125, "k8s input command failed")
        finally:
            if resp is not None:
                resp.close()

    def logs(self, node, since_seconds, tail=2000):
        try:
            kw = self._kw(node)
            return self.api.read_namespaced_pod_log(node, self.ns, since_seconds=max(1, int(since_seconds)),
                                                    tail_lines=tail, **kw)
        except client.exceptions.ApiException as e:
            return f"k8s: {e.status} {e.reason}"
