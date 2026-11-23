"""Read only the exact Windows worker identities supplied by the platform."""
import json
import sys

from wecom_host_identity import original_hosts_closed


def inspect_exits(rows, closed=original_hosts_closed):
    if not isinstance(rows, list) or len(rows) > 2:
        raise ValueError('invalid_wecom_workers')
    result = []
    for hosts in rows:
        try:
            result.append(closed(hosts) is True)
        except Exception:
            result.append(False)
    return result


if __name__ == '__main__':
    raw = sys.stdin.buffer.readline(8193)
    if len(raw) > 8192:
        raise ValueError('invalid_wecom_workers')
    print(json.dumps({'ok': True, 'proof': inspect_exits(json.loads(raw))}))
