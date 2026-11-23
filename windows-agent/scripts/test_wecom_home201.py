"""Exact native 201 shortcut role; never match search, group menu or unknown text."""
import unittest
from unittest.mock import Mock, patch
import wecom_platform_preview as host
from dataclasses import replace
import wecom_invite_preview as w

class Home201Tests(unittest.TestCase):
    def page(self):
        # Generated role/geometry fixture; no saved hierarchy or account data.
        def node(resource, text='', desc='', pos=(.9,.065), size=(.13,.06)):
            return w.Node(kind='android.widget.TextView', text=text, name=f'{w.PACKAGE}:id/{resource}',
                          desc=desc, enabled=True, position=pos, size=size)
        return w.Screen(w.PACKAGE, (
            node('o7a', desc='搜索，按钮', pos=(.8,.065)),
            node('o70', desc='快捷操作，有新提醒，按钮', pos=(.93,.065)),
            node('o73', pos=(.968,.052), size=(.02,.018)),
            *(node('ibi', text, pos=(x,.984), size=(.2,.015))
              for x,text in ((.1,'消息'),(.7,'工作台'),(.9,'通讯录'))),
        ))

    def test_observed_shortcut_is_unique_and_search_and_dot_are_ignored(self):
        page=self.page();node=w.resolve_action('open_menu',page,'13800008000')
        self.assertEqual(node.name,'com.tencent.wework:id/o70')
        self.assertEqual(node.desc,'快捷操作，有新提醒，按钮')

    def test_group_more_role_and_unobserved_description_are_rejected(self):
        page=self.page()
        for description in ('更多，按钮','快捷操作，未知按钮'):
            changed=w.Screen(w.PACKAGE,tuple(replace(n,desc=description) if n.name.endswith('/o70') else n for n in page.nodes))
            with self.assertRaises(w.StopPreview):w.resolve_action('open_menu',changed,'13800008000')

    def test_same_description_on_unknown_resource_and_duplicate_candidates_reject(self):
        page=self.page();target=w.resolve_action('open_menu',page,'13800008000')
        unknown=w.Screen(w.PACKAGE,tuple(replace(n,name='com.tencent.wework:id/unobserved') if n==target else n for n in page.nodes))
        with self.assertRaises(w.StopPreview):w.resolve_action('open_menu',unknown,'13800008000')
        with self.assertRaises(w.StopPreview):w.resolve_action('open_menu',w.Screen(w.PACKAGE,page.nodes+(replace(target,position=(.9,.1)),)),'13800008000')

    def test_v2156a_observed_shortcut_rejects_different_roles(self):
        page=self.page()
        original=w.resolve_action('open_menu',page,'13800008000')
        observed=replace(original,name='com.tencent.wework:id/o7b')
        changed=w.Screen(w.PACKAGE,tuple(observed if n==original else n for n in page.nodes))
        self.assertEqual(w.resolve_action('open_menu',changed,'13800008000'),observed)
        without_description=replace(observed,desc='')
        minimal=w.Screen(w.PACKAGE,tuple(without_description if n==observed else n for n in changed.nodes))
        self.assertEqual(w.resolve_action('open_menu',minimal,'13800008000'),without_description)
        for role in ('快捷操作，按钮','搜索，按钮'):
            wrong=w.Screen(w.PACKAGE,tuple(replace(n,desc=role) if n==observed else n for n in changed.nodes))
            with self.assertRaises(w.StopPreview):w.resolve_action('open_menu',wrong,'13800008000')

    def test_nonhome_does_not_enter_shortcut(self):
        page=self.page();page=w.Screen(w.PACKAGE,tuple(n for n in page.nodes if n.text!='通讯录'))
        with self.assertRaises(w.StopPreview):w.resolve_action('open_menu',page,'13800008000')

class HomeReadRetryTests(unittest.TestCase):
    @staticmethod
    def error(name):
        cause = type(name, (Exception,), {})()
        failed = host.RpcDeliveryUnknown('wecom_rpc_delivery_unknown_no_replay')
        failed.__cause__ = cause
        return failed

    def test_fresh_home_snapshot_after_read_timeout(self):
        snapshot = Mock(side_effect=[self.error('ReadTimeout'), 'fresh hierarchy'])
        validate = Mock()
        self.assertEqual(host.read_home_snapshot(snapshot, validate, sleep=Mock()), 'fresh hierarchy')
        self.assertEqual(snapshot.call_count, 2)
        validate.assert_called_once_with()

    def test_second_timeout_and_connection_errors_do_not_replay(self):
        for errors, count in [(['ReadTimeout', 'ReadTimeout'], 2), (['ConnectionResetError'], 1)]:
            with self.subTest(errors=errors):
                snapshot = Mock(side_effect=[self.error(name) for name in errors])
                with self.assertRaises(host.RpcDeliveryUnknown):
                    host.read_home_snapshot(snapshot, Mock(), sleep=Mock())
                self.assertEqual(snapshot.call_count, count)

    def test_stale_lease_or_changed_foreground_prevents_second_read(self):
        for code in ('device_lease_lost', 'adb_process_changed', 'wrong_foreground_app'):
            with self.subTest(code=code):
                snapshot = Mock(side_effect=[self.error('ReadTimeout'), 'fresh hierarchy'])
                with self.assertRaisesRegex(host.SafeStop, code):
                    host.read_home_snapshot(snapshot, Mock(side_effect=host.SafeStop(code)), sleep=Mock())
                snapshot.assert_called_once()

    def test_recipient_revalidation_limits_retry_to_the_enabled_observation(self):
        validate = Mock()
        wake = Mock()
        driver = host.PreviewRemarkEntryDriver(object(), lambda: w.PACKAGE, lambda: True, wake)
        reads = Mock(side_effect=[self.error('ReadTimeout'), 'fresh awake hierarchy', self.error('ReadTimeout')])
        with patch.object(host.remarks.PocoRemarkDriver, 'snapshot', reads):
            driver.recipient_read_revalidate = validate
            self.assertEqual(driver.snapshot(), 'fresh awake hierarchy')
            driver.recipient_read_revalidate = None
            with self.assertRaises(host.RpcDeliveryUnknown):
                driver.snapshot()
        validate.assert_called_once_with()
        self.assertEqual(reads.call_count, 3)
        self.assertEqual(wake.call_count, 2)
