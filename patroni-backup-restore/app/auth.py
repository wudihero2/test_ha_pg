"""Accounts, stored in the console's SQLite database (table `account`).

  roles     viewer      read only (everybody can view every cluster)
            requester   ask for a restore (needs an approver)
            approver    approve / reject other people's requests, review emergency restores
            admin       audit log, old data directories, accounts, console database backup/restore
            breakglass  run an emergency restore without approval (reviewed afterwards)
  clusters  the clusters the roles apply to, or * for all. Viewing is never limited.
  status    pending (signed up, waiting for an admin) | active | disabled

How accounts come to exist:
  - self sign-up (/register, unless PITR_SELF_SIGNUP=0): status pending, no roles; an admin activates it
  - an admin creates one on the accounts page, with a one-time password the user must change
  - first start with an empty table: PITR_BOOTSTRAP_ADMIN / PITR_BOOTSTRAP_PASSWORD (default admin/admin;
    empty password generates one printed to the log), changed at first sign-in;
    a 1.1-style users.txt (PITR_USERS_FILE) is imported once, if present
  - lost every admin: `python -m app reset-password <user> --admin` inside the container

Every request reloads the signed-in account from SQLite, so disabling an account or changing roles
takes effect on the next click; a password reset also ends the user's other sessions (session_ver).
"""
import hmac
import re
import secrets
import time

from werkzeug.security import check_password_hash, generate_password_hash

from . import store

ROLES = ("viewer", "requester", "approver", "admin", "breakglass")
HASH_PREFIXES = ("scrypt", "pbkdf2")
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{1,31}$")
MIN_PASSWORD = 10
LOCK_AFTER, LOCK_SECONDS = 5, 300
_DUMMY = generate_password_hash("not-a-real-password", method="scrypt")

SCHEMA = """
CREATE TABLE IF NOT EXISTS account (
  name TEXT PRIMARY KEY,
  display TEXT NOT NULL DEFAULT '',
  pw_hash TEXT NOT NULL,
  roles TEXT NOT NULL DEFAULT '',          -- comma list
  clusters TEXT NOT NULL DEFAULT '*',      -- comma list or *
  status TEXT NOT NULL DEFAULT 'pending',  -- pending | active | disabled
  must_change INTEGER NOT NULL DEFAULT 0,  -- force a new password at next sign-in
  session_ver INTEGER NOT NULL DEFAULT 1,  -- bumped to end existing sessions
  failed INTEGER NOT NULL DEFAULT 0,
  locked_until REAL NOT NULL DEFAULT 0,
  note TEXT NOT NULL DEFAULT '',           -- sign-up note (who / which team)
  created_at TEXT NOT NULL,
  created_by TEXT NOT NULL DEFAULT '',
  updated_at TEXT,
  last_login TEXT
);
"""


class Account:
    def __init__(self, row):
        self.name = row["name"]
        self.display = row["display"]
        self.roles = frozenset(r for r in row["roles"].split(",") if r)
        self.clusters = frozenset(c for c in row["clusters"].split(",") if c) or frozenset(["*"])
        self.status = row["status"]
        self.must_change = bool(row["must_change"])
        self.session_ver = row["session_ver"]
        self.row = dict(row)

    def has(self, role, cluster=None):
        """`role` on `cluster` (cluster None: on any cluster)."""
        if self.status != "active" or role not in self.roles:
            return False
        return cluster is None or "*" in self.clusters or cluster in self.clusters

    def __repr__(self):
        return f"Account({self.name}, {self.status}, {sorted(self.roles)}, {sorted(self.clusters)})"


# ── validation helpers ─────────────────────────────────────────────────

def clean_roles(roles):
    return sorted({r for r in roles if r in ROLES})


def clean_clusters(clusters):
    cs = sorted({c.strip() for c in clusters if c and c.strip()})
    return ["*"] if not cs or "*" in cs else cs


def password_problem(pw, name=""):
    """None if acceptable, else an i18n key."""
    if len(pw or "") < MIN_PASSWORD:
        return "pw_too_short"
    if name and name.lower() in pw.lower():
        return "pw_has_name"
    if len(set(pw)) < 4:
        return "pw_too_simple"
    return None


def new_temp_password():
    return secrets.token_urlsafe(9)   # 12 characters


def _hash(pw):
    return generate_password_hash(pw, method="scrypt")


# ── storage ────────────────────────────────────────────────────────────

def init(cfg, log=print):
    """Create the table; on an empty table import users.txt (1.1) and/or create the bootstrap admin."""
    with store.lock(), store.conn() as c:
        c.executescript(SCHEMA)
        empty = c.execute("SELECT count(*) FROM account").fetchone()[0] == 0
    if not empty:
        return
    n = import_users_file(cfg.users_file) if cfg.users_file else 0
    if n:
        log(f"imported {n} account(s) from {cfg.users_file}; it is not read any more, manage accounts in the console")
    if not n and cfg.bootstrap_admin:
        pw = cfg.bootstrap_password or new_temp_password()
        create(cfg.bootstrap_admin, pw, ["admin"], ["*"], status="active", must_change=True, by="bootstrap")
        store.audit("system", "", "account_bootstrap", cfg.bootstrap_admin, {"roles": ["admin"]})
        shown = pw if not cfg.bootstrap_password else "(from PITR_BOOTSTRAP_PASSWORD)"
        log(f"created the first admin account {cfg.bootstrap_admin!r}, password {shown}; "
            f"it must be changed at the first sign-in")


def import_users_file(path):
    """1.1 users.txt: user:roles[:clusters]:hash -> active accounts (hashes kept as they are)."""
    try:
        lines = open(path, encoding="utf-8").read().splitlines()
    except OSError:
        return 0
    n = 0
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split(":")
        at = next((i for i in range(2, len(parts)) if parts[i] in HASH_PREFIXES), None)
        if at is None or at > 3:
            continue
        name, roles = parts[0].strip(), parts[1].split(",")
        clusters = parts[2].split(",") if at == 3 else ["*"]
        if not NAME_RE.match(name) or get(name):
            continue
        with store.lock(), store.conn() as c:
            c.execute("INSERT INTO account(name, pw_hash, roles, clusters, status, created_at, created_by) "
                      "VALUES (?,?,?,?, 'active', ?, 'users.txt')",
                      (name, ":".join(parts[at:]), ",".join(clean_roles(roles)),
                       ",".join(clean_clusters(clusters)), store.now()))
        store.audit("system", "", "account_import", name, {"roles": clean_roles(roles)})
        n += 1
    return n


def get(name):
    if not name:
        return None
    with store.conn() as c:
        r = c.execute("SELECT * FROM account WHERE name=?", (name,)).fetchone()
    return Account(r) if r else None


def list_all():
    with store.conn() as c:
        rows = c.execute("SELECT * FROM account ORDER BY CASE status WHEN 'pending' THEN 0 WHEN 'active' THEN 1 "
                         "ELSE 2 END, name").fetchall()
    return [Account(r) for r in rows]


def count_pending():
    with store.conn() as c:
        return c.execute("SELECT count(*) FROM account WHERE status='pending'").fetchone()[0]


def active_admins(exclude=None):
    return [a for a in list_all() if a.status == "active" and "admin" in a.roles and a.name != exclude]


def create(name, password, roles, clusters, status="active", must_change=True, by="", display="", note=""):
    with store.lock(), store.conn() as c:
        c.execute("INSERT INTO account(name, display, pw_hash, roles, clusters, status, must_change, note, "
                  "created_at, created_by) VALUES (?,?,?,?,?,?,?,?,?,?)",
                  (name, display, _hash(password), ",".join(clean_roles(roles)), ",".join(clean_clusters(clusters)),
                   status, int(must_change), note, store.now(), by))


def update(name, **cols):
    allowed = {"display", "roles", "clusters", "status", "must_change", "note"}
    sets, args = [], []
    for k, v in cols.items():
        assert k in allowed, k
        if k == "roles":
            v = ",".join(clean_roles(v))
        elif k == "clusters":
            v = ",".join(clean_clusters(v))
        sets.append(f"{k}=?"); args.append(v)
    if cols.get("status") == "disabled":
        sets.append("session_ver=session_ver+1")   # sign them out everywhere
    sets.append("updated_at=?"); args.append(store.now())
    with store.lock(), store.conn() as c:
        c.execute(f"UPDATE account SET {', '.join(sets)} WHERE name=?", args + [name])


def set_password(name, password, must_change=False):
    """New password; ends the user's other sessions (the caller re-stamps its own session)."""
    with store.lock(), store.conn() as c:
        c.execute("UPDATE account SET pw_hash=?, must_change=?, session_ver=session_ver+1, failed=0, locked_until=0, "
                  "updated_at=? WHERE name=?", (_hash(password), int(must_change), store.now(), name))


def unlock(name):
    with store.lock(), store.conn() as c:
        c.execute("UPDATE account SET failed=0, locked_until=0 WHERE name=?", (name,))


def check_login(name, password):
    """(Account, None) or (None, 'locked' | 'bad' | 'pending' | 'disabled')."""
    a = get(name)
    if a and a.row["locked_until"] > time.time():
        return None, "locked"
    ok = check_password_hash(a.row["pw_hash"] if a else _DUMMY, password or "")
    if not a:
        return None, "bad"
    if not ok:
        with store.lock(), store.conn() as c:
            failed = a.row["failed"] + 1
            c.execute("UPDATE account SET failed=?, locked_until=? WHERE name=?",
                      (0 if failed >= LOCK_AFTER else failed,
                       time.time() + LOCK_SECONDS if failed >= LOCK_AFTER else 0, name))
        return None, "locked" if failed >= LOCK_AFTER else "bad"
    if a.status != "active":
        return None, a.status          # right password, but not usable (yet)
    with store.lock(), store.conn() as c:
        c.execute("UPDATE account SET failed=0, locked_until=0, last_login=? WHERE name=?", (store.now(), name))
    return a, None


def verify_password(a, password):
    return check_password_hash(a.row["pw_hash"], password or "")


# ── CSRF ───────────────────────────────────────────────────────────────

def csrf_token(session):
    tok = session.get("csrf")
    if not tok:
        tok = session["csrf"] = secrets.token_urlsafe(24)
    return tok


def csrf_ok(session, form_value):
    tok = session.get("csrf")
    return bool(tok and form_value and hmac.compare_digest(tok, form_value))
