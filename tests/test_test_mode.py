import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import app as app_module
from tests.admin_session import grant_operator_admin, install_operator_key
from interaction_state import PersistentInteractionState
from test_mode import (
    interaction_state_summary,
    normalize_whatsapp_phone,
    reset_latest_interaction,
    reset_whatsapp_interaction_by_number,
)


class TestModeStateTests(unittest.TestCase):
    def test_whatsapp_phone_normalization_is_strict_and_ephemeral(self):
        self.assertEqual("573001234567", normalize_whatsapp_phone("+57 300-123-4567"))
        for value in (
            None, "", "+123", "+01234567", "573001234567", "00573001234567",
            "+57abc1234567", "+57\n3001234567", "+573001234567@s.whatsapp.net",
        ):
            with self.subTest(value=value):
                self.assertIsNone(normalize_whatsapp_phone(value))

    def test_specific_whatsapp_number_resolves_v2_alias_without_storing_number(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            state_path = root / "wa_interaction_state.json"
            phone = "+573001234567"
            pn_key = PersistentInteractionState._fingerprint(
                "contact", "573001234567@s.whatsapp.net"
            )
            canonical_key = "canonical-lid-hash"
            original = {
                "version": 2,
                "contacts": {
                    canonical_key: {
                        "phase": 2,
                        "language": "es",
                        "recent_events": ["event-hash"],
                        "updated_at": 50,
                    },
                    "unrelated": {"phase": 2, "updated_at": 60},
                },
                "aliases": {pn_key: canonical_key},
            }
            state_path.write_text(json.dumps(original), encoding="utf-8")

            result = reset_whatsapp_interaction_by_number(
                state_path,
                backup_dir=root / "backups",
                phone=phone,
                language="en",
            )

            serialized = state_path.read_text(encoding="utf-8")
            current = json.loads(serialized)
            self.assertEqual(0, current["contacts"][canonical_key]["phase"])
            self.assertEqual("en", current["contacts"][canonical_key]["language"])
            self.assertEqual(
                "operator_seed",
                current["contacts"][canonical_key]["language_source"],
            )
            self.assertIsNone(current["contacts"][canonical_key]["language_candidate"])
            self.assertEqual([], current["contacts"][canonical_key]["recent_events"])
            self.assertNotIn("573001234567", serialized)
            self.assertTrue(result["reset"])

    def test_specific_new_whatsapp_number_is_preconfigured_by_hash(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            state_path = root / "wa_interaction_state.json"

            result = reset_whatsapp_interaction_by_number(
                state_path,
                backup_dir=root / "backups",
                phone="+573001234567",
                language=None,
            )

            payload = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(2, payload["version"])
            self.assertEqual(1, len(payload["contacts"]))
            state = next(iter(payload["contacts"].values()))
            self.assertEqual(
                {
                    "phase": 0,
                    "language": None,
                    "language_source": None,
                    "language_candidate": None,
                    "language_candidate_streak": 0,
                    "recent_events": [],
                    "updated_at": 0,
                    "reset_pending": True,
                },
                state,
            )
            self.assertEqual(2, len(payload["aliases"]))
            self.assertIsNone(result["backup"])
            self.assertNotIn("573001234567", state_path.read_text(encoding="utf-8"))

    @unittest.skipUnless(shutil.which("node"), "Node.js no está disponible")
    def test_lid_only_history_honors_number_reset_once_when_pn_is_observed(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            state_path = root / "wa_interaction_state.json"
            lid = "123456789@lid"
            pn = "573001234567@s.whatsapp.net"
            lid_key = PersistentInteractionState._fingerprint("contact", lid)
            state_path.write_text(
                json.dumps({
                    "version": 2,
                    "contacts": {
                        lid_key: {
                            "phase": 2,
                            "language": "es",
                            "recent_events": ["old-event-hash"],
                            "updated_at": 50,
                        },
                    },
                    "aliases": {lid_key: lid_key},
                }),
                encoding="utf-8",
            )

            reset_whatsapp_interaction_by_number(
                state_path,
                backup_dir=root / "backups",
                phone="+573001234567",
                language="en",
            )

            module_uri = (
                Path(__file__).resolve().parents[1] / "interaction_state.mjs"
            ).as_uri()
            script = """
const { PersistentInteractionState } = await import(process.argv[1]);
const store = new PersistentInteractionState({
  filePath: process.argv[2],
  logger: { error() {} },
});
const contactAliases = [process.argv[3], process.argv[4]];
const first = store.register({
  contactId: process.argv[4], contactAliases,
  eventId: 'after-reset', kind: 'content', detectedLanguage: 'fr',
});
const second = store.register({
  contactId: process.argv[3], contactAliases,
  eventId: 'after-reset-2', kind: 'content', detectedLanguage: 'fr',
});
process.stdout.write(JSON.stringify({ first, second }));
"""
            completed = subprocess.run(
                [
                    shutil.which("node"), "--input-type=module", "-e", script,
                    module_uri, str(state_path), lid, pn,
                ],
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            self.assertEqual(0, completed.returncode, completed.stderr)
            decisions = json.loads(completed.stdout)
            self.assertEqual("step1", decisions["first"]["responseKey"])
            self.assertEqual("en", decisions["first"]["language"])
            self.assertEqual("step2", decisions["second"]["responseKey"])
            self.assertEqual("fr", decisions["second"]["language"])

            serialized = state_path.read_text(encoding="utf-8")
            payload = json.loads(serialized)
            self.assertEqual(1, len(payload["contacts"]))
            self.assertNotIn("reset_pending", serialized)
            self.assertNotIn("573001234567", serialized)
            self.assertNotIn("123456789", serialized)

    def test_reset_latest_whatsapp_keeps_aliases_and_creates_backup(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            state_path = root / "wa_interaction_state.json"
            original = {
                "version": 2,
                "contacts": {
                    "older": {"phase": 2, "updated_at": 10},
                    "latest": {"phase": 2, "updated_at": 20},
                },
                "aliases": {
                    "latest-phone": "latest",
                    "latest-lid": "latest",
                },
            }
            state_path.write_text(json.dumps(original), encoding="utf-8")

            result = reset_latest_interaction(
                state_path,
                channel="whatsapp",
                backup_dir=root / "backups",
                language="fr",
            )

            current = json.loads(state_path.read_text(encoding="utf-8"))
            backup = json.loads(Path(result["backup"]).read_text(encoding="utf-8"))
            self.assertTrue(result["reset"])
            self.assertEqual(0, current["contacts"]["latest"]["phase"])
            self.assertEqual("fr", current["contacts"]["latest"]["language"])
            self.assertEqual(
                "operator_seed",
                current["contacts"]["latest"]["language_source"],
            )
            self.assertIsNone(current["contacts"]["latest"]["language_candidate"])
            self.assertEqual([], current["contacts"]["latest"]["recent_events"])
            self.assertEqual(original["aliases"], current["aliases"])
            self.assertEqual(original, backup)

    def test_empty_or_missing_state_is_safe_noop(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            result = reset_latest_interaction(
                root / "missing.json",
                channel="telegram",
                backup_dir=root / "backups",
            )
            self.assertEqual({"reset": False, "remaining": 0, "backup": None}, result)
            self.assertEqual(
                {"conversation_count": 0, "latest_updated_at": None},
                interaction_state_summary(root / "missing.json"),
            )

    def test_reset_makes_same_contact_receive_step_one_in_selected_language(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            state_path = root / "tg_interaction_state.json"
            state = PersistentInteractionState(state_path)
            state.register(contact_id=451, event_id="first", kind="content", detected_language="es")
            state.register(contact_id=451, event_id="second", kind="content", detected_language="es")

            reset_latest_interaction(
                state_path,
                channel="telegram",
                backup_dir=root / "backups",
                language="en",
            )
            decision = PersistentInteractionState(state_path).register(
                contact_id=451,
                event_id="after-reset",
                kind="content",
                detected_language="fr",
            )

            self.assertEqual("step1", decision.response_key)
            self.assertEqual("en", decision.language)


class TestModeRoutesTests(unittest.TestCase):
    CSRF = "t" * 48
    TARGETS = {
        "whatsapp": ["+573001234567"],
        "telegram_user": ["451"],
        "telegram_bot": ["452"],
    }

    def setUp(self):
        self.operator_key = install_operator_key(self)
        app_module.app.config.update(TESTING=True)
        self.client = app_module.app.test_client()
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.data_dir = Path(self.temporary.name) / "data"
        self.data_dir.mkdir()
        self.policy_path = self.data_dir / "conversation_test_policy.json"
        replacements = {
            "DATA_DIR": self.data_dir,
            "TG_INTERACTION_STATE_FILE": self.data_dir / "tg_interaction_state.json",
            "WA_INTERACTION_STATE_FILE": self.data_dir / "wa_interaction_state.json",
            "CONVERSATION_TEST_POLICY_FILE": self.policy_path,
        }
        for name, value in replacements.items():
            patcher = patch.object(app_module, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.worker_mocks = []
        for name in (
            "_stop_telegram_worker", "restart_telegram_worker",
            "_stop_wa_process", "restart_wa_bot", "_wa_process_running",
        ):
            patcher = patch.object(app_module, name)
            self.worker_mocks.append(patcher.start())
            self.addCleanup(patcher.stop)
        self.production = {}
        for name in ("tg_interaction_state.json", "wa_interaction_state.json"):
            path = self.data_dir / name
            content = b'{ "contacts": {"production": {"phase": 2}}, "version": 2 }\n'
            path.write_bytes(content)
            self.production[path] = content

    def tearDown(self):
        for path, content in self.production.items():
            self.assertEqual(content, path.read_bytes(), "production state was changed")
        for worker in self.worker_mocks:
            worker.assert_not_called()

    def authorize(self):
        grant_operator_admin(self.client, self.operator_key, csrf=self.CSRF)

    def headers(self):
        return {"X-Channel-CSRF": self.CSRF}

    def save(self, **changes):
        payload = {"enabled": True, "confirm": True, "targets": self.TARGETS}
        payload.update(changes)
        return self.client.post("/api/test_mode", json=payload, headers=self.headers())

    def stored(self):
        return json.loads(self.policy_path.read_text(encoding="utf-8"))

    def assert_private_headers(self, response):
        self.assertEqual("no-store, private", response.headers["Cache-Control"])
        self.assertEqual("no-cache", response.headers["Pragma"])
        self.assertEqual("no-referrer", response.headers["Referrer-Policy"])

    def test_all_endpoints_require_admin_without_leaking_status(self):
        responses = [
            self.client.get("/api/test_mode"),
            self.save(),
            self.client.post("/api/test_mode/reset", json={"scope": "test", "confirm": True}, headers=self.headers()),
        ]
        for response in responses:
            self.assertEqual(403, response.status_code)
            self.assertNotIn("counts", response.get_json())
            self.assert_private_headers(response)
        self.assertFalse(self.policy_path.exists())

    def test_both_mutations_require_csrf_and_explicit_confirmation(self):
        self.authorize()
        for endpoint, payload in (
            ("/api/test_mode", {"enabled": True, "targets": self.TARGETS}),
            ("/api/test_mode/reset", {"scope": "test"}),
        ):
            missing_csrf = self.client.post(endpoint, json={**payload, "confirm": True})
            self.assertEqual(403, missing_csrf.status_code)
            self.assert_private_headers(missing_csrf)
            for confirm in (None, False, "true", 1):
                response = self.client.post(endpoint, json={**payload, "confirm": confirm}, headers=self.headers())
                self.assertEqual(400, response.status_code)
                self.assert_private_headers(response)
        self.assertFalse(self.policy_path.exists())

    def test_empty_or_invalid_recipients_and_non_boolean_enable_are_rejected(self):
        self.authorize()
        invalid = [
            {"enabled": "true"},
            {"enabled": 1},
            {"targets": {}},
            {"targets": {**self.TARGETS, "whatsapp": ["573001234567"]}},
            {"targets": {**self.TARGETS, "telegram_user": ["@someone"]}},
            {"targets": {**self.TARGETS, "telegram_bot": ["-100123456789"]}},
            {"targets": {**self.TARGETS, "telegram_user": [True]}},
        ]
        for changes in invalid:
            with self.subTest(changes=changes):
                response = self.save(**changes)
                self.assertEqual(400, response.status_code)
                self.assertFalse(self.policy_path.exists())
        response = self.client.post("/api/test_mode", json={"enabled": True, "confirm": True}, headers=self.headers())
        self.assertEqual(400, response.status_code)

    def test_save_reports_counts_without_raw_ids_or_fingerprints(self):
        self.authorize()
        saved = self.save()
        self.assertEqual(200, saved.status_code)
        for response in (saved, self.client.get("/api/test_mode")):
            payload = response.get_json()
            self.assertTrue(payload["ok"])
            self.assertTrue(payload["valid"])
            self.assertTrue(payload["enabled"])
            self.assertTrue(payload["can_manage"])
            self.assertEqual({"whatsapp": 1, "telegram_user": 1, "telegram_bot": 1}, payload["counts"])
            self.assertNotRegex(response.get_data(as_text=True), r"573001234567|\b451\b|\b452\b|[0-9a-f]{64}")
            self.assert_private_headers(response)
        self.assertNotIn("573001234567", self.policy_path.read_text(encoding="utf-8"))

    def test_toggle_without_targets_preserves_allowlist(self):
        self.authorize()
        self.assertEqual(200, self.save().status_code)
        before = self.stored()
        for enabled in (False, True):
            response = self.client.post("/api/test_mode", json={"enabled": enabled, "confirm": True}, headers=self.headers())
            self.assertEqual(200, response.status_code)
            self.assertEqual(enabled, response.get_json()["enabled"])
            self.assertEqual({"whatsapp": 1, "telegram_user": 1, "telegram_bot": 1}, response.get_json()["counts"])
            after = self.stored()
            self.assertGreater(after["generation"], before["generation"])
            before = after

    def test_explicit_recipients_replace_all_channels(self):
        self.authorize()
        self.assertEqual(200, self.save().status_code)
        response = self.save(targets={"whatsapp": [], "telegram_user": [], "telegram_bot": ["453"]})
        self.assertEqual(200, response.status_code)
        self.assertEqual({"whatsapp": 0, "telegram_user": 0, "telegram_bot": 1}, response.get_json()["counts"])

    def test_reset_rotates_only_test_generation_and_keeps_recipients(self):
        self.authorize()
        self.assertEqual(200, self.save().status_code)
        before = self.stored()
        response = self.client.post("/api/test_mode/reset", json={"scope": "test", "confirm": True}, headers=self.headers())
        self.assertEqual(200, response.status_code)
        after = self.stored()
        self.assertGreater(after.pop("generation"), before.pop("generation"))
        self.assertEqual(before, after)
        self.assert_private_headers(response)

    def test_reset_rejects_legacy_or_production_scope_payloads(self):
        self.authorize()
        self.assertEqual(200, self.save().status_code)
        original = self.policy_path.read_bytes()
        for payload in (
            {"channel": "both", "confirm": True},
            {"scope": "production", "confirm": True},
            {"scope": "test", "target": "latest", "confirm": True},
            {"scope": "test", "language": "en", "confirm": True},
        ):
            response = self.client.post("/api/test_mode/reset", json=payload, headers=self.headers())
            self.assertEqual(400, response.status_code)
            self.assertEqual(original, self.policy_path.read_bytes())

    def test_corrupt_policy_is_visible_and_needs_explicit_recipients_to_repair(self):
        self.authorize()
        self.policy_path.write_text("{invalid", encoding="utf-8")
        status = self.client.get("/api/test_mode")
        self.assertEqual(200, status.status_code)
        self.assertFalse(status.get_json()["valid"])
        original = self.policy_path.read_bytes()
        for endpoint, payload in (
            ("/api/test_mode", {"enabled": False, "confirm": True}),
            ("/api/test_mode/reset", {"scope": "test", "confirm": True}),
        ):
            response = self.client.post(endpoint, json=payload, headers=self.headers())
            self.assertIn(response.status_code, (400, 409))
            self.assertEqual(original, self.policy_path.read_bytes())
        repaired = self.save()
        self.assertEqual(200, repaired.status_code)
        self.assertTrue(repaired.get_json()["valid"])

    def test_legacy_enabled_file_does_not_opt_any_contact_into_test(self):
        self.authorize()
        (self.data_dir / "test_mode.json").write_text('{"enabled":true}', encoding="utf-8")
        response = self.client.get("/api/test_mode")
        self.assertEqual(200, response.status_code)
        self.assertFalse(response.get_json()["enabled"])
        self.assertEqual({"whatsapp": 0, "telegram_user": 0, "telegram_bot": 0}, response.get_json()["counts"])
        self.assertFalse(self.policy_path.exists())

    def test_persistence_error_is_reported_without_restart(self):
        self.authorize()
        parent_file = self.data_dir / "not-a-directory"
        parent_file.write_text("sentinel", encoding="utf-8")
        with patch.object(app_module, "CONVERSATION_TEST_POLICY_FILE", parent_file / "policy.json"):
            response = self.save()
        self.assertEqual(500, response.status_code)
        self.assertFalse(response.get_json()["ok"])
        self.assert_private_headers(response)


    def test_transport_selection_routes_same_telegram_id_independently(self):
        from conversation_test_policy import load_policy

        self.authorize()
        for selected in ("telegram_user", "telegram_bot"):
            with self.subTest(selected=selected):
                targets = {key: [] for key in self.TARGETS}
                targets[selected] = ["451"]
                response = self.save(targets=targets)
                self.assertEqual(200, response.status_code)
                self.assertEqual({key: int(key == selected) for key in self.TARGETS}, response.get_json()["counts"])
                policy = load_policy(self.policy_path)
                for channel in ("telegram_user", "telegram_bot"):
                    self.assertEqual("test" if channel == selected else "prod", policy.route(channel, 451).scope)
                self.assertEqual("prod", policy.route("whatsapp", "573001234567@s.whatsapp.net").scope)

    def test_twenty_recipients_per_transport_and_sixty_total_are_allowed(self):
        self.authorize()
        targets = {
            "whatsapp": [f"+57300123{index:04d}" for index in range(20)],
            "telegram_user": [str(index + 100) for index in range(20)],
            "telegram_bot": [str(index + 100) for index in range(20)],
        }
        response = self.save(targets=targets)
        self.assertEqual(200, response.status_code)
        self.assertEqual({key: 20 for key in targets}, response.get_json()["counts"])
        original = self.policy_path.read_bytes()
        for channel in targets:
            too_many = {key: list(value) for key, value in targets.items()}
            too_many[channel].append(too_many[channel][0])
            with self.subTest(channel=channel):
                response = self.save(targets=too_many)
                self.assertEqual(400, response.status_code)
                self.assertEqual(original, self.policy_path.read_bytes())

    def test_telegram_private_id_boundaries_accept_safe_integer_or_decimal(self):
        self.authorize()
        for channel in ("telegram_user", "telegram_bot"):
            for values in ([1, 9007199254740991], ["1", "9007199254740991"]):
                targets = {key: [] for key in self.TARGETS}
                targets[channel] = values
                with self.subTest(channel=channel, values=values):
                    response = self.save(targets=targets)
                    self.assertEqual(200, response.status_code)
                    self.assertEqual(2, response.get_json()["counts"][channel])
            original = self.policy_path.read_bytes()
            for value in (0, "0", 9007199254740992, "9007199254740992", 1.5, "1.5", "1e3", True):
                targets = {key: [] for key in self.TARGETS}
                targets[channel] = [value]
                with self.subTest(channel=channel, value=value):
                    self.assertEqual(400, self.save(targets=targets).status_code)
                    self.assertEqual(original, self.policy_path.read_bytes())

    def test_target_shape_must_have_exact_channels_and_array_values(self):
        self.authorize()
        self.assertEqual(200, self.save().status_code)
        original = self.policy_path.read_bytes()
        invalid = [
            {"telegram_user": ["451"], "telegram_bot": []},
            {**self.TARGETS, "telegram": ["451"]},
        ]
        for channel in self.TARGETS:
            invalid.extend({**self.TARGETS, channel: value} for value in (None, "451", {"id": "451"}))
        for targets in invalid:
            with self.subTest(targets=targets):
                self.assertEqual(400, self.save(targets=targets).status_code)
                self.assertEqual(original, self.policy_path.read_bytes())

    def test_whatsapp_normalization_boundaries_and_deduplication_in_new_api(self):
        self.authorize()
        targets = {"whatsapp": ["+1234567", "+123456789012345"], "telegram_user": [], "telegram_bot": []}
        response = self.save(targets=targets)
        self.assertEqual(200, response.status_code)
        self.assertEqual(2, response.get_json()["counts"]["whatsapp"])
        targets["whatsapp"] = ["+57 300-123-4567", "+573001234567"]
        response = self.save(targets=targets)
        self.assertEqual(200, response.status_code)
        self.assertEqual(1, response.get_json()["counts"]["whatsapp"])
        original = self.policy_path.read_bytes()
        for phone in ("+123456", "+1234567890123456", "+01234567"):
            targets["whatsapp"] = [phone]
            with self.subTest(phone=phone):
                self.assertEqual(400, self.save(targets=targets).status_code)
                self.assertEqual(original, self.policy_path.read_bytes())


if __name__ == "__main__":
    unittest.main()
