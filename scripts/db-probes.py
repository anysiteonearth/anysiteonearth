"""Check schema reload with two independent, short-lived API sessions."""
import base64
import hashlib
import hmac
import json
import os
import sys
import time
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


def encode(data):
    return base64.urlsafe_b64encode(data).rstrip(b'=')


def token(user):
    claims = dict(role='check_denied' if user == 'denied' else 'anysite_app_rw',
                  sub=user, tenant=user, exp=int(time.time()) + 120)
    data = encode(b'{"alg":"HS256","typ":"JWT"}') + b'.' + encode(json.dumps(claims).encode())
    signature = hmac.digest(os.environ['PGRST_JWT_SECRET'].encode(), data, hashlib.sha256)
    return (data + b'.' + encode(signature)).decode()


def rpc(user, name, expected=200, retry=False, **args):
    req = Request('http://127.0.0.1:39001/rpc/' + name, json.dumps(args).encode(),
                  {'Authorization': 'Bearer ' + token(user), 'Content-Type': 'application/json'})
    deadline = time.monotonic() + 15
    while True:
        try:
            with urlopen(req, timeout=3) as response:
                status, body = response.status, response.read()
        except HTTPError as err:
            status, body = err.code, err.read()
        except URLError:
            status, body = 0, b''
        if status == expected:
            return json.loads(body) if body else None
        if not retry or time.monotonic() > deadline or status not in (0, 404, 503):
            raise RuntimeError((name, status, body[:400]))
        time.sleep(0.2)


def check(ok, message):
    if not ok:
        raise RuntimeError(message)


owner = '32dfdc92-497e-4458-b115-d11fa6de7632'
probe = 'claim_site_scene'
args = {}
if sys.argv[1] == 'before':
    check(rpc(owner, 'ci_ping', retry=True) == 1, 'API unavailable')
    check(rpc(owner, probe, expected=404, **args)['code'] == 'PGRST202', 'RPC already present')
    print('API ready, new RPC absent')
else:
    result = rpc(owner, probe, retry=True, **args)
    check(len(result) == 1 and result[0]['status'] == 'acquiring', 'scene claim failed')
    check(rpc(owner, probe) == [], 'duplicate claim')
    check(rpc(owner, 'ci_ping') == 1, 'old API unavailable')
    denied = rpc('denied', probe, expected=403, **args)
    check(denied['code'] == '42501', 'unexpected denial')
    print('Hotload, API readback and unprivileged role denial OK')
