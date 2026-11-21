/** Install the reviewed npm bytes into this workspace, never a global host prefix. */
import { createHash } from 'node:crypto';
import { execFileSync } from 'node:child_process';
import { readFileSync, mkdirSync, writeFileSync, existsSync, symlinkSync } from 'node:fs';
import { resolve, join } from 'node:path';

const config = JSON.parse(readFileSync('config/ci-toolchain.json', 'utf8'));
const node = readFileSync('.nvmrc', 'utf8').trim();
if (process.version !== `v${node}`) throw Error(`Bootstrap requires Node ${node}`);
const prefix = resolve('.ci-local/npm-toolchain');
mkdirSync(prefix, { recursive: true });
const archive = join(prefix, 'npm.tgz');
let bytes;
if (process.argv.length === 4 && process.argv[2] === '--archive') {
  bytes = readFileSync(process.argv[3]);
} else if (process.argv.length === 2) {
  if (existsSync(archive)) bytes = readFileSync(archive);
  else {
    if (config.npmURL !== `https://registry.npmjs.org/npm/-/npm-${config.npmVersion}.tgz`)
      throw Error('Unexpected npm source');
    const response = await fetch(config.npmURL, { redirect: 'error', signal: AbortSignal.timeout(60000) });
    if (!response.ok) throw Error('npm download failed');
    const chunks = [];
    let size = 0;
    for await (const chunk of response.body) {
      size += chunk.length;
      if (size > 20 * 1024 * 1024) throw Error('npm download exceeds size limit');
      chunks.push(chunk);
    }
    bytes = Buffer.concat(chunks);
  }
} else throw Error('Unsupported bootstrap arguments');
if (bytes.length > 20 * 1024 * 1024 || 'sha512-' + createHash('sha512').update(bytes).digest('base64') !== config.npmIntegrity)
  throw Error('npm bootstrap integrity mismatch');
writeFileSync(archive, bytes);
execFileSync('tar', ['-xzf', archive, '-C', prefix]);
const version = execFileSync(process.execPath, [join(prefix, 'package/bin/npm-cli.js'), '--version'], { encoding: 'utf8' }).trim();
if (version !== config.npmVersion) throw Error('Unexpected npm version');
mkdirSync(join(prefix, 'bin'), { recursive: true });
for (const name of ['npm', 'npx']) {
  const path = join(prefix, 'bin', name);
  if (!existsSync(path)) symlinkSync(`../package/bin/${name}-cli.js`, path);
}
console.log(`Verified npm ${version}; prepend ${join(prefix, 'bin')} to PATH`);
