import base64
from io import BytesIO
import json
import unittest

from PIL import Image, ImageDraw

from wecom_invite_preview import Node, PACKAGE, Screen
from wecom_failure_evidence import capture_failure
from test_wecom_home_notification import synthetic_home_pages
from test_wecom_invite_preview import PHONE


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

    def test_home_failure_keeps_original_toolbar_tree_without_an_android_screenshot(self):
        _, clear = synthetic_home_pages()
        nodes = tuple(n for n in clear.nodes if not n.name.endswith('/o70'))
        alternate = Node('android.widget.TextView', PHONE, PACKAGE + ':id/o7_',
                         '快捷操作，按钮', position=(.93, .07), size=(.12, .06))
        sensitive = Node('android.widget.TextView', '私密客户名称', '客户相关字段', PHONE,
                         position=(.78, .12), size=(.09, .04))
        self.page = Screen(PACKAGE, nodes + (alternate, sensitive))
        def unexpected_read():
            self.fail('diagnostic must reuse the original observed tree')
        info, shot = self.get_evidence(screenshot=unexpected_read, observe=unexpected_read)
        self.assertEqual(info['state'], 'captured')
        png = base64.b64decode(shot['dataUrl'].split(',', 1)[1])
        with Image.open(BytesIO(png)) as output:
            self.assertEqual(output.width, 360)
            text = output.info['WeComHomeToolbar']
        report = json.loads(text)
        self.assertEqual(report['cause'], 'shortcut_missing')
        self.assertEqual(report['count'], 0)
        entry = next(item for item in report['nodes'] if item['id'] == 'wecom/o7_')
        self.assertEqual(entry['descriptionRole'], 'shortcut')
        self.assertEqual(entry['textRole'], 'other')
        self.assertEqual(entry['geometry'], [.93, .07, .12, .06])
        for private in (PHONE, '私密客户名称', '客户相关字段'):
            self.assertNotIn(private, text)

    def test_home_evidence_still_requires_the_original_lease_and_window(self):
        self.page, _ = synthetic_home_pages()
        info, shot = self.get_evidence(check_context=lambda: None)
        self.assertEqual(info['reason'], 'context_unconfirmed')
        self.assertIsNone(shot)
        self.assertEqual(self.reads, 0)

    def test_visible_unique_home_shortcut_does_not_create_failure_evidence(self):
        _, self.page = synthetic_home_pages()
        info, shot = self.get_evidence()
        self.assertEqual(info['reason'], 'page_not_observed')
        self.assertIsNone(shot)
        self.assertEqual(self.reads, 0)

    def test_toolbar_evidence_bounds_node_count_and_filters_digit_sequences_in_ids(self):
        occluded, _ = synthetic_home_pages()
        extra = tuple(Node('android.widget.TextView', PHONE, PACKAGE + ':id/x' + PHONE,
                           position=(.91, .055 + i / 1000), size=(.1, .018))
                      for i in range(30))
        self.page = Screen(PACKAGE, occluded.nodes + extra)
        info, shot = self.get_evidence()
        self.assertEqual(info['state'], 'captured')
        self.assertLessEqual(shot['sizeBytes'], 48 * 1024)
        with Image.open(BytesIO(base64.b64decode(shot['dataUrl'].split(',', 1)[1]))) as output:
            self.assertLessEqual(output.height, 820)
            metadata = output.info['WeComHomeToolbar']
        report = json.loads(metadata)
        self.assertEqual(report['cause'], 'notification_blocking')
        self.assertEqual(len(report['nodes']), 12)
        self.assertGreater(report['omitted'], 0)
        self.assertNotIn(PHONE, metadata)
        self.assertEqual(self.reads, 0)

    def test_phone_search_keeps_observed_editor_even_when_no_safe_pixels_exist(self):
        activity = PACKAGE + '/' + PACKAGE + '.friends.controller.WechatFriendAddSearchActivity'
        self.page = Screen(PACKAGE, (
            Node('android.widget.EditText', '手机号', PACKAGE + ':id/m0s',
                 position=(.57, .07), size=(.84, .04)),
            Node('android.widget.EditText', PHONE, 'com.vivo.ai.ime:id/composing_text',
                 position=(.5, .77), size=(.5, .05)),
        ))
        def unexpected_read():
            self.fail('the task already supplied the search tree')
        info, shot = self.get_evidence(check_context=lambda: (activity, 'original_window'),
                                       screenshot=unexpected_read, observe=unexpected_read)
        self.assertEqual(info['state'], 'captured')
        with Image.open(BytesIO(base64.b64decode(shot['dataUrl'].split(',', 1)[1]))) as output:
            metadata = output.info['WeComPhoneSearch']
        report = json.loads(metadata)
        self.assertEqual(report['count'], 1)
        self.assertEqual(report['nodes'][0]['id'], 'wecom/m0s')
        self.assertEqual(report['nodes'][0]['kind'], 'EditText')
        self.assertEqual(report['nodes'][0]['textRole'], 'phone_placeholder')
        self.assertNotIn(PHONE, metadata)
        self.assertNotIn('composing_text', metadata)

    def test_phone_search_records_missing_editor_without_reclassifying_the_page(self):
        activity = PACKAGE + '/.friends.controller.WechatFriendAddSearchActivity'
        self.page = Screen(PACKAGE, (Node('android.view.ViewGroup', '手机号', PACKAGE + ':id/o80',
                                         position=(.57, .07), size=(.84, .04)),))
        info, shot = self.get_evidence(check_context=lambda: (activity, 'original_window'))
        self.assertEqual(info['state'], 'captured')
        with Image.open(BytesIO(base64.b64decode(shot['dataUrl'].split(',', 1)[1]))) as output:
            report = json.loads(output.info['WeComPhoneSearch'])
        self.assertEqual(report['count'], 0)
        self.assertEqual(report['nodes'][0]['id'], 'wecom/o80')
        self.assertEqual(self.reads, 0)

    def test_search_tree_requires_the_exact_foreground_activity_and_lease(self):
        self.page = Screen(PACKAGE, (Node('android.widget.EditText', '手机号', PACKAGE + ':id/m0s',
                                         position=(.57, .07), size=(.84, .04)),))
        for context in (None, (PACKAGE + '/.friends.OtherActivity', 'original_window')):
            with self.subTest(context=context):
                info, shot = self.get_evidence(check_context=lambda: context)
                self.assertEqual(info['state'], 'unavailable')
                self.assertIsNone(shot)


if __name__ == '__main__':
    unittest.main()
