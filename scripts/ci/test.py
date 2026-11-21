"""Run legacy tests with a disposable PostgreSQL home and writable evidence copies."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile

root = Path(__file__).resolve().parents[2]
scratch = root / '.ci-local'
scratch.mkdir(exist_ok=True)
# Keep PostgreSQL Unix socket paths below their 107-byte limit in deep worktrees.
with tempfile.TemporaryDirectory(prefix='t-', dir=scratch) as directory, \
        tempfile.TemporaryDirectory(prefix='mintbot-', dir='/tmp') as temporary:
    work = Path(directory)
    for name in ('src', 'scripts', 'tests', 'config', 'frontend', 'docs'):
        shutil.copytree(root / name, work / name,
                        ignore=shutil.ignore_patterns('node_modules', 'dist', '__pycache__'))
    for name in ('package.json', 'package-lock.json', 'tsconfig.json', 'compose.cloud.yaml',
                 'compose.cloud.tunnel.yaml', 'compose.research.yaml', '.gitignore', '.dockerignore'):
        shutil.copy2(root / name, work / name)
    (work / 'node_modules').symlink_to(root / 'node_modules', target_is_directory=True)
    home = work / 'h'
    (home / '.local/state').mkdir(parents=True)
    bootstrap = work / 'test-home.cjs'
    bootstrap.write_text("const os=require('node:os');os.homedir=()=>" + json.dumps(str(home)) +
                         ";require('node:module').syncBuiltinESMExports();\n")
    env = dict(os.environ, NODE_OPTIONS='--require=' + str(bootstrap), MODE='paper',
               REAL_MARKET_PAPER='false', DATABASE_URL='', MONITOR_PROGRAMS='')
    (Path(temporary) / 's').mkdir(mode=0o700)
    env['TMPDIR'] = temporary
    env['MINTBOT_TEST_SOCKET_ROOT'] = str(Path(temporary) / 's')
    subprocess.run(['node', '--import', 'tsx', '--test', '--test-concurrency=1',
                    *map(str, sorted((work / 'tests').glob('*.test.ts')))],
                   cwd=work, env=env, check=True)
