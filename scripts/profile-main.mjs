// Profile the Electron main process through its Node inspector.
//
// fast-anything cannot attach to an Electron launcher directly, so this uses
// the V8 CPU profiler behind `--inspect` and ranks self time per function.
// Usage: node scripts/profile-main.mjs <portDir> [seconds]
import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import { mkdtempSync, mkdirSync, openSync, closeSync, readFileSync, writeFileSync } from 'node:fs';
import path from 'node:path';
import { setTimeout as delay } from 'node:timers/promises';

const portDir = path.resolve(process.argv[2]);
const seconds = Number(process.argv[3] || 20);
const output = mkdtempSync(path.join(path.dirname(portDir), 'profile-'));
const profileDir = path.join(output, 'profile');
mkdirSync(profileDir);
const consoleLog = path.join(output, 'console.log');
const log = openSync(consoleLog, 'w');
const env = {
  ...process.env,
  WORKBUDDY_CONFIG_DIR: profileDir, CODEBUDDY_CONFIG_DIR: profileDir,
  WORKBUDDY_USER_DATA_DIR: path.join(profileDir, 'app'),
  XDG_CONFIG_HOME: path.join(profileDir, 'xdg-config'),
  XDG_DATA_HOME: path.join(profileDir, 'xdg-data'),
  XDG_CACHE_HOME: path.join(profileDir, 'cache'),
};

let app;
let socket;
let nextId = 1;
const pending = new Map();

function command(method, params = {}) {
  const id = nextId++;
  return new Promise((resolve, reject) => {
    const timer = setTimeout(() => { pending.delete(id); reject(new Error(`inspector timeout: ${method}`)); }, 15000);
    pending.set(id, { resolve: value => { clearTimeout(timer); resolve(value); }, reject });
    socket.send(JSON.stringify({ id, method, params }));
  });
}

try {
  app = spawn(path.join(portDir, 'launch-workbuddy'), ['--inspect=127.0.0.1:0'], {
    env, stdio: ['ignore', log, log], detached: true,
  });
  let endpoint;
  for (let attempt = 0; attempt < 240; attempt++) {
    if (app.exitCode !== null) throw new Error(`Application exited: ${app.exitCode}`);
    const match = /Debugger listening on ws:\/\/127\.0\.0\.1:(\d+)\/([0-9a-f-]+)/.exec(readFileSync(consoleLog, 'utf8'));
    if (match) { endpoint = match[0].replace('Debugger listening on ', ''); break; }
    await delay(250);
  }
  assert.ok(endpoint, 'Main process inspector did not start');
  socket = new WebSocket(endpoint);
  socket.addEventListener('message', event => {
    const message = JSON.parse(event.data);
    if (!message.id) return;
    const handler = pending.get(message.id);
    if (!handler) return;
    pending.delete(message.id);
    message.error ? handler.reject(new Error(JSON.stringify(message.error))) : handler.resolve(message.result);
  });
  await new Promise((resolve, reject) => { socket.addEventListener('open', resolve); socket.addEventListener('error', reject); });
  await command('Profiler.enable');
  await command('Profiler.setSamplingInterval', { interval: 500 });
  await command('Profiler.start');
  console.log(`Profiling main process for ${seconds}s...`);
  await delay(seconds * 1000);
  const { profile } = await command('Profiler.stop');
  const target = path.join(output, 'main.cpuprofile');
  writeFileSync(target, JSON.stringify(profile));

  const byId = new Map(profile.nodes.map(node => [node.id, node]));
  const self = new Map();
  for (let index = 0; index < profile.samples.length; index++) {
    const node = byId.get(profile.samples[index]);
    if (!node) continue;
    const key = `${node.callFrame.functionName || '(anonymous)'} @ ${node.callFrame.url || '(native)'}`;
    self.set(key, (self.get(key) || 0) + profile.timeDeltas[index]);
  }
  const total = [...self.values()].reduce((sum, value) => sum + value, 0) || 1;
  const ranked = [...self].sort((a, b) => b[1] - a[1]);
  const report = ranked.map(([name, micros]) => ({ name, selfMs: Math.round(micros / 1000), percent: Math.round(micros / total * 1000) / 10 }));
  writeFileSync(path.join(output, 'hot-functions.json'), JSON.stringify(report, null, 2));
  console.log(`Profile: ${target}`);
  for (const entry of report.slice(0, 15)) {
    console.log(`${String(entry.selfMs).padStart(6)}ms ${String(entry.percent).padStart(5)}%  ${entry.name}`);
  }
} finally {
  socket?.close();
  if (app) {
    try { process.kill(-app.pid, 'SIGTERM'); } catch {}
    await delay(1500);
    if (app.exitCode === null) { try { process.kill(-app.pid, 'SIGKILL'); } catch {} }
  }
  closeSync(log);
}
