"""Column filters must search all rows, retain URL state and respect local dates."""
import tempfile
import unittest
from html.parser import HTMLParser
from types import SimpleNamespace
from unittest.mock import patch
from zoneinfo import ZoneInfo
from urllib.parse import parse_qs, urlsplit

from app import auth, store
from app.config import Config
from app.tables import Column, Table
from app.web import create_app


class Controls(HTMLParser):
    def __init__(self, markup):
        super().__init__()
        self.inputs, self.selected, self.links = {}, {}, []
        self.select = None
        self.feed(markup)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == 'input':
            self.inputs[attrs.get('name')] = attrs.get('value', '')
        elif tag == 'select':
            self.select = attrs.get('name')
        elif tag == 'option' and 'selected' in attrs:
            self.selected[self.select] = attrs.get('value', '')
        elif tag == 'a':
            self.links.append(attrs)

    def handle_endtag(self, tag):
        if tag == 'select':
            self.select = None


class TableTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        class Settings(Config):
            data_dir = self.tmp.name
            users_file = ''
            secret_key = 'tables-tests'
            bootstrap_password = 'admin'
        with patch('app.web.make_executor', return_value=SimpleNamespace(clusters=lambda: {})):
            self.app = create_app(Settings)
        self.app.testing = True
        auth.update('admin', must_change=False)
        self.client = self.app.test_client()
        with self.client.session_transaction() as session:
            session.update(user='admin', ver=auth.get('admin').session_ver, csrf='test', tz='Asia/Taipei')

    def grid(self, args=None, zone='Asia/Taipei'):
        return Table([Column('id', 'ID', 'number'), Column('user', 'User'), Column('at', 'Time', 'date')],
                     args or {}, '/audit', ZoneInfo(zone), 'id', keep={'size':20})

    def test_numeric_ranges_and_sort_missing_last(self):
        rows = [{'id':10}, {'id':None}, {'id':2}, {'id':1}]
        self.assertEqual([r['id'] for r in self.grid().apply(rows)], [1,2,10,None])
        self.assertEqual([r['id'] for r in self.grid({'dir':'desc'}).apply(rows)], [10,2,1,None])
        self.assertEqual(self.grid({'f_id_from':'2', 'f_id_to':'9'}).apply(rows), [{'id':2}])

    def test_literal_contains_and_sql_injection(self):
        store.audit('a_100%', '', 'login')
        store.audit('another', '', 'login')
        grid = self.grid({'f_user':'_100%', 'sort':'id; DROP TABLE account', 'dir':'DESC;--'})
        rows = store.table_page(grid, 'audit_log', 1, 20)
        self.assertEqual([r['user'] for r in rows], ['a_100%'])
        self.assertIsNotNone(auth.get('admin'))
        self.assertEqual(grid.sort, 'id')
        self.assertEqual(grid.direction, 'asc')

    def test_local_day_boundaries_and_dst(self):
        for zone, day, start, end in [('Asia/Taipei','2026-12-05','2026-12-04T16:00:00+00:00','2026-12-05T15:59:59+00:00'),
                                     ('America/New_York','2026-03-08','2026-03-08T05:00:00+00:00','2026-03-09T03:59:59+00:00')]:
            with self.subTest(zone=zone):
                grid=self.grid({'f_at_from':day, 'f_at_to':day, 'f_user':zone},zone)
                rows=[{'id':1,'at':start,'user':zone},{'id':2,'at':end,'user':zone},{'id':3,'at':'2026-01-01T00:00:00Z','user':zone}]
                self.assertEqual(len(grid.apply(rows)),2)
                with store.conn() as c:
                    for row in rows:
                        c.execute('INSERT INTO audit_log(at,user,action) VALUES(?,?,?)',(row['at'],zone,'check'))
                matches=store.table_page(grid,'audit_log',1,20)
                self.assertEqual(len(matches),2)

    def test_full_dataset_filter_before_pagination_and_clamp(self):
        for i in range(60):
            store.audit('match' if i==0 else 'other', '', 'login')
        grid=self.grid({'f_user':'match'})
        rows=store.table_page(grid, 'audit_log', 999,20)
        self.assertEqual((len(rows),grid.page,grid.pages,grid.total),(1,1,1,1))

    def test_query_retention_sort_toggle_and_clear(self):
        grid=self.grid({'f_user':'A&B', 'f_id_from':'2', 'sort':'user','dir':'asc'})
        head=grid.heads[1]
        query=parse_qs(urlsplit(head['url']).query)
        self.assertEqual(query['dir'],['desc'])
        self.assertEqual(query['f_user'],['A&B'])
        self.assertNotIn('f_user',dict(head['hidden']))
        self.assertIn('f_id_from',dict(head['hidden']))
        query=parse_qs(urlsplit(grid.clear).query)
        self.assertEqual(query,{'size':['20'],'sort':['user'],'dir':['asc']})

    def test_invalid_ranges_return_useful_error(self):
        for args in ({'f_id_from':'NaN'},{'f_id_from':'8','f_id_to':'2'},{'f_at_from':'bad'},{'f_at_to':'9999-12-31'}):
            with self.subTest(args=args), self.assertRaises((ValueError,OverflowError)):
                self.grid(args)
        r=self.client.get('/audit?f_at_from=bad')
        self.assertEqual(r.status_code,400)

    def test_routes_render_with_filters_and_paging(self):
        store.audit('admin','','login')
        for url in ('/', '/accounts?f_name=admin','/jobs?sort=id&dir=asc','/audit?page=999&f_user=admin','/olddata'):
            with self.subTest(url=url):
                r=self.client.get(url)
                self.assertEqual(r.status_code,200,r.text[:300])
                self.assertIn('cc-funnel',r.text)
        self.assertIn('f_user',self.client.get('/audit?f_user=admin').text)

    def test_filter_controls_retain_values_and_clear_links_work(self):
        response = self.client.get('/accounts?f_name=admin&f_status=active&sort=name&dir=desc')
        self.assertEqual(response.status_code, 200)
        controls = Controls(response.text)
        self.assertEqual(controls.inputs['f_name'], 'admin')
        self.assertEqual(controls.selected['f_status'], 'active')
        chips = [a for a in controls.links if a.get('class') == 'cc-chip']
        self.assertEqual(len(chips), 2)
        for link in controls.links:
            self.assertNotIn('built-in method', link.get('href', ''))
        for chip in chips:
            cleared = self.client.get(chip['href'])
            self.assertEqual(cleared.status_code, 200)
            remaining = [a for a in Controls(cleared.text).links if a.get('class') == 'cc-chip']
            self.assertEqual(len(remaining), 1)
            query = parse_qs(urlsplit(chip['href']).query)
            self.assertEqual(query['sort'], ['name'])
            self.assertEqual(query['dir'], ['desc'])
        response = self.client.get('/jobs?f_id_from=2&f_id_to=10&f_created_at_from=2026-12-01&f_created_at_to=2026-12-05')
        self.assertEqual(response.status_code, 200)
        controls = Controls(response.text)
        for key, value in {'f_id_from':'2', 'f_id_to':'10', 'f_created_at_from':'2026-12-01',
                           'f_created_at_to':'2026-12-05'}.items():
            self.assertEqual(controls.inputs[key], value)

    def test_jobs_filter_searches_beyond_old_limit(self):
        with store.conn() as c:
            for i in range(205):
                c.execute("INSERT INTO job(cluster, created_at, user, status, target_type,node) VALUES(?,?,?,?,?,?)",
                          ('test','2026-12-05T00:00:00Z','early' if i==0 else 'later','succeeded','latest','node'))
        r=self.client.get('/jobs?f_user=early')
        self.assertEqual(r.status_code,200)
        self.assertIn('/jobs/1"',r.text)
        self.assertNotIn('/jobs/205"',r.text)
        r=self.client.get('/jobs?f_target=最新')
        self.assertIn('/jobs/205"',r.text)
        r=self.client.get('/accounts?f_roles=管理員')
        self.assertIn('data-account-url="/accounts/admin?dialog=1"',r.text)


if __name__ == '__main__':
    unittest.main()
