"""Resumable local account inventory and per-conversation initial history.

Checkpoints are durable. Inventory completion, mapped readiness and delivery
are independent; unresolved contacts never become guessed CPS leads.
"""
import collections
import hashlib
import json
import re
import time
import uuid

from receiver import Ledger,ReceiveError,remark_id,message_key,merge_older,forwarded_alias_overlap,conversation_id,automatic_read_allowed
from conversation_policy import APPLICATION_NAMES,verified_application_evidence

INVENTORY_SCOPE='recent_chats_v2'
IGNORED_SYSTEM_ENTRY = 'ignored_system_entry'
IGNORED_NON_CUSTOMER = 'ignored_non_customer'


def inventory_start(previous=None):
    state = {'scope': INVENTORY_SCOPE, 'phase': 'top', 'items': [], 'previous': None, 'pass': 1, 'pages': 0}
    if previous is not None:
        pending = previous.get('initialPending', previous.get('carryInitialPending'))
        if pending is not None:
            state['carryInitialPending'] = pending
    return state


def item_key(row):return (row['name'],row['kind'])


def merge_inventory(existing,page):
    if not existing:return list(page)
    if not page:return list(existing)
    a,b=list(map(item_key,existing)),list(map(item_key,page))
    positions=[i for i in range(len(a)-len(b)+1)if a[i:i+len(b)]==b]
    if len(positions)>1:raise ReceiveError('bootstrap_inventory_anchor_ambiguous')
    if positions:return list(existing)  # Restored to an already scanned page; keep seeking.
    for size in range(min(len(a),len(b)),0,-1):
        if a[-size:]==b[:size]:
            if a.count(b[0])>1:raise ReceiveError('bootstrap_inventory_anchor_ambiguous')
            return existing+page[size:]
    raise ReceiveError('bootstrap_inventory_anchor_missing')


def inventory_slice(driver,state=None,*,page_budget=3):
    state=json.loads(json.dumps(state))if state else inventory_start()
    if state.get('scope')!=INVENTORY_SCOPE:raise ReceiveError('bootstrap_inventory_scope_changed')
    driver.ensure_inventory()
    for _ in range(page_budget):
        rows,signature=driver.inventory_page()
        if state['phase']=='top':
            driver.inventory_scroll(top=True);_,after=driver.inventory_page()
            if after==signature:state['phase']='scan'
            continue
        state['items']=merge_inventory(state['items'],rows)
        if len(state['items'])>10000:raise ReceiveError('bootstrap_inventory_capacity_exceeded')
        driver.inventory_scroll(top=False);following,after=driver.inventory_page();state['pages']+=1
        if after!=signature:
            state['items']=merge_inventory(state['items'],following);continue
        # A bottom is reached, but a second complete pass must agree.
        if state['previous']is not None and collections.Counter(map(item_key,state['previous']))==collections.Counter(map(item_key,state['items'])):
            state['phase']='complete';return state
        if state['pass']>=3:raise ReceiveError('bootstrap_inventory_changed_during_scan')
        state.update(previous=state['items'],items=[],phase='top',**{'pass':state['pass']+1})
    return state


def replay_covers_draft(archived, fresh):
    size = len(archived)
    if size < 2:
        return False
    archived_keys = [message_key(message)[1:] for message in archived]
    if len(set(archived_keys)) < 2:
        return False
    fresh_keys = [message_key(message)[1:] for message in fresh]
    ends = [end for end in range(size,len(fresh) + 1) if fresh_keys[end - 1] == archived_keys[-1]]
    if len(ends) > 64:
        return False
    matches = 0
    for end in ends:
        start = end - size
        window = fresh[start:end]
        exact = (fresh_keys[start:end] == archived_keys
                 and all(old['direction'] is None or old['direction'] == new['direction']
                         for old,new in zip(archived,window)))
        if exact or forwarded_alias_overlap(window,archived,fresh,archived):
            matches += 1
            if matches > 1:
                return False
    return matches == 1


def history_slice(driver,lead,draft=None,*,page_budget=3,seek_budget=24):
    if draft and 'replay' in draft:
        if (draft['replay'].get('blocked')
                or draft['replay'].get('complete') and not replay_covers_draft(draft['messages'],draft['replay']['messages'])):
            raise ReceiveError('bootstrap_history_replay_mismatch')
        try:
            replay = history_segment(driver,lead,draft['replay'],page_budget=page_budget,seek_budget=seek_budget)
        except ReceiveError as exc:
            if str(exc) != 'bootstrap_history_resume_anchor_missing':
                raise
            return dict(draft,replay=dict(draft['replay'],blocked=True),deferredError='bootstrap_history_replay_mismatch')
        deferred = replay.pop('deferredError', None)
        state = dict(draft,replay=replay,seeking=False)
        if replay.get('complete'):
            if replay_covers_draft(draft['messages'],replay['messages']):
                return replay
            deferred = 'bootstrap_history_replay_mismatch'
        return dict(state,deferredError=deferred) if deferred else state
    try:
        return history_segment(driver,lead,draft,page_budget=page_budget,seek_budget=seek_budget)
    except ReceiveError as exc:
        if str(exc) != 'bootstrap_history_resume_anchor_missing' or not draft or len(draft.get('messages', [])) < 2:
            raise
        # Keep the frozen draft intact while one independent scan starts from
        # the verified newest boundary. Both survive interruptions.
        return dict(draft,replay={},seeking=False)


def history_segment(driver,lead,draft=None,*,page_budget=3,seek_budget=24):
    """Freeze the initial newest boundary, resume toward the oldest retained page.

    A navigation reset seeks back to the saved edge without adding the already
    captured pages again. New arrivals above the frozen boundary are collected
    by the normal live reader after backfill commits.
    """
    state=json.loads(json.dumps(draft))if draft else {'messages':[],'edge':[],'pages':0,'revision':0}
    # A saved completion belongs to the earlier scan. Reconfirm the current
    # conversation and its oldest boundary before publishing that replay.
    state.pop('complete', None)
    # Native older-page drags are deliberately short; retain enough bounded
    # seek steps to recover the same saved edge after navigating another chat.
    # LocalPhone still enforces the overall 120-second actor deadline.
    driver.ensure_history_chat(lead)
    should_yield=getattr(driver,'history_should_yield',lambda:False)
    if not state['messages']:
        page=driver.history_latest(lead);state.update(messages=page,edge=page)
    else:
        page=driver.history_current(lead)
        # After an interrupted failing swipe the page can already be older
        # than the saved edge. Re-establish a known search origin once instead
        # of walking farther away from the durable checkpoint.
        known={message_key(m)[1:]for m in state['messages']}
        if not state.get('seeking')and not any(message_key(m)[1:]in known for m in page):
            # An inline expansion can hide every known neighbor. Only a
            # verified current transition may prove overlap before resetting
            # to the newest boundary; an unrelated page still resets.
            from history_continuity import merge_observed_older
            try:merge_observed_older(page,state['messages'],getattr(driver,'history_body',{}))
            except ReceiveError:page=driver.history_latest(lead)
        for _ in range(seek_budget):
            if should_yield():state['seeking']=True;return state
            prior=driver.history_signature(lead)
            fingerprint=hashlib.sha256(prior.encode()).hexdigest()
            if (state.get('edgeSignature') == fingerprint
                    and list(map(message_key,page)) == list(map(message_key,state['edge']))):
                break
            try:
                from history_continuity import merge_observed_older
                combined=merge_observed_older(page,state['messages'],getattr(driver,'history_body',{}))
                if combined != state['messages']:
                    state.update(messages=combined,edge=page,edgeSignature=fingerprint);break
            except ReceiveError:
                combined=None
            # Equal visible messages can occupy multiple scroll positions.
            # Walk to the saved viewport or to real overlap progress.
            page=driver.history_older(lead)
            if driver.history_signature(lead)==prior:
                if combined is not None:
                    break  # The normal boundary check still needs two stable swipes.
                if not state.get('seekReset'):
                    # A failed gesture or a reopen can leave the phone past
                    # the saved edge, even while a previous seek is marked.
                    page = driver.history_latest(lead)
                    state['seekReset'] = True
                    continue
                raise ReceiveError('bootstrap_history_resume_anchor_missing')
        else:
            state['seeking']=True;return state
    state['seeking']=False
    state.pop('seekReset', None)
    starting_pages = state['pages']
    for _ in range(page_budget):
        if should_yield():return state
        try:
            before=driver.history_signature(lead);older=driver.history_older(lead);after=driver.history_signature(lead)
            if after==before:
                # Confirm a second time; loading or repeated-text-only pages are not sufficient proof.
                older2=driver.history_older(lead);again=driver.history_signature(lead)
                if again!=after:older,after=older2,again
                else:
                    if len(older)>1 and len(set(map(message_key,older)))==1:
                        raise ReceiveError('bootstrap_history_boundary_ambiguous')
                    if any(m['direction']is None for m in state['messages']):raise ReceiveError('chat_direction_unresolved')
                    state['complete']=True;return state
            from history_continuity import merge_observed_older
            combined = merge_observed_older(older,state['messages'],getattr(driver,'history_body',{}))
        except ReceiveError as exc:
            if state['pages'] == starting_pages or str(exc) not in {
                'chat_message_type_unsupported', 'chat_page_overlap_missing', 'chat_page_overlap_ambiguous',
            }:
                raise
            # Save the last verified page. The failing viewport contributes no data.
            return dict(state, deferredError=str(exc))
        if len(combined)>100000:raise ReceiveError('bootstrap_history_capacity_exceeded')
        state.update(messages=combined,edge=older,pages=state['pages']+1,
                     edgeSignature=hashlib.sha256(after.encode()).hexdigest())
    return state


class BootstrapLedger(Ledger):
    def __init__(self,path):
        super().__init__(path)
        self.db.executescript('''
          CREATE TABLE IF NOT EXISTS bootstrap_account(phone TEXT PRIMARY KEY,state TEXT,status TEXT NOT NULL DEFAULT 'discovering',error TEXT,checked REAL NOT NULL DEFAULT 0);
          CREATE TABLE IF NOT EXISTS bootstrap_contact(phone TEXT,item_key TEXT,name TEXT,kind TEXT,lead TEXT,reason TEXT,occurrences INTEGER NOT NULL,PRIMARY KEY(phone,item_key));
          CREATE TABLE IF NOT EXISTS bootstrap_history(phone TEXT,lead TEXT,revision INTEGER NOT NULL,state TEXT NOT NULL,dirty_version INTEGER NOT NULL,PRIMARY KEY(phone,lead));
          CREATE TABLE IF NOT EXISTS application_entry(name TEXT PRIMARY KEY,source TEXT NOT NULL,evidence TEXT NOT NULL,created REAL NOT NULL);
          CREATE TABLE IF NOT EXISTS confirmed_customer_handoff(
            phone TEXT, account TEXT, lead_id TEXT, conversation_key TEXT NOT NULL,
            refresh_id TEXT, PRIMARY KEY(phone,account,lead_id));
        ''')
        with self.db:
            for name in APPLICATION_NAMES:
                self.db.execute('INSERT OR IGNORE INTO application_entry VALUES(?,?,?,?)',
                                (name,'configured','{}',time.time()))

    def application(self,name,kind):
        if kind!='non_customer':return False
        with self.lock:
            return self.db.execute('SELECT 1 FROM application_entry WHERE name=?',(name.strip(),)).fetchone()is not None
    def enable_bootstrap(self,phone):
        with self.lock, self.db:
            self.db.execute('INSERT OR IGNORE INTO bootstrap_account(phone) VALUES(?)', (phone,))
            state = self.inventory(phone)['state']
            if state and (state.get('scope') != INVENTORY_SCOPE
                          or state['phase'] == 'complete' and 'initialPending' not in state):
                self.db.execute(
                    "UPDATE bootstrap_account SET state=?,status='discovering',error=NULL,checked=0 WHERE phone=?",
                    (json.dumps(inventory_start(state)), phone),
                )

    def inventory(self,phone):
        with self.lock:
            row=self.db.execute('SELECT * FROM bootstrap_account WHERE phone=?',(phone,)).fetchone()
            if not row:return None
            result=dict(row);result['state']=json.loads(result['state'])if result['state']else None;return result

    def record_confirmed_customer(self, phone, account, lead_id):
        """Only called after opening the exact verified customer's chat."""
        if not remark_id(lead_id) or not account:
            raise ReceiveError('chat_handoff_binding_invalid')
        with self.lock, self.db:
            cursor = self.db.execute('SELECT account FROM phone_cursor WHERE phone=?', (phone,)).fetchone()
            if not cursor or cursor['account'] != account:
                raise ReceiveError('chat_account_binding_changed')
            prior = self.db.execute(
                'SELECT * FROM confirmed_customer_handoff WHERE phone=? AND account=? AND lead_id=?',
                (phone, account, lead_id)).fetchone()
            if prior:
                return {'conversation_id': conversation_id(phone, prior['conversation_key']),
                        'refresh_id': prior['refresh_id'], 'reused': True}

            inventory = self.inventory(phone)
            state = (inventory or {}).get('state') or {}
            if state.get('phase') != 'complete':
                raise ReceiveError('chat_handoff_inventory_not_ready')
            identities = self.db.execute(
                'SELECT key,user_name,lead_id FROM conversation_identity WHERE phone=? AND (lead_id=? OR user_name=?)',
                (phone, lead_id, lead_id)).fetchall()
            roster = self.db.execute(
                'SELECT kind,lead,reason FROM bootstrap_contact WHERE phone=? AND name=?',
                (phone,lead_id)).fetchall()
            if (len(identities) > 1 or len(roster) > 1
                    or any(r['kind'] != 'wechat' or r['lead'] != lead_id or r['reason'] for r in roster)
                    or any(r['user_name'] != lead_id or r['lead_id'] != lead_id for r in identities)):
                raise ReceiveError('chat_handoff_binding_ambiguous')

            if identities:
                key = identities[0]['key']
            else:
                # An old display-name chat might be this very customer. We
                # currently have no stable external ID to prove alias changes.
                aliases = self.db.execute('''
                    SELECT 1 FROM conversation_identity i JOIN conversation c
                      ON c.phone=i.phone AND c.lead=i.key
                     WHERE i.phone=? AND i.lead_id IS NULL AND c.initialized=1
                       AND NOT EXISTS (
                         SELECT 1 FROM bootstrap_contact b
                          WHERE b.phone=i.phone AND b.name=i.user_name AND b.kind='non_customer')
                     LIMIT 1
                    ''', (phone,)).fetchone()
                if aliases:
                    raise ReceiveError('chat_handoff_existing_conversation_unverified')
                key = lead_id
                self.db.execute('INSERT INTO conversation(phone,lead) VALUES(?,?)', (phone, key))
                self.db.execute('INSERT INTO conversation_identity VALUES(?,?,?,?)', (phone, key, lead_id, lead_id))
            if not roster:
                digest=hashlib.sha256(json.dumps([lead_id,'wechat'],ensure_ascii=False).encode()).hexdigest()
                self.db.execute('INSERT INTO bootstrap_contact VALUES(?,?,?,?,?,NULL,1)',
                                (phone,digest,lead_id,'wechat',lead_id))
            refresh = None
            if self.state(phone,key)['initialized']:
                refresh = self.enqueue_refresh_locked(phone,key)['id']
            else:
                pending = state.setdefault('initialPending', [])
                if key not in pending:
                    pending.append(key)
                    self.db.execute('UPDATE bootstrap_account SET state=? WHERE phone=?',
                                    (json.dumps(state,ensure_ascii=False),phone))
            self.db.execute('INSERT INTO confirmed_customer_handoff VALUES(?,?,?,?,?)',
                            (phone,account,lead_id,key,refresh))
            return {'conversation_id': conversation_id(phone,key), 'refresh_id': refresh, 'reused': False}

    def save_inventory(self,phone,state,*,capture_baseline=False,wechat_only=False):
        if state.get('scope')!=INVENTORY_SCOPE:raise ReceiveError('bootstrap_inventory_scope_changed')
        with self.lock,self.db:
            if state['phase']!='complete':
                self.db.execute('UPDATE bootstrap_account SET state=?,checked=?,error=NULL WHERE phone=?',(json.dumps(state,ensure_ascii=False),time.time(),phone))
                return
            counts=collections.Counter(item_key(row)for row in state['items'])
            numeric=collections.Counter(remark_id(row['name'])for row in state['items']if row['kind']=='wechat'and remark_id(row['name']))
            display_names=collections.Counter(row['name'].strip()for row in state['items'])
            ignored = {row['item_key'] for row in self.db.execute(
                'SELECT item_key FROM bootstrap_contact WHERE phone=? AND reason=?', (phone, IGNORED_SYSTEM_ENTRY))}
            rename_conflicts = {row['item_key'] for row in self.db.execute(
                "SELECT item_key FROM bootstrap_contact WHERE phone=? AND reason='possible_existing_conversation'", (phone,))}
            previous_aliases = self.db.execute('''
                SELECT b.name FROM bootstrap_contact b
                JOIN conversation_identity i ON i.phone=b.phone AND i.user_name=b.name AND i.lead_id IS NULL
                JOIN conversation c ON c.phone=i.phone AND c.lead=i.key AND c.initialized=1
                WHERE b.phone=? AND b.kind='wechat' AND b.reason IS NULL
            ''', (phone,)).fetchall()
            alias_missing = any((row['name'], 'wechat') not in counts for row in previous_aliases)
            self.db.execute('DELETE FROM bootstrap_contact WHERE phone=?', (phone,))
            for (name,kind),count in counts.items():
                lead=remark_id(name) if kind=='wechat' else None
                digest=hashlib.sha256(json.dumps([name,kind],ensure_ascii=False).encode()).hexdigest()
                mapped = (self.db.execute('SELECT key FROM conversation_identity WHERE phone=? AND lead_id=?',
                                          (phone,lead)).fetchall() if lead else [])
                reason = (IGNORED_SYSTEM_ENTRY if self.application(name,kind) or digest in ignored and display_names[name.strip()] == 1
                          else IGNORED_NON_CUSTOMER if wechat_only and kind != 'wechat'
                          else 'duplicate_remark_id' if lead and (numeric[lead]>1 or len(mapped)>1)
                          else 'ambiguous_display_name' if display_names[name.strip()]>1
                          else 'possible_existing_conversation' if lead and not mapped
                          and (alias_missing or digest in rename_conflicts) else None)
                self.db.execute('INSERT OR REPLACE INTO bootstrap_contact VALUES(?,?,?,?,?,?,?)',(phone,digest,name,kind,lead,reason,count))
                if reason is None:
                    key=mapped[0]['key'] if mapped else lead
                    if not key:
                        existing=self.db.execute('SELECT key FROM conversation_identity WHERE phone=? AND user_name=? AND lead_id IS NULL',(phone,name)).fetchall()
                        if len(existing)>1:raise ReceiveError('chat_display_name_ambiguous')
                        key=existing[0][0]if existing else'local:'+str(uuid.uuid4())
                    self.db.execute('INSERT OR IGNORE INTO conversation(phone,lead) VALUES(?,?)',(phone,key))
                    self.db.execute('INSERT INTO conversation_identity VALUES(?,?,?,?) ON CONFLICT(phone,key) DO UPDATE SET user_name=excluded.user_name,lead_id=excluded.lead_id',(phone,key,name,lead))
            if capture_baseline and 'initialPending' not in state:
                state = dict(state)
                carry = state.pop('carryInitialPending', None)
                state['initialPending'] = [row['lead'] for row in self.recent_conversations(phone)
                                           if carry is None or row['lead'] in carry or not row['initialized']]
            self.db.execute(
                "UPDATE bootstrap_account SET state=?,checked=?,error=NULL,status='history' WHERE phone=?",
                (json.dumps(state, ensure_ascii=False), time.time(), phone),
            )

    def recent_conversations(self, phone):
        with self.lock:
            return [dict(row) for row in self.db.execute(
                'SELECT c.rowid AS order_index,c.* FROM conversation c '
                'JOIN conversation_identity i ON i.phone=c.phone AND i.key=c.lead '
                'JOIN bootstrap_contact b ON b.phone=i.phone AND b.name=i.user_name AND b.lead IS i.lead_id '
                'WHERE c.phone=? AND b.reason IS NULL',
                (phone,),
            )]

    def exclude_application_entries(self, phone):
        """Reversible classification only; preserve messages, receipts and IDs."""
        with self.lock,self.db:
            self._exclude_application_entries(phone)

    def _exclude_application_entries(self,phone):
        for row in self.db.execute('SELECT item_key,name,kind FROM bootstrap_contact WHERE phone=?',(phone,)).fetchall():
            if self.application(row['name'],row['kind']):
                self.db.execute('UPDATE bootstrap_contact SET reason=? WHERE phone=? AND item_key=?',
                                (IGNORED_SYSTEM_ENTRY,phone,row['item_key']))
        account=self.inventory(phone)
        state=(account or {}).get('state')
        if state and 'initialPending' in state:
            active={row['lead']for row in self.recent_conversations(phone)}
            updated=[key for key in state['initialPending']if key in active]
            if updated!=state['initialPending']:
                state['initialPending']=updated
                self.db.execute('UPDATE bootstrap_account SET state=? WHERE phone=?',
                                (json.dumps(state,ensure_ascii=False),phone))

    def conversation_target(self, public_id, phones):
        phone,lead=super().conversation_target(public_id,phones)
        with self.lock:
            excluded=self.db.execute('SELECT 1 FROM conversation_identity i JOIN bootstrap_contact b '
                'ON b.phone=i.phone AND b.name=i.user_name AND b.lead IS i.lead_id '
                'WHERE i.phone=? AND i.key=? AND b.reason=?', (phone,lead,IGNORED_SYSTEM_ENTRY)).fetchone()
        if excluded:raise ReceiveError('chat_conversation_not_found')
        return phone,lead

    @staticmethod
    def outbox_device_filter(phones):
        clause,parameters=Ledger.outbox_device_filter(phones)
        return clause+''' AND NOT EXISTS (
            SELECT 1 FROM message m JOIN conversation_identity i ON i.phone=m.phone AND i.key=m.lead
            JOIN bootstrap_contact b ON b.phone=i.phone AND b.name=i.user_name AND b.lead IS i.lead_id
            WHERE m.id=json_extract(outbox.payload,'$.message_id') AND b.reason=?)''', (*parameters,IGNORED_SYSTEM_ENTRY)

    def summary(self):
        result=super().summary()
        clause,parameters=self.outbox_device_filter(None)
        with self.lock:
            eligible=self.db.execute('SELECT COUNT(*) FROM outbox WHERE acked=0'+clause,parameters).fetchone()[0]
        result['suppressedPending']=result['pending']-eligible
        result['pending']=eligible
        return result

    def deliverable(self,event_id):
        clause,parameters=self.outbox_device_filter(None)
        with self.lock:
            return self.db.execute('SELECT 1 FROM outbox WHERE id=? AND acked=0'+clause,
                                   (event_id,*parameters)).fetchone()is not None

    def read_target(self, phone, lead):
        with self.lock:
            self.conversation_target(conversation_id(phone,lead),[phone])
            target = self.identity(phone, lead)
            if target['lead_id'] is not None:
                return target
            kinds = self.db.execute('SELECT kind FROM bootstrap_contact WHERE phone=? AND name=? AND reason IS NULL',
                                    (phone,target['user_name'])).fetchall()
            if len(kinds)==1:
                target['conversation_kind']=kinds[0]['kind']
            title = target['user_name'].strip()
            if len(title) > 17 and re.match(r'1[3-9][0-9]{9}[^0-9]', title):
                prefix, kind = title[:17], 'wechat'
            elif len(title) > 12 and ('(' in title and title.endswith(')') or '（' in title and title.endswith('）')):
                prefix, kind = title[:12], 'non_customer'
            else:
                return target
            account = self.inventory(phone)
            state = (account or {}).get('state') or {}
            if state.get('phase') == 'complete':
                matches = [(row['name'].strip(),row['kind']) for row in state.get('items', [])
                           if row['name'].strip().startswith(prefix)]
                if matches == [(title,kind)]:
                    target.update(unique_short_title=prefix, short_title_kind=kind)
            return target

    def request_inventory_for_badges(self, phone, names):
        with self.lock, self.db:
            state = self.inventory(phone)['state']
            if not state or state['phase'] != 'complete':
                return
            known = {row['name'].strip() for row in self.db.execute(
                'SELECT name FROM bootstrap_contact WHERE phone=?', (phone,))}
            if any(name.strip() not in known for name in names):
                self.db.execute(
                    "UPDATE bootstrap_account SET state=?,status='discovering',error=NULL,checked=0 WHERE phone=?",
                    (json.dumps(inventory_start(state)), phone),
                )

    def mark_system_entry(self, phone, lead, evidence=None):
        with self.lock, self.db:
            identity = self.identity(phone, lead)
            kinds=self.db.execute('SELECT kind FROM bootstrap_contact WHERE phone=? AND name=?',
                                  (phone,identity['user_name'])).fetchall()
            if (len(kinds)==1 and kinds[0]['kind']=='non_customer'
                    and verified_application_evidence(identity['user_name'],evidence)):
                self.db.execute('INSERT OR IGNORE INTO application_entry VALUES(?,?,?,?)',
                    (identity['user_name'].strip(),evidence['source'],json.dumps(dict(evidence,device_number=phone),ensure_ascii=False),time.time()))
                for row in self.db.execute('SELECT DISTINCT phone FROM bootstrap_contact').fetchall():
                    self._exclude_application_entries(row['phone'])
            self.db.execute('UPDATE bootstrap_contact SET reason=? WHERE phone=? AND name=? AND lead IS ?',
                            (IGNORED_SYSTEM_ENTRY, phone, identity['user_name'], identity['lead_id']))
            state = self.inventory(phone)['state']
            if lead in state.get('initialPending', []):
                state['initialPending'].remove(lead)
                self.db.execute('UPDATE bootstrap_account SET state=? WHERE phone=?',
                                (json.dumps(state, ensure_ascii=False), phone))

    def initial_pending(self, phone):
        inventory = self.inventory(phone)
        state = (inventory or {}).get('state') or {}
        return set(state.get('initialPending', []))

    def initial_sync_complete(self, phone):
        inventory = self.inventory(phone)
        state = (inventory or {}).get('state') or {}
        return state.get('phase') == 'complete' and state.get('initialPending') == []

    def accept(self, phone, lead, messages, *, complete_initial=False, **kwargs):
        def finish_initial_check():
            # Runs in the same transaction as the accepted checkpoint and outbox rows.
            state = self.inventory(phone)['state']
            state['initialPending'].remove(lead)
            self.db.execute('UPDATE bootstrap_account SET state=? WHERE phone=?',
                            (json.dumps(state, ensure_ascii=False), phone))

        with self.lock:
            self.conversation_target(conversation_id(phone,lead),[phone])
            finalize = finish_initial_check if complete_initial and lead in self.initial_pending(phone) else None
            return super().accept(phone, lead, messages, finalize=finalize, **kwargs)

    def inventory_failed(self,phone,code):
        with self.lock,self.db:
            inventory=self.inventory(phone);state=inventory['state']or{}
            if code in ('bootstrap_inventory_anchor_missing','bootstrap_inventory_changed_during_scan')and state.get('restarts',0)<2:
                state=dict(inventory_start(state), restarts=state.get('restarts',0)+1)
                self.db.execute('UPDATE bootstrap_account SET state=? WHERE phone=?',(json.dumps(state),phone))
            self.db.execute('UPDATE bootstrap_account SET error=?,checked=? WHERE phone=?',(code,time.time(),phone))

    def draft(self,phone,lead):
        with self.lock:
            row=self.db.execute('SELECT * FROM bootstrap_history WHERE phone=? AND lead=?',(phone,lead)).fetchone()
            if not row:return None
            result=json.loads(row['state']);result.update(revision=row['revision'],dirtyVersion=row['dirty_version']);return result

    def save_history(self,phone,lead,draft,expected_revision,dirty_version):
        with self.lock,self.db:
            old=self.draft(phone,lead)
            if (old['revision']if old else 0)!=expected_revision:raise ReceiveError('bootstrap_history_revision_changed')
            if old and len(draft['messages'])<len(old['messages']):raise ReceiveError('bootstrap_history_progress_regressed')
            if len(draft['messages'])>100000:raise ReceiveError('bootstrap_history_capacity_exceeded')
            self.db.execute('INSERT OR REPLACE INTO bootstrap_history VALUES(?,?,?,?,?)',(phone,lead,expected_revision+1,json.dumps(draft,ensure_ascii=False),old['dirtyVersion']if old else dirty_version))
            self.db.execute('UPDATE conversation SET checked=?,error=NULL,read_failures=0,retry_after=0 WHERE phone=? AND lead=?',
                            (time.time(),phone,lead))

    def finish_history(self,phone,lead):
        with self.lock:
            self.conversation_target(conversation_id(phone,lead),[phone])
            draft = self.draft(phone, lead)
            if not draft or not draft.get('complete'):
                raise ReceiveError('bootstrap_history_incomplete')

            def remove_draft():
                self.db.execute('DELETE FROM bootstrap_history WHERE phone=? AND lead=?', (phone, lead))

            return super().accept(
                phone, lead, draft['messages'], at_start=True, dirty_version=draft['dirtyVersion'],
                max_messages=100000, finalize=remove_draft,
            )

    def work(self, phone, now, *, include_history=False):
        if not include_history:
            return super().work(phone, now)
        with self.lock:
            if self.initial_sync_complete(phone):
                retries = super().work(phone, now)
                if not retries:
                    return []
                recent_leads = {row['lead'] for row in self.recent_conversations(phone)}
                return [row for row in retries if row['lead'] in recent_leads]
            pending = self.initial_pending(phone)
            work = [
                dict(row, initial_check=row['lead'] in pending)
                for row in self.recent_conversations(phone)
                if (not row['initialized'] or row['dirty'] or row['lead'] in pending)
                and (not row['error'] or max(row['retry_after'],row['checked']+15) <= now)
                and automatic_read_allowed(row)
            ]
            seeking={r['lead']for r in self.db.execute('SELECT lead,state FROM bootstrap_history WHERE phone=?',(phone,))if json.loads(r['state']).get('seeking')}
        # Finish initialized conversations promptly, including after a restart.
        # The phone worker still gives backfill a turn after two live reads.
        return sorted(work,key=lambda r:(0 if r['initialized'] and (r['dirty'] or r['initial_check'])
                                        else 1 if not r['initialized'] and r['lead'] in seeking else 2,
                                        r['checked'],r['order_index']))

    def bootstrap_summary(self):
        with self.lock:
            result=[]
            for row in self.db.execute('SELECT phone,status,error FROM bootstrap_account'):
                phone=row['phone'];inventory=self.inventory(phone)
                categories = (IGNORED_SYSTEM_ENTRY, IGNORED_NON_CUSTOMER)
                contacts = self.db.execute('''
                    SELECT COALESCE(SUM(occurrences),0),
                           COALESCE(SUM(CASE WHEN reason NOT IN (?,?) THEN occurrences ELSE 0 END),0),
                           COALESCE(SUM(CASE WHEN reason IN (?,?) THEN occurrences ELSE 0 END),0)
                    FROM bootstrap_contact WHERE phone=?
                ''', (*categories, *categories, phone)).fetchone()
                recent = self.recent_conversations(phone)
                pending = self.initial_pending(phone)
                mapped = len(recent), sum(bool(c['initialized']) and c['lead'] not in pending for c in recent)
                complete=bool(inventory['state']and inventory['state']['phase']=='complete')
                scan=inventory['state']or{}
                status='discovering'if not complete else 'backfilling'if mapped[0]!=mapped[1]else 'needs_mapping'if contacts[1]else 'ready'
                result.append({'phone':phone,'status':status,'inventoryComplete':complete,'discovered':contacts[0],'unmapped':contacts[1],
                               'scope':scan.get('scope'),'ignoredNonCustomer':contacts[2],
                               'mapped':mapped[0],'readyConversations':mapped[1],
                               'pendingInitialChecks':len(pending),'error':row['error'],
                               'scanStage':scan.get('phase','not_started'),'scanPass':scan.get('pass',1),'scanPages':scan.get('pages',0),
                               'scannedCandidates':max(len(scan.get('items',[])),len(scan.get('previous')or[])),
                               'historyDrafts':self.db.execute('SELECT COUNT(*) FROM bootstrap_history h JOIN conversation c ON c.phone=h.phone AND c.lead=h.lead WHERE h.phone=? AND c.initialized=0',(phone,)).fetchone()[0]})
            return result

    def unmapped(self,phone):
        with self.lock:
            # Names stay in the restricted database; ordinary status output contains no personal labels.
            return [dict(row) for row in self.db.execute(
                'SELECT item_key,reason,occurrences FROM bootstrap_contact WHERE phone=? AND reason NOT IN (?,?)',
                (phone, IGNORED_SYSTEM_ENTRY, IGNORED_NON_CUSTOMER))]
