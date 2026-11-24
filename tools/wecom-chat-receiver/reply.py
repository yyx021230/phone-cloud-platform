"""Opt-in text reply pilot for one previously verified local conversation."""
import re
import time
import unicodedata

from phone import LocalPhone, PACKAGE, flatten, NATIVE_SNAPSHOT_TARGETS
from receiver import ReceiveError, conversation_id, locate_checkpoint, message_key
from conversation_policy import SEND_ACTIVITIES


PHONE = '200'
CHAT_ACTIVITY = (PACKAGE, '.msg.controller.ExternalWechatUserMessageListActivity')
EDITOR = PACKAGE + ':id/iu5'
EMPTY_EDITOR = ('发消息或按住...', '发消息或按住...，空白')
SEND = PACKAGE + ':id/iu1'
PATH = '/api/v1/chat/messages/send'
BUSY = {'chat_device_busy', 'local_developer_task_busy', 'chat_reader_already_running'}


def validate_text(body):
    if (not isinstance(body, str) or not 1 <= len(body) <= 100 or body != body.strip()
            or any(unicodedata.category(c).startswith('C') for c in body)
            or any(c in '\u2028\u2029' for c in body) or body == EMPTY_EDITOR[0]):
        raise ReceiveError('chat_reply_text_invalid')
    return body


def observed_reply(before, after, body):
    expected = ('outbound', 'text', body)
    if not before:
        return list(map(message_key, after)) == [expected]
    for size in range(min(len(before), 12), 1, -1):
        context = before[-size:]
        if len({message_key(m) for m in context}) < 2:
            continue
        try:
            start = locate_checkpoint(context, after)
        except ReceiveError as exc:
            if str(exc) == 'chat_anchor_ambiguous':
                return False
            continue
        return sum(message_key(m) == expected for m in after[start:]) == 1
    return False


class ReplyPhone:
    def __init__(self, device, lead):
        self.device, self.lead = device, lead
        self.entered = self.owned_draft = False
        self.activity = self.recipient_title = None

    def screen(self):
        activity=self.activity or self.device.resumed_activity()
        if activity[0]!=PACKAGE or activity[1]not in SEND_ACTIVITIES:
            raise ReceiveError('chat_reply_activity_unsupported')
        self.device.monitor_context(activity)
        tree = self.device.tree()
        self.device.messages(tree,self.lead)  # Same full-name/short-title identity proof as receive.
        nodes = flatten(tree)
        titles = [p for p in nodes if p.get('name') == PACKAGE + ':id/o6j' and isinstance(p.get('text'),str)]
        editors = [p for p in nodes if p.get('name') == EDITOR
                   and p.get('type') == 'android.widget.EditText']
        if len(titles) != 1 or len(editors) != 1 or editors[0].get('enabled') is not True:
            raise ReceiveError('chat_reply_recipient_unconfirmed')
        if self.recipient_title is not None and titles[0]['text']!=self.recipient_title:
            raise ReceiveError('chat_reply_recipient_unconfirmed')
        self.activity,self.recipient_title=activity,titles[0]['text']
        return nodes, editors[0]

    @staticmethod
    def empty(editor):
        return ((editor.get('text'), editor.get('desc')) == EMPTY_EDITOR
                or editor.get('text') in ('', EMPTY_EDITOR[0]) and editor.get('desc') == '')

    @staticmethod
    def send_control(nodes):
        matches = [p for p in nodes if p.get('name') == SEND and p.get('text') == '发送'
                   and p.get('type') == 'android.widget.Button'
                   and p.get('enabled') is True and p.get('touchable') is True]
        if len(matches) != 1:
            raise ReceiveError('chat_reply_send_control_unconfirmed')
        return matches[0]

    def set_editor(self, editor, text):
        if getattr(self.device, 'phone', None) in NATIVE_SNAPSHOT_TARGETS:
            from native_reply import action
            if self.screen()[1] != editor:
                raise ReceiveError('chat_reply_editor_changed')
            self.device.monitor_context(self.activity or CHAT_ACTIVITY)
            action(self.device, 'set', self.recipient_title or self.lead, editor.get('text', ''), text)
            return
        matches = list(self.device.poco(name=EDITOR, type='android.widget.EditText'))
        if len(matches) != 1 or self.screen()[1] != editor or matches[0].attr('text') != editor.get('text'):
            raise ReceiveError('chat_reply_editor_changed')
        self.device.monitor_context(self.activity or CHAT_ACTIVITY)
        matches[0].set_text(text)

    def prepare(self, body):
        self.device.open_chat(self.lead)
        self.entered = True
        _, editor = self.screen()
        if not self.empty(editor):
            raise ReceiveError('chat_reply_existing_draft')
        before = self.device.history_latest(self.lead)
        _, editor = self.screen()
        if not self.empty(editor):
            raise ReceiveError('chat_reply_existing_draft')
        self.set_editor(editor, body)
        self.owned_draft = True
        for _ in range(8):
            nodes, editor = self.screen()
            if editor.get('text') == body:
                return before, self.send_control(nodes)
            time.sleep(.2)
        raise ReceiveError('chat_reply_text_readback_failed')

    def clear_owned_draft(self, body):
        if not self.owned_draft:
            return
        _, editor = self.screen()
        if editor.get('text') == body:
            self.set_editor(editor, '')
            for _ in range(8):
                if self.empty(self.screen()[1]):
                    return
                time.sleep(.2)
            raise ReceiveError('chat_reply_draft_cleanup_unconfirmed')

    def click_once(self, body, control, claim):
        if getattr(self.device, 'phone', None) in NATIVE_SNAPSHOT_TARGETS:
            from native_reply import action
            nodes, editor = self.screen()
            if editor.get('text') != body or self.send_control(nodes) != control:
                raise ReceiveError('chat_reply_send_context_changed')
            self.device.monitor_context(self.activity or CHAT_ACTIVITY)
            claim()
            action(self.device, 'click', self.recipient_title or self.lead, body)
            return
        matches = list(self.device.poco(name=SEND, text='发送', type='android.widget.Button'))
        nodes, editor = self.screen()
        if len(matches) != 1 or editor.get('text') != body or self.send_control(nodes) != control:
            raise ReceiveError('chat_reply_send_context_changed')
        self.device.monitor_context(self.activity or CHAT_ACTIVITY)
        claim()
        nodes, editor = self.screen()
        if editor.get('text') != body or self.send_control(nodes) != control:
            raise ReceiveError('chat_reply_send_context_changed')
        matches[0].click()

    def confirm(self, body, before):
        for _ in range(8):
            if self.empty(self.screen()[1]):
                page, _ = self.device.messages(self.device.tree(), self.lead)
                if observed_reply(before, page, body):
                    return True
                if getattr(self.device, 'phone', None) in NATIVE_SNAPSHOT_TARGETS:
                    # A new bubble can push the verified context above the viewport.
                    # Read back once; never repeat the send action.
                    page, _ = self.device.read_chat(self.lead, before)
                    return observed_reply(before, page, body)
            time.sleep(.3)
        return False


class ReplyPilot:
    def __init__(self, pilot, lead):
        self.pilot, self.ledger, self.lead = pilot, pilot.ledger, lead
        if (PHONE not in pilot.phone_locks or not isinstance(lead, str)
                or not re.fullmatch(r'[1-9][0-9]{0,18}', lead)):
            raise ValueError('chat_reply_test_binding_invalid')
        self.public_id = conversation_id(PHONE, lead)
        with self.ledger.lock, self.ledger.db as db:
            db.execute('''CREATE TABLE IF NOT EXISTS local_reply (
              id TEXT PRIMARY KEY, conversation_id TEXT NOT NULL, body TEXT NOT NULL,
              status TEXT NOT NULL, error TEXT, created REAL NOT NULL
            )''')
            db.execute("UPDATE local_reply SET status='unknown',error='chat_reply_interrupted' WHERE status='send_claimed'")
            db.execute("UPDATE local_reply SET status='failed_before_send',error='chat_reply_interrupted' WHERE status='preparing'")

    def submit(self, data):
        if not isinstance(data, dict) or set(data) != {'conversation_id', 'client_message_id', 'text'}:
            raise ReceiveError('chat_reply_request_invalid')
        public, request = data['conversation_id'], data['client_message_id']
        if public != self.public_id:
            raise ReceiveError('chat_reply_test_conversation_only')
        if not isinstance(request, str) or not re.fullmatch(r'[a-f0-9]{32}', request):
            raise ReceiveError('chat_reply_request_id_invalid')
        body = validate_text(data['text'])
        with self.ledger.lock, self.ledger.db as db:
            existing = db.execute('SELECT * FROM local_reply WHERE id=?', (request,)).fetchone()
            if existing:
                if existing['conversation_id'] != public or existing['body'] != body:
                    raise ReceiveError('chat_reply_id_conflict')
                return self.result(existing)
            if not self.ledger.state(PHONE, self.lead)['initialized']:
                raise ReceiveError('chat_history_not_ready')
            if db.execute("""SELECT 1 FROM local_reply WHERE conversation_id=? AND
                             status IN ('queued','preparing','send_claimed','unknown')""", (public,)).fetchone():
                raise ReceiveError('chat_reply_previous_unresolved')
            db.execute('INSERT INTO local_reply VALUES (?,?,?,?,?,?)',
                       (request, public, body, 'queued', None, time.time()))
        return self.status(request)

    @staticmethod
    def result(row):
        return dict(message_id=row['id'], conversation_id=row['conversation_id'], status=row['status'], error=row['error'])

    def status(self, request):
        with self.ledger.lock:
            row = self.ledger.db.execute('SELECT * FROM local_reply WHERE id=? AND conversation_id=?',
                                         (request, self.public_id)).fetchone()
            if not row:
                raise ReceiveError('chat_reply_not_found')
            return self.result(row)

    def next(self):
        with self.ledger.lock, self.ledger.db as db:
            db.execute("""UPDATE local_reply SET status='failed_before_send',error='chat_reply_expired'
                          WHERE conversation_id=? AND status='queued' AND created<?""", (self.public_id, time.time()-120))
            return db.execute("SELECT * FROM local_reply WHERE conversation_id=? AND status='queued' ORDER BY created LIMIT 1",
                              (self.public_id,)).fetchone()

    def transition(self, request, previous, status, error=None):
        with self.ledger.lock, self.ledger.db as db:
            if db.execute('UPDATE local_reply SET status=?,error=? WHERE id=? AND status=?',
                          (status, error, request, previous)).rowcount != 1:
                raise ReceiveError('chat_reply_state_changed')

    def run(self, job):
        run_reply(self.pilot, PHONE, self.lead, job, self.transition)


def run_reply(pilot, number, lead, job, transition, *, verify=None):
    lock = pilot.phone_locks[number]
    if not lock.acquire(blocking=False):
        return
    request, body = job['id'], job['body']
    state = 'queued'
    try:
        if verify is not None:
            verify(job)
        device = LocalPhone(number, pilot.config['mutexDirectory'], pilot.config['developerLedger'])
        if hasattr(device,'set_receive_target'):
            target=(pilot.ledger.read_target(number,lead) if hasattr(pilot.ledger,'read_target')
                    else pilot.ledger.identity(number,lead))
            device.set_receive_target(target)
        with device.session():
            transition(request, 'queued', 'preparing')
            state = 'preparing'
            phone = ReplyPhone(device, lead)
            def claim():
                nonlocal state
                if verify is not None:
                    verify(job)
                if time.time() - job['created'] >= 120:
                    raise ReceiveError('chat_reply_expired')
                transition(request, 'preparing', 'send_claimed')
                state = 'send_claimed'
            try:
                before, control = phone.prepare(body)
                phone.click_once(body, control, claim)
                if not phone.confirm(body, before):
                    raise ReceiveError('chat_reply_send_unconfirmed')
                transition(request, state, 'client_confirmed')
                state = 'client_confirmed'
            finally:
                if state == 'preparing':
                    try:
                        phone.clear_owned_draft(body)
                    except ReceiveError:
                        pass
                if phone.entered and state != 'send_claimed':
                    device.go_home(after_read=True)
    except Exception as exc:
        code = str(exc) if isinstance(exc, ReceiveError) and re.fullmatch(r'[a-z0-9_]{1,90}', str(exc)) else 'chat_reply_transport_error'
        if code=='chat_non_conversation_entry' and hasattr(pilot.ledger,'mark_system_entry'):
            pilot.ledger.mark_system_entry(number,lead,getattr(exc,'application_evidence',None))
        if state == 'send_claimed':
            transition(request, state, 'unknown', code)
        elif state == 'preparing' or (state == 'queued' and code not in BUSY):
            transition(request, state, 'failed_before_send', code)
    finally:
        lock.release()
    if state == 'client_confirmed' or ('phone' in locals() and phone.entered is True):
        try:
            pilot.queue_conversation(conversation_id(number, lead), None, 20)
        except ReceiveError:
            pass  # Opening a chat may mark new inbound messages read; reconcile even after a failed send.
