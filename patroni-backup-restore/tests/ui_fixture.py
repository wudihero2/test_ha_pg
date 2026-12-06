"""Isolated UI data: no Docker, Kubernetes, MinIO or real account changes."""
import tempfile
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import Mock, patch

from app import auth, pg_admin, store
from app.config import Config
from app.web import create_app
from test_pg_admin import CATALOG

OBJECTS = {
    kind: [dict(id=str(100 + i), name='convert(integer)' if kind == 'function' else 'rotate(text)' if kind == 'procedure' else 'public' if kind == 'schema' else 'items_seq' if kind == 'sequence' else 'items',
                schema='public', owner='app_role', identity='public.convert(integer)' if kind == 'function' else 'public.rotate(text)' if kind == 'procedure' else 'public' if kind == 'schema' else 'public.items_seq' if kind == 'sequence' else 'public.items',
                privileges='app_role: ALL\nPUBLIC: EXECUTE' if kind in ('function', 'procedure') else 'app_role: USAGE')]
    for i, kind in enumerate(('schema', 'table', 'sequence', 'function', 'procedure'))
}


class UiFixture:
    def __init__(self):
        self.stack = ExitStack()
        directory = self.stack.enter_context(tempfile.TemporaryDirectory(prefix="pitr-ui-"))

        class Settings(Config):
            data_dir = directory
            secret_key = "isolated-ui-tests-only"
            users_file = ""
            env_label = "LAB"
            bootstrap_admin = "admin"
            bootstrap_password = "admin"
            clusters = []
            sqlite_s3_endpoint = "http://minio.invalid:9000"
            sqlite_s3_bucket = "test-backups"

        self.cluster = Mock(name="fixture-cluster")
        self.cluster.name = "one"
        self.cluster.stanza = "main"
        self.cluster.nodes_state.return_value = [{"name": "primary"}]
        self.cluster.cluster_view.return_value = dict(nodes=[], leader="primary", health="healthy", timeline=1)
        self.cluster.pick_node.return_value = "primary"
        self.cluster.archiver.return_value = None
        self.cluster.backup_info.return_value = ({
            "status": {"code": 0}, "db": [{"id": 1}], "backup": [{
                "label": "20261201-000000F", "type": "full", "database": {"id": 1},
                "timestamp": {"start": 1796054400, "stop": 1796054460},
                "info": {"size": 1024, "delta": 1024, "repository": {"size": 512, "delta": 512}},
            }], "archive": []}, "")
        self.stack.enter_context(patch("app.web.make_executor", return_value=SimpleNamespace(clusters=lambda: {"one": ["primary"]})))
        self.stack.enter_context(patch("app.web.Cluster", return_value=self.cluster))
        manager = Mock()
        self.manager = manager
        manager.catalog.return_value = dict(CATALOG, databases=CATALOG['databases'] + [dict(name='other_db', owner='app_role', encoding='UTF8', privileges='', protected=False)])
        manager.schemas.side_effect = lambda database, *args: ['fresh'] if database == 'other_db' else ['public', 'other']
        manager.objects.side_effect = lambda db, kind, schema, *args, **kwargs: OBJECTS[kind]
        manager.change.return_value = dict(operation='object_privileges', database='app_db', kind='table', object='public.items')
        manager.schema_owners.side_effect = lambda database, *args: [dict(name='fresh', owner='app_role')] if database == 'other_db' else [dict(name='public', owner='app_role'), dict(name='other', owner='app_user')]
        manager.plan.side_effect = lambda operation, form, *args, **kwargs: pg_admin.Plan(
            'BEGIN;\nGRANT x;\nCOMMIT;', 'app_db', 'GRANT SELECT ON ALL TABLES IN SCHEMA "public" TO "app_user";',
            dict(operation=operation, role=form.get('role', '')), 'SCRAM-SHA-256$4096:fixture' if operation in ('create_user', 'password') else None)
        manager.role_privileges.return_value = dict(
            databases=[dict(database='app_db', via='app_user', privileges='CONNECT', owner=False),
                       dict(database='app_db', via='PUBLIC', privileges='CONNECT, TEMPORARY', owner=False)],
            objects=[dict(database='app_db', error=False, rows=[
                dict(schema='public', scope='schema', via='app_role', privileges='USAGE'),
                dict(schema='public', scope='tables', via='app_role', privileges='SELECT 3/3'),
                dict(schema='public', scope='default_tables', via='app_role', privileges='app_role → SELECT')])])
        self.stack.enter_context(patch("app.web.pg_admin.Manager", return_value=manager))
        self.app = create_app(Settings)
        self.app.testing = True
        auth.update("admin", must_change=False, roles=["admin", "approver"])
        auth.create("testuser", "Fixture-password!123", ["viewer"], ["*"], must_change=False, display="測試帳號")
        auth.create("pendinguser", "Fixture-password!123", [], [], status="pending", must_change=False)
        self.note = "長作業備註。" * 160
        self.job = store.create_job("one", "admin", "latest", "", "", "primary", True, ["preflight"], reason=self.note)
        store.finish_job(self.job, "succeeded")
        store.log(self.job, "Fixture log line\n" * 100)
        self.detail = {"note": "稽核長內容。" * 300, "literal": '<img src=x onerror="window.uiInjected=true">', "nested": {"roles": ["viewer"]}}
        store.audit("admin", "127.0.0.1", "account_update", "testuser", self.detail)
        self.pg_request = store.create_pg_request(
            "one", "testuser", "access", {"role": ["app_user"], "database": ["app_db"], "schema": ["public"], "level": ["readonly"]},
            None, 'GRANT USAGE ON SCHEMA "public" TO "app_user";\n' * 40, {"operation": "access", "role": "app_user", "schemas": ["public"]},
            "報表服務需要讀取。" * 30, "CHG-9", 3600)
        self.cluster.all_old_dirs.return_value = ([dict(node="primary", name="data.old.1", job=self.job, mtime=1796054400, kb=1024)], [])

    def client(self, name="admin", lang="zh-TW"):
        client = self.app.test_client()
        with client.session_transaction() as session:
            session.update(user=name, ver=auth.get(name).session_ver, csrf="ui-csrf", cluster="one", lang=lang)
        return client

    def close(self):
        self.stack.close()
