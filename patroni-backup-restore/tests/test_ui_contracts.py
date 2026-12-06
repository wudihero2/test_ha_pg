"""Executable UX rules for rendered pages, including intentional regressions."""
import re
import unittest
from html.parser import HTMLParser

from werkzeug.datastructures import MultiDict

from app import auth
from ui_fixture import UiFixture


class Node:
    def __init__(self, tag, attrs=(), parent=None):
        self.tag, self.attrs, self.parent, self.children = tag, dict(attrs), parent, []

    def all(self):
        return [self] + [n for c in self.children if isinstance(c, Node) for n in c.all()]

    def inside(self, tag=None, cls=None):
        p = self.parent
        while p:
            if (tag and p.tag == tag) or (cls and cls in p.attrs.get("class", "").split()):
                return True
            p = p.parent
        return False

    def text(self):
        return "".join(c.text() if isinstance(c, Node) else c for c in self.children
                       if not isinstance(c, Node) or c.tag not in ("template", "svg", "script"))


class Document(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.root = self.current = Node("document")
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        node = Node(tag, attrs, self.current)
        self.current.children.append(node)
        if tag not in {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}:
            self.current = node

    def handle_endtag(self, tag):
        p = self.current
        while p.parent:
            if p.tag == tag:
                self.current = p.parent
                break
            p = p.parent

    def handle_data(self, text):
        self.current.children.append(text)

    def all(self):
        return self.root.all()


ACTION = re.compile(r"查看|編輯|審核|還原|刪除|新增|建立|儲存|確認|取消|解鎖|啟用|停用|設定|\b(?:View|Edit|Review|Restore|Delete|Create|Save|Confirm|Cancel|Unlock|Activate|Set)\b", re.I)
BUTTON_STYLE = re.compile(r"\bbtn-(?:outline-)?(?:primary|secondary|success|danger|warning|info|light|dark)\b")


def record_action_violations(html):
    """Apply to every table's records, independently of page or record names."""
    errors = []
    for node in Document(html).all():
        if not node.inside(tag="tbody"):
            continue
        attrs = node.attrs
        if node.tag in ("tr", "td") and any(k.startswith("on") or k in ("data-href", "data-url") for k in attrs):
            errors.append("Hidden row/cell action")
        if node.tag in ("details", "summary"):
            errors.append("Record detail expands the table")
        if node.tag not in ("a", "button"):
            continue
        classes = attrs.get("class", "")
        if "btn" not in classes.split() or not BUTTON_STYLE.search(classes):
            errors.append("Record action needs a bordered or filled button")
        if not ACTION.search(node.text().strip()):
            errors.append("Record action needs visible action text")
    return errors


class UiContracts(unittest.TestCase):
    def setUp(self):
        self.fixture = UiFixture()
        self.addCleanup(self.fixture.close)
        self.client = self.fixture.client()

    def page(self, path):
        response = self.client.get(path)
        self.assertEqual(response.status_code, 200, path)
        return response.text

    def test_every_record_action_is_explicit_in_both_languages(self):
        for lang in ("zh-TW", "en"):
            self.client = self.fixture.client(lang=lang)
            for path in ("/", "/jobs", "/olddata", "/audit", "/accounts", "/account", "/postgres", "/postgres?view=databases", "/postgres?view=objects", "/postgres?view=requests"):
                with self.subTest(lang=lang, path=path):
                    self.assertEqual(record_action_violations(self.page(path)), [])
            for path in ("/jobs", "/olddata"):
                links = [n for n in Document(self.page(path)).all() if n.attrs.get("href") == f"/jobs/{self.fixture.job}"]
                self.assertTrue(links)
                self.assertTrue(all(("查看作業" if lang == "zh-TW" else "View job") in n.text() for n in links))

    def test_checker_rejects_realistic_regressions(self):
        examples = (
            '<a href="/jobs/15">#15</a>',
            '<a class="btn btn-outline-primary" href="/jobs/15">#15</a>',
            '<button class="btn btn-outline-primary" aria-label="查看"><svg></svg></button>',
            '<button class="btn btn-link">查看內容</button>',
            '<details><summary>查看內容</summary>long content</details>',
        )
        for example in examples:
            with self.subTest(example=example):
                self.assertTrue(record_action_violations('<table><tbody><tr><td>' + example + '</td></tr></tbody></table>'))
        self.assertTrue(record_action_violations('<table><tbody><tr data-href="/jobs/15"><td>#15</td></tr></tbody></table>'))

    def test_account_edit_and_review_open_the_same_dialog(self):
        nodes = Document(self.page("/accounts")).all()
        triggers = [n for n in nodes if "data-account-url" in n.attrs]
        self.assertEqual(len(triggers), 3)
        for node in triggers:
            self.assertEqual(node.tag, "button")
            self.assertEqual(node.attrs.get("data-bs-toggle"), "modal")
            self.assertEqual(node.attrs.get("data-bs-target"), "#account-editor")
            self.assertTrue(node.attrs["data-account-url"].endswith("?dialog=1"))
        self.assertFalse(any(n.tag == "a" and re.match(r"/accounts/[^?]+", n.attrs.get("href", "")) for n in nodes))
        for path in ("/accounts", "/postgres", "/postgres?view=databases", "/postgres?view=objects", "/postgres?view=requests", "/database"):
            for node in Document(self.page(path)).all():
                if node.tag in ("input", "textarea", "select") and node.attrs.get("type") != "hidden" and node.inside(tag="main"):
                    self.assertTrue(node.inside(cls="modal") or node.inside(cls="dropdown-menu"), (path, node.attrs))

    def test_large_content_is_inert_and_only_has_dialog_triggers(self):
        for path in ("/audit", "/jobs"):
            nodes = Document(self.page(path)).all()
            triggers = [n for n in nodes if "data-detail-source" in n.attrs]
            self.assertTrue(triggers)
            for node in triggers:
                self.assertEqual(node.attrs["data-bs-target"], "#record-detail")
                self.assertTrue(any(n.tag == "template" and n.attrs.get("id") == node.attrs["data-detail-source"] for n in nodes))
            self.assertFalse(any(n.tag == "img" for n in nodes))
        nodes = Document(self.page(f"/jobs/{self.fixture.job}")).all()
        log = next(n for n in nodes if n.attrs.get("id") == "log")
        self.assertTrue(log.inside(cls="modal"))

    def test_sidebar_identity_has_an_explicit_account_button_without_roles(self):
        for lang, label in (("zh-TW", "查看帳號資訊"), ("en", "View account")):
            self.client = self.fixture.client(lang=lang)
            nodes = Document(self.page("/accounts")).all()
            footer = next(n for n in nodes if "cc-foot" in n.attrs.get("class", "").split())
            links = [n for n in footer.all() if n.tag == "a" and n.attrs.get("href") == "/account"]
            self.assertEqual(len(links), 1)
            self.assertEqual(links[0].text().strip(), label)
            self.assertRegex(links[0].attrs.get("class", ""), BUTTON_STYLE)
            self.assertFalse(any("cc-me-role" in n.attrs.get("class", "").split() for n in footer.all()))
            self.assertNotIn("申請者", footer.text())

    def test_legacy_account_url_opens_dialog_and_fragment_is_not_a_page(self):
        self.assertRegex(self.page("/accounts/testuser"), r'id="account-editor"[^>]*data-open-dialog')
        response = self.client.get("/accounts/testuser?dialog=1")
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("<html", response.text)
        self.assertIn("data-account-editor", response.text)
        self.assertEqual(response.headers["Cache-Control"], "no-store")

    def test_validation_preserves_edits_and_authorization_remains_enforced(self):
        data = MultiDict([("csrf", "ui-csrf"), ("display", "尚未儲存"), ("status", "active"), ("clusters", "one")])
        response = self.client.post("/accounts/testuser?dialog=1", data=data)
        self.assertEqual(response.status_code, 400)
        self.assertIn('value="尚未儲存"', response.text)
        self.assertIn('value="one" checked', response.text)
        self.assertNotEqual(auth.get("testuser").display, "尚未儲存")
        data.add("roles", "viewer")
        self.assertEqual(self.client.post("/accounts/testuser?dialog=1", data=data).json, {"saved": True})
        self.assertEqual(auth.get("testuser").display, "尚未儲存")
        self.assertEqual(self.client.post("/accounts/admin?dialog=1", data=data).status_code, 400)
        self.assertEqual(self.client.post("/accounts/testuser?dialog=1", data={"csrf": "bad"}).status_code, 400)
        viewer = self.fixture.client("testuser")
        for path in ("/accounts", "/accounts/admin?dialog=1"):
            self.assertEqual(viewer.get(path).status_code, 403)
        for suffix in ("", "/reset", "/unlock"):
            self.assertEqual(viewer.post("/accounts/admin" + suffix + "?dialog=1", data={"csrf": "ui-csrf"}).status_code, 403)


class PgContracts(unittest.TestCase):
    def setUp(self):
        self.fixture = UiFixture()
        self.addCleanup(self.fixture.close)
        self.client = self.fixture.client()

    def nodes(self, path, client=None):
        response = (client or self.client).get(path)
        self.assertEqual(response.status_code, 200, path)
        return Document(response.text).all()

    def test_role_rows_have_explicit_privilege_and_access_buttons(self):
        nodes = self.nodes("/postgres")
        views = [n for n in nodes if "data-role-url" in n.attrs]
        self.assertTrue(views)
        for node in views:
            self.assertEqual((node.tag, node.attrs["data-bs-target"]), ("button", "#pg-role-privileges"))
            self.assertEqual(node.text().strip(), "查看權限")
        grants = [n for n in nodes if "data-pg-role" in n.attrs]
        self.assertEqual({n.attrs["data-pg-role"] for n in grants}, {"app_user", "app_role"})   # never protected roles
        self.assertTrue(all(n.text().strip() == "設定存取權限" and n.attrs["data-bs-target"] == "#pg-access" for n in grants))
        dialog = next(n for n in nodes if n.attrs.get("id") == "pg-access")
        self.assertTrue(any(n.attrs.get("data-pg-preview") for n in dialog.all()))

    def test_object_scope_is_links_not_a_form_and_privileges_are_grouped(self):
        nodes = self.nodes("/postgres?view=objects&database=app_db&kind=table&schema=public")
        bar = next(n for n in nodes if "cc-scope-bar" in n.attrs.get("class", "").split())
        links = [n.attrs["href"] for n in bar.all() if n.tag == "a"]
        self.assertTrue(any("database=other_db" in h for h in links))
        self.assertTrue(any("schema=other" in h for h in links))
        self.assertTrue(any("kind=sequence" in h for h in links))
        self.assertFalse([n for n in bar.all() if n.tag in ("input", "select", "form")])
        self.assertFalse(any(n.attrs.get("id") == "pg-object-scope" for n in nodes))
        cell = next(n for n in nodes if "cc-acl-cell" in n.attrs.get("class", "").split())
        self.assertIn("app_role", cell.text())
        self.assertIn("USAGE", cell.text())
        dialog = next(n for n in nodes if n.attrs.get("id") == "pg-object-privileges")
        self.assertEqual([n.attrs["value"] for n in dialog.all() if n.attrs.get("name") == "object_id"], ["101"])
        batch = [n for n in nodes if "data-pg-batch" in n.attrs]
        self.assertEqual(len(batch), 1)
        self.assertIn("批次設定權限", batch[0].text())

    def test_requests_open_in_dialogs_with_decisions_only_for_other_approvers(self):
        nodes = self.nodes("/postgres?view=requests")
        rid = self.fixture.pg_request
        button = next(n for n in nodes if n.attrs.get("data-bs-target") == f"#pg-req-{rid}")
        self.assertEqual(button.text().strip(), "審核申請")
        dialog = next(n for n in nodes if n.attrs.get("id") == f"pg-req-{rid}")
        self.assertTrue(any(n.attrs.get("value") == "approve" for n in dialog.all()))
        self.assertTrue(any(n.tag == "pre" for n in dialog.all()))
        auth.update("testuser", roles=["requester", "approver"])
        nodes = self.nodes("/postgres?view=requests", self.fixture.client("testuser"))
        dialog = next(n for n in nodes if n.attrs.get("id") == f"pg-req-{rid}")
        self.assertFalse(any(n.attrs.get("value") == "approve" for n in dialog.all()))
        self.assertTrue(any(n.attrs.get("value") == "cancel" for n in dialog.all()))
        auth.update("testuser", roles=["viewer"])

    def test_requester_sees_request_fields_and_submit_label(self):
        auth.update("testuser", roles=["requester"])
        client = self.fixture.client("testuser")
        for path, dialog_id in (("/postgres", "pg-create_user"), ("/postgres", "pg-access"), ("/postgres?view=databases", "pg-privileges"),
                                ("/postgres?view=objects", "pg-object-privileges")):
            with self.subTest(path=path, dialog=dialog_id):
                dialog = next(n for n in self.nodes(path, client) if n.attrs.get("id") == dialog_id)
                names = {n.attrs.get("name") for n in dialog.all()}
                self.assertTrue({"reason", "ticket"} <= names)
                submit = next(n for n in dialog.all() if n.tag == "button" and n.attrs.get("type") == "submit")
                self.assertEqual(submit.text().strip(), "送出申請")
        auth.update("testuser", roles=["approver"])
        nodes = self.nodes("/postgres", self.fixture.client("testuser"))
        self.assertFalse(any(n.attrs.get("id") == "pg-access" for n in nodes))
        self.assertFalse(any("data-pg-role" in n.attrs for n in nodes))
        auth.update("testuser", roles=["viewer"])
        self.assertEqual(self.fixture.client("testuser").get("/postgres").status_code, 403)

    def test_role_names_explain_themselves_on_hover_and_focus(self):
        auth.update("testuser", roles=["requester", "approver", "breakglass"])
        for path in ("/accounts", "/account"):
            tags = [n for n in self.nodes(path) if "cc-tag-help" in n.attrs.get("class", "").split()]
            self.assertTrue(tags, path)
            for n in tags:
                self.assertEqual(n.attrs.get("data-bs-toggle"), "tooltip")
                self.assertEqual(n.attrs.get("tabindex"), "0")
                self.assertTrue(n.attrs.get("data-bs-title"))
                self.assertNotEqual(n.attrs.get("data-bs-title"), n.text().strip())
        auth.update("testuser", roles=["viewer"])


if __name__ == "__main__":
    unittest.main()
