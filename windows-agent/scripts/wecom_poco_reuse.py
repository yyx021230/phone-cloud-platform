"""Reuse the same phone's idle Poco endpoint across one-shot WeCom workers."""
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile

from wecom_cleanup import MAIN, TEST, cleanup_reader


class PocoReuse:
    @staticmethod
    def cache_path(directory, serial):
        return Path(directory) / (hashlib.sha256(serial.encode()).hexdigest() + '.json')

    def __init__(self, *, directory, serial, boot_id, adb_instance,
                 pids, start_token, forwards, stop_main, remove_forward, healthy):
        self.path = self.cache_path(directory, serial)
        self.serial = serial
        self.boot_id = boot_id
        self.adb_instance = adb_instance
        self.pids = pids
        self.start_token = start_token
        self.forwards = forwards
        self.stop_main = stop_main
        self.remove_forward = remove_forward
        self.healthy = healthy

    def read(self):
        try:
            with self.path.open('rb') as handle:
                raw = handle.read(2049)
            value = json.loads(raw) if len(raw) <= 2048 else None
        except (OSError, ValueError):
            return None
        if not isinstance(value, dict) or set(value) != {'boot', 'adb', 'pid', 'start', 'ports', 'idle'}:
            return None
        ports = value['ports']
        if (value['boot'] != self.boot_id or type(value['idle']) is not bool or not isinstance(value['adb'], str)
                or not all(isinstance(value[k], str) and re.fullmatch(r'[1-9]\d*', value[k]) for k in ('pid', 'start'))
                or not isinstance(ports, list) or len(ports) != 2 or ports[0] == ports[1]
                or not all(type(port) is int and 0 < port <= 65535 for port in ports)):
            return None
        return value

    def matching_ports(self, ports):
        rows = self.forwards()
        return [port for port, remote in zip(ports, (10080, 10081))
                if [row for row in rows if row[1] == 'tcp:' + str(port)] ==
                [(self.serial, 'tcp:' + str(port), 'tcp:' + str(remote))]]

    def owned(self, value):
        return self.pids(MAIN) == [value['pid']] and self.start_token(value['pid']) == value['start']

    def reuse(self, value):
        return (value['idle'] and value['adb'] == self.adb_instance and self.owned(value)
                and self.matching_ports(value['ports']) == value['ports']
                and self.healthy(value['ports'][0]))

    def retire(self, value):
        current = self.pids(MAIN)
        if current and (current != [value['pid']] or self.start_token(value['pid']) != value['start']):
            return False
        # After ADB or another workflow replaced a forward, remove only the
        # entries that still identify this device and our exact endpoint.
        matches = self.matching_ports(value['ports']) if value['adb'] == self.adb_instance else []
        return cleanup_reader(serial=self.serial,
                              ports=[(p, r) for p, r in zip(value['ports'], (10080, 10081)) if p in matches],
                              owned_pid=value['pid'], owned_start=value['start'], reader_started=True,
                              pids=self.pids, start_token=self.start_token, stop_main=self.stop_main,
                              close_instrument=lambda: None, forwards=self.forwards, remove_forward=self.remove_forward)

    def save(self, pid, start, ports, *, idle):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        value = dict(boot=self.boot_id, adb=self.adb_instance, pid=pid, start=start, ports=ports, idle=idle)
        with tempfile.NamedTemporaryFile(mode='w', dir=self.path.parent, delete=False) as handle:
            candidate = Path(handle.name)
            try:
                json.dump(value, handle)
                handle.flush()
                os.fsync(handle.fileno())
                handle.close()
                os.replace(candidate, self.path)
            finally:
                candidate.unlink(missing_ok=True)

    def discard(self):
        self.path.unlink(missing_ok=True)
