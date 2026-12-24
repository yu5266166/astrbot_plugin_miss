import hashlib
import re
from difflib import SequenceMatcher
import os
import sqlite3
import threading
import time
import uuid
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from contextlib import contextmanager

from .schedule import pause_reason


class PlanRevisionConflict(RuntimeError):
    pass


class MissStorage:
    """Independent SQLite store. Conversation text is never retained here."""

    def __init__(self, db_path, default_timezone='Asia/Shanghai'):
        self.default_timezone = default_timezone or 'Asia/Shanghai'
        self.db_path = os.fspath(db_path)
        os.makedirs(os.path.dirname(os.path.abspath(self.db_path)), exist_ok=True)
        self._lock = threading.RLock()
        self._init()

    @contextmanager
    def conn(self, write=False):
        with self._lock:
            db = sqlite3.connect(self.db_path, timeout=20)
            db.row_factory = sqlite3.Row
            try:
                if write:
                    db.execute("BEGIN IMMEDIATE")
                yield db
                if write:
                    db.commit()
            except Exception:
                db.rollback()
                raise
            finally:
                db.close()

    def _init(self):
        with self.conn(True) as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS plans(
                    umo TEXT NOT NULL, plan_date TEXT NOT NULL, revision INTEGER NOT NULL DEFAULT 1,
                    created_at REAL NOT NULL, updated_at REAL NOT NULL, status TEXT NOT NULL DEFAULT 'ACTIVE',
                    summary TEXT NOT NULL DEFAULT '', PRIMARY KEY(umo, plan_date));
                CREATE TABLE IF NOT EXISTS opportunities(
                    opportunity_id TEXT PRIMARY KEY, umo TEXT NOT NULL, plan_date TEXT NOT NULL,
                    planned_at REAL NOT NULL, expires_at REAL NOT NULL, topic TEXT NOT NULL DEFAULT '',
                    rationale TEXT NOT NULL DEFAULT '', draft TEXT NOT NULL DEFAULT '', status TEXT NOT NULL,
                    reason TEXT NOT NULL DEFAULT '', revision INTEGER NOT NULL DEFAULT 1, attempt_id TEXT,
                    delivery_ref TEXT, created_at REAL NOT NULL, updated_at REAL NOT NULL);
                CREATE INDEX IF NOT EXISTS idx_miss_due ON opportunities(status, planned_at);
                CREATE UNIQUE INDEX IF NOT EXISTS idx_miss_attempt ON opportunities(attempt_id) WHERE attempt_id IS NOT NULL;
                CREATE INDEX IF NOT EXISTS by_contact ON opportunities(umo, plan_date);
                CREATE INDEX IF NOT EXISTS idx_miss_confirmed ON opportunities(umo, updated_at)
                    WHERE status='SENT_CONFIRMED';
                CREATE TABLE IF NOT EXISTS contacts(
                    umo TEXT PRIMARY KEY, frequency TEXT NOT NULL DEFAULT '均衡', enabled INTEGER NOT NULL DEFAULT 1,
                    timezone TEXT, preference TEXT NOT NULL DEFAULT '', last_inbound REAL NOT NULL DEFAULT 0,
                    last_sent REAL NOT NULL DEFAULT 0, unanswered INTEGER NOT NULL DEFAULT 0,
                    paused INTEGER NOT NULL DEFAULT 0, last_jev REAL NOT NULL DEFAULT 0);
                CREATE TABLE IF NOT EXISTS plan_retries(umo TEXT NOT NULL,plan_date TEXT NOT NULL,attempts INTEGER NOT NULL DEFAULT 0,next_retry REAL NOT NULL DEFAULT 0,deadline REAL NOT NULL DEFAULT 0,last_reason TEXT NOT NULL DEFAULT '',PRIMARY KEY(umo,plan_date));
                CREATE TABLE IF NOT EXISTS audits(
                    id INTEGER PRIMARY KEY AUTOINCREMENT, at REAL NOT NULL, umo_hash TEXT NOT NULL,
                    stage TEXT NOT NULL, status TEXT NOT NULL, reason TEXT NOT NULL, ref TEXT NOT NULL DEFAULT '');
            """)
            self._add_columns(db, 'contacts', {
                'unanswered_date': "TEXT NOT NULL DEFAULT ''",
                'user_id': "TEXT NOT NULL DEFAULT ''", 'bot_id': "TEXT NOT NULL DEFAULT ''",
                'platform': "TEXT NOT NULL DEFAULT ''", 'generation': 'INTEGER NOT NULL DEFAULT 0',
                'evaluate_at': 'REAL NOT NULL DEFAULT 0', 'topic': "TEXT NOT NULL DEFAULT ''",
                'followup': "TEXT NOT NULL DEFAULT ''", 'follow_status': "TEXT NOT NULL DEFAULT ''",
                'display_name': "TEXT NOT NULL DEFAULT ''", 'in_whitelist': 'INTEGER NOT NULL DEFAULT 0',
                'memory_state': "TEXT NOT NULL DEFAULT 'not_checked'", 'memory_plugin': "TEXT NOT NULL DEFAULT ''",
                'memory_reason': "TEXT NOT NULL DEFAULT 'not_checked'", 'memory_checked_at': 'REAL NOT NULL DEFAULT 0'})
            self._add_columns(db, 'opportunities', {
                'reserved_at': 'REAL', 'generation': 'INTEGER', 'invalid_if': "TEXT NOT NULL DEFAULT ''",
                'source': "TEXT NOT NULL DEFAULT ''", 'body_hash': 'TEXT', 'kind': "TEXT NOT NULL DEFAULT 'daily'",
                'evaluation_attempts': 'INTEGER NOT NULL DEFAULT 0', 'next_evaluation_at': 'REAL NOT NULL DEFAULT 0',
                'topic_key': "TEXT NOT NULL DEFAULT ''", 'activity_key': "TEXT NOT NULL DEFAULT ''", 'care_key': "TEXT NOT NULL DEFAULT ''"})
            db.execute("CREATE UNIQUE INDEX IF NOT EXISTS one_send ON opportunities(umo) WHERE status='SENDING'")
            # Drafts are regenerated from current history at send time; remove any legacy persisted copies.
            db.execute("UPDATE opportunities SET draft='' WHERE draft!=''")
            # Retain legacy revision snapshots for audit, but hide them from the active itinerary.
            pending=db.execute("SELECT opportunity_id,umo,plan_date,topic FROM opportunities WHERE status='PENDING' ORDER BY umo,plan_date,planned_at,created_at").fetchall()
            kept={}
            for row in pending:
                text=str(row['topic'] or '').casefold()
                for old,new in (('午间','中午'),('小憩','休息'),('小睡','休息'),('关怀','关心'),('温存','关心'),('道安','问候'),('晚安','问候')): text=text.replace(old,new)
                key=re.sub(r'[^\w]+','',text,flags=re.UNICODE)
                group=(row['umo'],row['plan_date'])
                duplicate=any(key and (key==prev or key in prev or prev in key or SequenceMatcher(None,key,prev).ratio()>=0.78) for prev in kept.get(group,[]))
                if duplicate:
                    db.execute("UPDATE opportunities SET status='CANCELLED',reason='duplicate_pending_topic' WHERE opportunity_id=? AND status='PENDING'",(row['opportunity_id'],))
                    db.execute("INSERT INTO audits(at,umo_hash,stage,status,reason,ref) VALUES(?,?,?,?,?,?)",(time.time(),hashlib.sha256(str(row['umo']).encode('utf-8')).hexdigest()[:12],'plan_cleanup','REMOVED','duplicate_pending_topic',row['opportunity_id']))
                else:
                    kept.setdefault(group,[]).append(key)

    @staticmethod
    def _add_columns(db, table, definitions):
        present = {row['name'] for row in db.execute(f'PRAGMA table_info({table})')}
        for name, declaration in definitions.items():
            if name not in present:
                db.execute(f'ALTER TABLE {table} ADD COLUMN {name} {declaration}')

    @staticmethod
    def new_id():
        return uuid.uuid4().hex

    @staticmethod
    def safe_hash(umo):
        return hashlib.sha256(str(umo).encode('utf-8')).hexdigest()[:12]

    def ensure_contact(self, umo, frequency='均衡', timezone=None, display_name=None, in_whitelist=False):
        with self.conn(True) as db:
            day = self.local_time({'timezone': timezone}, time.time()).date().isoformat()
            db.execute('INSERT INTO contacts(umo,frequency,timezone,display_name,in_whitelist,unanswered_date) VALUES(?,?,?,?,?,?) ON CONFLICT(umo) DO NOTHING',
                       (umo, frequency, timezone, str(display_name or ''), int(bool(in_whitelist)), day))
            if in_whitelist:
                db.execute('UPDATE contacts SET in_whitelist=1 WHERE umo=?',(umo,))
        return self.get_contact(umo)

    def local_time(self, contact, stamp):
        try:
            zone = ZoneInfo(contact.get('timezone') or self.default_timezone)
        except (ZoneInfoNotFoundError, ValueError, TypeError):
            zone = ZoneInfo('Asia/Shanghai')
        return datetime.fromtimestamp(stamp, zone)

    def _daily_contact(self, db, row, stamp, *, persist=False):
        contact = dict(row)
        local = self.local_time(contact, stamp)
        day = local.date().isoformat()
        if contact['unanswered_date'] == day:
            return contact
        # Use the send instant, not the original plan's timezone or a delayed receipt.
        start = local.replace(hour=0, minute=0, second=0, microsecond=0, fold=0)
        count = db.execute('''SELECT COUNT(*) FROM opportunities
            WHERE umo=? AND status='SENT_CONFIRMED'
            AND COALESCE(reserved_at, updated_at)>=? AND COALESCE(reserved_at, updated_at)<?
            AND COALESCE(reserved_at, updated_at)>?''',
            (contact['umo'], start.timestamp(), (start+timedelta(days=1)).timestamp(), contact['last_inbound'])).fetchone()[0]
        if persist:
            db.execute('UPDATE contacts SET unanswered=?, unanswered_date=? WHERE umo=?',
                       (count, day, contact['umo']))
        contact.update(unanswered=count, unanswered_date=day)
        return contact

    def get_contact(self, umo):
        with self.conn() as db:
            row = db.execute('SELECT * FROM contacts WHERE umo=?', (umo,)).fetchone()
            return self._daily_contact(db, row, time.time()) if row else None

    def roll_days(self):
        # Re-read under the write lock only for contacts crossing midnight.
        now = time.time()
        with self.conn() as db:
            stale = [r['umo'] for r in db.execute('SELECT umo,timezone,unanswered_date FROM contacts')
                     if r['unanswered_date'] != self.local_time(dict(r), now).date().isoformat()]
        if stale:
            with self.conn(True) as db:
                now = time.time()
                for umo in stale:
                    row = db.execute('SELECT * FROM contacts WHERE umo=?', (umo,)).fetchone()
                    if row:
                        self._daily_contact(db, row, now, persist=True)

    def set_contact_options(self, umo, frequency=None, enabled=None, timezone=None, preference=None, display_name=None, in_whitelist=None):
        aliases = {'low': '少聊', 'balanced': '均衡', 'high': '多聊', 'very_high': '超多聊'}
        allowed = {'少聊', '均衡', '多聊', '超多聊'}
        if frequency is not None:
            frequency = aliases.get(str(frequency), str(frequency).split('（')[0].strip())
            if frequency not in allowed:
                raise ValueError('invalid_frequency')
        if timezone:
            try:
                ZoneInfo(str(timezone))
            except (ZoneInfoNotFoundError, ValueError):
                raise ValueError('invalid_timezone') from None
        self.ensure_contact(umo)
        updates, values = [], []
        for key, value in (('frequency', frequency), ('enabled', None if enabled is None else int(bool(enabled))),
                           ('timezone', timezone), ('preference', preference), ('display_name', display_name), ('in_whitelist', None if in_whitelist is None else int(bool(in_whitelist)))):
            if value is not None:
                updates.append(f'{key}=?'); values.append(value)
        if updates:
            if timezone is not None:
                updates.append("unanswered_date=''")
            values.append(umo)
            with self.conn(True) as db:
                db.execute(f"UPDATE contacts SET {','.join(updates)} WHERE umo=?", values)
        return self.get_contact(umo)

    def list_contacts(self, enabled_only=False):
        with self.conn() as db:
            query="SELECT * FROM contacts WHERE in_whitelist=1 AND umo LIKE '%:FriendMessage:%'"
            if enabled_only: query += ' AND enabled=1'
            now = time.time()
            return [self._daily_contact(db, r, now) for r in db.execute(query+' ORDER BY display_name,umo')]

    def set_memory_state(self, umo, state, plugin='', reason='', checked_at=None):
        self.ensure_contact(umo)
        with self.conn(True) as db:
            db.execute('UPDATE contacts SET memory_state=?,memory_plugin=?,memory_reason=?,memory_checked_at=? WHERE umo=?',
                       (str(state or 'not_checked')[:32], str(plugin or '')[:80], str(reason or '')[:120], time.time() if checked_at is None else float(checked_at), umo))
        return self.get_contact(umo)

    def get_memory_state(self, umo):
        row = self.get_contact(umo) or {}
        return {'state': row.get('memory_state') or 'not_checked', 'plugin': row.get('memory_plugin') or '',
                'reason': row.get('memory_reason') or 'not_checked', 'checked_at': float(row.get('memory_checked_at') or 0)}

    def cancel_pending_for_contact(self, umo, reason='contact_removed', stale_plan=True):
        now = time.time()
        with self.conn(True) as db:
            db.execute("UPDATE opportunities SET status='CANCELLED',reason=?,draft='',updated_at=? WHERE umo=? AND status IN ('PENDING','PROCESSING')",
                       (str(reason)[:100], now, umo))
            # An admin edit invalidates plans, but is not a reply. Preserve the
            # current in-flight receipt only if no inbound has already won.
            db.execute("UPDATE opportunities SET generation=generation+1 WHERE umo=? AND status='SENDING' "
                       "AND generation=(SELECT generation FROM contacts WHERE umo=?)", (umo, umo))
            db.execute('UPDATE contacts SET generation=generation+1 WHERE umo=?', (umo,))
            if stale_plan:
                db.execute("UPDATE plans SET status='STALE',updated_at=? WHERE umo=? AND plan_date>=date('now','-1 day')", (now, umo))

    def mark_plan_stale(self, umo, plan_date=None):
        with self.conn(True) as db:
            if plan_date:
                db.execute("UPDATE plans SET status='STALE',updated_at=? WHERE umo=? AND plan_date=?", (time.time(), umo, plan_date))
            else:
                db.execute("UPDATE plans SET status='STALE',updated_at=? WHERE umo=?", (time.time(), umo))

    def set_whitelisted(self, umo, enabled=True, display_name=None):
        self.ensure_contact(umo)
        with self.conn(True) as db:
            db.execute('UPDATE contacts SET in_whitelist=?,display_name=COALESCE(?,display_name),enabled=CASE WHEN ?=1 THEN enabled ELSE 0 END WHERE umo=?',
                       (int(bool(enabled)),display_name,int(bool(enabled)),umo))
        return self.get_contact(umo)

    def plan_state(self, umo, local, rows, retry):
        day = local.date().isoformat()
        if self.has_plan(umo, day):
            return 'SAVED' if rows else 'SAVED_EMPTY'
        if retry:
            if local.hour >= 22 or max(local.timestamp(),retry['next_retry']) >= retry['deadline']:
                return 'RETRY_EXHAUSTED'
            return 'RETRY_DUE' if local.timestamp() >= retry['next_retry'] else 'RETRY_WAIT'
        return 'NO_REMAINING_SLOTS' if local.hour >= 22 else 'NOT_GENERATED'

    def schedule_retry(self, umo, plan_date, next_retry, deadline, reason):
        with self.conn(True) as db:
            db.execute("""INSERT INTO plan_retries(umo,plan_date,attempts,next_retry,deadline,last_reason)
                VALUES(?,?,1,?,?,?) ON CONFLICT(umo,plan_date) DO UPDATE SET
                attempts=plan_retries.attempts+1,next_retry=excluded.next_retry,deadline=excluded.deadline,last_reason=excluded.last_reason""",
                (umo,plan_date,next_retry,deadline,str(reason)[:100]))

    def get_retry(self, umo, plan_date):
        with self.conn() as db:
            row=db.execute('SELECT * FROM plan_retries WHERE umo=? AND plan_date=?',(umo,plan_date)).fetchone()
            return dict(row) if row else None

    def clear_retry(self, umo, plan_date):
        with self.conn(True) as db: db.execute('DELETE FROM plan_retries WHERE umo=? AND plan_date=?',(umo,plan_date))

    def inbound(self, umo, stamp=None, user_id=None, bot_id=None, platform=None, *, quiet=False):
        stamp = time.time() if stamp is None else float(stamp)
        with self.conn(True) as db:
            db.execute('''INSERT INTO contacts(umo,last_inbound,unanswered,user_id,bot_id,platform)
                VALUES(?,?,0,?,?,?) ON CONFLICT(umo) DO UPDATE SET last_inbound=excluded.last_inbound,
                unanswered=0, paused=0, generation=contacts.generation+1,
                user_id=CASE WHEN excluded.user_id='' THEN contacts.user_id ELSE excluded.user_id END,
                bot_id=CASE WHEN excluded.bot_id='' THEN contacts.bot_id ELSE excluded.bot_id END,
                platform=CASE WHEN excluded.platform='' THEN contacts.platform ELSE excluded.platform END''',
                (umo, stamp, str(user_id or ''), str(bot_id or ''), str(platform or '')))
            row = db.execute('SELECT timezone FROM contacts WHERE umo=?', (umo,)).fetchone()
            day = self.local_time(dict(row), stamp).date().isoformat()
            db.execute('UPDATE contacts SET unanswered_date=? WHERE umo=?', (day, umo))
            if quiet:
                db.execute('UPDATE contacts SET paused=1 WHERE umo=?', (umo,))
            # Only a currently-due/claimed evaluation is invalidated. Future daily opportunities remain scheduled.
            db.execute("UPDATE opportunities SET status='CANCELLED',reason='user_interrupted',updated_at=? "
                       "WHERE umo=? AND status IN ('PROCESSING','PENDING') AND planned_at<=? AND kind!='sent'",
                       (stamp, umo, stamp))
            db.execute("UPDATE opportunities SET generation=(SELECT generation FROM contacts WHERE umo=?) WHERE umo=? AND status='PENDING' AND planned_at>?",
                       (umo, umo, stamp))
        self.audit(umo, 'inbound', 'RECEIVED', 'user_message')

    def save_plan(self, umo, plan_date, items, summary='', now=None, expected_generation=None, expected_revision=None, return_details=False):
        now = time.time() if now is None else float(now)
        with self.conn(True) as db:
            if expected_generation is not None:
                contact = db.execute('SELECT generation FROM contacts WHERE umo=?', (umo,)).fetchone()
                if not contact or int(contact['generation']) != int(expected_generation):
                    return None
            old = db.execute('SELECT revision FROM plans WHERE umo=? AND plan_date=?', (umo, plan_date)).fetchone()
            actual_revision = int(old['revision']) if old else 0
            if expected_revision is not None and actual_revision != int(expected_revision):
                raise PlanRevisionConflict('plan_changed_after_preview')
            total_before = db.execute("SELECT COUNT(*) AS n FROM opportunities WHERE umo=? AND plan_date=? AND NOT (status='CANCELLED' AND reason IN ('plan_revised','duplicate_pending_topic'))", (umo, plan_date)).fetchone()['n']
            replaceable = db.execute("SELECT COUNT(*) AS n FROM opportunities WHERE umo=? AND plan_date=? AND status='PENDING' AND planned_at>?", (umo, plan_date, now)).fetchone()['n']
            revision = actual_revision + 1
            db.execute('''INSERT INTO plans(umo,plan_date,revision,created_at,updated_at,status,summary)
                VALUES(?,?,?,?,?,'ACTIVE',?) ON CONFLICT(umo,plan_date) DO UPDATE SET
                revision=excluded.revision,updated_at=excluded.updated_at,status='ACTIVE',summary=excluded.summary''',
                (umo, plan_date, revision, now, now, str(summary)[:500]))
            # Archive only superseded, unsent opportunities. Delivery attempts and outcomes
            # remain immutable and available for accounting/audit.
            db.execute("UPDATE opportunities SET status='CANCELLED',reason='plan_revised',updated_at=? WHERE umo=? AND plan_date=? AND status='PENDING' AND planned_at>?",
                       (now, umo, plan_date, now))
            db.execute('DELETE FROM plan_retries WHERE umo=? AND plan_date=?', (umo, plan_date))
            contact = db.execute('SELECT generation FROM contacts WHERE umo=?', (umo,)).fetchone()
            current_generation = int(contact['generation']) if contact else 0
            for item in items:
                planned = item.get('planned_at')
                if hasattr(planned, 'timestamp'):
                    planned = planned.timestamp()
                planned = float(planned or now)
                expires = item.get('expires_at')
                if expires is None:
                    expires = planned + float(item.get('expires_minutes', 45)) * 60
                elif hasattr(expires, 'timestamp'):
                    expires = expires.timestamp()
                db.execute('''INSERT INTO opportunities(opportunity_id,umo,plan_date,planned_at,expires_at,topic,
                    rationale,draft,status,revision,created_at,updated_at,kind,source,generation,invalid_if,
                    topic_key,activity_key,care_key)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                    (str(item.get('opportunity_id') or self.new_id()), umo, plan_date, planned, float(expires),
                     str(item.get('topic') or '')[:300], str(item.get('rationale') or '')[:500],
                     '', 'PENDING', revision, now, now, str(item.get('kind') or 'daily'),
                     str(item.get('source') or 'daily_plan'), current_generation, str(item.get('invalid_if') or '')[:200],
                     str(item.get('topic_key') or '')[:120], str(item.get('activity_key') or '')[:120], str(item.get('care_key') or '')[:120]))
        return {'revision': revision, 'replaced_count': int(replaceable), 'preserved_count': int(total_before - replaceable)} if return_details else revision

    def plan_revision(self, umo, plan_date):
        with self.conn() as db:
            row=db.execute('SELECT revision FROM plans WHERE umo=? AND plan_date=?',(umo,plan_date)).fetchone()
            return int(row['revision']) if row else 0

    def has_plan(self, umo, plan_date):
        with self.conn() as db:
            return db.execute("SELECT 1 FROM plans WHERE umo=? AND plan_date=? AND status='ACTIVE'", (umo, plan_date)).fetchone() is not None

    def list_plan(self, umo, plan_date):
        with self.conn() as db:
            return [dict(r) for r in db.execute("SELECT * FROM opportunities WHERE umo=? AND plan_date=? AND NOT (status='CANCELLED' AND reason IN ('plan_revised','duplicate_pending_topic')) ORDER BY planned_at", (umo, plan_date))]

    def expire_pending(self, now):
        with self.conn(True) as db:
            db.execute("UPDATE opportunities SET status='EXPIRED',reason='expired',updated_at=? WHERE status='PENDING' AND expires_at<=?", (now, now))

    def due(self, now=None):
        now = time.time() if now is None else float(now)
        with self.conn() as db:
            return [dict(r) for r in db.execute("SELECT * FROM opportunities WHERE status='PENDING' AND planned_at<=? AND expires_at>? AND next_evaluation_at<=? ORDER BY planned_at", (now, now, now))]

    def claim(self, opportunity_id, now=None):
        now = time.time() if now is None else float(now)
        with self.conn(True) as db:
            cur = db.execute("UPDATE opportunities SET status='PROCESSING',generation=(SELECT generation FROM contacts WHERE contacts.umo=opportunities.umo),updated_at=? WHERE opportunity_id=? AND status='PENDING' AND planned_at<=? AND expires_at>? AND next_evaluation_at<=?", (now, opportunity_id, now, now, now))
            if not cur.rowcount:
                return None
            row = db.execute('SELECT * FROM opportunities WHERE opportunity_id=?', (opportunity_id,)).fetchone()
            return dict(row)

    def recover(self, now=None):
        now = time.time() if now is None else float(now)
        with self.conn(True) as db:
            db.execute("UPDATE opportunities SET status='EXPIRED',reason='expired',updated_at=? WHERE status IN ('PENDING','PROCESSING') AND expires_at<=?", (now, now))
            uncertain = [r['umo'] for r in db.execute("SELECT umo FROM opportunities WHERE status='SENDING'").fetchall()]
            db.execute("UPDATE opportunities SET status='DELIVERY_UNKNOWN',reason='restart_during_send',updated_at=? WHERE status='SENDING'", (now,))
            for umo in uncertain:
                # Unknown delivery consumes quota/cooldown, but is not confirmed as received.
                db.execute('UPDATE contacts SET last_sent=? WHERE umo=?', (now, umo))
            db.execute("UPDATE opportunities SET status='MODEL_ERROR',reason='restart_during_evaluation',draft='',updated_at=? WHERE status='PROCESSING'", (now,))

    def evaluation_gate(self, opportunity_id, umo, max_count, min_interval, now=None, unanswered_limit=3, policy='pause'):
        now = time.time() if now is None else float(now)
        with self.conn() as db:
            row=db.execute('SELECT plan_date,status,expires_at FROM opportunities WHERE opportunity_id=? AND umo=?',(opportunity_id,umo)).fetchone()
            if not row or row['status']!='PROCESSING': return 'candidate_not_pending'
            if row['expires_at']<=now: return 'expired'
            contact=db.execute('SELECT * FROM contacts WHERE umo=?',(umo,)).fetchone()
            if not contact: return 'contact_missing'
            contact = self._daily_contact(db, contact, now)
            gate=pause_reason(contact,{'active_minutes':0,'unanswered_policy':policy,'unanswered_limit':unanswered_limit,'min_interval_minutes':min_interval/60},now)
            if gate: return gate
            used=db.execute("SELECT COUNT(*) n FROM opportunities WHERE umo=? AND plan_date=? AND status IN ('SENDING','SENT_CONFIRMED','DELIVERY_UNKNOWN')",(umo,row['plan_date'])).fetchone()['n']
            if used>=int(max_count): return 'daily_limit'
            if contact['last_sent'] and now-contact['last_sent']<min_interval: return 'min_interval'
            return ''

    def end_evaluation(self, opportunity_id, status, reason):
        """Never overwrite a cancellation that won the race with a model response."""
        if status not in {'MODEL_ERROR', 'SKIPPED_RULE', 'SKIPPED_MODEL', 'EXPIRED', 'CANCELLED'}:
            raise ValueError('invalid_evaluation_status')
        with self.conn(True) as db:
            cur = db.execute("UPDATE opportunities SET status=?,reason=?,draft='',updated_at=? WHERE opportunity_id=? AND status='PROCESSING'",
                             (status, str(reason)[:100], time.time(), opportunity_id))
            return bool(cur.rowcount)

    def defer_evaluation(self, opportunity_id, until, reason):
        # Defer the same claim, never create another opportunity or spend quota.
        with self.conn(True) as db:
            return bool(db.execute(
                "UPDATE opportunities SET status='PENDING',reason=?,next_evaluation_at=?,updated_at=? "
                "WHERE opportunity_id=? AND status='PROCESSING' AND expires_at>?",
                (reason, until, time.time(), opportunity_id, until)).rowcount)

    def retry_model_timeout(self, opportunity_id, now=None, max_attempts=3, *, calls=1):
        """Persist bounded retries for model evaluation only, never platform sends."""
        now = time.time() if now is None else float(now)
        delays = (30, 120)
        with self.conn(True) as db:
            row = db.execute("SELECT evaluation_attempts,status,reason,expires_at FROM opportunities WHERE opportunity_id=?", (opportunity_id,)).fetchone()
            if not row or row['status'] != 'PROCESSING':
                return {'retry': False, 'attempts': int(row['evaluation_attempts']) if row else 0, 'reason': str(row['reason'] or 'candidate_not_processing') if row else 'candidate_not_processing', 'status': str(row['status']) if row else ''}
            attempts = int(row['evaluation_attempts']) + calls
            if attempts >= int(max_attempts):
                reason = f'model_timeout_attempts_{attempts}'
                db.execute("UPDATE opportunities SET evaluation_attempts=?,status='MODEL_ERROR',reason=?,draft='',updated_at=? WHERE opportunity_id=? AND status='PROCESSING'", (attempts, reason, now, opportunity_id))
                return {'retry': False, 'attempts': attempts, 'reason': reason}
            next_at = now + delays[min(attempts - 1, len(delays) - 1)]
            if next_at >= float(row['expires_at']):
                db.execute("UPDATE opportunities SET evaluation_attempts=?,status='EXPIRED',reason='model_timeout_retry_expired',draft='',updated_at=? WHERE opportunity_id=? AND status='PROCESSING'", (attempts, now, opportunity_id))
                return {'retry': False, 'attempts': attempts, 'reason': 'model_timeout_retry_expired'}
            db.execute("UPDATE opportunities SET evaluation_attempts=?,next_evaluation_at=?,status='PENDING',reason='model_timeout_retry_scheduled',draft='',updated_at=? WHERE opportunity_id=? AND status='PROCESSING'", (attempts, next_at, now, opportunity_id))
            return {'retry': True, 'attempts': attempts, 'next_retry_at': next_at, 'reason': 'model_timeout_retry_scheduled'}

    def reserve_delivery(self, opportunity_id, umo, day_start, day_end, max_count, min_interval, now=None, unanswered_limit=3, policy='pause'):
        now = time.time() if now is None else float(now)
        attempt = uuid.uuid4().hex
        with self.conn(True) as db:
            row = db.execute('SELECT * FROM opportunities WHERE opportunity_id=? AND umo=?', (opportunity_id, umo)).fetchone()
            if not row or row['status'] != 'PROCESSING':
                return None, 'candidate_not_pending'
            if row['expires_at'] <= now:
                db.execute("UPDATE opportunities SET status='EXPIRED',reason='expired',updated_at=? WHERE opportunity_id=?", (now, opportunity_id)); return None, 'expired'
            contact = db.execute('SELECT * FROM contacts WHERE umo=?', (umo,)).fetchone()
            if not contact:
                return None, 'contact_missing'
            if not contact['enabled'] or not contact['in_whitelist']:
                return None, 'not_whitelisted'
            if row['generation'] != contact['generation']:
                return None, 'user_interrupted'
            if not (day_start <= now < day_end):
                return None, 'expired'
            if db.execute("SELECT 1 FROM opportunities WHERE umo=? AND status='SENDING'", (umo,)).fetchone():
                return None, 'delivery_in_progress'
            contact = self._daily_contact(db, contact, now, persist=True)
            gate = pause_reason(contact, {'active_minutes': 0, 'unanswered_policy': policy,
                'unanswered_limit': unanswered_limit, 'min_interval_minutes': min_interval / 60}, now)
            if gate:
                return None, gate
            used = db.execute(f"SELECT COUNT(*) n FROM opportunities WHERE umo=? AND plan_date=? AND status IN ('SENDING','SENT_CONFIRMED','DELIVERY_UNKNOWN')", (umo, row['plan_date'])).fetchone()['n']
            if used >= int(max_count):
                return None, 'daily_limit'
            if contact['last_sent'] and now - contact['last_sent'] < min_interval:
                return None, 'min_interval'
            cur = db.execute("UPDATE opportunities SET status='SENDING',attempt_id=?,reserved_at=?,updated_at=?,draft='' WHERE opportunity_id=? AND status='PROCESSING'", (attempt, now, now, opportunity_id))
            if not cur.rowcount:
                return None, 'candidate_not_pending'
            return attempt, ''

    def finish(self, opportunity_id, status, reason='', delivery_ref=''):
        with self.conn(True) as db:
            if status not in {'SEND_FAILED','DELIVERY_UNKNOWN','SENT_CONFIRMED'}:
                raise ValueError('invalid_delivery_status')
            row = db.execute("SELECT umo,generation,COALESCE(reserved_at,updated_at) AS sent_at FROM opportunities WHERE opportunity_id=? AND status='SENDING'", (opportunity_id,)).fetchone()
            if not row:
                return False
            now = time.time()
            # Roll before recording this receipt so a migration cannot count it twice.
            contact = db.execute('SELECT * FROM contacts WHERE umo=?', (row['umo'],)).fetchone()
            if contact:
                self._daily_contact(db, contact, now, persist=True)
            db.execute('UPDATE opportunities SET status=?,reason=?,delivery_ref=?,draft=\'\',updated_at=? WHERE opportunity_id=?',
                       (status, str(reason)[:100], str(delivery_ref or '')[:200], now, opportunity_id))
            if status == 'SENT_CONFIRMED':
                sent_day = self.local_time(dict(contact),row['sent_at']).date().isoformat() if contact else None
                db.execute('''UPDATE contacts SET last_sent=?, unanswered=unanswered+
                    CASE WHEN generation=? AND unanswered_date=? THEN 1 ELSE 0 END WHERE umo=?''',
                    (now, row['generation'], sent_day, row['umo']))
            elif status == 'DELIVERY_UNKNOWN':
                # Charge quota and cooldown, but never infer an unanswered message without confirmation.
                db.execute('UPDATE contacts SET last_sent=? WHERE umo=?', (now, row['umo']))
            return True

    def audit(self, umo, stage, status, reason, ref=''):
        with self.conn(True) as db:
            db.execute('INSERT INTO audits(at,umo_hash,stage,status,reason,ref) VALUES(?,?,?,?,?,?)',
                       (time.time(), self.safe_hash(umo), str(stage)[:40], str(status)[:40], str(reason)[:120], str(ref)[:120]))

    def last_confirmed_at(self, umo):
        # last_sent also tracks unknown deliveries for cooldown, not for receipts.
        with self.conn() as db:
            return db.execute("SELECT MAX(updated_at) FROM opportunities WHERE umo=? AND status='SENT_CONFIRMED'",
                              (umo,)).fetchone()[0]

    def daily_usage(self, umo, plan_date):
        with self.conn() as db:
            row = db.execute("SELECT COUNT(*) n FROM opportunities WHERE umo=? AND plan_date=? AND status IN ('SENDING','SENT_CONFIRMED','DELIVERY_UNKNOWN')", (umo, plan_date)).fetchone()
            return int(row['n'])

    def audits(self, limit=200, umo=None):
        with self.conn() as db:
            limit_value=max(1,min(int(limit),1000))
            if umo:
                return [dict(r) for r in db.execute('SELECT at,umo_hash,stage,status,reason,ref FROM audits WHERE umo_hash=? ORDER BY id DESC LIMIT ?', (self.safe_hash(umo), limit_value))]
            return [dict(r) for r in db.execute('SELECT at,umo_hash,stage,status,reason,ref FROM audits ORDER BY id DESC LIMIT ?', (limit_value,))]
