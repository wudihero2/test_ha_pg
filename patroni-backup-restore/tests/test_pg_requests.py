"""Schema access presets, batch object grants, plans/previews and the request -> approval workflow."""
import json
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from werkzeug.datastructures import MultiDict

from app import auth, pg_admin, pg_objects, store
from app.config import Config
from app.executors import ExecResult
from app.web import create_app
from test_pg_admin import CATALOG
from ui_fixture import OBJECTS

DATABASES = CATALOG['databases'] + [dict(name='other_db', owner='app_role', encoding='UTF8', privileges='', protected=False)]
OWNERS = [dict(name='public', owner='app_role'), dict(name='sales', owner='migrator'), dict(name='odd"name', owner='app_role')]


class AccessSqlTests(unittest.TestCase):
    def test_readonly_with_future_objects_for_each_schema_owner(self):
        sql = pg_objects.access_sql('app_db', 'report', [('public', 'app_role'), ('sales', 'migrator')], 'readonly', True)
        self.assertEqual(sql[0], 'GRANT CONNECT ON DATABASE "app_db" TO "report";')
        self.assertIn('GRANT USAGE ON SCHEMA "sales" TO "report";', sql)
        self.assertIn('GRANT SELECT ON ALL TABLES IN SCHEMA "sales" TO "report";', sql)
        self.assertIn('ALTER DEFAULT PRIVILEGES FOR ROLE "migrator" IN SCHEMA "sales" GRANT SELECT ON TABLES TO "report";', sql)
        self.assertIn('ALTER DEFAULT PRIVILEGES FOR ROLE "app_role" IN SCHEMA "public" GRANT SELECT ON SEQUENCES TO "report";', sql)
        self.assertFalse(any('INSERT' in s for s in sql))

    def test_readwrite_explicit_creator_and_no_defaults(self):
        sql = pg_objects.access_sql('app_db', 'app', [('public', 'app_role')], 'readwrite', True, 'deployer')
        self.assertIn('GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA "public" TO "app";', sql)
        self.assertIn('GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA "public" TO "app";', sql)
        self.assertIn('ALTER DEFAULT PRIVILEGES FOR ROLE "deployer" IN SCHEMA "public" GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO "app";', sql)
        self.assertFalse(any('DEFAULT' in s for s in pg_objects.access_sql('app_db', 'app', [('public', 'x')], 'readwrite', False)))
        # the creator granting to itself is meaningless: skipped
        self.assertFalse(any('DEFAULT' in s for s in pg_objects.access_sql('app_db', 'app', [('public', 'app')], 'readonly', True)))

    def test_revoke_keeps_connect_and_quotes_names(self):
        sql = pg_objects.access_sql('app_db', 'app', [('odd"name', 'o"wner')], 'revoke', True)
        self.assertFalse(any('CONNECT' in s for s in sql))
        self.assertIn('REVOKE ALL ON SCHEMA "odd""name" FROM "app";', sql)
        self.assertIn('ALTER DEFAULT PRIVILEGES FOR ROLE "o""wner" IN SCHEMA "odd""name" REVOKE ALL ON TABLES FROM "app";', sql)

    def test_grantees_grouping(self):
        self.assertEqual(pg_objects.grantees('a: SELECT\na: INSERT\nPUBLIC: USAGE\nb: SELECT (GRANT OPTION)'),
                         [('a', ['INSERT', 'SELECT']), ('PUBLIC', ['USAGE']), ('b', ['SELECT (GRANT OPTION)'])])
        self.assertEqual(pg_objects.grantees(''), [])


class PlanTests(unittest.TestCase):
    def setUp(self):
        self.ex = Mock()
        self.objects = OBJECTS['table'] + [dict(OBJECTS['table'][0], id='201', name='orders', identity='public.orders')]

        def run(node, script, payload, timeout):
            if "'roles'," in payload:
                return ExecResult(0, json.dumps(dict(CATALOG, databases=DATABASES)))
            if "'owner', pg_get_userbyid(nspowner)" in payload:
                return ExecResult(0, json.dumps(OWNERS))
            if 'json_agg(x ORDER BY name, id)' in payload:
                return ExecResult(0, json.dumps(self.objects))
            return ExecResult(0, '')
        self.ex.run_input.side_effect = run
        cluster = SimpleNamespace(cfg=SimpleNamespace(node_pg_socket='/tmp'), ex=self.ex, cluster_view=lambda: {'leader': 'primary'})
        self.manager = pg_admin.Manager(cluster)

    def access(self, **fields):
        return MultiDict(dict(database='app_db', role='app_user', level='readonly', future='1', schema=['sales', 'public']) | fields)

    def test_access_plan_runs_in_the_chosen_database_in_one_transaction(self):
        plan = self.manager.plan('access', self.access())
        self.assertEqual(plan.database, 'app_db')
        self.assertTrue(plan.sql.startswith('BEGIN;\n') and plan.sql.endswith('\nCOMMIT;'))
        self.assertIn('FOR ROLE "migrator" IN SCHEMA "sales"', plan.display)
        self.assertEqual(plan.detail['schemas'], ['public', 'sales'])
        self.manager.change('access', self.access())
        argv = __import__('shlex').split(self.ex.run_input.call_args.args[1])
        self.assertEqual(argv[argv.index('-d') + 1], "dbname='app_db'")

    def test_access_plan_rejects_forged_input(self):
        for fields in (dict(role='postgres'), dict(role='pg_monitor'), dict(role='x"; DROP'), dict(level='superuser'),
                       dict(schema=['missing']), dict(schema=[]), dict(database='template1'), dict(database='postgres_x'),
                       dict(creator='pg_read_server_files'), dict(creator='nobody')):
            with self.subTest(fields=fields), self.assertRaises(pg_admin.PgError):
                self.manager.plan('access', self.access(**fields))

    def test_batch_object_plan_is_one_transaction_with_identity_checks(self):
        form = MultiDict([('database', 'app_db'), ('kind', 'table'), ('schema', 'public'), ('object_id', '201'),
                          ('object_id', '101'), ('role', 'app_user'), ('mode', 'grant'), ('privilege', 'SELECT')])
        plan = self.manager.plan('object_privileges', form)
        self.assertEqual(plan.sql.count('BEGIN;'), 1)
        self.assertEqual(plan.sql.count('object changed'), 2)
        self.assertEqual(plan.display.splitlines(), ['GRANT SELECT ON TABLE public.items TO "app_user";',
                                                     'GRANT SELECT ON TABLE public.orders TO "app_user";'])
        self.assertEqual(plan.detail['objects'], ['public.items', 'public.orders'])
        form.add('object_id', '999')
        with self.assertRaises(pg_admin.PgError):
            self.manager.plan('object_privileges', form)

    def test_password_is_masked_and_an_approved_verifier_is_reused(self):
        plan = self.manager.plan('create_user', MultiDict(dict(name='new_user', password='Unique-new-password!')))
        self.assertIn("PASSWORD '********'", plan.display)
        self.assertNotIn('SCRAM', plan.display)
        self.assertTrue(pg_admin.VERIFIER.fullmatch(plan.secret))
        again = self.manager.plan('create_user', MultiDict(dict(name='new_user')), verifier=plan.secret)
        self.assertEqual(again.display, plan.display)
        self.assertIn(plan.secret, again.sql)
        with self.assertRaises(pg_admin.PgError):
            self.manager.plan('create_user', MultiDict(dict(name='new_user')), verifier="x'; DROP ROLE postgres; --")

    def test_change_refuses_when_the_sql_no_longer_matches(self):
        with self.assertRaises(pg_admin.PgError) as error:
            self.manager.change('access', self.access(), expect_display='GRANT something else;')
        self.assertEqual(error.exception.key, 'pg_changed')
        self.assertFalse(any('GRANT USAGE' in c.args[2] for c in self.ex.run_input.call_args_list))


class RequestFlowTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

        class Settings(Config):
            data_dir = self.tmp.name
            secret_key = 'pg-request-tests'
            users_file = ''
            env_label = 'LAB'
            bootstrap_password = 'admin'
        with patch('app.web.make_executor', return_value=SimpleNamespace(clusters=lambda: {'one': ['primary'], 'two': ['other']})):
            self.app = create_app(Settings)
        self.app.testing = True
        cluster = Mock()
        cluster.name = 'one'
        patcher = patch('app.web.Cluster', return_value=cluster)
        patcher.start()
        self.addCleanup(patcher.stop)
        auth.update('admin', must_change=False)
        auth.create('alice', 'Test-password!123', ['requester'], ['one'], must_change=False)
        auth.create('bob', 'Test-password!123', ['approver'], ['one'], must_change=False)
        auth.create('carol', 'Test-password!123', ['requester', 'approver'], ['one'], must_change=False)
        auth.create('dave', 'Test-password!123', ['approver'], ['two'], must_change=False)
        self.manager = Mock()
        self.manager.catalog.return_value = CATALOG
        self.manager.plan.side_effect = lambda op, form, *a, **k: pg_admin.Plan(
            'BEGIN;\nX;\nCOMMIT;', 'app_db', 'GRANT USAGE ON SCHEMA "public" TO "app_user";', dict(operation=op, role=form.get('role')),
            'SCRAM-SHA-256$4096:verifier' if op == 'password' else None)
        self.manager.change.return_value = dict(operation='access', role='app_user')
        patcher = patch('app.web.pg_admin.Manager', return_value=self.manager)
        patcher.start()
        self.addCleanup(patcher.stop)

    def client(self, name):
        c = self.app.test_client()
        with c.session_transaction() as s:
            s.update(user=name, ver=auth.get(name).session_ver, csrf='t', cluster='one')
        return c

    def file(self, who='alice', op='access', **fields):
        data = dict(csrf='t', cluster='one', role='app_user', database='app_db', level='readonly', schema=['public'],
                    reason='report service needs read access', ticket='CHG-1') | fields
        return self.client(who).post('/postgres/' + op, data=data)

    def only_request(self):
        with store.conn() as c:
            return dict(c.execute('SELECT * FROM pg_request ORDER BY id DESC').fetchone())

    def audit(self, action):
        with store.conn() as c:
            return [json.loads(r['detail']) for r in c.execute('SELECT detail FROM audit_log WHERE action=?', (action,))]

    def test_requester_files_instead_of_changing(self):
        r = self.file()
        self.assertEqual(r.status_code, 302)
        self.assertIn('view=requests', r.location)
        self.manager.change.assert_not_called()
        req = self.only_request()
        self.assertEqual((req['status'], req['user'], req['operation'], req['ticket']), ('pending', 'alice', 'access', 'CHG-1'))
        self.assertEqual(json.loads(req['params'])['schema'], ['public'])
        self.assertNotIn('csrf', json.loads(req['params']))
        self.assertEqual(self.audit('pg_request')[0]['request'], req['id'])
        page = self.client('alice').get('/postgres?view=requests')
        self.assertIn('查看申請', page.text)
        self.assertNotIn('name="decision" value="approve"', page.text)

    def test_reason_required_and_password_never_stored(self):
        r = self.file(reason='x')
        self.assertEqual(r.status_code, 400)
        self.assertRegex(r.text, r'id="pg-access"[^>]*data-open-dialog')
        self.file(op='password', name='app_user', password='Secret-password-xyz')
        req = self.only_request()
        self.assertEqual(req['secret'], 'SCRAM-SHA-256$4096:verifier')
        self.assertNotIn('password', json.loads(req['params']))
        for path in __import__('pathlib').Path(self.tmp.name).rglob('*'):
            if path.is_file():
                self.assertNotIn(b'Secret-password-xyz', path.read_bytes())

    def test_another_approver_approves_and_it_runs_with_the_stored_sql(self):
        self.file(op='password', name='app_user', password='Secret-password-xyz')
        req = self.only_request()
        bob = self.client('bob')
        page = bob.get('/postgres?view=requests')
        self.assertIn('審核申請', page.text)
        self.assertIn('name="decision" value="approve"', page.text)
        r = bob.post(f"/postgres/requests/{req['id']}", data=dict(csrf='t', decision='approve', note='ok'))
        self.assertEqual(r.status_code, 302)
        args, kwargs = self.manager.change.call_args
        self.assertEqual(args[0], 'password')
        self.assertEqual(kwargs['verifier'], 'SCRAM-SHA-256$4096:verifier')
        self.assertEqual(kwargs['expect_display'], req['sql'])
        done = self.only_request()
        self.assertEqual((done['status'], done['decided_by'], done['secret']), ('succeeded', 'bob', ''))
        self.assertEqual(self.audit('pg_request_approve')[0]['requested_by'], 'alice')
        # a second approval is a no-op
        self.assertEqual(bob.post(f"/postgres/requests/{req['id']}", data=dict(csrf='t', decision='approve')).status_code, 409)
        self.assertEqual(self.manager.change.call_count, 1)

    def test_nobody_approves_their_own_and_scope_is_enforced(self):
        self.file('carol')
        rid = self.only_request()['id']
        for who, code in (('carol', 403), ('alice', 403), ('dave', 403)):
            with self.subTest(who=who):
                self.assertEqual(self.client(who).post(f'/postgres/requests/{rid}', data=dict(csrf='t', decision='approve')).status_code, code)
        self.assertIn('申請人不能核准自己的申請', self.client('carol').get('/postgres?view=requests').text)
        self.manager.change.assert_not_called()
        self.assertEqual(self.only_request()['status'], 'pending')

    def test_reject_needs_a_note_and_cancel_is_requester_only(self):
        self.file()
        rid = self.only_request()['id']
        bob = self.client('bob')
        r = bob.post(f'/postgres/requests/{rid}', data=dict(csrf='t', decision='reject'))
        self.assertEqual(r.status_code, 409)
        self.assertRegex(r.text, rf'id="pg-req-{rid}"[^>]*data-open-dialog')
        self.assertEqual(bob.post(f'/postgres/requests/{rid}', data=dict(csrf='t', decision='cancel')).status_code, 409)
        self.assertEqual(bob.post(f'/postgres/requests/{rid}', data=dict(csrf='t', decision='reject', note='not needed')).status_code, 302)
        self.assertEqual(self.only_request()['status'], 'rejected')
        self.file()
        rid = self.only_request()['id']
        self.assertEqual(self.client('alice').post(f'/postgres/requests/{rid}', data=dict(csrf='t', decision='cancel')).status_code, 302)
        self.assertEqual(self.only_request()['status'], 'cancelled')
        self.manager.change.assert_not_called()

    def test_failed_or_changed_execution_is_recorded_and_restore_blocks_approval(self):
        self.file()
        rid = self.only_request()['id']
        store.create_job('one', 'admin', 'latest', '', '', 'primary', True, [], reason='test')
        r = self.client('bob').post(f'/postgres/requests/{rid}', data=dict(csrf='t', decision='approve'))
        self.assertEqual(r.status_code, 409)
        self.assertEqual(self.only_request()['status'], 'pending')
        with store.conn() as c:
            c.execute("UPDATE job SET status='cancelled'")
        self.manager.change.side_effect = pg_admin.PgError('pg_changed', 409)
        r = self.client('bob').post(f'/postgres/requests/{rid}', data=dict(csrf='t', decision='approve'))
        self.assertEqual(r.status_code, 409)
        self.assertIn('沒有執行', r.text)
        self.assertEqual((self.only_request()['status'], self.only_request()['message']), ('failed', 'pg_changed'))

    def test_pending_requests_expire_and_show_to_approvers(self):
        self.file()
        bob = self.client('bob')
        self.assertIn('PostgreSQL 變更申請等待您核准', bob.get('/postgres?view=databases').text)
        self.assertNotIn('PostgreSQL 變更申請等待您核准', self.client('dave').get('/jobs').text)
        with store.conn() as c:
            c.execute("UPDATE pg_request SET expires_at='2000-01-01T00:00:00+00:00'")
        bob.get('/jobs')
        self.assertEqual(self.only_request()['status'], 'expired')
        self.assertTrue(self.audit('pg_request_expired'))

    def test_admin_still_runs_directly_and_preview_and_privileges_work(self):
        admin = self.client('admin')
        r = admin.post('/postgres/access', data=dict(csrf='t', cluster='one', role='app_user', database='app_db', level='readonly', schema=['public'], back_view='roles'))
        self.assertEqual(r.status_code, 302)
        self.manager.change.assert_called_once()
        with store.conn() as c:
            self.assertEqual(c.execute('SELECT count(*) FROM pg_request').fetchone()[0], 0)
        self.assertEqual(admin.post('/postgres/preview/access', data=dict(csrf='t')).json['sql'], 'GRANT USAGE ON SCHEMA "public" TO "app_user";')
        self.assertEqual(admin.post('/postgres/preview/password', data=dict(csrf='t')).status_code, 403)
        self.manager.role_privileges.return_value = dict(databases=[dict(database='app_db', via='PUBLIC', privileges='CONNECT', owner=False)],
                                                          objects=[dict(database='app_db', error=True, rows=[])])
        page = self.client('bob').get('/postgres/roles/app_user/privileges')
        self.assertEqual(page.status_code, 200)
        self.assertIn('data-role-privileges-content', page.text)
        self.assertIn('PUBLIC（所有角色）', page.text)
        self.assertEqual(self.client('dave').get('/postgres/roles/app_user/privileges').status_code, 403)


class ConsoleRestoreTests(unittest.TestCase):
    def restore(self, database, backup, tmp):
        self.assertTrue(database.gate.enter())   # restore runs as the sole admitted request
        try:
            database.restore(backup, tmp, 'root', '127.0.0.1')
        finally:
            database.gate.leave()

    def test_backups_from_before_pg_requests_restore_and_requests_are_neutralised(self):
        import sqlite3
        from app import database
        with tempfile.TemporaryDirectory() as tmp:
            store.init(tmp)
            with store.conn() as c:
                c.executescript(auth.SCHEMA)
            auth.create('root', 'Test-password!123', ['admin'], ['*'])
            store.create_pg_request('one', 'alice', 'access', {}, 'SCRAM-secret', 'SQL', {}, 'reason', '', 3600)
            backup = f'{tmp}/b.db'
            database.snapshot(backup)
            with sqlite3.connect(backup) as c:
                c.execute('DROP TABLE pg_request')
            c.close()
            self.restore(database, backup, tmp)
            self.assertEqual(store.list_pg_requests('one'), [])
            store.create_pg_request('one', 'alice', 'access', {}, 'SCRAM-secret', 'SQL', {}, 'reason', '', 3600)
            database.snapshot(backup)
            self.restore(database, backup, tmp)
            (req,) = store.list_pg_requests('one')
            self.assertEqual((req['status'], req['secret']), ('cancelled', ''))


if __name__ == '__main__':
    unittest.main()
