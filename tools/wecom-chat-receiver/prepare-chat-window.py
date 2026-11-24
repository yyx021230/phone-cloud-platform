"""Prepare reviewed assets/patch for the existing local workbench, without installing it."""
import argparse
import difflib
import hashlib
from pathlib import Path

parser = argparse.ArgumentParser()
parser.add_argument('--base', type=Path, required=True)
parser.add_argument('--output', type=Path, required=True)
args = parser.parse_args()
base, output = args.base.resolve(), args.output.resolve()
if base == output or base in output.parents:
    parser.error('output must be a separate staging directory')
gateway = (base/'gateway.py').read_text()
if hashlib.sha256(gateway.encode()).hexdigest() != '3872475a14b56609448ab60d40ff9d080c6671f79b42013889ce9c338ad855c0':
    parser.error('local gateway baseline changed; review before preparing')
source = Path(__file__).resolve().parent
originals = {name:(base/name).read_text() for name in ('gateway.py','source/public/index.html','source/public/app.js')}
updated = dict(originals)

def once(text, old, new):
    if text.count(old) != 1:
        raise ValueError('local patch anchor changed')
    return text.replace(old, new, 1)

gateway = once(gateway, 'def local_recent_chat(phone, selected=None, *, refresh=False):',
               'def local_recent_chat(phone, selected=None, *, refresh=False, before=None):')
gateway = once(gateway, 'for key, name, initialized, error in db.execute(',
               'for key, name, initialized, error, lead_id in db.execute(')
gateway = once(gateway, 'SELECT c.lead,i.user_name,c.initialized,c.error FROM conversation c ',
               'SELECT c.lead,i.user_name,c.initialized,c.error,i.lead_id FROM conversation c ')
gateway = once(gateway, '(key, name, bool(initialized), key not in pending and bool(initialized), error)',
               '(key, name, bool(initialized), key not in pending and bool(initialized), error, lead_id)')
gateway = once(gateway, "        roster = [{'id': k, 'name': v[1], 'ready': v[3], 'error': v[4]} for k,v in keys.items()]", """        roster = []
        for public, details in keys.items():
            latest = db.execute('SELECT payload FROM message WHERE phone=? AND lead=? ORDER BY occurrence DESC LIMIT 1',
                                (phone, details[0])).fetchone()
            roster.append({'id': public, 'name': details[1], 'ready': details[3], 'error': details[4],
                           'last': json.loads(latest[0]) if latest else None})
        roster.sort(key=lambda item: -(item['last'] or {}).get('observed_at', 0))""")
gateway = gateway.replace('next(iter(keys), None)', "(roster[0]['id'] if roster else None)")
gateway = once(gateway, "'SELECT payload FROM message WHERE phone=? AND lead=? ORDER BY occurrence DESC LIMIT 20',\n                (phone, keys[selected][0]),", """'SELECT payload FROM message WHERE phone=? AND lead=? AND occurrence<? ORDER BY occurrence DESC LIMIT 30',
                (phone, keys[selected][0], before if before is not None else 2**63-1),""")
gateway = once(gateway, "'deviceNumber': phone, 'replyEnabled': bool(selected and selected == reply_conversation),", """'deviceNumber': phone,
                 'replyEnabled': bool(selected and (selected == reply_conversation or
                     settings.get('reply_mode') == 'conversation' and keys[selected][2])),
                 'replyReason': '聊天会话同步完成后可发送；应用入口不展示。',""")
gateway = once(gateway, "                selected = query.get('conversation', [None])[0]", """                if len(query.get('conversation', [])) > 1 or len(query.get('before_occurrence', [])) > 1:
                    return self.respond(400, {'error': '会话或游标参数重复'})
                selected = query.get('conversation', [None])[0]
                before = query.get('before_occurrence', [None])[0]
                if before is not None:
                    if not before.isascii() or not before.isdecimal() or len(before) > 19 or not 0 < int(before) < 2**63:
                        return self.respond(400, {'error': '无效的历史游标'})
                    if method != 'GET':
                        return self.respond(400, {'error': '历史游标仅用于读取已有记录'})
                    before = int(before)""")
gateway = once(gateway, 'local_recent_chat(phone, selected, refresh=method==\'POST\')',
               'local_recent_chat(phone, selected, refresh=method==\'POST\', before=before)')
updated['gateway.py'] = gateway
html = once(updated['source/public/index.html'],
            '  <link rel="stylesheet" href="./local-reply-ui.css?v=20261106.1" />',
            '  <link rel="stylesheet" href="./local-reply-ui.css?v=20261106.1" />\n  <link rel="stylesheet" href="./chat-window.css?v=20261111.6" />')
updated['source/public/index.html'] = once(html, './app.js?v=local-wecom-all-chats-20261106', './app.js?v=chat-window-20261111.6')
app = once(updated['source/public/app.js'], './local-wecom-chat.js?v=all-chats-20261106', './local-wecom-chat.js?v=chat-window-20261111.6')
app = once(app, '  deviceId: state.userSelectedDeviceId,\n  token: state.token\n}));',
           '  deviceId: state.userSelectedDeviceId,\n  token: state.token,\n  viewerId: state.user?.userId\n}));')
updated['source/public/app.js'] = app
output.mkdir(parents=True, exist_ok=False)
patch = []
for name, text in updated.items():
    target = output/name; target.parent.mkdir(parents=True, exist_ok=True); target.write_text(text)
    patch.extend(difflib.unified_diff(originals[name].splitlines(True), text.splitlines(True), fromfile='a/'+name, tofile='b/'+name, n=0))
for dest, name in [('local-wecom-chat.js','chat-window.js'),('local-reply-ui.js','local-reply-ui.js'),('chat-window.css','chat-window.css')]:
    (output/'source/public'/dest).write_bytes((source/name).read_bytes())
(output/'local-platform.patch').write_text(''.join(patch))
print('Prepared local gateway/static candidate; original files and services unchanged')
