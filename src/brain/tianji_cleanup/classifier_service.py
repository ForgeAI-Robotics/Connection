"""LAN inference only. No Runtime, camera, robot SDK or actuator access."""
import argparse
import hmac
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
import json
from pathlib import Path
import sys
import threading


def main():
    p=argparse.ArgumentParser();p.add_argument('--runtime',type=Path,required=True)
    p.add_argument('--assets',type=Path,required=True);p.add_argument('--token-file',type=Path,required=True)
    p.add_argument('--bind',default='192.168.31.144');p.add_argument('--port',type=int,default=15002)
    a=p.parse_args();sys.path.insert(0,str(a.runtime))
    if a.token_file.is_symlink() or a.token_file.stat().st_mode&0o077:raise ValueError('Private token file required')
    token=a.token_file.read_text().strip()
    if len(token)<24:raise ValueError('Private token required')
    import numpy as np
    from pi05_grasp_model import GraspSuccessClassifier
    from pi05_trash_model import TrashSuccessClassifier
    models=dict(grasp=GraspSuccessClassifier(a.assets/'grasp_success/model.pt'),
                trash=TrashSuccessClassifier(a.assets/'trash_success/model.pt'))
    identity={k:dict(source_sha256=m.model_sha256,deployment_sha256=m.deployment_sha256) for k,m in models.items()}
    for m in models.values():m.predict(np.zeros((128,128,3),np.uint8),np.zeros((128,128,3),np.uint8))
    lock=threading.Lock()
    class Handler(BaseHTTPRequestHandler):
        def log_message(self,*args):pass
        def reply(self,code,data):
            body=json.dumps(data).encode();self.send_response(code)
            self.send_header('Content-Type','application/json');self.send_header('Content-Length',str(len(body)))
            self.send_header('Cache-Control','no-store');self.end_headers();self.wfile.write(body)
        def route(self):
            if not hmac.compare_digest(self.headers.get('Authorization',''),'Bearer '+token):
                return self.reply(401,dict(error='UNAUTHORIZED'))
            if self.command=='GET' and self.path=='/health':
                return self.reply(200,dict(ready=True,backend='torch_cpu_fp32',models=identity,robot_control=False))
            routes={f'/v1/classifiers/{k}/predict':k for k in models}
            if self.command!='POST' or self.path not in routes:return self.reply(404,dict(error='NOT_FOUND'))
            try:
                size=int(self.headers.get('Content-Length','0'))
                if size!=2*128*128*3:raise ValueError('Expected two uint8 RGB 128x128 views')
                pair=np.frombuffer(self.rfile.read(size),np.uint8).reshape(2,128,128,3)
                kind=routes[self.path]
                with lock:probability=models[kind].predict(pair[0],pair[1])
                self.reply(200,dict(probability=probability,kind=kind,**identity[kind]))
            except Exception as exc:self.reply(503,dict(error=type(exc).__name__))
        do_GET=route
        do_POST=route
    print(json.dumps(dict(ready=True,backend='torch_cpu_fp32',models=identity,robot_control=False)),flush=True)
    ThreadingHTTPServer((a.bind,a.port),Handler).serve_forever()


if __name__=='__main__':main()
