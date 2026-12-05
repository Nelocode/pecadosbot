import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';

import {
  buildPolicy, current, loadPolicy, statePath,
} from '../conversation_test_policy.mjs';
import {
  createWhatsAppMessageHandler, createWhatsAppConversationEffects,
} from '../wa_message_handler.mjs';
import { detectLanguageEvidence } from '../language_detection.mjs';
import { createWhatsAppCallHandler } from '../wa_call_handler.mjs';
import { PersistentInteractionState } from '../interaction_state.mjs';
import {
  createWhatsAppDeliverySafety, readWhatsAppSafetyConfig,
} from '../wa_delivery_safety.mjs';
import { createWhatsAppSafetyHealth } from '../wa_safety_health.mjs';

const TEST_JID = '34910000001@s.whatsapp.net';
const OTHER_JID = '34910000002@s.whatsapp.net';
const quiet = { info() {}, warn() {}, error() {} };

function message(id = 'msg-1', jid = TEST_JID, text = 'hello') {
  return { key: { id, remoteJid: jid }, message: { conversation: text } };
}
function offer(id = 'call-1', jid = TEST_JID) {
  return { id, from: jid, chatId: jid, status: 'offer', offline: false };
}
function temporary(t) {
  const directory = fs.mkdtempSync(path.join(os.tmpdir(), 'wa-test-policy-'));
  t.after(() => fs.rmSync(directory, { recursive: true, force: true }));
  return directory;
}
function harness(t, overrides = {}) {
  const directory = temporary(t);
  const policyPath = path.join(directory, 'conversation_test_policy.json');
  const prodPath = path.join(directory, 'wa_interaction_state.json');
  const effects = [];
  const routes = [];
  const states = new Map();
  let generation = 0;
  const configure = (enabled, whatsappNumbers = ['+34910000001']) => {
    const policy = buildPolicy({ enabled, whatsappNumbers, generation: ++generation });
    fs.writeFileSync(policyPath, JSON.stringify(policy));
    return loadPolicy(policyPath);
  };
  const common = {
    resolveConversation: ({ contactId, contactAliases }) => (
      loadPolicy(policyPath).route('whatsapp', [contactId, ...contactAliases])
    ),
    conversationCurrent: current,
    routeInteraction: ({ conversation, ...details }) => {
      assert.equal(current(conversation), true);
      routes.push(conversation);
      const filePath = statePath(prodPath, conversation);
      if (!states.has(filePath)) states.set(filePath, new PersistentInteractionState({ filePath, logger: quiet }));
      return states.get(filePath).register(details);
    },
    getResponseMessage: (language, key) => ({ text: `${language}:${key}`, audio: 'voice.ogg' }),
    readAudio: async () => Buffer.from('fixture'),
    sendMessage: async (jid, content, _metadata, conversation) => effects.push(['send', jid, content, conversation.scope]),
    logger: quiet,
  };
  const messages = createWhatsAppMessageHandler({
    ...common,
    detectLanguage: text => text === 'hola' ? 'es' : 'en',
    markRead: async (_key, conversation) => effects.push(['read', conversation.scope]),
    ...overrides,
  });
  const calls = createWhatsAppCallHandler({
    ...common,
    rejectCall: async (_id, _from, conversation) => effects.push(['reject', conversation.scope]),
    ...overrides,
  });
  return {
    directory, policyPath, prodPath, effects, routes, states, configure, calls,
    messages: (...messages) => messages.length
      ? messagesHandler(messages)
      : Promise.resolve([]),
  };
  function messagesHandler(events) { return messages({ type: 'notify', messages: events }); }
}

test('tester phases, language and dedupe stay isolated; third parties remain production', async t => {
  const h = harness(t);
  h.configure(false);
  assert.equal((await h.messages(message('shared', TEST_JID, 'hola')))[0].response, 'step1');
  const productionBefore = fs.readFileSync(h.prodPath, 'utf8');
  h.configure(true);
  assert.equal((await h.messages(message('shared')))[0].response, 'step1');
  assert.equal((await h.messages(message('shared')))[0].reason, 'duplicate');
  assert.equal((await h.messages(message('second')))[0].response, 'step2');
  assert.equal(fs.readFileSync(h.prodPath, 'utf8'), productionBefore);
  assert.equal(h.effects.filter(effect => effect[0] === 'send').at(-2)[2].text, 'en:step2');
  assert.equal((await h.messages(message('outsider', OTHER_JID)))[0].response, 'step1');
  assert.equal(h.routes.at(-1).scope, 'prod');
  h.configure(false);
  assert.equal((await h.messages(message('shared')))[0].reason, 'duplicate');
  assert.equal((await h.messages(message('third', TEST_JID, 'hola')))[0].response, 'step2');
  assert.equal(h.effects.filter(effect => effect[0] === 'send').at(-2)[2].text, 'es:step2');
});

test('Italian is preserved as a rehearsal language without changing production', async t => {
  const h = harness(t, { detectLanguage: detectLanguageEvidence });
  h.configure(true);
  const result = await h.messages(message('italiano', TEST_JID, 'Buongiorno, quanto costa?'));
  assert.equal(result[0].status, 'handled');
  assert.equal(h.effects.filter(effect => effect[0] === 'send')[0][2].text, 'it:step1');
  assert.equal(fs.existsSync(h.prodPath), false);
});

test('restarting a rehearsal creates a new state and a separate call dedupe namespace', async t => {
  const h = harness(t);
  h.configure(true);
  await h.calls([offer()]);
  assert.equal((await h.calls([offer()]))[0].reason, 'duplicate');
  const firstPath = statePath(h.prodPath, h.routes[0]);
  h.configure(true);
  assert.equal((await h.calls([offer()]))[0].status, 'handled');
  assert.notEqual(statePath(h.prodPath, h.routes.at(-1)), firstPath);
  assert.equal(fs.existsSync(h.prodPath), false);
});

test('production call dedupe survives unrelated policy revisions', async t => {
  const h = harness(t);
  h.configure(true);
  await h.calls([offer('same-production-call', OTHER_JID)]);
  h.configure(true);
  assert.equal((await h.calls([offer('same-production-call', OTHER_JID)]))[0].reason, 'duplicate');
  assert.equal(h.effects.filter(effect => effect[0] === 'reject').length, 1);
});

test('corrupt policy blocks messages and calls before state, read, rejection or sending', async t => {
  const h = harness(t);
  fs.writeFileSync(h.policyPath, '{');
  assert.equal((await h.messages(message()))[0].reason, 'conversation_policy_blocked');
  assert.equal((await h.calls([offer()]))[0].reason, 'conversation_policy_blocked');
  assert.deepEqual(h.effects, []);
  assert.deepEqual(h.routes, []);
});

test('known PN for a LID selects test state before message and call effects', async t => {
  const h = harness(t, {
    resolvePnForLid: async () => TEST_JID,
    resolveContactId: async () => TEST_JID,
  });
  h.configure(true);
  await h.messages(message('lid-message', '12345@lid'));
  await h.calls([offer('lid-call', '12345@lid')]);
  assert.deepEqual(h.routes.map(route => route.scope), ['test', 'test']);
  assert.equal(fs.existsSync(h.prodPath), false);
});

test('unresolved LID is blocked while WhatsApp rehearsals have recipients', async t => {
  const h = harness(t);
  h.configure(true);
  assert.equal((await h.messages(message('lid-message', '12345@lid')))[0].reason, 'conversation_policy_blocked');
  assert.equal((await h.calls([offer('lid-call', '12345@lid')]))[0].reason, 'conversation_policy_blocked');
  assert.deepEqual(h.effects, []);
  assert.deepEqual(h.routes, []);
});

test('revocation while an event waits in the contact queue prevents reads and replies', async t => {
  let release;
  let queued;
  const arrived = new Promise(resolve => { queued = resolve; });
  const wait = new Promise(resolve => { release = resolve; });
  const h = harness(t, { serializeInteraction: async (_key, operation) => {
    queued();
    await wait;
    return operation();
  } });
  h.configure(true);
  const pending = h.messages(message());
  await arrived;
  h.configure(false);
  release();
  assert.equal((await pending)[0].reason, 'conversation_policy_changed');
  assert.deepEqual(h.effects, []);
});

test('revocation during audio preparation prevents later sends for messages and calls', async t => {
  let revoke;
  const h = harness(t, { readAudio: async () => { revoke(); return Buffer.from('fixture'); } });
  revoke = () => h.configure(false);
  h.configure(true);
  await h.messages(message());
  assert.equal(h.effects.filter(effect => effect[0] === 'send').length, 1);
  h.effects.length = 0;
  h.configure(true);
  await h.calls([offer()]);
  assert.equal(h.effects.filter(effect => effect[0] === 'send').length, 0);
});

test('video-first responses preserve metadata and keep the recipient in the selected scope', async t => {
  const deliveries = [];
  const h = harness(t, {
    getResponseMessage: () => ({ text: 'texto', audio: 'audio.ogg', video: 'video.mp4' }),
    readVideo: async () => Buffer.from('video'),
    sendMessage: async (_jid, content, metadata, conversation) => deliveries.push({
      component: content.video ? 'video' : content.text ? 'text' : 'audio',
      trace: metadata.trace_id,
      scope: conversation.scope,
    }),
  });
  h.configure(true);
  const result = await h.messages(message());
  assert.equal(result[0].status, 'handled');
  assert.deepEqual(deliveries.map(item => item.component), ['video', 'text', 'audio']);
  assert.deepEqual(deliveries.map(item => item.scope), ['test', 'test', 'test']);
  assert.equal(new Set(deliveries.map(item => item.trace)).size, 1);
});

test('revocation during video preparation prevents the video and follow-up messages', async t => {
  let revoke;
  const h = harness(t, {
    getResponseMessage: () => ({ text: 'texto', audio: 'audio.ogg', video: 'video.mp4' }),
    readVideo: async () => {
      revoke();
      return Buffer.from('video');
    },
  });
  revoke = () => h.configure(false);
  h.configure(true);
  assert.equal((await h.messages(message()))[0].reason, 'conversation_policy_changed');
  assert.deepEqual(h.effects.filter(effect => effect[0] === 'send'), []);
  h.effects.length = 0;
  h.configure(true);
  assert.equal((await h.calls([offer()]))[0].reason, 'conversation_policy_changed');
  assert.deepEqual(h.effects.filter(effect => effect[0] === 'send'), []);
});

test('revocation before the rejection boundary causes no call side effects', async t => {
  let route;
  let checks = 0;
  const h = harness(t, {
    resolveConversation: () => route,
    conversationCurrent: () => ++checks === 1,
  });
  route = h.configure(true).route('whatsapp', [TEST_JID]);
  await h.calls([offer()]);
  assert.deepEqual(h.effects, []);
  assert.deepEqual(h.routes, []);
});

function safetyHarness(t, onSleep = async () => {}) {
  const directory = temporary(t);
  const rawEffects = [];
  let valid = true;
  const guard = createWhatsAppConversationEffects(() => valid);
  const health = createWhatsAppSafetyHealth({
    filePath: path.join(directory, 'health.json'),
    controlFilePath: path.join(directory, 'control.json'),
    logger: quiet,
  });
  const config = {
    ...readWhatsAppSafetyConfig({}),
    readDelayMinMs: 1, readDelayMaxMs: 1,
    textDelayMinMs: 1, textDelayMaxMs: 1, textMsPerCharacter: 0,
    minimumSendIntervalMs: 0, jitterRatio: 0,
  };
  const safety = createWhatsAppDeliverySafety({
    health, config, logger: quiet,
    sleep: onSleep,
    sendMessage: (...args) => { guard.assertCurrent(); rawEffects.push(['send', ...args]); },
    readMessages: (...args) => { guard.assertCurrent(); rawEffects.push(['read', ...args]); },
    sendPresenceUpdate: (...args) => { guard.assertCurrent(); rawEffects.push(['presence', ...args]); },
  });
  return { safety, guard, health, rawEffects, setValid: value => { valid = value; } };
}

test('transport guard stops delayed read receipts after revocation', async t => {
  const h = safetyHarness(t, async () => h.setValid(false));
  await h.guard.run({ scope: 'test' }, () => h.safety.markRead(message().key));
  assert.deepEqual(h.rawEffects, []);
});

test('five local revocations during pacing send nothing and do not trip the provider circuit', async t => {
  const h = safetyHarness(t, async () => h.setValid(false));
  for (let n = 0; n < 5; n += 1) {
    h.setValid(true);
    await assert.rejects(
      h.guard.run({ scope: 'test' }, () => h.safety.send(TEST_JID, { text: 'fixture' })),
      { code: 'conversation_policy_changed' },
    );
  }
  assert.deepEqual(h.rawEffects.map(effect => effect.slice(0, 2)), Array(5).fill(['presence', 'composing']));
  assert.equal(h.health.recentEventTimes('delivery_failure', 60_000).length, 0);
  assert.equal(Boolean(h.health.snapshot().circuit_open_until), false);
});

test('transport context is retained independently for operations waiting in the global queue', async t => {
  let release;
  let firstStarted;
  const started = new Promise(resolve => { firstStarted = resolve; });
  const pause = new Promise(resolve => { release = resolve; });
  let first = true;
  let firstCurrent = true;
  let secondCurrent = true;
  const effects = [];
  const guard = createWhatsAppConversationEffects(route => route.id === 'first' ? firstCurrent : secondCurrent);
  const h = safetyHarness(t);
  const safety = createWhatsAppDeliverySafety({
    health: h.health, logger: quiet,
    config: { ...readWhatsAppSafetyConfig({}), presenceEnabled: false, textDelayMinMs: 1,
      textDelayMaxMs: 1, textMsPerCharacter: 0, minimumSendIntervalMs: 0, jitterRatio: 0 },
    sleep: async () => { if (first) { first = false; firstStarted(); await pause; } },
    sendMessage: jid => { guard.assertCurrent(); effects.push(jid); },
  });
  const one = guard.run({ id: 'first' }, () => safety.send(TEST_JID, { text: 'first' }));
  const two = guard.run({ id: 'second' }, () => safety.send(OTHER_JID, { text: 'second' }));
  await started;
  secondCurrent = false;
  release();
  await one;
  await assert.rejects(two, { code: 'conversation_policy_changed' });
  assert.deepEqual(effects, [TEST_JID]);
});
