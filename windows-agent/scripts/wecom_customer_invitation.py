"""Explicit single invitation attempt after the audited search/remark traversal.

No CLI or connection entry point. Caller supplies the live leased driver and a
one-use durable claim; unknown send outcomes are never replayed.
"""
import hashlib
import json
import os
import re
import time
from pathlib import Path
import wecom_invite_preview as w


INVITATION_ACKS = frozenset(('已发送好友申请', '好友申请已发送', '已成功发送好友申请',
                            '添加申请已发送', '申请已发送', '邀请已发送', '已发送添加邀请'))
NATIVE_RATE_LIMIT = '添加好友过于频繁，当前功能暂时被限制'
TEXT_TOAST = re.compile(
    r'TextToastRecord\{([a-f0-9]+) token=([^\r\n]+?) '
    r'packageName=com\.tencent\.wework text=([^\r\n]+) duration=[01]\}'
)


def application_toasts(dump):
    """Identifiers of explicit WeCom success notices from Android's toast queue."""
    matches = set()
    for line in dump.splitlines():
        match = TEXT_TOAST.fullmatch(line.strip())
        if match and match[3] in INVITATION_ACKS:
            matches.add((match[1], match[2]))
    return matches


def claim_local(directory, config):
    # Fixed Agent-owned directory, not a request field. Keep a recipient fence
    # across task IDs and restarts without storing phones, remarks or credentials.
    key = hashlib.sha256(json.dumps([config['serial'], config['androidUser'], config['phoneNumber']],
                                  separators=(',', ':')).encode('utf8')).hexdigest()
    root = Path(directory)
    root.mkdir(parents=True, exist_ok=True)
    try:
        with (root / (key + '.json')).open('x', encoding='utf8') as stream:
            json.dump({'taskId': config['taskId'], 'state': 'claimed_or_unknown'}, stream)
            stream.flush()
            os.fsync(stream.fileno())
    except FileExistsError:
        raise w.StopPreview('invitation_local_claim_exists_no_retry')
    # On platforms supporting directory fsync, persist the directory entry too.
    if os.name != 'nt':
        fd = os.open(str(root), os.O_RDONLY)
        try: os.fsync(fd)
        finally: os.close(fd)


class InvitationDriverMixin:
    def send_invitation(self, expected, check_budget, before_click=None):
        fresh = self.snapshot()
        w.guard(fresh)
        if fresh != expected:
            raise w.StopPreview('invitation_page_changed')
        node = w.unique(fresh.matching(lambda n: n.labeled(w.SEND)))
        query = self.poco(type=node.kind, text=node.text) if node.text else self.poco(type=node.kind, contentDescription=node.desc)
        if len(query) == 0:
            raise w.StopPreview('invitation_element_missing')
        item = w.unique(list(query))
        if (item.attr('visible') is not True or item.attr('enabled') is not True
                or (item.attr('text') or '') != node.text or (item.attr('name') or '') != node.name
                or (item.attr('contentDescription') or '') != node.desc
                or tuple(item.get_position()) != node.position or tuple(item.get_size()) != node.size):
            raise w.StopPreview('invitation_element_changed')
        self._guard_host()
        check_budget()
        if before_click is not None:
            before_click()
        item.click()  # Exactly one call; a timeout may already have sent.


def application_ack(screen):
    """Closed, read-only native dialog proof; never infer from page navigation."""
    if screen.package != w.PACKAGE:return False
    messages=[n for n in screen.nodes if n.visible and n.kind=='android.widget.TextView' and n.name=='android:id/message']
    buttons=[n for n in screen.nodes if n.visible and n.name=='android:id/button1' and n.text in ('确定','知道了')]
    return len(messages)==len(buttons)==1 and messages[0].text in ('已发送好友申请','好友申请已发送','已成功发送好友申请')


def _post_send_snapshot(driver):
    # Bypass the production adapter's wake/unlock wrapper. The inherited base
    # reader checks foreground and reads Poco; it cannot perform any UI input.
    # No paired host-file update or Agent reload is needed for this leaf patch.
    reader = getattr(driver, 'snapshot_after_send', None)
    if callable(reader):
        return reader()
    if isinstance(driver, w.PocoPreviewDriver):
        return w.PocoPreviewDriver.snapshot(driver)
    return driver.snapshot()


def _read_timeout(error):
    return (isinstance(error, TimeoutError) or isinstance(error, w.StopPreview)
            and str(error) == 'wecom_rpc_delivery_unknown_no_replay')


def _native_rate_limit_dialog(screen):
    if screen.package != w.PACKAGE:
        return False
    namespace = w.PACKAGE + ':id/'
    messages = [n for n in screen.nodes if n.visible and n.kind == 'android.widget.TextView'
                and (n.name.startswith(namespace) or n.name == 'android:id/message') and n.text == NATIVE_RATE_LIMIT]
    if len(messages) != 1:
        return False
    message = messages[0]
    x, y = message.position
    width, height = message.size
    if not (.40 <= x <= .60 and .36 <= y <= .60 and .44 <= width <= .82 and .022 <= height <= .12):
        return False
    # The 200 dialog has a centered message and two adjacent native actions.
    # Accept new resource IDs for that layout, not the same text in a list or profile.
    actions = screen.matching(lambda n:
        (n.name.startswith(namespace) or n.name in ('android:id/button1', 'android:id/button2', 'android:id/button3'))
        and n.kind in ('android.widget.Button', 'android.widget.TextView')
        and bool(n.text or n.desc) and .12 <= n.size[0] <= .34 and .025 <= n.size[1] <= .095
        and .24 <= n.position[0] <= .86 and .045 <= n.position[1] - y <= .16)
    return len(actions) == 2 and (
        .16 <= abs(actions[0].position[0] - actions[1].position[0]) <= .44
        and abs(actions[0].position[1] - actions[1].position[1]) <= .02
        and abs(actions[0].size[0] - actions[1].size[0]) <= .07
        and abs(actions[0].size[1] - actions[1].size[1]) <= .025)


def _guard_post_send(driver, page, check_budget, *, click_issued, until):
    w.guard(page)
    if not click_issued or not _native_rate_limit_dialog(page):
        return
    driver._guard_host(); check_budget()
    if time.monotonic() < until:
        fresh = _post_send_snapshot(driver)
        driver._guard_host(); check_budget()
        if time.monotonic() < until:
            w.guard(fresh)
            if fresh == page:
                raise w.StopPreview('wecom_add_friend_too_frequent')
    # A partial observation must not be overridden by navigation-based success.
    raise w.StopPreview('invitation_click_issued_delivery_unknown')


def _await_send_confirmation(driver, first, check_budget, phone, context, *, click_issued, until):
    """Resample only; never re-enter claim, click, navigation or remark editing."""
    if click_issued is not True:
        return {}
    from wecom_send_return import confirmation
    page, prior_ack, read_failures = first, None, 0
    for _ in range(48):
        driver._guard_host(); check_budget()
        if time.monotonic() >= until:
            break
        if page is None:
            try:
                page = _post_send_snapshot(driver)
                read_failures = 0
            except Exception as error:
                # Only a known read-only timeout may be sampled again. An
                # uncertain input is NEVER called a second time.
                if not _read_timeout(error) or read_failures >= 2:
                    raise
                read_failures += 1
                page, prior_ack = None, None
        if page is not None:
            _guard_post_send(driver, page, check_budget, click_issued=True, until=until)
            driver._guard_host(); check_budget()
            if time.monotonic() >= until:
                break
            returned = confirmation(page, phone, context, click_issued=True)
            if returned:
                return returned
            for node in page.nodes:
                if not node.visible:
                    continue
                number = re.fullmatch(r'(?:电话)?(1[3-9]\d{9})', re.sub(r'[\s-]', '', node.text))
                if number and number[1] != phone and w.profile_matches(page, number[1]):
                    raise w.StopPreview('profile_phone_mismatch')
            if application_ack(page) and prior_ack == page:
                return dict(invitationRequestConfirmed=True,
                            invitationRequestProof='wecom_system_dialog_v1')
            prior_ack = page if application_ack(page) else None
        remaining = until - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(.25, remaining))
        page = None
    return {}


def send_once(driver, prepared, claim, check_budget, observe_application_ack=False,
              read_toasts=None, observer=None, expected_phone=None, return_context=None):
    if (prepared.get('status') != 'ready_before_send' or prepared.get('remarkPrepared') is not True
            or prepared.get('remarkSaveStatus') not in ('confirmed', 'not_needed')):
        return prepared
    use_return=expected_phone is not None or return_context is not None
    if use_return:
        from wecom_send_return import valid_context
        try:w.validate_request({'phoneNumber':expected_phone})
        except w.StopPreview:return dict(prepared,status='blocked',code='invitation_return_context_invalid',invitationSent=False,sendStatus='not_attempted')
        if not valid_context(return_context):return dict(prepared,status='blocked',code='invitation_return_context_invalid',invitationSent=False,sendStatus='not_attempted')
    if (observe_application_ack or observer is not None or use_return) and prepared.get('remarkPhoneSet') is not True:
        return dict(prepared,status='blocked',code='remark_phone_not_verified',invitationSent=False,sendStatus='not_attempted')
    result = dict(prepared, sendStatus='not_attempted')
    claimed = False
    try:
        check_budget()
        page = driver.snapshot(); w.guard(page)
        if _native_rate_limit_dialog(page) or (observe_application_ack and application_ack(page)):
            raise w.StopPreview('invitation_result_already_present')
        w.unique(page.matching(lambda n: n.labeled(w.SEND)))
        if driver.snapshot() != page:
            raise w.StopPreview('invitation_page_unstable')
        if observer is not None:
            try:
                driver._guard_host();check_budget()
                observer.arm()
            except Exception as error:
                raise w.StopPreview('invitation_observer_not_ready_no_send') from error
        prior_toasts = application_toasts(read_toasts()) if read_toasts else set()
        # Mark unknown BEFORE awaiting the cloud. A failed acknowledgement can
        # already have persisted the claim. Never automatically try it again.
        claimed = True
        if claim() is not True:
            raise w.StopPreview('invitation_claim_unconfirmed_no_retry')
        check_budget()
        if observer is not None or use_return:
            # Mark exactly one input. The return-page rule needs no popup reader;
            # a supplied legacy reader may still observe while the RPC waits.
            click_error = None
            click_issued = False
            def marker():
                nonlocal click_issued
                if observer is not None:observer.mark_click()
                click_issued=True
            try:
                driver.send_invitation(page, check_budget, before_click=marker)
            except Exception as error:
                # Entry to item.click() precedes the adapter's validation. An
                # explicitly unattempted tap cannot corroborate a return page.
                if isinstance(error, w.StopPreview) and getattr(error, 'tap_not_attempted', False) is True:
                    raise
                click_error = error
            evidence = observer.finish() if observer is not None else None
            confirmation_until = time.monotonic() + 12
            driver._guard_host();check_budget()
            from wecom_invitation_observer import valid_evidence, PROOF
            # Preserve the existing login/limit guard. A captured success notice
            # cannot override a subsequently observed, explicit rejection. This
            # read never repeats the input; an unreadable post-click RPC alone
            # does not erase an already captured application acknowledgement.
            after = None
            try:
                after = _post_send_snapshot(driver)
            except w.StopPreview as error:
                if str(error) != 'wecom_rpc_delivery_unknown_no_replay' or not (
                        valid_evidence(evidence) or use_return and click_issued):
                    raise
            except Exception as error:
                if not valid_evidence(evidence) and not (use_return and click_issued and _read_timeout(error)):
                    raise
            if after is not None:
                _guard_post_send(driver, after, check_budget, click_issued=click_issued, until=confirmation_until)
            returned={}
            if use_return and after is not None and time.monotonic() < confirmation_until:
                driver._guard_host();check_budget()
                from wecom_send_return import confirmation
                if time.monotonic() < confirmation_until:
                    returned=confirmation(after,expected_phone,return_context,click_issued=click_issued)
            if use_return and not returned and not valid_evidence(evidence) and click_issued:
                returned = _await_send_confirmation(driver, after, check_budget,
                    expected_phone, return_context, click_issued=click_issued,
                    until=confirmation_until)
            if returned:
                code = ('invitation_request_confirmed_by_return'
                        if returned.get('invitationRequestProof') == 'wecom_send_return_v1'
                        else 'invitation_request_acknowledged')
                result.update(status='send_attempted',code=code,**returned)
            elif valid_evidence(evidence):
                result.update(status='send_attempted', code='invitation_request_acknowledged',
                              invitationRequestConfirmed=True, invitationRequestProof=PROOF,
                              invitationRequestEvidence=evidence)
            elif click_error is not None:
                raise click_error
            else:
                result.update(status='send_attempted', code='invitation_click_issued_delivery_unknown')
                if not use_return and after is not None and application_ack(after):
                    driver._guard_host();check_budget();second=driver.snapshot();w.guard(second)
                    if second == after and application_ack(second):
                        result.update(invitationRequestConfirmed=True,invitationRequestProof='wecom_system_dialog_v1')
            result.update(invitationSent=None, sendStatus='unknown')
            return result
        driver.send_invitation(page, check_budget)
        # Native click completion proves an attempt, not recipient delivery.
        result.update(status='send_attempted', code='invitation_click_issued_delivery_unknown')
        if observe_application_ack:
            # Two fresh exact frames and a live original lease. No second tap,
            # no retry of a timed out RPC and no changed overall deadline.
            until = time.monotonic() + 6 if read_toasts else None
            while True:
                driver._guard_host();check_budget()
                toast_proof = bool(read_toasts and application_toasts(read_toasts()) - prior_toasts)
                after=driver.snapshot();w.guard(after)
                if application_ack(after):
                    driver._guard_host();check_budget();second=driver.snapshot();w.guard(second)
                    if second==after and application_ack(second):
                        result.update(invitationRequestConfirmed=True,invitationRequestProof='wecom_system_dialog_v1')
                        break
                if toast_proof:
                    result.update(invitationRequestConfirmed=True,invitationRequestProof='wecom_system_toast_v1')
                    break
                if until is None or time.monotonic() >= until:
                    break
                time.sleep(.2)
    except w.StopPreview as error:
        result.update(status='blocked', code=str(error))
        if str(error)=='wecom_add_friend_too_frequent':
            result.update(addFriendLimitConfirmed=True,addFriendLimitProof='wecom_system_dialog_v1')
    except Exception:
        result.update(status='blocked', code='invitation_outcome_unknown_no_retry')
    finally:
        if observer is not None and not observer.close():
            # A reader must be joined before the original task releases its
            # lease/Poco resources. Never accept evidence from a lingering reader.
            for key in ('invitationRequestConfirmed', 'invitationRequestProof', 'invitationRequestEvidence'):
                result.pop(key, None)
            result.update(status='blocked', code='invitation_observer_close_unconfirmed')
    result.update(invitationSent=None if claimed else False, sendStatus='unknown' if claimed else 'not_attempted')
    return result
