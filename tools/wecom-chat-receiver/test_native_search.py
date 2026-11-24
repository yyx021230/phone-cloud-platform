import re
import unittest
from unittest.mock import Mock

from native_search import ASSET_SHA256, set_query, validate_query
from receiver import ReceiveError


class NativeSearchTests(unittest.TestCase):
    def device(self, result='search_action_ok', cursor='0'):
        device=Mock(phone='203')
        device.wecom_build.return_value='84802'
        def shell(command):
            if command=='dumpsys input_method':
                return 'packageName=com.tencent.wework mCursorSelStart='+cursor+' mCursorSelEnd='+cursor
            if 'sha256sum' in command:
                remote=re.search(r'/data/local/tmp/pc-wecom-search-[a-f0-9]+\.jar',command)[0]
                return ASSET_SHA256+' '+remote
            return 'removed' if command.startswith('rm -f ') else result
        device.shell.side_effect=shell
        return device

    def test_unicode_and_shell_characters_are_encoded_and_action_is_once(self):
        device=self.device();name='示例群聊 `test` $(test)'
        set_query(device,name)
        commands=[call.args[0]for call in device.shell.call_args_list]
        self.assertEqual(sum('WecomSearchAction' in c for c in commands),1)
        self.assertFalse(any(name in c for c in commands))
        self.assertTrue(commands[-1].startswith('rm -f '))

    def test_nonempty_input_is_not_cleared_or_overwritten(self):
        device=self.device(cursor='2')
        with self.assertRaisesRegex(ReceiveError,'input_not_empty'):set_query(device,'示例群聊')
        self.assertEqual(device.shell.call_count,1)

    def test_uncertain_action_is_not_replayed_and_owned_asset_is_removed(self):
        device=self.device('wecom_search_action_unconfirmed:action_rejected')
        with self.assertRaisesRegex(ReceiveError,'action_rejected'):set_query(device,'示例群聊')
        self.assertEqual(sum('WecomSearchAction' in call.args[0]for call in device.shell.call_args_list),1)
        self.assertTrue(device.shell.call_args.args[0].startswith('rm -f '))

    def test_name_is_not_truncated_or_interpreted_as_a_command(self):
        for value in ('',' name','name\n','name\u2028','x'*201):
            with self.subTest(value=repr(value)),self.assertRaises(ReceiveError):validate_query(value)
        self.assertEqual(validate_query('中文🌟 $()'),'中文🌟 $()')


if __name__=='__main__':unittest.main()
