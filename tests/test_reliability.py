import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import reliability


class JournalTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.journal = reliability.Journal(str(Path(self.directory.name) / 'tasks.db'))
        self.patch = patch.object(reliability, 'STORE', self.journal)
        self.patch.start()

    async def asyncTearDown(self):
        self.patch.stop()
        self.directory.cleanup()

    async def test_queue_survives_restart_as_interruption(self):
        q = reliability.TrackedQueue('download')
        with patch.object(reliability, 'RUN_ID', 'old'):
            await q.put((123, 'https://example.com/video', 5, 1080))
            item = await q.get()
            reliability.update(item.journal_id, 'Downloading')
        with patch.object(reliability, 'RUN_ID', 'new'):
            self.assertEqual(self.journal.recover(), 1)
            self.assertEqual(self.journal.recover(), 0)
        self.assertEqual(len(self.journal.pending()), 1)
        self.assertIn('Downloading', self.journal.pending()[0]['text'])

    async def test_acknowledged_status_not_resent(self):
        key = reliability.remember_notice(123, '❌ Failed', delay=0)
        reliability.acknowledge(key)
        self.assertEqual(self.journal.pending(), [])

    async def test_failed_notice_remains_for_retry(self):
        self.journal.notice(123, '❌ Failed')
        bot = AsyncMock()
        bot.send_message.side_effect = OSError('offline')
        await reliability.deliver_pending(bot)
        with self.journal.connect() as db:
            row = db.execute('SELECT * FROM outbox').fetchone()
            self.assertEqual(row['attempts'], 1)
            db.execute('UPDATE outbox SET due=0')
        bot.send_message.side_effect = None
        await reliability.deliver_pending(bot)
        self.assertEqual(self.journal.pending(), [])
