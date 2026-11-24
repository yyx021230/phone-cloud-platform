"""Mac-only, receive-only local adapter. Fixed devices and pinned existing ADB.

No ADB executable invocation, server lifecycle, driver, credential or production API.
Uses the existing local developer device mutex, and never installs Poco.
"""
import base64
import contextlib
import fcntl
import hashlib
import json
import os
import re
import socket
import stat
import subprocess
import sys
import time
import uuid
import xml.etree.ElementTree as ET
from pathlib import Path

from receiver import ReceiveError, locate_checkpoint, merge_older, message_key
from conversation_policy import application_entry

TARGETS = frozenset({'200', '201', '202', '203', '204', '210', '212'})
POCO_GESTURE_ISOLATION_TARGETS = {'201', '204'}
WECOM_86656_TEST_DEVICES = frozenset({'210', '212'})
NATIVE_SNAPSHOT_TARGETS = {'201', '203', '204'} | WECOM_86656_TEST_DEVICES
DEVICE_DISCONNECTED = 'local_adb_device_disconnected'
PACKAGE='com.tencent.wework'
MESSAGE_ACTIVITY = (PACKAGE, '.launch.WwMainActivity')
LAUNCH_ACTIVITY = (PACKAGE, '.launch.LaunchSplashActivity')
HOME_COMPONENT = 'cmd package resolve-activity --brief --user 0 -a android.intent.action.MAIN -c android.intent.category.HOME'
BADGE_IDLE_MS = 15000
AUTHORITY='content://com.ztqc.wecomreceiver/events'
NATIVE_SNAPSHOT_SHA256 = '56b99020577c2d646f51b0632ec9aa57dccc1647ba7ef6ffedc781864b4a9e7f'
CHAT_RETURN_ACTIVITIES = {
    '.msg.controller.ExternalWechatUserMessageListActivity',
    '.msg.controller.ExternalGroupMessageListActivity',
    '.msg.controller.MessageListActivity',
    '.msg.controller.EnterpriseCustomerMessageListActivity',
    '.msg.controller.MessageListJobSummaryActivity',
    '.contact.controller.globalsearch.GlobalSearchActivityV2',
}
CHAT_LIST_ACTIVITIES = CHAT_RETURN_ACTIVITIES - {'.contact.controller.globalsearch.GlobalSearchActivityV2'}
TRUNCATED_CHAT_ACTIVITIES = {'.msg.controller.MessageListActivity', '.msg.controller.ExternalGroupMessageListActivity'}
SYSTEM_ENTRY_ACTIVITIES = {
    '.moments.controller.MomentsIndexListActivity',
    '.commonFlutter.IndustryNewsListActivity',
}
READONLY_APP_ENTRIES = {
    '打卡': '.msg.controller.MessageListActivity',
    '客户联系': '.msg.controller.EnterpriseCustomerMessageListActivity',
}


def developer_available(ledger,number):
    for row in ledger['leads']:
        if row.get('stage')in ('queued','preview_complete','needs_attention','complete','completed'):continue
        target=str((row.get('target')or{}).get('deviceNumber',''))
        if target not in TARGETS or target==number:return False
    return True


def private_serial(phone):
    """Resolve an explicitly configured local USB identity, never inventory defaults."""
    filename = os.environ.get('PHONECLOUD_LOCAL_WECOM_DEVICE_MAP', '')
    try:
        if phone not in TARGETS or not Path(filename).is_absolute():
            raise ValueError
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        with os.fdopen(os.open(filename, flags), 'rb') as config:
            info = os.fstat(config.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
                raise ValueError
            raw = config.read(8193)
        if len(raw) > 8192:
            raise ValueError
        table = json.loads(raw)
        if not isinstance(table, dict) or not set(table) <= TARGETS or phone not in table:
            raise ValueError
        if any(not isinstance(serial, str) or not re.fullmatch(r'[A-Za-z0-9]{4,96}', serial)
               for serial in table.values()) or len(set(table.values())) != len(table):
            raise ValueError
        return table[phone]
    except (OSError, ValueError, UnicodeError):
        raise ReceiveError('local_wecom_device_map_required') from None


class LocalAdb:
    def __init__(self, phone):
        import psutil
        if sys.platform!='darwin' or phone not in TARGETS: raise ReceiveError('local_device_not_allowed')
        self.phone,self.serial=phone,private_serial(phone)
        self.psutil=psutil
        ids=subprocess.check_output(['lsof','-nP','-tiTCP:5037','-sTCP:LISTEN'],text=True).split()
        if len(ids)!=1: raise ReceiveError('local_adb_owner_unconfirmed')
        p=psutil.Process(int(ids[0]))
        if p.username()!=psutil.Process().username() or Path(p.exe()).resolve()!=Path('/opt/homebrew/bin/adb').resolve():
            raise ReceiveError('local_adb_identity_unconfirmed')
        self.identity=(p.pid,p.create_time(),p.exe())

    def check(self):
        p=self.psutil.Process(self.identity[0])
        if (p.pid,p.create_time(),p.exe())!=self.identity: raise ReceiveError('local_adb_changed')
        return True

    def wire(self, *, host=None, shell=None, stream=False):
        self.check();s=socket.create_connection(('127.0.0.1',5037),2);s.settimeout(10)
        def exact(size):
            out=b''
            while len(out)<size:
                v=s.recv(size-len(out))
                if not v: raise ReceiveError('local_adb_closed')
                out+=v
            return out
        def send(command, *, select_device=False):
            self.check();data=command.encode();s.sendall(('%04x'%len(data)).encode()+data)
            status = exact(4)
            if status == b'OKAY':
                return
            if select_device and status == b'FAIL':
                expected = b"device '" + self.serial.encode() + b"' not found"
                prefix = exact(4)
                if re.fullmatch(rb'[0-9a-fA-F]{4}', prefix) and int(prefix, 16) == len(expected):
                    if exact(len(expected)) == expected:
                        raise ReceiveError(DEVICE_DISCONNECTED)
            raise ReceiveError('local_adb_rejected')
        handed_off = False
        try:
            if shell is None:
                send(host)
                if ':killforward:' in host:return ''
                prefix=exact(4)
                if prefix==b'OKAY':prefix=exact(4)
                return exact(int(prefix,16)).decode()
            send('host:transport:'+self.serial, select_device=True)
            send('shell:'+shell)
            if stream:
                handed_off = True
                return s
            out=b''
            while True:
                data=s.recv(65536)
                if not data:break
                out+=data
                if len(out)>4*1024*1024:raise ReceiveError('local_adb_output_limit')
            return out.decode('utf-8','replace')
        finally:
            if not handed_off:s.close()

    def shell(self, command):return self.wire(shell=command)
    def notification_batch(self, after):
        raw=self.shell("content query --user 0 --uri '"+AUTHORITY+'?after='+str(int(after))+"'")
        if not raw.startswith('Row: 0 payload='):raise ReceiveError('notification_provider_unavailable')
        return json.loads(raw[len('Row: 0 payload='):].strip())
    def ack(self, epoch, seq):
        if not re.fullmatch(r'[a-f0-9-]{36}',epoch):raise ReceiveError('notification_epoch_invalid')
        raw=self.shell("content delete --user 0 --uri '"+AUTHORITY+'?epoch='+epoch+'&through='+str(int(seq))+"'")
        if not re.fullmatch(r'Deleted \d+ rows\s*',raw):raise ReceiveError('notification_ack_unconfirmed')


def flatten(tree):
    if not isinstance(tree,dict):raise ReceiveError('chat_hierarchy_invalid')
    result=[];stack=[tree]
    while stack:
        n=stack.pop();p=n.get('payload',{})
        if p.get('visible')is True:result.append(p)
        stack.extend(reversed(n.get('children',[])))
        if len(result)>2500:raise ReceiveError('chat_hierarchy_too_large')
    return result


def shape_observation(tree):
    """Bounded structural evidence, with no chat text or descriptions."""
    stack=[tree];bodies=[]
    while stack:
        node=stack.pop()
        if node.get('payload',{}).get('name')==PACKAGE+':id/j62':bodies.append(node)
        stack.extend(node.get('children',[]))
    if len(bodies)!=1:return {'body_count':len(bodies)}
    rows=bodies[0].get('children',[]);selected=list(enumerate(rows))
    if len(selected)>12:selected=selected[:6]+selected[-6:]
    return {'row_count':len(rows),'rows':[{
        'index':i,'pos':r.get('payload',{}).get('pos'),'size':r.get('payload',{}).get('size'),
        'resources':sorted({p.get('name','')for p in flatten(r)})[:64],
        'text_lengths':[len(p['text'])for p in flatten(r)if isinstance(p.get('text'),str)and p['text']][:32],
    }for i,r in selected]}


def native_xml_tree(raw, screen, *, build='84802'):
    from resource_profile import resource_id
    start = raw.find('<hierarchy ')
    end = raw.find('</hierarchy>', start)
    if start < 0 or end < 0:
        raise ReceiveError('chat_native_hierarchy_unavailable')
    try:
        root = ET.fromstring(raw[start:end + len('</hierarchy>')])
    except ET.ParseError as exc:
        raise ReceiveError('chat_native_hierarchy_invalid') from exc
    if root.get('rotation') != '0':
        raise ReceiveError('chat_native_rotation_unconfirmed')

    width, height = screen
    count = 0

    def convert(node, depth):
        nonlocal count
        count += 1
        if count > 2500 or depth > 80:
            raise ReceiveError('chat_hierarchy_too_large')
        attrs = node.attrib
        kind = attrs.get('class', '')
        match = re.fullmatch(r'\[(\d+),(\d+)\]\[(\d+),(\d+)\]', attrs.get('bounds', ''))
        x1, y1, x2, y2 = map(int, match.groups()) if match else (0, 0, 0, 0)
        visible = (attrs.get('package') == PACKAGE and attrs.get('visible-to-user') != 'false'
                   and 0 <= x1 < x2 <= width and 0 <= y1 < y2 <= height)
        return {'payload': {'name': resource_id(attrs.get('resource-id') or kind, build), 'type': kind,
                            'text': attrs.get('text', ''), 'visible': visible,
                            'desc': attrs.get('content-desc', ''), 'touchable': attrs.get('clickable') == 'true',
                            'enabled': attrs.get('enabled') == 'true',
                            'pos': [(x1 + x2) / (2 * width), (y1 + y2) / (2 * height)],
                            'size': [(x2 - x1) / width, (y2 - y1) / height]},
                'children': [convert(child, depth + 1) for child in node if child.tag == 'node']}

    return convert(root, 0)


def is_home(nodes):
    names={p.get('name')for p in nodes}
    # A search overlay can leave the underlying bottom tabs marked visible.
    return ('com.tencent.wework:id/o7a'in names
            and not names.intersection({'com.tencent.wework:id/m0f','com.tencent.wework:id/iu5'})
            and any(p.get('name')=='com.tencent.wework:id/o6j'and
                    (p.get('text')=='消息'or p.get('text')in ('收取中...','收取中…','连接中...','连接中…',
                                                          '消息(未连接)','消息（未连接）')
                     and 'com.tencent.wework:id/db5'in names)for p in nodes)
            and all(any(p.get('text')==label for p in nodes)for label in ('消息','通讯录','工作台')))


def external_contact(tree,lead):
    candidates=[]
    def visit(node,parents):
        p=node.get('payload',{})
        if p.get('name')=='com.tencent.wework:id/mid1Txt'and p.get('text')==lead and p.get('visible')is True:
            for ancestor in reversed(parents):
                a=ancestor.get('payload',{});nodes=flatten(ancestor)
                titles=[n for n in nodes if n.get('name')=='com.tencent.wework:id/mid1Txt']
                if (len(titles)==1 and any(n.get('text')=='＠微信'for n in nodes)
                        and .02<float(a.get('size',[0,1])[1])<.25):
                    candidates.append(p);break
        for child in node.get('children',[]):visit(child,parents+[node])
    visit(tree,[])
    if len(candidates)!=1:raise ReceiveError('chat_contact_ambiguous')
    return candidates[0]


def named_search_result(tree, name, expected_kind=None):
    """An exact row in a conversation section, never a matching message body."""
    containers=[]
    def visit(node):
        if node.get('payload',{}).get('name')==PACKAGE+':id/l_8':containers.append(node)
        for child in node.get('children',[]):visit(child)
    visit(tree)
    if len(containers)!=1:raise ReceiveError('chat_search_results_unconfirmed')
    section=None;matches=[];incomplete=False
    for row in containers[0].get('children',[]):
        p=row.get('payload',{});nodes=flatten(row)
        if p.get('type')=='android.widget.TextView' and p.get('text'):
            if section in ('联系人','群聊','应用提醒') and p['text'].startswith(('查看更多','查看全部')):
                incomplete=True;continue
            section=p['text'];continue
        if section not in ('联系人','群聊','应用提醒'):continue
        if any(n.get('text','').startswith(('查看更多','查看全部')) for n in nodes):incomplete=True
        titles=[n for n in nodes if n.get('name')==PACKAGE+':id/mid1Txt']
        if len(titles)==1 and titles[0].get('text')==name and titles[0].get('visible')is True:
            if p.get('touchable')is not True or not .02<p.get('size',[0,0])[1]<.25:
                raise ReceiveError('chat_search_result_unconfirmed')
            matches.append((titles[0],nodes,section))
    if len(matches)>1 or matches and incomplete:raise ReceiveError('chat_contact_ambiguous')
    if not matches:return None
    title,nodes,section=matches[0]
    if section=='应用提醒':
        error=ReceiveError('chat_non_conversation_entry')
        error.application_evidence={'name':name.strip(),'source':'search_application','section':section}
        raise error
    kind=('wechat' if any(n.get('text')in ('＠微信','@微信')for n in nodes)
          else 'other_external' if any(n.get('text','').startswith(('@','＠'))for n in nodes)
          else 'non_customer')
    if expected_kind is not None and kind!=expected_kind:raise ReceiveError('chat_search_kind_changed')
    return title


def recent_inventory(tree):
    if not is_home(flatten(tree)):raise ReceiveError('bootstrap_recent_list_unconfirmed')
    containers=[];stack=[tree]
    while stack:
        n=stack.pop()
        if n.get('payload',{}).get('name')=='com.tencent.wework:id/db5':containers.append(n)
        stack.extend(n.get('children',[]))
    if len(containers)!=1:raise ReceiveError('bootstrap_recent_list_unconfirmed')
    body=containers[0];bp=body['payload'];rows=[]
    for row in body.get('children',[]):
        nodes=flatten(row);titles=[n for n in nodes if n.get('name')=='com.tencent.wework:id/ibi'and n.get('text')]
        if not titles:continue
        if len(titles)!=1:raise ReceiveError('bootstrap_recent_row_ambiguous')
        p=titles[0];y=p['pos'][1];h=p['size'][1]
        if y-h/2<bp['pos'][1]-bp['size'][1]/2 or y+h/2>min(.94,bp['pos'][1]+bp['size'][1]/2):continue
        markers=[n.get('text','')for n in nodes if n.get('name')=='com.tencent.wework:id/pzd']
        kind='wechat'if any(x in ('＠微信','@微信')for x in markers)else'other_external'if any(x.startswith(('@','＠'))for x in markers)else'non_customer'
        rows.append({'name':p['text'],'kind':kind})
    body_nodes=flatten(body)
    if any(p.get('text')in ('加载中','正在加载')for p in body_nodes):raise ReceiveError('bootstrap_inventory_loading')
    if not rows and not any(p.get('text')in ('暂无消息','暂无会话','还没有消息','暂时没有消息')for p in body_nodes):
        raise ReceiveError('bootstrap_inventory_blank_unconfirmed')
    # Ignore changing time/preview/unread fields; use row identity and viewport geometry.
    identities=[{k:n.get(k)for k in ('name','text','pos','size')}for n in body_nodes if n.get('name')in ('com.tencent.wework:id/ibi','com.tencent.wework:id/pzd')]
    signature=json.dumps(identities,ensure_ascii=False,sort_keys=True)
    return rows,signature,bp


def recent_named_row(tree,name):
    rows,_,_=recent_inventory(tree)
    if sum(r['name'].strip()==name.strip() for r in rows)!=1:raise ReceiveError('chat_display_name_ambiguous')
    stack=[tree]
    while stack:
        n=stack.pop()
        if n.get('payload',{}).get('name')=='com.tencent.wework:id/db5':
            found=[]
            for row in n.get('children',[]):
                ns=flatten(row);titles=[p for p in ns if p.get('name')=='com.tencent.wework:id/ibi'and p.get('text')==name]
                if len(titles)==1:found.append(titles[0])
            if len(found)!=1:raise ReceiveError('chat_display_name_ambiguous')
            return found[0]
        stack.extend(n.get('children',[]))
    raise ReceiveError('chat_recent_conversation_missing')

def native_badge_list(raw):
    """None is an unconfirmed list; an empty tuple is a list without candidates."""
    sections = raw.split(f'  ACTIVITY {PACKAGE}/{MESSAGE_ACTIVITY[1]} ')
    if len(sections) != 2:
        return None
    activity = re.split(r'(?m)^\s*(?:TASK|ACTIVITY) ', sections[1], maxsplit=1)[0]
    _, marker, hierarchy = activity.partition('View Hierarchy:')
    if not marker:
        return None
    stack = []
    rows = []
    lists = 0
    for line in hierarchy.splitlines():
        view = re.match(r'^( +)(\S+)\{([0-9a-f]+) ([VIG.])[^ ]* .*\}$', line)
        if not view:
            continue
        depth = len(view[1])
        while stack and stack[-1][0] >= depth:
            stack.pop()
        resource = re.search(r' app:id/(\w+)(?=\}| viewInfo = )', line)
        resource = resource[1] if resource else ''
        visible = view[4] == 'V' and (not stack or stack[-1][2])
        if visible and resource == 'db5' and view[2].endswith('RecyclerView'):
            lists += 1
        row = stack[-1][3] if stack else None
        if (stack and stack[-1][1] == 'db5' and visible
                and view[2].endswith(('.RelativeLayout', '.ConversationListBaseItemViewV2'))):
            row = {}
            rows.append(row)
        if row is not None and visible and resource in ('lb8', 'ibi'):
            row[resource] = line.strip()
        stack.append((depth, resource, visible, row))
    return tuple((row['ibi'], row['lb8']) for row in rows if 'ibi' in row and 'lb8' in row) if lists == 1 else None


def native_badge_rows(raw):
    return native_badge_list(raw) or ()


def activity_component(package, activity):
    return package, activity[len(package):] if activity.startswith(package + '.') else activity


def focused_component(raw):
    windows = [line for line in raw.splitlines()
               if line.strip().startswith('mCurrentFocus=') and line.strip() != 'mCurrentFocus=null']
    if len(windows) != 1:
        return None
    match = re.fullmatch(
        r'mCurrentFocus=Window\{\S+ u0 ([\w.]+)/([\w.$]+)(?: type=\d+)?\}',
        windows[0].strip(),
    )
    return activity_component(*match.groups()) if match else None


def visible_badged_rows(tree, *, wechat_only=False):
    """Unread marks attached to a uniquely named row inside the conversation list."""
    if not is_home(flatten(tree)):
        return {}
    stack = [tree]
    lists = []
    while stack:
        node = stack.pop()
        payload = node.get('payload', {})
        if (payload.get('name') == f'{PACKAGE}:id/db5' and payload.get('visible') is True
                and payload.get('type') == 'androidx.recyclerview.widget.RecyclerView'):
            lists.append(node)
        stack.extend(node.get('children', []))
    if len(lists) != 1:
        return {}
    body = lists[0]
    center = body['payload']['pos'][1]
    half = body['payload']['size'][1] / 2
    candidates = {}
    names = set()
    ambiguous = set()
    for row in body.get('children', []):
        if row.get('payload', {}).get('type') != 'android.widget.RelativeLayout':
            continue
        nodes = flatten(row)
        titles = [node for node in nodes if node.get('name') == f'{PACKAGE}:id/ibi' and node.get('text')]
        if len(titles) != 1:
            continue
        title = titles[0]
        name = title['text']
        normalized = name.strip()
        if normalized in names:
            ambiguous.add(normalized)
        names.add(normalized)
        y = title['pos'][1]
        half_height = title['size'][1] / 2
        if not title.get('enabled') or not center - half <= y - half_height <= y + half_height <= min(.94, center + half):
            continue
        if wechat_only and not any(node.get('name') == f'{PACKAGE}:id/pzd'
                                   and node.get('text') in ('＠微信', '@微信') for node in nodes):
            continue
        badges = [node for node in nodes if node.get('name') == f'{PACKAGE}:id/lb8'
                  and node.get('type') == 'android.widget.TextView']
        if len(badges) == 1:
            # Include the visible row text so the same badge count can still signal a changed row.
            signature = hashlib.sha256(json.dumps(
                [(node.get('name'), node.get('text')) for node in nodes if node.get('text')], ensure_ascii=False
            ).encode()).hexdigest()
            candidates[name] = (title, signature)
    return {name: candidate for name, candidate in candidates.items() if name.strip() not in ambiguous}


def non_text_message(nodes, avatars, *, at_top=False, rich_nodes=(), wechat_nodes=(),pending_direction=False):
    if pending_direction:
        if avatars or not at_top:raise ReceiveError('chat_row_shape_unknown')
        direction=None
    else:
        if len(avatars)!=1:raise ReceiveError('chat_row_shape_unknown')
        x=avatars[0]['pos'][0]
        if not (x<.2 or x>.8):raise ReceiveError('chat_direction_unconfirmed')
        direction='inbound'if x<.2 else'outbound'
    base={'direction':direction,'content':'','media_status':'not_collected'}
    if any(p.get('name')=='com.tencent.wework:id/pri'for p in nodes):
        durations=[re.fullmatch(r'([1-9][0-9]{0,3})["″”秒]',p.get('text',''))for p in nodes if p.get('name')=='com.tencent.wework:id/iur']
        if len(durations)!=1 or not durations[0]:raise ReceiveError('chat_row_shape_unknown')
        seconds=int(durations[0][1]);transcripts=[p.get('text')for p in nodes if p.get('name')=='com.tencent.wework:id/pvn'and p.get('text')]
        if seconds>3600 or len(transcripts)>1:raise ReceiveError('chat_row_shape_unknown')
        return dict(base,type='voice',duration_seconds=seconds,transcript=transcripts[0]if transcripts else None)
    if (any(p.get('name')=='com.tencent.wework:id/iv1'for p in nodes)
            and any(p.get('name')=='com.tencent.wework:id/iyf'and p.get('text')=='小程序'for p in nodes)):
        fields=[[p.get('text')for p in nodes if p.get('name')=='com.tencent.wework:id/'+name and p.get('text')]for name in ('nw4','dzm')]
        if any(len(v)!=1 for v in fields):raise ReceiveError('chat_row_shape_unknown')
        # Preserve only the displayed labels, without inventing a URL, app ID
        # or downloadable attachment, and never open the mini-program card.
        return dict(base,type='mini_program',display_texts=[v[0]for v in fields])
    resources = {p.get('name') for p in nodes}
    contact_core={PACKAGE+':id/'+name for name in ('itm','kee','ker','ken','keq','kek','bab','iye','iyf')}
    contact_allowed=contact_core|{PACKAGE+':id/'+name for name in
        ('cyi','ixq','j3n','j3o','j3b','ixb','ixa','j77','izi','izk','iuc','kep','pg3','bqy','bqz','br0')}
    contact_allowed|={'android.widget.RelativeLayout','android.widget.LinearLayout',
                      'android.widget.ImageView','android.widget.TextView'}
    if (contact_core<=resources<=contact_allowed
            and [p.get('text')for p in nodes if p.get('name')==PACKAGE+':id/iyf']==['个人名片']):
        labels=[]
        for field in ('ker','ken','kep','keq'):
            values=[p.get('text')for p in nodes if p.get('name')==PACKAGE+':id/'+field
                    and p.get('type')=='android.widget.TextView'and p.get('text')]
            if len(values)>1 or field!='kep'and len(values)!=1:
                raise ReceiveError('chat_row_shape_unknown')
            labels.extend(values)
        return dict(base,type='attachment',attachment_kind='card',display_texts=labels+['个人名片'])
    wechat_shell={PACKAGE+':id/'+name for name in
                  ('cyi','ixq','j3b','j3o','ixb','ixa','j1k','hpo','nw4','e2r','khm','iza','iye','iyf')}
    wechat_allowed=wechat_shell|{PACKAGE+':id/'+name for name in ('j77','izi','izk','iuc')}
    wechat_allowed|={'android.widget.TextView','android.widget.RelativeLayout','android.widget.LinearLayout'}
    if (wechat_shell<=resources<=wechat_allowed and wechat_nodes
            and [p.get('text')for p in nodes if p.get('name')==PACKAGE+':id/iyf']==['微信']):
        labels=[p['text']for p in wechat_nodes if p.get('text') and
                p.get('name')in (PACKAGE+':id/nw4','android.widget.TextView')]
        if len(labels)==2:
            return dict(base,type='attachment',attachment_kind='card',display_texts=labels)
    # WeCom's mixed text/image bubble is one message, rather than several
    # generic TextViews or a downloadable image. Keep its visible labels in
    # the existing attachment metadata format.
    rich_shell = {PACKAGE + ':id/' + name for name in
                  ('cyi', 'ixq', 'j3b', 'j3o', 'ixb', 'ixa', 'j2w', 'j3d', 'j3i')}
    if pending_direction:rich_shell-={PACKAGE+':id/j3b'}
    rich_allowed = rich_shell | {PACKAGE + ':id/' + name for name in ('j77', 'izi', 'izk', 'iuc')}
    rich_allowed |= {'android.widget.RelativeLayout', 'android.widget.LinearLayout',
                     'android.widget.TextView', 'android.widget.ImageView'}
    if pending_direction and not rich_shell<=resources<=rich_allowed:
        raise ReceiveError('chat_rich_shape_unconfirmed')
    if (rich_shell | {PACKAGE+':id/j3h'}) <= resources <= rich_allowed | {PACKAGE+':id/j3h'}:
        raise ReceiveError('chat_rich_expansion_required')
    if rich_shell <= resources <= rich_allowed:
        labels = [p['text'] for p in rich_nodes if p.get('name') == 'android.widget.TextView'
                  and p.get('text') and p.get('type') == 'android.widget.TextView']
        if labels:
            return dict(base, type='attachment', attachment_kind='card', display_texts=labels)
    image_nodes = [p for p in nodes if p.get('name') == PACKAGE + ':id/kj3']
    single_image = len(image_nodes) == 1 and image_nodes[0].get('type') == 'android.widget.ImageView'
    content_resources = resources - {PACKAGE + ':id/' + name for name in ('izi', 'izk', 'iuc')}
    content_resources -= {'android.widget.RelativeLayout', 'android.widget.LinearLayout'}
    compact_image = single_image and content_resources == {
        PACKAGE + ':id/' + name for name in ('cyi', 'ixq', 'j3n', 'ixa', 'kj3', 'j3b')
    }
    # The top edge can crop the sender label while keeping the image and
    # avatar visible. Keep the same metadata as for the complete image row.
    clipped_image = (at_top and single_image
                     and resources == {PACKAGE + ':id/' + name for name in
                                       ('cyi', 'ixq', 'j3b', 'j3o', 'ixb', 'ixa', 'kj3')})
    timed_image = (single_image and PACKAGE + ':id/iuc' in resources
                   and content_resources == {PACKAGE + ':id/' + name for name in
                                             ('cyi', 'ixq', 'j3b', 'j3o', 'ixb', 'ixa', 'kj3')})
    if ({PACKAGE + ':id/j77', PACKAGE + ':id/kj3'} <= resources or clipped_image or compact_image or timed_image
            or {PACKAGE + ':id/j4b', PACKAGE + ':id/j4a', PACKAGE + ':id/j4_'} <= resources):
        labels = [p['text'] for p in nodes if p.get('name') in (PACKAGE + ':id/j4a', PACKAGE + ':id/j4_')
                  and isinstance(p.get('text'), str) and p['text']]
        shape = 'card' if PACKAGE + ':id/j4b' in resources else 'visual'
        return dict(base, type='attachment', attachment_kind=shape, display_texts=labels)
    raise ReceiveError('chat_message_type_unsupported')


def extract_messages(tree, lead, *, activity=None,navigation_only=False):
    flat=flatten(tree)
    expected = lead.strip()
    titles = [p['text'].strip() for p in flat if p.get('name') == PACKAGE + ':id/o6j'
              and isinstance(p.get('text'), str)]
    group_labels = [expected]
    if activity == '.msg.controller.ExternalGroupMessageListActivity' and expected.endswith('群'):
        group_labels.append(expected[:-1])
    confirmed = len(titles) == 1 and (
        titles[0] == expected or activity in CHAT_LIST_ACTIVITIES
        and any(re.fullmatch(re.escape(label) + r'\s*[(（][0-9]+[)）]', titles[0]) for label in group_labels))
    composer = any(p.get('name') == PACKAGE + ':id/iu5' for p in flat)
    if not confirmed or not (composer or activity in CHAT_LIST_ACTIVITIES):
        raise ReceiveError('chat_identity_unconfirmed')
    lists=[];stack=[tree]
    while stack:
        n=stack.pop()
        if n.get('payload',{}).get('name')=='com.tencent.wework:id/j62':lists.append(n)
        stack.extend(n.get('children',[]))
    if len(lists)!=1 or not composer and lists[0].get('payload', {}).get('type') != 'android.widget.ListView':
        raise ReceiveError('chat_body_unconfirmed')
    body=lists[0];bp=dict(body['payload']);top=bp['pos'][1]-bp['size'][1]/2;bottom=bp['pos'][1]+bp['size'][1]/2
    if navigation_only:
        x,y=bp['pos'];width,height=bp['size']
        if (bp.get('visible')is not True or bp.get('type')not in
                ('android.widget.ListView','androidx.recyclerview.widget.RecyclerView')
                or not (0<width<=1 and 0<height<=1 and 0<=x-width/2<x+width/2<=1
                        and 0<=y-height/2<y+height/2<=1)):
            raise ReceiveError('chat_body_unconfirmed')
        # Navigation may pass an incomplete old viewport. This is never a
        # publishable message page; the final newest boundary must parse fully.
        bp['_navigation_signature']=json.dumps([{k:p.get(k)for k in ('name','text','pos','size')}
                                               for p in flatten(body)],sort_keys=True,ensure_ascii=False)
        return [],bp
    messages=[]
    for row in body.get('children',[]):
        nodes=flatten(row);texts=[p for p in nodes if p.get('name')=='com.tencent.wework:id/ith']
        avatars=[p for p in nodes if p.get('name')=='com.tencent.wework:id/j3b']
        if not texts:
            resources = {p.get('name') for p in nodes}
            rp=row.get('payload',{});ry=rp.get('pos',[0,.5])[1];rh=rp.get('size',[0,0])[1]
            if (not avatars and ry-rh/2<=top+.002 and PACKAGE+':id/j3i' in resources
                    and PACKAGE+':id/j3h' not in resources):
                rich=[];stack=[row]
                while stack:
                    node=stack.pop()
                    if node.get('payload',{}).get('name')==PACKAGE+':id/j3i':rich.append(node)
                    stack.extend(node.get('children',[]))
                if len(rich)!=1:raise ReceiveError('chat_rich_shape_unconfirmed')
                message=non_text_message(nodes,[],at_top=True,rich_nodes=flatten(rich[0]),pending_direction=True)
                if message.get('type')!='attachment' or message.get('attachment_kind')!='card':
                    raise ReceiveError('chat_rich_shape_unconfirmed')
                kinds=[n['payload'].get('name')for n in rich[0].get('children',[])
                       if n.get('payload',{}).get('visible')]
                box=rich[0]['payload']
                if (kinds in (['android.widget.ImageView','android.widget.TextView'],['android.widget.TextView'])
                        and box['pos'][1]-box['size'][1]/2<=top+.002
                        and box['pos'][1]+box['size'][1]/2<bottom-.002):
                    # The old edge exposes only a known rich suffix. It is
                    # not a message yet. Following rows must still overlap,
                    # and an oldest boundary cannot finish with this suffix.
                    bp['_deferred_top_rich']=True;continue
                if kinds!=['android.widget.TextView','android.widget.ImageView','android.widget.TextView']:
                    raise ReceiveError('chat_rich_shape_unconfirmed')
                bp.setdefault('_rich_rows',[]).append({'index':len(messages),'complete':True,
                    'box':rich[0]['payload'],'message':message,'avatar':None,'sender':[],'edge_top':True})
                bp.setdefault('_history_rows',[]).append({'index':len(messages),'box':dict(rp)})
                messages.append(message);continue
            if not composer and not avatars and activity in CHAT_LIST_ACTIVITIES:
                if {PACKAGE+':id/j52',PACKAGE+':id/j4z',PACKAGE+':id/j50'} <= resources:
                    labels=[p['text'] for p in nodes if p.get('name') in
                            {PACKAGE+':id/j52',PACKAGE+':id/j4z',PACKAGE+':id/j50'}
                            and isinstance(p.get('text'),str) and p['text']]
                elif {PACKAGE+':id/nwi',PACKAGE+':id/iy4',PACKAGE+':id/iy1'} <= resources:
                    labels=[p['text'] for p in nodes if isinstance(p.get('text'),str) and p['text']
                            and p.get('name')!=PACKAGE+':id/iuc']
                elif {PACKAGE+':id/j1b',PACKAGE+':id/j1d',PACKAGE+':id/j1f'} <= resources:
                    labels=[p['text'] for p in nodes if p.get('name') in
                            {PACKAGE+':id/j1b',PACKAGE+':id/j1d',PACKAGE+':id/j0e',PACKAGE+':id/j0k',PACKAGE+':id/j1f'}
                            and isinstance(p.get('text'),str) and p['text']]
                else:
                    labels=None
                if labels:
                    rp=row.get('payload',{});ry=rp.get('pos',[0,.5])[1];rh=rp.get('size',[0,0])[1]
                    if ry-rh/2<top-.002 or ry+rh/2>bottom+.002:
                        raise ReceiveError('chat_clipped_message_unresolved')
                    messages.append({'direction':'system','type':'system_card','content':'',
                                     'media_status':'not_collected','display_texts':labels})
                    continue
            if (not composer and not avatars and activity in CHAT_LIST_ACTIVITIES
                    and (PACKAGE+':id/cyi' in resources or resources.intersection({PACKAGE+':id/lob',PACKAGE+':id/pmh'}))):
                raise ReceiveError('chat_readonly_content_unavailable')
            # Known non-text rows produce typed metadata, never fake text.
            if avatars:
                rp=row.get('payload',{});ry=rp.get('pos',[0,.5])[1];rh=rp.get('size',[0,0])[1]
                names={p.get('name')for p in nodes}
                group_header = [p for p in nodes if p.get('name') == PACKAGE + ':id/ixq']
                message_nodes = names - {PACKAGE+':id/'+v for v in ('izi','izk','iuc')}
                message_nodes -= {'android.widget.RelativeLayout','android.widget.LinearLayout'}
                header_nodes = {PACKAGE+':id/'+v for v in ('cyi','ixq','j3b','j3o','j77')} | {'android.widget.TextView'}
                card_shell = {PACKAGE+':id/'+v for v in ('ixb','ixa','j4b')}
                compact_card = {PACKAGE+':id/'+v for v in ('cyi','ixq','j3n','ixa','j4b','j3b')}
                card_boxes = [p for p in nodes if p.get('name') == PACKAGE + ':id/j4b']
                header_is_clipped = (message_nodes == header_nodes and len(group_header) == 1
                                     and 0 < group_header[0].get('size', [0,0])[1] <= .03
                                     and 0 < avatars[0].get('size', [0,0])[1] <= .03)
                card_is_clipped = False
                if (message_nodes - {PACKAGE+':id/j4a'} in (header_nodes | card_shell, compact_card)
                        and len(card_boxes) == 1):
                    box = card_boxes[0]
                    height = box.get('size', [0,0])[1]
                    card_is_clipped = 0 < height and box.get('pos', [0,0])[1] + height / 2 >= bottom - .002
                quote_shell = {PACKAGE+':id/'+v for v in ('ixb','ixa','ibi','itm','iuo','kzk','iul','kzl')}
                quote_allowed=header_nodes|quote_shell|{PACKAGE+':id/kzj',PACKAGE+':id/j4_'}
                quote_boxes = [p for p in nodes if p.get('name') == PACKAGE + ':id/iuo']
                quote_is_clipped = (header_nodes|quote_shell <= message_nodes <= quote_allowed and len(quote_boxes) == 1
                                    and 0 < quote_boxes[0]['size'][1]
                                    and quote_boxes[0]['pos'][1] + quote_boxes[0]['size'][1] / 2 >= bottom - .002)
                empty_boxes=[p for p in nodes if p.get('name')==PACKAGE+':id/itm']
                empty_bubble_is_clipped=(message_nodes==header_nodes|{PACKAGE+':id/'+v for v in ('ixb','ixa','ibi','itm')}
                    and len(empty_boxes)==1 and 0<empty_boxes[0]['size'][1]<=.015
                    and empty_boxes[0]['pos'][1]+empty_boxes[0]['size'][1]/2>=bottom-.002)
                mini_shell = {PACKAGE+':id/'+v for v in ('cyi','ixq','j3n','ixa','iv1','j3b')}
                mini_header = {PACKAGE+':id/gbt', PACKAGE+':id/nw4'}
                mini_boxes = [p for p in nodes if p.get('name') == PACKAGE + ':id/iv1']
                mini_is_clipped = (message_nodes in (mini_shell, mini_shell | mini_header) and len(mini_boxes) == 1
                                   and 0 < mini_boxes[0]['size'][1]
                                   and mini_boxes[0]['pos'][1] + mini_boxes[0]['size'][1] / 2 >= bottom - .002)
                wechat_base=header_nodes|{PACKAGE+':id/'+v for v in ('ixb','ixa','j1k','hpo')}
                wechat_allowed=wechat_base|{PACKAGE+':id/'+v for v in ('nw4','e2r','khm','iza','iye','iyf')}
                wechat_boxes=[p for p in nodes if p.get('name')==PACKAGE+':id/hpo']
                wechat_is_clipped=(wechat_base<=message_nodes<=wechat_allowed
                                   and PACKAGE+':id/iyf'not in names and len(wechat_boxes)==1
                                   and wechat_boxes[0]['pos'][1]+wechat_boxes[0]['size'][1]/2>=bottom-.002)
                contact_core={PACKAGE+':id/'+v for v in ('cyi','ixq','j3b','ixa','itm','kee')}
                contact_allowed=contact_core|{PACKAGE+':id/'+v for v in
                    ('j3n','j3o','ixb','j77','ker','ken','kep','keq','kek','pg3','bqy','bqz','br0','bab','iye')}
                contact_allowed|={'android.widget.TextView','android.widget.ImageView'}
                contact_boxes=[p for p in nodes if p.get('name')==PACKAGE+':id/itm']
                contact_is_clipped=(contact_core<=message_nodes<=contact_allowed
                                    and len(contact_boxes)==1
                                    and contact_boxes[0]['pos'][1]+contact_boxes[0]['size'][1]/2>=bottom-.002)
                if (len(avatars) == 1 and ry+rh/2 >= bottom-.002
                        and (header_is_clipped or card_is_clipped or quote_is_clipped or empty_bubble_is_clipped or mini_is_clipped
                             or wechat_is_clipped or contact_is_clipped)):
                    # The next viewport must expose a row clipped at this edge.
                    # The latest boundary still requires the complete row.
                    bp['_deferred_bottom_card']=True;continue
                top_card_shell = {PACKAGE+':id/'+v for v in ('cyi','ixq','j3n','iup','izm','ixa','j4b','j4_','j3b')}
                if (message_nodes == top_card_shell and len(avatars) == len(card_boxes) == 1
                        and ry-rh/2 <= top+.002 and 0 < avatars[0]['size'][1] <= .02
                        and card_boxes[0]['pos'][1] - card_boxes[0]['size'][1]/2 <= top+.002):
                    bp['_deferred_top_card']=True;continue
                if (len(avatars) == 1
                        and names == {'com.tencent.wework:id/cyi', 'com.tencent.wework:id/ixq', 'com.tencent.wework:id/j3b'}
                        and ry-rh/2 <= top+.002 and ry+rh/2 <= top+.02
                        and 0 < avatars[0].get('size', [0, 0])[1] <= .002):
                    # Only a sliver of an avatar survived clipping at the old edge.
                    bp['_deferred_top_avatar'] = True
                    continue
                if ({'com.tencent.wework:id/iv1','com.tencent.wework:id/nw4','com.tencent.wework:id/dzm'}<=names
                        and 'com.tencent.wework:id/iyf'not in names and ry+rh/2>=bottom-.002):
                    # The card label has scrolled below the viewport. An older
                    # overlap can omit this already-read row; a latest boundary
                    # must refuse it, so a newest partial card cannot disappear.
                    bp['_deferred_bottom_card']=True;continue
                rich=[];wechat=[];stack=[row]
                while stack:
                    n=stack.pop()
                    if n.get('payload',{}).get('name')==PACKAGE+':id/j3i':rich.append(n)
                    if n.get('payload',{}).get('name')==PACKAGE+':id/hpo':wechat.append(n)
                    stack.extend(n.get('children',[]))
                rich_nodes=flatten(rich[0]) if len(rich)==1 else ()
                message=non_text_message(nodes, avatars, at_top=ry-rh/2 <= top+.002,
                                         rich_nodes=rich_nodes,
                                         wechat_nodes=flatten(wechat[0]) if len(wechat)==1 else ())
                if rich_nodes:
                    children=[n['payload'] for n in rich[0].get('children',[])
                              if n.get('payload',{}).get('visible')]
                    kinds=[n.get('name') for n in children]
                    complete=kinds==['android.widget.TextView','android.widget.ImageView','android.widget.TextView']
                    box=rich[0]['payload']
                    bp.setdefault('_rich_rows',[]).append({'index':len(messages),'complete':complete,
                        'box':box,'message':message,'avatar':dict(avatars[0]),
                        'sender':[p.get('text')for p in nodes if p.get('name')=='android.widget.TextView'
                                  and p.get('text') and p not in rich_nodes]})
                    if not complete and ry+rh/2 < bottom-.002:
                        raise ReceiveError('chat_rich_shape_unconfirmed')
                # A late participant heading can wrap to a second line. The
                # unchanged preview and the following row then move together;
                # the outer row/card top does not include that added height.
                card_boxes=[p for p in nodes if p.get('name')==PACKAGE+':id/j4_']
                bp.setdefault('_history_rows',[]).append({'index':len(messages),'box':dict(rp),
                    'motion_box':dict(card_boxes[0]) if len(card_boxes)==1 else dict(rp)})
                messages.append(message)
            continue
        # Keep edge text as a pending observation until an overlapping page
        # exposes its avatar; it cannot pass Ledger.accept with direction=None.
        rp=row.get('payload',{});ry=rp.get('pos',[0,.5])[1];rh=rp.get('size',[0,0])[1]
        if len(texts)==1 and not avatars and (ry-rh/2<=top+.002 or ry+rh/2>=bottom-.002):
            text=texts[0].get('text')
            if not isinstance(text,str)or not text:raise ReceiveError('chat_text_empty')
            messages.append({'direction':None,'type':'text','content':text});continue
        if len(texts)!=1 or len(avatars)!=1:raise ReceiveError('chat_row_shape_unknown')
        p=texts[0];a=avatars[0];y=p['pos'][1];h=p['size'][1]
        if h>bottom-top:raise ReceiveError('chat_oversize_text_requires_reconciliation')
        if y-h/2<top-.002 or y+h/2>bottom+.002:continue  # clipped body is not full text
        x=a['pos'][0]
        if not (x<.2 or x>.8):raise ReceiveError('chat_direction_unconfirmed')
        text=p.get('text')
        if not isinstance(text,str) or not text:raise ReceiveError('chat_text_empty')
        bp.setdefault('_history_rows',[]).append({'index':len(messages),'box':dict(rp),'motion_box':dict(p)})
        messages.append({'direction':'inbound'if x<.2 else'outbound','type':'text','content':text})
    return messages,bp


def rich_expansion_neighbors(tree):
    """Keep the observed neighbors of one collapsed first row, before a tap.

    The removed row is NOT a parsed/publishable message. Its complete first
    text, sender and unchanged avatar geometry identify the controlled inline
    expansion; only the later complete rich row can enter history.
    """
    clone=json.loads(json.dumps(tree));stack=[clone];bodies=[]
    while stack:
        node=stack.pop()
        if node.get('payload',{}).get('name')==PACKAGE+':id/j62':bodies.append(node)
        stack.extend(node.get('children',[]))
    if len(bodies)!=1:return None
    body=bodies[0];rows=body.get('children',[])
    if not rows:return None
    nodes=flatten(rows[0]);avatars=[p for p in nodes if p.get('name')==PACKAGE+':id/j3b']
    expand=[p for p in flatten(clone)if p.get('name')==PACKAGE+':id/j3h']
    rich=[];stack=[rows[0]]
    while stack:
        node=stack.pop()
        if node.get('payload',{}).get('name')==PACKAGE+':id/j3i':rich.append(node)
        stack.extend(node.get('children',[]))
    if len(avatars)!=1 or len(expand)!=1 or len(rich)!=1:return None
    # Reuse the strict known collapsed shape; unfamiliar content is not an
    # expansion bridge, even if it happens to expose an expand control.
    try:non_text_message(nodes,avatars,rich_nodes=flatten(rich[0]))
    except ReceiveError as exc:
        if str(exc)!='chat_rich_expansion_required':return None
    else:return None
    avatar=avatars[0];top=body['payload']['pos'][1]-body['payload']['size'][1]/2
    if avatar['pos'][1]-avatar['size'][1]/2<=top+.002:return None
    labels=[p['text']for p in flatten(rich[0])if p.get('name')=='android.widget.TextView'and p.get('text')]
    if len(labels)!=1 or len(labels[0])<100:return None
    evidence={'avatar':dict(avatar),'prefix':labels[0],
              'sender':[p.get('text')for p in nodes if p.get('name')=='android.widget.TextView'
                        and p.get('text')and p not in flatten(rich[0])]}
    body['children']=rows[1:]
    return clone,evidence


class PreviewTurnBusy(ReceiveError):
    def __init__(self):
        super().__init__('chat_device_busy')


class LocalPhone(LocalAdb):
    reader_owners = {}

    def __init__(self, phone, mutex_dir, developer_ledger):
        super().__init__(phone);self.mutex_dir=Path(mutex_dir);self.developer_ledger=Path(developer_ledger)
        self.lock=None;self.ports=[];self.reader_pid='';self.reader_birth='';self.reader_started=False
        self.hierarchy_recovery_used = False
        self.native_snapshot_path = None

    def set_receive_target(self,identity):
        self.receive_target = dict(identity)
        self.opening_recent_title = None
        self.verified_short_title = None

    def display_title(self,key):
        target=getattr(self,'receive_target',None)
        return target['user_name']if target and target['key']==key else key

    def messages(self, tree, key):
        try:
            result=self.read_messages_for_title(tree, self.display_title(key));self.last_shape=None;return result
        except ReceiveError:
            try:self.last_shape=shape_observation(tree)
            except Exception:self.last_shape=None
            raise

    def read_messages_for_title(self, tree, title, *,navigation_only=False):
        options={'navigation_only':True}if navigation_only else {}
        try:
            return extract_messages(tree, title,**options)
        except ReceiveError as exc:
            if str(exc) != 'chat_identity_unconfirmed':
                raise
            package, activity = self.resumed_activity()
            if package == PACKAGE and activity in CHAT_LIST_ACTIVITIES:
                try:
                    return extract_messages(tree, title, activity=activity,**options)
                except ReceiveError as activity_error:
                    if str(activity_error) != 'chat_identity_unconfirmed':
                        raise
                    target = getattr(self, 'receive_target', {})
                    prefix = target.get('unique_short_title')
                    identity = title, activity
                    short_activity = (activity == '.msg.controller.ExternalWechatUserMessageListActivity'
                                      if target.get('short_title_kind') == 'wechat' else activity in TRUNCATED_CHAT_ACTIVITIES)
                    if (short_activity and prefix and target.get('user_name') == title
                            and (getattr(self, 'opening_recent_title', None) == title
                                 or getattr(self, 'verified_short_title', None) == identity)):
                        headers = [p['text'].strip() for p in flatten(tree)
                                   if p.get('name') == PACKAGE + ':id/o6j' and isinstance(p.get('text'),str)]
                        if headers == [prefix]:
                            messages = extract_messages(tree, prefix, activity=activity,**options)
                            self.verified_short_title = identity
                            return messages
                    raise
            raise

    def guard(self):
        self.check()
        if self.lock is None or time.monotonic()>self.deadline:raise ReceiveError('chat_device_lease_expired')
        ledger=json.loads(self.developer_ledger.read_text())
        if not developer_available(ledger,self.phone):
            raise ReceiveError('local_developer_task_busy')
        return True

    @contextlib.contextmanager
    def device_lock(self, *, preview_wait=None, inspect_preview_cleanup=False):
        # The turn file only orders admission. A waiting preview never
        # interrupts the current physical lease. On process exit both flocks
        # are released by the kernel.
        with (self.mutex_dir / (self.phone + '.preview-turn')).open('a') as turn:
            try:
                mode = fcntl.LOCK_EX if preview_wait is not None else fcntl.LOCK_SH
                fcntl.flock(turn, mode | fcntl.LOCK_NB)
            except BlockingIOError:
                raise PreviewTurnBusy() from None
            deadline = time.monotonic() + (preview_wait or 0)
            with (self.mutex_dir / (self.phone + '.lock')).open('a') as device_lock:
                while True:
                    try:
                        fcntl.flock(device_lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
                        break
                    except BlockingIOError:
                        if preview_wait is None or time.monotonic() >= deadline:
                            raise ReceiveError('chat_device_busy') from None
                        time.sleep(.1)
                if preview_wait is None:
                    fcntl.flock(turn, fcntl.LOCK_UN)
                with self.device_lease(device_lock, inspect_preview_cleanup=inspect_preview_cleanup):
                    yield

    @contextlib.contextmanager
    def device_lease(self, device_lock, *, inspect_preview_cleanup):
        self.lock = device_lock
        self.deadline=time.monotonic()+120
        self._slow_history_budget=False
        try:
            self.guard()
            if self.preview_fence.exists() and not inspect_preview_cleanup:
                raise ReceiveError('chat_reader_cleanup_unconfirmed')
            yield
        finally:
            self.lock=None

    @property
    def preview_fence(self):
        # Same directory and phone mapping as the shared lock. Only its holder
        # creates/removes this marker; it survives process death or failed cleanup.
        return self.mutex_dir / (self.phone + '.preview-cleanup')

    @contextlib.contextmanager
    def session(self, *, foreground_list=False):
        with self.device_lock(), self.reader(foreground_list=foreground_list):
            yield self

    @contextlib.contextmanager
    def reader(self, *, foreground_list=False):
        try:
            self.setup(foreground_list=foreground_list)
            yield
        finally:
            self.cleanup()

    def badge_hint(self):
        if self.resumed_activity() != MESSAGE_ACTIVITY:
            return ()
        if not re.search(r'(?m)^\s*mWakefulness=Awake\s*$', self.shell('dumpsys power')):
            return ()
        hint = native_badge_rows(self.badge_native_tree())
        if not hint or self.resumed_activity() != MESSAGE_ACTIVITY:
            return ()
        return hint if self.monitor_keyguard() == 'nonsecure_clear' else ()

    def badge_native_tree(self):
        from resource_profile import badge_dump
        build = self.wecom_build()
        return badge_dump(self.shell(
            r"dumpsys activity top | sed -n '/^  ACTIVITY com\.tencent\.wework\//,/^TASK /p'"
        ), build)

    def wecom_build(self):
        from resource_profile import RECEIVE_BUILD, verified_build
        build = verified_build(self.shell('dumpsys package com.tencent.wework'))
        if (build == RECEIVE_BUILD) != (self.phone in WECOM_86656_TEST_DEVICES):
            raise ReceiveError('chat_wecom_build_unsupported')
        return build

    def monitor_keyguard(self):
        from wecom_startup_guards import keyguard_state
        return keyguard_state(self.shell('dumpsys window policy'), 0)

    def monitor_power(self):
        raw = self.shell('dumpsys power')
        states = re.findall(r'(?m)^\s*mWakefulness=(Awake|Asleep|Dozing)\s*$', raw)
        changing = re.findall(r'(?m)^\s*mWakefulnessChanging=(true|false)\s*$', raw)
        age = re.findall(r'(?m)^\s*(?:lastUserActivityTime|mLastUserActivityTime)=\d+ \((\d+) ms ago\)\s*$', raw)
        return (states[0] if len(states) == 1 and changing == ['false'] else None,
                int(age[0]) if len(age) == 1 else 0)

    def monitor_focus(self):
        return focused_component(self.shell("dumpsys window | sed -n '/mCurrentFocus=/p'"))

    def monitor_context(self, expected, *, require_idle=False):
        power, age = self.monitor_power()
        if (power != 'Awake' or (require_idle and age < BADGE_IDLE_MS)
                or self.monitor_keyguard() != 'nonsecure_clear'
                or self.resumed_activity() != expected or self.monitor_focus() != expected):
            raise ReceiveError('chat_badge_context_changed')
        self.guard()

    def badge_probe(self):
        power, age = self.monitor_power()
        if power is None:
            return 'waiting_display', None
        keyguard = self.monitor_keyguard()
        if keyguard not in ('nonsecure_clear', 'nonsecure_showing'):
            return 'waiting_unlock', None
        if power != 'Awake' or keyguard == 'nonsecure_showing':
            return 'needs_wake', None
        activity = self.resumed_activity()
        if activity != self.monitor_focus():
            return 'waiting_window', None
        if activity == MESSAGE_ACTIVITY:
            hint = native_badge_list(self.badge_native_tree())
            if hint is not None:
                return 'message_list', hint
        if activity == LAUNCH_ACTIVITY or age < BADGE_IDLE_MS:
            return 'waiting_idle', None
        return 'needs_navigation', activity

    def restore_badge_page(self, state, activity):
        # Do not bring another screen forward while an independent reader owns it.
        self.require_reader_idle()
        if state == 'needs_wake':
            power, _ = self.monitor_power()
            keyguard = self.monitor_keyguard()
            if power not in ('Awake', 'Asleep', 'Dozing') or keyguard not in ('nonsecure_clear', 'nonsecure_showing'):
                return 'waiting_unlock' if keyguard not in ('nonsecure_clear', 'nonsecure_showing') else 'waiting_display'
            self.guard()
            if power != 'Awake':
                self.shell('input keyevent 224')
                for _ in range(5):
                    time.sleep(.25)
                    if self.monitor_power()[0] == 'Awake':
                        break
                else:
                    return 'wake_unconfirmed'
            keyguard = self.monitor_keyguard()
            if keyguard == 'nonsecure_showing':
                self.guard()
                self.shell('wm dismiss-keyguard')
                for _ in range(5):
                    time.sleep(.25)
                    if self.monitor_keyguard() == 'nonsecure_clear':
                        break
                else:
                    return 'waiting_unlock'
            elif keyguard != 'nonsecure_clear':
                return 'waiting_unlock'
            return 'display_awake'
        if state != 'needs_navigation' or activity is None:
            raise ReceiveError('chat_badge_context_changed')
        if activity[0] != PACKAGE:
            homes = re.findall(r'(?m)^([\w.]+)/([\w.$]+)$', self.shell(HOME_COMPONENT))
            if len(homes) != 1 or activity_component(*homes[0]) != activity or activity[0] == 'android':
                return 'waiting_other_app'
            self.monitor_context(activity, require_idle=True)
            self.shell('am start --user 0 -n com.tencent.wework/.launch.LaunchSplashActivity')
            return 'opening_wecom'
        # Recheck the list once more before restarting a main activity whose tab may have changed.
        if activity == MESSAGE_ACTIVITY and native_badge_list(self.badge_native_tree()) is not None:
            return 'message_list'
        self.monitor_context(activity, require_idle=True)
        result = self.shell('am force-stop --user 0 com.tencent.wework && '
                            'am start --user 0 -n com.tencent.wework/.launch.LaunchSplashActivity')
        if re.search(r'\b(?:error|exception|denial|failure)\b', result, re.I):
            raise ReceiveError('chat_wecom_restart_failed')
        return 'restarting_wecom'

    def resumed_activity(self):
        raw=self.shell('dumpsys activity activities')
        matches=re.findall(r'(?:mResumedActivity|ResumedActivity|topResumedActivity).*?u(\d+) ([A-Za-z0-9_.]+)/(\S+)',raw)
        if not matches or matches[-1][0]!='0':raise ReceiveError('chat_android_user_unconfirmed')
        return activity_component(matches[-1][1], matches[-1][2].rstrip('}'))

    def foreground(self):
        return self.resumed_activity()[0]

    def wait_for_wecom(self):
        deadline = min(self.deadline, time.monotonic() + 5)
        while True:
            self.guard()
            package, activity = self.resumed_activity()
            if package == PACKAGE and activity.startswith('.login.controller.'):
                raise ReceiveError('chat_wecom_login_required')
            if (package == PACKAGE and not activity.endswith('.LaunchSplashActivity')
                    and self.monitor_focus()==(package,activity)):
                return
            if time.monotonic() >= deadline:
                raise ReceiveError('chat_wrong_foreground')
            time.sleep(.25)

    def wake(self):
        self.guard()
        from wecom_startup_guards import keyguard_state
        state=keyguard_state(self.shell('dumpsys window policy'),0)
        if state not in ('nonsecure_clear','nonsecure_showing'):raise ReceiveError('chat_unlock_requires_user')
        power=self.shell('dumpsys power');match=re.search(r'mWakefulness=(\w+)',power)
        self.wake_before=match[1]if match else'unknown'
        if re.search(r'mWakefulness=(?:Asleep|Dozing)\b',power):
            self.shell('input keyevent 224')
        self.shell('wm dismiss-keyguard')

    def require_reader_idle(self):
        from wecom_cleanup import MAIN, TEST

        for process in ('io.appium.uiautomator2.server', 'com.github.uiautomator', 'uiautomator'):
            if self.shell('pidof ' + process).strip():
                raise ReceiveError('chat_device_busy')
        main = self.reader_processes(MAIN)
        if self.reader_processes(TEST):
            raise ReceiveError('chat_reader_already_running')
        if main:
            if not self.recover_owned_reader(main):
                raise ReceiveError('chat_reader_already_running')
        else:
            self.reader_owners.pop(self.serial, None)

    def device_forwards(self):
        return [tuple(line.split()) for line in self.wire(host='host:list-forward').splitlines()
                if line.startswith(self.serial + ' ')]

    def recover_owned_reader(self, pids):
        from wecom_cleanup import MAIN, TEST

        self.guard()
        owner = self.reader_owners.get(self.serial)
        if not owner or owner[0] != self.identity or pids != [owner[1]] or self.device_forwards():
            return False
        if self.reader_processes(MAIN) != pids or self.start_token(owner[1]) != owner[2]:
            return False
        self.reader_owners.pop(self.serial, None)
        self.shell('am force-stop --user 0 ' + MAIN)
        return not self.reader_processes(MAIN) and not self.reader_processes(TEST)

    def reader_processes(self, package):
        from wecom_cleanup import parse_pids, pid_command

        ids = set(parse_pids(self.shell(pid_command(package))))
        leaders = set()
        for pid in ids:
            # Some Android builds return worker TIDs as well as process PIDs.
            # Collapse only threads whose leader is present in the same proof.
            status = self.shell("sed -n '/^Tgid:/p;/^Pid:/p' /proc/" + pid + '/status')
            match = re.fullmatch(r'Tgid:\s*([1-9]\d*)\s*\nPid:\s*' + pid + r'\s*', status)
            if match is None or match[1] not in ids:
                raise ReceiveError('chat_reader_pid_unknown')
            leaders.add(match[1])
        return sorted(leaders)

    def remember_reader(self):
        ids = self.reader_processes('com.netease.open.pocoservice')
        if len(ids) > 1:
            raise ReceiveError('chat_reader_pid_unknown')
        if ids:
            pid = ids[0]
            self.reader_pid, self.reader_birth = pid, self.start_token(pid)
            if hasattr(self, 'serial'):
                self.reader_owners[self.serial] = (self.identity, pid, self.reader_birth)
        return bool(ids)

    def remember_instrumentation_replacement(self):
        from wecom_cleanup import MAIN

        # Android replaces the TestActivity PID when it starts instrumentation.
        # On startup failure, only adopt that replacement while our launch
        # stream and exact forwards still belong to this device lease.
        if not getattr(self, 'instrument', None) or self.instrument.fileno() < 0:
            return
        current = self.reader_processes(MAIN)
        if len(current) != 1 or current == [self.reader_pid]:
            return
        expected = {(self.serial, 'tcp:' + str(port), 'tcp:' + str(remote))
                    for port, remote in self.ports}
        if len(expected) != 2 or set(self.device_forwards()) != expected:
            return
        raw = self.shell("dumpsys activity processes | sed -n '/^  Active instrumentation:/,/^  [^ ]/p'")
        runner = MAIN + '/androidx.test.runner.AndroidJUnitRunner'
        entries = re.split(r'(?m)^    Instrumentation #\d+: ', raw)[1:]
        if len(entries) != 1 or f'mClass=ComponentInfo{{{runner}}} mFinished=false' not in entries[0]:
            return
        pids = re.findall(r'(?m)^        #\d+: ProcessRecord\{\S+ ([1-9]\d*):'
                          + re.escape(MAIN) + r'/u0a\d+\}', entries[0])
        if pids != current:
            return
        birth = self.start_token(current[0])
        if self.reader_processes(MAIN) == current:
            self.reader_pid, self.reader_birth = current[0], birth
            self.reader_owners[self.serial] = (self.identity, self.reader_pid, birth)

    def setup(self, *, foreground_list=False, resume_activity=None):
        self.require_reader_idle()
        expected = MESSAGE_ACTIVITY if foreground_list else resume_activity
        if foreground_list:
            if self.resumed_activity() != expected:
                raise ReceiveError('chat_wrong_foreground')
        elif resume_activity is not None:
            self.monitor_context(resume_activity)
        else:
            self.wake()
            try:
                current = self.resumed_activity()
            except ReceiveError as exc:
                if str(exc) != 'chat_android_user_unconfirmed':
                    raise
                current = None
            if current and current[0] == PACKAGE and current[1].startswith('.login.controller.'):
                raise ReceiveError('chat_wecom_login_required')
            if self.phone in NATIVE_SNAPSHOT_TARGETS | POCO_GESTURE_ISOLATION_TARGETS:
                # Open WeCom before Poco starts so the initial app transition
                # does not overlap the reader or disturb an account login.
                if current is None or current[0] != PACKAGE:
                    self.shell('am start --user 0 -n com.tencent.wework/.launch.LaunchSplashActivity')
                self.wait_for_wecom()
                expected = self.resumed_activity()
                if expected[1].startswith('.login.controller.'):
                    raise ReceiveError('chat_wecom_login_required')
                self.monitor_context(expected)
        if self.phone in NATIVE_SNAPSHOT_TARGETS:
            return
        for remote in (10080,10081):
            port=int(self.wire(host='host-serial:'+self.serial+':forward:tcp:0;tcp:'+str(remote)));self.ports.append((port,remote))
        self.reader_started=True
        self.shell('am start -n com.netease.open.pocoservice/.TestActivity')
        until=time.monotonic()+3
        while not self.remember_reader():
            if time.monotonic() >= until:
                raise ReceiveError('chat_reader_pid_unknown')
            time.sleep(.1)
        self.instrument=self.wire(shell='am instrument -w -e debug false -e class com.netease.open.pocoservice.InstrumentedTestAsLauncher com.netease.open.pocoservice/androidx.test.runner.AndroidJUnitRunner',stream=True)
        import urllib.request
        until=time.monotonic()+15
        while True:
            try:
                with urllib.request.build_opener(urllib.request.ProxyHandler({})).open('http://127.0.0.1:'+str(self.ports[0][0])+'/uiautomation/connectionState',timeout=1)as r:
                    if json.load(r).get('connected')is True:break
            except Exception:pass
            if time.monotonic()>until:raise ReceiveError('chat_reader_start_timeout')
            time.sleep(.25)
        if not self.remember_reader():
            raise ReceiveError('chat_reader_pid_unknown')
        import poco.drivers.android.uiautomation as u
        from wecom_rpc_session import LocalRpcSession
        from wecom_rpc_budget import bound_rpc_transport
        self.client=u.AndroidRpcClient('http://127.0.0.1:'+str(self.ports[1][0]));self.client.set_timeout(3)
        self.rpc=LocalRpcSession(self.client);bound_rpc_transport(self.client,6)
        remote=self.client.remote('poco-uiautomation-framework')
        agent=u.PocoAgent(u.RemotePocoHierarchy(remote.dumper,remote.selector,remote.attributor),remote.inputer,u.ScreenWrapper(remote.screen),None)
        self.poco=u.Poco(agent)
        self.guard()
        if expected is not None:
            active = self.resumed_activity()
            if active == ('com.netease.open.pocoservice', '.TestActivity'):
                self.shell('input keyevent 4')
                time.sleep(.4)
            if foreground_list:
                if self.resumed_activity() != expected:
                    raise ReceiveError('chat_wrong_foreground')
            else:
                self.monitor_context(expected)
            return
        self.shell('am start --user 0 -n com.tencent.wework/.launch.LaunchSplashActivity');time.sleep(1)
        self.wait_for_wecom()

    def tree(self):
        from wecom_rpc_budget import RpcDeliveryUnknown, rpc_failure_details

        self.guard()
        expected = self.resumed_activity()
        if expected[0] != PACKAGE:
            raise ReceiveError('chat_wrong_foreground')
        if expected[1].startswith('.login.controller.'):
            raise ReceiveError('chat_wecom_login_required')
        if self.phone in NATIVE_SNAPSHOT_TARGETS:
            build = self.wecom_build()
            for attempt in range(2):
                self.monitor_context(expected)
                screen = self.screen_size()
                raw = self.native_snapshot()
                self.monitor_context(expected)
                try:
                    if self.wecom_build() != build:
                        raise ReceiveError('chat_wecom_build_changed')
                    return native_xml_tree(raw, screen, build=build)
                except ReceiveError as exc:
                    if attempt or str(exc) != 'chat_native_hierarchy_unavailable':
                        raise
        try:
            return self.poco.agent.hierarchy.dump()
        except RpcDeliveryUnknown as exc:
            if (self.phone not in POCO_GESTURE_ISOLATION_TARGETS or self.hierarchy_recovery_used
                    or rpc_failure_details(exc.__cause__)['reason'] != 'read_timeout'):
                raise
            self.hierarchy_recovery_used = True
            self.monitor_context(expected)
            self.retire_reader()
            self.setup(resume_activity=expected)
            self.guard()
            return self.poco.agent.hierarchy.dump()

    def native_snapshot(self):
        self.guard()
        if self.native_snapshot_path is None:
            asset = Path(__file__).with_name('wecom-window-snapshot.jar').read_bytes()
            if hashlib.sha256(asset).hexdigest() != NATIVE_SNAPSHOT_SHA256:
                raise ReceiveError('chat_native_snapshot_hash_mismatch')
            remote = '/data/local/tmp/pc-wecom-snapshot-' + uuid.uuid4().hex + '.jar'
            self.native_snapshot_path = remote
            encoded = base64.b64encode(asset).decode('ascii')
            result = self.shell(f"umask 077; printf %s '{encoded}' | base64 -d > {remote}"
                                f" && chmod 400 {remote} && sha256sum {remote}")
            if result.split() != [NATIVE_SNAPSHOT_SHA256, remote]:
                raise ReceiveError('chat_native_snapshot_stage_failed')
        remote = self.native_snapshot_path
        return self.shell(f'CLASSPATH={remote}:/system/framework/uiautomator.jar '
                          '/system/bin/timeout 8 /system/bin/app_process /system/bin WecomWindowSnapshot')

    def screen_size(self):
        raw = self.shell('wm size')
        sizes = re.findall(r'(?m)^(?:Physical|Override) size: ([1-9]\d*)x([1-9]\d*)\s*$', raw)
        if not sizes:
            raise ReceiveError('chat_screen_size_unknown')
        return tuple(map(int, sizes[-1]))

    def tap(self, expected, *, recent_row=False, unread_signature=None):
        self.guard()
        tree = self.tree()
        nodes = flatten(tree)
        if recent_row:
            actual=recent_named_row(tree,expected.get('text'))
            if actual!=expected:raise ReceiveError('chat_element_changed')
        if unread_signature is not None and visible_badged_rows(tree).get(expected.get('text')) != (expected, unread_signature):
            raise ReceiveError('chat_element_changed')
        tab=(expected.get('name')=='com.tencent.wework:id/ibi'and expected.get('text')=='消息'and expected.get('pos',[0,0])[1]>.94)
        if not recent_row and not tab and expected.get('name')not in ('com.tencent.wework:id/o7a','com.tencent.wework:id/m0f','com.tencent.wework:id/mid1Txt'):
            raise ReceiveError('chat_navigation_action_forbidden')
        matches=[p for p in nodes if all(p.get(k)==expected.get(k)for k in ('name','text','pos','size'))]
        if len(matches)!=1 or not matches[0].get('enabled'):raise ReceiveError('chat_element_changed')
        if expected.get('text')in ('发送','发送添加邀请','保存','完成','呼叫'):raise ReceiveError('chat_send_forbidden')
        x, y = expected['pos']
        width, height = self.screen_size()
        self.guard()
        if unread_signature is not None:
            self.monitor_context(MESSAGE_ACTIVITY)
        command = f'input tap {round(x * width)} {round(y * height)}'
        if recent_row and self.phone == '204' and self.phone not in NATIVE_SNAPSHOT_TARGETS:
            self.tap_recent_between_readers(command)
        else:
            self.shell(command)
            time.sleep(.5)

    def tap_recent_between_readers(self, command):
        self.monitor_context(MESSAGE_ACTIVITY)
        self.retire_reader()
        self.require_reader_idle()
        self.monitor_context(MESSAGE_ACTIVITY)
        self.shell(command)
        until = min(self.deadline, time.monotonic() + 5)
        while True:
            self.guard()
            current = self.resumed_activity()
            if current[0] == PACKAGE and current[1] in (CHAT_LIST_ACTIVITIES | SYSTEM_ENTRY_ACTIVITIES):
                self.setup(resume_activity=current)
                return
            if current != MESSAGE_ACTIVITY or time.monotonic() >= until:
                raise ReceiveError('chat_identity_unconfirmed')
            time.sleep(.25)

    def go_home(self, *, after_read=False):
        self.verified_short_title = None
        for _ in range(6):
            if after_read:
                self.guard()
                package, activity = self.resumed_activity()
                if package == PACKAGE and activity in CHAT_RETURN_ACTIVITIES:
                    self.shell('input keyevent 4')
                    time.sleep(.4)
                    continue
            tree=self.tree()
            flat=flatten(tree)
            if is_home(flat):return tree
            tabs=[p for p in flat if p.get('name')=='com.tencent.wework:id/ibi'and p.get('text')=='消息'and p.get('pos',[0,0])[1]>.94]
            if len(tabs)==1 and not any(p.get('name')in ('com.tencent.wework:id/m0f','com.tencent.wework:id/iu5')for p in flat):
                self.tap(tabs[0]);continue
            self.guard();self.shell('input keyevent 4');time.sleep(.4)
        raise ReceiveError('chat_home_navigation_failed')

    def open_chat(self, lead):
        target=getattr(self,'receive_target',None)
        if getattr(self, 'phone', None) in WECOM_86656_TEST_DEVICES:
            if not target or target.get('key') != lead or target.get('conversation_kind') != 'wechat':
                raise ReceiveError('chat_search_kind_changed')
            return self.open_nonsearchable_recent_entry(target['user_name'], wechat_only=True)
        if target and target['key']==lead and target['lead_id']is None:
            return self.open_named_chat(target['user_name'])
        query = target['lead_id'] if target and target['key'] == lead else lead
        if not re.fullmatch(r'[1-9][0-9]{0,18}',query):raise ReceiveError('chat_lead_invalid')
        flat=flatten(self.go_home())
        search=[p for p in flat if p.get('name')=='com.tencent.wework:id/o7a']
        if len(search)!=1:raise ReceiveError('chat_search_control_unknown')
        self.tap(search[0]);flat=flatten(self.tree())
        fields=[p for p in flat if p.get('name')=='com.tencent.wework:id/m0f' and p.get('type')in ('android.widget.SearchView','android.widget.EditText')]
        if len(fields)!=1 or fields[0].get('text','').strip() not in ('','搜索'):raise ReceiveError('chat_search_not_empty')
        self.tap(fields[0]);ime=self.shell('dumpsys input_method')
        pairs=re.findall(r'mCursorSelStart=(\d+)\s+mCursorSelEnd=(\d+)',ime)
        if 'packageName=com.tencent.wework'not in ime or not pairs or pairs[-1]!=('0','0'):raise ReceiveError('chat_search_input_not_empty')
        self.guard();self.shell('input text '+query)
        deadline=time.monotonic()+8
        while True:
            result_tree=self.tree();flat=flatten(result_tree)
            exact=[p for p in flat if p.get('name')=='com.tencent.wework:id/mid1Txt' and p.get('text')==query]
            if exact:break
            if time.monotonic()>deadline:raise ReceiveError('chat_contact_not_found')
            time.sleep(.4)
        target=external_contact(result_tree,query)
        # The configured lead is an explicitly authorized test binding. New people are never auto-bound here.
        self.tap(target)
        return self.wait_for_chat(self.display_title(lead))

    def wait_for_chat(self, title):
        until = min(self.deadline, time.monotonic() + 8)
        missing_signature=None;missing_since=0;missing_samples=0
        while True:
            tree = self.tree()
            nodes=flatten(tree)
            activity=self.resumed_activity()
            explicit_chat=activity[1]in ('.msg.controller.ExternalWechatUserMessageListActivity',
                                         '.msg.controller.ExternalGroupMessageListActivity')
            editor=any(p.get('name')==PACKAGE+':id/iu5'for p in nodes)
            parsed=None;failure=None
            try:
                parsed=self.read_messages_for_title(tree, title,navigation_only=editor or explicit_chat)
                if editor or explicit_chat:return parsed
            except ReceiveError as exc:
                code = str(exc)
                if code=='chat_rich_expansion_required' and editor:
                    return None # Identity is proven; expand before collecting.
                if code not in ('chat_identity_unconfirmed', 'chat_body_unconfirmed', 'chat_readonly_content_unavailable'):
                    raise
                failure=exc
                if explicit_chat and code=='chat_readonly_content_unavailable':raise
            headers=[p.get('text','').strip()for p in nodes if p.get('name')==PACKAGE+':id/o6j']
            identity=(parsed is not None or failure is not None and str(failure)=='chat_readonly_content_unavailable'
                      or headers==[title.strip()] and activity[0]==PACKAGE and activity[1]!=MESSAGE_ACTIVITY[1]
                      and not activity[1].startswith(('.login.','.contact.controller.globalsearch.'))
                      or not headers and getattr(self,'opening_recent_title',None)==title
                      and activity[0]==PACKAGE and activity[1]!=MESSAGE_ACTIVITY[1])
            other_editor=any(p.get('type')in ('android.widget.EditText','android.widget.SearchView')for p in nodes)
            loading=any(p.get('text','')in ('加载中','正在加载','加载中...','正在加载...','加载中…')for p in nodes)
            if not editor and not other_editor and identity and not loading and not explicit_chat:
                self.monitor_context(activity)
                signature=(activity,tuple(headers),tuple(sorted({p.get('name','')for p in nodes})))
                if signature!=missing_signature:
                    missing_signature=signature;missing_since=time.monotonic();missing_samples=0
                missing_samples+=1
                age=time.monotonic()-missing_since
                if missing_samples>=3 and age>=2 and time.monotonic()>=until:
                    error=ReceiveError('chat_non_conversation_entry')
                    error.application_evidence={'name':title.strip(),'source':'stable_non_chat','activity':activity[1],
                        'samples':missing_samples,'stable_seconds':age,'loaded':True,'composer':False,'other_editor':False}
                    raise error
            else:missing_signature=None;missing_samples=0
            if time.monotonic()>=until:
                if failure:raise failure
                raise ReceiveError('chat_conversation_controls_unconfirmed')
            time.sleep(.3)  # Wait for the verified title without tapping again.

    def open_named_chat(self,name):
        from native_search import SEARCH_ACTIVITY, set_query, validate_query
        if application_entry(name,getattr(self,'receive_target',{}).get('conversation_kind')):
            raise ReceiveError('chat_non_conversation_entry')
        validate_query(name)
        flat=flatten(self.go_home())
        search=[p for p in flat if p.get('name')==PACKAGE+':id/o7a']
        if len(search)!=1:raise ReceiveError('chat_search_control_unknown')
        self.tap(search[0]);self.monitor_context(SEARCH_ACTIVITY)
        fields=[p for p in flatten(self.tree()) if p.get('name')==PACKAGE+':id/m0f'
                and p.get('type')in ('android.widget.SearchView','android.widget.EditText')]
        if len(fields)!=1 or fields[0].get('text','')not in ('','搜索'):
            raise ReceiveError('chat_search_not_empty')
        self.tap(fields[0])
        if self.phone in NATIVE_SNAPSHOT_TARGETS:
            set_query(self,name)
        else:
            matches=list(self.poco(name=PACKAGE+':id/m0f'))
            if len(matches)!=1 or matches[0].attr('text')not in ('','搜索'):
                raise ReceiveError('chat_search_not_empty')
            self.monitor_context(SEARCH_ACTIVITY)
            matches[0].set_text(name)
        until=min(self.deadline,time.monotonic()+8)
        while True:
            self.monitor_context(SEARCH_ACTIVITY);tree=self.tree()
            fields=[p for p in flatten(tree) if p.get('name')==PACKAGE+':id/m0f']
            if len(fields)!=1 or fields[0].get('text')!=name:
                raise ReceiveError('chat_search_text_readback_failed')
            result=named_search_result(tree,name,getattr(self,'receive_target',{}).get('conversation_kind'))
            if result is not None:
                self.tap(result)
                # The complete name was clicked from a verified search result;
                # retain the same strict title/activity checks as a recent row.
                self.opening_recent_title=name
                try:return self.wait_for_chat(name)
                finally:self.opening_recent_title=None
            if time.monotonic()>=until:return self.open_nonsearchable_recent_entry(name)
            time.sleep(.4)

    def open_nonsearchable_recent_entry(self, name, *, wechat_only=False):
        # Some application entries (observed: 企业微信团队) are in the message
        # list but absent from global search. One bounded exact-row fallback
        # lets the normal page-structure classifier learn them globally.
        tree=self.go_home(after_read=True)
        rows,signature,self.inventory_body=recent_inventory(tree)
        for top in (True,False):
            for _ in range(8):
                if any(row['name']==name for row in rows):
                    if wechat_only and [row['kind'] for row in rows if row['name'] == name] != ['wechat']:
                        raise ReceiveError('chat_search_kind_changed')
                    self.tap(recent_named_row(tree,name),recent_row=True)
                    self.opening_recent_title=name
                    try:
                        if wechat_only:
                            self.confirm_external_wechat_activity()
                        return self.wait_for_chat(name)
                    finally:self.opening_recent_title=None
                self.inventory_scroll(top=top);tree=self.tree()
                rows,after,self.inventory_body=recent_inventory(tree)
                if after==signature:
                    if top:break
                    raise ReceiveError('chat_recent_conversation_missing')
                signature=after
            else:raise ReceiveError('chat_recent_seek_budget_exceeded')

    def confirm_external_wechat_activity(self):
        deadline = min(self.deadline, time.monotonic() + 5)
        expected = (PACKAGE, '.msg.controller.ExternalWechatUserMessageListActivity')
        while True:
            self.guard()
            activity = self.resumed_activity()
            if activity == expected and self.monitor_focus() == expected:
                self.monitor_context(expected)
                return
            if activity not in (MESSAGE_ACTIVITY, expected) or time.monotonic() >= deadline:
                raise ReceiveError('chat_search_kind_changed')
            time.sleep(.2)

    def scroll(self, body, older):
        x,y=body['pos'];w,h=body['size']
        chat=body.get('name')=='com.tencent.wework:id/j62'
        # For older history, finger moves DOWN (content moves down).
        # Keep older-page anchors visible. Seeking the newest edge does not
        # append intermediate pages, so that direction can use a longer drag.
        fraction = (.08 if older else .32) if chat else .2
        if chat and older and body.get('_narrow_older'):
            fraction = .044
        if chat and older and body.get('_safe_older_fraction'):
            fraction = body['_safe_older_fraction']
        start=y-h*fraction if older else y+h*fraction
        end=y+h*fraction if older else y-h*fraction
        if not .08<min(start,end)<max(start,end)<.94:raise ReceiveError('chat_scroll_bounds_unknown')
        self.guard()
        native = self.phone in NATIVE_SNAPSHOT_TARGETS
        sx, sy = self.screen_size() if native else self.poco.get_screen_size()
        duration = 800 if chat else 450
        command = f'input swipe {round(x*sx)} {round(start*sy)} {round(x*sx)} {round(end*sy)} {duration}'
        if not native and self.phone in POCO_GESTURE_ISOLATION_TARGETS:
            self.scroll_between_readers(command, chat=chat)
        else:
            self.shell(command)
            time.sleep(.5)

    def scroll_between_readers(self, command, *, chat):
        expected = self.resumed_activity()
        if (expected[0] != PACKAGE or
                (expected[1] not in CHAT_LIST_ACTIVITIES if chat else expected != MESSAGE_ACTIVITY)):
            raise ReceiveError('chat_wrong_foreground')
        self.monitor_context(expected)
        self.retire_reader()
        self.require_reader_idle()
        self.monitor_context(expected)
        # The live Poco session can hang if it overlaps a swipe. Read the
        # new viewport with a fresh owned session after the single gesture.
        self.shell(command)
        time.sleep(.8)
        self.setup(resume_activity=expected)

    def retire_reader(self):
        deadline = self.deadline
        try:
            self.cleanup()
        finally:
            self.deadline = deadline
        self.ports = []
        self.reader_pid = self.reader_birth = ''
        self.reader_started = False
        self.instrument = None
        if hasattr(self, 'rpc'):
            del self.rpc

    def read_chat(self, lead, old, *, unread_row=None):
        # Measured 204/86360 native reads need longer for the accumulated
        # group backlog. Bound that device alone; do not extend a dead lease
        # or alter ordinary reply/other-device scheduling.
        if (old and getattr(self,'phone',None)=='204'
                and getattr(self,'receive_target',{}).get('conversation_kind')=='non_customer'
                and not getattr(self,'_slow_history_budget',False)):
            self.guard()
            if self.wecom_build()=='86360':
                self.deadline+=60
                self._slow_history_budget=True
        if unread_row is None:
            self.open_chat(lead)
        else:
            title, signature = unread_row
            self.tap(title, recent_row=True, unread_signature=signature)
            if getattr(self, 'phone', None) in WECOM_86656_TEST_DEVICES:
                self.confirm_external_wechat_activity()
            self.wait_for_chat(self.display_title(lead))
        page = self.history_latest(lead)
        current=page;at_start=False
        page_budget = 32 if old and getattr(self, 'phone', None) in NATIVE_SNAPSHOT_TARGETS else 12
        for index in range(page_budget + 1):
            if old:
                try:
                    start=locate_checkpoint(old,current)
                    # Unresolved older prefix rows precede the verified stored
                    # checkpoint, so they are outside this incremental result.
                    if all(m['direction']is not None for m in current[start:]):
                        while current and current[0]['direction']is None:current=current[1:]
                        if all(m['direction']is not None for m in current):break
                except ReceiveError:pass
            if index == page_budget or (index >= 12 and self.history_should_yield()):
                raise ReceiveError('chat_history_budget_exceeded')
            before = self.history_signature(lead)
            older = self.history_older(lead)
            after = self.history_signature(lead)
            if after == before:
                older = self.history_older(lead)
                after = self.history_signature(lead)
            if after == before:
                if (self.history_body.get('_deferred_top_avatar') or self.history_body.get('_deferred_top_card')
                        or self.history_body.get('_deferred_top_rich')):
                    raise ReceiveError('chat_clipped_message_unresolved')
                if len(page)>1 and len({json.dumps(m,sort_keys=True)for m in page})==1:
                    raise ReceiveError('chat_history_boundary_ambiguous')
                at_start=True;break
            from history_continuity import merge_observed_older
            current=merge_observed_older(older,current,getattr(self,'history_body',{}));page=older
        if any(m['direction']is None for m in current):raise ReceiveError('chat_direction_unresolved')
        # Return to the list with verified package and bounded Back, never click chat controls.
        self.go_home(after_read=True)
        return current,at_start

    def ensure_inventory(self):
        try:recent_inventory(self.tree());return
        except ReceiveError as e:
            if str(e)not in ('bootstrap_recent_list_unconfirmed','bootstrap_inventory_blank_unconfirmed'):raise
        recent_inventory(self.go_home())

    def inventory_page(self):
        rows,signature,self.inventory_body=recent_inventory(self.tree());return rows,signature

    def inventory_scroll(self,*,top):self.scroll(self.inventory_body,older=top)

    def sweep_badge_viewport(self, tree, *, top):
        _, before, self.inventory_body = recent_inventory(tree)
        self.monitor_context(MESSAGE_ACTIVITY)
        self.inventory_scroll(top=top)
        _, after = self.inventory_page()
        return before != after

    def discover_customers(self,state=None,*,page_budget=3):
        from bootstrap import inventory_slice
        return inventory_slice(self,state,page_budget=page_budget)

    def ensure_history_chat(self,lead):
        try:self.wait_for_chat(self.display_title(lead))
        except ReceiveError as e:
            if str(e)!='chat_identity_unconfirmed':raise
            self.open_chat(lead)

    def history_current(self,lead):
        expansions=[]
        for attempt in range(4):
            tree=self.tree()
            try:
                page,self.history_body=self.messages(tree,lead)
                break
            except ReceiveError as exc:
                if str(exc)!='chat_rich_expansion_required' or attempt==3:raise
                expansions.append(self.expand_rich_message(tree,lead))
        from history_continuity import carry_rich_page,carry_forwarded_titles,bridge_expanded_rich
        previous=getattr(self,'_older_rich_body',None)
        self._older_rich_body=None
        page=carry_rich_page(page,self.history_body,previous)
        carry_forwarded_titles(page,self.history_body,previous)
        if len(expansions)==1 and expansions[0] is not None:
            observation=rich_expansion_neighbors(expansions[0])
            if observation is not None:
                neighbors_tree,evidence=observation
                try:neighbors,neighbor_body=self.messages(neighbors_tree,lead)
                except ReceiveError:pass  # No bridge from unconfirmed neighbors.
                else:
                    carry_rich_page(neighbors,neighbor_body,previous)
                    carry_forwarded_titles(neighbors,neighbor_body,previous)
                    bridge_expanded_rich(page,self.history_body,neighbors,neighbor_body,evidence)
        # Use two fully visible, distinct rows as a geometric travel limit.
        # A tall single row keeps the short drag; compact histories need not
        # spend the entire actor budget moving a few pixels at a time.
        h=self.history_body['size'][1]
        bottom=self.history_body['pos'][1]+h/2
        rich=self.history_body.get('_rich_rows',[])
        if (len(rich)==1 and rich[0]['complete'] and rich[0]['message']['direction']
                and rich[0].get('full_height',rich[0]['box']['size'][1])>=h*.6):
            self.history_body['_safe_older_fraction']=.08
        anchors=[];tokens=set()
        for row in self.history_body.get('_history_rows',[]):
            index=row['index'];box=row['box']
            if index>=len(page) or page[index]['direction'] is None:continue
            token=message_key(page[index])
            tail=box['pos'][1]+box['size'][1]/2
            if tail>=bottom-.01 or token in tokens:continue
            tokens.add(token);anchors.append(tail)
            if len(anchors)==2:break
        if len(anchors)==2:
            safe=min(.14,(bottom-max(anchors)-h*.06)/(2*h*1.4))
            if safe>.08:self.history_body['_safe_older_fraction']=safe
        tokens = [message_key(message)[1:] for message in page]
        # Tall attachments and repeated rows leave fewer usable anchors on
        # the next viewport. Move less while keeping the same overlap rules.
        self.history_body['_narrow_older'] = (len(set(tokens)) < len(tokens)
                                               or any(message['type'] == 'attachment' for message in page)
                                               or self.history_body.get('_deferred_bottom_card', False))
        # Store geometry and messages from the same tree, even while the UI settles.
        stack=[tree]
        while stack:
            n=stack.pop()
            if n.get('payload',{}).get('name')=='com.tencent.wework:id/j62':
                signature = json.dumps([{k:p.get(k)for k in ('name','text','pos','size')}for p in flatten(n)],
                                       sort_keys=True,ensure_ascii=False)
                self.history_view = lead, signature
                return page
            stack.extend(n.get('children',[]))
        raise ReceiveError('chat_body_unconfirmed')

    def expand_rich_message(self,tree,lead):
        # Only the parser-confirmed collapsed-rich expand control, never an
        # attachment body or a generic image. Recheck identity and geometry.
        candidates=[p for p in flatten(tree) if p.get('name')==PACKAGE+':id/j3h'
                    and p.get('type')=='android.widget.RelativeLayout'
                    and p.get('enabled') and p.get('touchable')]
        if len(candidates)!=1:raise ReceiveError('chat_rich_expander_unconfirmed')
        activity=self.resumed_activity();self.monitor_context(activity)
        fresh=self.tree()
        try:self.messages(fresh,lead)
        except ReceiveError as exc:
            if str(exc)!='chat_rich_expansion_required':raise
        else:raise ReceiveError('chat_rich_expander_changed')
        if sum(p==candidates[0]for p in flatten(fresh))!=1:
            raise ReceiveError('chat_rich_expander_changed')
        self.monitor_context(activity);self.guard();w,h=self.screen_size()
        x,y=candidates[0]['pos']
        self.shell(f'input tap {round(x*w)} {round(y*h)}');time.sleep(.4)
        return fresh

    def history_should_yield(self):
        # Native snapshots have no Poco process/forwards to retire. Keep ten
        # seconds for return/owned-file cleanup; retain Poco's larger reserve.
        reserve=10 if self.phone in NATIVE_SNAPSHOT_TARGETS else 30
        return time.monotonic()>=self.deadline-reserve

    def history_signature(self, lead):
        if getattr(self, 'history_view', (None,))[0] != lead:
            raise ReceiveError('bootstrap_history_view_unconfirmed')
        return self.history_view[1]

    def history_older(self,lead):
        previous=self.history_body
        self.scroll(previous,older=True)
        self._older_rich_body=previous
        return self.history_current(lead)

    def history_latest(self,lead):
        self._older_rich_body=None
        previous=None
        for _ in range(12):
            try:page=self.history_current(lead)
            except ReceiveError as exc:
                if str(exc)not in ('chat_rich_shape_unconfirmed','chat_message_type_unsupported',
                                   'chat_clipped_message_unresolved','chat_row_shape_unknown'):
                    raise
                tree=self.tree()
                _,body=self.read_messages_for_title(tree,self.display_title(lead),navigation_only=True)
                signature=body.pop('_navigation_signature')
                if signature==previous:raise exc
                previous=signature;self.scroll(body,older=False);continue
            signature=self.history_signature(lead)
            if signature==previous:
                if self.history_body.get('_deferred_bottom_card'):raise ReceiveError('chat_clipped_message_unresolved')
                return page
            previous=signature;self.scroll(self.history_body,older=False)
        raise ReceiveError('chat_latest_budget_exceeded')

    def read_history_slice(self,lead,draft=None,*,page_budget=3):
        from bootstrap import history_slice
        # Leave the verified chat at its saved edge so another slice can resume.
        result = history_slice(self,lead,draft,page_budget=page_budget)
        if result.get('complete') and (self.history_body.get('_deferred_top_avatar') or self.history_body.get('_deferred_top_card')
                                      or self.history_body.get('_deferred_top_rich')):
            raise ReceiveError('chat_clipped_message_unresolved')
        return result

    def start_token(self,pid):
        if not re.fullmatch(r'\d+',pid):raise ReceiveError('chat_reader_pid_unknown')
        return self.shell('cat /proc/'+pid+'/stat').rsplit(') ',1)[1].split()[19]

    def cleanup(self):
        from wecom_cleanup import MAIN, cleanup_reader
        self.deadline=time.monotonic()+20
        remote = getattr(self, 'native_snapshot_path', None)
        if remote is not None:
            result = self.shell(f'rm -f {remote} && test ! -e {remote} && printf removed')
            if result.strip() != 'removed':
                raise ReceiveError('chat_native_snapshot_cleanup_unconfirmed')
            self.native_snapshot_path = None
        if hasattr(self,'rpc'):self.rpc.close()
        try:
            self.remember_instrumentation_replacement()
        except (OSError, ReceiveError, ValueError, IndexError):
            pass
        def fw():return [tuple(x.split())for x in self.wire(host='host:list-forward').splitlines()if x.strip()]
        def remove(port):self.wire(host='host-serial:'+self.serial+':killforward:tcp:'+str(port))
        ok=cleanup_reader(serial=self.serial,ports=self.ports,owned_pid=self.reader_pid,owned_start=self.reader_birth,
            reader_started=self.reader_started,pids=self.reader_processes,start_token=self.start_token,
            stop_main=lambda:self.shell('am force-stop --user 0 '+MAIN),close_instrument=lambda:getattr(self,'instrument',None)and self.instrument.close(),
            forwards=fw,remove_forward=remove)
        if not ok:raise ReceiveError('chat_reader_cleanup_unconfirmed')
        if self.reader_started:
            self.reader_owners.pop(self.serial, None)
