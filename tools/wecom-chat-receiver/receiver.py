"""Local receive-only ledger. No imports of production services or device APIs."""
import hashlib
import json
import os
import re
import sqlite3
import threading
import time
import uuid
from pathlib import Path


class ReceiveError(Exception):
    pass


def conversation_id(phone, key):
    return hashlib.sha256((phone + ':' + key).encode()).hexdigest()[:24]


def remark_id(title):
    title = title.strip() if isinstance(title, str) else ''
    return title if re.fullmatch(r'[1-9][0-9]{0,18}', title) else None


def parse_notification_snapshot(raw):
    """A trigger snapshot, explicitly NOT a continuous notification event stream."""
    result=[]
    for block in re.split(r'(?m)(?=^\s{4}NotificationRecord\()',raw):
        header=block.split('\n',1)[0]
        if not re.match(r'\s{4}NotificationRecord\(',header):continue
        if 'pkg=com.tencent.wework 'not in header or 'user=UserHandle{0}'not in header:continue
        key=re.search(r'(?m)^\s+key=(\S+)',block)
        title=re.search(r'(?m)^\s+android.title=\w+ \((.*)\)\s*$',block)
        text=re.search(r'(?m)^\s+android.text=\w+ \((.*)\)\s*$',block)
        flags=re.search(r'(?m)^\s+flags=0x([a-fA-F0-9]+)',block)
        if not key:continue
        result.append({'package':'com.tencent.wework','androidUser':0,'key':key[1],
                       'title':title[1]if title else'','text':text[1]if text else'',
                       'summary':bool(flags and int(flags[1],16)&0x200),'source':'adb_current_snapshot'})
    return result


AUTOMATIC_HISTORY_FAILURE_LIMIT = 3
HISTORY_READ_ERRORS = frozenset({
    'chat_page_overlap_missing', 'chat_page_overlap_ambiguous',
    'chat_anchor_missing', 'chat_anchor_ambiguous', 'chat_history_budget_exceeded',
    'chat_message_type_unsupported', 'chat_row_shape_unknown',
    'chat_clipped_message_unresolved', 'chat_direction_unresolved',
    'chat_rich_shape_unconfirmed', 'chat_rich_expander_unconfirmed',
    'chat_rich_expander_changed', 'chat_wecom_build_unsupported',
})


def automatic_read_allowed(state):
    # Preserve the checkpoint/dirty flag. Repeating an unproven history scan
    # forever does not establish continuity; an explicit refresh can retry it.
    return not (state.get('error') in HISTORY_READ_ERRORS
                and state.get('read_failures',0) >= AUTOMATIC_HISTORY_FAILURE_LIMIT)


def message_key(message):
    # An alignment token, NEVER a message primary key. Two identical occurrences survive.
    base=(message['direction'], message['type'], message.get('content', ''))
    if message['type']=='voice':return base+(message.get('duration_seconds'),message.get('transcript'))
    if message['type']=='mini_program':return base+(tuple(message.get('display_texts',[])),)
    if message['type']=='attachment':return base+(message.get('attachment_kind'),tuple(message.get('display_texts',[])))
    if message['type']=='system_card':return base+(tuple(message.get('display_texts',[])),)
    return base


def locate_checkpoint(old, current, at_start=False):
    """Find a unique context suffix; absence/ambiguity cannot advance the cursor."""
    a, b = list(map(message_key, old)), list(map(message_key, current))
    if not a:
        return 0
    minimum=min(8,len(a))
    for size in range(min(len(a), len(b)), minimum-1, -1):
        positions = [i + size for i in range(len(b)-size+1) if b[i:i+size] == a[-size:]]
        if positions:
            if len(positions) != 1 or (size < 2 and not (at_start and len(a) == 1)):
                raise ReceiveError('chat_anchor_ambiguous')
            return positions[0]
    alias_positions = set()
    for size in range(min(len(a), len(b)), max(minimum, 3) - 1, -1):
        for start in range(len(b) - size + 1):
            end = start + size
            if (a[-size] == b[start] and a[-1] == b[end - 1]
                    and forwarded_alias_overlap(old[-size:], current[start:end], old, current)):
                alias_positions.add(end)
    if len(alias_positions) == 1:
        return alias_positions.pop()
    if alias_positions:
        raise ReceiveError('chat_anchor_ambiguous')
    raise ReceiveError('chat_anchor_missing')


def forwarded_alias_variant(a, b):
    if any(m.get('type') != 'attachment' or m.get('attachment_kind') != 'card'
           or len(m.get('display_texts', ())) != 2 for m in (a, b)):
        return False
    suffix = '的聊天记录'
    for original, rendered in ((a, b), (b, a)):
        title, preview = original['display_texts']
        shown_title, shown_preview = rendered['display_texts']
        if not title.endswith(suffix) or not shown_title.endswith(suffix):
            continue
        stem = title.removesuffix(suffix)
        prefix = stem + '和'
        shown_stem = shown_title.removesuffix(suffix)
        if not stem or not shown_stem.startswith(prefix):
            continue
        alias = shown_stem.removeprefix(prefix)
        if not re.fullmatch(r'[\u3400-\u9fff]', alias):
            continue
        labels = set(re.findall(r'(?m)^([0-9]{11}[\u3400-\u9fff]{2})(?=[:：])', preview))
        for label in labels:
            replaced, occurrences = re.subn(r'(?m)^' + re.escape(label) + r'(?=[:：])', alias, preview)
            if occurrences >= 2 and replaced == shown_preview:
                return True
    return False


def forwarded_title_only_variant(a, b):
    if any(m.get('type') != 'attachment' or m.get('attachment_kind') != 'card'
           or len(m.get('display_texts', ())) != 2 for m in (a, b)):
        return False
    shorter, longer = sorted((a['display_texts'], b['display_texts']), key=lambda fields:len(fields[0]))
    title, preview = shorter
    shown_title, shown_preview = longer
    if preview != shown_preview or not title.endswith('的聊天记录') or not shown_title.endswith(title):
        return False
    added = shown_title[:-len(title)]
    match = re.fullmatch(r'([^\x00-\x1f\x7f:：\n]{1,80})和', added)
    return bool(match and re.search(r'(?m)^' + re.escape(match[1]) + r'(?=[:：])', preview))


def forwarded_alias_overlap(left, right, left_window, right_window):
    def token(message):
        return message_key(message)[1:]

    mismatch = None
    for index, (a, b) in enumerate(zip(left, right)):
        if a['direction'] and b['direction'] and a['direction'] != b['direction']:
            return False
        if token(a) != token(b):
            if mismatch is not None:
                return False
            mismatch = index
    if mismatch is None or mismatch == len(left) - 1:
        return False
    def unique(message):
        return all(sum(token(m) == token(message) for m in window) == 1 for window in (left_window, right_window))

    # A long saved checkpoint can have repeated short boilerplate on both
    # sides of a card. A participant heading rendered late is still the same
    # card when its preview is identical and the entire ordered eight-row
    # window has multiple independent unique anchors. The caller must still
    # find exactly one matching window; bodies and occurrences are unchanged.
    if (len(left)>=8 and forwarded_title_only_variant(left[mismatch],right[mismatch])):
        anchors=[m for i,m in enumerate(left)if i!=mismatch and unique(m)]
        if len({token(m)for m in anchors})>=2 and any(m['type']=='text'and m['content']for m in anchors):
            return True

    if mismatch == 0:
        if len(left) < 5 or not (forwarded_title_only_variant(left[0], right[0])
                                 or forwarded_alias_variant(left[0], right[0])):
            return False
        anchors = [m for m in left[1:] if unique(m)]
        return len(anchors) >= 2 and any(m['type'] == 'text' and m['content'] for m in anchors)
    before, after = left[mismatch - 1], left[mismatch + 1]
    if any(m['type'] != 'text' or not m['content'] for m in (before, after)) or token(before) == token(after):
        return False
    if not (forwarded_alias_variant(left[mismatch], right[mismatch])
            or forwarded_title_only_variant(left[mismatch], right[mismatch])):
        return False
    return unique(before) and unique(after)


def merge_older(older, newer):
    try:
        return merge_older_exact(older, newer)
    except ReceiveError:
        candidates = [size for size in range(3, min(len(older), len(newer)) + 1)
                      if forwarded_alias_overlap(older[-size:], newer[:size], older, newer)]
        if len(candidates) != 1:
            raise
        size = candidates[0]
        overlap = [dict(current, direction=current['direction'] or saved['direction'])
                   for current, saved in zip(older[-size:], newer[:size])]
        return older[:-size] + overlap + newer[size:]


def merge_older_exact(older, newer):
    if any(m.get('direction')is None for m in older+newer):
        # Edge text can remain observable while its avatar is offscreen. It is
        # an observation, not a publishable message. Two distinct ordered rows
        # must overlap; a later visible avatar supplies the missing direction.
        def token(m):return message_key(m)[1:]
        def compatible(a,b):return token(a)==token(b)and (a.get('direction')is None or b.get('direction')is None or a['direction']==b['direction'])
        for size in range(min(len(older),len(newer)),0,-1):
            if all(compatible(a,b)for a,b in zip(older[-size:],newer[:size])):
                if size<2 or len({token(m)for m in older[-size:]})==1:raise ReceiveError('chat_page_overlap_ambiguous')
                overlap=[dict(a,direction=a['direction']or b['direction'])for a,b in zip(older[-size:],newer[:size])]
                return older[:-size]+overlap+newer[size:]
        raise ReceiveError('chat_page_overlap_missing')
    a, b = list(map(message_key, older)), list(map(message_key, newer))
    for size in range(min(len(a), len(b)), 0, -1):
        if a[-size:] == b[:size]:
            # Repeated-only windows admit multiple physical alignments. Refuse guessing.
            if size < 2 or (len(set(a[-size:])) == 1):
                raise ReceiveError('chat_page_overlap_ambiguous')
            return older + newer[size:]
    raise ReceiveError('chat_page_overlap_missing')


class Ledger:
    def __init__(self, path):
        Path(path).parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.db = sqlite3.connect(path, check_same_thread=False)
        os.chmod(path, 0o600)
        self.db.row_factory = sqlite3.Row
        self.db.execute('PRAGMA journal_mode=WAL')
        self.db.execute('PRAGMA synchronous=FULL')
        self.lock = threading.RLock()
        self.db.executescript('''
          CREATE TABLE IF NOT EXISTS phone_cursor(phone TEXT PRIMARY KEY,epoch TEXT,seq INTEGER NOT NULL DEFAULT 0,health TEXT,account TEXT);
          CREATE TABLE IF NOT EXISTS notification(phone TEXT,epoch TEXT,seq INTEGER,payload TEXT,PRIMARY KEY(phone,epoch,seq));
          CREATE TABLE IF NOT EXISTS conversation(phone TEXT,lead TEXT,context TEXT NOT NULL DEFAULT '[]',initialized INTEGER NOT NULL DEFAULT 0,
             dirty INTEGER NOT NULL DEFAULT 0,checked REAL NOT NULL DEFAULT 0,error TEXT,PRIMARY KEY(phone,lead));
          CREATE TABLE IF NOT EXISTS conversation_identity(phone TEXT,key TEXT,user_name TEXT NOT NULL,lead_id TEXT,PRIMARY KEY(phone,key));
          CREATE TABLE IF NOT EXISTS message(id TEXT PRIMARY KEY,phone TEXT,lead TEXT,occurrence INTEGER,payload TEXT,UNIQUE(phone,lead,occurrence));
          CREATE TABLE IF NOT EXISTS outbox(id TEXT PRIMARY KEY,payload TEXT,attempts INTEGER NOT NULL DEFAULT 0,next_try REAL NOT NULL DEFAULT 0,acked INTEGER NOT NULL DEFAULT 0);
          CREATE TABLE IF NOT EXISTS manual_refresh(
            phone TEXT NOT NULL,lead TEXT NOT NULL,id TEXT NOT NULL,
            status TEXT NOT NULL,requested_at REAL NOT NULL,next_try REAL NOT NULL,
            retries INTEGER NOT NULL DEFAULT 0,finished_at REAL,new_messages INTEGER,error TEXT,
            PRIMARY KEY(phone,lead)
          );
        ''')
        with self.db:
            if self.db.execute('PRAGMA user_version').fetchone()[0] < 2:
                # Older flags did not distinguish unread badges from system notifications.
                self.db.execute('UPDATE conversation SET dirty=0 WHERE dirty>0')
                self.db.execute('PRAGMA user_version=2')
            columns = {row['name'] for row in self.db.execute('PRAGMA table_info(conversation)')}
            if 'read_failures' not in columns:
                self.db.execute('ALTER TABLE conversation ADD COLUMN read_failures INTEGER NOT NULL DEFAULT 0')
            if 'retry_after' not in columns:
                self.db.execute('ALTER TABLE conversation ADD COLUMN retry_after REAL NOT NULL DEFAULT 0')
            self.db.execute('CREATE INDEX IF NOT EXISTS conversation_dirty_phone ON conversation(phone) WHERE dirty>0')
            self.db.execute('CREATE INDEX IF NOT EXISTS conversation_identity_name ON conversation_identity(phone,user_name)')
            self.db.execute('CREATE INDEX IF NOT EXISTS conversation_identity_lead ON conversation_identity(phone,lead_id)')
            self.db.execute('CREATE INDEX IF NOT EXISTS outbox_due ON outbox(next_try) WHERE acked=0')

    def register(self, phone, leads, account=None):
        with self.lock, self.db:
            self.db.execute('INSERT OR IGNORE INTO phone_cursor(phone) VALUES(?)', (phone,))
            existing=self.db.execute('SELECT account FROM phone_cursor WHERE phone=?',(phone,)).fetchone()[0]
            if existing and existing!=account:raise ReceiveError('chat_account_binding_changed')
            if account:self.db.execute('UPDATE phone_cursor SET account=? WHERE phone=?',(account,phone))
            for lead in leads:
                if remark_id(lead) != lead:
                    raise ValueError('invalid_lead_id')
                self.db.execute('INSERT OR IGNORE INTO conversation(phone,lead) VALUES(?,?)', (phone, lead))
                self.db.execute('INSERT OR IGNORE INTO conversation_identity VALUES(?,?,?,?)',(phone,lead,lead,lead))

    def bind_conversation(self,phone,key,user_name,lead_id=None):
        if not isinstance(user_name,str)or not user_name or len(user_name)>1000:raise ReceiveError('chat_display_name_invalid')
        if lead_id is not None and remark_id(lead_id)!=lead_id:raise ReceiveError('chat_lead_invalid')
        with self.lock,self.db:
            self.db.execute('INSERT OR IGNORE INTO conversation(phone,lead) VALUES(?,?)',(phone,key))
            self.db.execute('INSERT INTO conversation_identity VALUES(?,?,?,?) ON CONFLICT(phone,key) DO UPDATE SET user_name=excluded.user_name,lead_id=excluded.lead_id',(phone,key,user_name,lead_id))

    def identity(self,phone,key):
        with self.lock:
            row=self.db.execute('SELECT key,user_name,lead_id FROM conversation_identity WHERE phone=? AND key=?',(phone,key)).fetchone()
            if row:return dict(row)
            if not remark_id(key):raise ReceiveError('chat_identity_missing')
            return {'key':key,'user_name':key,'lead_id':remark_id(key)}

    def cursor(self, phone):
        with self.lock:
            return dict(self.db.execute('SELECT * FROM phone_cursor WHERE phone=?', (phone,)).fetchone())

    def resolve_notification_target(self, phone, title):
        matches = self.db.execute(
            'SELECT key FROM conversation_identity WHERE phone=? AND user_name=? '
            'UNION SELECT key FROM conversation_identity WHERE phone=? AND lead_id=? LIMIT 2',
            (phone, title, phone, remark_id(title)),
        ).fetchall()
        return matches[0]['key'] if len(matches) == 1 else None

    def claim_badge(self, phone, title, allowed_leads):
        with self.lock, self.db:
            lead = self.resolve_notification_target(phone, title)
            if lead is None or allowed_leads is not None and lead not in allowed_leads:
                return None
            state=self.db.execute('SELECT error,read_failures FROM conversation WHERE phone=? AND lead=?',
                                  (phone,lead)).fetchone()
            if state is not None and not automatic_read_allowed(dict(state)):
                return None
            updated = self.db.execute(
                'UPDATE conversation SET dirty=1 WHERE phone=? AND lead=? AND initialized=1 AND dirty=0 '
                'AND (error IS NULL OR MAX(retry_after,checked+15)<=?)',
                (phone, lead, time.time()),
            )
            return lead if updated.rowcount == 1 else None

    def ingest(self, phone, batch):
        """Commit notifications and dirty flags before the host ACKs the Android queue."""
        epoch = batch['epoch']; events = batch['events']
        if not isinstance(epoch,str) or not epoch or not isinstance(events,list) or len(events)>100:
            raise ReceiveError('notification_batch_invalid')
        with self.lock, self.db:
            prior = self.cursor(phone)
            health = json.loads(prior['health'] or '{}')
            issue = health.get('notificationIssue')
            if prior['epoch'] and prior['epoch'] != epoch:
                issue = 'notification_epoch_changed'
            seq = prior['seq'] if prior['epoch'] == epoch else 0
            event_seq=[e.get('seq')for e in events]
            if any(type(n)is not int or n<=0 for n in event_seq) or event_seq!=sorted(set(event_seq)):
                raise ReceiveError('notification_sequence_invalid')
            if batch.get('droppedThrough', 0) > seq:
                issue = 'notification_queue_gap'
            for event in events:
                n = event['seq']
                if type(n) is not int or n <= 0:
                    raise ReceiveError('notification_sequence_invalid')
                if n <= seq:
                    continue
                if event.get('package') != 'com.tencent.wework' or event.get('androidUser') != 0:
                    raise ReceiveError('notification_source_invalid')
                self.db.execute('INSERT OR IGNORE INTO notification VALUES(?,?,?,?)', (phone,epoch,n,json.dumps(event,ensure_ascii=False)))
                title = event.get('title')
                if isinstance(title, str) and title.strip() and not event.get('summary'):
                    lead = self.resolve_notification_target(phone, title)
                    if lead is not None:
                        self.db.execute('UPDATE conversation SET dirty=dirty+1 WHERE phone=? AND lead=?',
                                        (phone, lead))
                seq = n
            current_health = {k: v for k, v in batch.items() if k != 'events'}
            if issue:
                current_health['notificationIssue'] = issue
            self.db.execute('UPDATE phone_cursor SET epoch=?,seq=?,health=? WHERE phone=?',
                            (epoch,seq,json.dumps(current_health),phone))
            return seq

    def snapshot(self, phone, raw):
        with self.lock,self.db:
            prior=self.cursor(phone);health=json.loads(prior['health'])if prior['health']else{}
            old=health.get('snapshotHashes',[]);events=parse_notification_snapshot(raw)
            hashes=[hashlib.sha256(json.dumps(e,sort_keys=True).encode()).hexdigest()for e in events]
            seq=prior['seq'];fresh=[]
            for e,h in zip(events,hashes):
                if h not in old:seq+=1;fresh.append(dict(e,seq=seq))
            batch={'epoch':prior['epoch']or str(uuid.uuid4()),'events':fresh,'snapshotHashes':hashes,
                   'source':'adb_current_snapshot','continuousListener':False,'droppedThrough':0}
            return self.ingest(phone,batch)

    def work(self, phone, now):
        with self.lock:
            return [dict(r) for r in self.db.execute(
                'SELECT * FROM conversation WHERE phone=? AND dirty>0 '
                'AND (error IS NULL OR MAX(retry_after,checked+15)<=?) ORDER BY checked,lead',
                (phone, now),
            ) if automatic_read_allowed(dict(r))]

    def state(self, phone, lead):
        with self.lock:
            r = dict(self.db.execute('SELECT * FROM conversation WHERE phone=? AND lead=?', (phone,lead)).fetchone())
            r['context'] = json.loads(r['context']); return r

    def fail(self, phone, lead, code):
        if not re.fullmatch(r'[a-z0-9_]{1,100}', code): code='chat_receive_failed'
        with self.lock,self.db:
            now = time.time()
            self.db.execute(
                'UPDATE conversation SET error=?,checked=?,read_failures=read_failures+1,'
                'retry_after=? + 15 * (1 << MIN(read_failures,3)) WHERE phone=? AND lead=?',
                (code, now, now, phone, lead),
            )

    def accept(self, phone, lead, messages, *, at_start, dirty_version, observed_at=None, max_messages=2000,
               refresh_id=None, finalize=None):
        if not 0<max_messages<=100000 or len(messages)>max_messages: raise ReceiveError('chat_history_budget_exceeded')
        for m in messages:
            if m.get('direction') not in ('inbound','outbound','system') or m.get('type') not in ('text','voice','mini_program','attachment','system_card') or not isinstance(m.get('content'),str):
                raise ReceiveError('chat_message_shape_invalid')
            if (m['direction']=='system') != (m['type']=='system_card'):
                raise ReceiveError('chat_message_shape_invalid')
            if m['type']=='system_card' and (m['content'] or m.get('media_status')!='not_collected'
                    or not isinstance(m.get('display_texts'),list) or not m['display_texts']
                    or not all(isinstance(text,str) and text for text in m['display_texts'])):
                raise ReceiveError('chat_message_shape_invalid')
            if m['type']=='mini_program'and (m['content']!=''or m.get('media_status')!='not_collected'
                    or not isinstance(m.get('display_texts'),list)or len(m['display_texts'])!=2 or not all(isinstance(t,str)and t for t in m['display_texts'])):
                raise ReceiveError('chat_message_shape_invalid')
            if m['type']=='voice'and (m['content']!=''or type(m.get('duration_seconds'))is not int or not 1<=m['duration_seconds']<=3600
                    or m.get('media_status')!='not_collected'or m.get('transcript')is not None and not isinstance(m['transcript'],str)):
                raise ReceiveError('chat_message_shape_invalid')
            if m['type']=='attachment' and (m['content'] or m.get('media_status')!='not_collected'
                    or m.get('attachment_kind') not in ('card','visual') or not isinstance(m.get('display_texts'),list)
                    or not all(isinstance(text,str) and text for text in m['display_texts'])):
                raise ReceiveError('chat_message_shape_invalid')
        observed_at = time.time() if observed_at is None else observed_at
        with self.lock,self.db:
            state = self.state(phone,lead)
            if not state['initialized'] and not at_start:
                raise ReceiveError('chat_initial_history_incomplete')
            start = locate_checkpoint(state['context'],messages,at_start=at_start) if state['initialized'] else 0
            # Identical visible windows with a fresh unread signal cannot prove there is no new occurrence.
            if state['initialized'] and state['context'] and messages and dirty_version and start==len(messages) and len(set(map(message_key,messages)))==1:
                raise ReceiveError('chat_anchor_ambiguous')
            last = self.db.execute('SELECT COALESCE(MAX(occurrence),0) FROM message WHERE phone=? AND lead=?',(phone,lead)).fetchone()[0]
            count = 0
            identity=self.identity(phone,lead)
            for m in messages[start:]:
                last+=1;count+=1;mid=str(uuid.uuid4());event_id=str(uuid.uuid4())
                payload={'event_id':event_id,'event_type':'message.received' if m['direction']=='inbound' else 'message.system_observed' if m['direction']=='system' else 'message.outbound_observed',
                         'message_id':mid,'conversation_id':conversation_id(phone,lead),
                         'device_number':phone,'wecom_phone':self.cursor(phone)['account'],'user_name':identity['user_name'],'lead_id':identity['lead_id'],'direction':m['direction'],'msg_type':m['type'],'content':m['content'],
                         'observed_at':observed_at,'history_mode':'live' if state['initialized'] else 'backfill','occurrence':last}
                if m['type']=='voice':payload.update(media_status='not_collected',duration_seconds=m['duration_seconds'],transcript=m.get('transcript'))
                if m['type']=='mini_program':payload.update(media_status='not_collected',display_texts=m['display_texts'])
                if m['type']=='attachment':payload.update(media_status='not_collected',attachment_kind=m['attachment_kind'],display_texts=m['display_texts'])
                if m['type']=='system_card':payload.update(media_status='not_collected',display_texts=m['display_texts'])
                raw=json.dumps(payload,ensure_ascii=False,separators=(',',':'))
                self.db.execute('INSERT INTO message VALUES(?,?,?,?,?)',(mid,phone,lead,last,raw))
                self.db.execute('INSERT INTO outbox(id,payload) VALUES(?,?)',(event_id,raw))
            self.db.execute('UPDATE conversation SET context=?,initialized=1,dirty=MAX(0,dirty-?),checked=?,'
                            'error=NULL,read_failures=0,retry_after=0 WHERE phone=? AND lead=?',
                            (json.dumps(messages[-100:],ensure_ascii=False),dirty_version,observed_at,phone,lead))
            if refresh_id is not None:
                updated = self.db.execute(
                    "UPDATE manual_refresh SET status='synced',finished_at=?,new_messages=?,error=NULL "
                    "WHERE phone=? AND lead=? AND id=? AND status='pending'",
                    (observed_at, count, phone, lead, refresh_id),
                )
                if updated.rowcount != 1:
                    raise ReceiveError('chat_refresh_changed')
            if finalize is not None:
                finalize()
            return count

    def conversation_target(self, public_id, phones):
        with self.lock:
            rows = self.db.execute('SELECT phone,lead FROM conversation').fetchall()
            matches = [(row['phone'], row['lead']) for row in rows
                       if row['phone'] in phones and conversation_id(row['phone'], row['lead']) == public_id]
            if len(matches) != 1:
                raise ReceiveError('chat_conversation_not_found')
            return matches[0]

    def latest_occurrence(self, phone, lead):
        with self.lock:
            return self.db.execute(
                'SELECT COALESCE(MAX(occurrence),0) FROM message WHERE phone=? AND lead=?',
                (phone, lead),
            ).fetchone()[0]

    def conversation_messages(self, phone, lead, after, limit):
        with self.lock:
            latest = self.latest_occurrence(phone, lead)
            # Omitted cursor serves the latest page. An explicit cursor serves
            # the next page in ascending order for CPS catch-up.
            start = max(0, latest - limit) if after is None else after
            rows = self.db.execute(
                'SELECT occurrence,payload FROM message WHERE phone=? AND lead=? AND occurrence>? ORDER BY occurrence LIMIT ?',
                (phone, lead, start, limit),
            ).fetchall()
            next_after = rows[-1]['occurrence'] if rows else start
            return {
                'messages': [json.loads(row['payload']) for row in rows],
                'latest_occurrence': latest,
                'next_after_occurrence': next_after,
                'has_more': next_after < latest,
            }

    def refresh_status(self, phone, lead):
        with self.lock:
            row = self.db.execute(
                'SELECT id,status,requested_at,finished_at,new_messages,error FROM manual_refresh WHERE phone=? AND lead=?',
                (phone, lead),
            ).fetchone()
            return dict(row) if row else None

    def cached_page(self, phone, lead, after, limit):
        with self.lock:
            state = self.state(phone, lead)
            if not state['initialized']:
                raise ReceiveError('chat_history_not_ready')
            if after is not None and after > self.latest_occurrence(phone, lead):
                raise ReceiveError('chat_cursor_ahead')
            return {
                'status': 'cached',
                'checked_at': None if state['error'] else state['checked'],
                **self.conversation_messages(phone, lead, after, limit),
            }

    def queue_refresh(self, phone, lead, after, limit):
        with self.lock, self.db:
            page = self.cached_page(phone, lead, after, limit)
            return {**page, 'refresh': self.enqueue_refresh_locked(phone, lead)}

    def enqueue_refresh_locked(self, phone, lead):
        refresh = self.refresh_status(phone, lead)
        if refresh is None or refresh['status'] != 'pending':
            now = time.time()
            self.db.execute(
                "INSERT OR REPLACE INTO manual_refresh(phone,lead,id,status,requested_at,next_try) VALUES(?,?,?,'pending',?,?)",
                (phone, lead, str(uuid.uuid4()), now, now),
            )
            refresh = self.refresh_status(phone, lead)
        return refresh

    def next_refresh(self, phone):
        with self.lock:
            row = self.db.execute(
                "SELECT lead,id,retries FROM manual_refresh WHERE phone=? AND status='pending' AND next_try<=? ORDER BY requested_at LIMIT 1",
                (phone, time.time()),
            ).fetchone()
            return dict(row) if row else None

    def fail_refresh(self, phone, job, error, *, retry=False, waiting_for_preview=False):
        now = time.time()
        if waiting_for_preview:
            with self.lock, self.db:
                result = self.db.execute(
                    "UPDATE manual_refresh SET next_try=?,error=? "
                    "WHERE phone=? AND lead=? AND id=? AND status='pending' AND requested_at>?",
                    (now + 3, error, phone, job['lead'], job['id'], now - 300))
                if result.rowcount:
                    return
            retry = False
        retries = job['retries'] + 1
        pending = retry and retries < 5
        with self.lock, self.db:
            self.db.execute(
                "UPDATE manual_refresh SET status=?,retries=?,next_try=?,finished_at=?,error=? "
                "WHERE phone=? AND lead=? AND id=? AND status='pending'",
                ('pending' if pending else 'failed', retries, now + min(8, 2 ** (retries - 1)),
                 None if pending else now, error, phone, job['lead'], job['id']),
            )

    @staticmethod
    def outbox_device_filter(phones):
        if phones is None:
            return '', ()
        devices = tuple(phones)
        if not devices:
            return ' AND 0', ()
        placeholders = ','.join('?' for _ in devices)
        return f" AND json_extract(payload, '$.device_number') IN ({placeholders})", devices

    def has_due_events(self, *, phones=None):
        device_filter, devices = self.outbox_device_filter(phones)
        with self.lock:
            return self.db.execute(
                'SELECT 1 FROM outbox WHERE acked=0 AND next_try<=?' + device_filter + ' LIMIT 1',
                (time.time(), *devices),
            ).fetchone() is not None

    def pending(self, now=None, *, phones=None):
        device_filter, devices = self.outbox_device_filter(phones)
        with self.lock:
            rows = self.db.execute(
                'SELECT * FROM outbox WHERE acked=0 AND next_try<=?' + device_filter + ' ORDER BY rowid LIMIT 100',
                (time.time() if now is None else now, *devices),
            )
            return [dict(row) for row in rows]

    def delivered(self, event_id, success):
        with self.lock,self.db:
            row=self.db.execute('SELECT attempts FROM outbox WHERE id=?',(event_id,)).fetchone()
            if not row: raise ReceiveError('unknown_event_ack')
            n=row[0]+1
            self.db.execute('UPDATE outbox SET attempts=?,acked=?,next_try=? WHERE id=?',(n,int(success),time.time()+min(300,2**min(n,8)),event_id))

    def summary(self):
        with self.lock:
            return {'messages':self.db.execute('SELECT COUNT(*) FROM message').fetchone()[0],
                    'pending':self.db.execute('SELECT COUNT(*) FROM outbox WHERE acked=0').fetchone()[0],
                    'conversations':[dict(r)for r in self.db.execute('SELECT phone,lead,initialized,dirty,checked,error FROM conversation')]}
