"""Database-local PostgreSQL privilege catalogs and safe, OID-targeted changes."""

PRIVILEGES = {
    "schema": ("USAGE", "CREATE"),
    "table": ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER", "MAINTAIN"),
    "sequence": ("USAGE", "SELECT", "UPDATE"),
    "function": ("EXECUTE",),
    "procedure": ("EXECUTE",),
}
SCHEMAS = """SELECT coalesce(json_agg(nspname ORDER BY nspname), '[]')::text
FROM pg_namespace WHERE nspname !~ '^pg_' AND nspname <> 'information_schema';"""


def literal(value):
    """SQL strings under standard_conforming_strings=on, including DO bodies."""
    return "'" + value.replace("'", "''") + "'"


def quoted(value):
    return '"' + value.replace('"', '""') + '"'


def source(kind, schema="", oid=None):
    """Only the allowlisted kind selects SQL structure; names remain literals."""
    if kind == "schema":
        relation, alias, name, owner, acl, default = "pg_namespace", "o", "nspname", "nspowner", "nspacl", "n"
        namespace, join, condition = "o.nspname", "", "TRUE"
        identity, label = "quote_ident(o.nspname)", "o.nspname"
    elif kind in ("table", "sequence"):
        relation, alias, name, owner, acl = "pg_class", "o", "relname", "relowner", "relacl"
        default = "s" if kind == "sequence" else "r"
        namespace, join = "n.nspname", "JOIN pg_namespace n ON n.oid=o.relnamespace"
        condition = "o.relkind='S'" if kind == "sequence" else "o.relkind IN ('r','p','v','m','f')"
        identity = "format('%I.%I', n.nspname, o.relname)"
        label = "o.relname"
    else:
        relation, alias, name, owner, acl, default = "pg_proc", "o", "proname", "proowner", "proacl", "f"
        namespace, join = "n.nspname", "JOIN pg_namespace n ON n.oid=o.pronamespace"
        condition = "o.prokind='p'" if kind == "procedure" else "o.prokind IN ('f','w','a')"
        identity = "format('%I.%I(%s)', n.nspname, o.proname, pg_get_function_identity_arguments(o.oid))"
        label = "o.proname || '(' || pg_get_function_identity_arguments(o.oid) || ')'"
    where = f"{namespace} !~ '^pg_' AND {namespace} <> 'information_schema' AND {condition}"
    if kind != "schema":
        where += f" AND {namespace}={literal(schema)}"
    if oid is not None:
        where += f" AND o.oid={int(oid)}"
    from_sql = f"FROM {relation} {alias} {join} WHERE {where}"
    return dict(name=f"o.{name}", owner=f"o.{owner}", acl=f"o.{acl}", default=default,
                namespace=namespace, identity=identity, label=label, from_sql=from_sql)


def catalog_sql(kind, schema="", oid=None):
    s = source(kind, schema, oid)
    return f"""SELECT coalesce(json_agg(x ORDER BY name, id), '[]')::text FROM (
SELECT o.oid::text AS id, {s['label']} AS name, {s['namespace']} AS schema,
  pg_get_userbyid({s['owner']}) AS owner, {s['identity']} AS identity,
  coalesce((SELECT string_agg(
    CASE WHEN a.grantee=0 THEN 'PUBLIC' ELSE pg_get_userbyid(a.grantee) END || ': ' || a.privilege_type ||
    CASE WHEN a.is_grantable THEN ' (GRANT OPTION)' ELSE '' END,
    E'\\n' ORDER BY a.grantee, a.privilege_type)
    FROM aclexplode(coalesce({s['acl']}, acldefault('{s['default']}', {s['owner']}))) a), '') AS privileges
{s['from_sql']}) x;"""


def change_sql(kind, schema, oid, identity, role, mode, privileges):
    s = source(kind, schema, oid)
    target_role = "PUBLIC" if role == "PUBLIC" else quoted(role)
    start = f"{mode.upper()} {', '.join(privileges)} ON {kind.upper()} "
    end = f" {'TO' if mode == 'grant' else 'FROM'} {target_role}" + (" RESTRICT" if mode == "revoke" else "")
    # Recheck identity in the transaction so a renamed/dropped selection fails closed.
    body = f"""DECLARE target text;
BEGIN
  SELECT {s['identity']} INTO target {s['from_sql']};
  IF target IS NULL OR target <> {literal(identity)} THEN
    RAISE EXCEPTION 'object changed';
  END IF;
  EXECUTE {literal(start)} || target || {literal(end)};
END;"""
    return "BEGIN;\nDO " + literal(body) + ";\nCOMMIT;"


# ── schema access presets (role-centred) ───────────────────────────────

SCHEMA_OWNERS = """SELECT coalesce(json_agg(json_build_object('name', nspname, 'owner', pg_get_userbyid(nspowner))
  ORDER BY nspname), '[]')::text
FROM pg_namespace WHERE nspname !~ '^pg_' AND nspname <> 'information_schema';"""

ACCESS_LEVELS = {
    # level: (table privileges, sequence privileges)
    "readonly": (("SELECT",), ("SELECT",)),
    "readwrite": (("SELECT", "INSERT", "UPDATE", "DELETE"), ("USAGE", "SELECT")),
    "revoke": ((), ()),
}


def access_sql(database, role, schemas, level, future, creator=None):
    """Statements for one role on whole schemas. `schemas` is [(name, owner)]; `creator` None means each
    schema's owner creates the future objects. Returns the list of statements, in execution order."""
    tables, sequences = ACCESS_LEVELS[level]
    r = quoted(role)
    out = [] if level == "revoke" else [f"GRANT CONNECT ON DATABASE {quoted(database)} TO {r};"]
    for name, owner in schemas:
        s = quoted(name)
        maker = creator or owner
        defaults = future and maker != role
        if level == "revoke":
            out += [f"REVOKE ALL ON ALL TABLES IN SCHEMA {s} FROM {r};",
                    f"REVOKE ALL ON ALL SEQUENCES IN SCHEMA {s} FROM {r};",
                    f"REVOKE ALL ON SCHEMA {s} FROM {r};"]
            if defaults:
                out += [f"ALTER DEFAULT PRIVILEGES FOR ROLE {quoted(maker)} IN SCHEMA {s} REVOKE ALL ON TABLES FROM {r};",
                        f"ALTER DEFAULT PRIVILEGES FOR ROLE {quoted(maker)} IN SCHEMA {s} REVOKE ALL ON SEQUENCES FROM {r};"]
            continue
        out += [f"GRANT USAGE ON SCHEMA {s} TO {r};",
                f"GRANT {', '.join(tables)} ON ALL TABLES IN SCHEMA {s} TO {r};",
                f"GRANT {', '.join(sequences)} ON ALL SEQUENCES IN SCHEMA {s} TO {r};"]
        if defaults:
            out += [f"ALTER DEFAULT PRIVILEGES FOR ROLE {quoted(maker)} IN SCHEMA {s} GRANT {', '.join(tables)} ON TABLES TO {r};",
                    f"ALTER DEFAULT PRIVILEGES FOR ROLE {quoted(maker)} IN SCHEMA {s} GRANT {', '.join(sequences)} ON SEQUENCES TO {r};"]
    return out


def object_statement(kind, identity, role, mode, privileges):
    """The effective statement of one object change, as shown to people (the run re-checks identity)."""
    target_role = "PUBLIC" if role == "PUBLIC" else quoted(role)
    return (f"{mode.upper()} {', '.join(privileges)} ON {kind.upper()} {identity} "
            f"{'TO' if mode == 'grant' else 'FROM'} {target_role}{' RESTRICT' if mode == 'revoke' else ''};")


# ── what one role can do (directly, inherited, PUBLIC, defaults) ───────

def role_database_sql(role):
    return f"""WITH me AS (SELECT oid FROM pg_roles WHERE rolname = {literal(role)}),
g AS (SELECT p.oid, p.rolname::text AS name FROM pg_roles p, me WHERE pg_has_role(me.oid, p.oid, 'USAGE')
      UNION ALL SELECT 0, 'PUBLIC')
SELECT coalesce(json_agg(x ORDER BY x.database, x.via), '[]')::text FROM (
  SELECT d.datname::text AS database, g.name AS via,
    string_agg(a.privilege_type, ', ' ORDER BY a.privilege_type) AS privileges,
    bool_or(d.datdba = g.oid) AS owner
  FROM pg_database d CROSS JOIN LATERAL aclexplode(coalesce(d.datacl, acldefault('d', d.datdba))) a
  JOIN g ON g.oid = a.grantee WHERE NOT d.datistemplate GROUP BY d.datname, g.name) x;"""


def role_objects_sql(role):
    """Per schema: schema privileges, ownership, table / sequence privileges as `PRIV n/total`, default privileges."""
    return f"""WITH me AS (SELECT oid FROM pg_roles WHERE rolname = {literal(role)}),
g AS (SELECT p.oid, p.rolname::text AS name FROM pg_roles p, me WHERE pg_has_role(me.oid, p.oid, 'USAGE')
      UNION ALL SELECT 0, 'PUBLIC'),
ns AS (SELECT oid, nspname::text AS nspname, nspowner, nspacl FROM pg_namespace
       WHERE nspname !~ '^pg_' AND nspname <> 'information_schema'),
rel AS (SELECT c.oid, c.relnamespace, c.relowner, c.relacl,
          CASE WHEN c.relkind = 'S' THEN 'sequences' ELSE 'tables' END AS scope,
          CASE WHEN c.relkind = 'S' THEN 's' ELSE 'r' END AS dflt
        FROM pg_class c JOIN ns n ON n.oid = c.relnamespace WHERE c.relkind IN ('r','p','v','m','f','S')),
tot AS (SELECT relnamespace, scope, count(*) AS n FROM rel GROUP BY 1, 2),
relp AS (SELECT r.relnamespace, r.scope, g.name AS via, a.privilege_type AS priv, count(*) AS n
         FROM rel r CROSS JOIN LATERAL aclexplode(coalesce(r.relacl, acldefault(r.dflt::"char", r.relowner))) a
         JOIN g ON g.oid = a.grantee GROUP BY 1, 2, 3, 4),
rows AS (
  SELECT n.nspname AS schema, 'schema' AS scope, g.name AS via,
    string_agg(a.privilege_type, ', ' ORDER BY a.privilege_type) AS privileges
  FROM ns n CROSS JOIN LATERAL aclexplode(coalesce(n.nspacl, acldefault('n', n.nspowner))) a
  JOIN g ON g.oid = a.grantee GROUP BY n.nspname, g.name
  UNION ALL
  SELECT n.nspname, 'owner', g.name, 'OWNER' FROM ns n JOIN g ON g.oid = n.nspowner
  UNION ALL
  SELECT n.nspname, p.scope, p.via, string_agg(p.priv || ' ' || p.n || '/' || t.n, ', ' ORDER BY p.priv)
  FROM relp p JOIN tot t USING (relnamespace, scope) JOIN ns n ON n.oid = p.relnamespace
  GROUP BY n.nspname, p.scope, p.via
  UNION ALL
  SELECT coalesce(n.nspname::text, '*'),
    CASE d.defaclobjtype WHEN 'r' THEN 'default_tables' WHEN 'S' THEN 'default_sequences'
      WHEN 'f' THEN 'default_functions' WHEN 'T' THEN 'default_types' ELSE 'default_schemas' END,
    g.name, pg_get_userbyid(d.defaclrole) || ' → ' || string_agg(a.privilege_type, ', ' ORDER BY a.privilege_type)
  FROM pg_default_acl d LEFT JOIN pg_namespace n ON n.oid = d.defaclnamespace
  CROSS JOIN LATERAL aclexplode(d.defaclacl) a JOIN g ON g.oid = a.grantee
  GROUP BY n.nspname, d.defaclobjtype, g.name, d.defaclrole)
SELECT coalesce(json_agg(x ORDER BY x.schema, x.scope, x.via), '[]')::text FROM rows x;"""


def grantees(privileges):
    """'a: SELECT\\na: INSERT\\nPUBLIC: USAGE' -> [('a', ['INSERT', 'SELECT']), ('PUBLIC', ['USAGE'])]."""
    out = {}
    for line in (privileges or "").splitlines():
        who, _, what = line.partition(": ")
        if what:
            out.setdefault(who, []).append(what)
    return [(k, sorted(v)) for k, v in out.items()]
