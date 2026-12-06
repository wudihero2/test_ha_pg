"""Small PostgreSQL role/database administration surface, executed on the current primary."""
import base64
import hashlib
import hmac
import json
import os
import re
import stringprep
from unicodedata import ucd_3_2_0

from .executors import q
from . import pg_objects

NAME = re.compile(r"[a-z_][a-z0-9_]{0,62}\Z")
PRIVILEGES = ("CONNECT", "CREATE", "TEMPORARY")
OPERATIONS = ("create_user", "create_role", "password", "create_database", "membership", "privileges", "object_privileges", "access")
MAX_BATCH = 200
VERIFIER = re.compile(r"SCRAM-SHA-256\$4096:[A-Za-z0-9+/=]{24}\$[A-Za-z0-9+/=]{44}:[A-Za-z0-9+/=]{44}")
MONITOR_ROLES = frozenset(("pg_monitor", "pg_read_all_settings", "pg_read_all_stats", "pg_stat_scan_tables"))
_MONITOR_SQL = ", ".join("'" + name + "'" for name in sorted(MONITOR_ROLES))
CATALOG = f"""
SELECT json_build_object(
  'roles', (SELECT coalesce(json_agg(x ORDER BY name), '[]') FROM (
    SELECT r.rolname AS name, r.rolcanlogin AS login,
      CASE WHEN r.rolcanlogin THEN 'LOGIN' ELSE 'NOLOGIN' END AS kind,
      r.rolsuper OR r.rolcreaterole OR r.rolcreatedb OR r.rolreplication OR r.rolbypassrls
      OR r.rolname LIKE 'pg\\_%' OR r.rolname IN ('postgres', 'replicator', 'replication', 'rewind')
      OR EXISTS (SELECT 1 FROM pg_roles p WHERE
          (p.rolsuper OR p.rolcreaterole OR p.rolcreatedb OR p.rolreplication OR p.rolbypassrls
           OR (p.rolname LIKE 'pg\\_%' AND p.rolname NOT IN ({_MONITOR_SQL})))
          AND pg_has_role(r.oid, p.oid, 'MEMBER')) AS protected,
      coalesce((SELECT string_agg(parent.rolname, ', ' ORDER BY parent.rolname)
        FROM pg_auth_members m JOIN pg_roles parent ON parent.oid=m.roleid WHERE m.member=r.oid), '') AS member_of
    FROM pg_roles r) x),
  'databases', (SELECT coalesce(json_agg(x ORDER BY name), '[]') FROM (
    SELECT d.datname AS name, pg_get_userbyid(d.datdba) AS owner,
      pg_encoding_to_char(d.encoding) AS encoding,
      d.datistemplate OR d.datname='postgres' AS protected,
      d.datallowconn AS connectable,
      d.datistemplate AS template,
      coalesce((SELECT string_agg(
        CASE WHEN a.grantee=0 THEN 'PUBLIC' ELSE pg_get_userbyid(a.grantee) END || ':' || a.privilege_type,
        ', ' ORDER BY a.grantee, a.privilege_type)
        FROM aclexplode(coalesce(d.datacl, acldefault('d', d.datdba))) a), '') AS privileges
    FROM pg_database d) x)
)::text;
"""


class Plan:
    """sql: what runs (may hold a password verifier); display: the same with secrets masked, shown to
    people and stored with a request; detail: the audit record; secret: the verifier, if any."""
    def __init__(self, sql, database, display, detail, secret=None):
        self.sql, self.database, self.display, self.detail, self.secret = sql, database, display, detail, secret


class PgError(Exception):
    def __init__(self, key, status=400):
        super().__init__(key)
        self.key, self.status = key, status


def object_database_allowed(database):
    # The default postgres database can contain application objects too.
    template = database.get('template', database['protected'] and database['name'] != 'postgres')
    return not template and database.get('connectable', True)


def identifier(value, monitor_membership=False):
    reserved = (value or "").startswith("pg_") and not (monitor_membership and value in MONITOR_ROLES)
    if not NAME.fullmatch(value or "") or reserved or value in ("postgres", "public", "replication", "replicator", "rewind"):
        raise PgError("pg_bad_name")
    return '"' + value + '"'


def scram(password):
    if not 8 <= len(password) <= 128 or any(ord(c) < 32 or ord(c) == 127 for c in password):
        raise PgError("pg_bad_password")
    # PostgreSQL uses SASLprep where possible and raw UTF-8 otherwise (RFC 4013).
    mapped = ''.join(' ' if stringprep.in_table_c12(c) else c for c in password if not stringprep.in_table_b1(c))
    prepared = ucd_3_2_0.normalize('NFKC', mapped)
    prohibited = (stringprep.in_table_a1, stringprep.in_table_c12, stringprep.in_table_c21,
                  stringprep.in_table_c22, stringprep.in_table_c3, stringprep.in_table_c4,
                  stringprep.in_table_c5, stringprep.in_table_c6, stringprep.in_table_c7,
                  stringprep.in_table_c8, stringprep.in_table_c9)
    invalid = not prepared or any(test(c) for c in prepared for test in prohibited)
    if any(stringprep.in_table_d1(c) for c in prepared):
        invalid |= (any(stringprep.in_table_d2(c) for c in prepared) or
                    not (stringprep.in_table_d1(prepared[0]) and stringprep.in_table_d1(prepared[-1])))
    secret = (password if invalid else prepared).encode('utf-8')
    salt = os.urandom(16)
    salted = hashlib.pbkdf2_hmac('sha256', secret, salt, 4096)
    stored = hashlib.sha256(hmac.digest(salted, b'Client Key', 'sha256')).digest()
    server = hmac.digest(salted, b'Server Key', 'sha256')
    enc = lambda b: base64.b64encode(b).decode('ascii')
    return f"SCRAM-SHA-256$4096:{enc(salt)}${enc(stored)}:{enc(server)}"


class Manager:
    def __init__(self, cluster):
        self.cluster = cluster
        self.node = cluster.cluster_view()["leader"]
        if not self.node:
            raise PgError("pg_no_primary", 409)

    def execute(self, sql, database="postgres"):
        # SQL (including password verifiers) is stdin, not an exec argument or on-disk file.
        # A bare -d value containing '=' is interpreted as libpq connection options.
        # Quote the database inside a single-purpose conninfo string as well as for the shell.
        conninfo = "dbname='" + database.replace("\\", "\\\\").replace("'", "\\'") + "'"
        script = f"psql -X -q -A -t -w -h {q(self.cluster.cfg.node_pg_socket)} -U postgres -d {q(conninfo)} -v ON_ERROR_STOP=1"
        prefix = """SET log_statement='none';
SET log_min_error_statement='panic';
SET statement_timeout='20s';
SET lock_timeout='5s';
SET standard_conforming_strings=on;
SET search_path=pg_catalog;
DO $$ BEGIN IF pg_is_in_recovery() THEN RAISE EXCEPTION 'primary changed'; END IF; END $$;
"""
        result = self.cluster.ex.run_input(self.node, script, prefix + sql + "\n\\q\n", timeout=30)
        if not result.ok:
            # Raw server/transport errors can contain SQL or verifiers; never expose or audit them.
            raise PgError("pg_failed", 409)
        return result.out.strip()

    def catalog(self):
        try:
            return json.loads(self.execute(CATALOG))
        except (ValueError, TypeError):
            raise PgError("pg_failed", 409) from None

    def object_database(self, database, catalog=None):
        known = next((d for d in (catalog or self.catalog())["databases"] if d["name"] == database), None)
        if not known or not object_database_allowed(known):
            raise PgError("pg_protected", 403)
        return database

    def schemas(self, database, catalog=None):
        self.object_database(database, catalog)
        return self._object_json(pg_objects.SCHEMAS, database)

    def _object_json(self, sql, database):
        try:
            rows = json.loads(self.execute(sql, database))
            if not isinstance(rows, list):
                raise ValueError()
            return rows
        except (ValueError, TypeError):
            raise PgError("pg_failed", 409) from None

    def objects(self, database, kind, schema="", catalog=None, oid=None):
        self.object_database(database, catalog)
        if kind not in pg_objects.PRIVILEGES:
            raise PgError("pg_bad_operation")
        if kind != "schema" and (not schema or schema.startswith("pg_") or schema == "information_schema" or "\x00" in schema):
            raise PgError("pg_object_missing", 409)
        return self._object_json(pg_objects.catalog_sql(kind, schema, oid), database)

    def schema_owners(self, database, catalog=None):
        self.object_database(database, catalog)
        return self._object_json(pg_objects.SCHEMA_OWNERS, database)

    def role_privileges(self, role, catalog=None):
        """What `role` can do: per database (database privileges) and per schema, with where it comes from."""
        catalog = catalog or self.catalog()
        if not any(r["name"] == role for r in catalog["roles"]):
            raise PgError("pg_protected", 403)
        out = {"databases": self._object_json(pg_objects.role_database_sql(role), "postgres"), "objects": []}
        for d in catalog["databases"]:
            if not object_database_allowed(d):
                continue
            try:
                rows = self._object_json(pg_objects.role_objects_sql(role), d["name"])
                out["objects"].append({"database": d["name"], "rows": rows, "error": False})
            except PgError:
                out["objects"].append({"database": d["name"], "rows": [], "error": True})
        return out

    def _target_role(self, catalog, name, public=False):
        if public and name == "PUBLIC":
            return
        identifier(name)
        if not any(r["name"] == name and not r["protected"] for r in catalog["roles"]):
            raise PgError("pg_protected", 403)

    def plan_object(self, form, catalog):
        database, kind, schema = (form.get(k, "") for k in ("database", "kind", "schema"))
        self.object_database(database, catalog)
        if kind not in pg_objects.PRIVILEGES or form.get("mode") not in ("grant", "revoke"):
            raise PgError("pg_bad_operation")
        target = form.get("role", "")
        self._target_role(catalog, target, public=True)
        selected = form.getlist("privilege")
        if not selected or any(p not in pg_objects.PRIVILEGES[kind] for p in selected):
            raise PgError("pg_bad_privilege")
        oids = sorted(set(form.getlist("object_id")), key=lambda v: (len(v), v))
        if not oids or len(oids) > MAX_BATCH:
            raise PgError("pg_object_missing", 409)
        for oid in oids:
            if not re.fullmatch(r"[0-9]{1,10}", oid) or not 0 < int(oid) <= 4294967295:
                raise PgError("pg_object_missing", 409)
        known = {o["id"]: o for o in self.objects(database, kind, schema, catalog)}
        if any(oid not in known for oid in oids):
            raise PgError("pg_object_missing", 409)
        privileges, mode = sorted(set(selected)), form["mode"]
        objs = [known[oid] for oid in oids]
        # one transaction; each object's identity is re-checked inside it (renamed / dropped -> fail closed)
        sql = "BEGIN;\n" + "\n".join(pg_objects.change_sql(kind, schema, o["id"], o["identity"], target, mode, privileges)
                                     .removeprefix("BEGIN;\n").removesuffix("\nCOMMIT;") for o in objs) + "\nCOMMIT;"
        display = "\n".join(pg_objects.object_statement(kind, o["identity"], target, mode, privileges) for o in objs)
        detail = dict(operation="object_privileges", database=database, kind=kind, schema=objs[0]["schema"],
                      role=target, mode=mode, privileges=privileges)
        if len(objs) == 1:
            detail.update(object_id=objs[0]["id"], object=objs[0]["identity"])
        else:
            detail.update(object_ids=[o["id"] for o in objs], objects=[o["identity"] for o in objs])
        return Plan(sql, database, display, detail)

    def plan_access(self, form, catalog):
        database, role, level = form.get("database", ""), form.get("role", ""), form.get("level", "")
        self.object_database(database, catalog)
        self._target_role(catalog, role)
        if level not in pg_objects.ACCESS_LEVELS:
            raise PgError("pg_bad_operation")
        owners = {s["name"]: s["owner"] for s in self.schema_owners(database, catalog)}
        chosen = sorted(set(form.getlist("schema")))
        if not chosen or len(chosen) > MAX_BATCH or any(s not in owners for s in chosen):
            raise PgError("pg_object_missing", 409)
        creator = form.get("creator", "")
        if creator and (creator.startswith("pg_") or not any(r["name"] == creator for r in catalog["roles"])):
            raise PgError("pg_protected", 403)
        future = form.get("future") == "1"
        statements = pg_objects.access_sql(database, role, [(s, owners[s]) for s in chosen], level, future, creator or None)
        display = "\n".join(statements)
        detail = dict(operation="access", database=database, role=role, schemas=chosen, level=level,
                      future=future, creator=creator or "(schema owner)")
        return Plan("BEGIN;\n" + display + "\nCOMMIT;", database, display, detail)

    def plan(self, operation, form, catalog=None, verifier=None):
        """Validate `form` and return what would run, without running it. `verifier` replaces the
        password (an approved request carries the SCRAM verifier computed when it was filed)."""
        if operation not in OPERATIONS:
            raise PgError("pg_bad_operation")
        catalog = catalog or self.catalog()
        if operation == "object_privileges":
            return self.plan_object(form, catalog)
        if operation == "access":
            return self.plan_access(form, catalog)
        roles = {r['name']: r for r in catalog['roles']}
        databases = {d['name']: d for d in catalog['databases']}

        def role(name, monitor_membership=False):
            quoted = identifier(name, monitor_membership=monitor_membership)
            allowed_monitor = monitor_membership and name in MONITOR_ROLES
            if name not in roles or (roles[name]['protected'] and not allowed_monitor):
                raise PgError("pg_protected", 403)
            return quoted

        def password():
            if verifier is not None:
                if not VERIFIER.fullmatch(verifier):
                    raise PgError("pg_bad_password")
                return verifier
            return scram(form.get('password', ''))

        name = form.get('name', '').strip()
        detail = {'operation': operation}
        secret = None
        if operation in ('create_user', 'create_role'):
            quoted = identifier(name)
            if name in roles:
                raise PgError("pg_exists", 409)
            login = operation == 'create_user'
            secret = password() if login else None
            head = f"CREATE ROLE {quoted} {'LOGIN' if login else 'NOLOGIN'} NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS INHERIT"
            sql, display = head + (f" PASSWORD '{secret}';" if login else ";"), head + (" PASSWORD '********';" if login else ";")
            detail['name'] = name
        elif operation == 'password':
            quoted = role(name)
            if not roles[name]['login']:
                raise PgError("pg_protected", 403)
            secret = password()
            sql, display = f"ALTER ROLE {quoted} PASSWORD '{secret}';", f"ALTER ROLE {quoted} PASSWORD '********';"
            detail['name'] = name
        elif operation == 'create_database':
            quoted = identifier(name)
            owner = form.get('owner', '')
            if name in databases:
                raise PgError("pg_exists", 409)
            sql = display = f"CREATE DATABASE {quoted} OWNER {role(owner)};"
            detail.update(name=name, owner=owner)
        else:
            mode = form.get('mode')
            if mode not in ('grant', 'revoke'):
                raise PgError("pg_bad_operation")
            target = form.get('role', '')
            quoted = role(target, monitor_membership=operation == 'membership')
            detail.update(mode=mode, role=target)
            if operation == 'membership':
                member = form.get('member', '')
                member_sql = role(member)
                if target == member:
                    raise PgError("pg_bad_operation")
                sql = (f"GRANT {quoted} TO {member_sql} WITH INHERIT TRUE, SET TRUE;" if mode == 'grant'
                       else f"REVOKE {quoted} FROM {member_sql} RESTRICT;")
                detail['member'] = member
            else:
                dbname = form.get('database', '')
                db_sql = identifier(dbname)
                if dbname not in databases or databases[dbname]['protected']:
                    raise PgError("pg_protected", 403)
                selected = form.getlist('privilege')
                if not selected or any(p not in PRIVILEGES for p in selected):
                    raise PgError("pg_bad_privilege")
                privileges = sorted(set(selected))
                sql = f"{mode.upper()} {', '.join(privileges)} ON DATABASE {db_sql} {'TO' if mode == 'grant' else 'FROM'} {quoted};"
                detail.update(database=dbname, privileges=privileges)
            display = sql
        if operation != 'create_database':
            sql = 'BEGIN;\n' + sql + '\nCOMMIT;'
        return Plan(sql, "postgres", display, detail, secret)

    def run(self, plan):
        self.execute(plan.sql, plan.database)
        return plan.detail

    def change(self, operation, form, verifier=None, expect_display=None):
        """Plan and run. `expect_display`: an approved request only runs if the cluster still yields
        exactly the SQL the approver saw."""
        plan = self.plan(operation, form, verifier=verifier)
        if expect_display is not None and plan.display != expect_display:
            raise PgError("pg_changed", 409)
        return self.run(plan)
