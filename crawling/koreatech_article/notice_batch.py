"""Publish one complete public snapshot, never a partial crawler segment."""
import fcntl
import json
import os
import re
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory

import requests

from config import BATCH_CONFIG

ROOT = Path(__file__).resolve().parent
ENDPOINT = 'https://koin-notice-summary.bcsdlab.workers.dev/batch'
KST = timezone(timedelta(hours=9))
# 공지 Worker의 boardId 계약: 일반(5), 장학(6), 학사(7). 아우누리 게시판 번호와 다르다.
PUBLIC_BOARDS = {5, 6, 7}


def aws_collects_public():
    owner = os.environ.get('KOIN_PUBLIC_NOTICE_OWNER', 'aws')
    if owner not in ('aws', 'worker'):
        raise ValueError('KOIN_PUBLIC_NOTICE_OWNER must be aws or worker')
    return owner == 'aws'


def aws_collects_private():
    owner = os.environ.get('KOIN_PRIVATE_NOTICE_OWNER', 'aws')
    if owner not in ('aws', 'worker'):
        raise ValueError('KOIN_PRIVATE_NOTICE_OWNER must be aws or worker')
    return owner == 'aws'


def validate_owners():
    aws_collects_public()
    aws_collects_private()


def write_segment(path, articles):
    rows = []
    for article in articles:
        if article.board_id not in PUBLIC_BOARDS:
            continue
        hit = str(article.hit).strip()
        if not re.fullmatch(r'[0-9]+|[0-9]{1,3}(?:,[0-9]{3})+', hit):
            raise ValueError('아우누리 조회수 형식 오류')
        rows.append({
            'date': article.registered_at[:10], 'boardId': article.board_id,
            'post': article.num, 'title': article.title, 'hit': int(hit.replace(',', '')),
        })
    Path(path).write_text(json.dumps(rows, ensure_ascii=False), encoding='utf-8')


def collect(segment, output):
    args = [sys.executable, str(ROOT / 'article.py'), str(segment)]
    if output:
        args.append(str(output))
    with (ROOT / 'logs' / f'output{segment}.log').open('ab') as log:
        subprocess.run(args, stdout=log, stderr=subprocess.STDOUT, check=True, timeout=25 * 60)


def publish(paths, token, finished):
    day = finished.astimezone(KST).date().isoformat()
    boards = set()
    views = {}
    for path in paths:
        for row in json.loads(path.read_text(encoding='utf-8')):
            boards.add(row['boardId'])
            if row.pop('date') != day:
                continue
            key = (row['boardId'], row['post'])
            if views.setdefault(key, row) != row:
                raise ValueError('서로 다른 공지가 같은 게시판 글 번호를 사용합니다')
    if boards != PUBLIC_BOARDS:
        raise ValueError('공개 공지 게시판 수집 누락')
    result = requests.post(
        ENDPOINT, headers={'Authorization': f'Bearer {token}'},
        json={'date': day, 'finishedAt': int(finished.timestamp() * 1000), 'views': list(views.values())},
        timeout=(5, 15), allow_redirects=False,
    )
    if result.status_code != 200:
        raise RuntimeError(f'공지 전송 실패: HTTP {result.status_code}')
    print(f'공지 수집 완료: {day}, 공개 공지 {len(views)}건')


def main():
    logs = ROOT / 'logs'
    logs.mkdir(exist_ok=True)
    with (logs / 'article.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit('공지 수집이 이미 진행 중이므로 중복 실행을 건너뜁니다.') from None
        run_segments()


def run_segments():
    validate_owners()
    token = BATCH_CONFIG.get('notice_batch_token') if aws_collects_public() else None
    with TemporaryDirectory() as temp:
        paths = [Path(temp) / f'{segment}.json' for segment in (1, 2)]
        with ThreadPoolExecutor(max_workers=2) as pool:
            tasks = [pool.submit(collect, i, path if token else None) for i, path in enumerate(paths, 1)]
        # Every public board has committed. A later private-board failure still fails the cron job.
        complete = token and all(path.is_file() for path in paths)
        if complete:
            publish(paths, token, datetime.now(KST))
        for task in tasks:
            task.result()
        if token and not complete:
            raise RuntimeError('공개 공지 수집 결과 누락')


if __name__ == '__main__':
    main()
