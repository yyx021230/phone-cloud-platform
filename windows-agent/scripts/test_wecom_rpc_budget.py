"""Local sockets demonstrate bounded waits and no replay after uncertain UI."""
import http.server
import socket
import threading
import time
import types
import unittest
import urllib.request
import wecom_invite_preview as w
from wecom_rpc_budget import bound_rpc_transport, RpcDeliveryUnknown,rpc_failure_details,safe_rpc_failure
from test_wecom_invite_preview import HOME, PHONE


class BudgetTests(unittest.TestCase):
    def test_fixed_failure_categories_never_include_exception_or_request_text(self):
        cases=[(TimeoutError('private phone token'),'timeout'),(ConnectionResetError(10054,'private'),'connection_closed')]
        for name,reason in(('ReadTimeout','read_timeout'),('ConnectTimeout','connect_timeout'),('PeerDenied','peer_verification_failed'),('UntrustedCustomerText','unknown')):
            cases.append((type(name,(Exception,),{})('private'),reason))
        for error,reason in cases:
            details=rpc_failure_details(error);self.assertEqual(details['reason'],reason)
            self.assertNotIn('private',str(details));self.assertIsNotNone(safe_rpc_failure(details))
        for value in({'reason':'private','errorType':'TimeoutError'},{'reason':'timeout','errorType':'TimeoutError','message':'private'},
                      {'reason':'timeout','errorType':'TimeoutError','elapsedMs':True}):self.assertIsNone(safe_rpc_failure(value))

    def test_observer_failure_cannot_mask_original_error_or_replay(self):
        calls=[];observed=[];original=TimeoutError('private')
        class Transport:
            def send(self,request,timeout=None):calls.append(timeout);raise original
        def observer(error):observed.append(error);raise ValueError('evidence unavailable')
        client=types.SimpleNamespace(transport=Transport());bound_rpc_transport(client,3,on_error=observer)
        with self.assertRaises(RpcDeliveryUnknown)as failure:client.transport.send({'secret':'private'})
        self.assertIs(failure.exception.__cause__,original);self.assertEqual(calls,[3]);self.assertEqual(observed,[original])

    def test_real_http_wait_stops_and_uncertain_action_is_not_replayed(self):
        entered=threading.Event();release=threading.Event();calls=[]
        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                self.rfile.read(int(self.headers.get('Content-Length','0')))
                calls.append('accepted');entered.set();release.wait(3)
                try:self.send_response(200);self.end_headers();self.wfile.write(b'{}')
                except (BrokenPipeError,ConnectionResetError,ConnectionAbortedError):pass
            def log_message(self,*args):pass
        server=http.server.ThreadingHTTPServer(('127.0.0.1',0),Handler);server.daemon_threads=True
        thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
        # This is a loopback timeout fixture. Inheriting a workstation proxy
        # can fail before our receiver ever accepts the intended request.
        opener=urllib.request.build_opener(urllib.request.ProxyHandler({}))
        class Transport:
            def send(self,request,timeout=None):
                req=urllib.request.Request('http://127.0.0.1:%d/'%server.server_port,data=b'{}')
                with opener.open(req,timeout=timeout) as response:return response.read()
        client=types.SimpleNamespace(transport=Transport());bound_rpc_transport(client,.15)
        class Driver:
            def snapshot(self):return HOME
            def apply(self,action,expected,phone,check_budget):
                check_budget();client.transport.send({'method':'uncertain UI operation'},timeout=None)
        try:
            started=time.monotonic();out=w.run_preview(Driver(),{'phoneNumber':PHONE},sleep=lambda _:None)
            self.assertTrue(entered.is_set());self.assertEqual(out['code'],'wecom_rpc_delivery_unknown_no_replay')
            self.assertEqual(calls,['accepted']);self.assertLess(time.monotonic()-started,1.5)
            self.assertFalse(out['invitationSent'])
        finally:release.set();server.shutdown();server.server_close();thread.join(2)

    def test_shorter_async_timeout_and_other_instance_are_preserved(self):
        calls=[]
        class Transport:
            def send(self,request,timeout=None):calls.append(timeout);return 'ok'
        a=types.SimpleNamespace(transport=Transport());b=types.SimpleNamespace(transport=Transport())
        bound_rpc_transport(a,3)
        a.transport.send({},timeout=.3);a.transport.send({},timeout=8);b.transport.send({},timeout=None)
        self.assertEqual(calls,[.3,3,None])

    def test_transport_failure_is_not_retried_and_bad_budgets_are_rejected(self):
        calls=[]
        class Transport:
            def send(self,request,timeout=None):calls.append(1);raise TimeoutError('private details')
        for value in (0,-1,True,float('nan'),11):
            with self.assertRaises(ValueError):bound_rpc_transport(types.SimpleNamespace(transport=Transport()),value)
        client=types.SimpleNamespace(transport=Transport());bound_rpc_transport(client)
        with self.assertRaises(RpcDeliveryUnknown) as raised:client.transport.send({})
        self.assertIsInstance(raised.exception.__cause__,TimeoutError)
        self.assertNotIn('private',str(raised.exception))
        self.assertEqual(calls,[1])
        with self.assertRaises(ValueError):bound_rpc_transport(client)
        for value in (0,-1,True,float('inf')):
            with self.assertRaises(ValueError):client.transport.send({},timeout=value)
        self.assertEqual(calls,[1])

    def test_sdk_disconnect_retry_cannot_repeat_an_applied_write(self):
        class TransportDisconnected(Exception): pass
        applied=[]; sleeps=[]
        class Transport:
            def send(self,request,timeout=None):
                applied.append(1)
                raise TransportDisconnected('delivered_then_response_lost')
        client=types.SimpleNamespace(transport=Transport());bound_rpc_transport(client)
        def sdk_set_attr():
            for _ in range(3):
                try:return client.transport.send({'method':'setAttr'})
                except TransportDisconnected:sleeps.append(3)
        with self.assertRaises(RpcDeliveryUnknown):sdk_set_attr()
        self.assertEqual(applied,[1]);self.assertEqual(sleeps,[])


if __name__=='__main__':unittest.main()
