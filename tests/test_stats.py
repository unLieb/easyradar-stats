"""Run with: python3 -m unittest discover tests"""
import gzip
import importlib.util
import io
import json
import os
import shutil
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta
from unittest import mock

_spec = importlib.util.spec_from_file_location(
    'stats', os.path.join(os.path.dirname(__file__), '..', 'stats-service.py'))
stats = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(stats)


class TempDbTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir)
        patcher = mock.patch.object(stats, 'DB_PATH', os.path.join(self.dir, 'stats.db'))
        patcher.start()
        self.addCleanup(patcher.stop)
        stats._trend_cache.update(key=None, value=None)
        stats._last_gs = {}

    def insert(self, hex_, day, mil=0, einsatz=0, ts=0, callsign='X'):
        conn = stats.get_db()
        conn.execute(
            'INSERT INTO sightings (hex, seen_date, callsign, is_military, is_einsatz, first_seen_ts) '
            'VALUES (?,?,?,?,?,?)', (hex_, day, callsign, mil, einsatz, ts))
        conn.commit()
        conn.close()


class ReceiverRestart(unittest.TestCase):
    HEADERS = {'X-Forwarded-User': 'abc', 'X-Requested-With': 'easyradar'}

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir)
        self.trigger = os.path.join(self.dir, 'restart', 'request')
        patcher = mock.patch.object(stats, 'RESTART_TRIGGER', self.trigger)
        patcher.start()
        self.addCleanup(patcher.stop)
        stats._last_restart = 0.0

    def test_disabled_without_trigger_path(self):
        with mock.patch.object(stats, 'RESTART_TRIGGER', ''):
            self.assertEqual(stats.request_receiver_restart(self.HEADERS), 404)

    def test_needs_login_and_custom_header(self):
        for headers in ({}, {'X-Requested-With': 'easyradar'}, {'X-Forwarded-User': 'abc'}):
            self.assertEqual(stats.request_receiver_restart(headers), 403)
        self.assertFalse(os.path.exists(self.trigger))

    def test_writes_trigger_once_per_cooldown(self):
        self.assertEqual(stats.request_receiver_restart(self.HEADERS, now=1000), 202)
        self.assertTrue(os.path.exists(self.trigger))
        self.assertEqual(stats.request_receiver_restart(self.HEADERS, now=1030), 429)
        self.assertEqual(stats.request_receiver_restart(self.HEADERS, now=1061), 202)


class Classification(unittest.TestCase):
    def test_einsatz(self):
        for callsign in ('POLI03', 'POL1', 'POL2', 'POLICE4', 'CHX31', ' resq63 '):
            self.assertTrue(stats.is_einsatz({'flight': callsign}), callsign)
        self.assertFalse(stats.is_einsatz({'flight': 'POLLOT1'}))
        self.assertFalse(stats.is_einsatz({}))

    def test_military(self):
        self.assertTrue(stats.is_military({'dbFlags': 1}))
        self.assertTrue(stats.is_military({'flight': 'GNY12'}))
        self.assertTrue(stats.is_military({'t': 'C17'}))
        self.assertFalse(stats.is_military({'t': 'C172'}))


class Speed(TempDbTest):
    def poll(self, gs, mil=False):
        now = {}
        result = stats.plausible_speed('abc', gs, mil, now)
        stats._last_gs = now
        return result

    def test_needs_two_agreeing_samples(self):
        self.assertIsNone(self.poll(450))
        self.assertEqual(self.poll(455), 455)

    def test_rejects_jumps_and_impossible_values(self):
        self.poll(450)
        self.assertIsNone(self.poll(1000))
        self.poll(990)
        self.assertIsNone(self.poll(995))
        self.assertEqual(self.poll(1000, mil=True), 1000)


class Summary(TempDbTest):
    def test_today_counts(self):
        today = datetime.now().strftime('%Y-%m-%d')
        self.insert('a', today, mil=1)
        self.insert('b', today, einsatz=1)
        self.insert('c', today)
        summary = stats.get_summary('today')
        self.assertEqual(
            (summary['uniqueCount'], summary['militaryCount'], summary['einsatzCount']), (3, 1, 1))

    def test_trend_needs_enough_days(self):
        day = lambda i: (datetime.now() - timedelta(days=i)).strftime('%Y-%m-%d')
        for i in range(1, stats.TREND_MIN_DAYS):
            self.insert('a', day(i))
        conn = stats.get_db()
        self.assertIsNone(stats.get_today_trend(conn)['uniqueCount'])
        conn.close()
        self.insert('a', day(stats.TREND_MIN_DAYS))
        stats._trend_cache.update(key=None, value=None)
        conn = stats.get_db()
        self.assertEqual(stats.get_today_trend(conn)['uniqueCount'],
                         {'avg': 1.0, 'days': stats.TREND_MIN_DAYS})
        conn.close()


class Poll(TempDbTest):
    def test_poll_stores_a_sighting(self):
        aircraft = {'aircraft': [{'hex': '3df19e', 'flight': 'POLI03  ', 't': 'EC55', 'category': 'A7',
                                  'lat': 52.6, 'lon': 13.5, 'alt_baro': 1500, 'gs': 120}]}
        stats.get_db().close()
        with mock.patch.object(stats.urllib.request, 'urlopen',
                               lambda *a, **k: io.BytesIO(json.dumps(aircraft).encode())):
            stats.poll_once()
            stats.poll_once()
        conn = sqlite3.connect(stats.DB_PATH)
        rows = conn.execute('SELECT hex, is_einsatz, is_military, max_speed_kt FROM sightings').fetchall()
        conn.close()
        self.assertEqual(rows, [('3df19e', 1, 0, 120)])


class Backup(TempDbTest):
    def path(self, name):
        return os.path.join(self.dir, 'backups', name)

    def test_backup_can_be_restored(self):
        self.insert('a', '2026-01-01')
        written = stats.backup_db_if_due(datetime(2026, 1, 2))
        self.assertEqual(written, self.path('stats-2026-01-02.db.gz'))
        restored = os.path.join(self.dir, 'restored.db')
        with gzip.open(self.path('latest.db.gz'), 'rb') as f, open(restored, 'wb') as g:
            shutil.copyfileobj(f, g)
        conn = sqlite3.connect(restored)
        self.assertEqual(conn.execute('SELECT hex FROM sightings').fetchall(), [('a',)])
        conn.close()

    def test_once_per_day_and_old_ones_pruned(self):
        stats.get_db().close()
        with mock.patch.object(stats, 'BACKUP_KEEP', 3):
            for d in range(1, 6):
                self.assertIsNotNone(stats.backup_db_if_due(datetime(2026, 1, d)))
            self.assertIsNone(stats.backup_db_if_due(datetime(2026, 1, 5, 23)))
        self.assertEqual(sorted(os.listdir(os.path.join(self.dir, 'backups'))), [
            'latest.db.gz', 'stats-2026-01-03.db.gz', 'stats-2026-01-04.db.gz', 'stats-2026-01-05.db.gz'])


if __name__ == '__main__':
    unittest.main()
