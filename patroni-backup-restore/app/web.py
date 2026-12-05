"""Flask routes."""
import os
from datetime import datetime, timedelta, timezone
from functools import wraps
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, available_timezones

from flask import (Flask, abort, g, jsonify, redirect, render_template, request, session, url_for)

from . import auth, store
from .cluster import Cluster, parse_ts
from .config import VERSION, Config
from .executors import make_executor
from .i18n import LANGS, ZONES, Tr
from .restore import STEPS, RestoreJob


def create_app(cfg=Config):
    app = Flask(__name__)
    app.secret_key = cfg.secret_key or os.urandom(32)
    if not cfg.secret_key:
        app.logger.warning("PITR_SECRET_KEY is not set: sessions end when the console restarts")
    app.config.update(SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax",
                      PERMANENT_SESSION_LIFETIME=timedelta(hours=cfg.session_hours))
    store.init(cfg.data_dir)
    ex = make_executor(cfg)
    asset_ver = str(int(os.path.getmtime(os.path.join(app.static_folder, "app.css"))))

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

    @app.before_request
    def load_user():
        g.t = Tr(session.get("lang", "zh-TW"))
        g.user = session.get("user")
        g.role = session.get("role")
        if request.method == "POST" and request.endpoint not in ("login", "static"):
            if not auth.csrf_ok(session, request.form.get("csrf")):
                abort(400, "CSRF token missing or wrong; reload the page")

    @app.after_request
    def headers(resp):
        resp.headers["Content-Security-Policy"] = (
            "default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'; "
            "frame-ancestors 'none'; form-action 'self'")
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["Referrer-Policy"] = "same-origin"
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
            if g.role != "admin":
                abort(403)
            return fn(*a, **kw)
        return wrapper

    @app.context_processor
    def ctx():
        t = g.get("t") or Tr("zh-TW")
        nav = None
        if g.get("user"):
            nav = {"user": g.user, "initial": g.user[:1].upper(), "is_admin": g.role == "admin",
                   "role_label": t.get("role_" + (g.role or "viewer")), "tz": session.get("tz") or cfg.default_tz}
        logged_in = bool(g.get("user"))
        cur = current() if logged_in else None
        return {"t": t, "nav": nav, "cfg": cfg, "version": VERSION, "asset_ver": asset_ver,
                "csrf": auth.csrf_token(session), "fmt": fmt, "zones": ZONES,
                "env_label": cfg.env_label, "env_prod": cfg.env_label.upper() in ("PROD", "PRD", "PRODUCTION"),
                "clusters": list(clusters()) if logged_in else [], "cur": cur.name if cur else "",
                "discover_err": g.get("discover_err", ""),
                "running": store.running_jobs() if logged_in else []}

    @app.errorhandler(403)
    @app.errorhandler(404)
    @app.errorhandler(400)
    def err(e):
        return render_template("error.html", code=e.code, message=getattr(e, "description", "")), e.code

    # ── login / prefs ──────────────────────────────────────────────────

    @app.route("/login", methods=["GET", "POST"])
    def login():
        error = None
        if request.method == "POST":
            if not auth.csrf_ok(session, request.form.get("csrf")):
                error = g.t.login_expired
            else:
                user = request.form.get("user", "").strip()
                role, why = auth.check_login(cfg.users_file, user, request.form.get("password", ""))
                if role:
                    lang, z = session.get("lang"), session.get("tz")
                    session.clear()
                    session.update(user=user, role=role, permanent=True)
                    if lang:
                        session["lang"] = lang
                    if z:
                        session["tz"] = z
                    store.audit(user, client_ip(), "login")
                    nxt = request.args.get("next", "/")
                    return redirect(nxt if nxt.startswith("/") and not nxt.startswith("//") else "/")
                store.audit(user or "-", client_ip(), "login_failed", detail={"reason": why})
                error = g.t.login_locked if why == "locked" else g.t.login_bad
        return render_template("login.html", error=error)

    @app.post("/logout")
    def logout():
        if g.user:
            store.audit(g.user, client_ip(), "logout")
        lang, z = session.get("lang"), session.get("tz")
        session.clear()
        if lang:
            session["lang"] = lang
        if z:
            session["tz"] = z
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
        return render_template("overview.html", active="overview", d=gather(c), stanza=c.stanza if c else "")

    # ── restore ────────────────────────────────────────────────────────

    def restore_form(d, form=None, errors=None, status=200):
        form = form or {}
        c = current()
        default_node = d["view"]["leader"] or (d["view"]["nodes"][0]["name"] if d["view"]["nodes"] else "")
        return render_template("restore.html", active="restore", d=d, form=form, errors=errors or [],
                               default_node=default_node, tzname=session.get("tz") or cfg.default_tz,
                               steps=STEPS, busy=store.running_job(c.name) if c else None), status

    @app.get("/restore")
    @admin_required
    def restore_get():
        form = {}
        if request.args.get("set"):
            form = {"target_type": "immediate", "backup_set": request.args["set"]}
        return restore_form(gather(current()), form)

    @app.post("/restore")
    @admin_required
    def restore_post():
        t = g.t
        f = request.form
        cluster = current()
        if cluster is None or f.get("cluster") != cluster.name:
            # the form was opened for another cluster (switched in another tab): never act on the wrong one
            abort(400, t.err_cluster_changed)
        d = gather(cluster)
        errors = []
        ttype = f.get("target_type", "time")
        node = f.get("node", "")
        keep_old = f.get("keep_old") == "1"
        target, backup_set = "", ""
        labels = {b["label"]: b for b in d["backups"]}
        if store.running_job(cluster.name):
            errors.append(t.err_running)
        if node not in [n["name"] for n in d["view"]["nodes"]]:
            errors.append(t.err_node)
        if not d["backups"]:
            errors.append(t.err_no_backup)
        if ttype == "time":
            raw = f.get("target_time", "").strip()
            try:
                local = datetime.fromisoformat(raw)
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
            backup_set = f.get("backup_set", "")
            if backup_set not in labels:
                errors.append(t.err_set)
        elif ttype != "latest":
            errors.append(t.err_type)
        if f.get("confirm", "").strip() != cluster.name:
            errors.append(t.err_confirm.format(cluster.name))
        if errors:
            return restore_form(d, f, errors, 400)

        job_id = store.create_job(cluster.name, g.user, ttype, target, backup_set, node, keep_old, STEPS)
        if not job_id:
            return restore_form(d, f, [t.err_running], 409)
        store.audit(g.user, client_ip(), "restore_request", cluster.name,
                    {"job": job_id, "type": ttype, "target": target, "backup_set": backup_set,
                     "node": node, "keep_old": keep_old})
        RestoreJob(cluster, cfg, job_id, ttype, target, backup_set, node, keep_old, g.user).start()
        return redirect(url_for("job_detail", job_id=job_id))

    # ── jobs ───────────────────────────────────────────────────────────

    @app.get("/jobs")
    @login_required
    def jobs():
        return render_template("jobs.html", active="jobs", jobs=store.list_jobs())

    @app.get("/jobs/<int:job_id>")
    @login_required
    def job_detail(job_id):
        r = store.get_job(job_id)
        if not r:
            abort(404)
        job, steps = r
        return render_template("job.html", active="jobs", job=job, steps=steps, log=store.job_log(job_id))

    @app.get("/api/jobs/<int:job_id>")
    @login_required
    def job_api(job_id):
        r = store.get_job(job_id)
        if not r:
            abort(404)
        job, steps = r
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

    # ── audit ──────────────────────────────────────────────────────────

    @app.get("/audit")
    @admin_required
    def audit_view():
        page = max(1, request.args.get("page", 1, type=int))
        size = request.args.get("size", 50, type=int)
        size = size if size in (20, 50, 100, 200) else 50
        action = request.args.get("action", "")
        total, rows = store.audit_page(page, size, action)
        pages = max(1, (total + size - 1) // size)
        return render_template("audit.html", active="audit", rows=rows, total=total, page=page, size=size,
                               pages=pages, action=action)

    @app.get("/healthz")
    def healthz():
        return "ok"

    return app
