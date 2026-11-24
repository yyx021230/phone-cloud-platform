"""CPS chat documentation example. Importing does not call any service."""
import hashlib
import hmac
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid


ROUTES = {
    '/api/v1/chat/messages/send',
    '/api/v1/chat/messages/query',
    '/api/v1/chat/conversations/sync',
}
AUTH_FIELDS = {'app_id', 'timestamp', 'nonce', 'sign'}


def sign_body(data, secret):
    """SHA256 of sorted flat fields + &secret=secret; NOT callback HMAC."""
    if not isinstance(data, dict) or any(
        not isinstance(key, str) or key in ('__proto__', 'prototype', 'constructor')
        or value is not None and type(value) not in (str, bool, int)
        or type(value) is int and abs(value) >= 2**53
        for key, value in data.items()
    ):
        raise ValueError('flat JSON scalars and safe integers required')
    parts = []
    for key, value in sorted(data.items()):
        if key == 'sign' or value is None or value == '':
            continue
        text = str(value).lower() if type(value) is bool else str(value)
        parts.append(f'{key}={text}')
    plain = '&'.join(parts) + '&secret=' + secret
    return hashlib.sha256(plain.encode('utf-8')).hexdigest()


def verify_event(raw_body, headers, callback_secret):
    """Return a verified event. Persist/dedup before returning its ACK."""
    if not isinstance(raw_body, bytes):
        raise ValueError('original HTTP body bytes required')
    headers = {key.lower(): value for key, value in headers.items()}
    provided = headers.get('x-chat-signature', '')
    expected = hmac.new(callback_secret.encode('utf-8'), raw_body, hashlib.sha256).hexdigest()
    if not re.fullmatch(r'[a-f0-9]{64}', provided) or not hmac.compare_digest(expected, provided):
        raise ValueError('callback signature invalid')
    event = json.loads(raw_body)
    if not isinstance(event, dict) or not isinstance(event.get('event_id'), str) or (
        headers.get('x-event-id') != event['event_id']
    ):
        raise ValueError('callback event ID mismatch')
    return event


class ChatApiError(Exception):
    def __init__(self, status, payload):
        self.status, self.payload = status, payload
        super().__init__(f'HTTP {status}: {payload.get("error", "chat_http_error")}')


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class ChatClient:
    def __init__(self, base_url, app_id, secret, timeout=20):
        url = urllib.parse.urlsplit(base_url)
        if (url.scheme not in ('http', 'https') or not url.hostname or url.username
                or url.password or url.query or url.fragment or url.path not in ('', '/')):
            raise ValueError('base URL must be an HTTP(S) origin')
        self.base_url = base_url.rstrip('/')
        self.app_id, self.secret, self.timeout = app_id, secret, timeout
        self.opener = urllib.request.build_opener(_NoRedirect())

    def call(self, path, business):
        """One HTTP attempt only. Caller retains the original business ID."""
        if path not in ROUTES or not isinstance(business, dict) or AUTH_FIELDS.intersection(business):
            raise ValueError('chat route and business-only fields required')
        body = dict(business, app_id=self.app_id, timestamp=time.time_ns() // 1_000_000,
                    nonce=uuid.uuid4().hex)
        body['sign'] = sign_body(body, self.secret)
        raw = json.dumps(body, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
        if len(raw) > 4096:
            raise ValueError('request body exceeds 4096 bytes')
        request = urllib.request.Request(self.base_url + path, data=raw,
                                        headers={'Content-Type': 'application/json; charset=utf-8'})
        try:
            response = self.opener.open(request, timeout=self.timeout)
        except urllib.error.HTTPError as exc:
            try:
                payload = json.load(exc)
            except (ValueError, UnicodeError):
                payload = {'error': 'non_json_http_error'}
            finally:
                exc.close()
            if not isinstance(payload, dict):
                payload = {'error': 'non_object_http_error'}
            raise ChatApiError(exc.code, payload) from None
        with response:
            return json.load(response)
