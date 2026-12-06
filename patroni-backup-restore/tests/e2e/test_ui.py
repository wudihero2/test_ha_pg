"""Real browser checks against an isolated Flask server and temporary SQLite."""
import json
import os
import re
import sys
import threading
import unittest
from pathlib import Path

from playwright.sync_api import sync_playwright, expect
from werkzeug.serving import WSGIRequestHandler, make_server

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]
from app import auth, pg_admin, pg_objects
from ui_fixture import UiFixture


class QuietHandler(WSGIRequestHandler):
    def log(self, *args, **kwargs):
        pass


class BrowserUX(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fixture = UiFixture()
        cls.addClassCleanup(cls.fixture.close)
        cls.server = make_server("127.0.0.1", 0, cls.fixture.app, request_handler=QuietHandler)
        cls.base = f"http://127.0.0.1:{cls.server.server_port}"
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.addClassCleanup(cls.stop_server)
        cls.playwright = sync_playwright().start()
        cls.addClassCleanup(cls.playwright.stop)
        cls.browser = cls.playwright.chromium.launch(channel=os.environ.get("PITR_TEST_BROWSER_CHANNEL") or None)
        cls.addClassCleanup(cls.browser.close)

    @classmethod
    def stop_server(cls):
        cls.server.shutdown()
        cls.thread.join(timeout=5)
        cls.server.server_close()

    def setUp(self):
        auth.update("testuser", roles=["viewer"], clusters=["*"], display="測試帳號", status="active")
        self.fixture.manager.change.reset_mock(side_effect=True)
        self.context = self.browser.new_context(viewport={"width": 1440, "height": 900})
        self.context.set_default_timeout(5000)
        self.addCleanup(self.context.close)
        client = self.fixture.client()
        cookie = client.get_cookie("session")
        self.context.add_cookies([dict(name="session", value=cookie.value, url=self.base)])
        self.page = self.context.new_page()
        self.errors = []
        self.page.on("pageerror", lambda error: self.errors.append(str(error)))

    def tearDown(self):
        self.assertEqual(self.errors, [], "Browser JavaScript errors")

    def goto(self, path):
        response = self.page.goto(self.base + path)
        self.assertEqual(response.status, 200, path)

    def close_dialog(self, dialog):
        dialog.locator('.modal-header [data-bs-dismiss="modal"]').click()
        expect(dialog).not_to_be_visible()
        expect(self.page.locator(".modal-backdrop")).to_have_count(0)

    def editor(self, name="testuser"):
        button = self.page.locator(f'[data-account-url="/accounts/{name}?dialog=1"]')
        button.click()
        dialog = self.page.locator("#account-editor")
        expect(dialog.locator("[data-account-editor]")).to_be_visible()
        expect(dialog.locator("#edit-display")).to_be_visible()
        return dialog

    def test_record_buttons_are_visible_before_hover_and_navigate(self):
        for width in (1440, 390, 320):
            self.page.set_viewport_size({"width": width, "height": 800})
            for path in ("/", "/jobs", "/olddata", "/audit", "/accounts"):
                with self.subTest(width=width, path=path):
                    self.goto(path)
                    for button in self.page.locator("tbody a, tbody button").all():
                        expect(button).to_be_visible()
                        self.assertRegex(button.inner_text(), r"查看|編輯|審核|還原|刪除")
                        visible_style = button.evaluate("""el => {
                            const s = getComputedStyle(el), r = el.getBoundingClientRect();
                            const opaque = c => c !== 'transparent' && !c.endsWith(', 0)');
                            return Number(s.opacity) >= .8 && r.width >= 24 && r.height >= 24 &&
                              ((parseFloat(s.borderTopWidth) >= 1 && s.borderTopStyle !== 'none' && opaque(s.borderTopColor)) || opaque(s.backgroundColor));
                        }""")
                        self.assertTrue(visible_style, (path, button.inner_text()))
            self.goto("/olddata")
            self.page.get_by_role("link", name=f"查看作業 #{self.fixture.job}", exact=True).click()
            expect(self.page).to_have_url(self.base + f"/jobs/{self.fixture.job}")

    def test_edit_cancel_validation_and_save_preserve_list_location(self):
        path = "/accounts?f_name=testuser&sort=name&dir=desc"
        self.goto(path)
        dialog = self.editor()
        expect(self.page).to_have_url(self.base + path)
        dialog.locator("#edit-display").fill("取消的輸入")
        dialog.get_by_role("button", name="取消", exact=True).click()
        expect(dialog).not_to_be_visible()
        expect(self.page.locator(".modal-backdrop")).to_have_count(0)
        self.assertEqual(auth.get("testuser").display, "測試帳號")
        dialog = self.editor()
        expect(dialog.locator("#edit-display")).to_have_value("測試帳號")
        dialog.locator("#edit-display").fill("瀏覽器儲存")
        dialog.locator('[name="roles"][value="viewer"]').uncheck()
        dialog.get_by_role("button", name="儲存", exact=True).click()
        expect(dialog.locator('[role="alert"]')).to_be_visible()
        expect(dialog.locator("#edit-display")).to_have_value("瀏覽器儲存")
        expect(dialog.locator('[name="roles"][value="viewer"]')).not_to_be_checked()
        expect(self.page).to_have_url(self.base + path)
        self.assertEqual(auth.get("testuser").display, "測試帳號")
        dialog.locator('[name="roles"][value="viewer"]').check()
        dialog.get_by_role("button", name="儲存", exact=True).click()
        expect(self.page.locator('main [role="status"]')).to_have_text("帳號設定已儲存。")
        expect(dialog).not_to_be_visible()
        expect(self.page).to_have_url(self.base + path)
        self.assertEqual(auth.get("testuser").display, "瀏覽器儲存")

    def test_password_reset_requires_confirmation_and_clears_result(self):
        self.goto("/accounts?f_name=testuser")
        dialog = self.editor()
        dialog.locator('[data-editor-show="reset"]').click()
        expect(dialog.locator('[data-editor-view="reset"]')).to_be_visible()
        self.assertTrue(auth.verify_password(auth.get("testuser"), "Fixture-password!123"))
        dialog.get_by_role("button", name="返回帳號設定", exact=True).click()
        expect(dialog.locator("#edit-display")).to_be_visible()
        dialog.locator('[data-editor-show="reset"]').click()
        dialog.get_by_role("button", name="確認重設密碼", exact=True).click()
        expect(dialog.locator(".cc-temp-pw")).to_be_visible()
        temporary = dialog.locator(".cc-temp-pw").inner_text()
        self.assertTrue(auth.verify_password(auth.get("testuser"), temporary))
        self.assertEqual(self.page.locator(".modal.show").count(), 1)
        self.close_dialog(dialog)
        expect(self.page.locator(".cc-temp-pw")).to_have_count(0)
        self.editor()
        expect(self.page.locator(".cc-temp-pw")).to_have_count(0)
        auth.set_password("testuser", "Fixture-password!123", must_change=False)

    def test_audit_and_job_notes_use_scrollable_safe_dialogs(self):
        for width in (1440, 320):
            self.page.set_viewport_size({"width": width, "height": 700})
            for path in ("/audit?f_action=account_update", "/jobs"):
                self.goto(path)
                trigger = self.page.locator("[data-detail-source]").first
                row = trigger.locator("xpath=ancestor::tr")
                height = row.bounding_box()["height"]
                trigger.click()
                dialog = self.page.locator("#record-detail")
                expect(dialog).to_be_visible()
                expect(self.page.locator("#record-detail:focus-within")).to_be_visible()
                content = dialog.locator("[data-detail-text]").inner_text()
                if path.startswith("/audit"):
                    self.assertEqual(json.loads(content), self.fixture.detail)
                    self.assertIn('\n  "nested": {', content)
                else:
                    self.assertEqual(content, self.fixture.note)
                self.assertIsNone(self.page.evaluate("window.uiInjected"))
                self.assertEqual(dialog.locator("img").count(), 0)
                self.assertAlmostEqual(row.bounding_box()["height"], height, delta=1)
                bounds = dialog.locator(".modal-content").bounding_box()
                self.assertGreaterEqual(bounds["x"], 0)
                self.assertLessEqual(bounds["x"] + bounds["width"], width + 1)
                self.assertLessEqual(bounds["height"], 700)
                self.assertTrue(dialog.locator(".modal-body").evaluate("el => ['auto', 'scroll'].includes(getComputedStyle(el).overflowY)"))
                self.page.keyboard.press("Escape")
                expect(dialog).not_to_be_visible()
                expect(trigger).to_be_focused()
                expect(dialog.locator("[data-detail-text]")).to_have_text("")
                self.assertAlmostEqual(row.bounding_box()["height"], height, delta=1)

    def test_secondary_forms_and_logs_open_only_on_request(self):
        cases = [
            ("/accounts", "#account-create"),
            ("/postgres", "#pg-create_user"),
            ("/postgres", "#pg-membership"),
            ("/postgres?view=databases", "#pg-create_database"),
            ("/postgres?view=databases", "#pg-privileges"),
            ("/postgres", "#pg-access"),
            ("/postgres?view=objects", "#pg-access"),
            ("/database", "#sqlite-backup-s3"),
            ("/database", "#sqlite-restore-local"),
            ("/database", "#sqlite-restore-s3"),
            (f"/jobs/{self.fixture.job}", "#job-log"),
        ]
        for width in (1440, 390):
            self.page.set_viewport_size({"width": width, "height": 800})
            for path, target in cases:
                with self.subTest(width=width, path=path, target=target):
                    self.goto(path)
                    dialog = self.page.locator(target)
                    expect(dialog).not_to_be_visible()
                    self.page.locator(f'[data-bs-target="{target}"]').first.click()
                    expect(dialog).to_be_visible()
                    expect(self.page).to_have_url(self.base + path)
                    self.assertEqual(self.page.locator(".modal.show").count(), 1)
                    for field in dialog.locator('input[type="password"]').all():
                        if not field.is_visible():
                            field.locator("xpath=ancestor::details").locator("summary").click()
                        field.fill("Must-clear-on-close")
                    self.close_dialog(dialog)
                    for field in dialog.locator('input[type="password"]').all():
                        expect(field).to_have_value("")

    def test_failed_editor_request_keeps_the_list_usable(self):
        self.goto("/accounts?f_name=testuser")
        self.page.route("**/accounts/testuser?dialog=1", lambda route: route.abort())
        self.page.locator('[data-account-url="/accounts/testuser?dialog=1"]').click()
        dialog = self.page.locator("#account-editor")
        expect(dialog.locator('[role="alert"]')).to_be_visible()
        self.close_dialog(dialog)
        expect(self.page).to_have_url(self.base + "/accounts?f_name=testuser")

    def test_object_privileges_use_explicit_dialogs_for_every_type(self):
        for width in (1440, 390):
            self.page.set_viewport_size({"width": width, "height": 800})
            for kind, privileges in pg_objects.PRIVILEGES.items():
                with self.subTest(width=width, kind=kind):
                    path = '/postgres?view=objects&database=app_db&kind=' + kind
                    self.goto(path)
                    self.assertEqual(self.page.locator('main input:visible, main select:visible').count(), 0)
                    button = self.page.get_by_role('button', name='設定權限', exact=True)
                    expect(button).to_be_visible()
                    self.assertTrue(button.evaluate("el => parseFloat(getComputedStyle(el).borderTopWidth) >= 1"))
                    button.click()
                    dialog = self.page.locator('#pg-object-privileges')
                    expect(dialog).to_be_visible()
                    expect(dialog.locator('[name=object_id]:checked')).to_have_count(1)
                    self.assertEqual(dialog.locator('[name=privilege]').evaluate_all('els => els.map(el => el.value)'), list(privileges))
                    self.assertEqual(dialog.locator('[name=role] option[value=PUBLIC]').count(), 1)
                    bounds = dialog.locator('.modal-content').bounding_box()
                    self.assertLessEqual(bounds['width'], width)
                    self.close_dialog(dialog)
                    expect(self.page).to_have_url(self.base + path)
        self.fixture.manager.change.assert_not_called()

    def test_object_validation_and_save_preserve_scope_and_filters(self):
        path = '/postgres?view=objects&database=app_db&kind=table&schema=public&f_name=items&sort=owner&dir=desc'
        self.goto(path)
        self.page.get_by_role('button', name='設定權限', exact=True).click()
        dialog = self.page.locator('#pg-object-privileges')
        dialog.locator('[name=role]').select_option('app_user')
        dialog.locator('[name=mode]').select_option('revoke')
        dialog.locator('[name=privilege][value=SELECT]').check()
        self.fixture.manager.change.side_effect = pg_admin.PgError('pg_failed', 409)
        dialog.get_by_role('button', name='執行設定', exact=True).click()
        expect(dialog.locator('[role=alert]')).to_be_visible()
        expect(dialog.locator('[name=role]')).to_have_value('app_user')
        expect(dialog.locator('[name=mode]')).to_have_value('revoke')
        expect(dialog.locator('[name=privilege][value=SELECT]')).to_be_checked()
        self.fixture.manager.change.side_effect = None
        dialog.get_by_role('button', name='執行設定', exact=True).click()
        expect(dialog).not_to_be_visible()
        expect(self.page.locator('.alert-success')).to_contain_text('PostgreSQL 設定已完成')
        from urllib.parse import parse_qs, urlsplit
        values = parse_qs(urlsplit(self.page.url).query)
        for key, value in dict(view='objects', database='app_db', kind='table', schema='public', f_name='items', sort='owner', dir='desc').items():
            self.assertEqual(values[key], [value])
        posted = self.fixture.manager.change.call_args.args[1]
        self.assertEqual(posted.getlist('privilege'), ['SELECT'])
        self.assertEqual(posted['object_id'], '101')

    def test_scope_menus_switch_database_schema_and_kind_without_dialogs(self):
        self.goto('/postgres?view=objects&database=app_db&kind=table&schema=public')
        bar = self.page.locator('.cc-scope-bar')
        bar.get_by_role('button', name='資料庫：app_db').click()
        bar.get_by_role('link', name='other_db', exact=True).click()
        expect(self.page).to_have_url(re.compile(r'database=other_db'))
        expect(bar.get_by_role('button', name='Schema：fresh')).to_be_visible()
        bar.get_by_role('link', name='Sequence', exact=True).click()
        expect(self.page).to_have_url(re.compile(r'kind=sequence'))
        self.assertIn('database=other_db', self.page.url)
        bar.get_by_role('link', name='Schema', exact=True).click()
        expect(self.page).to_have_url(re.compile(r'kind=schema'))
        expect(bar.get_by_role('button', name=re.compile('^Schema：'))).to_have_count(0)
        self.assertEqual(self.page.locator('.modal.show').count(), 0)

    def test_batch_dialog_starts_empty_and_row_button_preselects_its_object(self):
        self.goto('/postgres?view=objects&database=app_db&kind=table&schema=public')
        dialog = self.page.locator('#pg-object-privileges')
        self.page.get_by_role('button', name='批次設定權限', exact=True).click()
        expect(dialog).to_be_visible()
        expect(dialog.locator('[name=object_id]:checked')).to_have_count(0)
        expect(dialog.locator('[data-pg-selected-count]')).to_have_text('（已選 0 個）')
        dialog.get_by_role('button', name='全選', exact=True).click()
        expect(dialog.locator('[data-pg-selected-count]')).to_have_text('（已選 1 個）')
        self.close_dialog(dialog)
        self.page.get_by_role('button', name='設定權限', exact=True).click()
        expect(dialog.locator('[name=object_id][value="101"]')).to_be_checked()
        dialog.locator('[name=role]').select_option('app_user')
        dialog.locator('[name=privilege][value=SELECT]').check()
        expect(dialog.locator('[data-pg-preview]')).to_contain_text('GRANT')
        self.close_dialog(dialog)
        self.fixture.manager.change.assert_not_called()

    def test_access_dialog_loads_schemas_previews_and_submits(self):
        for width in (1440, 390):
            self.page.set_viewport_size({'width': width, 'height': 800})
            self.goto('/postgres?f_kind=LOGIN')
            row = self.page.locator('tbody tr', has_text='app_user')
            row.get_by_role('button', name='設定存取權限', exact=True).click()
            dialog = self.page.locator('#pg-access')
            expect(dialog).to_be_visible()
            expect(dialog.locator('[name=role]')).to_have_value('app_user')
            dialog.locator('[name=database]').select_option('other_db')
            expect(dialog.locator('[name=schema]')).to_have_count(1)
            expect(dialog.locator('[data-access-schemas]')).to_contain_text('app_role')
            dialog.locator('[name=schema][value=fresh]').check()
            expect(dialog.locator('[name=future]')).to_be_checked()
            expect(dialog.locator('[data-pg-preview]')).to_contain_text('GRANT SELECT ON ALL TABLES')
            bounds = dialog.locator('.modal-content').bounding_box()
            self.assertLessEqual(bounds['x'] + bounds['width'], width + 1)
            self.close_dialog(dialog)
            expect(self.page).to_have_url(self.base + '/postgres?f_kind=LOGIN')
        self.page.locator('tbody tr', has_text='app_user').get_by_role('button', name='設定存取權限', exact=True).click()
        dialog = self.page.locator('#pg-access')
        dialog.locator('[name=database]').select_option('app_db')
        dialog.locator('[name=schema][value=public]').check()
        dialog.locator('[name=level][value=readwrite]').check()
        self.fixture.manager.change.side_effect = pg_admin.PgError('pg_failed', 409)
        dialog.get_by_role('button', name='執行設定', exact=True).click()
        expect(dialog.locator('[role=alert]')).to_be_visible()
        expect(dialog.locator('[name=database]')).to_have_value('app_db')
        expect(dialog.locator('[name=schema][value=public]')).to_be_checked()
        expect(dialog.locator('[name=level][value=readwrite]')).to_be_checked()
        self.fixture.manager.change.side_effect = None
        dialog.get_by_role('button', name='執行設定', exact=True).click()
        expect(self.page.locator('.alert-success')).to_contain_text('PostgreSQL 設定已完成')
        self.assertIn('f_kind=LOGIN', self.page.url)
        posted = self.fixture.manager.change.call_args.args[1]
        self.assertEqual((posted['level'], posted.getlist('schema'), posted['future']), ('readwrite', ['public'], '1'))

    def test_role_privileges_dialog_loads_on_request(self):
        self.goto('/postgres')
        dialog = self.page.locator('#pg-role-privileges')
        expect(dialog).not_to_be_visible()
        self.page.locator('tbody tr', has_text='app_user').get_by_role('button', name='查看權限', exact=True).click()
        expect(dialog).to_be_visible()
        expect(dialog.locator('[data-role-privileges-content]')).to_contain_text('繼承自 app_role')
        expect(dialog.locator('[data-role-privileges-content]')).to_contain_text('PUBLIC（所有角色）')
        self.assertTrue(dialog.locator('.modal-body').evaluate("el => ['auto', 'scroll'].includes(getComputedStyle(el).overflowY)"))
        self.close_dialog(dialog)
        expect(dialog.locator('[data-role-privileges-content]')).to_have_count(0)

    def test_request_review_dialog_shows_sql_and_approves(self):
        rid = self.fixture.pg_request
        self.goto('/postgres?view=requests')
        row = self.page.locator('tbody tr', has_text='testuser')
        height = row.bounding_box()['height']
        row.get_by_role('button', name='審核申請', exact=True).click()
        dialog = self.page.locator(f'#pg-req-{rid}')
        expect(dialog).to_be_visible()
        self.assertLessEqual(dialog.locator('.modal-content').bounding_box()['height'], self.page.viewport_size['height'])
        self.assertTrue(dialog.locator('.modal-body').evaluate("el => ['auto', 'scroll'].includes(getComputedStyle(el).overflowY)"))
        self.assertAlmostEqual(row.bounding_box()['height'], height, delta=1)
        self.close_dialog(dialog)
        row.get_by_role('button', name='審核申請', exact=True).click()
        dialog.get_by_role('button', name='駁回', exact=True).click()
        expect(dialog.locator('[role=alert]')).to_contain_text('駁回原因')
        dialog.get_by_role('button', name='核准並執行', exact=True).click()
        expect(self.page.locator('.alert-success')).to_contain_text('PostgreSQL 設定已完成')
        expect(self.page.locator('tbody tr', has_text='testuser')).to_contain_text('成功')
        self.assertEqual(self.fixture.manager.change.call_args.kwargs['expect_display'], 'GRANT USAGE ON SCHEMA "public" TO "app_user";\n' * 40)

    def test_role_tags_show_their_meaning_on_hover_and_keyboard_focus(self):
        auth.update('testuser', roles=['requester', 'approver', 'breakglass'])
        self.goto('/accounts')
        tag = self.page.locator('tbody .cc-tag-help', has_text='緊急權限').first
        tag.hover()
        expect(self.page.locator('.tooltip')).to_contain_text('不經核准')
        self.page.mouse.move(0, 0)
        expect(self.page.locator('.tooltip')).to_have_count(0)
        tag.focus()
        expect(self.page.locator('.tooltip')).to_be_visible()

    def test_sidebar_account_is_a_clear_button_without_role_clutter(self):
        for width in (1440, 390):
            self.page.set_viewport_size({'width': width, 'height': 900})
            self.goto('/accounts')
            if width < 992:
                self.page.locator('[data-bs-toggle="offcanvas"][data-bs-target="#cc-sidebar"]').click()
            footer = self.page.locator('.cc-foot')
            expect(footer.locator('.cc-me-name')).to_have_text('admin')
            expect(footer.locator('.cc-me-role')).to_have_count(0)
            button = footer.get_by_role('link', name='查看帳號資訊', exact=True)
            expect(button).to_be_visible()
            self.assertTrue(button.evaluate("el => parseFloat(getComputedStyle(el).borderTopWidth) >= 1"))
            button.click()
            expect(self.page).to_have_url(self.base + '/account')
            expect(self.page.locator('main')).to_contain_text('管理員')


if __name__ == "__main__":
    unittest.main()
