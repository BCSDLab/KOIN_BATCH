"""One-time D1 cutover: preserve attachment IDs, ready summaries and local views."""
import argparse
import json

import pymysql
import requests

from config import BATCH_CONFIG, MYSQL_CONFIG


ENDPOINT = 'https://koin-notice-batch.bcsdlab.workers.dev/internal/notice-archive'
BOARDS = '(5,6,7,8,9,12,13)'
FILES = f"""
    SELECT t.id,t.article_id,LOWER(HEX(t.hash)),t.created_at,t.updated_at
    FROM article_attachments t JOIN new_articles a ON a.id=t.article_id
    WHERE a.board_id IN {BOARDS} AND t.is_deleted=0 ORDER BY t.id
"""
SUMMARIES = f"""
    SELECT s.article_id,s.summary_content FROM article_ai_summaries s
    JOIN new_articles a ON a.id=s.article_id
    WHERE a.board_id IN {BOARDS} AND s.status='SUCCESS' AND s.is_deleted=0
    ORDER BY s.article_id
"""
HITS = f'SELECT id,hit,updated_at FROM new_articles WHERE board_id IN {BOARDS} ORDER BY id'


def items(text):
    result = []
    for line in text.splitlines():
        icon, _, body = line.strip().partition(' ')
        if icon and len(icon) <= 4 and not icon.isascii() and body.strip() and len(line.strip()) <= 220:
            result.append({'icon': icon, 'text': body.strip()})
        if len(result) == 3:
            break
    return result


def send(session, data):
    body = json.dumps(data, ensure_ascii=False, default=str, separators=(',', ':')).encode('utf-8')
    response = session.post(ENDPOINT, data=body, timeout=(5, 30), allow_redirects=False)
    if response.status_code != 200 or response.json() != {'accepted': True}:
        raise RuntimeError('Archive {} rejected: HTTP {}'.format(data['kind'], response.status_code))


def deliver(session, kind, rows):
    for start in range(0, len(rows), 400):
        send(session, {'kind': kind, 'rows': rows[start:start + 400]})
    print('{}={}'.format(kind, len(rows)), flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('phase', choices=['probe', 'archive', 'hits'])
    phase = parser.parse_args().phase
    token = BATCH_CONFIG['notice_batch_token']
    if not token or len(token) < 32:
        raise RuntimeError('Notice batch credentials not configured')
    with requests.Session() as session:
        session.trust_env = False
        session.headers.update({'Authorization': 'Bearer ' + token, 'Content-Type': 'application/json'})
        if phase == 'probe':
            send(session, {'kind': 'probe'})
            print('Keyword receiver accepted empty batch')
            return
        connection = pymysql.connect(**MYSQL_CONFIG, charset='utf8mb4', connect_timeout=5, read_timeout=30)
        try:
            with connection.cursor() as cursor:
                cursor.execute('START TRANSACTION WITH CONSISTENT SNAPSHOT, READ ONLY')
                if phase == 'hits':
                    cursor.execute(HITS)
                    hits = cursor.fetchall()
                else:
                    cursor.execute(FILES)
                    files = cursor.fetchall()
                    cursor.execute(SUMMARIES)
                    summaries = [(article_id, items(text)) for article_id, text in cursor.fetchall() if text]
        finally:
            connection.close()
        if phase == 'hits':
            deliver(session, 'hits', hits)
        else:
            deliver(session, 'files', files)
            deliver(session, 'summaries', [row for row in summaries if row[1]])


if __name__ == '__main__':
    main()
