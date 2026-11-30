#!/usr/bin/python3 -I
"""Install outside the checkout. Root-owned, fixed-command, app-only deployment broker."""
import fcntl
import hashlib
import json
import math
import os
import re
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from contextlib import contextmanager

ROOT = Path('/opt/mintbot')
CONTROL = Path('/etc/mintbot/cd')
IMAGE = r'ghcr\.io/klahcen/mintbot@sha256:[a-f0-9]{64}'
GATES = {'vulnerability', 'reproducibility', 'security', 'paper-only',
         'encrypted-backup', 'isolated-restore', 'rollback'}
# Hash the installed control plane; CD never copies repository code to the host.
FILES = {'compose.cloud.yaml', 'cloud.env', 'scripts/cloud/manage.py',
         'deploy/cloud/20-runtime-role.sh', 'deploy/cloud/Caddyfile', 'db/schema.sql'}


def require(condition):
    if not condition:
        raise ValueError('Host deployment precondition failed')


def trusted(path):
    """Reject symlinks and non-root/group/world-writable control paths, including ancestors."""
    require(path.is_absolute())
    for item in [path, *path.parents]:
        info = item.lstat()
        require(info.st_uid == 0 and not info.st_mode & 0o022 and not stat.S_ISLNK(info.st_mode))
    require(stat.S_ISREG(path.lstat().st_mode))
    return path.read_bytes()


def read_json(data):
    def unique(pairs):
        result = {}
        for key, value in pairs:
            require(key not in result)
            result[key] = value
        return result
    return json.loads(data, object_pairs_hook=unique,
                      parse_constant=lambda _: require(False))


def timestamp(value):
    return type(value) in (int, float) and math.isfinite(value)


def digest(path):
    return hashlib.sha256(trusted(path)).hexdigest()


def validate(request, approval, now):
    require(set(request) == {'sha', 'image', 'ci_run_id', 'deployment_run_id', 'authorization'})
    require(request['authorization'] == 'DEPLOY_PAPER_ONLY')
    require(re.fullmatch(r'[a-f0-9]{40}', request['sha']))
    require(re.fullmatch(IMAGE, request['image']))
    require(all(re.fullmatch(r'[1-9][0-9]*', request[k]) for k in ['ci_run_id', 'deployment_run_id']))
    require(approval['request'] == request)
    require(all(timestamp(approval[k]) for k in ['approved_at', 'expires_at', 'backup_at']))
    require(0 <= now - approval['approved_at'] <= 3600)
    require(now < approval['expires_at'] <= approval['approved_at'] + 3600)
    require(re.fullmatch(IMAGE, approval['previous_image']))
    require(request['image'] != approval['previous_image'])
    require(set(approval['installed_files']) == FILES)
    require(all(re.fullmatch(r'[a-f0-9]{64}', h) for h in approval['installed_files'].values()))
    require(set(approval['gates']) == GATES)
    for gate in approval['gates'].values():
        require(gate['result'] == 'passed')
        require(re.fullmatch(r'[a-f0-9]{64}', gate['sha256']))
        require(re.fullmatch(r'[a-z0-9-]+\.json', gate['file']))
    # Opaque evidence identifiers, NOT a claim about production's layout/schema.
    require(approval['backup_files'])
    for name, value in approval['backup_files'].items():
        require(re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,127}', name))
        require(re.fullmatch(r'[a-f0-9]{64}', value))
    require(re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,127}', approval['backup_set']))
    require(0 <= now - approval['backup_at'] <= 26 * 3600)


def command(args, env, timeout=180):
    return subprocess.run(args, env=env, cwd=ROOT, check=True, timeout=timeout,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE).stdout


def verify_backup(approval):
    """Activation blocker: no independently verified production format is available.

    Implement a reviewed, versioned verifier ONLY after independent inventory of
    the actual producer, original manifest, encryption parameters and filenames.
    It must verify original bytes/hashes, schema, time/image binding, and retained
    restore/off-host evidence. Approval fields or enable flags cannot bypass this.
    Repository manage.py and synthetic tests are not production-format evidence.
    """
    raise ValueError('Production backup format has not been independently verified')


def sync_directory(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def create_receipt(path, record):
    # Never delete on failure: even an empty/partial receipt burns authorization.
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, 'wb') as output:
        sync_directory(path.parent)
        output.write(json.dumps(record, allow_nan=False).encode())
        output.flush()
        os.fsync(output.fileno())
    sync_directory(path.parent)


def exists(path):
    # Broken symlinks and partial writes also block admission.
    return os.path.lexists(path)


@contextmanager
def maintenance_lock():
    path = ROOT/'private/cloud-maintenance.lock'
    trusted(path)
    fd = os.open(path, os.O_RDWR | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1)
        require((info.st_dev, info.st_ino) == (path.stat().st_dev, path.stat().st_ino))
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        os.close(fd)


def prepare_image(image, previous):
    require(re.fullmatch(IMAGE, image) and re.fullmatch(IMAGE, previous))
    path = ROOT/'cloud.env'
    data = trusted(path)
    original = path.lstat()
    require(original.st_nlink == 1)
    mode = stat.S_IMODE(original.st_mode)
    require(mode in {0o600, 0o640, 0o644})
    # Replacing ACLs/security labels without a reviewed policy could change access.
    require(not os.listxattr(path, follow_symlinks=False))
    require(len(re.findall(rb'^\s*(?:export\s+)?MINTBOT_IMAGE\s*=', data, re.MULTILINE)) == 1)
    updated, count = re.subn(rb'^MINTBOT_IMAGE=' + re.escape(previous.encode()) + rb'(?=\r?$)',
                             ('MINTBOT_IMAGE=' + image).encode(), data, flags=re.MULTILINE)
    require(count == 1)
    return path, data, original, updated


def persist_image(image, previous):
    path, data, original, updated = prepare_image(image, previous)
    mode = stat.S_IMODE(original.st_mode)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode='wb', dir=ROOT, prefix='.cd-image-', delete=False) as output:
            temporary = Path(output.name)
            output.write(updated)
            output.flush()
            os.fchown(output.fileno(), original.st_uid, original.st_gid)
            os.fchmod(output.fileno(), mode)
            os.fsync(output.fileno())
        current = path.lstat()
        require((current.st_dev, current.st_ino, current.st_uid, current.st_gid, current.st_mode) ==
                (original.st_dev, original.st_ino, original.st_uid, original.st_gid, original.st_mode))
        require(trusted(path) == data)
        temporary.replace(path)
        sync_directory(ROOT)
    finally:
        if temporary is not None and temporary.exists():
            temporary.unlink()
            sync_directory(ROOT)


def image_metadata(image, env):
    data = read_json(command(['docker', 'image', 'inspect', image], env))
    require(len(data) == 1)
    require(re.fullmatch(r'sha256:[a-f0-9]{64}', data[0]['Id']))
    return data[0]


def container(dc, name, env):
    ids = command(dc + ['ps', '--all', '-q', name], env).decode().split()
    require(len(ids) == 1)
    data = read_json(command(['docker', 'inspect', ids[0]], env))
    require(len(data) == 1 and data[0]['Id'] == ids[0])
    labels = data[0]['Config']['Labels']
    require(labels['com.docker.compose.project'] == 'mintbot-cloud')
    require(labels['com.docker.compose.service'] == name)
    require(labels.get('com.docker.compose.oneoff', '').lower() == 'false')
    return data[0]


def healthy(info, healthcheck=True):
    state = info['State']
    require(state['Running'] and not state.get('Paused') and not state.get('Restarting'))
    if healthcheck:
        require(state['Health']['Status'] == 'healthy')


def reconcile(dc, env, request, approval, identities):
    # Config.Image is just a requested reference; Image is the container's actual ID.
    info = container(dc, 'app', env)
    reference = info['Config']['Image']
    require(reference in identities and info['Image'] == identities[reference])
    if reference == request['image']:
        persist_image(reference, approval['previous_image'])
    return info


def deploy(request):
    require(os.geteuid() == 0 and len(sys.argv) == 1)
    with maintenance_lock():
        deploy_locked(request)


def deploy_locked(request):
    require(trusted(CONTROL/'enabled').strip() == b'true')
    approval_bytes = trusted(CONTROL/'approval.json')
    approval = read_json(approval_bytes)
    validate(request, approval, time.time())
    receipt = CONTROL/('consumed-' + request['deployment_run_id'] + '.json')
    pending = CONTROL/'in-progress.json'
    require(not exists(receipt) and not exists(pending))
    for name, expected in approval['installed_files'].items():
        require(digest(ROOT/name) == expected)
    for name, gate in approval['gates'].items():
        path = CONTROL/'evidence'/gate['file']
        require(digest(path) == gate['sha256'])
        report = read_json(trusted(path))
        require(report['gate'] == name and report['result'] == 'passed')
        require(report['sha'] == request['sha'] and report['image'] == request['image'])
        if name in {'encrypted-backup', 'isolated-restore', 'rollback'}:
            require(report['backup_set'] == approval['backup_set'])
            require(report['backup_files'] == approval['backup_files'])
            require(report['previous_image'] == approval['previous_image'])
    verify_backup(approval)
    prepare_image(request['image'], approval['previous_image'])
    env = {'PATH': '/usr/sbin:/usr/bin:/sbin:/bin', 'MINTBOT_IMAGE': request['image']}
    dc = ['docker', 'compose', '--profile', 'https', '--project-name', 'mintbot-cloud', '--env-file',
          str(ROOT/'cloud.env'), '-f', str(ROOT/'compose.cloud.yaml')]
    config = read_json(command(dc + ['config', '--format', 'json'], env))
    services = config['services']
    # This broker supports the public HTTPS stack only; tunnel support requires separate review.
    app = services['app']
    require(app['image'] == request['image'])
    require(app['command'] == ['node', 'dist/scripts/cloud-runtime.js', 'server'])
    require(app['environment']['MODE'] == 'paper')
    require(app['environment']['REAL_MARKET_PAPER'] == 'false')
    require(app['environment']['MONITOR_PROGRAMS'] == '' and not app.get('ports'))
    for name in ['postgres', 'caddy']:
        require(re.fullmatch(r'[^\s@]+@sha256:[a-f0-9]{64}', services[name]['image']))
    previous = image_metadata(approval['previous_image'], env)
    dependencies = {}
    for name in ['app', 'postgres', 'caddy']:
        info = container(dc, name, env)
        healthy(info, name != 'caddy')
        if name == 'app':
            require(info['Config']['Image'] == approval['previous_image'])
            require(info['Image'] == previous['Id'])
        else:
            require(info['Config']['Image'] == services[name]['image'])
            require(info['Image'] == image_metadata(services[name]['image'], env)['Id'])
            dependencies[name] = (info['Id'], info['Image'])
    # Paused/restarting research is unsafe too; inspect all retained containers.
    research = command(dc + ['--profile', 'research', 'ps', '--all', '-q', 'research'], env).decode().split()
    for identity in research:
        state = read_json(command(['docker', 'inspect', identity], env))[0]['State']
        require(not any(state.get(k) for k in ['Running', 'Paused', 'Restarting']))
    # Check current and candidate image availability. No mutable tags, builds, or registry credentials.
    command(['docker', 'pull', request['image']], env, 300)
    metadata = image_metadata(request['image'], env)
    require(metadata['Config']['Labels']['org.opencontainers.image.revision'] == request['sha'])
    # Hashing backups and pulling an image can take time; recheck admission immediately.
    require(trusted(CONTROL/'enabled').strip() == b'true')
    require(trusted(CONTROL/'approval.json') == approval_bytes)
    for name, expected in approval['installed_files'].items():
        require(digest(ROOT/name) == expected)
    validate(request, approval, time.time())
    # Consume before the first container change. Every retry needs fresh host authorization.
    record = {'request': request, 'approval': approval, 'started_at': time.time()}
    create_receipt(pending, record)
    create_receipt(receipt, record)
    identities = {request['image']: metadata['Id'], approval['previous_image']: previous['Id']}
    try:
        command(dc + ['up', '-d', '--no-deps', '--no-build', '--pull', 'never',
                      '--wait', '--wait-timeout', '120', 'app'], env, 240)
    except BaseException:
        # Best effort after timeout/error/interruption; pending survives any failure.
        # A hard kill cannot run this: manual reconciliation is then mandatory.
        reconcile(dc, env, request, approval, identities)
        raise
    actual = reconcile(dc, env, request, approval, identities)
    require(actual['Config']['Image'] == request['image'] and actual['Image'] == metadata['Id'])
    healthy(actual)
    # Execute against the inspected container, not a potentially different Compose selection.
    command(['docker', 'exec', actual['Id'], 'node', 'dist/scripts/cloud-health.js'], env, 15)
    final = container(dc, 'app', env)
    require(final['Id'] == actual['Id'] and final['Image'] == metadata['Id'])
    healthy(final)
    for name, identity in dependencies.items():
        info = container(dc, name, env)
        require((info['Id'], info['Image']) == identity)
        healthy(info, name != 'caddy')
    create_receipt(CONTROL/('completed-' + request['deployment_run_id'] + '.json'),
                   {'request': request, 'container_id': final['Id'], 'image_id': final['Image'],
                    'completed_at': time.time()})
    pending.unlink()
    sync_directory(CONTROL)


if __name__ == '__main__':
    os.umask(0o077)
    try:
        data = sys.stdin.buffer.read(4097)
        require(len(data) <= 4096)
        deploy(read_json(data))
        print('Approved PAPER app deployment completed')
    except Exception:
        raise SystemExit('Deployment refused or failed; operator review required; no automatic retry/rollback')
