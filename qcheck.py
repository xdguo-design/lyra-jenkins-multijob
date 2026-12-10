# -*- coding: utf-8 -*-
import json, io, time, requests
u = json.load(io.open('data/users.json', encoding='utf-8'))['guoxudong']
base = 'http://192.168.16.170:8080'
job = base + '/job/hip-ds/job/cf-base-drug-ds/job/cf-base-drug-all'
s = requests.Session()
s.auth = ('guoxudong', u['jenkins']['token'])
r = s.get(base + '/crumbIssuer/api/json', timeout=10)
crumb = r.json()
s.headers.update({crumb['crumbRequestField']: crumb['crumb']})
r = s.post(job + '/build', timeout=15, allow_redirects=False)
print('submit status:', r.status_code, '| Location:', r.headers.get('Location'))
loc = r.headers.get('Location') or ''
m = loc.rfind('/queue/item/')
if m < 0:
    print('no queue item'); raise SystemExit
ql = loc.rstrip('/')
for i in range(8):
    rr = s.get(ql + '/api/json', timeout=10)  # 跟随重定向
    ct = rr.headers.get('Content-Type', '')
    print(f'[{i}] {rr.status_code} {rr.url[-60:]} ct={ct[:30]}')
    if 'json' in ct:
        d = rr.json()
        print('    keys:', sorted(d.keys())[:12])
        print('    executable:', d.get('executable'), '| cancelled:', d.get('cancelled'), '| why:', d.get('why'))
        if d.get('executable') or d.get('number'):
            print('    build url:', (d.get('executable') or {}).get('url'), 'number:', d.get('number'))
    else:
        print('    (HTML/404 body len', len(rr.text), ')')
    b = s.get(job + '/api/json?tree=lastBuild[number,building,result]', timeout=10).json()
    lb = b.get('lastBuild') or {}
    print('    lastBuild #%s building=%s result=%s' % (lb.get('number'), lb.get('building'), lb.get('result')))
    if lb.get('number', 0) >= 85 and lb.get('result'):
        print('BUILD #85 DONE')
        break
    time.sleep(3)
