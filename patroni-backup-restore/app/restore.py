"""The in-place PITR job: runs in a background thread, records every step and log line.

  precheck → stop replicas → stop leader → clear DCS → prepare (keep old data dir + request)
  → restore (Patroni bootstrap "pitr" = pgBackRest restore + WAL replay + promote)
  → verify → post-restore full backup → rebuild replicas → cleanup

A failure before the new leader is up rolls back: the old data directory goes back and the
cluster restarts as it was. Failures after that (backup, replicas) only warn: the restored
leader is already serving.
"""
import threading
import time

from . import store

STEPS = ["precheck", "stop_replicas", "stop_leader", "clear_dcs", "prepare",
         "restore", "verify", "backup", "replicas", "cleanup"]


class StepFailed(Exception):
    pass


class RestoreJob:
    def __init__(self, cluster, cfg, job_id, ttype, target, backup_set, node, keep_old, user):
        self.c = cluster
        self.cfg = cfg
        self.id = job_id
        self.ttype = ttype
        self.target = target
        self.backup_set = backup_set
        self.node = node
        self.keep_old = keep_old
        self.user = user
        self.replicas = []
        self.touched = False      # anything changed on the nodes yet?
        self.dcs_cleared = False
        self.prepared = False
        self.restore_started = time.time()
        self.warned = {}          # step key -> warning message

    # ── helpers ────────────────────────────────────────────────────────

    def log(self, line):
        store.log(self.id, line)

    def out(self, res, prefix="  "):
        for ln in (res.out or "").rstrip().splitlines()[-40:]:
            self.log(prefix + ln)

    def step(self, key):
        store.set_step(self.id, key, "running")
        self.log(f"── {key} ──")

    def done(self, key, note="", status="done"):
        store.set_step(self.id, key, status, note)

    def must(self, res, what):
        self.out(res)
        if not res.ok:
            raise StepFailed(f"{what} (rc={res.rc})")
        return res

    # ── run ────────────────────────────────────────────────────────────

    def start(self):
        from .database import gate

        # Count the entire worker lifetime, including its final audit/log writes.
        if not gate.enter():
            raise RuntimeError("console database maintenance is in progress")

        def run():
            try:
                self.run()
            finally:
                gate.leave()

        t = threading.Thread(target=run, name=f"restore-{self.id}", daemon=True)
        try:
            t.start()
        except Exception:
            gate.leave()
            raise
        return t

    def run(self):
        current = None
        try:
            for key in STEPS:
                current = key
                self.step(key)
                note = getattr(self, "do_" + key)() or ""
                if key not in self.warned:
                    self.done(key, note)
            status = "warning" if self.warned else "succeeded"
            msg = "; ".join(self.warned.values())
            store.finish_job(self.id, status, msg)
            store.audit(self.user, "", "restore_done" if status == "succeeded" else "restore_warning",
                        self.c.name, {"job": self.id, "message": msg})
            self.log(f"job finished: {status}")
        except Exception as e:  # StepFailed or anything unexpected
            self.log(f"ERROR: {e}")
            if current:
                self.done(current, str(e), "failed")
            store.skip_pending(self.id)
            if self.touched:
                ok = self.rollback()
                status, msg = ("rolled_back", f"[{current}] {e}") if ok else ("failed", f"[{current}] {e}; rollback failed")
            else:
                status, msg = "failed", f"[{current}] {e}"
            store.finish_job(self.id, status, msg)
            store.audit(self.user, "", "restore_failed", self.c.name, {"job": self.id, "message": msg})
            self.log(f"job finished: {status}")

    def warn(self, key, msg):
        self.warned[key] = msg
        self.log(f"WARNING: {msg}")
        self.done(key, msg, "warning")

    # ── steps ──────────────────────────────────────────────────────────

    def do_precheck(self):
        states = self.c.nodes_state()
        view = self.c.cluster_view(states)
        names = [s["name"] for s in states]
        self.log(f"cluster {self.c.name} (scope {self.c.scope}, stanza {self.c.stanza})")
        self.log(f"nodes: {', '.join(names) or '(none)'}; leader: {view['leader'] or '(none)'}")
        if self.node not in names:
            raise StepFailed(f"target node {self.node} not found")
        bad = [s["name"] for s in states if not s["reachable"]]
        if bad:
            raise StepFailed(f"nodes not reachable: {', '.join(bad)}")
        if any(s["request"] for s in states):
            raise StepFailed("a node still has a restore request from an earlier job")
        info, err = self.c.backup_info(self.node)
        if not info:
            raise StepFailed(f"pgbackrest info failed: {err}")
        if not info.get("backup"):
            raise StepFailed("the repository has no backups")
        self.replicas = [n for n in names if n != self.node]
        target = {"time": self.target, "immediate": f"backup {self.backup_set}", "latest": "latest"}[self.ttype]
        self.log(f"target: {target}; restore on {self.node}; replicas to rebuild: {', '.join(self.replicas) or '-'}")
        return f"{len(info['backup'])} backups, restore on {self.node}"

    def do_stop_replicas(self):
        # replicas first, so stopping the leader cannot trigger a failover
        self.touched = True
        for n in self.replicas:
            self.log(f"stopping {n}")
            self.must(self.c.stop(n), f"stop {n}")
        return ", ".join(self.replicas) or "-"

    def do_stop_leader(self):
        self.must(self.c.stop(self.node), f"stop {self.node}")
        return self.node

    def do_clear_dcs(self):
        res = self.c.remove_dcs(self.node)
        self.out(res)
        if not res.ok:
            raise StepFailed(f"patronictl remove failed (rc={res.rc})")
        self.dcs_cleared = True
        return self.c.scope

    def do_prepare(self):
        self.must(self.c.prepare_restore(self.node, self.id, self.ttype, self.target, self.backup_set),
                  "prepare restore")
        self.prepared = True
        return f"{self.c.data}.before-pitr-{self.id}"

    def do_restore(self):
        self.restore_started = time.time()
        self.must(self.c.release(self.node), f"start {self.node}")
        deadline = time.time() + self.cfg.restore_timeout
        offset, last_state = 0, None
        while time.time() < deadline:
            time.sleep(3)
            head, lines = self.c.restore_progress(self.node, self.id, offset)
            for ln in lines:
                self.log("  " + ln)
            offset += len(lines)
            if head is None:
                continue
            p = head.get("patroni") or {}
            state = f"{p.get('state', '-')} / {p.get('role', '-')}"
            if state != last_state:
                self.log(f"patroni: {state}")
                last_state = state
            if int(head.get("attempts") or 0) > 1:
                why = self.node_errors()
                raise StepFailed(why or "pgBackRest restore or WAL replay error, see the log")
            if p.get("role") in ("primary", "master") and p.get("state") == "running":
                return f"timeline {p.get('timeline')}"
        self.node_errors()
        raise StepFailed(f"no running leader after {self.cfg.restore_timeout}s")

    def node_errors(self):
        """Copy the node's FATAL/ERROR lines into the job log; return the most telling one."""
        lines = self.c.failure_lines(self.node, time.time() - self.restore_started + 5)
        if lines:
            self.log(f"{self.node} PostgreSQL / Patroni errors:")
            for ln in lines:
                self.log("  " + ln)
        fatal = [ln for ln in lines if "FATAL" in ln or "PANIC" in ln]
        best = (fatal or lines or [""])[-1]
        return best.split("FATAL:", 1)[-1].split("PANIC:", 1)[-1].strip()

    def do_verify(self):
        for _ in range(20):
            r = self.c.in_recovery(self.node)
            if r == "f":
                st = self.c.node_state(self.node)
                tl = (st.get("patroni") or {}).get("timeline")
                self.log(f"{self.node} accepts writes (pg_is_in_recovery = false), timeline {tl}")
                return f"timeline {tl}"
            time.sleep(3)
        raise StepFailed("the restored node is still in recovery")

    def do_backup(self):
        res = self.c.full_backup(self.node, self.cfg.backup_timeout)
        self.out(res)
        if not res.ok:
            self.warn("backup", f"post-restore full backup failed (rc={res.rc}); replicas will use pg_basebackup")
        return "full"

    def do_replicas(self):
        failed = []
        for n in self.replicas:
            self.log(f"rebuilding {n}")
            res = self.c.wipe_data(n)
            self.out(res)
            res2 = self.c.release(n)
            if not (res.ok and res2.ok):
                failed.append(n)
        deadline = time.time() + self.cfg.replica_timeout
        pending = [n for n in self.replicas if n not in failed]
        leader_tl = None
        while pending and time.time() < deadline:
            time.sleep(5)
            view = self.c.cluster_view()
            leader_tl = view["timeline"]
            for row in view["nodes"]:
                if row["name"] in pending and row["state"] in ("streaming", "running") \
                        and row["role"] != "leader" and row["timeline"] == leader_tl:
                    self.log(f"{row['name']}: {row['state']} on timeline {row['timeline']}")
                    pending.remove(row["name"])
        failed += pending
        if failed:
            self.warn("replicas", f"replicas not streaming yet: {', '.join(failed)}")
        return f"{len(self.replicas) - len(failed)}/{len(self.replicas)} streaming"

    def do_cleanup(self):
        res = self.c.finish_request(self.node, self.id, self.keep_old)
        self.out(res)
        return "old data directory kept" if self.keep_old else "old data directory removed"

    # ── rollback ───────────────────────────────────────────────────────

    def rollback(self):
        store.add_step(self.id, "rollback")
        store.set_step(self.id, "rollback", "running")
        self.log("── rollback ──")
        try:
            if self.prepared:
                self.log(f"stopping {self.node}")
                self.out(self.c.stop(self.node))
                self.out(self.c.remove_dcs(self.node))
                self.must(self.c.rollback_data(self.node, self.id), "put back previous data directory")
            # the old leader first, so it gets the leader lock with the newest data
            self.must(self.c.release(self.node), f"start {self.node}")
            if self.dcs_cleared or self.prepared:
                deadline = time.time() + 300
                while time.time() < deadline:
                    time.sleep(3)
                    p = self.c.node_state(self.node).get("patroni") or {}
                    if p.get("role") in ("primary", "master") and p.get("state") == "running":
                        self.log(f"{self.node} is leader again (timeline {p.get('timeline')})")
                        break
                else:
                    self.log(f"WARNING: {self.node} did not become leader within 300s")
            for n in self.replicas:
                self.out(self.c.release(n))
            pending, deadline = list(self.replicas), time.time() + 180
            while pending and time.time() < deadline:
                time.sleep(5)
                for row in self.c.cluster_view()["nodes"]:
                    if row["name"] in pending and row["state"] == "streaming":
                        self.log(f"{row['name']}: streaming on timeline {row['timeline']}")
                        pending.remove(row["name"])
            if pending:
                self.log(f"WARNING: not streaming yet: {', '.join(pending)} (check the cluster page)")
            store.set_step(self.id, "rollback", "done", "cluster restarted with its previous data")
            return True
        except Exception as e:
            self.log(f"ROLLBACK ERROR: {e}")
            store.set_step(self.id, "rollback", "failed", str(e))
            return False
