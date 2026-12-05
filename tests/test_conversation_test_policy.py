"""Pure policy tests; fixtures only, with no bot imports or network access."""
import hashlib
import json
from pathlib import Path
import tempfile
import unittest

from conversation_test_policy import (
    build_policy, configure_policy, current, fingerprint_identity,
    load_policy, save_policy, state_path,
)


class ConversationTestPolicyTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.path = self.root / "conversation_test_policy.json"

    def enabled(self):
        return save_policy(self.path, build_policy(
            enabled=True, whatsapp_numbers=["+34 600 000 001"],
            telegram_user_ids=[123], telegram_bot_ids=[456], generation=1,
        ))

    def test_missing_policy_preserves_production_without_creating_files(self):
        policy = load_policy(self.path)
        route = policy.route("telegram_user", [123])
        self.assertEqual("prod", route.scope)
        self.assertTrue(current(route))
        self.assertFalse(self.path.exists())

    def test_only_selected_recipient_and_transport_use_test_state(self):
        policy = self.enabled()
        self.assertEqual("test", policy.route("telegram_user", [123]).scope)
        self.assertEqual("prod", policy.route("telegram_user", [456]).scope)
        self.assertEqual("prod", policy.route("telegram_bot", [123]).scope)
        self.assertEqual("test", policy.route("telegram_bot", [456]).scope)
        self.assertEqual("prod", policy.route("telegram_bot", [-100123]).scope)

    def test_whatsapp_alias_and_device_suffix_match_without_raw_id_storage(self):
        policy = self.enabled()
        self.assertEqual("test", policy.route("whatsapp", ["999@lid", "34600000001:4@s.whatsapp.net"]).scope)
        self.assertEqual("test", policy.route("whatsapp", ["34600000001@hosted"]).scope)
        self.assertEqual("blocked", policy.route("whatsapp", ["999@lid"]).scope)
        self.assertEqual("prod", policy.route("whatsapp", ["34600000002@s.whatsapp.net"]).scope)
        serialized = self.path.read_text()
        self.assertNotIn("34600000001", serialized)
        self.assertNotIn("@s.whatsapp.net", serialized)
        self.assertNotIn('"123"', serialized)

    def test_revision_is_content_hash_and_identity_hash_is_cross_runtime_contract(self):
        policy = self.enabled()
        self.assertEqual(hashlib.sha256(self.path.read_bytes()).hexdigest(), policy.revision)
        material = "conversation-test-v1\0telegram_user\0" + "123"
        self.assertEqual(hashlib.sha256(material.encode()).hexdigest(), fingerprint_identity("telegram_user", 123))
        self.assertEqual(fingerprint_identity("telegram_user", "000123"), fingerprint_identity("telegram_user", 123))

    def test_invalid_or_unreadable_configuration_fails_closed_even_when_disabled(self):
        for raw in (b"{", b'[]', b'{"enabled": false}', b'\xff', b'{"version":1,"enabled":false,"targets":{}}'):
            with self.subTest(raw=raw):
                self.path.write_bytes(raw)
                route = load_policy(self.path).route("telegram_user", [123])
                self.assertEqual("blocked", route.scope)
                self.assertFalse(current(route))
                with self.assertRaises(ValueError):
                    state_path(self.root / "prod.json", route)
        self.path.unlink()
        self.path.mkdir()
        self.assertEqual("blocked", load_policy(self.path).route("telegram_user", [123]).scope)

    def test_current_rejects_revoked_or_changed_policy_before_effects(self):
        policy = self.enabled()
        test_route = policy.route("telegram_user", [123])
        prod_route = policy.route("telegram_user", [999])
        self.assertTrue(current(test_route))
        configure_policy(self.path, enabled=False)
        self.assertFalse(current(test_route))
        self.assertTrue(current(prod_route))
        self.assertEqual("prod", load_policy(self.path).route("telegram_user", [123]).scope)
        configure_policy(self.path, enabled=True, telegram_user_ids=[999])
        self.assertFalse(current(prod_route))

    def test_new_generation_changes_only_test_path_and_keeps_production_bytes(self):
        production = self.root / "tg_interaction_state.json"
        production.write_bytes(b'{"production":"keep exact bytes"}')
        before = production.read_bytes()
        first = self.enabled()
        first_route = first.route("telegram_user", [123])
        first_test = state_path(production, first_route)
        first_test.parent.mkdir(parents=True)
        first_test.write_bytes(b'{"old rehearsal":true}')
        self.assertEqual(production, state_path(production, first.route("telegram_user", [999])))
        second = configure_policy(self.path, enabled=True, telegram_user_ids=[123])
        second_test = state_path(production, second.route("telegram_user", [123]))
        self.assertEqual(2, second.generation)
        self.assertNotEqual(first_test, second_test)
        self.assertEqual(production.parent / "conversation_tests" / second.revision / production.name, second_test)
        self.assertFalse(second_test.exists())
        self.assertTrue(first_test.exists())
        self.assertEqual(before, production.read_bytes())

    def test_reset_can_reuse_hash_tuples_without_raw_recipients(self):
        old = self.enabled()
        new = save_policy(self.path, {"version": 1, "enabled": old.enabled,
                          "generation": old.generation + 1, "targets": old.targets})
        self.assertEqual(old.targets, new.targets)
        self.assertNotEqual(old.revision, new.revision)
        self.assertEqual("test", new.route("telegram_user", [123]).scope)

    def test_builder_rejects_bad_ids_without_overwriting_existing_policy(self):
        self.enabled()
        before = self.path.read_bytes()
        for value in (True, -123, 0, 1.5, "@tester", "123\n", 9007199254740992):
            with self.subTest(value=value), self.assertRaises(ValueError):
                configure_policy(self.path, enabled=True, telegram_user_ids=[value])
        for phone in ("34600000001", "+34TEST", "+34 600000001\n", "+123"):
            with self.subTest(phone=phone), self.assertRaises(ValueError):
                configure_policy(self.path, enabled=True, whatsapp_numbers=[phone])
        self.assertEqual(before, self.path.read_bytes())
        self.assertEqual([], list(self.root.glob(".conversation-test-*")))

    def test_unknown_channel_and_oversized_policy_block(self):
        self.assertEqual("blocked", load_policy(self.path).route("unknown", [123]).scope)
        self.path.write_bytes(b" " * (256 * 1024 + 1))
        self.assertEqual("blocked", load_policy(self.path).route("telegram_user", [123]).scope)

    def test_unknown_whatsapp_lid_only_is_blocked_only_during_whatsapp_rehearsal(self):
        prior = load_policy(self.path).route("whatsapp", ["999@lid"])
        self.assertEqual("prod", prior.scope)
        configure_policy(self.path, enabled=True, telegram_user_ids=[123])
        self.assertTrue(current(prior))
        policy = configure_policy(self.path, enabled=True, whatsapp_numbers=["+34 600 000 001"])
        self.assertFalse(current(prior))
        self.assertEqual("blocked", policy.route("whatsapp", ["999@lid"]).scope)
        self.assertEqual("test", policy.route("whatsapp", ["999@lid", "34600000001@s.whatsapp.net"]).scope)
        self.assertEqual("prod", policy.route("whatsapp", ["999@lid", "34600000002@s.whatsapp.net"]).scope)
        configure_policy(self.path, enabled=False)
        self.assertTrue(current(prior))

    def test_config_never_accepts_extra_fields_or_readable_recipient_targets(self):
        payload = build_policy(enabled=False)
        payload["unexpected"] = "must not persist"
        with self.assertRaises(ValueError):
            save_policy(self.path, payload)
        del payload["unexpected"]
        payload["targets"]["telegram_user"] = ["123"]
        self.path.write_text(json.dumps(payload))
        self.assertFalse(load_policy(self.path).valid)
        payload["targets"]["telegram_user"] = ["a" * 64 + "\n"]
        self.path.write_text(json.dumps(payload))
        self.assertFalse(load_policy(self.path).valid)


if __name__ == "__main__":
    unittest.main()
