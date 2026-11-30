#!/usr/bin/env python3
"""No build, artifact download, registry write, or remote shell command."""
import json
import os
import re
import subprocess
import tempfile
import urllib.request
from pathlib import Path


def require(condition):
    if not condition:
        raise ValueError('Deployment precondition failed')


def api(path):
    request = urllib.request.Request('https://api.github.com/repos/klahcen/mintbot/' + path,
        headers={'Authorization': 'Bearer ' + os.environ['GH_TOKEN'],
                 'Accept': 'application/vnd.github+json', 'X-GitHub-Api-Version': '2022-11-28'})
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.load(response)


def verify(env, get=api):
    require(env.get('PRODUCTION_DEPLOY_ENABLED', 'false') == 'true')
    require(env['GITHUB_REPOSITORY'] == 'klahcen/mintbot')
    require(env['GITHUB_REF'] == 'refs/heads/main' and env['GITHUB_EVENT_NAME'] == 'workflow_dispatch')
    require(env['DEPLOY_AUTHORIZATION'] == 'DEPLOY_PAPER_ONLY')
    sha, image, ci = env['GITHUB_SHA'], env['DEPLOY_IMAGE'], env['CI_RUN_ID']
    require(re.fullmatch(r'[a-f0-9]{40}', sha))
    require(re.fullmatch(r'ghcr\.io/klahcen/mintbot@sha256:[a-f0-9]{64}', image))
    require(re.fullmatch(r'[1-9][0-9]*', ci))
    require(re.fullmatch(r'[1-9][0-9]*', env['GITHUB_RUN_ID']))
    require(sha == env['APPROVED_PRODUCTION_SHA'] and image == env['APPROVED_PRODUCTION_IMAGE'])
    require(get('git/ref/heads/main')['object']['sha'] == sha)
    workflow = get('actions/workflows/ci.yml')
    run = get('actions/runs/' + ci)
    require(run['workflow_id'] == workflow['id'] and run['path'] == '.github/workflows/ci.yml')
    require(run['head_repository']['full_name'] == 'klahcen/mintbot')
    require(run['head_sha'] == sha and run['head_branch'] == 'main' and run['event'] == 'push')
    require(run['status'] == 'completed' and run['conclusion'] == 'success')
    jobs = get('actions/runs/' + ci + '/jobs?per_page=100')
    require(jobs['total_count'] == len(jobs['jobs']))
    require(any(j['name'] == 'verify' and j['conclusion'] == 'success' for j in jobs['jobs']))
    require(all(j['conclusion'] == 'success' for j in jobs['jobs']))
    return {'sha': sha, 'image': image, 'ci_run_id': ci,
            'deployment_run_id': env['GITHUB_RUN_ID'], 'authorization': 'DEPLOY_PAPER_ONLY'}


def main():
    request = verify(os.environ)
    host = os.environ['ORACLE_DEPLOY_HOST']
    require(re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9.-]{0,252}', host))
    # No live keyscan/TOFU. The operator supplies an independently verified host key.
    with tempfile.TemporaryDirectory(prefix='mintbot-ssh-') as directory:
        os.chmod(directory, 0o700)
        key, known = Path(directory)/'identity', Path(directory)/'known_hosts'
        for path, value in [(key, os.environ['ORACLE_DEPLOY_SSH_KEY']),
                            (known, os.environ['ORACLE_DEPLOY_KNOWN_HOSTS'])]:
            path.write_text(value + '\n')
            path.chmod(0o600)
        subprocess.run(['ssh', '-F', '/dev/null', '-T', '-p', '22',
            '-o', 'BatchMode=yes', '-o', 'IdentitiesOnly=yes', '-o', 'StrictHostKeyChecking=yes',
            '-o', 'ConnectTimeout=15', '-o', 'ConnectionAttempts=1', '-o', 'ForwardAgent=no',
            '-o', 'ClearAllForwardings=yes', '-o', 'UserKnownHostsFile=' + str(known),
            '-i', str(key), 'mintbot-deploy@' + host, 'deploy-paper'],
            input=json.dumps(request).encode(), stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, check=True, timeout=600)
    print('Approved PAPER deployment completed; inspect protected host audit records')


if __name__ == '__main__':
    try:
        main()
    except Exception:
        raise SystemExit('Deployment failed; sensitive details withheld')
