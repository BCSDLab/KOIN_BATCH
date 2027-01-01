"""Offline regressions for portal WAF integration; no real config is imported."""
import importlib.util
import io
import json
import sqlite3
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

import requests

ROOT = Path(__file__).resolve().parents[1] / 'crawling'
CONFIG = ModuleType('config')
CONFIG.PORTAL_CONFIG = {'id': 'synthetic-user', 'pw': 'synthetic-password', 'ip': '192.0.2.1'}
CONFIG.MYSQL_CONFIG = CONFIG.BATCH_CONFIG = CONFIG.REDIS_CONFIG = {}
DINING_COOKIES = {'JSESSIONID': 'dining-session', '__KSMSID__': 'sso-session', 'KHANUSER': 'dining-user'}


def load_module(folder, name, **imports):
    spec = importlib.util.spec_from_file_location(f'waf_{folder}_{name}', ROOT / folder / f'{name}.py')
    module = importlib.util.module_from_spec(spec)
    with patch.dict(sys.modules, {'config': CONFIG, **imports}):
        spec.loader.exec_module(module)
    return module


def cookie_jar(authenticated=True):
    jar = requests.cookies.RequestsCookieJar()
    for name, value, domain in [
        ('JSESSIONID', 'portal-session', 'portal.koreatech.ac.kr'),
        ('JSESSIONID', 'dining-session', 'kut90.koreatech.ac.kr'),
        ('__KSMSID__', 'sso-session', '.koreatech.ac.kr'),
        ('KHANUSER', 'dining-user', 'kut90.koreatech.ac.kr'),
        ('ASP.NET_SessionId', 'job-session', 'job.koreatech.ac.kr'),
        ('mauth', 'job-auth', 'job.koreatech.ac.kr'),
        ('hn_ck_login', 'job-login', 'job.koreatech.ac.kr'),
    ]:
        jar.set(name, value, domain=domain)
    if authenticated:
        jar.set('userEmpno', 'employee', domain='.koreatech.ac.kr')
    return jar


def response(text):
    result = requests.Response()
    result.status_code = 200
    result._content = text.encode()
    result.encoding = 'utf-8'
    return result


class WafCrawlingTests(unittest.TestCase):
    def setUp(self):
        # Fail closed on any HTTP call not explicitly replaced by a fixture.
        self.enterContext(patch.object(requests.sessions.Session, 'request', side_effect=AssertionError('Unexpected network call')))
        blocked = lambda: Mock(side_effect=AssertionError('Unexpected external service call'))
        self.portal = load_module('koreatech_portal', 'login_v2')
        self.article_login = load_module('koreatech_article', 'login_v2')
        self.dining = load_module('koreatech_portal', 'dining', login_v2=self.portal,
                                  pymysql=SimpleNamespace(connect=blocked()), redis=SimpleNamespace(StrictRedis=blocked()))
        self.article = load_module('koreatech_article', 'article', login_v2=self.article_login,
            pymysql=SimpleNamespace(connect=blocked()),
            delete_article=SimpleNamespace(delete_article=blocked()),
            table=SimpleNamespace(replace_table=blocked(), upload_txt=blocked()),
            login=SimpleNamespace(get_jwt_token=blocked()),
            slack_notice=SimpleNamespace(filter_nas=blocked(), notice_to_slack=blocked(),
                BUS_TIMETABLE_TITLE_PATTERN='', COOP_BUSINESS_HOURS_TITLE_PATTERN='', LECTURE_REGISTRATION_TITLE_PATTERN=''))
        self.output = io.StringIO()
        self.enterContext(redirect_stdout(self.output))
        self.enterContext(redirect_stderr(self.output))

    def run_login(self, module, body, authenticated=True):
        session = requests.Session()
        session.cookies = cookie_jar(authenticated)
        # Exercise parsing and cookie selection without prescribing an HTTP verb.
        with patch.object(session, 'request', return_value=response(body)), \
             patch.object(module.requests, 'session', return_value=session):
            return (module.portal_login if module is self.portal else module.login)()

    def test_both_logins_accept_json_whitespace(self):
        for module in (self.portal, self.article_login):
            with self.subTest(module=module.__name__):
                cookies = self.run_login(module, '{\n  "result" : "true"\n}')
                self.assertEqual(cookies.get('userEmpno'), 'employee')

    def test_both_logins_reject_failure_without_disclosing_response_or_credentials(self):
        for module in (self.portal, self.article_login):
            for body in (json.dumps({'result': 'false', 'detail': 'private-response synthetic-user synthetic-password'}),
                         '<html>private-response synthetic-user synthetic-password</html>'):
                with self.subTest(module=module.__name__, body=body):
                    with self.assertRaises(ConnectionError) as error:
                        self.run_login(module, body)
                    visible = str(error.exception) + self.output.getvalue()
                    for secret in ('private-response', 'synthetic-user', 'synthetic-password', body):
                        self.assertNotIn(secret, visible)

    def test_both_logins_require_user_empno(self):
        for module in (self.portal, self.article_login):
            with self.subTest(module=module.__name__):
                with self.assertRaises(ConnectionError):
                    self.run_login(module, '{"result":"true"}', authenticated=False)

    def test_both_logins_hide_credentials_in_transport_errors(self):
        for module in (self.portal, self.article_login):
            with self.subTest(module=module.__name__):
                session = Mock()
                session.get.side_effect = requests.Timeout('login_pwd=synthetic-password')
                with patch.object(module.requests, 'session', return_value=session):
                    with self.assertRaises(ConnectionError) as error:
                        (module.portal_login if module is self.portal else module.login)()
                self.assertNotIn('synthetic-password', str(error.exception))
                self.assertTrue(error.exception.__suppress_context__)

    def test_worker_cutover_preserves_private_boards_and_rollback_restores_public_boards(self):
        def names(include_public):
            return [[b.name for b in self.article.get_seg(segment, include_public)] for segment in (1, 2)]
        self.assertEqual(names(False), [['취업공지'], ['현장실습공지', '학생생활']])
        self.assertEqual(names(True), [['일반공지', '장학공지', '취업공지'], ['학사공지', '현장실습공지', '학생생활']])

    def test_worker_cutover_can_skip_private_boards_and_keep_only_public(self):
        def names(include_public, include_private):
            return [[b.name for b in self.article.get_seg(segment, include_public, include_private)] for segment in (1, 2)]
        self.assertEqual(names(True, False), [['일반공지', '장학공지'], ['학사공지']])
        self.assertEqual(names(False, False), [[], []])
        self.assertEqual(names(False, True), [['취업공지'], ['현장실습공지', '학생생활']])

    def article_database(self):
        class Cursor(sqlite3.Cursor):
            def execute(self, sql, params=()):
                return super().execute(sql.replace('%s', '?'), params if isinstance(params, tuple) else (params,))

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                self.close()

        class Database(sqlite3.Connection):
            def cursor(self):
                return super().cursor(factory=Cursor)

        db = sqlite3.connect(':memory:', factory=Database)
        self.addCleanup(db.close)
        db.executescript("""
            ATTACH DATABASE ':memory:' AS koin;
            CREATE TABLE koin.new_articles(id INTEGER PRIMARY KEY, board_id, title, content, hit, is_notice);
            CREATE TABLE koin.new_koreatech_articles(article_id INTEGER UNIQUE, url, portal_num, author, registered_at,
                                                    portal_hit INTEGER DEFAULT 0);
            CREATE TABLE koin.article_attachments(id, name, url, hash, article_id, is_deleted);
        """)
        return db

    def test_job_notice_round_trips_supplementary_characters_and_quotes_without_new_alerts(self):
        db = self.article_database()
        slack = load_module('koreatech_article', 'slack_notice', pymysql=self.article.pymysql)
        board = self.article.Board(17, '취업공지', 'job_notice', True, True)
        board._id = 8
        host = 'https://job.koreatech.ac.kr'
        title = "IT's 채용 설명회 \U00020bb7"
        with patch.object(self.article, 'connection', db, create=True), patch.object(
            self.article, 'get_cookies', return_value={}
        ):
            for revision in ('신청', '일정 정정'):
                text = f"담당자 O'Neil \U0001d11e {revision}"
                html = (f'<head></head><span id="title">{title}</span><span id="wuser">취업팀</span>'
                        f'<span id="wdate">2026-09-28</span><div id="content">{text}</div>')
                with patch.object(requests, 'get', return_value=response(html)):
                    item = self.article.crawling_job_article(board, host, host + '/notice?num=37')
                self.assertTrue(self.article.update_db([item]))
                stored = db.execute('SELECT title, content, registered_at FROM koin.new_articles a '
                                    'JOIN koin.new_koreatech_articles k ON a.id=k.article_id').fetchall()
                self.assertEqual(len(stored), 1)
                self.assertEqual(stored[0][0], title)
                self.assertIn(text, stored[0][1])
                self.assertEqual(stored[0][2], '2026-09-28 00:00:00')
                self.assertEqual(slack.filter_nas(db, [item]), [])

    def test_rollback_does_not_add_the_portal_count_twice(self):
        db = self.article_database()
        db.executescript("""
            INSERT INTO koin.new_articles VALUES(100, 5, '공지', '본문', 7, 1);
            INSERT INTO koin.new_koreatech_articles VALUES(100, 'url', 15, '학생처', '2027-01-01', 20);
        """)
        item = self.article.Article('url', 5, 15, '공지', '정정', '학생처', 25, '2027-01-01', [], True)
        with patch.object(self.article, 'connection', db, create=True):
            self.assertTrue(self.article.update_db([item]))
        self.assertEqual(db.execute('SELECT hit, portal_hit FROM koin.new_articles a JOIN '
                                    'koin.new_koreatech_articles k ON a.id=k.article_id').fetchone(), (7, 25))

    def test_old_job_notices_do_not_reach_storage_or_notification_candidates(self):
        board = self.article.Board(17, '취업공지', 'job_notice', True, True)
        board._id = 8
        dates = ['2025-04-24', '2026-01-23', '2026-09-27 23:59:59', '2026-09-28', '2026-09-29']
        links = ''.join(f"""<tr><td><a onclick="openw('/notice?num={n}')">글</a></td></tr>"""
                        for n in range(1, len(dates) + 1))
        listing = response(f'<table id="tbody_list1"><tbody>{links}</tbody></table>')
        pages = [response('<head></head><span id="title">공지</span><span id="wuser">취업팀</span>'
                          f'<span id="wdate">{day}</span><div id="content">신청</div>') for day in dates]
        with patch.object(self.article, 'get_cookies', return_value={}), patch.object(
            requests, 'get', side_effect=[listing, *pages]
        ):
            result = self.article.crawling_job(board, 1)
        self.assertEqual([a.num for a in result], [4, 5])

    def test_job_login_page_cannot_trigger_an_empty_sync(self):
        board = self.article.Board(17, '취업공지', 'job_notice', True, True)
        with patch.object(self.article, 'get_cookies', return_value={}), patch.object(
            requests, 'get', return_value=response('<html>Login required</html>')
        ), self.assertRaisesRegex(ValueError, '취업공지 목록'):
            self.article.crawling_job(board, 1)

    def test_withdrawal_keeps_old_job_notices_and_does_not_filter_other_boards(self):
        deletion = load_module('koreatech_article', 'delete_article')
        db = sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        db.executescript("""
            CREATE TABLE new_articles(id INTEGER PRIMARY KEY, board_id, is_deleted);
            CREATE TABLE new_koreatech_articles(article_id, url, registered_at);
            INSERT INTO new_articles VALUES (1,8,0),(2,8,0),(3,8,0),(4,5,0);
            INSERT INTO new_koreatech_articles VALUES
              (1,'old','2026-09-27 23:59:59'),(2,'boundary','2026-09-28 00:00:00'),
              (3,'current','2026-09-29 13:00:00'),(4,'other','2025-01-01 00:00:00');
        """)
        for board_id, articles, start, expected in [
            (8, [], self.article.JOB_NOTICE_START_DATE, ['boundary', 'current']),
            (8, [SimpleNamespace(id=3)], self.article.JOB_NOTICE_START_DATE, ['boundary']),
            (5, [], None, ['other']),
        ]:
            sql, params = deletion.make_sql(board_id, articles, start)
            self.assertEqual([r[1] for r in db.execute(sql.replace('%s', '?'), params)], expected)

    def test_rolled_back_article_does_not_process_attachments_or_report_success(self):
        connection = Mock()
        connection.cursor.return_value.execute.side_effect = RuntimeError('write failed')
        article = SimpleNamespace(title='notice', content='body', registered_at='2026-12-31',
                                  board_id=5, num=37)
        with patch.object(self.article, 'connection', connection, create=True):
            self.assertFalse(self.article.update_db([article]))
        connection.rollback.assert_called_once()
        connection.commit.assert_not_called()
        self.assertEqual(connection.cursor.return_value.execute.call_count, 1)

    def test_failed_withdrawal_prevents_batch_completion(self):
        deletion = load_module('koreatech_article', 'delete_article')
        connection = MagicMock()
        cursor = connection.cursor.return_value.__enter__.return_value
        cursor.fetchall.return_value = [(1, 'https://portal.koreatech.ac.kr/')]
        connection.commit.side_effect = RuntimeError('withdrawal failed')
        with self.assertRaisesRegex(RuntimeError, 'withdrawal failed'), patch.object(
            requests, 'get', return_value=response('/eXPortal/ctt/css/error.css')
        ):
            deletion.delete_article(connection, 5, [], None)
        connection.rollback.assert_called_once()

    def test_slow_portal_read_reconnects_once_but_a_rejected_request_does_not(self):
        board = self.article.Board(14, '일반공지', 'general_notice', True, False)
        url = 'https://portal.koreatech.ac.kr/ctt/bb/bulletin?b=14'
        with patch.object(requests, 'get', side_effect=[requests.ReadTimeout(), response('ready')]) as get:
            self.assertEqual(self.article.get_board_page(board, url).text, 'ready')
            self.assertEqual(get.call_count, 2)
            for call in get.call_args_list:
                self.assertTrue(all(0 < seconds < 60 for seconds in call.kwargs['timeout']))
        with patch.object(requests, 'get', side_effect=requests.ConnectTimeout()) as get:
            with self.assertRaisesRegex(ConnectionError, '시간 초과'):
                self.article.get_board_page(board, url)
            self.assertEqual(get.call_count, 2)
        rejected = response('permission required')
        rejected.status_code = 403
        with patch.object(requests, 'get', return_value=rejected) as get:
            with self.assertRaises(requests.HTTPError):
                self.article.get_board_page(board, url)
            get.assert_called_once()

    def test_article_reports_missing_cookies_only_for_authenticated_boards(self):
        board = self.article.Board(17, '취업공지', 'job_notice', True, True)
        with patch.object(self.article, 'login_cookie', {}, create=True):
            with self.assertRaisesRegex(ConnectionError, '게시판 로그인 쿠키 누락'):
                self.article.get_cookies(board)
            board.need_login = False
            self.assertIsNone(self.article.get_cookies(board))

    def test_article_login_selects_portal_session_with_duplicate_cookie_names(self):
        cookies = self.run_login(self.article_login, '{"result":"true"}')
        self.assertEqual(cookies['JSESSIONID'], 'portal-session')

    def test_dining_sends_khanuser(self):
        with patch.object(self.dining.requests, 'request', return_value=response('<Root><Parameter id="ErrorCode">0</Parameter></Root>')) as send:
            self.dining.send_request(DINING_COOKIES, '2026-10-26', 'lunch', '한식', 'Campus1')
        self.assertEqual(send.call_args.kwargs['cookies'], DINING_COOKIES)

    def test_dining_missing_error_code_raises_connection_error(self):
        with patch.object(self.dining.requests, 'request', return_value=response('<html>WAF challenge</html>')):
            with self.assertRaises(ConnectionError):
                self.dining.send_request(DINING_COOKIES, '2026-10-26', 'lunch', '한식', 'Campus1')

    def test_dining_skips_incomplete_cache_and_validates_before_writing(self):
        for missing in DINING_COOKIES:
            with self.subTest(missing=missing):
                cache = Mock()
                cache.get.side_effect = lambda name: None if name == missing else b'cached'
                events = []
                cache.set.side_effect = lambda name, value: events.append(('write', name, value))
                def validate(cookies, *args):
                    events.append(('validate', cookies.copy()))
                with patch.object(self.dining, 'redis_client', cache), \
                     patch.object(self.dining, 'portal_login', return_value=cookie_jar()), \
                     patch.object(self.dining, 'send_request', side_effect=validate):
                    result = self.dining.get_cookie()
                self.assertEqual(result, DINING_COOKIES)
                self.assertEqual(events[0], ('validate', DINING_COOKIES))
                self.assertCountEqual(events[1:], [('write', k, v) for k, v in DINING_COOKIES.items()])

    def test_dining_never_caches_new_cookies_that_fail_validation(self):
        cache = Mock()
        cache.get.return_value = None
        with patch.object(self.dining, 'redis_client', cache), \
             patch.object(self.dining, 'portal_login', return_value=cookie_jar()) as login, \
             patch.object(self.dining, 'send_request', side_effect=ConnectionError('invalid session')):
            with self.assertRaises(ConnectionError):
                self.dining.get_cookie()
        login.assert_called_once()
        cache.set.assert_not_called()

    def test_article_skips_non_article_rows_and_processes_openw_relative_links(self):
        for ignored in ('<td>No anchor</td>', '<td><a onclick="urllink(\'242\',\'https://example.org\')">External</a></td>'):
            with self.subTest(ignored=ignored):
                html = '<table id="tbody_list1"><tbody><tr>' + ignored + '</tr><tr><td><a onclick="openw(\'/Community/Notice/NoticeView.aspx?num=42\')">Notice</a></td></tr></tbody></table>'
                board = self.article.Board(17, '취업공지', 'job_notice', True, True)
                found = SimpleNamespace(num=42)
                with patch.object(self.article, 'get_cookies', return_value={}), \
                     patch.object(self.article.requests, 'get', return_value=response(html)), \
                     patch.object(self.article, 'crawling_job_article', return_value=found) as fetch:
                    articles = self.article.crawling_job(board, 1)
                self.assertEqual(articles, [found])
                fetch.assert_called_once_with(board, 'https://job.koreatech.ac.kr', 'https://job.koreatech.ac.kr/Community/Notice/NoticeView.aspx?num=42')


if __name__ == '__main__':
    unittest.main()
