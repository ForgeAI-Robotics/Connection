"""Dedicated entry: never invokes G1 network application or its launchers."""
from pathlib import Path
import os
import argparse
import secrets
import json


def main():
    p=argparse.ArgumentParser();p.add_argument('--config',required=True);p.add_argument('--port',type=int,default=15000);a=p.parse_args()
    root=Path(__file__).resolve().parents[3]
    if not(root/'ISOLATED_TIANJI_INSTANCE').is_file():raise ValueError('ISOLATED_MARKER_MISSING')
    os.environ['CONNECTION_WORKSPACE']=str(root)
    from .service import CleanupService,create_app
    import yaml
    path=Path(a.config).resolve()
    if not path.is_relative_to(root):raise ValueError('CONFIG_MUST_BELONG_TO_THIS_INSTANCE')
    config=yaml.safe_load(path.read_text());service=CleanupService(root,config)
    token_file=root/'config/tianji_brain_api_token'
    if not token_file.exists():
        fd=os.open(token_file,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
        with os.fdopen(fd,'w') as f:f.write(secrets.token_urlsafe(32)+'\n')
    app=create_app(service,token_file.read_text().strip())
    app.run(host='127.0.0.1',port=a.port,debug=False,use_reloader=False,threaded=True)

if __name__=='__main__':main()
