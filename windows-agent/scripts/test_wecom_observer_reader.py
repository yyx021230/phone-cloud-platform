"""Windows adapter wiring with fake RPC/lease/shell, never a real connection."""
import importlib.util
from pathlib import Path
from types import SimpleNamespace
import time
import unittest
from unittest.mock import patch

spec=importlib.util.spec_from_file_location('observer_host_fixture',Path(__file__).with_name('wecom_platform_preview.py'))
host=importlib.util.module_from_spec(spec);spec.loader.exec_module(host)


class ReaderTests(unittest.TestCase):
    def setUp(self):
        host.CANCELLED.clear();host.deadline=time.monotonic()+60
        host.config=dict(taskId='fixture-task',deviceId='adb:fixture',androidUser=0,mode='send',
                         phoneNumber='13800008000',remarkName='fixture',description='fixture',requireRemarkPhone=True)
        host.selected_user=0
        self.clients=[];self.sessions=[]
        fixture=self
        class Client:
            def __init__(self,endpoint):
                fixture.clients.append(self);self.transport=SimpleNamespace(send=lambda request,timeout=None:dict(payload={},children=[]))
            def set_timeout(self,value):self.timeout=value
            def remote(self,name):
                fixture.assertEqual(name,'poco-uiautomation-framework')
                def dump():return self.transport.send(dict(uri=name,method=[['getattr','dumper'],['getattr','dumpHierarchy'],['call',[]]]),timeout=1)
                return SimpleNamespace(dumper=SimpleNamespace(dumpHierarchy=dump))
        class Session:
            def __init__(self,client):self.closed=False;fixture.sessions.append(self)
            def close(self):self.closed=True
        self.u=SimpleNamespace(AndroidRpcClient=Client)
        self.patches=[patch('wecom_rpc_session.LocalRpcSession',Session),
                      patch.object(host,'causal_business_budget',SimpleNamespace(revoked=False,deadline=time.monotonic()+60)),
                      patch.object(host,'foreground_info',return_value=('com.tencent.wework',0,'owned.activity'))]
        for p in self.patches:p.start();self.addCleanup(p.stop)

    def test_existing_forward_read_only_rpc_package_filter_and_owned_session_close(self):
        reads=[]
        def shell(command,**kwargs):
            self.assertEqual(command,'dumpsys notification --noredact --package com.tencent.wework')
            reads.append(1)
            return ('TextToastRecord{a1 12:com.tencent.wework/u0a13 token=BinderProxy@c1 text=已发送 duration=0}'
                    if len(reads)>1 else '')
        with patch.object(host,'shell',side_effect=shell),patch.object(host,'lease_valid',side_effect=AssertionError('observer must not concurrently consume the input ticket')):
            obs,session=host.invitation_observer_for(self.u,18081)
            try:
                obs.arm();obs.mark_click();proof=obs.finish(.3)
                self.assertIsNotNone(proof);self.assertEqual(proof['taskId'],'fixture-task')
                with self.assertRaisesRegex(host.SafeStop,'not_read_only'):
                    self.clients[0].transport.send(dict(uri='poco-uiautomation-framework',method=[['getattr','inputer'],['getattr','click']]),timeout=1)
            finally:self.assertTrue(obs.close());session.close()
        self.assertEqual(len(self.clients),1);self.assertTrue(self.sessions[0].closed)

    def test_cancel_expired_ticket_and_wrong_user_stop_before_reading(self):
        for failure in ('cancel','expired','wrong_user'):
            with self.subTest(failure=failure),patch.object(host,'shell',side_effect=AssertionError('no notification read')):
                host.CANCELLED.clear();host.causal_business_budget.deadline=time.monotonic()+60
                if failure=='cancel':host.CANCELLED.set()
                if failure=='expired':host.causal_business_budget.deadline=time.monotonic()-1
                with patch.object(host,'foreground_info',return_value=('com.tencent.wework',999 if failure=='wrong_user' else 0,'owned')):
                    obs,session=host.invitation_observer_for(self.u,18081)
                    try:
                        with self.assertRaises(host.SafeStop):obs.arm()
                    finally:obs.close();session.close()
        host.CANCELLED.clear()
