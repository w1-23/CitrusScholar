#!/usr/bin/env node
import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import fs from 'node:fs';
import { registerHooks } from 'node:module';
import { tmpdir } from 'node:os';
import path from 'node:path';
import { test } from 'node:test';
import { pathToFileURL } from 'node:url';

// Exercise the real metadata library in Node. Artifact capture never calls native UI APIs.
const electron = 'data:text/javascript,export const dialog = undefined, shell = undefined;';
const hooks = registerHooks({ resolve(specifier, context, next) {
  return specifier === 'electron' ? { url: electron, shortCircuit: true } : next(specifier, context);
} });
const source = path.resolve(process.argv[2] ?? 'candidates/desktop-app/dist-electron');
const load = name => import(pathToFileURL(path.join(source, name)));
const { Library } = await load('library.js');
const { TurnArtifacts } = await load('turn-artifacts.js');
const { directoryIdentity } = await load('project-paths.js');
hooks.deregister();

async function fixture(t) {
  const tmp = fs.mkdtempSync(path.join(tmpdir(), 'citrus-artifacts-'));
  t.after(() => fs.rmSync(tmp, { recursive: true, force: true }));
  const data = path.join(tmp, 'data');
  const workspace = path.join(data, 'workspace');
  const session = path.join(workspace, 'session');
  const project = path.join(tmp, 'project');
  const libraryPath = path.join(data, 'library');
  for (const dir of [session, project, libraryPath]) fs.mkdirSync(dir, { recursive: true });
  const paths = { data, workspace, library: libraryPath };
  const library = new Library(paths);
  await library.init();
  const records = path.join(data, 'turn-artifacts.json');
  const artifacts = new TurnArtifacts(library, records);
  const grant = { directory: project, identity: directoryIdentity(project) };
  const send = (type, turnId, detail, projectRoot = grant) => artifacts.accept({
    type, conversationId: 'conversation', turnId, detail, seq: 1, at: 1,
  }, session, projectRoot);
  const start = (turnId, root) => { send('turn_start', turnId, undefined, root); send('message_start', turnId, { role: 'user' }); };
  const write = (base, relative, contents = relative) => {
    const file = path.join(base, relative);
    fs.mkdirSync(path.dirname(file), { recursive: true });
    fs.writeFileSync(file, contents);
    return file;
  };
  const finish = (turnId, detail = {}) => {
    assert.deepEqual(send('turn_end', turnId, { stopReason: 'stop' }), []);
    return send('done', undefined, detail);
  };
  return { tmp, paths, session, project, library, artifacts, grant, send, start, write, finish, records };
}

test('collects changed and script-generated presentations after the user turn settles', async t => {
  const { tmp, session, project, library, artifacts, send, start, write, finish } = await fixture(t);
  write(project, 'unchanged.pptx');
  const changed = write(project, 'results/changed.PPTX', 'old');
  start('user');
  const script = `const fs = require('node:fs'); fs.writeFileSync('report.pptx', 'deck'); console.log('finished');`;
  assert.equal(execFileSync(process.execPath, ['-e', script], { cwd: project, encoding: 'utf8' }).trim(), 'finished');
  fs.writeFileSync(changed, 'new');
  write(session, 'outputs/session.ppt');
  write(session, 'outputs/build.py');
  write(session, 'inputs/uploaded.pptx');
  write(session, 'scratch/draft.pptx');
  const outside = write(tmp, 'outside.pptx');
  fs.linkSync(outside, path.join(project, 'hardlink.pptx'));
  if (process.platform !== 'win32') {
    fs.symlinkSync(outside, path.join(project, 'symlink.pptx'));
    fs.symlinkSync(tmp, path.join(project, 'symlink-dir'));
  }
  write(project, 'node_modules/package/install.pptx');
  write(project, 'venv/lib/dependency.pptx');
  write(project, 'custom-venv/pyvenv.cfg');
  write(project, 'custom-venv/lib/dependency.pptx');
  write(project, 'outputs/~$report.pptx');
  write(project, '.private/export.pptx');
  write(project, 'credentials.pptx');
  const large = write(project, 'large.pptx', '');
  fs.truncateSync(large, 65 * 1024 * 1024);
  assert.deepEqual(send('turn_end', 'user', { stopReason: 'toolUse' }), []);
  assert.deepEqual(library.list(), []);
  send('turn_start', 'assistant');
  const rows = finish('assistant');
  assert.deepEqual(rows.map(row => row.name).sort(), ['build.py', 'changed.PPTX', 'report.pptx', 'session.ppt']);
  assert.deepEqual(rows.filter(row => row.artifactRole === 'delivery').map(row => row.name).sort(), ['changed.PPTX', 'report.pptx', 'session.ppt']);
  assert.ok(rows.every(row => row.artifactTurnId === 'user'));
  assert.deepEqual(artifacts.history('conversation').get('user'), rows);
  assert.equal(fs.readFileSync(changed, 'utf8'), 'new');
  assert.equal(fs.readFileSync(path.join(project, 'report.pptx'), 'utf8'), 'deck');
  start('next');
  fs.utimesSync(changed, Date.now() / 1000, Date.now() / 1000 + 1);
  assert.deepEqual(finish('next'), []);
});

test('keeps an explicit delivery and drops automatic files when a turn is interrupted', async t => {
  const { session, project, library, artifacts, send, start, write } = await fixture(t);
  start('user');
  write(project, 'partial.pptx');
  write(session, 'outputs/unfinished.pptx');
  write(session, 'outputs/explicit.txt');
  assert.throws(() => artifacts.declare('conversation', [{ path: path.join(project, 'partial.pptx') }]), /relative to the session/);
  assert.equal(artifacts.declare('conversation', [{ path: 'outputs/explicit.txt', label: 'Selected result' }]), 1);
  const files = send('turn_end', 'user', { stopReason: 'aborted' });
  assert.deepEqual(files.map(file => file.artifactLabel), ['Selected result']);
  assert.deepEqual(send('done', undefined, { aborted: true }), []);
  assert.deepEqual(library.list().map(file => file.name), ['explicit.txt']);
  assert.deepEqual(artifacts.history('conversation').get('user'), files);
});

test('revalidates project identities and paths before indexing or reopening', async t => {
  const { tmp, paths, project, library, start, write, finish } = await fixture(t);
  start('unapproved', { directory: project, identity: 'wrong' });
  write(project, 'unapproved.pptx');
  assert.deepEqual(finish('unapproved'), []);
  start('approved');
  write(project, 'results/report.pptx');
  const [artifact] = finish('approved');
  const reloaded = new Library(paths);
  await reloaded.init();
  assert.equal(reloaded.get(artifact.id)?.name, 'report.pptx');
  if (process.platform !== 'win32') {
    fs.renameSync(path.join(project, 'results'), path.join(tmp, 'outside-results'));
    fs.symlinkSync(path.join(tmp, 'outside-results'), path.join(project, 'results'));
    assert.equal(reloaded.get(artifact.id), undefined);
  }
  start('replaced');
  fs.renameSync(project, path.join(tmp, 'old-project'));
  write(project, 'replacement.pptx');
  assert.deepEqual(finish('replaced'), []);
  assert.deepEqual(library.list(), []);
});

test('attributes a completed submission to its own round when a follow-up starts in the same run', async t => {
  const { session, send, start, write, finish } = await fixture(t);
  start('first');
  write(session, 'outputs/first.pptx');
  send('turn_end', 'first', { stopReason: 'stop' });
  send('turn_start', 'second');
  const files = send('message_start', 'second', { role: 'user' });
  assert.deepEqual(files.map(file => [file.name, file.artifactTurnId]), [['first.pptx', 'first']]);
  write(session, 'outputs/second.pptx');
  assert.deepEqual(finish('second').map(file => [file.name, file.artifactTurnId]), [['second.pptx', 'second']]);
});
