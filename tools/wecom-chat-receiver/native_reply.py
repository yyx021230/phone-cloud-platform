"""One native editor action; never retries a possibly delivered write/click."""
import base64
import hashlib
import re
from pathlib import Path
import shlex
import uuid

from receiver import ReceiveError
from phone import NATIVE_SNAPSHOT_TARGETS

ASSET_SHA256 = '8a33062cfb6d2e919607e9873223d88e76d4861d66c268ac06c9d9ee9e7c025c'


def action(device, operation, lead, before, value=''):
    if device.phone not in NATIVE_SNAPSHOT_TARGETS or operation not in ('set', 'click'):
        raise ReceiveError('chat_reply_native_action_invalid')
    device.guard()
    build=device.wecom_build()
    asset = Path(__file__).with_name('wecom-profile-reply-action.jar').read_bytes()
    if hashlib.sha256(asset).hexdigest() != ASSET_SHA256:
        raise ReceiveError('chat_reply_native_hash_mismatch')
    remote = '/data/local/tmp/pc-wecom-reply-' + uuid.uuid4().hex + '.jar'
    encoded = base64.b64encode(asset).decode('ascii')
    try:
        staged = device.shell(f"umask 077; printf %s '{encoded}' | base64 -d > {remote} && chmod 400 {remote} && sha256sum {remote}")
        if staged.split() != [ASSET_SHA256, remote]:
            raise ReceiveError('chat_reply_native_stage_failed')
        arguments = [operation, *(base64.b64encode(text.encode()).decode('ascii') for text in (lead, before, value))]
        arguments.append(build)
        device.guard()
        if device.wecom_build()!=build:raise ReceiveError('chat_wecom_build_changed')
        result = device.shell(f'CLASSPATH={remote}:/system/framework/uiautomator.jar '
                              '/system/bin/timeout 8 /system/bin/app_process /system/bin WecomReplyAction '
                              + ' '.join(shlex.quote(arg) for arg in arguments))
        if result.strip() != 'reply_action_ok':
            issue = re.fullmatch(r'wecom_reply_action_unconfirmed:([a-zA-Z_]+)\s*', result)
            if issue:
                raise ReceiveError('chat_reply_native_' + issue[1].lower())
            raise ReceiveError('chat_reply_native_action_unconfirmed')
    finally:
        if device.shell(f'rm -f {remote} && test ! -e {remote} && printf removed').strip() != 'removed':
            raise ReceiveError('chat_reply_native_cleanup_unconfirmed')
