/** Runs before npm install; uses only Node built-ins and the existing lock integrity. */
import { createHash } from 'node:crypto';
import { execFileSync } from 'node:child_process';
import { readFileSync } from 'node:fs';

const pkg = JSON.parse(readFileSync('package.json', 'utf8'));
const lock = JSON.parse(readFileSync('package-lock.json', 'utf8'));
const version = readFileSync('.nvmrc', 'utf8').trim();
if (process.version !== `v${version}`) throw Error(`CI requires Node ${version}`);
const npm = execFileSync('npm', ['--version'], { encoding: 'utf8' }).trim();
if (`npm@${npm}` !== pkg.packageManager) throw Error(`CI requires ${pkg.packageManager}`);
const dependency = lock.packages['node_modules/@solana/buffer-layout-utils'];
const path = 'vendor/solana-buffer-layout-utils-0.3.0-mintbot.1.tgz';
if (dependency.resolved !== `file:${path}` || pkg.dependencies['@solana/buffer-layout-utils'] !== dependency.resolved)
  throw Error('Vendor dependency and lock disagree');
const actual = 'sha512-' + createHash('sha512').update(readFileSync(path)).digest('base64');
if (actual !== dependency.integrity) throw Error('Vendor integrity mismatch');
console.log(`Verified Node ${version}, npm ${npm}, and locked vendor integrity`);
