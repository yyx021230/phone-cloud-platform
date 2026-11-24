import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from phone import private_serial
from receiver import ReceiveError


class LocalDeviceMapTests(unittest.TestCase):
    def test_no_default_serial_and_non_usb_values_fail(self):
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaisesRegex(ReceiveError, 'local_wecom_device_map_required'):
                private_serial('212')
        with tempfile.TemporaryDirectory() as tmp:
            mapping = Path(tmp) / 'usb-map.json'
            mapping.write_text('{"212":"127.0.0.1:5555"}')
            mapping.chmod(0o600)
            with patch.dict(os.environ, {'PHONECLOUD_LOCAL_WECOM_DEVICE_MAP': str(mapping)}):
                with self.assertRaisesRegex(ReceiveError, 'local_wecom_device_map_required'):
                    private_serial('212')

    def test_private_exact_binding_and_no_duplicate_or_symlink(self):
        with tempfile.TemporaryDirectory() as tmp:
            mapping = Path(tmp) / 'usb-map.json'
            mapping.write_text(json.dumps({'212': 'fixtureUSB212'}))
            mapping.chmod(0o600)
            with patch.dict(os.environ, {'PHONECLOUD_LOCAL_WECOM_DEVICE_MAP': str(mapping)}):
                self.assertEqual(private_serial('212'), 'fixtureUSB212')
                with self.assertRaises(ReceiveError):
                    private_serial('210')
                mapping.chmod(0o644)
                with self.assertRaises(ReceiveError):
                    private_serial('212')
                mapping.chmod(0o600)
                mapping.write_text(json.dumps({'210': 'fixtureUSB212', '212': 'fixtureUSB212'}))
                with self.assertRaises(ReceiveError):
                    private_serial('212')
            alias = Path(tmp) / 'alias.json'
            alias.symlink_to(mapping)
            with patch.dict(os.environ, {'PHONECLOUD_LOCAL_WECOM_DEVICE_MAP': str(alias)}):
                with self.assertRaises(ReceiveError):
                    private_serial('212')
