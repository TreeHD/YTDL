import os
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import storage_gc


class StorageTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.now = time.time()
        self.policy = storage_gc.Policy()
        self.jobs = {}
        self.expired = []
        self.disk = patch('storage_gc.shutil.disk_usage',
                          return_value=SimpleNamespace(total=100, used=10, free=90))
        self.disk.start()
        self.addCleanup(self.disk.stop)
        self.addCleanup(self.tmp.cleanup)

    def file(self, name, age):
        path = self.root / name
        path.write_bytes(b'x')
        os.utime(path, (self.now-age, self.now-age))
        return path

    def job(self, path, *, age, running=False, key='j'):
        j = SimpleNamespace(job_id=key, source_file_path=str(path),
                            files_to_upload=[str(path)], thumb_path=None,
                            retained_since=self.now-age, running=running)
        self.jobs[key] = j
        return j

    def expire(self, job, reason):
        self.expired.append((job.job_id, reason))
        del self.jobs[job.job_id]

    def collect(self, live_ids=()):
        return storage_gc.collect(str(self.root), self.policy, self.jobs,
                                  set(live_ids), self.expire, now=self.now)

    def test_ttl_active_and_pending_protected(self):
        orphan = self.file('old.part', 3700)
        live = self.file('live_record_p001.ts', 90000)
        recent = self.file('live_other_p001.ts', 3700)
        pending = self.file('pending.mp4', 90000)
        self.job(pending, age=60)
        self.collect(['record'])
        self.assertFalse(orphan.exists())
        self.assertTrue(live.exists())
        self.assertTrue(recent.exists())
        self.assertTrue(pending.exists())

    def test_general_writer_protection_and_expiry(self):
        orphan = self.file('old.part', 3700)
        expired = self.file('expired.mp4', 90000)
        self.job(expired, age=90000)
        with storage_gc.general_writer():
            self.collect()
            self.assertTrue(orphan.exists())
            self.assertTrue(expired.exists())
        self.collect()
        self.assertFalse(orphan.exists())
        self.assertFalse(expired.exists())
        self.assertEqual(self.expired, [('j', 'retention expired')])

    def test_pressure_never_removes_running_upload(self):
        running = self.file('running.mp4', 90000)
        pending = self.file('waiting.mp4', 10)
        orphan = self.file('orphan.part', 10)
        self.job(running, age=90000, running=True, key='active')
        self.job(pending, age=10)
        with patch('storage_gc.shutil.disk_usage',
                   return_value=SimpleNamespace(total=100, used=96, free=4)):
            self.collect()
            self.assertIsNotNone(storage_gc.admission_error(root=str(self.root), policy=self.policy))
        self.assertTrue(running.exists())
        self.assertFalse(pending.exists())
        self.assertFalse(orphan.exists())
        self.assertEqual(self.expired, [('j', 'disk pressure')])

    def test_symlink_is_not_followed(self):
        with tempfile.TemporaryDirectory() as outside:
            target = Path(outside) / 'private'
            target.write_text('keep')
            (self.root / 'link').symlink_to(target)
            self.collect()
            self.assertEqual(target.read_text(), 'keep')

    def test_shared_job_paths_not_deleted(self):
        shared = self.file('shared.mp4', 90000)
        self.job(shared, age=90000)
        self.job(shared, age=20, key='active', running=True)
        self.collect()
        self.assertTrue(shared.exists())
        self.assertEqual(self.expired, [])

    def test_quota_is_checked_even_on_large_filesystem(self):
        self.file('old.part', 10)
        self.policy = storage_gc.Policy(quota=1)
        self.assertIsNotNone(storage_gc.admission_error(root=str(self.root), policy=self.policy))
        self.collect()
        self.assertFalse((self.root / 'old.part').exists())
        self.assertIsNone(storage_gc.admission_error(root=str(self.root), policy=self.policy))
