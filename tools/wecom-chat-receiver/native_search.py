"""Set one empty global-search field; no retries, result clicks or message writes."""
import base64
import hashlib
from pathlib import Path
import re
import shlex
import unicodedata
import uuid

from receiver import ReceiveError

ASSET_SHA256 = 'cd2714d6dbd7fce8ee5a59d466eaca51cc4101e236efe3275dd1b2fb629d2b22'
SEARCH_ACTIVITY = ('com.tencent.wework', '.contact.controller.globalsearch.GlobalSearchActivityV2')


def validate_query(value):
    if (not isinstance(value, str) or not 1 <= len(value) <= 200 or value != value.strip()
            or any(unicodedata.category(c).startswith('C') or c in '\u2028\u2029' for c in value)):
        raise ReceiveError('chat_search_name_invalid')
    return value


def set_query(device, value):
    from phone import NATIVE_SNAPSHOT_TARGETS
    validate_query(value)
    if device.phone not in NATIVE_SNAPSHOT_TARGETS:
        raise ReceiveError('chat_search_native_device_invalid')
    device.guard()
    build = device.wecom_build()
    device.monitor_context(SEARCH_ACTIVITY)
    ime = device.shell('dumpsys input_method')
    pairs = re.findall(r'mCursorSelStart=(\d+)\s+mCursorSelEnd=(\d+)', ime)
    if 'packageName=com.tencent.wework' not in ime or not pairs or pairs[-1] != ('0', '0'):
        raise ReceiveError('chat_search_input_not_empty')
    asset = Path(__file__).with_name('wecom-search-profile-action.jar').read_bytes()
    if hashlib.sha256(asset).hexdigest() != ASSET_SHA256:
        raise ReceiveError('chat_search_native_hash_mismatch')
    remote = '/data/local/tmp/pc-wecom-search-' + uuid.uuid4().hex + '.jar'
    encoded = base64.b64encode(asset).decode('ascii')
    try:
        staged = device.shell(f"umask 077; printf %s '{encoded}' | base64 -d > {remote} && chmod 400 {remote} && sha256sum {remote}")
        if staged.split() != [ASSET_SHA256, remote]:
            raise ReceiveError('chat_search_native_stage_failed')
        device.monitor_context(SEARCH_ACTIVITY)
        if device.wecom_build() != build:
            raise ReceiveError('chat_wecom_build_changed')
        argument = shlex.quote(base64.b64encode(value.encode()).decode('ascii'))
        result = device.shell(f'CLASSPATH={remote}:/system/framework/uiautomator.jar '
                              '/system/bin/timeout 8 /system/bin/app_process /system/bin WecomSearchAction '
                              + argument + ' ' + build)
        if result.strip() != 'search_action_ok':
            issue = re.fullmatch(r'wecom_search_action_unconfirmed:([a-zA-Z_]+)\s*', result)
            raise ReceiveError('chat_search_native_' + issue[1].lower() if issue else 'chat_search_native_action_unconfirmed')
        device.monitor_context(SEARCH_ACTIVITY)
    finally:
        if device.shell(f'rm -f {remote} && test ! -e {remote} && printf removed').strip() != 'removed':
            raise ReceiveError('chat_search_native_cleanup_unconfirmed')
