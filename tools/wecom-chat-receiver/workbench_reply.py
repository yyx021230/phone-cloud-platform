"""Local administrator replies through the existing chat send contract/executor."""
import re
import time

from receiver import ReceiveError, remark_id
from reply import run_reply, validate_text


class WorkbenchReplies:
    per_phone = True
    public_id = None

    def __init__(self, pilot):
        self.pilot, self.ledger = pilot, pilot.ledger
        with self.ledger.lock, self.ledger.db as db:
            db.executescript("""
              CREATE TABLE IF NOT EXISTS workbench_reply (
                id TEXT PRIMARY KEY, phone TEXT NOT NULL, lead TEXT NOT NULL,
                account TEXT NOT NULL, conversation_id TEXT NOT NULL, body TEXT NOT NULL,
                status TEXT NOT NULL, error TEXT, created REAL NOT NULL
              );
              CREATE INDEX IF NOT EXISTS workbench_reply_queue ON workbench_reply(phone,status,created);
              CREATE TABLE IF NOT EXISTS workbench_reply_binding (
                id TEXT PRIMARY KEY, recipient_name TEXT NOT NULL, recipient_kind TEXT NOT NULL
              );
            """)
            db.execute("UPDATE workbench_reply SET status='unknown',error='chat_reply_interrupted' WHERE status='send_claimed'")
            db.execute("UPDATE workbench_reply SET status='failed_before_send',error='chat_reply_interrupted' WHERE status='preparing'")

    def target(self, public):
        number, lead = self.ledger.conversation_target(public, self.pilot.phone_locks)
        identity = self.ledger.identity(number, lead)
        if self.pilot.bootstrap[number]:
            if lead not in {row['lead']for row in self.ledger.recent_conversations(number)}:
                raise ReceiveError('chat_reply_conversation_unavailable')
        elif remark_id(lead) != lead or identity['lead_id'] != lead or identity['user_name'] != lead:
            raise ReceiveError('chat_reply_conversation_unavailable')
        if not self.ledger.state(number, lead)['initialized']:
            raise ReceiveError('chat_history_not_ready')
        return number, lead, self.ledger.cursor(number)['account']

    def capability(self, public):
        try:
            self.target(public)
            return {'enabled': True, 'reason': None}
        except ReceiveError as exc:
            return {'enabled': False, 'reason': str(exc)}

    def verify_binding(self, job):
        with self.ledger.lock:
            if self.target(job['conversation_id']) != (job['phone'], job['lead'], job['account']):
                raise ReceiveError('chat_reply_binding_changed')
            frozen=self.ledger.db.execute('SELECT recipient_name,recipient_kind FROM workbench_reply_binding WHERE id=?',
                                          (job['id'],)).fetchone()
            current=self.recipient(job['phone'],job['lead'])
            # Old replies existed only for exact numeric remarks. Preserve their
            # idempotent result without extending that exception to named targets.
            if frozen is None:
                if current!=(job['lead'],'wechat') or remark_id(job['lead'])!=job['lead']:
                    raise ReceiveError('chat_reply_binding_changed')
            elif tuple(frozen)!=current:
                raise ReceiveError('chat_reply_binding_changed')

    def recipient(self, phone, lead):
        target=self.ledger.read_target(phone,lead)
        return target['user_name'], target.get('conversation_kind','wechat' if target['lead_id'] else '')

    @staticmethod
    def result(row):
        return {'message_id': row['id'], 'conversation_id': row['conversation_id'],
                'status': row['status'], 'error': row['error'], 'created_at': row['created']}

    def submit(self, data):
        if not isinstance(data, dict) or set(data) != {'conversation_id', 'client_message_id', 'text'}:
            raise ReceiveError('chat_reply_request_invalid')
        public, request = data['conversation_id'], data['client_message_id']
        if not isinstance(public, str) or not re.fullmatch(r'[a-f0-9]{24}', public):
            raise ReceiveError('chat_reply_request_invalid')
        if not isinstance(request, str) or not re.fullmatch(r'[a-f0-9]{32}', request):
            raise ReceiveError('chat_reply_request_id_invalid')
        body = validate_text(data['text'])
        with self.ledger.lock, self.ledger.db as db:
            existing = db.execute('SELECT * FROM workbench_reply WHERE id=?', (request,)).fetchone()
            if existing:
                if existing['conversation_id'] != public or existing['body'] != body:
                    raise ReceiveError('chat_reply_id_conflict')
                self.verify_binding(existing)
                return self.result(existing)
            number, lead, account = self.target(public)
            if db.execute("""SELECT 1 FROM workbench_reply WHERE conversation_id=?
                             AND status IN ('queued','preparing','send_claimed','unknown')""", (public,)).fetchone():
                raise ReceiveError('chat_reply_previous_unresolved')
            db.execute("INSERT INTO workbench_reply VALUES(?,?,?,?,?,?,'queued',NULL,?)",
                       (request, number, lead, account, public, body, time.time()))
            db.execute('INSERT INTO workbench_reply_binding VALUES(?,?,?)',(request,*self.recipient(number,lead)))
        return self.status(request)

    def status(self, request):
        with self.ledger.lock:
            row = self.ledger.db.execute('SELECT * FROM workbench_reply WHERE id=?', (request,)).fetchone()
            if row is None or row['phone'] not in self.pilot.phone_locks:
                raise ReceiveError('chat_reply_not_found')
            return self.result(row)

    def next(self, number):
        with self.ledger.lock, self.ledger.db as db:
            db.execute("""UPDATE workbench_reply SET status='failed_before_send',error='chat_reply_expired'
                          WHERE phone=? AND status='queued' AND created<?""", (number, time.time()-120))
            return db.execute("SELECT * FROM workbench_reply WHERE phone=? AND status='queued' ORDER BY created LIMIT 1",
                              (number,)).fetchone()

    def transition(self, request, previous, status, error=None):
        with self.ledger.lock, self.ledger.db as db:
            if db.execute('UPDATE workbench_reply SET status=?,error=? WHERE id=? AND status=?',
                          (status, error, request, previous)).rowcount != 1:
                raise ReceiveError('chat_reply_state_changed')

    def run(self, job):
        run_reply(self.pilot, job['phone'], job['lead'], job, self.transition,
                  verify=lambda current:self.verify_binding(current))
