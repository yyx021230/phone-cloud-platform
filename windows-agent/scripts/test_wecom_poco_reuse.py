import tempfile
import unittest

from wecom_cleanup import MAIN
from wecom_poco_reuse import PocoReuse
from wecom_worker_exits import inspect_exits


class PocoReuseTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = directory.name
        self.main = ['123']
        self.start = '345'
        self.available = True
        self.rows = [('device', 'tcp:30000', 'tcp:10080'), ('device', 'tcp:30001', 'tcp:10081')]
        self.events = []
        self.cache = self.connection()
        self.cache.save('123', '345', [30000, 30001], idle=True)

    def connection(self, boot='android-boot-1', adb='pid:born-1', serial='device'):
        def stop():
            self.events.append('stop')
            self.main = []
            return ''

        def remove(port):
            self.events.append(port)
            self.rows = [row for row in self.rows if row[1] != f'tcp:{port}']

        return PocoReuse(directory=self.directory, serial=serial, boot_id=boot, adb_instance=adb,
                         pids=lambda package: self.main if package == MAIN else [],
                         start_token=lambda _pid: self.start, forwards=lambda: self.rows,
                         stop_main=stop, remove_forward=remove, healthy=lambda _port: self.available)

    def test_second_worker_attaches_to_the_same_poco_and_ports(self):
        second = self.connection()
        record = second.read()
        self.assertEqual(record['ports'], [30000, 30001])
        self.assertTrue(second.reuse(record))
        self.assertEqual(self.events, [])

    def test_new_phone_boot_or_other_serial_cannot_adopt(self):
        self.assertIsNone(self.connection(boot='new-boot').read())
        self.assertIsNone(self.connection(serial='other').read())
        self.assertFalse(self.connection(adb='new-adb').reuse(self.cache.read()))

    def test_previous_worker_crash_during_input_forces_device_only_recovery(self):
        self.cache.save('123', '345', [30000, 30001], idle=False)
        record = self.cache.read()
        self.assertFalse(self.cache.reuse(record))
        self.assertTrue(self.cache.retire(record))
        self.assertEqual(self.events, ['stop', 30000, 30001])

    def test_new_adb_instance_never_removes_identical_looking_forwards(self):
        replacement = self.connection(adb='new-adb')
        self.assertTrue(replacement.retire(replacement.read()))
        self.assertEqual(self.events, ['stop'])
        self.assertEqual(len(self.rows), 2)

    def test_unhealthy_endpoint_retires_only_its_original_process_and_ports(self):
        self.available = False
        self.rows[1] = ('other', 'tcp:30001', 'tcp:10081')
        record = self.cache.read()
        self.assertFalse(self.cache.reuse(record))
        self.assertTrue(self.cache.retire(record))
        self.assertEqual(self.events, ['stop', 30000])
        self.assertEqual(self.rows, [('other', 'tcp:30001', 'tcp:10081')])

    def test_reused_pid_with_different_start_never_mutates_the_reader(self):
        self.start = '789'
        record = self.cache.read()
        self.assertFalse(self.cache.reuse(record))
        self.assertFalse(self.cache.retire(record))
        self.assertEqual(self.events, [])

    def test_corrupt_record_is_not_used(self):
        self.cache.path.write_text('x' * 2049)
        self.assertIsNone(self.cache.read())

    def test_exit_probe_proves_each_original_worker_independently(self):
        def closed(hosts):
            if hosts == ['denied']:
                raise PermissionError()
            return hosts == ['gone']
        self.assertEqual(inspect_exits([['gone'], ['denied']], closed=closed), [True, False])
        self.assertEqual(inspect_exits([['running']], closed=closed), [False])


if __name__ == '__main__':
    unittest.main()
