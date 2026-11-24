import json
import unittest
from unittest.mock import Mock,patch

from phone import LocalPhone,PACKAGE,shape_observation
from receiver import ReceiveError
from run import report_receive_failure


class DiagnosticTests(unittest.TestCase):
    def tree(self):
        return {'payload':{'name':PACKAGE+':id/j62','visible':True},'children':[
            {'payload':{'name':PACKAGE+':id/cyi','visible':True,'text':'body-never-log-13000000000',
                        'desc':'private-description','pos':[.5,.5],'size':[1,.2]},'children':[]}
            for _ in range(40)]}

    def test_failures_are_rate_limited_per_phone_and_never_contain_names_bodies_or_secrets(self):
        shape=shape_observation(self.tree());self.assertEqual(len(shape['rows']),12)
        device=Mock(last_shape=shape)
        with patch('run._FAILURE_REPORTS',{}),patch('run.time.monotonic',side_effect=[100,100,101,161]),self.assertLogs('wecom.chat')as logs:
            report_receive_failure('203','private-recipient-name','a'*64,'poll',device)
            report_receive_failure('204','private-recipient-name','chat_rich_shape_unconfirmed','poll',device)
            report_receive_failure('203','private-recipient-name','chat_rich_shape_unconfirmed','poll',device)
            report_receive_failure('203','private-recipient-name','chat_rich_shape_unconfirmed','poll',device)
        self.assertEqual(len(logs.records),3)
        serialized=''.join(r.getMessage()for r in logs.records)
        for value in ('body-never-log','13000000000','private-description','private-recipient-name','a'*64):
            self.assertNotIn(value,serialized)
        self.assertEqual(json.loads(logs.records[0].getMessage())['code'],'chat_receive_transport_error')
        with patch('run._FAILURE_REPORTS',{}),patch('run.LOGGER.warning',side_effect=OSError('unavailable')):
            report_receive_failure('203','private-recipient-name','chat_rich_shape_unconfirmed','poll',device)

    def test_structural_capture_preserves_original_error_and_is_cleared_on_a_real_success(self):
        p=object.__new__(LocalPhone);error=ReceiveError('chat_rich_shape_unconfirmed')
        p.read_messages_for_title=Mock(side_effect=error)
        with self.assertRaises(ReceiveError)as raised:p.messages(self.tree(),'test')
        self.assertIs(raised.exception,error);self.assertEqual(p.last_shape['row_count'],40)
        p.read_messages_for_title=Mock(return_value=([],{}));p.messages(self.tree(),'test')
        self.assertIsNone(p.last_shape)


if __name__=='__main__':unittest.main()
