#!/usr/bin/env python3
"""Regression tests for incomplete contacts and conversation shards."""
from __future__ import annotations

import csv
import shutil
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from click.testing import CliRunner

from core import db_reader, key_extractor
import main as cli
from core.models import Contact, Layout

# The GUI module normally checks the real key cache at import time.
with patch.object(key_extractor, 'load_cached_keys', return_value={}):
    import app as gui


class ContactHistoryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.contact = Contact(username='fixture_friend')
        self.owner = 'fixture_owner'
        self.message_dbs = [str(self.root / f'message_{i}.db') for i in range(2)]
        self.contact_db = str(self.root / 'contact.db')
        self.layout = Layout('v4', str(self.root), self.owner,
                             message_dbs=self.message_dbs, contact_db=self.contact_db)
        with sqlite3.connect(self.contact_db) as db:
            for table, values in [('contact', ('主表昵称', '', None)),
                                  ('stranger', ('备用昵称', '补充备注', 'fixture_alias'))]:
                db.execute(f'CREATE TABLE {table} (username, nick_name, remark, alias)')
                db.execute(f'INSERT INTO {table} VALUES (?, ?, ?, ?)',
                           (self.contact.username, *values))
        rows = [[(7, '9001', 1704067300, '中间'), (8, '9002', 1704153700, '范围外')],
                [(7, '9003', 1704067200, '最早'), (9, '9004', 1704067400, '最后')]]
        for i, (path, data) in enumerate(zip(self.message_dbs, rows)):
            name = self.contact.chat_table('v4')
            if i == 1:
                name = name.upper()
            with sqlite3.connect(path) as db:
                db.execute('CREATE TABLE Name2Id (user_name TEXT)')
                db.execute('INSERT INTO Name2Id VALUES (?)',
                           ((self.contact.username if i == 0 else self.owner),))
                db.execute(f'CREATE TABLE "{name}" (local_id INTEGER PRIMARY KEY, '
                           'server_id TEXT, create_time INTEGER, local_type INTEGER, '
                           'message_content TEXT, real_sender_id INTEGER)')
                db.executemany(f'INSERT INTO "{name}" VALUES (?, ?, ?, 1, ?, 1)', data)
        self.decrypted = {p: p for p in self.message_dbs + [self.contact_db]}

    def test_later_contact_table_fills_blanks_without_replacing_known_fields(self):
        c = db_reader.read_contacts(self.decrypted, self.layout)[self.contact.username]
        self.assertEqual((c.nickname, c.remark, c.alias),
                         ('主表昵称', '补充备注', 'fixture_alias'))

    def test_preview_and_export_keep_overlapping_local_ids_independent(self):
        sess = gui.Session(self.layout, {}, self.decrypted)
        self.addCleanup(shutil.rmtree, sess.media_tmp)
        client = gui.app.test_client()
        out_dir = self.root / 'out'
        with patch.object(gui, '_get_session', return_value=sess), \
                patch.object(gui, 'DEMO_MODE', False), \
                patch.object(gui, '_parse_date', side_effect=lambda value, end: 1704067400 if end else 1704067200):
            contacts = client.get('/api/contacts').get_json()
            self.assertEqual(contacts['contacts'][0]['message_count'], 4)
            result = client.get('/api/preview', query_string={'username': self.contact.username}).get_json()
            self.assertTrue(result['ok'], result)
            rows = result['messages']
            self.assertEqual([m['text'] for m in rows], ['最早', '中间', '最后'])
            self.assertEqual([m['is_sender'] for m in rows], [True, False, True])
            self.assertEqual([m['id'] for m in rows], [7, 7, 9])
            self.assertEqual(len({m['message_key'] for m in rows}), 3)
            result = client.post('/api/export', json={
                'username': self.contact.username, 'formats': ['txt'],
                'excluded': [rows[1]['message_key']], 'out_dir': str(out_dir),
            }).get_json()
            self.assertTrue(result['ok'], result)
            self.assertEqual(result['count'], 2)
            export = next(f for f in result['files'] if f['name'] == '微信导出_补充备注.txt')
            content = Path(export['path']).read_text(encoding='utf-8')
            self.assertIn('最早', content)
            self.assertIn('最后', content)
            self.assertNotIn('中间', content)
            self.assertNotIn('范围外', content)

    def test_cli_csv_includes_both_shards(self):
        out_dir = self.root / 'cli'
        result = self.run_cli(out_dir, self.decrypted)
        self.assertEqual(result.exit_code, 0, result.output)
        csv_path = out_dir / '微信导出_补充备注.csv'
        with csv_path.open(encoding='utf-8-sig', newline='') as fh:
            rows = list(csv.DictReader(fh))
        self.assertEqual([row['内容'] for row in rows], ['最早', '中间', '最后', '范围外'])
        self.assertEqual([row['本地消息ID'] for row in rows], ['7', '7', '9', '8'])

    def test_unread_message_shard_is_reported(self):
        partial = dict(self.decrypted)
        del partial[self.message_dbs[1]]
        result = self.run_cli(self.root / 'partial', partial)
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertIn('message_1.db', result.output)
        self.assertIn('可能不完整', result.output)
        sess = gui.Session(self.layout, {}, partial)
        self.addCleanup(shutil.rmtree, sess.media_tmp)
        with patch.object(gui, '_get_session', return_value=sess), patch.object(gui, 'DEMO_MODE', False):
            response = gui.app.test_client().get('/api/preview', query_string={
                'username': self.contact.username,
            }).get_json()
        self.assertEqual(response['count'], 2)
        self.assertIn('message_1.db', response['message_db_warning'])

    def run_cli(self, out_dir, decrypted):
        with patch.object(cli.locator, 'select_account', return_value=self.layout), \
                patch.object(cli, 'stage_keys', return_value={}), \
                patch.object(cli, 'stage_decrypt', return_value=decrypted):
            return CliRunner().invoke(cli.main, [
                '--contact', self.contact.username, '--format', 'csv', '--no-voice',
                '--output-dir', str(out_dir), '--keep-decrypted', '--yes',
            ])


if __name__ == '__main__':
    unittest.main()
