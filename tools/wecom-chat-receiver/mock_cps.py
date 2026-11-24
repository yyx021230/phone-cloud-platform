"""Loopback CPS receive simulator; persists before ACK and deduplicates event IDs."""
import argparse
import hashlib
import hmac
import json
import os
import sqlite3
import threading
import time
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer


def create_server(db_path,port=0,*,secret=None,fail_first=0,delay_first_ack=0):
    db=sqlite3.connect(db_path,check_same_thread=False);db.execute('PRAGMA synchronous=FULL')
    db.execute('CREATE TABLE IF NOT EXISTS received(event_id TEXT PRIMARY KEY,body BLOB,deliveries INTEGER NOT NULL)')
    db.commit();lock=threading.Lock();state={'failures':fail_first,'delay':delay_first_ack}
    class Handler(BaseHTTPRequestHandler):
        def log_message(self,*a):pass
        def do_POST(self):
            if self.path not in ('/chat/events','/api/v1/chat/events'):self.send_error(404);return
            size=int(self.headers.get('Content-Length','0'))
            if not 0<size<=262144:self.send_error(413);return
            raw=self.rfile.read(size)
            if secret and not hmac.compare_digest(self.headers.get('X-Chat-Signature',''),hmac.new(secret.encode(),raw,hashlib.sha256).hexdigest()):
                self.send_error(401);return
            try:body=json.loads(raw);eid=body['event_id']
            except Exception:self.send_error(400);return
            if self.headers.get('X-Event-ID')!=eid:self.send_error(400);return
            with lock,db:
                prior=db.execute('SELECT body FROM received WHERE event_id=?',(eid,)).fetchone()
                if prior and bytes(prior[0])!=raw:self.send_error(409);return
                db.execute('INSERT INTO received VALUES(?,?,1) ON CONFLICT(event_id) DO UPDATE SET deliveries=deliveries+1',(eid,raw))
            # Simulate a lost/failed ACK AFTER committing the event, so retry must dedup.
            with lock:
                fail=state['failures']>0
                if fail:state['failures']-=1
                delay=state['delay'];state['delay']=0
            if delay:time.sleep(delay)
            if fail:self.send_error(503);return
            data=json.dumps({'accepted':True,'event_id':eid}).encode()
            try:
                self.send_response(200);self.send_header('Content-Type','application/json');self.send_header('Content-Length',str(len(data)));self.end_headers();self.wfile.write(data)
            except (BrokenPipeError,ConnectionResetError):
                pass
    server=ThreadingHTTPServer(('127.0.0.1',port),Handler)
    server.receipt_db=db
    return server


if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('--database',required=True);p.add_argument('--port',type=int,default=8798);p.add_argument('--fail-first',type=int,default=0);args=p.parse_args()
    os.umask(0o077);server=create_server(args.database,args.port,fail_first=args.fail_first)
    print(json.dumps({'listening':'http://127.0.0.1:'+str(server.server_port)+'/chat/events'}),flush=True)
    try:server.serve_forever()
    except KeyboardInterrupt:pass
    finally:server.server_close();server.receipt_db.close()
