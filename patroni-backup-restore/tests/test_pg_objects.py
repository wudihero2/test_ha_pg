"""Object privilege boundaries, routing, preservation of user input and scope."""
import json
import shlex
import unittest
from types import SimpleNamespace
from unittest.mock import Mock

from werkzeug.datastructures import MultiDict

from app import pg_admin, pg_objects, store
from app.executors import ExecResult
from test_pg_admin import CATALOG
from ui_fixture import OBJECTS, UiFixture


class ObjectManagerTests(unittest.TestCase):
    def setUp(self):
        self.ex = Mock()
        self.ex.run_input.return_value = ExecResult(0, '[]')
        cluster = SimpleNamespace(cfg=SimpleNamespace(node_pg_socket='/tmp'), ex=self.ex, cluster_view=lambda: {'leader': 'primary'})
        self.manager = pg_admin.Manager(cluster)
        self.manager.catalog = Mock(return_value=CATALOG)

    def form(self, **changes):
        return MultiDict(dict(database='app_db', kind='table', schema='public', object_id='101', role='app_user', mode='grant', privilege=['SELECT']) | changes)

    def test_every_kind_supports_only_its_own_privileges(self):
        for kind, privileges in pg_objects.PRIVILEGES.items():
            self.ex.run_input.return_value = ExecResult(0, json.dumps(OBJECTS[kind]))
            for mode in ('grant', 'revoke'):
                detail = self.manager.change('object_privileges', self.form(kind=kind, object_id=OBJECTS[kind][0]['id'], mode=mode, privilege=list(privileges)))
                self.assertEqual(detail['kind'], kind)
                self.assertEqual(detail['privileges'], sorted(privileges))
                self.assertEqual(detail['object'], OBJECTS[kind][0]['identity'])
                self.assertIn('BEGIN;', self.ex.run_input.call_args.args[2])
                self.assertIn('object changed', self.ex.run_input.call_args.args[2])
            with self.assertRaises(pg_admin.PgError):
                self.manager.change('object_privileges', self.form(kind=kind, privilege=['SUPERUSER']))

    def test_forged_targets_and_system_objects_never_reach_mutation(self):
        bad = [dict(database='template1'), dict(database='missing'), dict(kind='table; DROP ROLE app_user'),
               dict(schema='pg_catalog'), dict(schema='information_schema'), dict(schema='pg_temp_1'),
               dict(object_id='1; SELECT 1'), dict(object_id='0'), dict(object_id='4294967296'),
               dict(role='postgres'), dict(role='powerful'), dict(role='pg_monitor'),
               dict(role='missing'), dict(role='app_user"; DROP ROLE x'), dict(mode='drop'),
               dict(privilege=[]), dict(privilege=['EXECUTE']), dict(privilege=['SELECT;DROP TABLE x'])]
        for changes in bad:
            with self.subTest(changes=changes), self.assertRaises(pg_admin.PgError):
                self.manager.change('object_privileges', self.form(**changes))
        self.assertFalse(any('EXECUTE ' in call.args[2] for call in self.ex.run_input.call_args_list))

    def test_missing_object_and_public_recipient(self):
        with self.assertRaises(pg_admin.PgError) as error:
            self.manager.change('object_privileges', self.form())
        self.assertEqual(error.exception.key, 'pg_object_missing')
        self.ex.run_input.return_value = ExecResult(0, json.dumps(OBJECTS['function']))
        detail = self.manager.change('object_privileges', self.form(kind='function', object_id=OBJECTS['function'][0]['id'], role='PUBLIC', privilege=['EXECUTE']))
        self.assertEqual(detail['role'], 'PUBLIC')
        self.assertIn('TO PUBLIC', self.ex.run_input.call_args.args[2])

    def test_database_is_one_libpq_value_and_sql_stays_in_stdin(self):
        name = "odd db='quote'\\path"
        self.manager.execute('SELECT 1;', name)
        script = self.ex.run_input.call_args.args[1]
        argv = shlex.split(script)
        self.assertEqual(argv[argv.index('-d') + 1], "dbname='odd db=\\'quote\\'\\\\path'")
        self.assertNotIn('SELECT', script)
        self.assertIn('SET search_path=pg_catalog;', self.ex.run_input.call_args.args[2])
        self.assertEqual(self.manager.schemas('postgres'), [])
        self.assertFalse(pg_admin.object_database_allowed(dict(name='template1', protected=True, template=True)))
        self.assertFalse(pg_admin.object_database_allowed(dict(name='closed', protected=False, connectable=False)))

    def test_schema_is_quoted_and_not_psql_or_plpgsql_source(self):
        schema = "a'$pitr$; END; --"
        sql = pg_objects.change_sql('table', schema, 101, '"odd"."table"', 'app_user', 'grant', ['SELECT'])
        self.assertIn("n.nspname=''a''''$pitr$; END; --''", sql)
        self.assertTrue(sql.startswith("BEGIN;\nDO '"))
        self.assertNotIn('DO $pitr$', sql)


class ObjectRouteTests(unittest.TestCase):
    def setUp(self):
        self.fixture = UiFixture()
        self.addCleanup(self.fixture.close)
        self.client = self.fixture.client()

    def post(self, **fields):
        data = dict(csrf='ui-csrf', cluster='one', database='app_db', kind='table', schema='public', object_id='101', role='app_user', mode='grant', privilege=['SELECT'])
        data.update(fields)
        return self.client.post('/postgres/object_privileges?view=objects&f_name=items&sort=owner&dir=desc', data=data)

    def test_all_kinds_render_and_have_a_dialog_not_inline_forms(self):
        for kind, privileges in pg_objects.PRIVILEGES.items():
            response = self.client.get('/postgres?view=objects&database=app_db&kind=' + kind)
            self.assertEqual(response.status_code, 200, kind)
            self.assertIn('data-pg-object-id=', response.text)
            self.assertIn('data-bs-target="#pg-object-privileges"', response.text)
            for privilege in privileges:
                self.assertIn('name="privilege" value="' + privilege + '"', response.text)
        self.assertEqual(self.client.get('/postgres/schemas?database=app_db').json, {'schemas': ['public', 'other'], 'owners': {'public': 'app_role', 'other': 'app_user'}})

    def test_errors_reopen_correct_dialog_and_preserve_input(self):
        self.fixture.manager.change.side_effect = pg_admin.PgError('pg_failed', 409)
        response = self.post(mode='revoke')
        self.assertEqual(response.status_code, 409)
        self.assertRegex(response.text, r'id="pg-object-privileges"[^>]*data-open-dialog')
        for expected in ('value="app_user" selected', 'value="revoke" selected', 'value="SELECT" checked', 'name="object_id" value="101"'):
            self.assertIn(expected, response.text)
        self.assertIn('f_name=items', response.text)

    def test_success_audit_and_list_filters_are_preserved(self):
        response = self.post()
        self.assertEqual(response.status_code, 302)
        for parameter in ('view=objects', 'database=app_db', 'schema=public', 'kind=table', 'f_name=items', 'sort=owner', 'dir=desc'):
            self.assertIn(parameter, response.location)
        with store.conn() as connection:
            row = connection.execute("SELECT detail FROM audit_log WHERE action='pg_object_privileges'").fetchone()
        self.assertEqual(json.loads(row['detail']), self.fixture.manager.change.return_value)

    def test_admin_csrf_cluster_and_restore_checks_cover_new_routes(self):
        self.assertEqual(self.post(csrf='bad').status_code, 400)
        self.assertEqual(self.post(cluster='other').status_code, 400)
        viewer = self.fixture.client('testuser')
        for path in ('/postgres?view=objects', '/postgres/schemas?database=app_db'):
            self.assertEqual(viewer.get(path).status_code, 403)
        self.assertEqual(viewer.post('/postgres/object_privileges', data={'csrf': 'ui-csrf'}).status_code, 403)
        store.create_job('one', 'admin', 'latest', '', '', 'primary', True, [])
        self.assertEqual(self.post().status_code, 409)
        self.fixture.manager.change.assert_not_called()


if __name__ == '__main__':
    unittest.main()
