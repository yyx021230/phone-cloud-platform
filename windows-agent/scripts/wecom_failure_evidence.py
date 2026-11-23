"""Single-frame, privacy-masked evidence for a failed, still-leased WeCom task."""
import base64
from datetime import datetime, timezone
from io import BytesIO
import math
import re

import wecom_invite_preview as wecom


MAX_SOURCE_BYTES = 4 * 1024 * 1024
MAX_IMAGE_BYTES = 48 * 1024
SAFE_LABELS = {
    '该用户不存在': 'user_does_not_exist', '用户不存在': 'user_not_found',
    '未找到相关用户': 'no_matching_user', '查找失败': 'search_failed',
    '个人信息': 'profile', '客户详情': 'customer_detail', '电话': 'telephone',
    '手机号': 'phone_input', '设置备注和描述': 'remark_entry', '设置标签': 'tag_entry',
    '描述': 'description', '添加为联系人': 'add_contact', '发送添加邀请': 'send_invitation',
    '手机号登录': 'login', '重新登录': 'login', '添加好友过于频繁': 'add_limit',
    '添加好友过于频繁，请稍后再试': 'add_limit',
    '添加好友过于频繁，当前功能暂时被限制': 'add_limit',
}
_PHONE = re.compile(r'(?:电话)?1[3-9][0-9]{9}')


def unavailable(reason, facts=None):
    return {'state': 'unavailable', 'reason': reason, **(facts or {})}


def page_facts(page, phone):
    if not page or page.package != wecom.PACKAGE:
        return {}
    values = {re.sub(r'[\s-]', '', node.text) for node in page.nodes if node.visible}
    return {
        'labels': sorted({identifier for text, identifier in SAFE_LABELS.items() if page.has(text)}),
        'targetNumberVisible': phone in values or '电话' + phone in values,
        'otherNumberVisible': any(_PHONE.fullmatch(value) and not value.endswith(phone) for value in values),
        'recipientProfileVerified': wecom.profile_matches(page, phone),
    }


def _bounds(node, width, height, *, label=False):
    x, y = node.position
    w, h = node.size
    if not all(isinstance(value, (int, float)) and math.isfinite(value) for value in (x, y, w, h)):
        return None
    if not (0 < w <= 1 and 0 < h <= 1 and 0 <= x - w / 2 < x + w / 2 <= 1
            and 0 <= y - h / 2 < y + h / 2 <= 1):
        return None
    if label and (w > .82 or h > .12 or y - h / 2 < .035):
        return None
    return (math.ceil((x - w / 2) * width), math.ceil((y - h / 2) * height),
            math.floor((x + w / 2) * width), math.floor((y + h / 2) * height))


def _fixed_label(node):
    return (node.visible and node.kind in ('android.widget.TextView', 'android.widget.Button')
            and node.text.strip() in SAFE_LABELS and (not node.desc or node.desc.strip() == node.text.strip())
            and node.name.startswith(('com.tencent.wework:id/', 'android:id/')))


def _overlaps(a, b):
    return a[0] < b[2] and b[0] < a[2] and a[1] < b[3] and b[1] < a[3]


def _masked_png(png, page):
    from PIL import Image, ImageDraw

    if len(png) > MAX_SOURCE_BYTES or png[:8] != b'\x89PNG\r\n\x1a\n':
        return None
    with Image.open(BytesIO(png)) as image:
        width, height = image.size
        if image.format != 'PNG' or not 120 <= width <= 2160 or not width <= height <= 4800:
            return None
        masked = Image.new('RGB', (width, height), '#ebeff2')
        draw = ImageDraw.Draw(masked)
        private = [_bounds(node, width, height) for node in page.nodes if node.visible and not _fixed_label(node)
                   and (node.text or node.desc or node.kind in ('android.widget.EditText', 'android.widget.ImageView'))]
        if None in private:
            return None
        for box in private:
            draw.rectangle(box, fill='#cbd3db')
        kept = 0
        for node in page.nodes:
            box = _bounds(node, width, height, label=True) if _fixed_label(node) else None
            if box and box[0] < box[2] and box[1] < box[3] and not any(_overlaps(box, area) for area in private):
                masked.paste(image.crop(box).convert('RGB'), box[:2])
                kept += 1
        if not kept:
            return None
        masked.thumbnail((360, 820), getattr(Image, 'Resampling', Image).BILINEAR)
        buffer = BytesIO()
        masked.save(buffer, format='PNG')
        raw = buffer.getvalue()
        if len(raw) > MAX_IMAGE_BYTES:
            return None
        return {
            'mimeType': 'image/png', 'width': masked.width, 'height': masked.height,
            'sizeBytes': len(raw), 'dataUrl': 'data:image/png;base64,' + base64.b64encode(raw).decode('ascii'),
        }


def capture_failure(page, phone, *, check_context, screenshot, observe, budget):
    facts = page_facts(page, phone)
    if not facts.get('labels'):
        return unavailable('page_not_observed', facts), None
    try:
        context = check_context()
        if not context:
            return unavailable('context_unconfirmed', facts), None
        raw = screenshot()
        captured_at = datetime.now(timezone.utc).isoformat(timespec='milliseconds')
        if observe() != page or check_context() != context:
            return unavailable('page_changed', facts), None
        budget()
        masked = _masked_png(raw, page)
        budget()
        if not masked:
            return unavailable('mask_unavailable', facts), None
        masked['capturedAt'] = captured_at
        return {'state': 'captured', **facts}, masked
    except Exception:
        # Capture cannot replace the original failure or prevent cleanup.
        return unavailable('read_unavailable', facts), None
