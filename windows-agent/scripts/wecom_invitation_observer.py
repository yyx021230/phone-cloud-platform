"""Prearmed, bounded, read-only acknowledgement capture for one send claim.

No connection, process, UI input, file or retry entry point. The caller supplies
an independently bounded reader on its existing exclusive device lease.
"""
import hashlib
import json
import re
import threading
import time

PACKAGE = 'com.tencent.wework'
PROOF = 'wecom_prearmed_ack_v1'
ACKS = frozenset(('已发送', '已发送好友申请', '好友申请已发送', '已成功发送好友申请',
                  '添加申请已发送', '申请已发送', '邀请已发送', '已发送添加邀请'))
TOAST = re.compile(r'TextToastRecord\{([a-f0-9]+) (\d+):com\.tencent\.wework/u(\d+)a\d+'
                   r'(?: isSystemToast=false)? token=([^\r\n]+?) text=([^\r\n]+) duration=[01]\}')
FIELDS = frozenset(('version', 'taskId', 'androidUser', 'operationFingerprint', 'source',
                    'noticeSha256', 'observedAfterClickMs', 'prearmed', 'samples'))


def digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                    separators=(',', ':')).encode('utf8')).hexdigest()


def valid_evidence(value, task_id=None, android_user=None, operation=None):
    return (isinstance(value, dict) and set(value) == FIELDS
            and type(value['version']) is int and value['version'] == 1
            and isinstance(value['taskId'], str) and re.fullmatch(r'[A-Za-z0-9_-]{1,100}', value['taskId']) is not None
            and type(value['androidUser']) is int and 0 <= value['androidUser'] <= 99999
            and all(isinstance(value[k], str) and re.fullmatch(r'[a-f0-9]{64}', value[k]) is not None
                    for k in ('operationFingerprint', 'noticeSha256'))
            and value['source'] in ('android_toast_queue', 'native_toast', 'native_dialog')
            and type(value['observedAfterClickMs']) is int and 0 <= value['observedAfterClickMs'] <= 12000
            and value['prearmed'] is True
            and type(value['samples']) is int and value['samples'] == (2 if value['source'] == 'native_dialog' else 1)
            and (task_id is None or value['taskId'] == task_id)
            and (android_user is None or value['androidUser'] == android_user)
            and (operation is None or value['operationFingerprint'] == operation))


def notices(sample, user):
    if (not isinstance(sample, dict) or sample.get('package') != PACKAGE
            or type(sample.get('androidUser')) is not int or sample['androidUser'] != user):
        raise RuntimeError('invitation_observer_foreground_changed')
    result = {}
    for line in sample.get('toasts', '').splitlines():
        m = TOAST.fullmatch(line.strip())
        if m and int(m[3]) == user and m[5] in ACKS:
            result[digest(['toast', m[1], m[4]])] = 'android_toast_queue'
    # Read only known native roles. Customer names and arbitrary text matches
    # cannot prove success. A custom in-app banner without these roles remains
    # unconfirmed; no inference from returning to a profile or losing a button.
    tree = sample.get('hierarchy')
    if tree is None:
        return result
    nodes, pending = [], [tree]
    while pending:
        node = pending.pop()
        if not isinstance(node, dict) or len(nodes) + len(pending) > 20000:
            raise RuntimeError('invitation_observer_tree_unproven')
        attrs = node.get('payload', node.get('attrs', {}))
        if not isinstance(attrs, dict):
            raise RuntimeError('invitation_observer_tree_unproven')
        nodes.append(attrs)
        pending.extend(node.get('children', []))
    messages = [n for n in nodes if n.get('visible') is True and n.get('type') == 'android.widget.TextView'
                and n.get('package', PACKAGE) == PACKAGE
                and n.get('name') == 'android:id/message' and n.get('text') in ACKS]
    buttons = [n for n in nodes if n.get('visible') is True and n.get('name') == 'android:id/button1'
               and n.get('package', PACKAGE) == PACKAGE and n.get('text') in ('确定', '知道了')]
    if len(messages) == len(buttons) == 1:
        result[digest(['dialog', messages[0]['text'], buttons[0]['text']])] = 'native_dialog'
    # An explicit Toast root must also expose its owning package; generic
    # TextViews or an unlabelled overlay are deliberately insufficient.
    toast_roots = [n for n in nodes if n.get('visible') is True and n.get('type') == 'android.widget.Toast'
                   and n.get('package') == PACKAGE and n.get('text') in ACKS]
    if len(toast_roots) == 1:
        result[digest(['native-toast', toast_roots[0]['text']])] = 'native_toast'
    return result


class InvitationObserver:
    def __init__(self, read, *, task_id, android_user, operation, interval=.15,
                 duration=12, read_seconds=1.5, clock=time.monotonic):
        if not callable(read) or not .005 <= interval <= 1 or not 0 < duration <= 12 or not 0 < read_seconds <= 2:
            raise ValueError('invalid_invitation_observer')
        self.read, self.clock = read, clock
        self.interval, self.duration, self.read_seconds = interval, duration, read_seconds
        self.context = dict(version=1, taskId=task_id, androidUser=android_user,
                            operationFingerprint=operation, prearmed=True)
        probe = dict(self.context, source='android_toast_queue', noticeSha256='0'*64,
                     observedAfterClickMs=0, samples=1)
        if not valid_evidence(probe):
            raise ValueError('invalid_invitation_observer_context')
        self.stop, self.clicked, self.done = threading.Event(), threading.Event(), threading.Event()
        self.lock, self.worker = threading.Lock(), None
        self.click_at, self.evidence, self.error = None, None, ''

    def arm(self):
        if self.worker is not None:
            raise RuntimeError('invitation_observer_reused')
        self.old = set(notices(self.read(self.clock()+self.read_seconds), self.context['androidUser']))
        worker = threading.Thread(target=self._watch, name='wecom-invitation-observer', daemon=True)
        worker.start()
        self.worker = worker
        return self

    def mark_click(self):
        with self.lock:
            if self.worker is None or self.click_at is not None or self.stop.is_set():
                raise RuntimeError('invitation_observer_not_armed')
            self.click_at = self.clock()
            self.clicked.set()

    def _watch(self):
        # No sample can start before the action marker. The baseline was read
        # before claiming; stale tokens cannot become a new acknowledgement.
        while not self.clicked.wait(.02):
            if self.stop.is_set():
                return
        previous = None
        try:
            for _ in range(80):
                if self.stop.is_set() or self.clock()-self.click_at >= self.duration:
                    break
                current = notices(self.read(min(self.click_at+self.duration, self.clock()+self.read_seconds)),
                                  self.context['androidUser'])
                found = [(key, source) for key, source in current.items() if key not in self.old
                         and (source != 'native_dialog' or previous == key)]
                if len(found) == 1:
                    key, source = found[0]
                    at = round((self.clock()-self.click_at)*1000)
                    value = dict(self.context, source=source, noticeSha256=key,
                                 observedAfterClickMs=at, samples=2 if source == 'native_dialog' else 1)
                    if valid_evidence(value):
                        self.evidence = value
                    break
                previous = next(iter(current)) if len(current) == 1 else None
                if self.stop.wait(self.interval):
                    break
        except Exception:
            self.error = 'invitation_observation_unconfirmed'
        finally:
            self.done.set()

    def finish(self, seconds=6):
        if self.click_at is not None:
            self.done.wait(max(0, min(seconds, self.duration-(self.clock()-self.click_at))))
        return dict(self.evidence) if self.evidence else None

    def close(self):
        self.stop.set()
        if self.worker is not None:
            self.worker.join(self.read_seconds+.5)
            return not self.worker.is_alive()
        return True


class ParallelInvitationObserver:
    """At most two independent readers: a busy hierarchy must not hide a toast."""
    def __init__(self, readers, **context):
        if not 1 <= len(readers) <= 2:
            raise ValueError('invalid_invitation_readers')
        self.readers = [InvitationObserver(read, **context) for read in readers]
        self.armed = []

    def arm(self):
        if self.armed:
            raise RuntimeError('invitation_observer_reused')
        try:
            for reader in self.readers:
                reader.arm()
                self.armed.append(reader)
        except Exception:
            self.close()
            raise
        return self

    def mark_click(self):
        if (len(self.armed) != len(self.readers) or any(r.click_at is not None or r.stop.is_set() for r in self.armed)):
            raise RuntimeError('invitation_observer_not_armed')
        for reader in self.armed:
            reader.mark_click()

    def finish(self, seconds=6):
        until = time.monotonic()+max(0,min(seconds,6))
        while True:
            evidence = [r.finish(0) for r in self.armed]
            found = next((value for value in evidence if value is not None), None)
            if found is not None or not self.armed or all(r.done.is_set() for r in self.armed):
                return found
            if time.monotonic() >= until:
                return None
            time.sleep(.01)

    def close(self):
        for reader in self.readers:
            reader.stop.set()
        return all([reader.close() for reader in self.readers])
