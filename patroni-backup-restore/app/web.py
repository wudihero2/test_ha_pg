"""Flask routes.

Permissions (see auth.py): everybody signed in can view every cluster. Per cluster:
  requester   files a restore request          approver    approves / rejects others' requests
  breakglass  runs an emergency restore        admin       deletes old data directories
and admin (any cluster) reads the audit log. A request never runs before someone else approves it;
an emergency restore runs at once and waits for an after-the-fact review instead.
"""
import json
import os
import sqlite3
import tempfile
import time
from datetime import datetime, timedelta, timezone
from functools import wraps
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, available_timezones

from flask import (Flask, abort, g, jsonify, redirect, render_template, request, send_file, session, url_for)
from werkzeug.datastructures import MultiDict
from werkzeug.middleware.proxy_fix import ProxyFix

from . import auth, database, pg_admin, pg_objects, sqlite_s3, store
from .cluster import Cluster, parse_ts
from .config import VERSION, Config
from .executors import make_executor
from .i18n import LANGS, ZONES, Tr
from .restore import STEPS, RestoreJob
from .tables import Column, Table


def create_app(cfg=Config):
    app = Flask(__name__)
    if cfg.proxy_hops > 0:
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=0, x_proto=cfg.proxy_hops, x_host=0, x_port=0)
    app.secret_key = cfg.secret_key or os.urandom(32)
    if not cfg.secret_key:
        app.logger.warning("PITR_SECRET_KEY is not set: sessions end when the console restarts")
    app.config.update(SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax",
                      MAX_CONTENT_LENGTH=database.MAX_UPLOAD + 1024 * 1024,
                      PERMANENT_SESSION_LIFETIME=timedelta(hours=cfg.session_hours))
    store.init(cfg.data_dir)
    auth.init(cfg, log=lambda m: print(f"pitr-console: {m}", flush=True))
    ex = make_executor(cfg)
    asset_ver = str(int(max(os.path.getmtime(os.path.join(app.static_folder, name))
                           for name in ("app.css", "app.js", "sqlite-s3.js", "tour.js", "account-editor.js", "pg-objects.js"))))

    # ── request helpers ────────────────────────────────────────────────

    def tz():
        z = session.get("tz") or cfg.default_tz
        try:
            return ZoneInfo(z)
        except Exception:
            return ZoneInfo("UTC")

    def fmt(v, seconds=True):
        d = parse_ts(v) if not isinstance(v, datetime) else v
        if not d:
            return ""
        if d.tzinfo is None:
            d = d.replace(tzinfo=timezone.utc)
        return d.astimezone(tz()).strftime("%Y-%m-%d %H:%M:%S" if seconds else "%Y-%m-%d %H:%M")

    def clusters():
        """Discovered clusters ({name: nodes}), limited to PITR_CLUSTERS when set; cached per request."""
        if "clusters" not in g:
            try:
                found = ex.clusters()
                g.discover_err = ""
            except Exception as e:  # docker / k8s API down: show it instead of a 500
                found, g.discover_err = {}, str(e)[:300]
            if cfg.clusters:
                found = {k: v for k, v in found.items() if k in cfg.clusters}
            g.clusters = found
        return g.clusters

    def current():
        """The cluster this user is looking at: ?cluster=, else the session's, else the first one."""
        if "cur" not in g:
            found = clusters()
            name = request.args.get("cluster") or session.get("cluster")
            if name not in found:
                name = next(iter(found), None)
            if name and session.get("cluster") != name:
                session["cluster"] = name
            g.cur = Cluster(cfg, ex, name) if name else None
        return g.cur

    def client_ip():
        return request.headers.get("X-Forwarded-For", request.remote_addr or "").split(",")[0].strip()

    def can(role, cluster=None):
        a = g.get("acct")
        return bool(a and a.has(role, cluster))

    def can_request(cluster):
        return can("requester", cluster) or can("breakglass", cluster)

    def expire_requests():
        for j in store.expire_stale():
            store.audit("system", "", "restore_expired", j["cluster"], {"job": j["id"], "requested_by": j["user"]})
        for r in store.expire_pg_requests():
            store.audit("system", "", "pg_request_expired", r["cluster"], {"request": r["id"], "requested_by": r["user"]})

    @app.before_request
    def load_user():
        g.t = Tr(session.get("lang", "zh-TW"))
        if request.endpoint in ("static", "healthz"):
            return
        if not database.gate.enter():
            return g.t.db_maintenance, 503, {"Retry-After": "3", "Cache-Control": "no-store"}
        g.database_activity = True
        if request.endpoint in ("database_minio", "pg_change", "pg_preview", "pg_decide"):
            request.max_content_length = 16 * 1024
        g.user = session.get("user")
        # the account is re-read on every request: disabled / reset accounts are out at once
        g.acct = auth.get(g.user)
        if g.user and (not g.acct or g.acct.status != "active" or session.get("ver") != g.acct.session_ver):
            session.pop("user", None)
            g.user, g.acct = None, None
        if request.method == "POST" and request.endpoint not in ("login", "register", "static"):
            if not auth.csrf_ok(session, request.form.get("csrf")):
                abort(400, "CSRF token missing or wrong; reload the page")
        if g.user and g.acct.must_change and request.endpoint not in (
                "account", "account_post", "logout", "static", "lang", "set_tz"):
            return redirect(url_for("account"))
        if g.user and request.endpoint not in ("static", "healthz"):
            expire_requests()

    @app.teardown_request
    def leave_database_activity(exc):
        if g.pop("database_activity", False):
            database.gate.leave()

    @app.after_request
    def headers(resp):
        resp.headers["Content-Security-Policy"] = (
            "default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'; "
            "frame-ancestors 'none'; form-action 'self'")
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["Referrer-Policy"] = "same-origin"
        if request.endpoint and (request.endpoint.startswith("database_") or request.endpoint.startswith("pg_")
                                 or request.endpoint.startswith("account")):
            resp.headers["Cache-Control"] = "no-store"
        return resp

    def login_required(fn):
        @wraps(fn)
        def wrapper(*a, **kw):
            if not g.user:
                return redirect(url_for("login", next=request.path))
            return fn(*a, **kw)
        return wrapper

    def admin_required(fn):
        @wraps(fn)
        @login_required
        def wrapper(*a, **kw):
            if not can("admin"):
                abort(403)
            return fn(*a, **kw)
        return wrapper

    @app.context_processor
    def ctx():
        t = g.get("t") or Tr("zh-TW")
        nav, extra = None, {}
        a = g.get("acct")
        if a:
            cur = current()
            cn = cur.name if cur else None
            roles = [r for r in auth.ROLES if r in a.roles and r != "viewer"] or ["viewer"]
            nav = {"user": a.name, "initial": a.name[:1].upper(), "tz": session.get("tz") or cfg.default_tz,
                   "role_label": "、".join(t.get("role_" + r) for r in roles) if t.lang == "zh-TW"
                   else ", ".join(t.get("role_" + r) for r in roles),
                   "scope": "*" if "*" in a.clusters else ", ".join(sorted(a.clusters)),
                   "is_admin": a.has("admin"), "can_request": bool(cn and can_request(cn)),
                   "pending_accounts": auth.count_pending() if a.has("admin") else 0,
                   "can_cleanup": bool(cn and a.has("admin", cn)),
                   "can_pg": bool(pg_mode(cn))}
            pend = [j for j in store.pending_jobs() if a.has("approver", j["cluster"]) and j["user"] != a.name]
            unrev = [j for j in store.unreviewed_jobs() if a.has("approver", j["cluster"]) and j["user"] != a.name]
            extra = {"clusters": list(clusters()), "cur": cn or "", "discover_err": g.get("discover_err", ""),
                     "running": store.running_jobs(), "to_approve": pend, "to_review": unrev,
                     "pg_to_approve": [r for r in store.pending_pg_requests()
                                       if a.has("approver", r["cluster"]) and r["user"] != a.name]}
        return {"t": t, "nav": nav, "cfg": cfg, "version": VERSION, "asset_ver": asset_ver,
                "csrf": auth.csrf_token(session), "fmt": fmt, "zones": ZONES,
                "env_label": cfg.env_label, "env_prod": cfg.env_label.upper() in ("PROD", "PRD", "PRODUCTION"),
                "clusters": [], "cur": "", "discover_err": "", "running": [], "to_approve": [], "to_review": [], "pg_to_approve": [],
                **extra}

    @app.errorhandler(403)
    @app.errorhandler(404)
    @app.errorhandler(400)
    @app.errorhandler(409)
    @app.errorhandler(413)
    @app.errorhandler(500)
    def err(e):
        # only our own messages (abort(403, "...")), not werkzeug's generic text
        msg = e.description if e.description != type(e).description else ""
        if e.code == 413:
            msg = g.t.form_too_large if request.endpoint in ("database_minio", "pg_change") else g.t.db_too_large
        return render_template("error.html", code=e.code, message=msg), e.code

    # ── login / prefs ──────────────────────────────────────────────────

    @app.route("/login", methods=["GET", "POST"])
    def login():
        error = None
        if request.method == "POST":
            if not auth.csrf_ok(session, request.form.get("csrf")):
                error = g.t.login_expired
            else:
                user = request.form.get("user", "").strip()
                acct, why = auth.check_login(user, request.form.get("password", ""))
                if acct:
                    lang, z, cl = session.get("lang"), session.get("tz"), session.get("cluster")
                    session.clear()
                    session.update(user=acct.name, ver=acct.session_ver, permanent=True)
                    for k, v in (("lang", lang), ("tz", z), ("cluster", cl)):
                        if v:
                            session[k] = v
                    store.audit(acct.name, client_ip(), "login",
                                detail={"roles": sorted(acct.roles), "clusters": sorted(acct.clusters)})
                    nxt = request.args.get("next", "/")
                    return redirect(nxt if nxt.startswith("/") and not nxt.startswith("//") else "/")
                store.audit(user or "-", client_ip(), "login_failed", detail={"reason": why})
                error = {"locked": g.t.login_locked, "pending": g.t.login_pending,
                         "disabled": g.t.login_disabled}.get(why, g.t.login_bad)
        return render_template("login.html", error=error, signed_up=request.args.get("signed_up"),
                               database_restored=session.pop("database_restored", False),
                               self_signup=cfg.self_signup)

    @app.route("/register", methods=["GET", "POST"])
    def register():
        if not cfg.self_signup:
            abort(404)
        t, f, errors = g.t, request.form, []
        if request.method == "POST":
            if not auth.csrf_ok(session, f.get("csrf")):
                errors.append(t.login_expired)
            name, pw = f.get("user", "").strip(), f.get("password", "")
            if not auth.NAME_RE.match(name):
                errors.append(t.err_username)
            elif auth.get(name):
                errors.append(t.err_username_taken)
            problem = auth.password_problem(pw, name)
            if problem:
                errors.append(t.get(problem).format(auth.MIN_PASSWORD))
            if pw != f.get("password2", ""):
                errors.append(t.pw_mismatch)
            if not errors:
                try:
                    auth.create(name, pw, [], ["*"], status="pending", must_change=False, by="signup",
                                display=f.get("display", "").strip()[:60], note=f.get("note", "").strip()[:300])
                except Exception:    # a race on the same name
                    errors.append(t.err_username_taken)
                else:
                    store.audit(name, client_ip(), "signup", name, {"note": f.get("note", "").strip()[:300]})
                    return redirect(url_for("login", signed_up=1))
        return render_template("register.html", errors=errors, form=f, min_pw=auth.MIN_PASSWORD), 400 if errors else 200

    # ── my account: change password ────────────────────────────────────

    @app.get("/account")
    @login_required
    def account(errors=None, done=False, status=200):
        return render_template("account.html", active="account", errors=errors or [], done=done,
                               min_pw=auth.MIN_PASSWORD), status

    @app.post("/account")
    @login_required
    def account_post():
        t, f, a = g.t, request.form, g.acct
        errors = []
        if not auth.verify_password(a, f.get("current", "")):
            errors.append(t.pw_wrong_current)
        new = f.get("password", "")
        problem = auth.password_problem(new, a.name)
        if problem:
            errors.append(t.get(problem).format(auth.MIN_PASSWORD))
        elif auth.verify_password(a, new):
            errors.append(t.pw_same)
        if new != f.get("password2", ""):
            errors.append(t.pw_mismatch)
        if errors:
            return account(errors, status=400)
        auth.set_password(a.name, new)
        session["ver"] = auth.get(a.name).session_ver      # keep this session, end the others
        store.audit(a.name, client_ip(), "password_change", a.name)
        g.acct = auth.get(a.name)
        return account(done=True)

    @app.post("/logout")
    def logout():
        if g.user:
            store.audit(g.user, client_ip(), "logout")
        keep = {k: session.get(k) for k in ("lang", "tz", "cluster") if session.get(k)}
        session.clear()
        session.update(keep)
        return redirect(url_for("login"))

    @app.get("/lang/<code>")
    def lang(code):
        if code in LANGS:
            session["lang"] = code
        return redirect(request.referrer or "/")

    @app.get("/tz")
    def set_tz():
        z = request.args.get("tz", "")
        if z in available_timezones():
            session["tz"] = z
        return redirect(request.referrer or "/")

    @app.get("/cluster")
    @login_required
    def set_cluster():
        name = request.args.get("name", "")
        if name in clusters():
            session["cluster"] = name
        # back to the page the switch was made on, minus a ?cluster= that would override the choice
        path = urlsplit(request.referrer or "/").path or "/"
        return redirect("/" if path.startswith("/jobs/") or not path.startswith("/") else path)

    def table(columns, default, direction="asc", keep=None):
        try:
            return Table(columns, request.args, request.path, tz(), default, direction, keep)
        except (ValueError, OverflowError):
            abort(400, g.t.table_invalid)

    def paged(columns, default, source, view="", functions=()):
        size = request.args.get("size", 50, type=int)
        size = size if size in (20, 50, 100, 200) else 50
        grid = table(columns, default, "desc", {"view": view, "size": size})
        rows = store.table_page(grid, source, request.args.get("page", 1, type=int), size, view, functions)
        return grid, rows

    # ── overview: cluster + backups ────────────────────────────────────

    def gather(cluster):
        if cluster is None:
            return {"view": {"nodes": [], "leader": None, "health": "unknown", "timeline": None},
                    "info_err": "", "status": None, "backups": [], "archive": [], "arch": None,
                    "window_from": None, "window_to": None}
        states = cluster.nodes_state()
        view = cluster.cluster_view(states)
        info, info_err = cluster.backup_info(cluster.pick_node(states)) if states else (None, "no nodes")
        arch = cluster.archiver(view["leader"])
        backups, archive, window_from = [], [], None
        status = None
        if info:
            status = info.get("status", {})
            dbs = info.get("db", [])
            cur_db = max((d.get("id", 0) for d in dbs), default=0)
            for b in info.get("backup", []):
                ts = b.get("timestamp", {})
                start, stop = ts.get("start"), ts.get("stop")
                bi = b.get("info", {})
                rep = bi.get("repository", {})
                db_id = b.get("database", {}).get("id")
                backups.append({
                    "label": b.get("label"), "type": b.get("type"),
                    "start": start, "stop": stop,
                    "duration": (stop - start) if start and stop else None,
                    "size": bi.get("size"), "delta": bi.get("delta"),
                    "repo_size": rep.get("size"), "repo_delta": rep.get("delta"),
                    "wal_start": b.get("archive", {}).get("start"), "wal_stop": b.get("archive", {}).get("stop"),
                    "prior": b.get("prior"), "current_db": db_id == cur_db,
                    "error": b.get("error", False),
                })
                if db_id == cur_db and stop and (window_from is None or stop < window_from):
                    window_from = stop
            backups.sort(key=lambda x: x["start"] or 0, reverse=True)
            for a in info.get("archive", []):
                archive.append({"db": a.get("database", {}).get("id"), "min": a.get("min"), "max": a.get("max"),
                                "id": a.get("id")})
        window_to = parse_ts(arch["last_time"]) if arch and arch.get("last_time") else None
        return {"view": view, "info_err": info_err, "status": status, "backups": backups, "archive": archive,
                "arch": arch,
                "window_from": datetime.fromtimestamp(window_from, timezone.utc) if window_from else None,
                "window_to": window_to}

    @app.get("/")
    @login_required
    def overview():
        c = current()
        d = gather(c)
        grid = table([Column("stop", g.t.col_stop, "date"),
                      Column("type", g.t.col_type, "select", tuple((v, g.t.get("type_" + v)) for v in ("full", "diff", "incr"))),
                      Column("label", g.t.col_label), Column("size", g.t.col_dbsize + " (bytes)", "number")],
                     "stop", "desc", {"cluster": c.name if c else ""})
        d["backups"] = grid.apply(d["backups"])
        return render_template("overview.html", active="overview", d=d, table=grid, stanza=c.stanza if c else "")

    # ── restore: request (needs approval) or emergency (runs now) ──────

    def check_target(d, ttype, raw_time, backup_set):
        """(normalized target, errors). Used when the request is made and again when it is approved."""
        t, errors, target = g.t, [], ""
        labels = {b["label"] for b in d["backups"] if b["current_db"]}
        if not d["backups"]:
            errors.append(t.err_no_backup)
        if ttype == "time":
            try:
                local = datetime.fromisoformat((raw_time or "").strip())
                if local.tzinfo is None:
                    local = local.replace(tzinfo=tz())
                when = local.astimezone(timezone.utc)
                target = local.isoformat(sep=" ")
                if when > datetime.now(timezone.utc):
                    errors.append(t.err_future)
                if d["window_from"] and when < d["window_from"]:
                    errors.append(t.err_too_early.format(fmt(d["window_from"])))
                if d["window_to"] and when > d["window_to"]:
                    errors.append(t.err_too_late.format(fmt(d["window_to"])))
            except ValueError:
                errors.append(t.err_time)
        elif ttype == "immediate":
            if backup_set not in labels:
                errors.append(t.err_set)
        elif ttype != "latest":
            errors.append(t.err_type)
        return target, errors

    def restore_form(d, form=None, errors=None, status=200):
        form = form or {}
        c = current()
        default_node = d["view"]["leader"] or (d["view"]["nodes"][0]["name"] if d["view"]["nodes"] else "")
        return render_template("restore.html", active="restore", d=d, form=form, errors=errors or [],
                               default_node=default_node, tzname=session.get("tz") or cfg.default_tz,
                               steps=STEPS, busy=store.active_job(c.name) if c else None,
                               may_request=bool(c and can("requester", c.name)),
                               may_emergency=bool(c and can("breakglass", c.name)),
                               ttl=cfg.approval_ttl_hours), status

    @app.get("/restore")
    @login_required
    def restore_get():
        c = current()
        if c and not can_request(c.name):
            abort(403, g.t.err_no_request_right.format(c.name))
        form = {}
        if request.args.get("set"):
            form = {"target_type": "immediate", "backup_set": request.args["set"]}
        return restore_form(gather(c), form)

    @app.post("/restore")
    @login_required
    def restore_post():
        t = g.t
        f = request.form
        cluster = current()
        if cluster is None or f.get("cluster") != cluster.name:
            # the form was opened for another cluster (switched in another tab): never act on the wrong one
            abort(400, t.err_cluster_changed)
        emergency = f.get("emergency") == "1"
        if not can("breakglass" if emergency else "requester", cluster.name):
            abort(403, (t.err_no_emergency_right if emergency else t.err_no_request_right).format(cluster.name))
        d = gather(cluster)
        ttype = f.get("target_type", "time")
        node = f.get("node", "")
        keep_old = f.get("keep_old") == "1"
        reason, ticket = f.get("reason", "").strip(), f.get("ticket", "").strip()[:100]
        backup_set = f.get("backup_set", "") if ttype == "immediate" else ""
        target, errors = check_target(d, ttype, f.get("target_time"), backup_set)
        if store.active_job(cluster.name):
            errors.append(t.err_running)
        if node not in [n["name"] for n in d["view"]["nodes"]]:
            errors.append(t.err_node)
        if len(reason) < 5:
            errors.append(t.err_reason)
        if f.get("confirm", "").strip() != cluster.name:
            errors.append(t.err_confirm.format(cluster.name))
        if errors:
            return restore_form(d, f, errors, 400)

        job_id = store.create_job(cluster.name, g.user, ttype, target, backup_set, node, keep_old, STEPS,
                                  reason=reason[:2000], ticket=ticket, emergency=emergency,
                                  ttl_seconds=cfg.approval_ttl_hours * 3600)
        if not job_id:
            return restore_form(d, f, [t.err_running], 409)
        detail = {"job": job_id, "type": ttype, "target": target, "backup_set": backup_set, "node": node,
                  "keep_old": keep_old, "reason": reason, "ticket": ticket}
        if emergency:
            store.audit(g.user, client_ip(), "restore_emergency", cluster.name, detail)
            store.log(job_id, f"EMERGENCY restore by {g.user} without approval: {reason}")
            RestoreJob(cluster, cfg, job_id, ttype, target, backup_set, node, keep_old, g.user).start()
        else:
            store.audit(g.user, client_ip(), "restore_request", cluster.name, detail)
        return redirect(url_for("job_detail", job_id=job_id))

    # ── jobs ───────────────────────────────────────────────────────────

    @app.get("/jobs")
    @login_required
    def jobs():
        view = request.args.get("view", "")
        view = view if view in ("pending", "review") else ""
        t = g.t
        grid, rows = paged([
            Column("id", t.col_job, "number"), Column("cluster", t.summary_cluster),
            Column("created_at", t.col_created, "date"), Column("user", t.col_user),
            Column("target", t.col_target, sql="job_target(target_type, target, backup_set)"),
            Column("node", t.col_node), Column("status", t.col_status, "select",
                tuple((v, t.get("job_" + v)) for v in ("pending", "running", "succeeded", "warning", "failed", "rolled_back", "interrupted", "rejected", "cancelled", "expired"))),
            Column("finished_at", t.col_finished, "date"),
            Column("message", t.col_message, sql="coalesce(nullif(message,''), nullif(decided_note,''), reason)")],
            "id", "job", view, functions=(("job_target", 3, lambda kind, target, backup:
                fmt(target) if kind == "time" else t.target_backup.format(backup) if kind == "immediate" else t.target_latest),))
        return render_template("jobs.html", active="jobs", jobs=rows, table=grid, view=view)

    def load_job(job_id):
        r = store.get_job(job_id)
        if not r:
            abort(404)
        return r

    @app.get("/jobs/<int:job_id>")
    @login_required
    def job_detail(job_id, errors=None, status=200):
        job, steps = load_job(job_id)
        mine = job["user"] == g.user
        perms = {
            "approve": job["status"] == "pending" and not mine and can("approver", job["cluster"]),
            "self_approver": job["status"] == "pending" and mine and can("approver", job["cluster"]),
            "cancel": job["status"] == "pending" and mine,
            "review": bool(job["emergency"]) and not job["review_by"] and job["status"] in store.FINAL
                      and not mine and can("approver", job["cluster"]),
        }
        return render_template("job.html", active="jobs", job=job, steps=steps, log=store.job_log(job_id),
                               perms=perms, errors=errors or []), status

    @app.post("/jobs/<int:job_id>/approve")
    @login_required
    def job_approve(job_id):
        t = g.t
        job, _ = load_job(job_id)
        if not can("approver", job["cluster"]) or job["user"] == g.user:
            abort(403, t.err_self_approve if job["user"] == g.user else t.err_403)
        if job["status"] != "pending":
            abort(409, t.err_not_pending)
        if request.form.get("confirm", "").strip() != job["cluster"]:
            return job_detail(job_id, [t.err_confirm.format(job["cluster"])], 400)
        if job["cluster"] not in clusters():
            return job_detail(job_id, [t.err_cluster_gone.format(job["cluster"])], 409)
        cluster = Cluster(cfg, ex, job["cluster"])
        d = gather(cluster)
        # the cluster may have moved on since the request: check the target again
        _, errors = check_target(d, job["target_type"], job["target"], job["backup_set"])
        if job["node"] not in [n["name"] for n in d["view"]["nodes"]]:
            errors.append(t.err_node)
        if errors:
            return job_detail(job_id, errors, 409)
        if not store.approve(job_id, g.user):
            abort(409, t.err_not_pending)
        store.audit(g.user, client_ip(), "restore_approve", job["cluster"],
                    {"job": job_id, "requested_by": job["user"], "note": request.form.get("note", "").strip()})
        store.log(job_id, f"requested by {job['user']} ({job['reason']}); approved by {g.user}")
        RestoreJob(cluster, cfg, job_id, job["target_type"], job["target"], job["backup_set"], job["node"],
                   bool(job["keep_old"]), job["user"]).start()
        return redirect(url_for("job_detail", job_id=job_id))

    @app.post("/jobs/<int:job_id>/reject")
    @login_required
    def job_reject(job_id):
        t = g.t
        job, _ = load_job(job_id)
        if not can("approver", job["cluster"]) or job["user"] == g.user:
            abort(403)
        note = request.form.get("note", "").strip()
        if len(note) < 2:
            return job_detail(job_id, [t.err_reject_note], 400)
        if not store.decide(job_id, g.user, "rejected", note[:2000]):
            abort(409, t.err_not_pending)
        store.audit(g.user, client_ip(), "restore_reject", job["cluster"],
                    {"job": job_id, "requested_by": job["user"], "note": note})
        return redirect(url_for("job_detail", job_id=job_id))

    @app.post("/jobs/<int:job_id>/cancel")
    @login_required
    def job_cancel(job_id):
        job, _ = load_job(job_id)
        if not store.decide(job_id, g.user, "cancelled", only_requester=True):
            abort(409, g.t.err_not_pending)
        store.audit(g.user, client_ip(), "restore_cancel", job["cluster"], {"job": job_id})
        return redirect(url_for("job_detail", job_id=job_id))

    @app.post("/jobs/<int:job_id>/review")
    @login_required
    def job_review(job_id):
        t = g.t
        job, _ = load_job(job_id)
        if not can("approver", job["cluster"]) or job["user"] == g.user:
            abort(403, t.err_self_review if job["user"] == g.user else t.err_403)
        note = request.form.get("note", "").strip()
        if len(note) < 2:
            return job_detail(job_id, [t.err_review_note], 400)
        if not store.review(job_id, g.user, note[:2000]):
            abort(409, t.err_not_reviewable)
        store.audit(g.user, client_ip(), "emergency_review", job["cluster"],
                    {"job": job_id, "ran_by": job["user"], "note": note})
        return redirect(url_for("job_detail", job_id=job_id))

    @app.get("/api/jobs/<int:job_id>")
    @login_required
    def job_api(job_id):
        job, steps = load_job(job_id)
        t = g.t
        after = request.args.get("after", 0, type=int)
        return jsonify({
            "status": job["status"], "status_label": t.get("job_" + job["status"]),
            "message": job["message"], "finished_at": fmt(job["finished_at"]),
            "steps": [{"key": s["key"], "label": t.get("step_" + s["key"]), "status": s["status"],
                       "status_label": t.get("st_" + s["status"]), "note": s["note"],
                       "started": fmt(s["started_at"]), "finished": fmt(s["finished_at"])} for s in steps],
            "log": [{"seq": l["seq"], "at": fmt(l["at"]), "line": l["line"]} for l in store.job_log(job_id, after)],
        })

    # ── old data directories ───────────────────────────────────────────

    @app.get("/olddata")
    @login_required
    def olddata():
        c = current()
        dirs, errors = c.all_old_dirs() if c else ([], [])
        grid = table([Column("node", g.t.col_node), Column("name", g.t.olddata_dir),
                      Column("job", g.t.olddata_from, getter=lambda d: g.t.job_title.format(d["job"]) if d["job"] else g.t.olddata_failed_bootstrap),
                      Column("mtime", g.t.olddata_mtime, "date"), Column("kb", g.t.olddata_size + " (KiB)", "number")],
                     "node", keep={"cluster": c.name if c else ""})
        dirs = grid.apply(dirs)
        return render_template("olddata.html", active="olddata", dirs=dirs, table=grid, errors=errors,
                               busy=store.running_job(c.name) if c else None,
                               fmt_epoch=lambda e: fmt(datetime.fromtimestamp(e, timezone.utc)) if e else "")

    @app.post("/olddata/delete")
    @login_required
    def olddata_delete():
        t = g.t
        c = current()
        f = request.form
        if c is None or f.get("cluster") != c.name:
            abort(400, t.err_cluster_changed)
        if not can("admin", c.name):
            abort(403)
        if store.running_job(c.name):
            # a running restore may still need its old data directory to roll back
            abort(409, t.err_running)
        node, name = f.get("node", ""), f.get("name", "")
        if node not in clusters().get(c.name, []):
            abort(400, t.err_node)
        known = {(d["node"], d["name"]): d for d in c.old_dirs(node)[0]}
        if (node, name) not in known:
            abort(404)
        res = c.delete_old_dir(node, name)
        store.audit(g.user, client_ip(), "olddir_delete", c.name,
                    {"node": node, "dir": name, "kb": known[(node, name)]["kb"], "ok": res.ok})
        if not res.ok:
            abort(500, res.out[-300:])
        return redirect(url_for("olddata"))

    # ── account management (admin) ─────────────────────────────────────

    def cluster_choices(extra=()):
        return sorted(set(clusters()) | {c for c in extra if c != "*"})

    @app.get("/accounts")
    @admin_required
    def accounts(errors=None, form=None, temp=None, status=200, editor_body=None):
        grid = table([Column("name", g.t.user, getter=lambda a: a.name + " " + a.display),
                      Column("status", g.t.col_state, "select", tuple((v, g.t.get("acct_" + v)) for v in ("pending", "active", "disabled")), getter=lambda a: a.status),
                      Column("roles", g.t.roles, getter=lambda a: ", ".join(r + " " + g.t.get("role_" + r) for r in sorted(a.roles))),
                      Column("clusters", g.t.scope, getter=lambda a: ", ".join(sorted(a.clusters))),
                      Column("last_login", g.t.last_login, "date", getter=lambda a: a.row["last_login"]),
                      Column("created_at", g.t.created, "date", getter=lambda a: a.row["created_at"])], "name")
        return render_template("accounts.html", active="accounts", accounts=grid.apply(auth.list_all()), table=grid, roles=auth.ROLES,
                               choices=cluster_choices(), errors=errors or [], form=form or {}, temp=temp,
                               editor_body=editor_body, saved=session.pop("account_saved", False)), status

    @app.post("/accounts")
    @admin_required
    def accounts_create():
        t, f = g.t, request.form
        name = f.get("user", "").strip()
        errors = []
        if not auth.NAME_RE.match(name):
            errors.append(t.err_username)
        elif auth.get(name):
            errors.append(t.err_username_taken)
        roles, cl = auth.clean_roles(f.getlist("roles")), auth.clean_clusters(f.getlist("clusters"))
        if not roles:
            errors.append(t.err_roles)
        if errors:
            return accounts(errors, f, status=400)
        temp = auth.new_temp_password()
        auth.create(name, temp, roles, cl, status="active", must_change=True, by=g.user,
                    display=f.get("display", "").strip()[:60])
        store.audit(g.user, client_ip(), "account_create", name, {"roles": roles, "clusters": cl})
        return accounts(temp=(name, temp))

    @app.get("/accounts/<name>")
    @admin_required
    def account_edit(name, errors=None, temp=None, status=200, form=None):
        a = auth.get(name) or abort(404)
        body = render_template("_account_editor.html", a=a, roles=auth.ROLES, form=form,
                               choices=cluster_choices(a.clusters), errors=errors or [], temp=temp,
                               locked=a.row["locked_until"] > time.time())
        if request.args.get("dialog") == "1":
            return body, status
        return accounts(status=status, editor_body=body)

    @app.post("/accounts/<name>")
    @admin_required
    def account_save(name):
        t, f = g.t, request.form
        a = auth.get(name) or abort(404)
        roles, cl = auth.clean_roles(f.getlist("roles")), auth.clean_clusters(f.getlist("clusters"))
        status_ = f.get("status", a.status)
        if status_ not in ("pending", "active", "disabled"):
            abort(400)
        errors = []
        if status_ == "active" and not roles:
            errors.append(t.err_roles)
        loses_admin = "admin" in a.roles and a.status == "active" and ("admin" not in roles or status_ != "active")
        if loses_admin and name == g.user:
            errors.append(t.err_self_admin)             # nobody locks themselves out
        elif loses_admin and not auth.active_admins(exclude=name):
            errors.append(t.err_last_admin)
        if errors:
            return account_edit(name, errors, status=400, form=f)
        before = {"roles": sorted(a.roles), "clusters": sorted(a.clusters), "status": a.status}
        auth.update(name, roles=roles, clusters=cl, status=status_, display=f.get("display", "").strip()[:60])
        after = {"roles": roles, "clusters": cl, "status": status_}
        action = "account_activate" if a.status == "pending" and status_ == "active" else "account_update"
        store.audit(g.user, client_ip(), action, name, {"before": before, "after": after})
        session["account_saved"] = True
        if request.args.get("dialog") == "1":
            return jsonify(saved=True)
        return redirect(url_for("accounts"))

    @app.post("/accounts/<name>/reset")
    @admin_required
    def account_reset(name):
        a = auth.get(name) or abort(404)
        temp = auth.new_temp_password()
        auth.set_password(name, temp, must_change=True)
        if name == g.user:
            session["ver"] = auth.get(name).session_ver
        store.audit(g.user, client_ip(), "account_reset_password", name)
        return account_edit(name, temp=temp)

    @app.post("/accounts/<name>/unlock")
    @admin_required
    def account_unlock(name):
        auth.get(name) or abort(404)
        auth.unlock(name)
        store.audit(g.user, client_ip(), "account_unlock", name)
        if request.args.get("dialog") == "1":
            return account_edit(name)
        return redirect(url_for("account_edit", name=name))

    # ── PostgreSQL accounts, databases and roles (cluster admin) ────────

    def pg_mode(name):
        """direct: admin runs changes; request: requester files them for approval; view: approver reads
        the catalog and decides requests. None: no access to PostgreSQL management on this cluster."""
        if not name:
            return None
        if can("admin", name):
            return "direct"
        if can("requester", name):
            return "request"
        if can("approver", name):
            return "view"
        return None

    def pg_cluster():
        c = current()
        if c is None:
            abort(409, g.t.pg_no_primary)
        g.pg_mode = pg_mode(c.name)
        if not g.pg_mode:
            abort(403)
        return c

    def pg_secure():
        return request.is_secure or cfg.env_label.upper() == "LAB"

    def pg_common(c, available, busy):
        mode = g.pg_mode
        blocked = (not pg_secure() or not available or mode == "view" or (busy and mode == "direct"))
        return dict(pg_mode=mode, pg_request_mode=mode == "request", pg_can_change=mode in ("direct", "request"),
                    blocked=blocked, busy=busy, available=available, secure=pg_secure(),
                    saved=session.pop("pg_saved", False), pg_open_requests=sum(
                        1 for r in store.pending_pg_requests() if r["cluster"] == c.name))

    def pg_request_form():
        return {k: request.form.get(k, "") for k in ("reason", "ticket")}

    @app.get("/postgres")
    @login_required
    def pg_page(error=None, status=200, operation=None):
        c = pg_cluster()
        data = {"roles": [], "databases": []}
        available, manager = True, None
        if not operation and request.args.get("view") == "requests":
            return pg_requests_page(c, error, status)
        try:
            manager = pg_admin.Manager(c)
            data = manager.catalog()
        except pg_admin.PgError as e:
            error, status = g.t.get(e.key), e.status
            available = False
        t = g.t
        operation = operation if operation in pg_admin.OPERATIONS else None
        if operation:
            view = ("databases" if operation in ("create_database", "privileges") else
                    "objects" if operation == "object_privileges" else
                    request.form.get("back_view", "roles") if operation == "access" else "roles")
        else:
            view = request.args.get("view", "roles")
        if view == "objects":
            return pg_objects_page(c, manager if available else None, data, error, status, operation)
        view = view if view in ("roles", "databases") else "roles"
        columns = ([Column("name", t.pg_role), Column("kind", t.pg_kind, "select", (("LOGIN", "LOGIN"), ("NOLOGIN", "NOLOGIN"))),
                    Column("member_of", t.pg_member_of), Column("protection", t.pg_protection, "select", (("yes", t.pg_protected_short), ("monitor", t.pg_monitor_role), ("no", t.pg_normal)))]
                   if view == "roles" else [Column("name", t.pg_database), Column("owner", t.pg_owner),
                                           Column("encoding", t.pg_encoding), Column("privileges", t.pg_direct_privileges)])
        grid = table(columns, "name", keep={"cluster": c.name, "view": view})
        rows = [dict(row, protection="monitor" if view == "roles" and row["name"] in pg_admin.MONITOR_ROLES
                     else "yes" if row["protected"] else "no") for row in data[view]]
        return render_template("postgres.html", active="postgres", error=error,
                               pg_operation=operation,
                               pg_form={k: request.form.get(k, "") for k in ("name", "role", "member", "owner", "database", "mode", "level", "creator", "future")} if operation else {},
                               pg_req=pg_request_form() if operation else {},
                               pg_privileges=request.form.getlist("privilege") if operation in ("privileges", "access") else [],
                               pg_access_schemas=request.form.getlist("schema") if operation == "access" else [],
                               table=grid, rows=grid.apply(rows), view=view,
                               pg_roles=[r for r in data["roles"] if not r["protected"] and pg_admin.NAME.fullmatch(r["name"])],
                               pg_all_roles=[r for r in data["roles"] if not r["name"].startswith("pg_")],
                               pg_grant_roles=[r for r in data["roles"] if (not r["protected"] or r["name"] in pg_admin.MONITOR_ROLES)
                                               and pg_admin.NAME.fullmatch(r["name"])],
                               pg_databases=[d for d in data["databases"] if not d["protected"] and pg_admin.NAME.fullmatch(d["name"])],
                               pg_object_databases=[d for d in data["databases"] if pg_admin.object_database_allowed(d)],
                               **pg_common(c, available, bool(store.active_job(c.name)))), status

    def pg_objects_page(c, manager, data, error, status, operation):
        t = g.t
        form = request.form if operation == "object_privileges" else request.args
        if operation == "access":   # the access dialog was opened from this page: keep the page's scope
            form = {k: request.form.get("back_" + k, "") for k in ("database", "kind", "schema")}
        databases = [d for d in data["databases"] if pg_admin.object_database_allowed(d)]
        dbname = form.get("database", "")
        if dbname not in [d["name"] for d in databases]:
            dbname = databases[0]["name"] if databases else ""
        kind = form.get("kind", "table")
        schema = form.get("schema", "")
        schemas, objects = [], []
        available = manager is not None
        try:
            if kind not in pg_objects.PRIVILEGES:
                raise pg_admin.PgError("pg_bad_operation")
            if available and dbname:
                schemas = manager.schemas(dbname, data)
                if kind == "schema":
                    schema = ""
                elif not schema or (schema not in schemas and operation != "object_privileges"):
                    schema = "public" if "public" in schemas else next(iter(schemas), "")
                if kind != "schema" and schema and schema not in schemas:
                    raise pg_admin.PgError("pg_object_missing", 409)
                if kind == "schema" or schema:
                    objects = manager.objects(dbname, kind, schema, data)
        except pg_admin.PgError as e:
            error, status, available = t.get(e.key), e.status, False
        everything = set(pg_objects.PRIVILEGES.get(kind, ()))
        for o in objects:
            # the owner implicitly holds every privilege: one tag instead of eight
            o["grantees"] = [(who, ["ALL"] if who == o.get("owner") and everything <= set(privs) else privs)
                             for who, privs in pg_objects.grantees(o.get("privileges"))]
        columns = [Column("name", t.pg_object), Column("schema", "Schema"),
                   Column("owner", t.pg_owner), Column("privileges", t.pg_object_acl)]
        grid = table(columns, "name", keep=dict(cluster=c.name, view="objects", database=dbname, kind=kind, schema=schema))
        posted = {k: request.form.get(k, "") for k in ("role", "mode", "database", "level", "creator", "future")} if operation else {}
        posted_ids = request.form.getlist("object_id") if operation == "object_privileges" else []
        rows = grid.apply(objects)
        scope_url = lambda **kw: url_for("pg_page", **dict(dict(cluster=c.name, view="objects", database=dbname, kind=kind, schema=schema), **kw))
        return render_template("postgres_objects.html", active="postgres", view="objects", error=error,
                               table=grid, rows=rows, pg_operation=operation, pg_form=posted, pg_req=pg_request_form() if operation else {},
                               pg_posted_ids=posted_ids,
                               pg_privileges=request.form.getlist("privilege") if operation else [],
                               pg_roles=[r for r in data["roles"] if not r["protected"] and pg_admin.NAME.fullmatch(r["name"])],
                               pg_all_roles=[r for r in data["roles"] if not r["name"].startswith("pg_")],
                               pg_access_schemas=request.form.getlist("schema") if operation == "access" else [],
                               pg_object_databases=databases, pg_schemas=schemas, pg_database=dbname,
                               pg_kind=kind, pg_schema=schema, pg_kinds=pg_objects.PRIVILEGES, scope_url=scope_url,
                               pg_allowed=pg_objects.PRIVILEGES.get(kind, ()),
                               **pg_common(c, available, bool(store.active_job(c.name)))), status

    def pg_requests_page(c, error=None, status=200, open_id=None):
        reqs = store.list_pg_requests(c.name)
        for r in reqs:
            r["summary_obj"] = json.loads(r["summary"] or "{}")
            mine = r["user"] == g.user
            r["may_decide"] = r["status"] == "pending" and not mine and can("approver", c.name)
            r["may_cancel"] = r["status"] == "pending" and mine
            r["self_approver"] = r["status"] == "pending" and mine and can("approver", c.name)
        return render_template("postgres_requests.html", active="postgres", view="requests", error=error,
                               reqs=reqs, open_id=open_id or request.args.get("open", type=int),
                               **pg_common(c, True, bool(store.active_job(c.name)))), status

    @app.get("/postgres/schemas")
    @login_required
    def pg_schemas():
        c = pg_cluster()
        try:
            owners = pg_admin.Manager(c).schema_owners(request.args.get("database", ""))
            return jsonify(schemas=[s["name"] for s in owners], owners={s["name"]: s["owner"] for s in owners})
        except pg_admin.PgError as e:
            return jsonify(error=g.t.get(e.key)), e.status

    @app.post("/postgres/preview/<operation>")
    @login_required
    def pg_preview(operation):
        """The SQL an operation would run (passwords masked), for the dialog's preview."""
        c = pg_cluster()
        if g.pg_mode == "view" or operation not in ("access", "object_privileges", "privileges", "membership", "create_database", "create_role"):
            abort(403)
        try:
            return jsonify(sql=pg_admin.Manager(c).plan(operation, request.form).display)
        except pg_admin.PgError as e:
            return jsonify(error=g.t.get(e.key)), e.status

    @app.get("/postgres/roles/<name>/privileges")
    @login_required
    def pg_role_privileges(name):
        c = pg_cluster()
        try:
            data, err = pg_admin.Manager(c).role_privileges(name), None
        except pg_admin.PgError as e:
            data, err = None, g.t.get(e.key)
        return render_template("_pg_role_privileges.html", role=name, data=data, error=err)

    @app.post("/postgres/<operation>")
    @login_required
    def pg_change(operation):
        c = pg_cluster()
        t = g.t
        if g.pg_mode == "view":
            abort(403)
        if request.form.get("cluster") != c.name:
            abort(400, t.err_cluster_changed)
        if operation not in pg_admin.OPERATIONS:
            abort(404)
        if not pg_secure():
            return pg_page(t.pg_https, 400, operation)
        if g.pg_mode == "request":
            return pg_file_request(c, operation)
        try:
            # Serialize against creating/approving restore jobs and other PG changes.
            with store.lock():
                if store.active_job(c.name):
                    raise pg_admin.PgError("pg_busy", 409)
                detail = pg_admin.Manager(c).change(operation, request.form)
        except pg_admin.PgError as e:
            store.audit(g.user, client_ip(), "pg_admin_failed", c.name, {"operation": operation, "reason": e.key})
            return pg_page(t.get(e.key), e.status, operation)
        store.audit(g.user, client_ip(), "pg_" + operation, c.name, detail)
        session["pg_saved"] = True
        return redirect(pg_back(c, operation))

    def pg_back(c, operation):
        view = ("objects" if operation == "object_privileges" else "databases" if operation in ("create_database", "privileges")
                else request.form.get("back_view", "roles") if operation == "access" else "roles")
        view = view if view in ("roles", "databases", "objects") else "roles"
        keep = {k: request.args[k] for k in ("sort", "dir", "f_name", "f_kind", "f_member_of", "f_protection", "f_owner", "f_encoding", "f_privileges", "f_schema") if k in request.args}
        if view == "objects":
            keep.update({k: request.form.get("back_" + k) or request.form.get(k, "") for k in ("database", "kind", "schema")})
        return url_for("pg_page", cluster=c.name, view=view, **keep)

    def pg_file_request(c, operation):
        t = g.t
        reason, ticket = request.form.get("reason", "").strip(), request.form.get("ticket", "").strip()[:100]
        if len(reason) < 5:
            return pg_page(t.err_reason, 400, operation)
        try:
            plan = pg_admin.Manager(c).plan(operation, request.form)
        except pg_admin.PgError as e:
            return pg_page(t.get(e.key), e.status, operation)
        params = {k: request.form.getlist(k) for k in request.form
                  if k not in ("csrf", "password", "reason", "ticket", "cluster") and not k.startswith("back_")}
        rid = store.create_pg_request(c.name, g.user, operation, params, plan.secret, plan.display, plan.detail,
                                      reason[:2000], ticket, cfg.approval_ttl_hours * 3600)
        store.audit(g.user, client_ip(), "pg_request", c.name, dict(plan.detail, request=rid, reason=reason, ticket=ticket))
        session["pg_saved"] = "requested"
        return redirect(url_for("pg_page", cluster=c.name, view="requests"))

    @app.post("/postgres/requests/<int:req_id>")
    @login_required
    def pg_decide(req_id):
        t = g.t
        r = store.get_pg_request(req_id)
        if not r:
            abort(404)
        decision, note = request.form.get("decision", ""), request.form.get("note", "").strip()[:2000]
        cname, mine = r["cluster"], r["user"] == g.user
        back = url_for("pg_page", cluster=cname, view="requests")
        detail = {"request": req_id, "operation": r["operation"], "requested_by": r["user"]}
        if decision == "cancel":
            if not store.decide_pg_request(req_id, g.user, "cancelled", only_requester=True):
                abort(409, t.err_not_pending)
            store.audit(g.user, client_ip(), "pg_request_cancel", cname, detail)
            return redirect(back)
        if decision not in ("approve", "reject"):
            abort(400)
        if not can("approver", cname) or mine:
            abort(403, t.err_self_approve if mine else t.err_403)
        if decision == "reject":
            if len(note) < 2:
                return pg_requests_error(cname, t.err_reject_note, req_id)
            if not store.decide_pg_request(req_id, g.user, "rejected", note):
                abort(409, t.err_not_pending)
            store.audit(g.user, client_ip(), "pg_request_reject", cname, dict(detail, note=note))
            return redirect(back)
        if not pg_secure():
            return pg_requests_error(cname, t.pg_https, req_id)
        if cname not in clusters():
            return pg_requests_error(cname, t.err_cluster_gone.format(cname), req_id)
        cluster = Cluster(cfg, ex, cname)
        params = MultiDict([(k, v) for k, vs in json.loads(r["params"]).items() for v in vs])
        try:
            with store.lock():
                if store.active_job(cname):
                    raise pg_admin.PgError("pg_busy", 409)
                if not store.claim_pg_request(req_id, g.user):
                    abort(409, t.err_not_pending)
                result = pg_admin.Manager(cluster).change(r["operation"], params, verifier=r["secret"] or None,
                                                          expect_display=r["sql"])
        except pg_admin.PgError as e:
            if store.get_pg_request(req_id)["status"] == "running":
                store.finish_pg_request(req_id, "failed", e.key, note)
            store.audit(g.user, client_ip(), "pg_request_failed", cname, dict(detail, reason=e.key))
            return pg_requests_error(cname, t.get(e.key), req_id)
        store.finish_pg_request(req_id, "succeeded", "", note)
        store.audit(g.user, client_ip(), "pg_request_approve", cname, dict(result, **detail, note=note))
        session["pg_saved"] = True
        return redirect(back)

    def pg_requests_error(cname, message, req_id):
        if cname in clusters():
            session["cluster"] = cname
            g.pop("cur", None)
        return pg_requests_page(pg_cluster(), message, 409, req_id)

    # ── console database management (admin) ────────────────────────────

    @app.get("/database")
    @admin_required
    def database_page(error=None, status=200):
        before = os.path.join(cfg.data_dir, database.BEFORE_RESTORE)
        return render_template("database.html", active="database", error=error,
                               busy=bool(store.running_jobs()), has_before=os.path.isfile(before),
                               s3_enabled=bool(cfg.sqlite_s3_endpoint),
                               s3_secure=request.is_secure or cfg.env_label.upper() == "LAB"), status

    @app.post("/database/backup")
    @admin_required
    def database_backup():
        previous = request.form.get("source") == "before"
        name = database.BEFORE_RESTORE if previous else "pitr-console.db"
        if previous and not os.path.isfile(os.path.join(cfg.data_dir, name)):
            abort(404)
        store.audit(g.user, client_ip(), "sqlite_backup", name)
        # send_file keeps an open handle after the temporary pathname is removed (Linux/macOS).
        with tempfile.TemporaryDirectory(dir=cfg.data_dir, prefix="sqlite-download-") as tmp:
            path = os.path.join(cfg.data_dir, name) if previous else os.path.join(tmp, name)
            if not previous:
                database.snapshot(path)
            f = open(path, "rb")
            try:
                stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
                response = send_file(f, mimetype="application/vnd.sqlite3", as_attachment=True,
                                     download_name=f"{name[:-3]}-{stamp}.db", conditional=False, etag=False)
                response.content_length = os.fstat(f.fileno()).st_size
                return response
            except Exception:
                f.close()
                raise

    @app.post("/database/restore")
    @admin_required
    def database_restore():
        if request.form.get("confirm") != "restore":
            return database_page(g.t.db_confirm_required, 400)
        upload = request.files.get("backup")
        if not upload or not upload.filename:
            return database_page(g.t.db_choose_file, 400)
        try:
            with tempfile.TemporaryDirectory(dir=cfg.data_dir, prefix="sqlite-upload-") as tmp:
                path = os.path.join(tmp, "upload.db")
                upload.save(path)
                if os.path.getsize(path) > database.MAX_UPLOAD:
                    abort(413)
                database.restore(path, cfg.data_dir, g.user, client_ip())
        except database.DatabaseError as e:
            key = str(e)
            return database_page(g.t.get(key), 409 if key in ("db_busy", "db_running") else 400)
        except sqlite3.DatabaseError:
            app.logger.exception("SQLite restore rejected or failed")
            return database_page(g.t.db_invalid, 400)
        except (OSError, TimeoutError):
            app.logger.exception("SQLite restore failed")
            return database_page(g.t.db_failed, 500)
        return database_restored_response()

    def database_restored_response(remote=False):
        lang = session.get("lang")
        session.clear()
        session.update(database_restored=True)
        if lang:
            session["lang"] = lang
        return jsonify(redirect=url_for("login")) if remote else redirect(url_for("login"))

    @app.post("/database/minio/<operation>")
    @admin_required
    def database_minio(operation):
        if operation not in ("backup", "list", "restore"):
            abort(404)
        if not request.is_secure and cfg.env_label.upper() != "LAB":
            return jsonify(error=g.t.db_s3_https), 400
        f = request.form
        try:
            if operation == "restore":
                if f.get("confirm") != "restore":
                    return jsonify(error=g.t.db_confirm_required), 400
                if store.running_jobs():
                    return jsonify(error=g.t.db_running), 409
            bucket, prefix = sqlite_s3.location(f.get("bucket", ""), f.get("prefix", ""))
            with sqlite_s3.connect(cfg, f) as remote:
                if operation == "list":
                    files, truncated = remote.list(bucket, prefix)
                    return jsonify(files=files, truncated=truncated)
                with tempfile.TemporaryDirectory(dir=cfg.data_dir, prefix="sqlite-s3-") as tmp:
                    path = os.path.join(tmp, "backup.db")
                    if operation == "backup":
                        database.snapshot(path)
                        key = remote.upload(bucket, prefix, path)
                        store.audit(g.user, client_ip(), "sqlite_s3_backup", "pitr-console.db",
                                    {"bucket": bucket, "key": key})
                        return jsonify(message=g.t.db_s3_saved, location=f"s3://{bucket}/{key}")
                    key = f.get("object_key", "")
                    remote.download(bucket, prefix, key, f.get("etag", ""), path)
                    database.restore(path, cfg.data_dir, g.user, client_ip(),
                                     origin={"type": "minio", "bucket": bucket, "key": key})
            return database_restored_response(remote=True)
        except sqlite_s3.StorageError as e:
            store.audit(g.user, client_ip(), "sqlite_s3_failed", "pitr-console.db",
                        {"operation": operation, "reason": e.key})
            return jsonify(error=g.t.get(e.key)), e.status
        except database.DatabaseError as e:
            key = str(e)
            return jsonify(error=g.t.get(key)), 409 if key in ("db_busy", "db_running") else 400
        except sqlite3.DatabaseError:
            return jsonify(error=g.t.db_invalid), 400
        except (OSError, TimeoutError):
            # Never log request bodies or SDK exceptions: they can contain credentials/signatures.
            return jsonify(error=g.t.db_failed), 500

    # ── audit ──────────────────────────────────────────────────────────

    @app.get("/audit")
    @admin_required
    def audit_view():
        t = g.t
        grid, rows = paged([Column("at", t.col_time, "date"),
                           Column("action", t.col_action, "select", tuple((v, t.get("act_" + v)) for v in store.audit_actions())),
                           Column("user", t.col_user), Column("target", t.col_audit_target),
                           Column("ip", t.col_ip), Column("detail", t.col_detail)], "at", "audit_log")
        return render_template("audit.html", active="audit", rows=rows, table=grid)

    @app.get("/healthz")
    def healthz():
        return "ok"

    return app
