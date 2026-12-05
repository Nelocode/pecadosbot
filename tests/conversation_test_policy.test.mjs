import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import crypto from 'node:crypto';
import {buildPolicy, configurePolicy, current, fingerprintIdentity, loadPolicy, savePolicy, statePath} from '../conversation_test_policy.mjs';

function fixture(t) {
  const directory = fs.mkdtempSync(path.join(os.tmpdir(), 'conversation-policy-test-'));
  t.after(() => fs.rmSync(directory, {recursive: true, force: true}));
  const file = path.join(directory, 'conversation_test_policy.json');
  const enabled = () => savePolicy(file, buildPolicy({enabled: true, whatsappNumbers: ['+34 600 000 001'],
    telegramUserIds: [123], telegramBotIds: [456], generation: 1}));
  return {directory, file, enabled};
}

test('missing policy preserves production without creating files', t => {
  const {file} = fixture(t);
  const route = loadPolicy(file).route('telegram_user', [123]);
  assert.equal(route.scope, 'prod');
  assert.equal(current(route), true);
  assert.equal(fs.existsSync(file), false);
});

test('only selected recipient and transport use test state', t => {
  const {enabled} = fixture(t);
  const policy = enabled();
  assert.equal(policy.route('telegram_user', [123]).scope, 'test');
  assert.equal(policy.route('telegram_user', [456]).scope, 'prod');
  assert.equal(policy.route('telegram_bot', [123]).scope, 'prod');
  assert.equal(policy.route('telegram_bot', [456]).scope, 'test');
  assert.equal(policy.route('telegram_bot', [-100123]).scope, 'prod');
});

test('WhatsApp aliases and device suffix match with hash-only storage', t => {
  const {file, enabled} = fixture(t);
  const policy = enabled();
  assert.equal(policy.route('whatsapp', ['999@lid', '34600000001:4@s.whatsapp.net']).scope, 'test');
  assert.equal(policy.route('whatsapp', ['34600000001@hosted']).scope, 'test');
  assert.equal(policy.route('whatsapp', ['999@lid']).scope, 'blocked');
  assert.equal(policy.route('whatsapp', ['34600000002@s.whatsapp.net']).scope, 'prod');
  const serialized = fs.readFileSync(file, 'utf8');
  assert.equal(serialized.includes('34600000001'), false);
  assert.equal(serialized.includes('@s.whatsapp.net'), false);
  assert.equal(serialized.includes('"123"'), false);
});

test('revision and identity hash follow the cross-runtime contract', t => {
  const {file, enabled} = fixture(t);
  const policy = enabled();
  assert.equal(policy.revision, crypto.createHash('sha256').update(fs.readFileSync(file)).digest('hex'));
  const expected = crypto.createHash('sha256').update('conversation-test-v1\0telegram_user\0' + '123').digest('hex');
  assert.equal(fingerprintIdentity('telegram_user', 123), expected);
  assert.equal(fingerprintIdentity('telegram_user', '000123'), expected);
  const route = policy.route('telegram_user', [123]);
  assert.equal(Object.isFrozen(route), true);
  assert.equal(Object.isFrozen(route.identityKeys), true);
});

test('invalid or unreadable configuration blocks even disabled mode', t => {
  const {file, directory} = fixture(t);
  for (const raw of ['{', '[]', '{"enabled":false}', Buffer.from([255]), '{"version":1,"enabled":false,"targets":{}}']) {
    fs.writeFileSync(file, raw);
    const route = loadPolicy(file).route('telegram_user', [123]);
    assert.equal(route.scope, 'blocked');
    assert.equal(current(route), false);
    assert.throws(() => statePath(path.join(directory, 'prod.json'), route));
  }
  fs.unlinkSync(file);
  fs.mkdirSync(file);
  assert.equal(loadPolicy(file).route('telegram_user', [123]).scope, 'blocked');
});

test('current revokes test while preserving unaffected production', t => {
  const {file, enabled} = fixture(t);
  const policy = enabled();
  const testRoute = policy.route('telegram_user', [123]);
  const prodRoute = policy.route('telegram_user', [999]);
  assert.equal(current(testRoute), true);
  configurePolicy(file, {enabled: false});
  assert.equal(current(testRoute), false);
  assert.equal(current(prodRoute), true);
  assert.equal(loadPolicy(file).route('telegram_user', [123]).scope, 'prod');
  configurePolicy(file, {enabled: true, telegramUserIds: [999]});
  assert.equal(current(prodRoute), false);
});

test('new generation changes test path while preserving production and history', t => {
  const {directory, file, enabled} = fixture(t);
  const production = path.join(directory, 'wa_interaction_state.json');
  fs.writeFileSync(production, '{"production":"keep exact bytes"}');
  const before = fs.readFileSync(production);
  const first = enabled();
  const firstTest = statePath(production, first.route('telegram_user', [123]));
  fs.mkdirSync(path.dirname(firstTest), {recursive: true});
  fs.writeFileSync(firstTest, '{"old rehearsal":true}');
  assert.equal(statePath(production, first.route('telegram_user', [999])), production);
  const second = configurePolicy(file, {enabled: true, telegramUserIds: [123]});
  const secondTest = statePath(production, second.route('telegram_user', [123]));
  assert.equal(second.generation, 2);
  assert.notEqual(firstTest, secondTest);
  assert.equal(secondTest, path.join(directory, 'conversation_tests', second.revision, path.basename(production)));
  assert.equal(fs.existsSync(secondTest), false);
  assert.equal(fs.existsSync(firstTest), true);
  assert.deepEqual(fs.readFileSync(production), before);
});

test('builder rejects bad input and leaves existing policy untouched', t => {
  const {file, directory, enabled} = fixture(t);
  enabled();
  const before = fs.readFileSync(file);
  for (const value of [true, -123, 0, 1.5, '@tester', '123\n', 9007199254740992]) {
    assert.throws(() => configurePolicy(file, {enabled: true, telegramUserIds: [value]}));
  }
  for (const phone of ['34600000001', '+34TEST', '+34 600000001\n', '+123']) {
    assert.throws(() => configurePolicy(file, {enabled: true, whatsappNumbers: [phone]}));
  }
  assert.deepEqual(fs.readFileSync(file), before);
  assert.equal(fs.readdirSync(directory).some(name => name.startsWith('.conversation-test-')), false);
});

test('unknown channel and oversized policy block', t => {
  const {file} = fixture(t);
  assert.equal(loadPolicy(file).route('unknown', [123]).scope, 'blocked');
  fs.writeFileSync(file, Buffer.alloc(256 * 1024 + 1, ' '));
  assert.equal(loadPolicy(file).route('telegram_user', [123]).scope, 'blocked');
});

test('unknown WhatsApp LID-only is blocked only during WhatsApp rehearsal', t => {
  const {file} = fixture(t);
  const prior = loadPolicy(file).route('whatsapp', ['999@lid']);
  assert.equal(prior.scope, 'prod');
  configurePolicy(file, {enabled: true, telegramUserIds: [123]});
  assert.equal(current(prior), true);
  const policy = configurePolicy(file, {enabled: true, whatsappNumbers: ['+34 600 000 001']});
  assert.equal(current(prior), false);
  assert.equal(policy.route('whatsapp', ['999@lid']).scope, 'blocked');
  assert.equal(policy.route('whatsapp', ['999@lid', '34600000001@s.whatsapp.net']).scope, 'test');
  assert.equal(policy.route('whatsapp', ['999@lid', '34600000002@s.whatsapp.net']).scope, 'prod');
  configurePolicy(file, {enabled: false});
  assert.equal(current(prior), true);
});

test('config never accepts extra fields or readable recipients', t => {
  const {file} = fixture(t);
  const payload = buildPolicy({enabled: false});
  payload.unexpected = 'must not persist';
  assert.throws(() => savePolicy(file, payload));
  delete payload.unexpected;
  payload.targets.telegram_user = ['123'];
  fs.writeFileSync(file, JSON.stringify(payload));
  assert.equal(loadPolicy(file).valid, false);
  payload.targets.telegram_user = ['a'.repeat(64) + '\n'];
  fs.writeFileSync(file, JSON.stringify(payload));
  assert.equal(loadPolicy(file).valid, false);
});
