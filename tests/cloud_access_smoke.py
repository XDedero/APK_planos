import json,urllib.request,urllib.error
from pathlib import Path
config=json.loads((Path(__file__).resolve().parents[1]/'web/app-config.json').read_text())
for path,expected in [('/health',200),('/registration/companies',200),('/projects',401)]:
    request=urllib.request.Request(config['apiBase']+path,headers={'apikey':config['publishableKey']})
    try:
        with urllib.request.urlopen(request,timeout=60) as response:
            status=response.status;body=response.read().decode()
    except urllib.error.HTTPError as exc:
        status=exc.code;body=exc.read().decode()
    print(path,status,body[:400])
    assert status==expected
    assert 'password_hash' not in body and 'client_secret' not in body and 'refresh_token' not in body
print('PASS: health, registration companies, unauthenticated access rejected, no master secrets in responses.')
