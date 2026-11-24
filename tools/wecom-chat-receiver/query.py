"""Authenticated loopback sync and cached refresh for known conversations."""

import contextlib
import hmac
import json
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from cps_chat import CpsChatError, QUERY_PATH
from receiver import ReceiveError
from reply import PATH as REPLY_PATH


PATH = '/api/v1/chat/conversations/sync'
DEVELOPMENT_DEVICES_PATH = '/api/v1/chat/development-devices'


def create_server(pilot, token, port):
    if not isinstance(token, str) or not re.fullmatch(r'[a-f0-9]{64}', token):
        raise ValueError('chat_query_token_required')
    expected = f'Bearer {token}'.encode()

    class Handler(BaseHTTPRequestHandler):
        def setup(self):
            self.request.settimeout(5)
            super().setup()

        def log_message(self, *args):
            pass

        def respond(self, status, result):
            body = json.dumps(result, ensure_ascii=False, separators=(',', ':')).encode()
            self.send_response(status)
            self.send_header('Content-Type', 'application/json; charset=utf-8')
            self.send_header('Cache-Control', 'no-store')
            self.send_header('Content-Length', str(len(body)))
            try:
                self.end_headers()
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError, TimeoutError):
                pass

        def authorized(self):
            auth = self.headers.get('Authorization', '').encode()
            if hmac.compare_digest(auth, expected):
                return True
            self.respond(401, {'error': 'chat_query_unauthorized'})
            return False

        def reply_request(self, request=None):
            if not self.authorized():
                return
            reply = getattr(pilot, 'reply', None)
            if reply is None:
                return self.respond(404, {'error': 'chat_reply_disabled'})
            if request is None:
                if self.headers.get_content_type() != 'application/json':
                    return self.respond(415, {'error': 'chat_query_content_type_invalid'})
                try:
                    size = int(self.headers.get('Content-Length', '0'))
                    if not 0 < size <= 4096 or self.headers.get('Transfer-Encoding'):
                        raise ValueError
                    data = json.loads(self.rfile.read(size))
                except (ValueError, TimeoutError, RecursionError):
                    return self.respond(400, {'error': 'chat_reply_request_invalid'})
            try:
                result = reply.status(request) if request else reply.submit(data)
            except ReceiveError as exc:
                error = str(exc)
                status = {'chat_reply_test_conversation_only': 403, 'chat_reply_not_found': 404,
                          'chat_reply_verified_customer_only': 403, 'chat_conversation_not_found': 404,
                          'chat_reply_id_conflict': 409, 'chat_reply_previous_unresolved': 409,
                          'chat_reply_binding_changed': 409,
                          'chat_history_not_ready': 409}.get(error, 400)
                return self.respond(status, {'error': error})
            if request:
                return self.respond(200, result)
            pilot.wake.set()
            return self.respond(202, result)

        def do_GET(self):
            if self.path == DEVELOPMENT_DEVICES_PATH:
                if self.authorized():
                    self.respond(200, pilot.development_devices())
                return
            reply = re.fullmatch(re.escape(REPLY_PATH) + r'/([a-f0-9]{32})', self.path)
            if reply:
                return self.reply_request(reply[1])
            match = re.fullmatch(re.escape(PATH) + r'/([a-f0-9]{24})', self.path)
            if match is None:
                self.respond(404, {'error': 'chat_query_route_not_found'})
                return
            if not self.authorized():
                return
            try:
                result = pilot.conversation_refresh(match[1])
            except ReceiveError as exc:
                self.respond(404, {'error': str(exc)})
                return
            self.respond(200, result)

        def read_body(self):
            size = int(self.headers.get('Content-Length', '0'))
            if not 0 < size <= 4096 or self.headers.get('Transfer-Encoding'):
                raise ValueError
            raw = self.rfile.read(size)
            if len(raw) != size:
                raise ValueError
            return raw

        def signed_request(self, cps):
            if self.headers.get_content_type() != 'application/json':
                return self.respond(415, {'error': 'chat_query_content_type_invalid'})
            try:
                data = cps.authorize(self.read_body())
                if self.path == PATH:
                    return self.conversation_request(data, signed=True)
                if self.path == QUERY_PATH:
                    return self.respond(200, cps.status(data))
                return self.respond(202, cps.submit(data))
            except CpsChatError as exc:
                return self.respond(exc.status, {'error': str(exc)})
            except (ValueError, TimeoutError, RecursionError):
                return self.respond(400, {'error': 'chat_cps_invalid_body'})
            except ReceiveError as exc:
                error = str(exc)
                status = {'chat_conversation_not_found': 404, 'chat_history_not_ready': 409,
                          'chat_reply_binding_changed': 409, 'chat_reply_text_invalid': 400}.get(error)
                return self.respond(status or 503, {'error': error if status else 'chat_cps_unavailable'})
            except Exception:
                return self.respond(503, {'error': 'chat_cps_unavailable'})

        def do_POST(self):
            cps = getattr(pilot, 'cps_chat', None)
            if cps is not None and (self.path == QUERY_PATH or (
                    self.path in (PATH, REPLY_PATH) and not self.headers.get('Authorization'))):
                return self.signed_request(cps)
            if self.path == REPLY_PATH:
                return self.reply_request()
            if self.path != PATH:
                return self.respond(404, {'error': 'chat_query_route_not_found'})
            if not self.authorized():
                return
            if self.headers.get_content_type() != 'application/json':
                return self.respond(415, {'error': 'chat_query_content_type_invalid'})
            try:
                data = json.loads(self.read_body())
            except (ValueError, TimeoutError, RecursionError):
                return self.respond(400, {'error': 'chat_query_invalid'})
            return self.conversation_request(data)

        def conversation_request(self, data, *, signed=False):
            started = time.perf_counter()
            try:
                if not isinstance(data, dict) or data.keys() - {'conversation_id', 'after_occurrence', 'limit', 'mode'}:
                    raise ValueError
                public_id = data.get('conversation_id')
                after = data.get('after_occurrence')
                limit = data.get('limit', 20)
                mode = data.get('mode', 'cache' if signed else 'sync')
                if mode not in ('sync', 'background', 'cache') or signed and mode == 'sync':
                    raise ValueError
                if not isinstance(public_id, str) or not re.fullmatch(r'[a-f0-9]{24}', public_id):
                    raise ValueError
                if 'after_occurrence' in data and (type(after) is not int or not 0 <= after < 2**63):
                    raise ValueError
                if type(limit) is not int or not 1 <= limit <= 100:
                    raise ValueError
            except (ValueError, TimeoutError, RecursionError):
                self.respond(400, {'error': 'chat_query_invalid'})
                return

            try:
                if mode == 'cache':
                    result = pilot.cached_conversation(public_id, after, limit)
                elif mode == 'background':
                    result = pilot.queue_conversation(public_id, after, limit)
                else:
                    result = pilot.sync_conversation(public_id, after, limit)
            except ReceiveError as exc:
                code = str(exc)
                if not re.fullmatch(r'[a-z0-9_]{1,100}', code):
                    code = 'chat_sync_failed'
                if code == 'chat_conversation_not_found':
                    status = 404
                elif code in ('chat_device_busy', 'local_developer_task_busy', 'chat_history_not_ready',
                              'chat_cursor_ahead', 'chat_reader_already_running'):
                    status = 409
                else:
                    status = 503
                self.respond(status, {'error': code})
                return
            except Exception:
                self.respond(503, {'error': 'chat_sync_failed'})
                return

            result['timing_ms']['server_ms'] = round((time.perf_counter() - started) * 1000, 1)
            if mode == 'background':
                try:
                    self.respond(202, result)
                finally:
                    pilot.wake.set()
            else:
                self.respond(200, result)

    server = ThreadingHTTPServer(('127.0.0.1', port), Handler)
    server.daemon_threads = False
    return server


@contextlib.contextmanager
def serve_queries(pilot, token, port):
    with create_server(pilot, token, port) as server:
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            yield server.server_address
        finally:
            server.shutdown()
            thread.join()
