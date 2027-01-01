import copy
import hashlib
import importlib.util
import json
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch


source = Path(__file__).resolve().parents[1] / 'crawling/koreatech_article/notice_parity.py'
spec = importlib.util.spec_from_file_location('notice_parity', source)
parity = importlib.util.module_from_spec(spec)
with patch.dict(sys.modules, config=SimpleNamespace(MYSQL_CONFIG={'host': 'localhost'},
                                                     BATCH_CONFIG={'notice_batch_token': 'private-token'})):
    spec.loader.exec_module(parity)


def article(article_id, board=5, content='본문', deleted=0, title='공지'):
    return {
        'id': article_id, 'board_id': board, 'post': 0 if board == 9 else article_id + 100,
        'title': title, 'author': '학생처', 'hit': 7, 'portal_hit': 4,
        'registered_at': '2026-12-31 23:59:59', 'updated_at': '2027-01-01 00:00:00',
        'is_deleted': deleted, 'is_notice': 1, 'url': 'https://portal.example/notice',
        'content_null': content is None, 'content_hash': None if content is None else
        hashlib.sha256(content.encode('utf-8')).hexdigest(),
        'content': content,
    }


class Cursor:
    def __init__(self, connection):
        self.connection = connection
        self.result = []

    def __enter__(self):
        return self

    def __exit__(self, *_):
        pass

    def execute(self, sql, params=None):
        self.connection.queries.append((sql, params))
        if 'SHA2(a.content' in sql:
            self.result = [{key: value for key, value in row.items() if key != 'content'}
                           for row in self.connection.articles.values()]
        elif 'FROM article_attachments' in sql:
            self.result = [item for item in self.connection.attachments
                           if item['article_id'] in self.connection.articles]
        elif 'SELECT id, content FROM new_articles' in sql:
            self.result = [{'id': article_id, 'content': self.connection.articles[article_id]['content']}
                           for article_id in params]
        else:
            self.result = []

    def fetchall(self):
        return self.result


class Connection:
    def __init__(self, articles, attachments):
        self.articles = copy.deepcopy(articles)
        self.attachments = copy.deepcopy(attachments)
        self.queries = []
        self.rolled_back = False
        self.closed = False

    def cursor(self):
        return Cursor(self)

    def rollback(self):
        self.rolled_back = True

    def close(self):
        self.closed = True


class Response:
    def __init__(self, body=None, status=200):
        self.body = {'accepted': True, 'ready': True} if body is None else body
        self.status_code = status
        self.content = json.dumps(self.body).encode('utf-8')

    def json(self):
        return self.body


class ParityTests(unittest.TestCase):
    def setUp(self):
        self.temp = self.enterContext(TemporaryDirectory())
        self.directory = Path(self.temp) / 'checkpoint'
        self.articles = {1: article(1), 2: article(2, board=9, content=None)}
        self.attachments = [{'article_id': 1, 'name': '첨부', 'url': 'https://example/file',
                             'sha256': 'a' * 64}]
        self.connections = []
        self.calls = []
        self.clock = 2_000_000_000_000_000_000
        self.statuses = []
        self.probed = []
        self.db = self.enterContext(patch.object(parity.pymysql, 'connect', side_effect=self.connect))
        self.http = self.enterContext(patch.object(parity.requests, 'post', side_effect=self.send))
        self.time = self.enterContext(patch.object(parity.time, 'time_ns', side_effect=self.now))

    def now(self):
        self.clock += 1_000_000_000
        return self.clock

    def connect(self, **kwargs):
        self.assertEqual(kwargs['charset'], 'utf8mb4')
        self.assertFalse(kwargs['autocommit'])
        self.assertEqual((kwargs['connect_timeout'], kwargs['read_timeout'],
                          kwargs['write_timeout']), (5, 60, 30))
        connection = Connection(self.articles, self.attachments)
        self.connections.append(connection)
        return connection

    def send(self, url, **kwargs):
        self.assertEqual(url, parity.ENDPOINT)
        self.assertEqual(kwargs['headers']['Authorization'], 'Bearer private-token')
        self.assertFalse(kwargs['allow_redirects'])
        payload = json.loads(kwargs['data'])
        self.calls.append(payload)
        self.assertLessEqual(len(kwargs['data']), parity.MAX_BYTES)
        if payload.get('probe'):
            return Response({'posts': self.probed})
        return self.statuses.pop(0) if self.statuses else Response()

    def run_parity(self, full=False):
        return parity.run(full=full, state_dir=self.directory)

    def delivered(self):
        return [item for item in self.calls if 'rows' in item]

    def test_bootstrap_incremental_heartbeat_and_raw_canonical_values(self):
        first = self.run_parity()
        payload = self.delivered()[0]
        self.assertEqual((payload['base'], payload['revision'], payload['page'], payload['final'], payload['full']),
                         (0, first, 0, True, True))
        self.assertEqual(payload['counts'], {'5': 1, '6': 0, '7': 0, '8': 0, '9': 1, '12': 0, '13': 0})
        notice, bcsd = payload['rows']
        self.assertEqual(set(notice), {'id', 'board_id', 'post', 'title', 'author', 'hit', 'portal_hit',
                                      'registered_at', 'updated_at', 'is_deleted', 'is_notice',
                                      'content', 'url', 'attachments'})
        self.assertEqual((notice['registered_at'], notice['updated_at']),
                         ('2026-12-31 23:59:59', '2027-01-01 00:00:00'))
        self.assertEqual(bcsd['author'], 'BCSD Lab')
        self.assertEqual(bcsd['post'], 0)
        self.assertIsNone(bcsd['content'])
        self.assertEqual(notice['attachments'], [{'name': '첨부', 'url': 'https://example/file',
                                                   'sha256': 'a' * 64}])
        second = self.run_parity()
        self.assertEqual(self.calls[1], {'probe': True})
        self.assertEqual(self.delivered()[1], {'base': first, 'revision': second, 'page': 0,
                                               'final': True, 'full': False, 'rows': [],
                                               'counts': payload['counts']})
        self.assertTrue(all(c.closed and c.rolled_back for c in self.connections))
        self.assertIn('WITH CONSISTENT SNAPSHOT, READ ONLY', self.connections[0].queries[1][0])
        self.assertIn("'%Y-%m-%d %H:%i:%s'", self.connections[0].queries[2][0])

    def test_changed_fields_deletions_attachment_correction_and_probe_replay(self):
        first = self.run_parity()
        self.articles[1]['is_deleted'] = 1
        self.articles[2]['title'] = '수정'
        self.attachments[0]['name'] = '새 첨부'
        self.probed = [{'board_id': 5, 'post': 101}]
        second = self.run_parity()
        delta = self.delivered()[-1]
        self.assertEqual((delta['base'], delta['revision'], delta['full']), (first, second, False))
        self.assertEqual([row['id'] for row in delta['rows']], [1, 2])
        self.assertEqual(delta['counts']['5'], 0)
        self.assertEqual(delta['rows'][0]['attachments'][0]['name'], '새 첨부')
        self.probed = [{'board_id': 9, 'post': 0}]
        self.run_parity()
        self.assertEqual([row['id'] for row in self.delivered()[-1]['rows']], [2])

    def test_probe_missing_post_forces_full_and_pending_ready_still_checkpoints(self):
        first = self.run_parity()
        self.probed = [{'board_id': 8, 'post': 900}]
        self.statuses = [Response({'accepted': True, 'ready': False})]
        second = self.run_parity()
        self.assertGreater(second, first)
        self.assertEqual(self.delivered()[-1]['base'], 0)
        self.assertTrue(self.delivered()[-1]['full'])
        self.assertEqual(parity.read_state(self.directory / 'state.json')['revision'], second)
        self.probed = []
        self.run_parity()
        self.assertEqual(self.delivered()[-1]['base'], second)
        self.assertFalse(self.delivered()[-1]['full'])

    def test_hard_removed_row_and_missing_checkpoint_force_full(self):
        self.run_parity()
        del self.articles[1]
        self.run_parity()
        delta = self.delivered()[-1]
        self.assertEqual((delta['base'], delta['full'], [row['id'] for row in delta['rows']]), (0, True, [2]))
        (self.directory / 'state.json').unlink()
        self.run_parity()
        self.assertTrue(self.delivered()[-1]['full'])
        self.assertEqual(self.delivered()[-1]['base'], 0)

    def test_409_or_ambiguous_failure_sets_full_replay_without_advancing_base(self):
        first = self.run_parity()
        self.articles[1]['title'] = '정정'
        self.statuses = [Response(status=409)]
        with self.assertRaises(RuntimeError):
            self.run_parity()
        checkpoint = parity.read_state(self.directory / 'state.json')
        self.assertEqual(checkpoint['revision'], first)
        self.assertTrue(checkpoint['force_full'])
        self.run_parity()
        replay = self.delivered()[-1]
        self.assertEqual((replay['base'], replay['full']), (0, True))
        self.assertEqual([row['id'] for row in replay['rows']], [1, 2])
        self.assertFalse(parity.read_state(self.directory / 'state.json')['force_full'])

    def test_page_limits_final_only_after_last_and_partial_failure_resets(self):
        self.articles = {article_id: article(article_id, content='x' * 2000)
                         for article_id in range(1, 260)}
        self.statuses = [Response(), Response(status=503)]
        with self.assertRaises(RuntimeError):
            self.run_parity()
        self.assertFalse((self.directory / 'state.json').exists())
        sent = self.delivered()
        self.assertEqual([payload['page'] for payload in sent], [0, 1])
        self.assertEqual([payload['final'] for payload in sent], [False, True])
        self.assertEqual(len(sent[0]['rows']), 250)
        self.statuses = []
        self.calls.clear()
        self.run_parity()
        sent = self.delivered()
        self.assertEqual([payload['final'] for payload in sent], [False, True])
        self.assertEqual(len(sent[1]['rows']), 9)

    def test_byte_budget_splits_before_row_limit(self):
        rows = [{'id': 1, 'content': 'x' * 500000},
                {'id': 2, 'content': 'y' * 500000}]
        batches = list(parity.pages(rows, {'5': 2}, 10, 11, False))
        self.assertEqual([len(batch['rows']) for batch in batches], [1, 1])
        self.assertEqual([batch['final'] for batch in batches], [False, True])
        self.assertTrue(all(len(parity.encode(batch)) <= parity.MAX_BYTES for batch in batches))

    def test_request_byte_limit_large_single_row_and_rejected_ack(self):
        self.articles = {1: article(1, content='x' * (parity.MAX_BYTES + 1))}
        with self.assertRaises(ValueError):
            self.run_parity()
        self.assertFalse(self.calls)
        self.articles[1]['content'] = '본문'
        self.articles[1]['content_hash'] = hashlib.sha256('본문'.encode()).hexdigest()
        self.statuses = [Response({'accepted': False})]
        with self.assertRaises(RuntimeError):
            self.run_parity()
        self.assertFalse((self.directory / 'state.json').exists())

    def test_rejected_ack_after_checkpoint_forces_full(self):
        first = self.run_parity()
        self.statuses = [Response({'accepted': True})]
        with self.assertRaises(RuntimeError):
            self.run_parity()
        checkpoint = parity.read_state(self.directory / 'state.json')
        self.assertEqual(checkpoint['revision'], first)
        self.assertTrue(checkpoint['force_full'])

    def test_failed_read_before_delivery_keeps_incremental_checkpoint(self):
        first = self.run_parity()
        with patch.object(parity, 'snapshot', side_effect=TimeoutError):
            with self.assertRaises(TimeoutError):
                self.run_parity()
        checkpoint = parity.read_state(self.directory / 'state.json')
        self.assertEqual(checkpoint['revision'], first)
        self.assertFalse(checkpoint['force_full'])
        self.run_parity()
        self.assertEqual(self.delivered()[-1]['base'], first)

    def test_invalid_probe_and_lock_rejects_without_delivery(self):
        self.run_parity()
        self.probed = [{'board_id': 5, 'post': -1}]
        with self.assertRaises(ValueError):
            self.run_parity()
        self.assertFalse(parity.read_state(self.directory / 'state.json')['force_full'])
        self.probed = []
        self.calls.clear()
        self.run_parity()
        self.assertIn({'probe': True}, self.calls)
        self.calls.clear()
        with patch.object(parity.fcntl, 'flock', side_effect=BlockingIOError):
            self.assertIsNone(self.run_parity())
        self.assertFalse(self.calls)
        self.assertEqual(self.db.call_count, 2)


if __name__ == '__main__':
    unittest.main()
