"""Replay the same HTTP requests against 3086 Python and Go, using temporary v3 databases."""
import contextlib
import http.client
import importlib.util
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest

ROOT = Path(__file__).resolve().parent
SPEC = importlib.util.spec_from_file_location('legacy', ROOT.parent / 'simjiang-reminder' / 'server.py')
legacy = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(legacy)
KEY = 'local-test-fixture-only-' + 'x' * 8


def request(port, path, data=None, key=KEY):
    client = http.client.HTTPConnection('127.0.0.1', port, timeout=5)
    try:
        client.request('GET' if data is None else 'POST', '/api/' + path,
                       None if data is None else json.dumps(data), {'X-API-Key': key})
        reply = client.getresponse()
        return reply.status, json.loads(reply.read())
    finally:
        client.close()


@contextlib.contextmanager
def go_server(binary, base):
    env = dict(os.environ, SIMJ_BASE=str(base), SIMJ_HOST='127.0.0.1', SIMJ_PORT='0', SIMJ_REMINDERS='off')
    with subprocess.Popen([binary], env=env, stderr=subprocess.PIPE, text=True) as p:
        try:
            line = p.stderr.readline()
            if 'listening on 127.0.0.1:' not in line:
                raise RuntimeError(line)
            yield int(line.strip().rsplit(':', 1)[1])
        finally:
            p.terminate()
            p.wait(timeout=5)


def init_python(base):
    legacy.BASE, legacy.DB = base, base / 'data.db'
    with contextlib.closing(legacy.db()) as db:
        legacy.ensure_tables(db)
        legacy.migrate_legacy(db)
        legacy.ensure_runtime_migrations(db)
    legacy.ensure_user(KEY)


def normalize(value):
    if isinstance(value, dict):
        return {k: normalize(v) for k, v in value.items() if k not in
                {'time', 'updatedAt', 'createdAt', 'lastCheckAt', 'nextCheckAt', 'created_at'}}
    if isinstance(value, list):
        return [normalize(v) for v in value]
    return value


class Compatibility(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.binary = Path(tmp.name) / ('simj-go.exe' if sys.platform == 'win32' else 'simj-go')
        subprocess.run(['go', 'build', '-o', cls.binary, '.'], cwd=ROOT, check=True)

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        init_python(self.base)

    def test_replay(self):
        other = self.base / 'go'
        other.mkdir()
        with contextlib.closing(sqlite3.connect(other / 'data.db')) as dst, contextlib.closing(legacy.db()) as src:
            src.backup(dst)
        legacy.H.log_message = lambda *args: None
        httpd = legacy.ThreadingHTTPServer(('127.0.0.1', 0), legacy.H)
        self.addCleanup(httpd.server_close)
        threading.Thread(target=httpd.serve_forever, args=(.02,), daemon=True).start()
        self.addCleanup(httpd.shutdown)
        a = dict(id='a', number='12345678', countryCode='+86', modifiedAt=4, orderEditedAt=6, sortOrder=1)
        b = dict(id='b', number='', smdp='test.invalid', activationCode='fixture-only')
        c = dict(a, id='c', modifiedAt=5, orderEditedAt=1, sortOrder=2, expiryEditedAt=3, expireDate='2030-04-01')
        cases = [('status',), ('sync', None, ''), ('sync',), ('pull',), ('key-info',), ('meta',),
                 ('sync', dict(baseRevision=0, records=[a, b], settings={'remind天': 0, 'smtpPass': 'discard'})),
                 ('sync', dict(baseRevision=0, records=[])), ('sync', dict(baseRevision=1, records=[c])),
                 ('pull',), ('sync', dict(baseRevision=2, records=[], deletedIds=['c'])),
                 ('sync', dict(baseRevision=3, records=[a, c])), ('sync',),
                 ('sync', dict(baseRevision=4, records=[a], restoreIds=['a'])), ('sync',),
                 ('sync?mode=replace', dict(baseRevision=5, records=[b])), ('backups?limit=2',),
                 ('backups/1',), ('restore-backup', {'backupId': 1}), ('sync',), ('meta',),
                 ('reminder-enabled', {'enabled': True}), ('reminder-enabled', {'enabled': True}),
                 ('check-now', {}), ('reminder-status',), ('test-telegram', {}), ('test-email', {}),
                 ('backups/clear', {'keep': 1}), ('backups',), ('sync',)]
        with go_server(self.binary, other) as port:
            for i, args in enumerate(cases):
                with self.subTest(step=i, path=args[0]):
                    expected, actual = request(httpd.server_port, *args), request(port, *args)
                    self.assertEqual(actual[0], expected[0])
                    self.assertEqual(normalize(actual[1]), normalize(expected[1]))

    def test_python_go_python_roundtrip(self):
        with contextlib.closing(legacy.db()) as db:
            legacy.upsert_settings_from_payload(db, KEY, {'smtpPass': 'private-fixture', 'cloudEnabled': True})
            db.commit()
            legacy.apply_sync(db, KEY, dict(baseRevision=0, records=[dict(id='old', number='1234')]))
        with go_server(self.binary, self.base) as port:
            self.assertEqual(request(port, 'pull')[1]['revision'], 1)
            response = request(port, 'sync', dict(baseRevision=1, records=[dict(id='new', number='4567')]))
            self.assertEqual(response[1]['records'], 2)
            self.assertNotIn('private-fixture', str(request(port, 'sync')))
        init_python(self.base)
        with contextlib.closing(legacy.db()) as db:
            self.assertEqual(legacy.sync_snapshot(db, KEY)['records'], 2)
            self.assertEqual(legacy.load_settings_dict(db, KEY)['smtpPass'], 'private-fixture')
            self.assertEqual(db.execute('PRAGMA integrity_check').fetchone()[0], 'ok')
            legacy.apply_sync(db, KEY, dict(baseRevision=2, records=[], deletedIds=['new']))
        with go_server(self.binary, self.base) as port:
            self.assertEqual(request(port, 'sync')[1]['payload']['deletedIds'], ['new'])


if __name__ == '__main__':
    unittest.main()
