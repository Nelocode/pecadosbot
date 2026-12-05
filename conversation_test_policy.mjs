/** Recipient-scoped rehearsals. This module never reads credentials or sends. */
import crypto from 'node:crypto';
import fs from 'node:fs';
import path from 'node:path';

export const CHANNELS = Object.freeze(['whatsapp', 'telegram_user', 'telegram_bot']);
const MAX_TARGETS = 512;
const MAX_BYTES = 256 * 1024;
const HASH = /^[a-f0-9]{64}$/;
const WA_ID = /^([1-9][0-9]{0,31})(?::[0-9]+)?@(s\.whatsapp\.net|hosted|lid|hosted\.lid)$/;
const sha256 = value => crypto.createHash('sha256').update(value).digest('hex');

function normalizeIdentity(channel, identity) {
  if (channel === 'whatsapp') {
    if (typeof identity !== 'string') return null;
    const match = identity.match(WA_ID);
    return match && match[0] === identity ? `${match[1]}@${match[2]}` : null;
  }
  if (!CHANNELS.includes(channel)) return null;
  if (typeof identity === 'string' && /^[0-9]{1,16}$/.exec(identity)?.[0] === identity) identity = Number(identity);
  return Number.isSafeInteger(identity) && identity > 0 ? String(identity) : null;
}

export function fingerprintIdentity(channel, identity) {
  const normalized = normalizeIdentity(channel, identity);
  return normalized === null ? null : sha256(`conversation-test-v1\0${channel}\0${normalized}`);
}

function validate(payload) {
  if (!payload || typeof payload !== 'object' || Array.isArray(payload) || payload.version !== 1
      || typeof payload.enabled !== 'boolean') throw new TypeError('invalid conversation test policy');
  if (Object.keys(payload).some(key => !['version', 'enabled', 'generation', 'targets'].includes(key))) throw new TypeError('unexpected policy fields');
  const generation = Object.hasOwn(payload, 'generation') ? payload.generation : 0;
  if (!Number.isSafeInteger(generation) || generation < 0) throw new TypeError('invalid generation');
  const targets = payload.targets;
  if (!targets || typeof targets !== 'object' || Array.isArray(targets)
      || Object.keys(targets).length !== CHANNELS.length
      || !CHANNELS.every(channel => Object.hasOwn(targets, channel))) throw new TypeError('invalid targets');
  for (const values of Object.values(targets)) {
    if (!Array.isArray(values) || values.length > MAX_TARGETS
        || values.some(value => typeof value !== 'string' || value.length !== 64 || !HASH.test(value))) throw new TypeError('invalid identity hashes');
  }
  return payload;
}

function makePolicy(policyPath, revision, valid, payload = null) {
  const targets = Object.fromEntries(CHANNELS.map(channel => [channel, new Set(payload?.targets[channel] || [])]));
  const routeKeys = (channel, identityKeys, hasWhatsAppPn = false) => {
    let scope = 'blocked';
    if (valid && CHANNELS.includes(channel)) {
      scope = payload?.enabled && identityKeys.some(key => targets[channel].has(key)) ? 'test' : 'prod';
      if (channel === 'whatsapp' && payload?.enabled && targets[channel].size && scope === 'prod' && !hasWhatsAppPn) scope = 'blocked';
    }
    return Object.freeze({scope, revision, channel, identityKeys: Object.freeze([...identityKeys]), policyPath, hasWhatsAppPn});
  };
  return Object.freeze({
    path: policyPath, revision, valid, enabled: payload?.enabled ?? false, generation: payload?.generation ?? 0,
    route(channel, identities) {
      if (!Array.isArray(identities)) identities = [identities];
      const keys = [...new Set(identities.map(identity => fingerprintIdentity(channel, identity)).filter(Boolean))].sort();
      const hasPn = channel === 'whatsapp' && identities.some(identity => {
        const normalized = normalizeIdentity(channel, identity);
        return normalized?.endsWith('@s.whatsapp.net') || normalized?.endsWith('@hosted');
      });
      return routeKeys(channel, keys, hasPn);
    },
    current,
    _routeKeys: routeKeys,
  });
}

export function loadPolicy(filePath) {
  const policyPath = path.resolve(filePath);
  let raw;
  try {
    const fd = fs.openSync(policyPath, 'r');
    try {
      const buffer = Buffer.alloc(MAX_BYTES + 1);
      raw = buffer.subarray(0, fs.readSync(fd, buffer, 0, buffer.length, 0));
    } finally { fs.closeSync(fd); }
  } catch (error) {
    return makePolicy(policyPath, error.code === 'ENOENT' ? 'missing' : 'unreadable', error.code === 'ENOENT');
  }
  const revision = sha256(raw);
  try {
    if (raw.length > MAX_BYTES) throw new TypeError('policy is too large');
    const text = new TextDecoder('utf-8', {fatal: true, ignoreBOM: true}).decode(raw);
    return makePolicy(policyPath, revision, true, validate(JSON.parse(text)));
  } catch { return makePolicy(policyPath, revision, false); }
}

export function current(route) {
  if (!route || !['prod', 'test'].includes(route.scope) || !Array.isArray(route.identityKeys)
      || typeof route.policyPath !== 'string') return false;
  const latest = loadPolicy(route.policyPath)._routeKeys(route.channel, route.identityKeys, route.hasWhatsAppPn);
  return latest.scope === route.scope && (route.scope === 'prod' || latest.revision === route.revision);
}

export function statePath(productionPath, route) {
  const scope = typeof route === 'string' ? route : route?.scope;
  if (scope === 'prod') return productionPath;
  if (scope !== 'test' || route?.revision?.length !== 64 || !HASH.test(route.revision)) throw new TypeError('blocked or invalid route has no state path');
  return path.join(path.dirname(productionPath), 'conversation_tests', route.revision, path.basename(productionPath));
}

function phoneJids(phone) {
  if (typeof phone !== 'string' || phone.length > 32 || /^\+[1-9][0-9 ().-]*$/.exec(phone)?.[0] !== phone) {
    throw new TypeError('WhatsApp recipient must be an international number beginning with +');
  }
  const digits = phone.slice(1).replace(/[ ().-]/g, '');
  if (digits.length < 7 || digits.length > 15) throw new TypeError('invalid international WhatsApp number');
  return [`${digits}@s.whatsapp.net`, `${digits}@hosted`];
}

export function buildPolicy({enabled, whatsappNumbers = [], telegramUserIds = [], telegramBotIds = [], generation = 0}) {
  const targets = Object.fromEntries(CHANNELS.map(channel => [channel, []]));
  for (const phone of whatsappNumbers) targets.whatsapp.push(...phoneJids(phone).map(jid => fingerprintIdentity('whatsapp', jid)));
  for (const [channel, values] of [['telegram_user', telegramUserIds], ['telegram_bot', telegramBotIds]]) {
    for (const value of values) {
      const key = fingerprintIdentity(channel, value);
      if (!key) throw new TypeError('Telegram recipient must be a positive private chat ID');
      targets[channel].push(key);
    }
  }
  for (const channel of CHANNELS) targets[channel] = [...new Set(targets[channel])].sort();
  return validate({version: 1, enabled, generation, targets});
}

export function savePolicy(filePath, payload) {
  validate(payload);
  const encoded = JSON.stringify(payload);
  if (Buffer.byteLength(encoded) > MAX_BYTES) throw new TypeError('policy is too large');
  const directory = path.dirname(filePath);
  fs.mkdirSync(directory, {recursive: true});
  const tempDir = fs.mkdtempSync(path.join(directory, '.conversation-test-'));
  const temporary = path.join(tempDir, 'policy.tmp');
  try {
    fs.writeFileSync(temporary, encoded, {mode: 0o600, flag: 'wx'});
    fs.renameSync(temporary, filePath);
  } finally {
    fs.rmSync(temporary, {force: true});
    fs.rmdirSync(tempDir);
  }
  return loadPolicy(filePath);
}

export function configurePolicy(filePath, options) {
  return savePolicy(filePath, buildPolicy({...options, generation: loadPolicy(filePath).generation + 1}));
}

export const load_policy = loadPolicy;
export const state_path = statePath;
export const fingerprint_identity = fingerprintIdentity;
export const build_policy = buildPolicy;
export const save_policy = savePolicy;
export const configure_policy = configurePolicy;
