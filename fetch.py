"""Download one pinned Linux x86-64 CLI into ./bin. No installation or execution."""
import argparse
import base64
import hashlib
import json
from pathlib import Path
import shutil
import tarfile
import tempfile
import urllib.request

root = Path(__file__).resolve().parent
versions = json.loads((root/'versions.json').read_text())
parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument('version', choices=sorted(versions))
v = parser.parse_args().version
meta = versions[v]
dest = root/'bin'/v/'codex'
dest.parent.mkdir(exist_ok=True, parents=True)
if dest.exists():
    raise SystemExit("Destination already exists")
url = f'https://registry.npmjs.org/@openai/codex/-/codex-{v}-linux-x64.tgz'
if meta['url'] != url:
    raise SystemExit('Unexpected URL')
with tempfile.TemporaryFile() as f:
    with urllib.request.urlopen(url, timeout=60) as source:
        shutil.copyfileobj(source, f)
    f.seek(0)
    digest = base64.b64encode(hashlib.file_digest(f, 'sha512').digest()).decode()
    if 'sha512-' + digest != meta['integrity']:
        raise SystemExit('Package integrity mismatch')
    f.seek(0)
    with tarfile.open(fileobj=f, mode='r:gz') as tar:
        member = next(m for m in tar if m.isfile() and m.name in
                      ['package/vendor/x86_64-unknown-linux-musl/'+a+'/codex'
                       for a in ('bin', 'codex')])
        data = tar.extractfile(member).read()
        if hashlib.sha256(data).hexdigest() != meta['binary_sha256']:
            raise SystemExit('Binary digest mismatch')
        with dest.open('xb') as out:
            out.write(data)
        dest.chmod(0o700)
print(dest)
