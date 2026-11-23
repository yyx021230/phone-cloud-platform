"""Report whether the two Poco processes are absent on one idle WeCom phone."""
import json
import re
import sys
import time
from wecom_cleanup import MAIN, TEST
from wecom_physical_verify import ReadOnlyAdb, VerifyStop
from wecom_system_runtime import SystemRuntimeGuard


def readers_absent(serial, *, identity_factory=SystemRuntimeGuard, adb_factory=ReadOnlyAdb,
                   clock=time.monotonic, sleep=time.sleep):
    identity = identity_factory()
    until = clock() + 6

    def budget():
        if clock() >= until:
            raise VerifyStop("wecom_reader_observation_timeout")

    reader = adb_factory(serial, lambda: True, budget, operation_guard=identity.check)
    for sample in range(2):
        if reader.pids(MAIN) or reader.pids(TEST):
            return False
        if sample == 0:
            sleep(.2)
    identity.check()
    budget()
    return True


if __name__ == "__main__":
    try:
        value = json.loads(sys.stdin.readline(256))
        if not isinstance(value, dict) or set(value) != {"serial"} or not isinstance(value["serial"], str) \
                or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", value["serial"]):
            raise VerifyStop("wecom_reader_observation_invalid")
        print(json.dumps({"ok": True, "proof": readers_absent(value["serial"])}))
    except Exception:
        print(json.dumps({"ok": False, "code": "wecom_reader_observation_unconfirmed"}))
