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
    '添加客户': 'customer_menu', '搜索手机号添加': 'search_by_phone', '查找中': 'search_loading',
    '个人信息': 'profile', '客户详情': 'customer_detail', '电话': 'telephone',
    '手机号': 'phone_input', '设置备注和描述': 'remark_entry', '设置标签': 'tag_entry',
    '描述': 'description', '添加为联系人': 'add_contact', '发送添加邀请': 'send_invitation',
    '手机号登录': 'login', '重新登录': 'login', '添加好友过于频繁': 'add_limit',
    '添加好友过于频繁，请稍后再试': 'add_limit',
    '添加好友过于频繁，当前功能暂时被限制': 'add_limit',
}
_PHONE = re.compile(r'(?:电话)?1[3-9][0-9]{9}')
_TOOLBAR_ID = re.compile(r'(com\.tencent\.wework|com\.android\.systemui|android):id/([A-Za-z_][A-Za-z0-9_]{0,23})')
_TOOLBAR_PACKAGES = {'com.tencent.wework': 'wecom', 'com.android.systemui': 'systemui', 'android': 'android'}
_TOOLBAR_ROLES = {
    '快捷操作': 'shortcut', '快捷操作，按钮': 'shortcut',
    '快捷操作，有新提醒，按钮': 'shortcut_alert', '搜索': 'search', '搜索，按钮': 'search',
    '+': 'plus', '添加': 'add', '更多': 'more',
}
_MAX_TOOLBAR_ROWS = 12
_PHONE_SEARCH_ACTIVITY = '.friends.controller.WechatFriendAddSearchActivity'
_PHONE_SEARCH_FIELDS = {'o80', 'm0s', 'm0f', 'm0r'}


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


def _toolbar_role(value):
    value = value.strip()
    return _TOOLBAR_ROLES.get(value, 'other' if value else 'none')


def _toolbar_nodes(page):
    nodes = []
    for node in page.nodes:
        if not node.visible or node.kind not in wecom.NODE_TYPES or _bounds(node, 1000, 1000) is None:
            continue
        x, y = node.position
        width, height = node.size
        if y > .22 or x + width / 2 < .75 or wecom.is_system_status_indicator(node):
            continue
        resource = _TOOLBAR_ID.fullmatch(node.name)
        name = 'unknown'
        if resource and not re.search(r'\d{7}', resource[2]):
            name = _TOOLBAR_PACKAGES[resource[1]] + '/' + resource[2]
        nodes.append({
            'id': name, 'kind': node.kind.rsplit('.', 1)[-1], 'enabled': node.enabled is True,
            'geometry': [round(value, 3) for value in (x, y, width, height)],
            'textRole': _toolbar_role(node.text), 'descriptionRole': _toolbar_role(node.desc),
        })
    return sorted(nodes, key=lambda n: (n['geometry'][1], -n['geometry'][0], n['id']))


def _home_toolbar_report(page, phone):
    if not page or page.package != wecom.PACKAGE or not wecom.is_home(page) or wecom.is_menu(page):
        return None
    try:
        wecom.resolve_action('open_menu', page, phone)
    except wecom.HomeNotificationBlocked:
        cause, count = 'notification_blocking', None
    except wecom.SelectionRejected as exc:
        if exc.step != 'home_menu':
            return None
        count = exc.count
        cause = 'shortcut_missing' if count == 0 else 'shortcut_ambiguous'
    except wecom.StopPreview:
        return None
    else:
        return None
    nodes = _toolbar_nodes(page)
    return {'version': 1, 'cause': cause, 'count': count,
            'nodes': nodes[:_MAX_TOOLBAR_ROWS], 'omitted': max(0, len(nodes) - _MAX_TOOLBAR_ROWS)}


def _phone_search_report(page):
    if not page or page.package != wecom.PACKAGE:
        return None
    candidates = page.matching(wecom.is_phone_editor)
    rows = []
    for node in page.nodes:
        if not node.visible or node.kind not in wecom.NODE_TYPES or _bounds(node, 1000, 1000) is None:
            continue
        resource = _TOOLBAR_ID.fullmatch(node.name)
        app_field = resource and resource[1] == wecom.PACKAGE and resource[2] in _PHONE_SEARCH_FIELDS
        placeholder = node.labeled('手机号')
        if not (app_field or (placeholder and node.position[1] < .25)
                or (node in candidates and node.position[1] < .25)):
            continue
        rows.append({
            'id': 'wecom/' + resource[2] if app_field else 'unknown',
            'kind': node.kind.rsplit('.', 1)[-1], 'enabled': node.enabled is True,
            'geometry': [round(value, 3) for value in (*node.position, *node.size)],
            'textRole': _phone_search_role(node.text), 'descriptionRole': _phone_search_role(node.desc),
        })
    if not rows and not page.has('手机号'):
        return None
    return {'version': 1, 'cause': 'phone_search_observation', 'count': len(candidates),
            'nodes': rows[:_MAX_TOOLBAR_ROWS], 'omitted': max(0, len(rows) - _MAX_TOOLBAR_ROWS)}


def _phone_search_role(value):
    if value.strip() == '手机号':
        return 'phone_placeholder'
    return 'other' if value else 'none'


def _png_attachment(image, **options):
    buffer = BytesIO()
    image.save(buffer, format='PNG', **options)
    raw = buffer.getvalue()
    if len(raw) > MAX_IMAGE_BYTES:
        return None
    return {
        'mimeType': 'image/png', 'width': image.width, 'height': image.height,
        'sizeBytes': len(raw), 'dataUrl': 'data:image/png;base64,' + base64.b64encode(raw).decode('ascii'),
    }


def _hierarchy_attachment(report, *, title, metadata_key):
    """Render task-local hierarchy data with zero pixels or free text from the phone."""
    from PIL import Image, ImageDraw, PngImagePlugin
    import json

    rows = report['nodes']
    image = Image.new('RGB', (360, 78 + 46 * len(rows)), '#f3f5f8')
    draw = ImageDraw.Draw(image)
    draw.text((12, 10), title, fill='#15243a')
    count = report['count'] if report['count'] is not None else '-'
    draw.text((12, 29), f"{report['cause']} | candidates {count}", fill='#41536a')
    draw.text((12, 46), f"{len(rows)} visible nodes listed | {report['omitted']} omitted", fill='#41536a')
    for i, row in enumerate(rows):
        top = 68 + i * 46
        draw.line((12, top - 3, 348, top - 3), fill='#cbd3db')
        state = 'on' if row['enabled'] else 'off'
        draw.text((12, top), f"{row['id']}  {row['kind']}  {state}", fill='#15243a')
        x, y, width, height = row['geometry']
        draw.text((12, top + 13), f'x {x:.3f}  y {y:.3f}  w {width:.3f}  h {height:.3f}', fill='#41536a')
        draw.text((12, top + 26), f"text {row['textRole']}  desc {row['descriptionRole']}", fill='#41536a')
    metadata = PngImagePlugin.PngInfo()
    metadata.add_text(metadata_key, json.dumps(report, separators=(',', ':')))
    return _png_attachment(image, pnginfo=metadata)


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
        return _png_attachment(masked)


def capture_failure(page, phone, *, check_context, screenshot, observe, budget):
    facts = page_facts(page, phone)
    try:
        toolbar = _home_toolbar_report(page, phone)
        search = _phone_search_report(page)
        if not facts.get('labels') and toolbar is None and search is None:
            return unavailable('page_not_observed', facts), None
        context = check_context()
        if not context:
            return unavailable('context_unconfirmed', facts), None
        search_activities = (wecom.PACKAGE + '/' + _PHONE_SEARCH_ACTIVITY,
                             wecom.PACKAGE + '/' + wecom.PACKAGE + _PHONE_SEARCH_ACTIVITY)
        if toolbar is not None:
            masked = _hierarchy_attachment(toolbar, title='WeCom UI tree - home toolbar',
                                           metadata_key='WeComHomeToolbar')
            captured_at = datetime.now(timezone.utc).isoformat(timespec='milliseconds')
        elif search is not None and context[0] in search_activities:
            masked = _hierarchy_attachment(search, title='WeCom UI tree - phone search',
                                           metadata_key='WeComPhoneSearch')
            captured_at = datetime.now(timezone.utc).isoformat(timespec='milliseconds')
        else:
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
