'use strict';

// Runs the panel's actual functions in a VM without browsers, servers or sockets.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const { source, html, scenario } = JSON.parse(fs.readFileSync(0, 'utf8'));
const channels = {
  whatsapp: ['test-mode-use-whatsapp', 'test-mode-whatsapp-numbers'],
  telegram_user: ['test-mode-use-telegram-user', 'test-mode-telegram-user-ids'],
  telegram_bot: ['test-mode-use-telegram-bot', 'test-mode-telegram-bot-ids'],
};

function harness({ canManage = true, confirmResult = true, rejectSave = false } = {}) {
  const nodes = new Map();
  for (const tag of html.matchAll(/<([a-z]+)\b([^>]*\bid="(test-mode-[^"]+)"[^>]*)>/gi)) {
    const attrs = tag[2];
    const classes = (attrs.match(/\bclass="([^"]*)"/)?.[1] || '').split(/\s+/);
    nodes.set(tag[3], {
      id: tag[3], tagName: tag[1].toUpperCase(), classes,
      type: attrs.match(/\btype="([^"]*)"/)?.[1] || '',
      value: '', checked: /\bchecked(?:[\s=>]|$)/.test(attrs),
      disabled: /\bdisabled(?:[\s=>]|$)/.test(attrs),
      textContent: '', className: classes.join(' '), style: {}, dataset: {},
      focus() {},
    });
  }
  const node = id => {
    assert(nodes.has(id), `unknown element requested: ${id}`);
    return nodes.get(id);
  };
  const matches = (element, selector) => {
    if (selector.startsWith('.')) return element.classes.includes(selector.slice(1));
    if (selector.startsWith('#')) return element.id === selector.slice(1);
    if (selector === 'input[type="checkbox"]') return element.type === 'checkbox';
    throw new Error(`unsupported DOM query: ${selector}`);
  };
  const calls = [];
  const confirms = [];
  const alerts = [];
  const savedState = {ok: true, enabled: false, valid: true, can_manage: canManage,
    counts: {whatsapp: 0, telegram_user: 0, telegram_bot: 0}};
  const context = vm.createContext({
    testModeState: null,
    document: {
      getElementById: node,
      querySelectorAll: selector => [...nodes.values()].filter(element => matches(element, selector)),
    },
    confirm: text => { confirms.push(text); return confirmResult; },
    alert: text => alerts.push(text),
    channelHeaders: () => ({'Content-Type': 'application/json', 'X-Channel-CSRF': 'offline-csrf-sentinel'}),
    fetch: async (endpoint, options = {}) => {
      const body = options.body ? JSON.parse(options.body) : null;
      calls.push({endpoint, options, body});
      if (options.method === 'POST') {
        if (rejectSave) return {ok: false, status: 400, json: async () => ({ok: false, error: 'fixture rejected'})};
        savedState.enabled = body.enabled;
        if (body.targets) savedState.counts = Object.fromEntries(Object.entries(body.targets).map(([key, list]) => [key, list.length]));
      }
      return {ok: canManage, status: canManage ? 200 : 403, json: async () => ({...savedState})};
    },
  });
  vm.runInContext(source, context, {filename: 'panel-test-mode.js', timeout: 1000});
  context.renderTestModeState(savedState);
  function select(channel, value = '') {
    const [checkId, inputId] = channels[channel];
    node(checkId).checked = true;
    node(inputId).value = value;
    context.syncTestRecipientInputs();
  }
  return {context, node, select, calls, confirms, alerts};
}

async function run() {
  if (scenario === 'inputs_follow_admin_and_selection') {
    const h = harness();
    for (const [check, input] of Object.values(channels)) {
      assert.equal(h.node(check).disabled, false);
      assert.equal(h.node(input).disabled, true);
    }
    for (const channel of Object.keys(channels)) {
      h.select(channel);
      assert.equal(h.node(channels[channel][1]).disabled, false);
      h.node(channels[channel][0]).checked = false;
      h.context.syncTestRecipientInputs();
      assert.equal(h.node(channels[channel][1]).disabled, true);
    }
    h.select('telegram_bot', '451');
    h.context.renderTestModeState({ok: false, can_manage: false});
    for (const [check, input] of Object.values(channels)) {
      assert.equal(h.node(check).disabled, true);
      assert.equal(h.node(input).disabled, true);
    }
    assert.equal(h.node('test-mode-save').disabled, true);
    assert.equal(h.node('test-mode-toggle').disabled, true);
    assert.equal(h.node('test-mode-reset').disabled, true);
    assert.equal(h.node('test-mode-badge').textContent, 'Acceso requerido');
    assert.doesNotMatch(h.node('test-mode-badge').className, /bg-danger/);
    assert.match(h.node('test-mode-summary').textContent, /administrador/i);
  } else if (scenario === 'empty_and_missing_selection_never_fetch') {
    const empty = harness();
    await empty.context.saveTestRecipients();
    assert.equal(empty.calls.length, 0);
    for (const channel of Object.keys(channels)) {
      const h = harness();
      h.select(channel, ' , \n ');
      await h.context.saveTestRecipients();
      assert.equal(h.calls.length, 0, channel);
      assert.equal(h.confirms.length, 0, 'invalid input must be checked before confirmation');
    }
    const mixed = harness();
    mixed.select('whatsapp', '+573001234567');
    mixed.select('telegram_user', '');
    await mixed.context.saveTestRecipients();
    assert.equal(mixed.calls.length, 0, 'every selected channel needs its own recipient');
  } else if (scenario === 'invalid_formats_and_ranges_never_fetch') {
    const invalid = {
      whatsapp: ['573001234567', '+123456', '+1234567890123456', '+01234567', '+57abc1234567', '+573001234567@s.whatsapp.net'],
      telegram_user: ['@somebody', '0', '-451', '1.5', '1e3', '+451', '9007199254740992'],
      telegram_bot: ['-100123456', '0', '1e3', '9007199254740992'],
    };
    for (const [channel, values] of Object.entries(invalid)) {
      for (const value of values) {
        const h = harness();
        h.select(channel, value);
        await h.context.saveTestRecipients();
        assert.equal(h.calls.length, 0, `${channel} accepted ${value}`);
      }
    }
  } else if (scenario === 'twenty_recipient_limit_is_per_channel') {
    for (const channel of Object.keys(channels)) {
      const recipients = Array.from({length: 21}, (_, index) => channel === 'whatsapp' ? `+57300123${String(index).padStart(4, '0')}` : String(index + 100));
      const tooMany = harness();
      tooMany.select(channel, recipients.join('\n'));
      await tooMany.context.saveTestRecipients();
      assert.equal(tooMany.calls.length, 0, channel);
      const allowed = harness();
      allowed.select(channel, recipients.slice(0, 20).join('\n'));
      await allowed.context.saveTestRecipients();
      assert.equal(allowed.calls.length, 1, channel);
      assert.equal(allowed.calls[0].body.targets[channel].length, 20);
    }
  } else if (scenario === 'unselected_channel_is_excluded') {
    for (const selected of Object.keys(channels)) {
      const h = harness();
      for (const [channel, [, input]] of Object.entries(channels)) {
        h.node(input).value = channel === 'whatsapp' ? '+573001234567' : '451';
      }
      h.select(selected, selected === 'whatsapp' ? '+573001234567' : '451');
      await h.context.saveTestRecipients();
      assert.equal(h.calls.length, 1);
      const targets = h.calls[0].body.targets;
      for (const channel of Object.keys(channels)) {
        assert.equal(targets[channel].length, channel === selected ? 1 : 0, channel);
      }
    }
  } else if (scenario === 'mixed_payload_and_success_clear_fields') {
    const h = harness();
    h.select('whatsapp', ' +573001234567,\n+34611111111 ');
    h.select('telegram_user', ' 451\n9007199254740991 ');
    h.select('telegram_bot', '452');
    await h.context.saveTestRecipients();
    assert.equal(h.calls.length, 1);
    assert.equal(h.calls[0].endpoint, '/api/test_mode');
    assert.equal(h.calls[0].options.method, 'POST');
    assert.equal(h.calls[0].options.headers['X-Channel-CSRF'], 'offline-csrf-sentinel');
    assert.deepEqual(h.calls[0].body, {enabled: true, confirm: true, targets: {
      whatsapp: ['+573001234567', '+34611111111'],
      telegram_user: ['451', '9007199254740991'], telegram_bot: ['452'],
    }});
    assert.equal(h.confirms.length, 1);
    for (const [check, input] of Object.values(channels)) {
      assert.equal(h.node(input).value, '');
      assert.equal(h.node(check).checked, false);
      assert.equal(h.node(input).disabled, true);
    }
    assert.match(h.node('test-mode-badge').textContent, /activo/i);
    assert.match(h.node('test-mode-summary').textContent, /WhatsApp 2/);
    assert.match(h.node('test-mode-summary').textContent, /User Bot 2/);
    assert.match(h.node('test-mode-summary').textContent, /BotFather 1/);
  } else if (scenario === 'cancel_or_failed_save_keeps_fields') {
    const cancel = harness({confirmResult: false});
    cancel.select('telegram_user', '451');
    await cancel.context.saveTestRecipients();
    assert.equal(cancel.calls.length, 0);
    assert.equal(cancel.node('test-mode-telegram-user-ids').value, '451');
    assert.equal(cancel.node('test-mode-use-telegram-user').checked, true);
    const rejected = harness({rejectSave: true});
    rejected.select('telegram_user', '451');
    await rejected.context.saveTestRecipients();
    assert.equal(rejected.calls.filter(call => call.options.method === 'POST').length, 1);
    assert.equal(rejected.node('test-mode-telegram-user-ids').value, '451');
    assert.equal(rejected.node('test-mode-use-telegram-user').checked, true);
  } else if (scenario === 'unauthorized_state_blocks_save') {
    const h = harness({canManage: false});
    await h.context.loadTestMode();
    assert.equal(h.calls.length, 1);
    assert.equal(h.node('test-mode-save').disabled, true);
    assert.equal(h.node('test-mode-badge').textContent, 'Acceso requerido');
    assert.match(h.node('test-mode-summary').textContent, /administrador/i);
    h.select('telegram_user', '451');
    await h.context.saveTestRecipients();
    await h.context.toggleTestMode();
    await h.context.resetTestConversation();
    assert.equal(h.calls.length, 1, 'save must not issue a mutation without admin state');
    assert.equal(h.confirms.length, 0);
  } else {
    throw new Error(`unknown scenario: ${scenario}`);
  }
  process.stdout.write(JSON.stringify({ok: true, scenario}));
}

run().catch(error => { console.error(error.stack); process.exitCode = 1; });
