import base64
from io import BytesIO
import json
import unittest

from PIL import Image, ImageDraw

from wecom_invite_preview import Node, PACKAGE, Screen
from wecom_failure_evidence import capture_failure


PHONE = '13800008000'


class FailureEvidenceTests(unittest.TestCase):
    def setUp(self):
        def node(text, y, name):
            return Node('android.widget.TextView', text, PACKAGE + ':id/' + name,
                        position=(.5, y), size=(.4, .08))

        self.page = Screen(PACKAGE, (node('个人信息', .2, 'title'),
                                    node(PHONE, .4, 'profile_phone'),
                                    node('客户昵称私密内容', .6, 'name')))
        image = Image.new('RGB', (300, 600), (219, 0, 129))
        ImageDraw.Draw(image).rectangle((90, 96, 210, 144), fill=(0, 158, 60))
        buffer = BytesIO()
        image.save(buffer, format='PNG')
        self.png = buffer.getvalue()
        self.reads = 0

    def screenshot(self):
        self.reads += 1
        return self.png

    def get_evidence(self, **changes):
        settings = dict(check_context=lambda: ('activity', 'original_window'), screenshot=self.screenshot,
                        observe=lambda: self.page, budget=lambda: None)
        settings.update(changes)
        return capture_failure(self.page, PHONE, **settings)

    def test_only_static_controls_keep_pixels_and_phone_data_is_not_serialized(self):
        info, shot = self.get_evidence()
        self.assertEqual(self.reads, 1)
        self.assertEqual(info, {'state': 'captured', 'labels': ['profile'],
                               'targetNumberVisible': True, 'otherNumberVisible': False,
                               'recipientProfileVerified': False})
        png = base64.b64decode(shot['dataUrl'].split(',', 1)[1])
        with Image.open(BytesIO(png)) as output:
            self.assertEqual(output.getpixel((150, 120)), (0, 158, 60))
            self.assertEqual(output.getpixel((150, 240)), (203, 211, 219))
            self.assertEqual(output.getpixel((8, 350)), (235, 239, 242))
        self.assertNotIn(PHONE, json.dumps(info))
        self.assertNotIn('客户昵称私密内容', str(info))

    def test_window_switch_or_page_switch_discards_the_entire_image(self):
        contexts = iter(['first_window', 'second_window'])
        for settings in (dict(check_context=lambda: next(contexts)),
                         dict(observe=lambda: Screen(PACKAGE, ()))):
            with self.subTest(settings=settings):
                info, shot = self.get_evidence(**settings)
                self.assertEqual(info['reason'], 'page_changed')
                self.assertIsNone(shot)
        self.assertEqual(self.reads, 2)

    def test_no_second_capture_when_read_fails_or_lease_is_not_verified(self):
        calls = []
        def no_capture():
            calls.append('read')
            raise TimeoutError('includes sensitive detail')

        info, shot = self.get_evidence(screenshot=no_capture)
        self.assertEqual(info['reason'], 'read_unavailable')
        self.assertIsNone(shot)
        self.assertEqual(calls, ['read'])
        info, shot = self.get_evidence(check_context=lambda: None, screenshot=no_capture)
        self.assertEqual(info['reason'], 'context_unconfirmed')
        self.assertIsNone(shot)
        self.assertEqual(calls, ['read'])

    def test_overlapping_private_text_prevents_retaining_the_static_crop(self):
        title = self.page.nodes[0]
        alias = Node(title.kind, '客户隐私', title.name + '2', position=title.position, size=title.size)
        self.page = Screen(PACKAGE, (title, alias))
        info, shot = self.get_evidence()
        self.assertEqual(info['reason'], 'mask_unavailable')
        self.assertIsNone(shot)

    def test_not_found_notice_is_reported_without_requiring_an_image(self):
        self.page = Screen(PACKAGE, (Node('android.widget.TextView', '未找到相关用户',
                                        'android:id/message', position=(.5, .4), size=(.4, .08)),))
        info, shot = self.get_evidence(check_context=lambda: None)
        self.assertEqual(info['labels'], ['no_matching_user'])
        self.assertIsNone(shot)


if __name__ == '__main__':
    unittest.main()
