"""Retention and pressure control for the bot's dedicated download directory."""
import asyncio
import functools
import logging
import os
import shutil
import stat
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass

from config import DOWNLOAD_DIR

logger = logging.getLogger(__name__)
GIB = 1024 ** 3
_lock = threading.RLock()
_general_writers = 0


@dataclass(frozen=True)
class Policy:
    interval: float = 300
    live_ttl: float = 86400
    orphan_ttl: float = 3600
    upload_ttl: float = 86400
    soft: float = 85
    hard: float = 95
    quota: float = 0

    @classmethod
    def from_env(cls):
        p = cls(
            interval=max(15, float(os.getenv('DOWNLOAD_GC_INTERVAL_SECONDS', '300'))),
            live_ttl=max(0, float(os.getenv('DOWNLOAD_LIVE_TTL_SECONDS', '86400'))),
            orphan_ttl=max(0, float(os.getenv('DOWNLOAD_ORPHAN_TTL_SECONDS', '3600'))),
            upload_ttl=max(0, float(os.getenv('DOWNLOAD_UPLOAD_TTL_SECONDS', '86400'))),
            soft=float(os.getenv('DOWNLOAD_DISK_SOFT_PERCENT', '85')),
            hard=float(os.getenv('DOWNLOAD_DISK_HARD_PERCENT', '95')),
            quota=max(0, float(os.getenv('MAX_DISK_GB', '0'))) * GIB,
        )
        if not 0 < p.soft < p.hard < 100:
            raise ValueError('Disk thresholds must satisfy 0 < soft < hard < 100')
        return p


@contextmanager
def general_writer():
    global _general_writers
    with _lock:
        _general_writers += 1
    try:
        yield
    finally:
        with _lock:
            _general_writers -= 1


def protects_general(func):
    """Keep shared ID-based yt-dlp filenames safe, including executor work."""
    if asyncio.iscoroutinefunction(func):
        @functools.wraps(func)
        async def async_wrapper(*args, **kwargs):
            with general_writer():
                return await func(*args, **kwargs)
        return async_wrapper
    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        with general_writer():
            return func(*args, **kwargs)
    return wrapper


def path_key(path):
    return os.path.abspath(os.fspath(path))


def live_name(path):
    return os.path.basename(path).startswith('live_')


def active_path(path, live_ids, general_busy):
    # IDs from arbitrary extractors can collide with our live filename prefix.
    # Until downloads have isolated work directories, protect ALL shared files
    # during ordinary download/playlist work.
    if general_busy:
        return True
    name = os.path.basename(path)
    return any(name.startswith('live_' + str(task_id) + '_') for task_id in live_ids)


def files(root):
    """Only regular files in downloads; never follow links or other devices."""
    if os.path.islink(root):
        return
    root_dev = os.stat(root).st_dev
    for directory, dirs, names in os.walk(root, followlinks=False):
        safe_dirs = []
        for name in dirs:
            try:
                info = os.lstat(os.path.join(directory, name))
                if stat.S_ISDIR(info.st_mode) and info.st_dev == root_dev:
                    safe_dirs.append(name)
            except OSError:
                pass
        dirs[:] = safe_dirs
        for name in names:
            path = path_key(os.path.join(directory, name))
            try:
                info = os.lstat(path)
                if stat.S_ISREG(info.st_mode) and info.st_dev == root_dev:
                    yield path, info
            except OSError:
                continue


def usage(root, policy, entries=None):
    disk = shutil.disk_usage(root)
    physical = 100 * disk.used / disk.total if disk.total else 100
    quota_bytes = sum(info.st_size for _, info in (files(root) if entries is None else entries)) if policy.quota else 0
    quota_percent = 100 * quota_bytes / policy.quota if policy.quota else 0
    return max(physical, quota_percent), disk.free


def admission_error(estimated_bytes=0, *, root=None, policy=None):
    root = DOWNLOAD_DIR if root is None else root
    policy = policy or Policy.from_env()
    percent, free = usage(root, policy)
    if percent >= policy.hard:
        return f'Low disk space ({percent:.1f}% used; limit {policy.hard:g}%).'
    if estimated_bytes > free:
        return 'Insufficient free space for estimated download size.'
    if policy.quota and estimated_bytes:
        size = sum(info.st_size for _, info in files(root))
        if size + estimated_bytes > policy.quota:
            return 'Estimated download would exceed MAX_DISK_GB.'
    return None


def upload_paths(job):
    return {path_key(p) for p in [job.source_file_path, *job.files_to_upload, job.thumb_path] if p}


def remove_file(path, expected):
    """Recheck identity and modification time immediately before unlinking."""
    try:
        current = os.lstat(path)
        if (not stat.S_ISREG(current.st_mode) or
                (current.st_dev, current.st_ino, current.st_mtime_ns, current.st_size) !=
                (expected.st_dev, expected.st_ino, expected.st_mtime_ns, expected.st_size)):
            return False
        os.unlink(path)
        return True
    except OSError:
        logger.warning('Could not remove download artifact %s', path, exc_info=True)
        return False


def collect(root, policy, jobs, live_ids, expire, *, now=None):
    """Expire inactive files and retries, then reclaim oldest idle files.

    Run synchronously on the event loop so no new retry or live registration can
    start between the protection snapshot and unlink. Thread lock also excludes
    new ordinary yt-dlp writers.
    """
    now = time.time() if now is None else now
    with _lock:
        if _general_writers:
            return 0, 0
        entries = dict(files(root))
        all_jobs = list(jobs.values())
        by_job = {job.job_id: upload_paths(job) for job in all_jobs}
        protected = set().union(*by_job.values()) if by_job else set()
        removed = reclaimed = 0
        quota_bytes = sum(info.st_size for info in entries.values()) if policy.quota else 0

        def drop(path):
            nonlocal removed, reclaimed, quota_bytes
            info = entries.get(path)
            if info is not None and remove_file(path, info):
                removed += 1
                reclaimed += info.st_size
                quota_bytes -= info.st_size
                del entries[path]

        def pressure():
            disk = shutil.disk_usage(root)
            physical = 100 * disk.used / disk.total if disk.total else 100
            return max(physical, 100 * quota_bytes / policy.quota if policy.quota else 0) >= policy.soft

        def safe_job(job):
            paths = by_job[job.job_id]
            return (not job.running and
                    not any(active_path(path, live_ids, False) for path in paths) and
                    not any(paths & by_job[other.job_id] for other in all_jobs
                            if other.job_id != job.job_id and other.job_id in jobs))

        def drop_job(job, reason):
            # Invalidate the retry and durably queue its notice BEFORE unlink.
            expire(job, reason)
            for path in by_job[job.job_id]:
                protected.discard(path)
                drop(path)

        waiting = sorted(all_jobs, key=lambda j: j.retained_since or now)
        for job in waiting:
            if job.job_id in jobs and safe_job(job) and job.retained_since is not None and now - job.retained_since >= policy.upload_ttl:
                drop_job(job, 'retention expired')

        candidates = sorted(entries.items(), key=lambda pair: pair[1].st_mtime)
        for path, info in candidates:
            if path in protected or active_path(path, live_ids, False):
                continue
            ttl = policy.live_ttl if live_name(path) else policy.orphan_ttl
            if now - info.st_mtime >= ttl:
                drop(path)

        if pressure():
            for path, _ in candidates:
                if not pressure():
                    break
                if path not in protected and not active_path(path, live_ids, False):
                    drop(path)
        if pressure():
            for job in waiting:
                if not pressure():
                    break
                if job.job_id in jobs and safe_job(job):
                    drop_job(job, 'disk pressure')
        return removed, reclaimed
