"""LOCAL pilot: allowlisted phones -> SQLite -> loopback CPS mock callback.

Replies require an explicit legacy test binding or local administrator opt-in.
No public API or production wiring.
"""
import argparse
import concurrent.futures
import fcntl
import hashlib
import hmac
import json
import logging
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from receiver import ReceiveError,conversation_id
from bootstrap import BootstrapLedger
from phone import DEVICE_DISCONNECTED,LocalPhone,PACKAGE,PreviewTurnBusy,TARGETS,WECOM_86656_TEST_DEVICES,visible_badged_rows


DEVICE_BUSY = {'chat_device_busy', 'local_developer_task_busy', 'chat_reader_already_running'}
DEVICE_BLOCKED = DEVICE_BUSY | {'chat_reader_cleanup_unconfirmed', 'chat_wecom_login_required',
                               'chat_unlock_requires_user', 'chat_badge_context_changed', DEVICE_DISCONNECTED}
DISCONNECTED_RECHECK_SECONDS = 60
BADGE_RECOVERY_COOLDOWN = 15
BADGE_SWEEP_INTERVAL = 60
LOGGER=logging.getLogger('wecom.chat')
_FAILURE_REPORTS={}


def report_receive_failure(number,lead,code,phase,device=None):
    # One bounded diagnostic per device/phase/minute. Never serialize an
    # exception, account, request, recipient name, body text or credentials.
    if number not in TARGETS:return
    code=code if isinstance(code,str)and re.fullmatch(r'(?:chat|local|bootstrap|notification)_[a-z0-9_]{1,90}',code)else'chat_receive_transport_error'
    now=time.monotonic();key=(number,phase);last=_FAILURE_REPORTS.get(key)
    if last is not None and now-last<60:return
    _FAILURE_REPORTS[key]=now
    record={'event':'chat_read_waiting'if code in DEVICE_BUSY else'chat_read_failed','phone':number,'phase':phase,'code':code,
            'conversation_id':conversation_id(number,lead)if isinstance(lead,str)else None}
    shape=getattr(device,'last_shape',None)
    if isinstance(shape,dict):record['shape']=shape
    try:
        log=LOGGER.info if code in DEVICE_BUSY else LOGGER.warning
        log(json.dumps(record,ensure_ascii=False,separators=(',',':')))
    except Exception:pass # Diagnostics must not replace the original failure.


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self,*a,**kw):return None


class Pilot:
    def __init__(self,config):
        self.config=config
        configured = config.get('phones')
        if not isinstance(configured, dict) or not configured or not set(configured) <= set(TARGETS):
            raise ValueError('local_devices_invalid')
        allowlist = config.get('developmentDeviceAllowlist', [])
        if (not isinstance(allowlist, list)
                or any(not isinstance(number, str) or number not in configured for number in allowlist)
                or len(set(allowlist)) != len(allowlist)):
            raise ValueError('chat_development_allowlist_invalid')
        self.phones = {number: configured[number] for number in allowlist}
        self.wechat_only = WECOM_86656_TEST_DEVICES & self.phones.keys()
        if self.wechat_only and (config.get('workbenchReplyEnabled') is True
                                or 'replyTestLead' in config or 'cpsChat' in config
                                or any(self.phones[number] for number in self.wechat_only)
                                or config.get('autoDiscover') is False):
            raise ValueError('chat_86656_receive_only')
        callback=urllib.parse.urlsplit(config['callback'])
        if callback.scheme!='http'or callback.hostname!='127.0.0.1'or not callback.port or callback.username or callback.fragment:
            raise ValueError('local_callback_only')
        self.ledger=BootstrapLedger(config['ledger']);self.bootstrap={};self.live_turns={}
        for number,leads in self.phones.items():
            account=config.get('accounts',{}).get(number)
            if not isinstance(account,str)or not re.fullmatch(r'1[3-9][0-9]{9}',account):raise ValueError('local_account_required')
            self.ledger.register(number,leads,account)
            self.ledger.exclude_application_entries(number)
            self.bootstrap[number]=config.get('autoDiscover',not leads)
            if self.bootstrap[number]:self.ledger.enable_bootstrap(number)
        self.stop=threading.Event();self.errors={};self.last={};self.audit=[]
        self.wake = threading.Event()
        self.phone_locks = {number: threading.Lock() for number in self.phones}
        self.badge_seen = {}
        self.badge_hint_checked = {}
        self.badge_monitor = {}
        self.badge_recovery_at = {}
        self.badge_restart_attempts = {}
        self.badge_sweeps = {}
        self.prefer_badge = set()
        self.history_resume = {}
        self.reply = None
        if config.get('workbenchReplyEnabled') is True:
            if 'replyTestLead' in config or 'cpsChat' in config:
                raise ValueError('chat_reply_modes_conflict')
            from workbench_reply import WorkbenchReplies
            self.reply = WorkbenchReplies(self)
        if 'replyTestLead' in config:
            from reply import PHONE, ReplyPilot
            if PHONE in self.phones:
                self.reply = ReplyPilot(self, config['replyTestLead'])
        self.cps_chat = None
        if 'cpsChat' in config:
            from cps_chat import CpsChat
            self.cps_chat = CpsChat(self, config['cpsChat'])

    def development_devices(self):
        result = {
            'devices': list(self.phones),
            'reply_conversation_id': self.reply.public_id if self.reply else None,
        }
        if getattr(self.reply, 'per_phone', False):
            result['reply_mode'] = 'conversation'
        return result

    def tick(self, number):
        lock = self.phone_locks.get(number)
        if lock is None or not lock.acquire(blocking=False):
            return
        try:
            self._tick(number)
        finally:
            lock.release()

    def _tick(self,number):
        previous = self.errors.get(number)
        if previous and previous['code'] in DEVICE_BLOCKED:
            delay = DISCONNECTED_RECHECK_SECONDS if previous['code'] == DEVICE_DISCONNECTED else 15
            if time.time() - previous['at'] < delay:
                return
        try:
            if self.bootstrap[number]:
                inventory=self.ledger.inventory(number)
                if not inventory['state'] or inventory['state']['phase'] != 'complete':
                    if inventory['error'] and time.time() - inventory['checked'] < 15:
                        return
                    try:
                        device=LocalPhone(number,self.config['mutexDirectory'],self.config['developerLedger'])
                        with device.session():state=device.discover_customers(inventory['state'],page_budget=self.config.get('inventoryPageBudget',3))
                        self.ledger.save_inventory(number,state,capture_baseline=True,
                                                   wechat_only=number in getattr(self, 'wechat_only', ()))
                    except Exception as e:
                        if isinstance(e, ReceiveError) and str(e) == DEVICE_DISCONNECTED:
                            raise
                        self.ledger.inventory_failed(number,str(e)if isinstance(e,ReceiveError)else'bootstrap_inventory_transport_error')
                        return
                    if state['phase'] != 'complete':
                        return
            work=self.ledger.work(number,time.time(),include_history=self.bootstrap[number])
            initial_complete = not self.bootstrap[number] or self.ledger.initial_sync_complete(number)
            if not work:
                self.tick_foreground_badge(number)
                return
            if initial_complete and number in self.prefer_badge:
                self.prefer_badge.discard(number)
                if self.tick_foreground_badge(number):
                    return
            # A single fair slice per phone; another phone has its own worker.
            histories=[r for r in work if not r['initialized']]
            resume_lead, slices = self.history_resume.get(number, (None, 0))
            if histories and slices >= 3:
                # Give another ready job a turn, including the final check of
                # an initialized conversation when there is only one draft.
                preferred = next((row for row in work if row['lead'] != resume_lead), histories[0])
                work = [preferred]
                if preferred['initialized']:
                    self.history_resume.pop(number, None)
            elif histories and (self.live_turns.get(number, 0) >= 2 or not work[0]['initialized']):
                preferred = next((row for row in histories if row['lead'] == resume_lead), histories[0])
                work = [preferred]
            row=work[0];lead=row['lead'];state=self.ledger.state(number,lead)
            if initial_complete:
                self.prefer_badge.add(number)
            device=LocalPhone(number,self.config['mutexDirectory'],self.config['developerLedger'])
            if hasattr(device,'set_receive_target'):device.set_receive_target(self.ledger.read_target(number,lead))
            if self.bootstrap[number]and not state['initialized']:
                draft=self.ledger.draft(number,lead)
                with device.session():
                    progress=device.read_history_slice(lead,draft,page_budget=self.config.get('historyPageBudget',3))
                    if progress.get('complete'):
                        device.go_home(after_read=True)
                deferred_error = progress.pop('deferredError', None)
                self.ledger.save_history(number,lead,progress,draft['revision']if draft else 0,state['dirty'])
                if deferred_error:
                    raise ReceiveError(deferred_error)
                count=self.ledger.finish_history(number,lead)if progress.get('complete')else 0
                if progress.get('complete'):
                    self.history_resume.pop(number, None)
                else:
                    self.history_resume[number] = (lead, slices + 1 if lead == resume_lead else 1)
                self.live_turns[number]=0
            else:
                count, _ = self.read_increment(device, number, lead, state)
                self.live_turns[number]=self.live_turns.get(number,0)+1
            trigger = 'initial_history' if row.get('initial_check') or not state['initialized'] else 'foreground_badge_retry'
            self.record_read(number, device, count, trigger)
        except Exception as e:
            code=str(e)if isinstance(e,ReceiveError)else 'chat_receive_transport_error'
            if code == 'chat_non_conversation_entry' and 'lead' in locals() and self.bootstrap[number]:
                self.ledger.mark_system_entry(number, lead, getattr(e,'application_evidence',None))
                return
            if code == DEVICE_DISCONNECTED:
                self.badge_monitor.setdefault(number, {})['state'] = code
                report_receive_failure(number,None,code,'device')
            elif 'lead' in locals():
                report_receive_failure(number,lead,code,'poll',locals().get('device'))
            self.errors[number]={'code':code,'at':time.time()}
            if 'lead' in locals() and code not in DEVICE_BLOCKED:
                self.ledger.fail(number,lead,code)
                if self.history_resume.get(number, (None,))[0] == lead:
                    self.history_resume.pop(number, None)

    def record_read(self, number, device, count, trigger):
        self.last[number] = {'lastSuccess': time.time(), 'newMessages': count,
                             'wakeBefore': getattr(device, 'wake_before', 'unavailable'), 'trigger': trigger}
        self.audit.append(dict(phone=number, **self.last[number]))
        self.audit = self.audit[-100:]
        self.errors.pop(number, None)
        if self.badge_monitor.get(number, {}).get('state') == DEVICE_DISCONNECTED:
            self.badge_monitor.pop(number, None)

    def tick_foreground_badge(self, number):
        seen = self.badge_seen.setdefault(number, {})
        lead = None
        recover = self.config.get('autoRecoverMessageList') is True
        try:
            device = LocalPhone(number, self.config['mutexDirectory'], self.config['developerLedger'])
            with device.device_lock():
                if recover:
                    state, value = device.badge_probe()
                    if state != 'message_list':
                        now = time.monotonic()
                        key = (number, state)
                        restart = state == 'needs_navigation' and value[0] == PACKAGE
                        if restart and self.badge_restart_attempts.get(number, 0) >= 2:
                            self.badge_monitor.setdefault(number, {})['state'] = 'waiting_restart_limit'
                            return
                        if state in ('needs_wake', 'needs_navigation') and now >= self.badge_recovery_at.get(key, 0):
                            # Mark the attempt before the device action, including uncertain delivery.
                            self.badge_recovery_at[key] = now + BADGE_RECOVERY_COOLDOWN
                            try:
                                state = device.restore_badge_page(state, value)
                            except ReceiveError as exc:
                                if restart and str(exc) == 'chat_wecom_restart_failed':
                                    self.badge_restart_attempts[number] = self.badge_restart_attempts.get(number, 0) + 1
                                raise
                            if state == 'restarting_wecom':
                                self.badge_restart_attempts[number] = self.badge_restart_attempts.get(number, 0) + 1
                            self.badge_monitor[number] = {'state': state, 'lastRecovery': time.time()}
                        else:
                            self.badge_monitor.setdefault(number, {})['state'] = state
                        return
                    self.badge_monitor.setdefault(number, {})['state'] = state
                    if self.errors.get(number, {}).get('code') == DEVICE_DISCONNECTED:
                        self.errors.pop(number, None)
                    self.badge_restart_attempts.pop(number, None)
                    hint = value
                else:
                    hint = device.badge_hint()
                    if self.errors.get(number, {}).get('code') == DEVICE_DISCONNECTED:
                        self.errors.pop(number, None)
                        self.badge_monitor.pop(number, None)
                now = time.monotonic()
                stage, sweep_at = self.badge_sweeps.get(number, ('up', 0))
                sweep = self.bootstrap[number] and now >= sweep_at
                if not hint and not sweep:
                    seen.clear()
                    self.badge_hint_checked.pop(number, None)
                    return
                last_hint, retry_at = self.badge_hint_checked.get(number, (None, 0))
                if hint == last_hint and now < retry_at and not sweep:
                    return
                self.badge_hint_checked[number] = (hint, time.monotonic() + 20)
                with device.reader(foreground_list=True):
                    tree = device.tree()
                    rows = visible_badged_rows(tree, wechat_only=number in getattr(self, 'wechat_only', ()))
                    for name in list(seen):
                        if name not in rows:
                            del seen[name]
                    allowed = ({row['lead'] for row in self.ledger.recent_conversations(number)}
                               if self.bootstrap[number] else self.phones[number])
                    for name, (title, signature) in rows.items():
                        if seen.get(name) == signature:
                            continue
                        lead = self.ledger.claim_badge(number, name, allowed)
                        if lead is not None:
                            seen[name] = signature
                            break
                    if lead is None:
                        if self.bootstrap[number]:
                            self.ledger.request_inventory_for_badges(number, rows)
                        if sweep and not device.sweep_badge_viewport(tree, top=stage != 'down'):
                            self.badge_sweeps[number] = {
                                'up': ('down', 0),
                                'down': ('return', 0),
                                'return': ('up', now + BADGE_SWEEP_INTERVAL),
                            }[stage]
                        return
                    state = self.ledger.state(number, lead)
                    device.set_receive_target(self.ledger.read_target(number, lead))
                    messages, at_start = device.read_chat(lead, state['context'], unread_row=(title, signature))
                count = self.ledger.accept(number, lead, messages, at_start=at_start, dirty_version=state['dirty'])
                self.record_read(number, device, count, 'foreground_badge')
                self.badge_hint_checked.pop(number, None)
                return True
        except Exception as exc:
            if lead is not None and isinstance(exc, ReceiveError) and str(exc) == 'chat_non_conversation_entry' and self.bootstrap[number]:
                self.ledger.mark_system_entry(number, lead, getattr(exc,'application_evidence',None))
                return
            code = str(exc) if isinstance(exc, ReceiveError) else 'chat_receive_transport_error'
            if code != DEVICE_DISCONNECTED:
                report_receive_failure(number,lead,code,'badge',locals().get('device'))
            if recover:
                self.badge_monitor.setdefault(number, {})['state'] = 'busy' if code in DEVICE_BUSY else code
            if lead is not None and code not in DEVICE_BLOCKED:
                self.ledger.fail(number, lead, code)
            raise

    def read_increment(self, device, number, lead, state, *, refresh_id=None):
        started = time.perf_counter()
        with device.session():
            ready = time.perf_counter()
            try:messages, at_start = device.read_chat(lead, state['context'])
            except ReceiveError as exc:
                if str(exc)=='chat_non_conversation_entry' and self.bootstrap[number]:
                    self.ledger.mark_system_entry(number,lead,getattr(exc,'application_evidence',None))
                raise
            scanned = time.perf_counter()
        released = time.perf_counter()
        count = self.ledger.accept(
            number, lead, messages, at_start=at_start, dirty_version=state['dirty'], refresh_id=refresh_id,
            complete_initial=bool(state['initialized']),
        )
        return count, {
            'setup_ms': round((ready - started) * 1000, 1),
            'read_ms': round((scanned - ready) * 1000, 1),
            'cleanup_ms': round((released - scanned) * 1000, 1),
        }

    def sync_conversation(self, public_id, after, limit):
        number, lead = self.ledger.conversation_target(public_id, self.phone_locks)
        lock = self.phone_locks[number]
        if not lock.acquire(blocking=False):
            raise ReceiveError('chat_device_busy')
        try:
            state = self.ledger.state(number, lead)
            if not state['initialized']:
                raise ReceiveError('chat_history_not_ready')
            if after is not None and after > self.ledger.latest_occurrence(number, lead):
                raise ReceiveError('chat_cursor_ahead')
            device = LocalPhone(number, self.config['mutexDirectory'], self.config['developerLedger'])
            device.set_receive_target(self.ledger.read_target(number, lead))
            count, timing = self.read_increment(device, number, lead, state)
            page = self.ledger.conversation_messages(number, lead, after, limit)
            return {
                'conversation_id': public_id,
                'status': 'synced',
                'checked_at': self.ledger.state(number, lead)['checked'],
                'new_messages': count,
                'wake_before': getattr(device, 'wake_before', None),
                **page,
                'timing_ms': timing,
            }
        except ReceiveError as exc:
            report_receive_failure(number,lead,str(exc),'sync',locals().get('device'))
            raise
        finally:
            lock.release()

    def cached_conversation(self, public_id, after, limit):
        number, lead = self.ledger.conversation_target(public_id, self.phone_locks)
        page = self.ledger.cached_page(number, lead, after, limit)
        return {'conversation_id': public_id, **page, 'timing_ms': {}}

    def queue_conversation(self, public_id, after, limit):
        number, lead = self.ledger.conversation_target(public_id, self.phone_locks)
        result = self.ledger.queue_refresh(number, lead, after, limit)
        self.wake.set()
        return {'conversation_id': public_id, **result, 'timing_ms': {}}

    def conversation_refresh(self, public_id):
        number, lead = self.ledger.conversation_target(public_id, self.phone_locks)
        refresh = self.ledger.refresh_status(number, lead)
        if refresh is None:
            raise ReceiveError('chat_refresh_not_found')
        return {'conversation_id': public_id, 'refresh': refresh}

    def run_refresh(self, number, job):
        lock = self.phone_locks.get(number)
        if lock is None:
            return
        if not lock.acquire(blocking=False):
            self.ledger.fail_refresh(number, job, 'chat_device_busy', retry=True)
            return
        try:
            lead = job['lead']
            state = self.ledger.state(number, lead)
            device = LocalPhone(number, self.config['mutexDirectory'], self.config['developerLedger'])
            device.set_receive_target(self.ledger.read_target(number, lead))
            self.read_increment(device, number, lead, state, refresh_id=job['id'])
        except ReceiveError as exc:
            code = str(exc)
            if not re.fullmatch(r'[a-z0-9_]{1,100}', code):
                code = 'chat_sync_failed'
            report_receive_failure(number,job['lead'],code,'refresh',locals().get('device'))
            self.ledger.fail_refresh(number, job, code, retry=code in DEVICE_BUSY,
                                     waiting_for_preview=isinstance(exc, PreviewTurnBusy))
        except Exception:
            report_receive_failure(number,job['lead'],'chat_sync_failed','refresh',locals().get('device'))
            self.ledger.fail_refresh(number, job, 'chat_sync_failed')
        finally:
            lock.release()

    def deliver(self):
        opener=urllib.request.build_opener(urllib.request.ProxyHandler({}),NoRedirect())
        deadline = time.monotonic() + 6
        for row in self.ledger.pending(phones=self.phones):
            if self.stop.is_set() or time.monotonic() >= deadline:
                break
            if not self.ledger.deliverable(row['id']):continue
            raw=row['payload'].encode();headers={'Content-Type':'application/json','X-Event-ID':row['id']}
            secret=self.config.get('callbackSecret')
            if secret:headers['X-Chat-Signature']=hmac.new(secret.encode(),raw,hashlib.sha256).hexdigest()
            request=urllib.request.Request(self.config['callback'],data=raw,headers=headers,method='POST')
            success=False
            try:
                with opener.open(request,timeout=2)as response:
                    ack=json.loads(response.read(16384));success=response.status==200 and ack.get('event_id')==row['id']and ack.get('accepted')is True
            except Exception:pass
            self.ledger.delivered(row['id'],success)

    def run(self,*,seconds=None,poll=True):
        started = time.monotonic()
        interval = self.config.get('tickSeconds', 5)
        phones = self.phones
        next_poll = dict.fromkeys(phones, started)
        refresh_streak = dict.fromkeys(phones, 0)
        next_reply = dict.fromkeys(phones, 0)
        reply_streak = dict.fromkeys(phones, 0)
        with concurrent.futures.ThreadPoolExecutor(max_workers=len(phones) + 1) as pool:
            futures = {}
            delivery = None
            while not self.stop.is_set():
                self.wake.clear()
                now = time.monotonic()
                if seconds is not None and now - started >= seconds:
                    break
                for number in phones:
                    if number in futures and not futures[number].done():
                        continue
                    job = self.ledger.next_refresh(number)
                    poll_due = poll and now >= next_poll[number]
                    sender = self.cps_chat if self.cps_chat and self.cps_chat.number == number else (
                        self.reply if number == '200' or getattr(self.reply, 'per_phone', False) else None
                    )
                    if sender is not None and now >= next_reply[number]:
                        reply = sender.next(number) if getattr(sender, 'per_phone', False) else sender.next()
                        next_reply[number] = now + 2
                    else:
                        reply = None
                    if reply is not None and (not getattr(sender, 'per_phone', False)
                            or reply_streak[number] < 2 or not (job or poll_due)):
                        futures[number] = pool.submit(sender.run, reply)
                        reply_streak[number] += 1
                    elif job and (not poll_due or refresh_streak[number] < 2):
                        futures[number] = pool.submit(self.run_refresh, number, job)
                        refresh_streak[number] += 1
                        reply_streak[number] = 0
                    elif poll_due:
                        futures[number] = pool.submit(self.tick, number)
                        next_poll[number] = now + interval
                        refresh_streak[number] = 0
                        reply_streak[number] = 0
                    else:
                        continue
                    futures[number].add_done_callback(lambda _: self.wake.set())
                if (delivery is None or delivery.done()) and self.ledger.has_due_events(phones=phones):
                    delivery = pool.submit(self.deliver)
                    delivery.add_done_callback(lambda _: self.wake.set())
                self.wake.wait(interval)

    def summary(self):return dict(self.ledger.summary(),bootstrap=self.ledger.bootstrap_summary(),phones=self.last,errors=self.errors,audit=self.audit,automaticTrigger='foreground_badge',badgeMonitor=self.badge_monitor)


if __name__=='__main__':
    import contextlib
    import sys
    from query import serve_queries

    p=argparse.ArgumentParser();p.add_argument('--config',required=True);p.add_argument('--seconds',type=int)
    p.add_argument('--query-port',type=int,help='Enable the loopback sync API; 0 selects a free port')
    p.add_argument('--query-only',action='store_true',help='Disable phone polling while testing manual sync')
    args=p.parse_args()
    if args.query_only and args.query_port is None:p.error('--query-only requires --query-port')
    os.umask(0o077);config=json.loads(Path(args.config).read_text())
    owner=Path(config['ledger']+'.owner').open('a');fcntl.flock(owner,fcntl.LOCK_EX|fcntl.LOCK_NB)
    pilot=Pilot(config)
    server = serve_queries(pilot, config.get('queryToken'), args.query_port) if args.query_port is not None else contextlib.nullcontext()
    with server as address:
        if address:print(f'chat sync listening on {address[0]}:{address[1]}',file=sys.stderr,flush=True)
        try:pilot.run(seconds=args.seconds,poll=not args.query_only)
        except KeyboardInterrupt:pilot.stop.set()
    print(json.dumps(pilot.summary(),ensure_ascii=False))
