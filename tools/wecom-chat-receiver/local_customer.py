"""Local add-customer preview and verified handoff under the chat device lock."""
import argparse
import json
import os
import re
import sys
import time
import xml.etree.ElementTree as ET
from pathlib import Path

import wecom_invite_preview as preview
from bootstrap import BootstrapLedger
from phone import LocalPhone, MESSAGE_ACTIVITY, NATIVE_SNAPSHOT_TARGETS, PACKAGE, flatten, is_home, native_xml_tree
from receiver import ReceiveError, remark_id


PREVIEW_CLEANUP_MARKER = 'preview cleanup pending\n'
SHORTCUT_QUERY = "dumpsys window | sed -n '/mCurrentFocus=/p; /Window #[0-9]* Window{.*PopupWindow:/,+18p'"
PHONE_SEARCH_ACTIVITY = (PACKAGE, '.friends.controller.WechatFriendAddSearchActivity')
WECHAT_PROFILE_ACTIVITY = (PACKAGE, '.contact.controller.WechatContactInfoActivity')


def owned_shortcut_window(raw):
    focuses = [line.strip().removeprefix('mCurrentFocus=') for line in raw.splitlines()
               if line.strip().startswith('mCurrentFocus=') and line.strip() != 'mCurrentFocus=null']
    if len(focuses) != 1:
        return None
    match = re.fullmatch(r'Window\{com\.tencent\.wework: parentWindow@([0-9a-f]+): [0-9a-f]+ u0 '
                         r'PopupWindow:[0-9a-f]+ type=1000\}', focuses[0])
    if not match:
        return None
    parent = f'mParentWindow=Window{{{match[1]} u0 {PACKAGE}/{PACKAGE}{MESSAGE_ACTIVITY[1]} type=1}}'
    windows = re.split(r'(?m)^\s*Window #\d+ ', raw)[1:]
    for window in windows:
        if (window.startswith(focuses[0] + ':\n')
                and re.search(r'(?m)^\s*mDisplayId=0 ', window)
                and re.search(r'(?m)^\s*mOwnerUid=\d+ showForAllUsers=false package=com\.tencent\.wework ', window)
                and any(line.strip().startswith(parent + ' ') for line in window.splitlines())):
            return focuses[0]
    return None


def require_focused_phone_input(raw, field):
    start = raw.find('<hierarchy ')
    end = raw.find('</hierarchy>', start)
    if start < 0 or end < 0:
        raise ReceiveError('chat_native_hierarchy_unavailable')
    tree = ET.fromstring(raw[start:end + len('</hierarchy>')])
    focused = [item for item in tree.iter('node') if item.get('focused') == 'true'
               and item.get('package') == PACKAGE
               and (item.get('class') == 'android.widget.EditText'
                    or (item.get('class') == 'android.widget.SearchView'
                        and item.get('resource-id') == preview.OBSERVED_PHONE_SEARCH_VIEW))]
    if len(focused) != 1:
        raise preview.StopPreview('search_input_focus_unconfirmed')
    editor = focused[0]
    if (editor.get('class') != field.kind or editor.get('resource-id') != field.name
            or editor.get('enabled') != 'true' or editor.get('password') != 'false'
            or editor.get('text') not in ('', '手机号')):
        raise preview.StopPreview('search_input_focus_unconfirmed')


class NativePreview:
    def __init__(self, phone):
        self.phone = phone
        self.shortcut_expected = False
        self.awaiting_search_profile = False

    def foreground_window(self, activity):
        if not self.shortcut_expected or activity != MESSAGE_ACTIVITY or self.phone.monitor_focus() == activity:
            self.phone.monitor_context(activity)
            return None
        if (self.phone.monitor_power()[0] != 'Awake' or self.phone.monitor_keyguard() != 'nonsecure_clear'
                or self.phone.resumed_activity() != MESSAGE_ACTIVITY):
            raise ReceiveError('chat_badge_context_changed')
        window = owned_shortcut_window(self.phone.shell(SHORTCUT_QUERY))
        if not window:
            raise ReceiveError('chat_badge_context_changed')
        self.phone.guard()
        return window

    def snapshot(self):
        try:
            return self.capture()
        except ReceiveError as exc:
            if (not self.awaiting_search_profile or str(exc) != 'chat_badge_context_changed'
                    or self.phone.resumed_activity() != WECHAT_PROFILE_ACTIVITY):
                raise
            # The search action already ran. Collect one fresh profile if the
            # result transition completed during the previous observation.
            self.phone.monitor_context(WECHAT_PROFILE_ACTIVITY)
            self.awaiting_search_profile = False
            return self.capture()

    def capture(self):
        activity = self.phone.resumed_activity()
        if activity[0] != PACKAGE:
            raise preview.StopPreview('wrong_foreground_app')
        if activity != MESSAGE_ACTIVITY:
            self.shortcut_expected = False
        window = self.foreground_window(activity)
        if window:
            build = self.phone.wecom_build()
            tree = native_xml_tree(self.phone.native_snapshot(), self.phone.screen_size(), build=build)
            if self.phone.wecom_build() != build:
                raise ReceiveError('chat_wecom_build_changed')
        else:
            tree = self.phone.tree()
        nodes = tuple(preview.Node(p['type'], p['text'], p['name'],
                                   native_label(p, activity),
                                   p['enabled'], True, tuple(p['pos']), tuple(p['size']))
                      for p in flatten(tree) if p['type'] in preview.NODE_TYPES)
        screen = preview.Screen(PACKAGE, nodes)
        if (self.foreground_window(activity) != window or window and not preview.is_menu(screen)):
            raise ReceiveError('chat_badge_context_changed')
        self.activity, self.window = activity, window
        if activity == WECHAT_PROFILE_ACTIVITY:
            self.awaiting_search_profile = False
        return screen

    def tap(self, node, check_budget):
        x, y = node.position
        w, h = node.size
        if not (0 <= x-w/2 < x+w/2 <= 1 and 0 <= y-h/2 < y+h/2 <= 1):
            raise preview.StopPreview('preview_target_outside_screen')
        if self.foreground_window(self.activity) != self.window:
            raise ReceiveError('chat_badge_context_changed')
        check_budget()
        width, height = self.phone.screen_size()
        self.phone.guard()
        check_budget()
        self.phone.shell(f'input tap {round(x*width)} {round(y*height)}')

    def apply(self, action, expected, customer_phone, check_budget):
        fresh = self.snapshot()
        if fresh != expected:
            raise preview.StopPreview('page_changed_before_action')
        node = preview.resolve_action(action, fresh, customer_phone)
        self.tap(node, check_budget)
        if action == 'open_menu':
            self.shortcut_expected = True
        if action == 'search':
            self.awaiting_search_profile = True
        if action == 'enter_phone':
            # The workflow allows only a validated phone number and requires
            # exact readback. Verify the focused input before its single write.
            time.sleep(.25)
            self.phone.monitor_context(PHONE_SEARCH_ACTIVITY)
            fresh = self.snapshot()
            field = preview.resolve_action(action, fresh, customer_phone)
            if field.name != node.name or field.kind != node.kind:
                raise preview.StopPreview('search_input_not_empty')
            require_focused_phone_input(self.phone.native_snapshot(), field)
            self.phone.monitor_context(PHONE_SEARCH_ACTIVITY)
            check_budget()
            self.phone.shell('input text ' + customer_phone)

    def return_home(self):
        activity = self.phone.resumed_activity()
        if self.foreground_window(activity):
            self.snapshot()  # Prove the shortcut contents as well as the owner before dismissing it.
            if not self.window or self.foreground_window(self.activity) != self.window:
                raise ReceiveError('chat_badge_context_changed')
            self.phone.shell('input keyevent 4')
            time.sleep(.4)
        self.phone.monitor_context(self.phone.resumed_activity())
        self.phone.go_home(after_read=True)
        self.phone.monitor_context(MESSAGE_ACTIVITY)
        require_message_home(self.phone)

    def open_confirmed_contact(self, customer_phone, lead):
        screen = self.snapshot()
        if not preview.profile_matches(screen, customer_phone) or screen.has(preview.SEND):
            raise ReceiveError('chat_handoff_contact_unconfirmed')
        node = preview.unique(screen.matching(lambda item: item.labeled('发消息')))
        if self.snapshot() != screen:
            raise ReceiveError('chat_handoff_contact_changed')
        self.tap(node, self.phone.guard)
        time.sleep(.6)
        # This opens the verified customer's conversation. It does not touch a
        # composer. The numeric title is checked on that very conversation.
        if (not self.phone.wait_for_chat(lead)
                or self.phone.resumed_activity()[1] != '.msg.controller.ExternalWechatUserMessageListActivity'):
            raise ReceiveError('chat_handoff_title_unconfirmed')


def native_label(payload, activity):
    # 203 build 84802 describes the same shortcut button previously exposed
    # by Poco as an unlabeled o70. Preserve the search button and unknown
    # shortcut labels; only normalize this observed accessibility description.
    if (activity == MESSAGE_ACTIVITY and payload['name'] == PACKAGE + ':id/o70'
            and payload['type'] == 'android.widget.TextView' and payload['touchable']
            and payload['desc'] == '快捷操作，有新提醒，按钮'):
        return ''
    return payload['desc']


def verify_preview_cleanup(phone):
    """Release a stopped preview only after two read-only home observations."""
    with phone.device_lock(preview_wait=0, inspect_preview_cleanup=True):
        if not phone.preview_fence.exists():
            return False
        if phone.preview_fence.read_text() != PREVIEW_CLEANUP_MARKER:
            raise ReceiveError('chat_preview_cleanup_marker_unknown')
        with phone.reader(foreground_list=True):
            for _ in range(2):
                phone.monitor_context(MESSAGE_ACTIVITY)
                require_message_home(phone)
        phone.preview_fence.unlink()
        return True


def require_message_home(phone):
    nodes = flatten(phone.tree())
    # The main list can remain visible behind the add-customer menu.
    if not is_home(nodes) or any(
            p.get('text') in ('发起群聊','添加客户','加微信') and p['pos'][0] > .7
            for p in nodes):
        raise ReceiveError('chat_reader_cleanup_unconfirmed')


def local_preview(config, ledger, number, customer_phone, lead, *, wait_seconds=125):
    if (number not in config['developmentDeviceAllowlist'] or number not in NATIVE_SNAPSHOT_TARGETS
            or not remark_id(lead)):
        raise ReceiveError('chat_handoff_binding_invalid')
    preview.validate_request({'phoneNumber': customer_phone, 'mode': 'preview'})
    account = config['accounts'][number]
    if ledger.cursor(number).get('account') != account:
        raise ReceiveError('chat_account_binding_changed')
    phone = LocalPhone(number, config['mutexDirectory'], config['developerLedger'])
    with phone.device_lock(preview_wait=wait_seconds):
        if phone.badge_probe()[0] != 'message_list':
            raise ReceiveError('chat_handoff_waiting_message_list')
        confirmed = False
        with phone.reader(foreground_list=True):
            with phone.preview_fence.open('x') as marker:
                marker.write(PREVIEW_CLEANUP_MARKER)
                marker.flush()
                os.fsync(marker.fileno())
            driver = NativePreview(phone)
            try:
                result = preview.run_preview(driver, {'phoneNumber': customer_phone, 'mode': 'preview'},
                                             timeout=80)
                if result['code'] == 'already_contact':
                    driver.open_confirmed_contact(customer_phone, lead)
                    confirmed = True
            finally:
                driver.return_home()
        phone.preview_fence.unlink()
        # Commit the handoff while the same phone lease is still held.
        if confirmed:
            result['handoff'] = ledger.record_confirmed_customer(number, account, lead)
        return result


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--config', required=True, type=Path)
    parser.add_argument('--device', required=True)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--lead')
    mode.add_argument('--verify-cleanup', action='store_true')
    args = parser.parse_args()
    os.umask(0o077)
    config = json.loads(args.config.read_text())
    if args.verify_cleanup:
        if (args.device not in config['developmentDeviceAllowlist']
                or args.device not in NATIVE_SNAPSHOT_TARGETS):
            return 1
        try:
            phone = LocalPhone(args.device, config['mutexDirectory'], config['developerLedger'])
            print(json.dumps({'cleanup_verified': verify_preview_cleanup(phone)}))
        except ReceiveError as exc:
            print(json.dumps({'status': 'stopped', 'code': str(exc)}))
            return 1
        return 0
    customer_phone = sys.stdin.readline(32).strip()
    ledger = BootstrapLedger(config['ledger'])
    try:
        print(json.dumps(local_preview(config, ledger, args.device, customer_phone, args.lead)))
    except (ReceiveError, preview.StopPreview) as exc:
        print(json.dumps({'status': 'stopped', 'code': str(exc), 'invitationSent': False}))
        return 1
    finally:
        ledger.db.close()
    return 0


if __name__ == '__main__':
    sys.exit(main())
