"""Real PostgreSQL 18 grants, using an explicitly supplied disposable container."""
import json
import os
import subprocess
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from werkzeug.datastructures import MultiDict
from app import pg_admin, pg_objects
from app.executors import ExecResult


class DockerInput:
    def run_input(self, node, script, payload, timeout):
        result = subprocess.run(['docker', 'exec', '-i', '-u', 'postgres', node, 'sh', '-c', script], input=payload, text=True, capture_output=True, timeout=timeout)
        return ExecResult(result.returncode, result.stdout + result.stderr)


class PostgreSQLObjects(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        container = os.environ['PITR_PG_TEST_CONTAINER']
        cls.manager = pg_admin.Manager(SimpleNamespace(cfg=SimpleNamespace(node_pg_socket='/var/run/postgresql'), ex=DockerInput(), cluster_view=lambda: {'leader': container}))
        version = int(cls.manager.execute('SHOW server_version_num;'))
        if not 180000 <= version < 190000:
            raise RuntimeError('This suite requires PostgreSQL 18')
        token = uuid4().hex[:10]
        cls.database, cls.role = 'pitr_it_' + token + "='資料'", 'pitr_it_' + token
        cls.manager.execute('CREATE ROLE ' + pg_objects.quoted(cls.role) + ' NOLOGIN;')
        cls.addClassCleanup(cls.manager.execute, 'DROP ROLE IF EXISTS ' + pg_objects.quoted(cls.role) + ';')
        cls.manager.execute('CREATE DATABASE ' + pg_objects.quoted(cls.database) + ';')
        cls.addClassCleanup(cls.manager.execute, 'DROP DATABASE IF EXISTS ' + pg_objects.quoted(cls.database) + ' WITH (FORCE);')
        cls.manager.execute('''CREATE SCHEMA work;
CREATE TABLE work.items (id integer);
CREATE SEQUENCE work.items_seq;
CREATE FUNCTION work.convert(integer) RETURNS integer LANGUAGE sql AS 'SELECT $1';
CREATE FUNCTION work.convert(text) RETURNS text LANGUAGE sql AS 'SELECT $1';
CREATE PROCEDURE work.rotate(IN value text) LANGUAGE sql AS 'SELECT value';
REVOKE EXECUTE ON ALL ROUTINES IN SCHEMA work FROM PUBLIC;
CREATE SCHEMA "Odd.Schema";
CREATE TYPE "Odd.Schema"."Odd Type" AS ENUM ('ok');
CREATE FUNCTION work.convert("Odd.Schema"."Odd Type") RETURNS text LANGUAGE sql AS 'SELECT $1::text';
REVOKE EXECUTE ON FUNCTION work.convert("Odd.Schema"."Odd Type") FROM PUBLIC;
CREATE TABLE work."a""b; SELECT 1" (id integer);''', cls.database)

    def objects(self, kind, schema='work'):
        return self.manager.objects(self.database, kind, schema)

    def change(self, kind, obj, privilege, mode='grant', role=None):
        return self.manager.change('object_privileges', MultiDict(dict(database=self.database, kind=kind, schema=obj['schema'], object_id=str(obj['id']), role=role or self.role, mode=mode, privilege=[privilege])))

    def effective(self, kind, obj, privilege, role=None):
        check = {'schema': 'schema', 'table': 'table', 'sequence': 'sequence', 'function': 'function', 'procedure': 'function'}[kind]
        return self.manager.execute(f"SELECT has_{check}_privilege({pg_objects.literal(role or self.role)}, {int(obj['id'])}, {pg_objects.literal(privilege)});", self.database) == 't'

    def test_grant_and_revoke_every_supported_privilege(self):
        for kind, privileges in pg_objects.PRIVILEGES.items():
            obj = next(o for o in self.objects(kind) if (o['name'] == 'work' if kind == 'schema' else o['name'] == 'items' if kind == 'table' else True))
            for privilege in privileges:
                with self.subTest(kind=kind, privilege=privilege):
                    self.change(kind, obj, privilege, 'revoke')
                    self.assertFalse(self.effective(kind, obj, privilege))
                    self.change(kind, obj, privilege)
                    self.assertTrue(self.effective(kind, obj, privilege))
                    self.change(kind, obj, privilege, 'revoke')
                    self.assertFalse(self.effective(kind, obj, privilege))

    def test_overloads_and_quoted_user_types_are_independent(self):
        objects = self.objects('function')
        self.assertEqual(len(objects), 3)
        for obj in objects:
            self.change('function', obj, 'EXECUTE', 'revoke')
        for obj in objects:
            self.change('function', obj, 'EXECUTE')
            for other in objects:
                self.assertEqual(self.effective('function', other, 'EXECUTE'), obj['id'] == other['id'])
            self.change('function', obj, 'EXECUTE', 'revoke')

    def test_quoted_names_and_public_grants(self):
        obj = next(o for o in self.objects('table') if o['name'] != 'items')
        self.change('table', obj, 'SELECT', role='PUBLIC')
        self.assertTrue(self.effective('table', obj, 'SELECT'))
        self.change('table', obj, 'SELECT', 'revoke', role='PUBLIC')
        self.assertFalse(self.effective('table', obj, 'SELECT'))

    def test_changed_identity_or_missing_object_is_not_granted(self):
        self.manager.execute('CREATE TABLE work.transient (id integer);', self.database)
        obj = next(o for o in self.objects('table') if o['name'] == 'transient')
        self.manager.execute('ALTER TABLE work.transient RENAME TO renamed;', self.database)
        sql = pg_objects.change_sql('table', 'work', obj['id'], obj['identity'], self.role, 'grant', ['SELECT'])
        with self.assertRaises(pg_admin.PgError):
            self.manager.execute(sql, self.database)
        self.assertFalse(self.effective('table', obj, 'SELECT'))
        self.manager.execute('DROP TABLE work.renamed;', self.database)
        with self.assertRaises(pg_admin.PgError) as error:
            self.change('table', obj, 'SELECT')
        self.assertEqual(error.exception.key, 'pg_object_missing')

    def test_system_schemas_and_databases_are_excluded(self):
        self.assertNotIn('pg_catalog', self.manager.schemas(self.database))
        self.assertNotIn('information_schema', self.manager.schemas(self.database))
        self.assertIn('public', self.manager.schemas('postgres'))
        for database, schema in ((self.database, 'pg_catalog'), ('template1', 'public')):
            with self.assertRaises(pg_admin.PgError):
                self.manager.objects(database, 'table', schema)


    def access(self, level, schemas=('work',), future='1', creator=''):
        return self.manager.change('access', MultiDict([('database', self.database), ('role', self.role), ('level', level),
                                                        ('future', future), ('creator', creator)] + [('schema', s) for s in schemas]))

    def can(self, sql_check):
        return self.manager.execute(f"SELECT {sql_check};", self.database) == 't'

    def test_schema_access_presets_cover_existing_and_future_tables(self):
        role = pg_objects.literal(self.role)
        self.access('readonly')
        self.assertTrue(self.can(f"has_database_privilege({role}, current_database(), 'CONNECT')"))
        self.assertTrue(self.can(f"has_schema_privilege({role}, 'work', 'USAGE')"))
        self.assertTrue(self.can(f"has_table_privilege({role}, 'work.items', 'SELECT')"))
        self.assertFalse(self.can(f"has_table_privilege({role}, 'work.items', 'INSERT')"))
        # created later by the schema owner (postgres here): covered by the default privileges
        self.manager.execute('CREATE TABLE work.later (id integer);', self.database)
        self.addCleanup(self.manager.execute, 'DROP TABLE IF EXISTS work.later;', self.database)
        self.assertTrue(self.can(f"has_table_privilege({role}, 'work.later', 'SELECT')"))
        self.access('readwrite')
        self.assertTrue(self.can(f"has_table_privilege({role}, 'work.later', 'INSERT')"))
        self.assertTrue(self.can(f"has_sequence_privilege({role}, 'work.items_seq', 'USAGE')"))
        privileges = self.manager.role_privileges(self.role)
        mine = next(d for d in privileges['objects'] if d['database'] == self.database)
        scopes = {(r['schema'], r['scope']) for r in mine['rows'] if r['via'] == self.role}
        self.assertTrue({('work', 'schema'), ('work', 'tables'), ('work', 'default_tables')} <= scopes)
        tables = next(r for r in mine['rows'] if r['via'] == self.role and r['scope'] == 'tables' and r['schema'] == 'work')
        self.assertIn('SELECT 3/3', tables['privileges'])
        self.assertTrue(any(d['database'] == self.database and d['via'] == self.role for d in privileges['databases']))
        self.access('revoke')
        self.assertFalse(self.can(f"has_schema_privilege({role}, 'work', 'USAGE')"))
        self.assertFalse(self.can(f"has_table_privilege({role}, 'work.later', 'SELECT')"))
        self.manager.execute('CREATE TABLE work.after_revoke (id integer);', self.database)
        self.addCleanup(self.manager.execute, 'DROP TABLE IF EXISTS work.after_revoke;', self.database)
        self.assertFalse(self.can(f"has_table_privilege({role}, 'work.after_revoke', 'SELECT')"))

    def test_batch_grant_is_one_transaction(self):
        tables = self.objects('table')
        self.assertGreaterEqual(len(tables), 2)
        form = MultiDict([('database', self.database), ('kind', 'table'), ('schema', 'work'), ('role', self.role),
                          ('mode', 'grant'), ('privilege', 'TRUNCATE')] + [('object_id', str(o['id'])) for o in tables])
        detail = self.manager.change('object_privileges', form)
        self.assertEqual(len(detail['objects']), len(tables))
        self.assertTrue(all(self.effective('table', o, 'TRUNCATE') for o in tables))
        form.setlist('mode', ['revoke'])
        self.manager.change('object_privileges', form)
        self.assertFalse(any(self.effective('table', o, 'TRUNCATE') for o in tables))
        # one renamed object makes the whole batch fail: nothing is granted
        self.manager.execute('CREATE TABLE work.batch_victim (id integer);', self.database)
        self.addCleanup(self.manager.execute, 'DROP TABLE IF EXISTS work.batch_victim, work.batch_renamed;', self.database)
        tables = self.objects('table')
        plan = self.manager.plan('object_privileges', MultiDict(
            [('database', self.database), ('kind', 'table'), ('schema', 'work'), ('role', self.role), ('mode', 'grant'),
             ('privilege', 'TRUNCATE')] + [('object_id', str(o['id'])) for o in tables]))
        self.manager.execute('ALTER TABLE work.batch_victim RENAME TO batch_renamed;', self.database)
        with self.assertRaises(pg_admin.PgError):
            self.manager.run(plan)
        self.assertFalse(any(self.effective('table', o, 'TRUNCATE') for o in tables))

    def test_inherited_privileges_are_reported_with_their_source(self):
        parent = self.role + '_p'
        self.manager.execute(f'CREATE ROLE {pg_objects.quoted(parent)} NOLOGIN; GRANT {pg_objects.quoted(parent)} TO {pg_objects.quoted(self.role)};')
        self.addCleanup(self.manager.execute, f'DROP OWNED BY {pg_objects.quoted(parent)}; DROP ROLE IF EXISTS {pg_objects.quoted(parent)};', self.database)
        self.manager.execute(f'GRANT USAGE ON SCHEMA "Odd.Schema" TO {pg_objects.quoted(parent)};', self.database)
        rows = next(d for d in self.manager.role_privileges(self.role)['objects'] if d['database'] == self.database)['rows']
        self.assertIn(dict(schema='Odd.Schema', scope='schema', via=parent, privileges='USAGE'), rows)


if __name__ == '__main__':
    unittest.main()
