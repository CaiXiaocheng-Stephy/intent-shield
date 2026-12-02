"""可选DOM交互验证：先在本目录npm install，再从项目根执行本脚本。"""
import copy
import json
import subprocess
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from werkzeug.serving import make_server, WSGIRequestHandler

ROOT=Path(__file__).resolve().parents[2]
sys.path[:0]=[str(ROOT),str(ROOT/'tests')]
from app import create_app
from fixtures import envelope, output

class Quiet(WSGIRequestHandler):
    def log_request(self,*args,**kwargs):pass

class Model(BaseHTTPRequestHandler):
    scenario='full'
    def log_message(self,*args):pass
    def do_POST(self):
        body=json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        model=output()
        if self.scenario=='missing':
            model['constraints']={k:{'value':None,'evidence':None} for k in model['constraints']}
            model['requirements'][0]['amount']={'value':None,'evidence':None}
        if self.scenario=='diagnostics':
            model['requirements'][1]['amount']['value']='9999'
            model['constraints']['valid_days']['value']=366
        if self.scenario=='feedback':
            model['feedback']={'summary':'已识别三笔付款，请补充最低保留余额。','questions':['付款后至少要保留多少澳门元？']}
            model['constraints']['min_balance']={'value':None,'evidence':None}
        raw=b'invalid-json' if body['messages'][1]['content']=='BAD_JSON' else envelope(model)
        self.send_response(200);self.send_header('Content-Length',str(len(raw)));self.end_headers();self.wfile.write(raw)

def main():
    model_server=ThreadingHTTPServer(('127.0.0.1',0),Model);mt=threading.Thread(target=model_server.serve_forever,daemon=True);mt.start()
    try:
        for scenario in ('full','missing','pause','failure','diagnostics','feedback'):
            Model.scenario=scenario
            with tempfile.TemporaryDirectory() as tmp, patch('intent_shield.risk_score',return_value=0):
                app=create_app({'DATABASE':str(Path(tmp)/'dom.sqlite3'),'INITIAL_BALANCE':'3600' if scenario=='pause' else '5000','SECRET_KEY':'test-only',
                    'AI_BASE_URL':f'http://127.0.0.1:{model_server.server_port}/v1','AI_MODEL':'local-fixture','AI_API_KEY':'dummy-key','DRAFT_MODE':'ai'})
                server=make_server('127.0.0.1',0,app,threaded=True,request_handler=Quiet);st=threading.Thread(target=server.serve_forever,daemon=True);st.start()
                try:
                    p=subprocess.run(['node',str(ROOT/'tests/frontend/verify.cjs'),f'http://127.0.0.1:{server.server_port}/',scenario],text=True,capture_output=True,timeout=35)
                    print(p.stdout.strip())
                    if p.returncode:print(p.stderr);return p.returncode
                finally:server.shutdown();server.server_close();st.join(2)
    finally:model_server.shutdown();model_server.server_close();mt.join(2)
    return 0

if __name__=='__main__':raise SystemExit(main())
