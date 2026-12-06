"""Reading cluster / backup state and the node-level operations the restore job is built from."""
import json
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

from .executors import q


class Cluster:
    """One Patroni cluster: `name` is its label value; scope and stanza come from the nodes' env."""

    def __init__(self, cfg, ex, name):
        self.cfg = cfg
        self.ex = ex
        self.name = name
        self.scope = name             # PATRONI_SCOPE of the nodes, read by nodes_state()
        self.stanza = cfg.stanza      # PGBACKREST_STANZA of the nodes, read by nodes_state()
        v = cfg.node_volume
        self.hold = f"{v}/pitr.hold"
        self.request = f"{v}/pitr.request"
        self.attempts = f"{v}/pitr.attempts"
        self.data = cfg.node_data_dir

    # ── status ─────────────────────────────────────────────────────────

    def node_state(self, node):
        """{'name', 'reachable', 'hold', 'request', 'patroni': /patroni JSON or None}"""
        script = f"""
h=false; [ -e {q(self.hold)} ] && h=true
r=false; [ -e {q(self.request)} ] && r=true
p=$(curl -s -m 3 localhost:8008/patroni); [ -z "$p" ] && p=null
printf '{{"hold":%s,"request":%s,"patroni":%s,"scope":"%s","stanza":"%s"}}' "$h" "$r" "$p" "${{PATRONI_SCOPE:-}}" "${{PGBACKREST_STANZA:-}}"
"""
        res = self.ex.run(node, script, timeout=15)
        st = {"name": node, "reachable": False, "hold": False, "request": False, "patroni": None, "error": ""}
        if res.ok:
            try:
                d = json.loads(res.out.strip().splitlines()[-1])
                st.update(reachable=True, hold=d["hold"], request=d["request"], patroni=d["patroni"],
                          scope=d.get("scope") or "", stanza=d.get("stanza") or "")
            except (ValueError, IndexError, KeyError):
                st["error"] = res.out[-300:]
        else:
            st["error"] = res.out[-300:]
        return st

    def nodes_state(self):
        nodes = self.ex.nodes(self.name)
        if not nodes:
            return []
        with ThreadPoolExecutor(max_workers=min(8, len(nodes))) as pool:
            states = list(pool.map(self.node_state, nodes))
        for st in states:
            if st.get("scope"):
                self.scope = st["scope"]
            if st.get("stanza"):
                self.stanza = st["stanza"]
        return states

    def cluster_view(self, states=None):
        """Patroni /cluster from the first node that answers, merged with node states."""
        states = states if states is not None else self.nodes_state()
        members = {}
        for st in states:
            if not (st["reachable"] and st["patroni"]):
                continue
            res = self.ex.run(st["name"], "curl -s -m 3 localhost:8008/cluster", timeout=10)
            try:
                for m in json.loads(res.out).get("members", []):
                    members[m["name"]] = m
                break
            except ValueError:
                continue
        rows = []
        for st in states:
            p = st["patroni"] or {}
            m = members.get(st["name"], {})
            role = m.get("role") or p.get("role") or ""
            rows.append({
                "name": st["name"],
                "reachable": st["reachable"],
                "hold": st["hold"],
                "request": st["request"],
                "role": "leader" if role in ("leader", "primary", "master", "standby_leader") else (role or ""),
                "state": m.get("state") or p.get("state") or ("stopped" if st["reachable"] else "unreachable"),
                "timeline": m.get("timeline") or p.get("timeline"),
                "lag": m.get("lag"),
                "host": m.get("host", ""),
                "error": st["error"],
            })
        leader = next((r["name"] for r in rows if r["role"] == "leader" and r["state"] == "running"), None)
        running = sum(1 for r in rows if r["state"] in ("running", "streaming"))
        if not rows:
            health = "unknown"
        elif leader and running == len(rows):
            health = "healthy"
        elif leader:
            health = "degraded"
        else:
            health = "down"
        tl = next((r["timeline"] for r in rows if r["name"] == leader), None)
        return {"nodes": rows, "leader": leader, "health": health, "timeline": tl}

    def pick_node(self, states=None):
        """Any reachable node (pgBackRest only needs the repo, not a running PostgreSQL)."""
        for st in states or self.nodes_state():
            if st["reachable"]:
                return st["name"]
        return None

    def backup_info(self, node=None):
        node = node or self.pick_node()
        if not node:
            return None, "no reachable node"
        res = self.ex.run(node, f"pgbackrest --stanza={q(self.stanza)} --output=json info", timeout=60)
        if not res.ok:
            return None, res.out.strip()[-500:]
        try:
            data = json.loads(res.out)
        except ValueError:
            return None, res.out.strip()[-500:]
        st = next((s for s in data if s.get("name") == self.stanza), data[0] if data else None)
        return st, ""

    def archiver(self, leader):
        """pg_stat_archiver on the leader: when WAL was last archived (the latest reachable time)."""
        if not leader:
            return None
        sql = ("select json_build_object('last_wal', last_archived_wal, 'last_time', last_archived_time, "
               "'failed_wal', last_failed_wal, 'failed_time', last_failed_time, 'now', now())::text "
               "from pg_stat_archiver")
        res = self.ex.run(leader, f"psql -h {q(self.cfg.node_pg_socket)} -U postgres -XtAc {q(sql)}", timeout=15)
        if not res.ok:
            return None
        try:
            return json.loads(res.out.strip().splitlines()[-1])
        except (ValueError, IndexError):
            return None

    # ── node operations used by the restore job ───────────────────────

    def stop(self, node, wait=120):
        """Hold Patroni stopped on `node` and wait until Patroni and PostgreSQL are down."""
        script = f"""
touch {q(self.hold)} || exit 3
[ -f /tmp/patroni.pid ] && kill -TERM "$(cat /tmp/patroni.pid)" 2>/dev/null
for i in $(seq 1 {int(wait)}); do
  if [ ! -f /tmp/patroni.pid ]; then
    if [ -f {q(self.data)}/postmaster.pid ] && pg_ctl status -D {q(self.data)} >/dev/null 2>&1; then
      pg_ctl stop -D {q(self.data)} -m fast -w -t 60 || exit 2
    fi
    echo stopped; exit 0
  fi
  sleep 1
done
echo "timeout waiting for Patroni to stop"; exit 1
"""
        return self.ex.run(node, script, timeout=wait + 90)

    def release(self, node):
        return self.ex.run(node, f"rm -f {q(self.hold)} && echo released", timeout=15)

    def remove_dcs(self, node):
        """patronictl remove: drops the cluster's keys in the DCS so the next start bootstraps."""
        scope = self.scope
        script = (f"printf '%s\\nYes I am aware\\n' {q(scope)} | "
                  f"patronictl -c {q(self.cfg.node_patroni_config)} remove {q(scope)} 2>&1")
        return self.ex.run(node, script, timeout=60)

    def prepare_restore(self, node, job_id, ttype, target, backup_set):
        """Move the data directory aside (rollback copy) and write the restore request."""
        old = f"{self.data}.before-pitr-{job_id}"
        req = "".join(f"{k}={q(str(v))}\n" for k, v in (
            ("PITR_JOB", job_id), ("PITR_TYPE", ttype), ("PITR_TARGET", target), ("PITR_SET", backup_set)))
        script = f"""
set -e
if [ -d {q(self.data)} ]; then mv {q(self.data)} {q(old)}; echo "data directory kept as {old}"; fi
rm -f {q(self.attempts)}
printf %s {q(req)} > {q(self.request)}
echo "restore request written:"; cat {q(self.request)}
"""
        return self.ex.run(node, script, timeout=120)

    def restore_progress(self, node, job_id, log_offset):
        """Patroni state + new lines of the bootstrap log since `log_offset` (line count)."""
        log = f"{self.cfg.node_volume}/pitr-{job_id}.log"
        script = f"""
a=$(cat {q(self.attempts)} 2>/dev/null || echo 0)
p=$(curl -s -m 3 localhost:8008/patroni); [ -z "$p" ] && p=null
printf '{{"attempts":%s,"patroni":%s}}\\n' "$a" "$p"
[ -f {q(log)} ] && tail -n +{int(log_offset) + 1} {q(log)}
true
"""
        res = self.ex.run(node, script, timeout=20)
        if not res.ok:
            return None, []
        lines = res.out.splitlines()
        try:
            head = json.loads(lines[0])
        except (ValueError, IndexError):
            return None, []
        return head, lines[1:]

    def in_recovery(self, node):
        res = self.ex.run(node, f"psql -h {q(self.cfg.node_pg_socket)} -U postgres -XtAc 'select pg_is_in_recovery()'",
                          timeout=15)
        return res.out.strip() if res.ok else None

    def full_backup(self, node, timeout):
        return self.ex.run(node, f"pgbackrest --stanza={q(self.stanza)} --type=full "
                                 f"--log-level-console=info backup 2>&1", timeout=timeout)

    def finish_request(self, node, job_id, keep_old):
        old = f"{self.data}.before-pitr-{job_id}"
        script = f"""
rm -f {q(self.request)} {q(self.attempts)}
{'' if keep_old else f'rm -rf {q(old)} && echo "removed {old}"'}
true
"""
        return self.ex.run(node, script, timeout=600)

    def rollback_data(self, node, job_id):
        """Put the pre-restore data directory back (after a failed restore)."""
        old = f"{self.data}.before-pitr-{job_id}"
        parent = self.data.rsplit("/", 1)[0]
        base = self.data.rsplit("/", 1)[1]
        script = f"""
set -e
rm -f {q(self.request)} {q(self.attempts)}
if [ -d {q(old)} ]; then
  rm -rf {q(self.data)}
  # Patroni renames the data directory of a failed bootstrap (data.failed, or data_<timestamp> in old versions)
  find {q(parent)} -maxdepth 1 \\( -name {q(base + '.failed*')} -o -name {q(base + '_[0-9]*')} \\) -exec rm -rf {{}} +
  mv {q(old)} {q(self.data)}
  echo "restored previous data directory"
else
  echo "no previous data directory to put back"
fi
"""
        return self.ex.run(node, script, timeout=600)

    NOISE = ("the database system is starting up", "read-only transaction", "terminating connection due to administrator")

    def failure_lines(self, node, since_seconds, limit=25):
        """FATAL / PANIC / ERROR lines from the node's output: why a restore failed."""
        out = self.ex.logs(node, since_seconds)
        keep = [ln for ln in out.splitlines()
                if any(k in ln for k in ("FATAL", "PANIC", "ERROR", "renaming data directory", "failed attempt"))
                and not any(n in ln for n in self.NOISE)]
        return keep[-limit:]

    # ── old data directories (kept by restores, or left by failed bootstraps) ──

    def _old_dir_re(self):
        base = re.escape(self.data.rsplit("/", 1)[1])
        return re.compile(rf"^{base}(\.before-pitr-(\d+)|\.failed[\w.-]*|_\d[\w.-]*)$")

    def old_dirs(self, node):
        """[{node, name, kb, mtime, job}] next to the data directory on `node`."""
        parent, base = self.data.rsplit("/", 1)
        script = f"""
cd {q(parent)} 2>/dev/null || exit 0
for d in {q(base)}.before-pitr-* {q(base)}.failed* {q(base)}_[0-9]*; do
  [ -d "$d" ] || continue
  printf '%s\t%s\t%s\n' "$d" "$(du -sk "$d" 2>/dev/null | cut -f1)" "$(stat -c %Y "$d")"
done
"""
        res = self.ex.run(node, script, timeout=600)
        out, rx = [], self._old_dir_re()
        for ln in (res.out or "").splitlines() if res.ok else []:
            parts = ln.split("\t")
            if len(parts) != 3 or not rx.match(parts[0]):
                continue
            m = rx.match(parts[0])
            out.append({"node": node, "name": parts[0],
                        "kb": int(parts[1]) if parts[1].isdigit() else None,
                        "mtime": int(parts[2]) if parts[2].isdigit() else None,
                        "job": int(m.group(2)) if m.group(2) else None})
        return out, ("" if res.ok else res.out.strip()[-300:])

    def all_old_dirs(self):
        nodes = self.ex.nodes(self.name)
        if not nodes:
            return [], []
        with ThreadPoolExecutor(max_workers=min(8, len(nodes))) as pool:
            results = list(pool.map(self.old_dirs, nodes))
        dirs = [d for r, _ in results for d in r]
        errors = [f"{n}: {e}" for n, (_, e) in zip(nodes, results) if e]
        return sorted(dirs, key=lambda d: (d["node"], d["name"])), errors

    def delete_old_dir(self, node, name):
        if not self._old_dir_re().match(name or ""):
            raise ValueError(f"not an old data directory: {name!r}")
        parent = self.data.rsplit("/", 1)[0]
        return self.ex.run(node, f"cd {q(parent)} && rm -rf -- {q(name)} && echo removed {q(name)}", timeout=900)

    def wipe_data(self, node):
        return self.ex.run(node, f"rm -rf {q(self.data)} && echo wiped", timeout=600)


def parse_ts(s):
    """Postgres / ISO timestamps → aware datetime."""
    if not s:
        return None
    if isinstance(s, (int, float)):
        return datetime.fromtimestamp(s, timezone.utc)
    s = s.strip().replace("T", " ")
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    # "+08" → "+08:00"
    if len(s) >= 3 and s[-3] in "+-" and s[-2:].isdigit():
        s += ":00"
    try:
        return datetime.fromisoformat(s)
    except ValueError:
        return None
