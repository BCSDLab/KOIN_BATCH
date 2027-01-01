import importlib.util
import json
import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch


source = Path(__file__).resolve().parents[1] / 'crawling/koreatech_article/notice_batch.py'
spec = importlib.util.spec_from_file_location('notice_batch', source)
batch = importlib.util.module_from_spec(spec)
with patch.dict(sys.modules, config=SimpleNamespace(BATCH_CONFIG={})):
    spec.loader.exec_module(batch)


def article(board, day='2027-01-01', hit='1,234'):
    return SimpleNamespace(board_id=board, registered_at=day + ' 00:00:00', num=37,
                           title=f'공지 {board}', hit=hit, content='private body')


class NoticeBatchTests(unittest.TestCase):
    def setUp(self):
        temp = self.enterContext(TemporaryDirectory())
        self.enterContext(patch.object(batch, 'ROOT', Path(temp)))
        self.paths = [Path(temp) / name for name in ('first', 'second')]
        self.send = self.enterContext(patch.object(batch.requests, 'post'))
        self.send.return_value.status_code = 200
        self.finished = datetime(2026, 12, 31, 15, tzinfo=timezone.utc)

    def test_only_public_views_from_the_completed_kst_day_cross_the_boundary(self):
        batch.write_segment(self.paths[0], [article(5), article(5), article(6, hit=0), article(8)])
        batch.write_segment(self.paths[1], [article(7, '2026-12-31'), article(9), article(1)])
        batch.publish(self.paths, 'writer-key', self.finished)
        args = self.send.call_args.kwargs
        self.assertEqual(args['json'], {
            'date': '2027-01-01', 'finishedAt': 1798729200000,
            'views': [{'boardId': 5, 'post': 37, 'title': '공지 5', 'hit': 1234},
                      {'boardId': 6, 'post': 37, 'title': '공지 6', 'hit': 0}],
        })
        self.assertNotIn('private body', json.dumps(args['json']))
        self.assertFalse(args['allow_redirects'])
        self.assertEqual(args['headers']['Authorization'], 'Bearer writer-key')

    def test_empty_day_is_valid_but_incomplete_or_ambiguous_data_is_not(self):
        batch.write_segment(self.paths[0], [article(5, '2026-12-31'), article(6, '2026-12-31')])
        batch.write_segment(self.paths[1], [article(7, '2026-12-31')])
        batch.publish(self.paths, 'writer-key', self.finished)
        self.assertEqual(self.send.call_args.kwargs['json']['views'], [])
        for bad in ([], [article(7), article(7, hit='10')], [article(7, hit='1,23')]):
            with self.assertRaises(ValueError):
                batch.write_segment(self.paths[1], bad)
                batch.publish(self.paths, 'writer-key', self.finished)
        self.assertEqual(self.send.call_count, 1)

    def test_a_failed_segment_prevents_delivery_even_when_the_other_completed(self):
        def collect(segment, output):
            if segment == 2:
                raise RuntimeError('crawl failed')
            batch.write_segment(output, [article(5), article(6)])
        with patch.dict(batch.BATCH_CONFIG, notice_batch_token='writer-key'), \
             patch.object(batch, 'collect', side_effect=collect), \
             self.assertRaisesRegex(RuntimeError, 'crawl failed'):
            batch.main()
        self.send.assert_not_called()

    def test_private_board_failure_is_reported_after_complete_public_results_are_delivered(self):
        def collect(segment, output):
            batch.write_segment(output, [article(5), article(6)] if segment == 1 else [article(7)])
            if segment == 1:
                raise RuntimeError('private job board failed')
        with patch.dict(batch.BATCH_CONFIG, notice_batch_token='writer-key'), patch.object(
            batch, 'collect', side_effect=collect
        ), self.assertRaisesRegex(RuntimeError, 'private job board failed'):
            batch.main()
        self.send.assert_called_once()

    def test_successful_exit_with_missing_public_results_never_sends_a_signal(self):
        with patch.dict(batch.BATCH_CONFIG, notice_batch_token='writer-key'), patch.object(
            batch, 'collect'
        ), self.assertRaisesRegex(RuntimeError, '결과 누락'):
            batch.main()
        self.send.assert_not_called()

    def test_both_segments_finish_before_delivery_and_redirects_are_failures(self):
        def collect(segment, output):
            batch.write_segment(output, [article(5), article(6)] if segment == 1 else [article(7)])
        self.send.return_value.status_code = 302
        with patch.dict(batch.BATCH_CONFIG, notice_batch_token='writer-key'), \
             patch.object(batch, 'collect', side_effect=collect), \
             self.assertRaisesRegex(RuntimeError, 'HTTP 302'):
            batch.main()
        self.assertEqual(self.send.call_count, 1)

    def test_direct_run_creates_logs_and_rejects_overlapping_collection(self):
        with patch.object(batch, 'run_segments') as run:
            run.side_effect = batch.main
            with self.assertRaisesRegex(SystemExit, '중복 실행'):
                batch.main()
            run.assert_called_once()
        self.assertTrue((batch.ROOT / 'logs').is_dir())
        self.send.assert_not_called()

    def test_worker_owner_runs_private_segments_without_reporting_a_second_snapshot(self):
        with patch.dict(batch.os.environ, KOIN_PUBLIC_NOTICE_OWNER='worker'), \
             patch.dict(batch.BATCH_CONFIG, notice_batch_token='writer-key'), patch.object(batch, 'collect') as collect:
            batch.main()
        self.assertCountEqual([c.args for c in collect.call_args_list], [(1, None), (2, None)])
        self.send.assert_not_called()

    def test_typo_in_owner_does_not_start_a_second_writer(self):
        with patch.dict(batch.os.environ, KOIN_PUBLIC_NOTICE_OWNER='workers'), patch.object(batch, 'collect') as collect:
            with self.assertRaisesRegex(ValueError, 'KOIN_PUBLIC_NOTICE_OWNER'):
                batch.main()
        collect.assert_not_called()
        self.send.assert_not_called()

    def test_private_owner_skips_private_boards_without_disabling_public_collection(self):
        with patch.dict(batch.os.environ, KOIN_PRIVATE_NOTICE_OWNER='worker'):
            self.assertFalse(batch.aws_collects_private())
            self.assertTrue(batch.aws_collects_public())

    def test_invalid_private_owner_rejects_before_collection(self):
        with patch.dict(batch.os.environ, KOIN_PRIVATE_NOTICE_OWNER='workers'), patch.object(batch, 'collect') as collect:
            with self.assertRaisesRegex(ValueError, 'KOIN_PRIVATE_NOTICE_OWNER'):
                batch.main()
        collect.assert_not_called()

    def test_unconfigured_stage_still_crawls_both_segments_without_publishing(self):
        with patch.object(batch, 'collect') as collect:
            batch.main()
        self.assertCountEqual([c.args for c in collect.call_args_list], [(1, None), (2, None)])
        self.send.assert_not_called()
