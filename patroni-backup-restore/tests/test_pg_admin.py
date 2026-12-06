"""PG admin authorization and SQL/secret boundaries, independent of live clusters."""
import json
import tempfile
import unittest
from html.parser import HTMLParser
from types import SimpleNamespace
from unittest.mock import Mock, patch
from werkzeug.datastructures import MultiDict

from app import auth, pg_admin, store
from app.config import Config
from app.executors import ExecResult
from app.web import create_app

CATALOG = {
    'roles': [dict(name='app_user', kind='LOGIN', login=True, protected=False, member_of=''),
              dict(name='app_role', kind='NOLOGIN', login=False, protected=False, member_of=''),
              dict(name='postgres', kind='LOGIN', login=True, protected=True, member_of=''),
              dict(name='powerful', kind='NOLOGIN', login=False, protected=True, member_of='pg_read_server_files')]
             + [dict(name=name, kind='NOLOGIN', login=False, protected=True, member_of='')
                for name in sorted(pg_admin.MONITOR_ROLES)],
    'databases': [dict(name='app_db',owner='app_role',encoding='UTF8',privileges='PUBLIC:CONNECT',protected=False),
                  dict(name='postgres',owner='postgres',encoding='UTF8',privileges='',protected=True)]}


class ManagerTests(unittest.TestCase):
    def setUp(self):
        self.ex=Mock()
        self.ex.run_input.side_effect=lambda node,script,payload,timeout: ExecResult(0,json.dumps(CATALOG) if "'roles'," in payload else '')
        self.cluster=SimpleNamespace(cfg=SimpleNamespace(node_pg_socket='/tmp'),ex=self.ex,
                                     cluster_view=lambda: {'leader':'primary'})
        self.manager=pg_admin.Manager(self.cluster)

    def change(self, op, **fields):
        return self.manager.change(op,MultiDict(fields))

    def test_password_not_in_command_output_or_audit_detail(self):
        secret='Unique-new-password!'
        detail=self.change('create_user',name='new_user',password=secret)
        call=self.ex.run_input.call_args
        self.assertNotIn(secret,str(self.ex.mock_calls))
        self.assertNotIn('SCRAM',call.args[1])
        self.assertIn('SCRAM-SHA-256$',call.args[2])
        self.assertIn('NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS',call.args[2])
        self.assertEqual(detail,{'operation':'create_user','name':'new_user'})

    def test_reserved_or_injected_names_rejected(self):
        for name in ('postgres','pg_fake','replicator','rewind','public','app;DROP ROLE x','x"','bad\\name','A','a'*64):
            with self.subTest(name=name),self.assertRaises(pg_admin.PgError):
                self.change('create_role',name=name)
        self.assertFalse(any('CREATE ROLE' in c.args[2] for c in self.ex.run_input.call_args_list))

    def test_protected_roles_cannot_be_granted_or_reset(self):
        for op,fields in [('password',dict(name='postgres',password='Long-password!')),
                          ('membership',dict(role='powerful',member='app_user',mode='grant')),
                          ('membership',dict(role='app_role',member='powerful',mode='grant')),
                          ('password',dict(name='app_role',password='Long-password!'))]:
            with self.subTest(op=op,fields=fields),self.assertRaises(pg_admin.PgError):
                self.change(op,**fields)

    def test_monitor_roles_can_be_granted_and_revoked(self):
        for name in pg_admin.MONITOR_ROLES:
            with self.subTest(role=name):
                detail=self.change('membership',role=name,member='app_user',mode='grant')
                self.assertEqual(detail['role'],name)
                self.assertIn(f'GRANT "{name}" TO "app_user" WITH INHERIT TRUE, SET TRUE;',
                              self.ex.run_input.call_args.args[2])
                self.change('membership',role=name,member='app_user',mode='revoke')
                self.assertIn(f'REVOKE "{name}" FROM "app_user" RESTRICT;',self.ex.run_input.call_args.args[2])

    def test_monitor_exception_is_limited_to_membership_source(self):
        for op,fields in [('create_role',dict(name='pg_monitor')),
                          ('password',dict(name='pg_monitor',password='Long-password!')),
                          ('create_database',dict(name='new_db',owner='pg_monitor')),
                          ('membership',dict(role='app_role',member='pg_monitor',mode='grant')),
                          ('membership',dict(role='pg_read_server_files',member='app_user',mode='grant')),
                          ('privileges',dict(role='pg_monitor',database='app_db',mode='grant',privilege=['CONNECT']))]:
            with self.subTest(op=op,fields=fields),self.assertRaises(pg_admin.PgError):
                self.change(op,**fields)

    def test_database_owner_and_create_outside_transaction(self):
        self.change('create_database',name='new_db',owner='app_role')
        payload=self.ex.run_input.call_args.args[2]
        self.assertIn('CREATE DATABASE "new_db" OWNER "app_role";',payload)
        self.assertNotIn('BEGIN;\nCREATE',payload)
        with self.assertRaises(pg_admin.PgError):
            self.change('create_database',name='new_db',owner='powerful')

    def test_membership_and_database_permissions_are_allowlisted(self):
        self.change('membership',role='app_role',member='app_user',mode='grant')
        self.assertIn('WITH INHERIT TRUE, SET TRUE;',self.ex.run_input.call_args.args[2])
        self.change('privileges',role='app_role',database='app_db',mode='grant',privilege=['CONNECT','CREATE'])
        self.assertIn('GRANT CONNECT, CREATE ON DATABASE "app_db" TO "app_role";',self.ex.run_input.call_args.args[2])
        self.change('privileges',role='app_role',database='app_db',mode='revoke',privilege=['CREATE'])
        self.assertIn('REVOKE CREATE ON DATABASE',self.ex.run_input.call_args.args[2])
        for privileges in ([],['SUPERUSER'],['CONNECT;DROP DATABASE app_db']):
            with self.subTest(privileges=privileges),self.assertRaises(pg_admin.PgError):
                self.change('privileges',role='app_role',database='app_db',mode='grant',privilege=privileges)

    def test_error_redaction_and_primary_check(self):
        self.ex.run_input.side_effect=None
        self.ex.run_input.return_value=ExecResult(1,'raw password and SQL')
        with self.assertRaises(pg_admin.PgError) as error:
            self.manager.catalog()
        self.assertEqual(str(error.exception),'pg_failed')
        self.cluster.cluster_view=lambda: {'leader':None}
        with self.assertRaises(pg_admin.PgError):
            pg_admin.Manager(self.cluster)


class PgRoutesTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        class Settings(Config):
            data_dir=self.tmp.name
            secret_key='pg-route-tests'
            users_file=''
            env_label='LAB'
            bootstrap_password='admin'
        self.cfg=Settings
        with patch('app.web.make_executor',return_value=SimpleNamespace(clusters=lambda: {'one':['primary'],'two':['other']})):
            self.app=create_app(Settings)
        self.app.testing=True
        auth.update('admin',must_change=False)
        self.client=self.app.test_client()
        self.signin('admin')
        self.manager=Mock()
        self.manager.catalog.return_value=CATALOG
        self.manager.change.return_value={'operation':'create_role','name':'new_role'}
        manager_patch=patch('app.web.pg_admin.Manager',return_value=self.manager)
        manager_patch.start()
        self.addCleanup(manager_patch.stop)

    def signin(self,name):
        with self.client.session_transaction() as session:
            session.update(user=name,ver=auth.get(name).session_ver,csrf='test',cluster='one')

    def post(self,op='create_role',**fields):
        return self.client.post('/postgres/'+op,data={'csrf':'test','cluster':'one','name':'new_role',**fields})

    def test_admin_pages_and_success_audit(self):
        for path in ('/postgres','/postgres?view=databases','/postgres?f_kind=LOGIN'):
            r=self.client.get(path)
            self.assertEqual(r.status_code,200,r.text[:500])
            self.assertIn('cc-funnel',r.text)
            self.assertEqual(r.headers['Cache-Control'],'no-store')
        self.assertEqual(self.post().status_code,302)
        with store.conn() as c:
            record=dict(c.execute("SELECT * FROM audit_log WHERE action='pg_create_role'").fetchone())
        self.assertEqual(json.loads(record['detail']),self.manager.change.return_value)

    def test_monitor_roles_only_appear_in_grant_selector(self):
        class Choices(HTMLParser):
            def __init__(self, markup):
                super().__init__()
                self.form, self.select, self.options = '', None, {}
                self.feed(markup)

            def handle_starttag(self, tag, attrs):
                attrs=dict(attrs)
                if tag=='form':
                    self.form=attrs.get('action','').split('?')[0].rsplit('/',1)[-1]
                elif tag=='select':
                    self.select=(self.form,attrs.get('name'))
                    self.options[self.select]=[]
                elif tag=='option' and self.select:
                    self.options[self.select].append(attrs.get('value',''))

            def handle_endtag(self, tag):
                if tag=='select':
                    self.select=None

        response=self.client.get('/postgres')
        self.assertEqual(response.status_code,200)
        options=Choices(response.text).options
        for name in pg_admin.MONITOR_ROLES:
            self.assertIn(name,options[('membership','role')])
            self.assertNotIn(name,options[('membership','member')])
            self.assertNotIn(name,options[('password','name')])
        options=Choices(self.client.get('/postgres?view=databases').text).options
        self.assertNotIn('pg_monitor',options[('create_database','owner')])
        self.assertNotIn('pg_monitor',options[('privileges','role')])

    def test_roles_and_cluster_scope_enforced_server_side(self):
        for role in ('viewer','breakglass'):
            auth.create(role,'Test-password!123',[role],['*'],must_change=False)
            self.signin(role)
            self.assertEqual(self.client.get('/postgres').status_code,403)
            self.assertEqual(self.post().status_code,403)
        # approvers read the catalog and decide requests, but never change anything themselves
        auth.create('approver','Test-password!123',['approver'],['*'],must_change=False)
        self.signin('approver')
        self.assertEqual(self.client.get('/postgres').status_code,200)
        self.assertEqual(self.post().status_code,403)
        self.assertEqual(self.client.post('/postgres/preview/access',data={'csrf':'test','cluster':'one'}).status_code,403)
        # requesters only file requests (covered in PgRequestTests)
        auth.create('requester','Test-password!123',['requester'],['two'],must_change=False)
        self.signin('requester')
        self.assertEqual(self.client.get('/postgres?cluster=one').status_code,403)
        self.assertEqual(self.client.get('/postgres?cluster=two').status_code,200)
        self.signin('admin')
        auth.create('scoped','Test-password!123',['admin'],['two'],must_change=False)
        self.signin('scoped')
        self.assertEqual(self.client.get('/postgres?cluster=one').status_code,403)
        self.assertEqual(self.post().status_code,403)
        self.assertEqual(self.client.get('/postgres?cluster=two').status_code,200)
        self.manager.change.assert_not_called()

    def test_csrf_cluster_tampering_https_and_restore_guard(self):
        self.assertEqual(self.post(csrf='bad').status_code,400)
        self.assertEqual(self.post(cluster='two').status_code,400)
        self.cfg.env_label='PROD'
        self.assertEqual(self.post().status_code,400)
        self.cfg.env_label='LAB'
        store.create_job('one','admin','latest','','','primary',True,[],reason='test')
        self.assertEqual(self.post().status_code,409)
        self.manager.change.assert_not_called()

    def test_failure_never_echoes_password(self):
        self.manager.change.side_effect=pg_admin.PgError('pg_failed',409)
        response=self.post('create_user',password='Must-not-echo!')
        self.assertEqual(response.status_code,409)
        self.assertNotIn('Must-not-echo!',response.text)
        self.assertRegex(response.text, r'id="pg-create_user"[^>]*data-open-dialog')
        for path in __import__('pathlib').Path(self.tmp.name).rglob('*'):
            if path.is_file():
                self.assertNotIn(b'Must-not-echo!',path.read_bytes())

    def test_failed_database_grant_reopens_correct_dialog_with_choices(self):
        self.manager.change.side_effect=pg_admin.PgError('pg_failed',409)
        response=self.post('privileges',database='app_db',role='app_user',mode='revoke',privilege=['CONNECT'])
        self.assertEqual(response.status_code,409)
        self.assertRegex(response.text, r'id="pg-privileges"[^>]*data-open-dialog')
        self.assertIn('value="app_db" selected',response.text)
        self.assertIn('value="app_user" selected',response.text)
        self.assertIn('value="revoke" selected',response.text)
        self.assertIn('value="CONNECT" checked',response.text)
        self.assertNotIn('id="pg-create_user"',response.text)



class InputTransportTests(unittest.TestCase):
    def test_docker_input_is_separate_from_command_and_response_is_closed(self):
        from app.executors.docker_exec import DockerExecutor
        ex=object.__new__(DockerExecutor)
        ex.client=Mock()
        ex.client.api.exec_create.return_value={'Id':'exec-id'}
        ex.client.api.exec_inspect.return_value={'ExitCode':0}
        socket=ex.client.api.exec_start.return_value
        with patch('app.executors.docker_exec.frames_iter',return_value=[(1,b'ok')]):
            result=ex.run_input('node','psql -f -','sensitive-input\n\\q\n')
        self.assertTrue(result.ok)
        self.assertNotIn('sensitive-input',str(ex.client.api.exec_create.call_args))
        socket._sock.sendall.assert_called_once_with(b'sensitive-input\n\\q\n')
        socket._response.close.assert_called_once()

    def test_kubernetes_input_is_separate_and_websocket_is_closed(self):
        from app.executors.k8s_exec import K8sExecutor
        ex=object.__new__(K8sExecutor)
        ex.ns='test'
        ex.container='postgres'
        ex._containers={}
        response=Mock()
        response.is_open.side_effect=[True,False,False]
        response.returncode=0
        response.peek_stdout.return_value=True
        response.peek_stderr.return_value=False
        response.read_stdout.return_value='ok'
        with patch('app.executors.k8s_exec.stream',return_value=response) as stream:
            result=ex.run_input('node','psql -f -','sensitive-input\n\\q\n')
        self.assertTrue(result.ok)
        self.assertNotIn('sensitive-input',str(stream.call_args))
        response.write_stdin.assert_called_once_with('sensitive-input\n\\q\n')
        response.close.assert_called_once()


if __name__=='__main__':
    unittest.main()
