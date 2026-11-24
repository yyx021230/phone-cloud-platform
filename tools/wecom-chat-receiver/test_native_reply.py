import re
import unittest
from unittest.mock import Mock,patch

from native_reply import action,ASSET_SHA256
from receiver import ReceiveError
from reply import ReplyPhone


class NativeReplyTest(unittest.TestCase):
    def device(self,result='reply_action_ok'):
        dev=Mock(phone='201')
        dev.wecom_build.return_value='84802'
        def shell(command):
            if 'sha256sum'in command:
                path=re.search(r'/data/local/tmp/pc-wecom-reply-[a-f0-9]+\.jar',command)[0]
                return ASSET_SHA256+' '+path
            return 'removed'if command.startswith('rm -f ')else result
        dev.shell.side_effect=shell
        return dev

    def test_unicode_shell_metacharacters_are_encoded_and_owned_asset_is_removed(self):
        dev=self.device();body='中文 `test` $(test)'
        action(dev,'set','123','',body)
        commands=[x.args[0]for x in dev.shell.call_args_list]
        self.assertEqual(sum('WecomReplyAction'in x for x in commands),1)
        self.assertTrue(commands[-1].startswith('rm -f /data/local/tmp/pc-wecom-reply-'))
        self.assertFalse(any(body in command for command in commands))

    def test_unknown_action_delivery_is_not_retried(self):
        dev=self.device('wecom_reply_action_unconfirmed')
        with self.assertRaisesRegex(ReceiveError,'action_unconfirmed'):action(dev,'click','123','hello')
        self.assertEqual(sum('WecomReplyAction'in x.args[0]for x in dev.shell.call_args_list),1)
        self.assertTrue(dev.shell.call_args.args[0].startswith('rm -f '))

    def test_new_build_is_explicit_and_a_build_change_prevents_any_editor_action(self):
        dev=self.device();dev.phone='204';dev.wecom_build.return_value='86360'
        action(dev,'set','测试会话','','test')
        commands=[c.args[0]for c in dev.shell.call_args_list if 'WecomReplyAction'in c.args[0]]
        self.assertEqual(len(commands),1);self.assertTrue(commands[0].endswith(' 86360'))
        dev=self.device();dev.wecom_build.side_effect=['84802','86360']
        with self.assertRaisesRegex(ReceiveError,'build_changed'):action(dev,'set','测试会话','','test')
        self.assertFalse(any('WecomReplyAction'in c.args[0]for c in dev.shell.call_args_list))
        self.assertTrue(dev.shell.call_args.args[0].startswith('rm -f '))

    def test_unknown_build_stops_before_staging_an_asset(self):
        dev=self.device();dev.wecom_build.side_effect=ReceiveError('chat_wecom_build_unsupported')
        with self.assertRaisesRegex(ReceiveError,'build_unsupported'):action(dev,'set','测试会话','','test')
        dev.shell.assert_not_called()

    def test_native_send_claim_is_durable_before_one_click_attempt(self):
        dev=self.device();adapter=ReplyPhone(dev,'123');control=object()
        adapter.screen=Mock(return_value=([],{'text':'hello'}));adapter.send_control=Mock(return_value=control)
        sequence=[]
        with patch('native_reply.action',side_effect=lambda *_:sequence.append('click')):
            adapter.click_once('hello',control,lambda:sequence.append('claim'))
        self.assertEqual(sequence,['claim','click'])

    def test_group_editor_uses_verified_display_title_and_freezes_activity(self):
        dev=self.device();title='项目群（3）';package='com.tencent.wework'
        dev.resumed_activity.return_value=(package,'.msg.controller.ExternalGroupMessageListActivity')
        dev.messages.return_value=([],{})
        def node(id,text,type):return {'payload':{'name':package+':id/'+id,'text':text,'type':type,'visible':True,'enabled':True}}
        dev.tree.return_value={'children':[node('o6j',title,'android.widget.TextView'),node('iu5','','android.widget.EditText')]}
        adapter=ReplyPhone(dev,'local:group');adapter.screen()
        self.assertEqual(adapter.recipient_title,title)
        self.assertEqual(adapter.activity,dev.resumed_activity.return_value)
        with patch('native_reply.action')as perform:
            editor=adapter.screen()[1];adapter.set_editor(editor,'你好')
            self.assertEqual(perform.call_args.args[2],title)
        dev.tree.return_value={'children':[node('o6j','其他群（3）','android.widget.TextView'),node('iu5','','android.widget.EditText')]}
        with self.assertRaisesRegex(ReceiveError,'recipient_unconfirmed'):adapter.screen()


if __name__=='__main__':unittest.main()
