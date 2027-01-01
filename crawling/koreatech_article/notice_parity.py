"""Replicate a consistent MySQL notice snapshot to the dedicated notice D1 table.

Run once per minute (or with --full for bootstrap); this does not crawl the portal.
"""
import argparse
import fcntl
import hashlib
import json
import os
import stat
import sys
import tempfile
import time
from pathlib import Path

import pymysql
import requests

from config import BATCH_CONFIG, MYSQL_CONFIG


ENDPOINT = 'https://koin-notice-batch.bcsdlab.workers.dev/internal/notice-parity'
STATE_DIR = Path('/var/lib/koin-notice-parity')
BOARDS = (5, 6, 7, 8, 9, 12, 13)
MAX_ROWS = 250
MAX_BYTES = 900 * 1024
STATE_VERSION = 1


class DeliveryRejected(RuntimeError):
    def __init__(self, status_code):
        self.status_code = status_code
        super().__init__('HTTP {}'.format(status_code))


# DATE_FORMAT happens in MySQL, not in Python: DATETIME and TIMESTAMP values
# retain the database session's raw wall-clock representation.
METADATA_SQL = """
    SELECT a.id, a.board_id,
           CASE WHEN a.board_id = 9 THEN 0 ELSE k.portal_num END AS post,
           a.title,
           k.author,
           a.hit, COALESCE(k.portal_hit, 0) AS portal_hit,
           DATE_FORMAT(COALESCE(k.registered_at, a.created_at), '%Y-%m-%d %H:%i:%s') AS registered_at,
           DATE_FORMAT(a.updated_at, '%Y-%m-%d %H:%i:%s') AS updated_at,
           CASE WHEN a.is_deleted = 1 OR COALESCE(k.is_deleted, 0) = 1 THEN 1 ELSE 0 END AS is_deleted,
           a.is_notice, k.url,
           a.content IS NULL AS content_null,
           SHA2(a.content, 256) AS content_hash
    FROM new_articles a
    LEFT JOIN new_koreatech_articles k ON k.article_id = a.id
    WHERE a.board_id IN (5, 6, 7, 8, 9, 12, 13)
    ORDER BY a.id
"""
ATTACHMENTS_SQL = """
    SELECT t.article_id, t.name, t.url, LOWER(HEX(t.hash)) AS sha256
    FROM article_attachments t
    JOIN new_articles a ON a.id = t.article_id
    WHERE a.board_id IN (5, 6, 7, 8, 9, 12, 13) AND t.is_deleted = 0
    ORDER BY t.article_id, t.hash, t.name, t.url
"""


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'), allow_nan=False).encode('utf-8')


def protected_directory(path):
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = path.stat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise RuntimeError('Parity state directory must be private and owned by this user')


def read_state(path):
    try:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError('Unsafe parity state')
        with path.open('r', encoding='utf-8') as stream:
            value = json.load(stream)
        if (value['version'] != STATE_VERSION or type(value['revision']) is not int
                or value['revision'] <= 0 or not isinstance(value['fingerprints'], dict)
                or type(value.get('force_full', False)) is not bool
                or any(not isinstance(key, str) or not key.isdigit() or
                       not isinstance(digest, str) or len(digest) != 64
                       for key, digest in value['fingerprints'].items())):
            raise ValueError('Invalid parity state')
        return value
    except FileNotFoundError:
        return None
    except (ValueError, KeyError, TypeError, UnicodeError):
        # A missing/unusable checkpoint cannot prove which IDs disappeared.
        return None


def save_state(path, revision, fingerprints, force_full=False):
    descriptor, temporary = tempfile.mkstemp(prefix='.state-', dir=str(path.parent))
    try:
        with os.fdopen(descriptor, 'wb') as stream:
            stream.write(encode({'version': STATE_VERSION, 'revision': revision,
                                 'fingerprints': fingerprints, 'force_full': force_full}))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        directory_fd = os.open(str(path.parent), os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def snapshot(connection):
    """Scan metadata and attachment hashes once within a repeatable-read snapshot."""
    with connection.cursor() as cursor:
        cursor.execute('SET SESSION TRANSACTION ISOLATION LEVEL REPEATABLE READ')
        cursor.execute('START TRANSACTION WITH CONSISTENT SNAPSHOT, READ ONLY')
        cursor.execute(METADATA_SQL)
        rows = {}
        counts = {str(board): 0 for board in BOARDS}
        for row in cursor.fetchall():
            article_id = int(row['id'])
            board = int(row['board_id'])
            if (article_id <= 0 or article_id in rows or row['post'] is None or
                    row['registered_at'] is None or row['updated_at'] is None):
                raise ValueError('Invalid notice source row')
            if not row['is_deleted']:
                counts[str(board)] += 1
            rows[article_id] = {
                'id': article_id, 'board_id': board, 'post': int(row['post']),
                'title': row['title'], 'author': 'BCSD Lab' if board == 9 else row['author'], 'hit': int(row['hit']),
                'portal_hit': int(row['portal_hit']),
                'registered_at': row['registered_at'], 'updated_at': row['updated_at'],
                'is_deleted': int(row['is_deleted']), 'is_notice': int(row['is_notice']),
                'url': row['url'], 'content_null': bool(row['content_null']),
                'content_hash': row['content_hash'], 'attachments': [],
            }
        cursor.execute(ATTACHMENTS_SQL)
        for item in cursor.fetchall():
            article_id = int(item['article_id'])
            digest = item['sha256']
            if article_id not in rows or not isinstance(digest, str) or len(digest) != 64:
                raise ValueError('Invalid notice attachment')
            rows[article_id]['attachments'].append({
                'name': item['name'], 'url': item['url'], 'sha256': digest,
            })
    fingerprints = {
        str(article_id): hashlib.sha256(encode(row)).hexdigest()
        for article_id, row in rows.items()
    }
    return rows, counts, fingerprints


def load_changed(connection, metadata, changed):
    """Fetch full bodies only for changed IDs, never into the local checkpoint."""
    rows = []
    with connection.cursor() as cursor:
        for start in range(0, len(changed), MAX_ROWS):
            ids = changed[start:start + MAX_ROWS]
            cursor.execute('SELECT id, content FROM new_articles WHERE id IN (' +
                           ','.join(['%s'] * len(ids)) + ')', ids)
            contents = {int(item['id']): item['content'] for item in cursor.fetchall()}
            if len(contents) != len(ids):
                raise ValueError('Notice disappeared within snapshot')
            for article_id in ids:
                row = metadata[article_id].copy()
                digest = hashlib.sha256(contents[article_id].encode('utf-8')).hexdigest() if contents[article_id] is not None else None
                if digest != row.pop('content_hash') or (contents[article_id] is None) != row.pop('content_null'):
                    raise ValueError('Notice content changed within snapshot')
                row['content'] = contents[article_id]
                rows.append(row)
    return rows


def pages(rows, counts, base, revision, full):
    envelope = {'base': base, 'revision': revision, 'page': 0, 'final': False,
                'full': full, 'rows': [], 'counts': counts}
    batches = []
    current = []
    size = len(encode(envelope))
    for row in rows:
        row_size = len(encode(row))
        addition = row_size + (1 if current else 0)
        if current and (len(current) == MAX_ROWS or size + addition > MAX_BYTES):
            batches.append(current)
            current = []
            envelope['page'] = len(batches)
            size = len(encode(envelope))
            addition = row_size
        if size + addition > MAX_BYTES:
            raise ValueError('Notice row exceeds request size limit')
        current.append(row)
        size += addition
    batches.append(current)  # Empty final heartbeat is valid.
    for page, batch in enumerate(batches):
        payload = dict(envelope, page=page, final=page == len(batches) - 1, rows=batch)
        yield payload


def probe(token):
    response = requests.post(
        ENDPOINT, headers={'Authorization': 'Bearer ' + token,
                           'Content-Type': 'application/json'},
        data=b'{\"probe\":true}', timeout=(5, 20), allow_redirects=False,
    )
    if response.status_code != 200:
        raise DeliveryRejected(response.status_code)
    if len(response.content) > 65536:
        raise ValueError('Parity probe exceeded size limit')
    try:
        body = response.json()
    except ValueError:
        raise ValueError('Invalid parity probe response') from None
    if not isinstance(body, dict) or set(body) != {'posts'} or not isinstance(body['posts'], list) or len(body['posts']) > 700:
        raise ValueError('Invalid parity probe response')
    posts = set()
    for item in body['posts']:
        if (not isinstance(item, dict) or set(item) != {'board_id', 'post'}
                or type(item['board_id']) is not int or item['board_id'] not in BOARDS
                or type(item['post']) is not int
                or (item['post'] != 0 if item['board_id'] == 9 else item['post'] <= 0)):
            raise ValueError('Invalid parity probe post')
        posts.add((item['board_id'], item['post']))
    return posts


def publish(requests_to_send, token):
    ready = False
    for payload in requests_to_send:
        response = requests.post(
            ENDPOINT, headers={'Authorization': 'Bearer ' + token,
                               'Content-Type': 'application/json'},
            data=encode(payload), timeout=(5, 20), allow_redirects=False,
        )
        if response.status_code != 200:
            raise DeliveryRejected(response.status_code)
        try:
            acknowledgement = response.json()
        except ValueError:
            acknowledgement = None
        if (not isinstance(acknowledgement, dict) or acknowledgement.get('accepted') is not True
                or type(acknowledgement.get('ready')) is not bool):
            raise RuntimeError('Parity request was not accepted')
        if payload['final']:
            ready = acknowledgement['ready']
    return len(requests_to_send), ready


def run(full=False, state_dir=STATE_DIR):
    protected_directory(state_dir)
    lock_fd = os.open(str(state_dir / 'notice-parity.lock'),
                      os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        if os.fstat(lock_fd).st_mode & 0o077:
            raise RuntimeError('Parity lock must be private')
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print('Notice parity already running; skipped')
            return None
        revision = time.time_ns() // 1000000
        state_path = state_dir / 'state.json'
        state = read_state(state_path)
        if state and revision <= state['revision']:
            raise RuntimeError('Parity clock must advance beyond prior revision')
        full = full or state is None or state.get('force_full', False)
        token = BATCH_CONFIG['notice_batch_token']
        if not token:
            raise RuntimeError('Parity token is not configured')
        requested = set() if full else probe(token)
        connection = pymysql.connect(**MYSQL_CONFIG, cursorclass=pymysql.cursors.DictCursor,
                                     autocommit=False, charset='utf8mb4',
                                     connect_timeout=5, read_timeout=60, write_timeout=30)
        try:
            metadata, counts, fingerprints = snapshot(connection)
            previous = state['fingerprints'] if state and not full else {}
            if set(previous).difference(fingerprints):
                # The receiver cannot infer hard removals from a delta.
                full = True
                previous = {}
            available = {(row['board_id'], row['post']) for row in metadata.values()}
            if requested.difference(available):
                full = True
                previous = {}
            changed = [article_id for article_id, row in metadata.items()
                       if previous.get(str(article_id)) != fingerprints[str(article_id)]
                       or (row['board_id'], row['post']) in requested]
            rows = load_changed(connection, metadata, changed)
            connection.rollback()  # End the read-only snapshot before network I/O.
        finally:
            connection.close()
        base = 0 if full else state['revision']
        # Failures before delivery starts leave the last checkpoint untouched.
        requests_to_send = list(pages(rows, counts, base, revision, full))
        try:
            sent, ready = publish(requests_to_send, token)
            save_state(state_path, revision, fingerprints)
        except Exception:
            # A 409, lost acknowledgement, or failed intermediate page cannot be
            # safely replayed as a delta; the next invocation starts a full revision.
            if state is not None:
                save_state(state_path, state['revision'], state['fingerprints'], force_full=True)
            raise
        print('Notice parity: revision={}, full={}, rows={}, pages={}, active={}, ready={}'.format(
            revision, full, len(rows), sent, sum(counts.values()), ready))
        return revision
    finally:
        os.close(lock_fd)


def main():
    parser = argparse.ArgumentParser(description='Synchronize notice articles from MySQL to D1')
    parser.add_argument('--full', action='store_true', help='bootstrap the full notice table')
    args = parser.parse_args()
    try:
        run(full=args.full)
    except Exception as error:
        # Never print exception strings: HTTP or database libraries may include credentials.
        label = 'HTTP {}'.format(error.status_code) if isinstance(error, DeliveryRejected) else type(error).__name__
        print('Notice parity failed ({})'.format(label), file=sys.stderr)
        raise SystemExit(1) from None


if __name__ == '__main__':
    main()
