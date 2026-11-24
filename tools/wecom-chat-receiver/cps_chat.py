"""Opt-in CPS signed chat contract for an explicitly bound local account."""

import hashlib
import hmac
import json
import re
import time
import uuid

from receiver import ReceiveError, conversation_id, remark_id
from reply import run_reply, validate_text


QUERY_PATH = '/api/v1/chat/messages/query'
AUTH_FIELDS = {'app_id', 'timestamp', 'nonce', 'sign'}
CLOCK_SKEW_MS = 300_000


class CpsChatError(ReceiveError):
    def __init__(self, code, status):
        super().__init__(code)
        self.status = status


def signature(data, secret):
    # CPS lead protocol: flat scalars, no URL encoding, null/empty excluded.
    def value_text(value):
        return str(value).lower() if type(value) is bool else str(value)
    fields = [f'{key}={value_text(value)}' for key, value in sorted(data.items())
              if key != 'sign' and value is not None and value != '']
    plain = '&'.join(fields) + '&secret=' + secret
    return hashlib.sha256(plain.encode('utf-8')).hexdigest()


def flat_json(raw):
    def pairs(items):
        data = dict(items)
        if len(items) != len(data):
            raise ValueError('duplicate_field')
        return data

    data = json.loads(raw.decode('utf-8'), object_pairs_hook=pairs)
    if not isinstance(data, dict) or any(
            key in ('__proto__', 'prototype', 'constructor')
            or (value is not None and type(value) not in (str, bool, int))
            or (type(value) is int and abs(value) >= 2**53)
            for key, value in data.items()):
        raise ValueError('invalid_cps_body')
    return data


class CpsChat:
    def __init__(self, pilot, settings):
        self.pilot, self.ledger = pilot, pilot.ledger
        if not isinstance(settings, dict):
            raise ValueError('chat_cps_config_invalid')
        self.app = settings.get('appId')
        self.secret = settings.get('secret')
        self.number = settings.get('deviceNumber')
        self.account = settings.get('wecomPhone')
        self.version = settings.get('bindingVersion')
        self.lead = settings.get('replyLead')
        callback_secret = pilot.config.get('callbackSecret')
        if (not isinstance(self.app, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,80}', self.app)
                or not isinstance(self.secret, str) or len(self.secret) < 16
                or not isinstance(callback_secret, str) or len(callback_secret) < 16
                or not isinstance(self.number, str) or set(pilot.phones) != {self.number}
                or pilot.config['accounts'][self.number] != self.account
                or type(self.version) is not int or not 1 <= self.version < 2**53
                or self.lead is not None and (remark_id(self.lead) is None or self.lead != remark_id(self.lead))
                or pilot.reply is not None):
            raise ValueError('chat_cps_config_invalid')
        self.public_id = conversation_id(self.number, self.lead) if self.lead else None
        with self.ledger.lock, self.ledger.db as db:
            db.executescript("""
              CREATE TABLE IF NOT EXISTS cps_chat_owner (
                singleton INTEGER PRIMARY KEY CHECK(singleton=1), app TEXT NOT NULL, phone TEXT NOT NULL,
                account TEXT NOT NULL, version INTEGER NOT NULL, reply_lead TEXT
              );
              CREATE TABLE IF NOT EXISTS cps_chat_nonce (
                app TEXT NOT NULL, nonce TEXT NOT NULL, expires INTEGER NOT NULL, PRIMARY KEY(app,nonce)
              );
              CREATE INDEX IF NOT EXISTS cps_chat_nonce_expiry ON cps_chat_nonce(expires);
              CREATE TABLE IF NOT EXISTS cps_chat_reply (
                id TEXT PRIMARY KEY, app TEXT NOT NULL, client_id TEXT NOT NULL, conversation_id TEXT NOT NULL,
                version INTEGER NOT NULL, body TEXT NOT NULL, status TEXT NOT NULL, error TEXT, created REAL NOT NULL,
                UNIQUE(app,client_id)
              );
              CREATE INDEX IF NOT EXISTS cps_chat_reply_queue ON cps_chat_reply(app,status,created);
            """)
            binding = db.execute('SELECT app,phone,account,version,reply_lead FROM cps_chat_owner').fetchone()
            if binding and (tuple(binding)[:3] != (self.app, self.number, self.account)
                            or self.version < binding['version']
                            or self.version == binding['version'] and self.lead != binding['reply_lead']):
                raise ValueError('chat_cps_binding_changed')
            db.execute('INSERT OR REPLACE INTO cps_chat_owner VALUES(1,?,?,?,?,?)',
                       (self.app, self.number, self.account, self.version, self.lead))
            db.execute("UPDATE cps_chat_reply SET status='unknown',error='chat_reply_interrupted' WHERE status='send_claimed'")
            db.execute("UPDATE cps_chat_reply SET status='failed_before_send',error='chat_reply_interrupted' WHERE status='preparing'")
            db.execute("""UPDATE cps_chat_reply SET status='failed_before_send',error='chat_reply_binding_changed'
                          WHERE status='queued' AND version<>?""", (self.version,))

    def authorize(self, raw):
        try:
            data = flat_json(raw)
            provided = data.get('sign')
            expected = signature(data, self.secret)
        except (ValueError, RecursionError):
            raise CpsChatError('chat_cps_invalid_body', 400) from None
        if (data.get('app_id') != self.app or not isinstance(provided, str)
                or not re.fullmatch(r'[a-f0-9]{64}', provided)
                or not hmac.compare_digest(expected, provided)):
            raise CpsChatError('chat_cps_signature_invalid', 401)
        now = time.time_ns() // 1_000_000
        timestamp, nonce = data.get('timestamp'), data.get('nonce')
        if type(timestamp) is not int or abs(now - timestamp) > CLOCK_SKEW_MS:
            raise CpsChatError('chat_cps_timestamp_expired', 401)
        if not isinstance(nonce, str) or not re.fullmatch(r'[A-Za-z0-9_-]{8,100}', nonce):
            raise CpsChatError('chat_cps_nonce_invalid', 400)
        with self.ledger.lock, self.ledger.db as db:
            db.execute('DELETE FROM cps_chat_nonce WHERE expires<?', (now,))
            inserted = db.execute('INSERT OR IGNORE INTO cps_chat_nonce VALUES(?,?,?)',
                                  (self.app, nonce, timestamp + CLOCK_SKEW_MS)).rowcount
            if not inserted:
                raise CpsChatError('chat_cps_nonce_replayed', 409)
        return {key: value for key, value in data.items() if key not in AUTH_FIELDS}

    @staticmethod
    def validate_client_id(client_id):
        if not isinstance(client_id, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,100}', client_id):
            raise CpsChatError('chat_reply_request_id_invalid', 400)
        return client_id

    def verify_binding(self, job):
        if (not self.lead or job['version'] != self.version or job['conversation_id'] != self.public_id
                or self.ledger.cursor(self.number)['account'] != self.account):
            raise ReceiveError('chat_reply_binding_changed')
        number, lead = self.ledger.conversation_target(self.public_id, (self.number,))
        identity = self.ledger.identity(number, lead)
        if identity['lead_id'] != self.lead or identity['user_name'] != self.lead:
            raise ReceiveError('chat_reply_binding_changed')
        if not self.ledger.state(number, lead)['initialized']:
            raise ReceiveError('chat_history_not_ready')

    @staticmethod
    def result(row):
        return {'message_id': row['id'], 'client_message_id': row['client_id'],
                'conversation_id': row['conversation_id'], 'status': row['status'], 'error': row['error']}

    def submit(self, data):
        if set(data) != {'conversation_id', 'client_message_id', 'text'}:
            raise CpsChatError('chat_reply_request_invalid', 400)
        public = data['conversation_id']
        if not isinstance(public, str) or not re.fullmatch(r'[a-f0-9]{24}', public):
            raise CpsChatError('chat_reply_request_invalid', 400)
        client_id = self.validate_client_id(data['client_message_id'])
        body = validate_text(data['text'])
        with self.ledger.lock, self.ledger.db as db:
            existing = db.execute('SELECT * FROM cps_chat_reply WHERE app=? AND client_id=?',
                                  (self.app, client_id)).fetchone()
            if existing:
                if existing['conversation_id'] != public or existing['body'] != body:
                    raise CpsChatError('chat_reply_id_conflict', 409)
                return self.result(existing)
            if not self.public_id or public != self.public_id:
                raise CpsChatError('chat_reply_test_conversation_only', 403)
            self.verify_binding({'conversation_id': public, 'version': self.version})
            if db.execute("""SELECT 1 FROM cps_chat_reply WHERE app=? AND conversation_id=?
                             AND status IN ('queued','preparing','send_claimed','unknown')""",
                          (self.app, public)).fetchone():
                raise CpsChatError('chat_reply_previous_unresolved', 409)
            row = db.execute("""INSERT INTO cps_chat_reply VALUES(?,?,?,?,?,?,'queued',NULL,?)
                                RETURNING *""",
                             (str(uuid.uuid4()), self.app, client_id, public, self.version, body, time.time())).fetchone()
        self.pilot.wake.set()
        return self.result(row)

    def status(self, data):
        if set(data) != {'client_message_id'}:
            raise CpsChatError('chat_reply_request_invalid', 400)
        client_id = self.validate_client_id(data['client_message_id'])
        with self.ledger.lock:
            row = self.ledger.db.execute('SELECT * FROM cps_chat_reply WHERE app=? AND client_id=?',
                                         (self.app, client_id)).fetchone()
        if not row:
            raise CpsChatError('chat_reply_not_found', 404)
        return self.result(row)

    def next(self):
        if not self.lead:
            return None
        with self.ledger.lock, self.ledger.db as db:
            db.execute("""UPDATE cps_chat_reply SET status='failed_before_send',error='chat_reply_expired'
                          WHERE app=? AND status='queued' AND created<?""", (self.app, time.time()-120))
            return db.execute("""SELECT * FROM cps_chat_reply WHERE app=? AND status='queued'
                                 ORDER BY created LIMIT 1""", (self.app,)).fetchone()

    def transition(self, request, previous, status, error=None):
        with self.ledger.lock, self.ledger.db as db:
            if db.execute('UPDATE cps_chat_reply SET status=?,error=? WHERE app=? AND id=? AND status=?',
                          (status, error, self.app, request, previous)).rowcount != 1:
                raise ReceiveError('chat_reply_state_changed')

    def run(self, job):
        run_reply(self.pilot, self.number, self.lead, job, self.transition, verify=self.verify_binding)
