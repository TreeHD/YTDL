"""Persistent task journal and notification outbox. One bot instance per data directory."""
import asyncio
import json
import logging
import os
import re
import sqlite3
import time
import uuid
from contextlib import closing, contextmanager

from telegram import InlineKeyboardMarkup
from telegram.error import BadRequest, RetryAfter

logger = logging.getLogger(__name__)
STORE = None
RUN_ID = uuid.uuid4().hex
HEARTBEAT = './data/bot-heartbeat'


def clean(text):
    text = str(text)
    token = os.getenv('BOT_TOKEN')
    if token:
        text = text.replace(token, '[redacted]')
    return re.sub(r'(?i)(https?://|socks5h?://)[^/\s@]+@', r'\1[redacted]@', text)[:3900]


class Journal:
    def __init__(self, path='./data/tasks.db'):
        self.path = path
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        with self.connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS tasks (
                    id TEXT PRIMARY KEY, chat INTEGER, kind TEXT, url TEXT,
                    message INTEGER, stage TEXT, updated REAL, run_id TEXT, payload TEXT
                );
                CREATE TABLE IF NOT EXISTS outbox (
                    id TEXT PRIMARY KEY, chat INTEGER, message INTEGER,
                    text TEXT, markup TEXT, due REAL, attempts INTEGER DEFAULT 0
                );
            """)

    @contextmanager
    def connect(self):
        with closing(sqlite3.connect(self.path, timeout=5)) as db, db:
            db.row_factory = sqlite3.Row
            yield db

    def register(self, key, chat, kind, url, message=None, stage='queued', payload=None):
        with self.connect() as db:
            db.execute("INSERT INTO tasks VALUES (?,?,?,?,?,?,?,?,?)",
                       (key, chat, kind, clean(url), message, stage, time.time(), RUN_ID,
                        json.dumps(payload) if payload is not None else None))

    def update(self, key, stage, message=None, payload=None):
        with self.connect() as db:
            db.execute("UPDATE tasks SET stage=?, updated=?, message=COALESCE(?,message), payload=COALESCE(?,payload) WHERE id=?",
                       (clean(stage)[:300], time.time(), message, json.dumps(payload) if payload is not None else None, key))

    def finish(self, key):
        with self.connect() as db:
            db.execute("DELETE FROM tasks WHERE id=?", (key,))

    @staticmethod
    def insert_notice(db, chat, text, message=None, markup=None, delay=0):
        key = uuid.uuid4().hex
        db.execute("INSERT INTO outbox VALUES (?,?,?,?,?,?,0)",
                   (key, chat, message, clean(text), json.dumps(markup) if markup else None,
                    time.time()+delay))
        return key

    def notice(self, chat, text, message=None, markup=None, delay=0):
        with self.connect() as db:
            return self.insert_notice(db, chat, text, message, markup, delay)

    def acknowledge(self, key):
        with self.connect() as db:
            db.execute("DELETE FROM outbox WHERE id=?", (key,))

    def previous_uploads(self):
        with self.connect() as db:
            return [dict(row) for row in db.execute(
                "SELECT * FROM tasks WHERE kind='upload' AND run_id != ? AND payload IS NOT NULL", (RUN_ID,))]

    def restore(self, row, text, markup):
        with self.connect() as db:
            db.execute("UPDATE tasks SET run_id=?, stage=?, updated=? WHERE id=?",
                       (RUN_ID, 'Awaiting manual upload retry', time.time(), row['id']))
            self.insert_notice(db, row['chat'], text, markup=markup)

    def expire_upload(self, key, chat, job_id, text):
        with self.connect() as db:
            db.execute("DELETE FROM tasks WHERE id=?", (key,))
            # Drop queued messages containing an obsolete retry button.
            db.execute("DELETE FROM outbox WHERE instr(markup, ?) > 0",
                       ('retryupload:' + job_id + '"',))
            self.insert_notice(db, chat, text)

    def recover(self):
        """Atomically turn unfinished old-process tasks into pending notices."""
        with self.connect() as db:
            rows = list(db.execute("SELECT * FROM tasks WHERE run_id != ?", (RUN_ID,)))
            for row in rows:
                stamp = time.strftime('%Y-%m-%d %H:%M:%S UTC', time.gmtime(row['updated']))
                self.insert_notice(db, row['chat'],
                    f"🚨 YTDL task interrupted by a restart.\nType: {row['kind']}\n"
                    f"Last status: {row['stage']}\nLast active: {stamp}\n"
                    f"Task: {row['id']}\nSource: {row['url']}\n"
                    "Unfinished files may be retained temporarily, then cleaned up automatically. Submit the request again if needed.",
                    row['message'])
                db.execute("DELETE FROM tasks WHERE id=?", (row['id'],))
            return len(rows)

    def pending(self):
        with self.connect() as db:
            return [dict(row) for row in db.execute(
                "SELECT * FROM outbox WHERE due<=? ORDER BY due LIMIT 20", (time.time(),))]

    def defer(self, key, seconds):
        with self.connect() as db:
            db.execute("UPDATE outbox SET due=?,attempts=attempts+1 WHERE id=?",
                       (time.time()+seconds, key))


def initialize():
    global STORE
    STORE = Journal()
    return STORE


def register(*args, **kwargs):
    if STORE:
        STORE.register(*args, **kwargs)


def update(key, stage, message=None, payload=None):
    if STORE and key:
        STORE.update(key, stage, message, payload)


def finish(key):
    if STORE and key:
        STORE.finish(key)


def key_of(item):
    return getattr(item, 'journal_id', None)


def message_id(message):
    value = getattr(message, 'message_id', None)
    return value if isinstance(value, int) else None


class TrackedItem(tuple):
    def __new__(cls, item, key):
        obj = super().__new__(cls, item)
        obj.journal_id = key
        return obj


class TrackedQueue(asyncio.Queue):
    def __init__(self, kind):
        super().__init__()
        self.kind = kind

    def put_nowait(self, item):
        if STORE and not isinstance(item, TrackedItem):
            key = uuid.uuid4().hex
            kind = 'live' if self.kind == 'download' and len(item) >= 7 and item[6] else self.kind
            register(key, item[0], kind, item[1], message_id(item[4]) if len(item)>4 else None)
            item = TrackedItem(item, key)
        super().put_nowait(item)


def is_critical(text):
    return str(text).startswith((
        '❌', '🔥', '⚠️ Upload failed', '⚠️ Proxy/source recovery timed out',
        '⚠️ Live recording ended', '⚠️ Live-edge recording finished', '⚠️ Skipped', '⚠️ Playlist ended', '⚠️ Live segment', '🚨',
    ))


def remember_notice(chat, text, markup=None, delay=90):
    """Journal important messages before the original delivery attempt."""
    if STORE and is_critical(text):
        return STORE.notice(chat, text, markup=markup.to_dict() if markup else None, delay=delay)
    return None


def acknowledge(key):
    if STORE and key:
        STORE.acknowledge(key)


async def deliver_pending(bot):
    for row in STORE.pending():
        try:
            markup = InlineKeyboardMarkup.de_json(json.loads(row['markup']), bot) if row['markup'] else None
            if row['message']:
                try:
                    await asyncio.wait_for(bot.edit_message_text(
                        chat_id=row['chat'], message_id=row['message'],
                        text=row['text'], reply_markup=markup), 20)
                except BadRequest as exc:
                    if 'message is not modified' not in str(exc).lower():
                        await asyncio.wait_for(bot.send_message(
                            chat_id=row['chat'], text=row['text'], reply_markup=markup), 20)
            else:
                await asyncio.wait_for(bot.send_message(
                    chat_id=row['chat'], text=row['text'], reply_markup=markup), 20)
            STORE.acknowledge(row['id'])
        except RetryAfter as exc:
            delay = exc.retry_after
            STORE.defer(row['id'], max(1, delay.total_seconds() if hasattr(delay, 'total_seconds') else delay))
        except Exception:
            logger.warning("Durable notification %s deferred", row['id'], exc_info=True)
            STORE.defer(row['id'], min(3600, 15 * 2 ** min(row['attempts'], 8)))


async def notification_worker(bot):
    while True:
        await deliver_pending(bot)
        await asyncio.sleep(3)


async def heartbeat_worker(tasks, monitor):
    while True:
        unhealthy = [name for name, task in tasks.items()
                     if isinstance(task, asyncio.Task) and name != 'heartbeat_task' and task.done()]
        if monitor.task is not None and monitor.task.done():
            unhealthy.append('subscription_monitor')
        if unhealthy:
            logger.error("Background workers exited: %s; marking bot unhealthy", unhealthy)
            try:
                os.unlink(HEARTBEAT)
            except FileNotFoundError:
                pass
            return
        with open(HEARTBEAT + '.tmp', 'w') as handle:
            handle.write(str(time.time()))
        os.replace(HEARTBEAT + '.tmp', HEARTBEAT)
        await asyncio.sleep(15)
