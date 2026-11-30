"""Audit the one verification-only PR against its owner-reviewed base."""
import base64
import hashlib
import json
import os
from pathlib import Path
import subprocess

BASE = '21a52d12cda44492794068dd2004e312024e7311'
INVENTORY_SHA256 = 'e2ae6e72beffbf0f9729c657be4f14baa0dcc26900b65c94f8c91e09277eb055'
VENDOR = 'vendor/solana-buffer-layout-utils-0.3.0-mintbot.1.tgz'


def operational(path):
    p = Path(path)
    return (p.suffix in {'.wal', '.jsonl', '.lock', '.log', '.pyc', '.dump', '.cms', '.sqlite', '.db', '.pem', '.key', '.p12', '.pfx'}
            or '/runtime/' in path or '/__pycache__/' in path
            or path.endswith(('.tar.gz', '.json.gz', '.zip', '.7z', '.tar'))
            or (p.suffix == '.tgz' and path != VENDOR)
            or p.name in {'.env', 'cloud.env', 'credentials.json', 'id_rsa', 'id_ed25519'}
            or path.startswith(('private/', 'backups/', 'data/', '.aws/', '.ssh/')))


def git(*args):
    return subprocess.check_output(['git', *args])


def inventory(commit):
    records = git('ls-tree', '-rz', commit).split(b'\0')[:-1]
    return [record for record in records
            if operational(record.split(b'\t', 1)[1].decode())]


if os.environ['PR_BASE'] != BASE:
    raise SystemExit('Reviewed main changed. The historical exception requires review.')

head = os.environ['PR_HEAD']
if git('rev-list', '--parents', '-n', '1', head).decode().split() != [head, BASE]:
    raise SystemExit('The exception requires one candidate commit directly on reviewed main.')

inherited = inventory(BASE)
if len(inherited) != 418 or hashlib.sha256(b'\0'.join(inherited) + b'\0').hexdigest() != INVENTORY_SHA256:
    raise SystemExit('Reviewed historical inventory did not match its pinned identity.')

for commit in (head, 'HEAD'):
    if inventory(commit) != inherited:
        raise SystemExit('Flagged path inventory changed. New artifacts and changes to inherited files are blocked.')

lock = json.loads(git('show', BASE + ':package-lock.json'))
expected = lock['packages']['node_modules/@solana/buffer-layout-utils']['integrity']
actual = 'sha512-' + base64.b64encode(hashlib.sha512(Path(VENDOR).read_bytes()).digest()).decode()
if actual != expected:
    raise SystemExit('Vendor bytes do not match the reviewed main lock.')

print('418 pre-existing historical paths verified unchanged. Zero newly introduced flagged paths.')
