"""Exercise the User Bot with temporary state and a client that cannot connect."""

import asyncio
import json
import os
from pathlib import Path
import tempfile
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

import telethon
from telethon.tl import types

from conversation_test_policy import build_policy, save_policy, state_path


class FakeTelegramClient:
    """No session, socket, authentication, or real Telegram methods exist here."""

    def __init__(self):
        self.requests = []
        self.rpc = AsyncMock(return_value=None)
        self.get_input_entity = AsyncMock(return_value=types.InputPeerUser(101, 7))
        self.upload_file = AsyncMock(return_value=types.InputFile(1, 1, "fixture.mp3", ""))

    def on(self, _event):
        return lambda handler: handler

    async def __call__(self, request):
        self.requests.append(request)
        return await self.rpc(request)


class TelegramConversationModeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.client = FakeTelegramClient()
        messages = {
            language: {
                "steps": [
                    {"text": f"{language}:step1", "audio": "", "loop": False},
                    {"text": f"{language}:step2", "audio": "", "loop": True},
                ],
                "call": {"text": f"{language}:call", "audio": ""},
            }
            for language in ("es", "en", "fr", "it")
        }
        worker = ModuleType("_isolated_telegram_conversation_worker")
        # Execute the actual worker with its BASE_DIR in a fresh directory. This
        # prevents even reading the deployment's .env.local and state files.
        worker.__file__ = str(self.root / "bot.py")
        source = Path(__file__).resolve().parents[1] / "bot.py"
        with (
            patch.dict(os.environ, {"TG_API_ID": "1", "TG_API_HASH": "test-only", "TG_PHONE": "+570000000001"}, clear=True),
            patch.object(telethon, "TelegramClient", return_value=self.client) as constructor,
            patch("message_schema.load_message_file", return_value=messages),
        ):
            exec(compile(source.read_text(encoding="utf-8"), str(source), "exec"), worker.__dict__)
        constructor.assert_called_once()
        self.worker = worker
        self.worker.telegram_identity_verified = True
        self.worker._wait_for_telegram_identity = AsyncMock(return_value=True)
        self.worker.update_interaction_health = Mock()
        self.worker.load_messages_fresh = Mock()
        self.worker.TELEGRAM_CALL_REJECT_SETTLE_SECONDS = 0
        self.generation = 0

    def tearDown(self):
        self.assertEqual([], list(self.root.rglob("*.session*")))

    def policy(self, *, enabled=True, recipients=(101,)):
        self.generation += 1
        return save_policy(
            self.worker.CONVERSATION_POLICY_FILE,
            build_policy(
                enabled=enabled,
                telegram_user_ids=recipients,
                generation=self.generation,
            ),
        )

    async def deliver(self, event="message:1", *, chat_id=101, language=None):
        await self.worker.process_interaction(
            chat_id=chat_id,
            event_id=event,
            kind="content",
            detected_language=language,
        )

    def text_requests(self):
        return [request for request in self.client.requests if hasattr(request, "message")]

    def assert_no_conversation_state(self):
        self.assertFalse(self.worker.INTERACTION_STATE_FILE.exists())
        self.assertFalse((self.worker.DATA_DIR / "conversation_tests").exists())
        self.assertIsNone(self.worker._active_route.get())

    async def test_test_phase_language_dedupe_and_random_ids_are_isolated_from_production(self):
        await self.deliver(language="en")
        production_before = self.worker.INTERACTION_STATE_FILE.read_bytes()
        production_request = self.text_requests()[-1]
        self.policy()
        test_route = self.worker._conversation_route(101)
        rehearsal_file = state_path(self.worker.INTERACTION_STATE_FILE, test_route)

        await self.deliver(language="fr")
        first_test_request = self.text_requests()[-1]
        await self.deliver("message:2")
        await self.deliver("message:2")

        self.assertEqual(["en:step1", "fr:step1", "fr:step2"],
                         [request.message for request in self.text_requests()])
        self.assertNotEqual(production_request.random_id, first_test_request.random_id)
        self.assertEqual(production_before, self.worker.INTERACTION_STATE_FILE.read_bytes())
        test_before = rehearsal_file.read_bytes()
        contact = next(iter(json.loads(test_before)["contacts"].values()))
        self.assertEqual(2, contact["phase"])
        self.assertEqual("fr", contact["language"])
        self.assertEqual(2, len(contact["recent_events"]))

        self.policy(enabled=False)
        await self.deliver()  # Already processed in production before the rehearsal.
        await self.deliver("message:2")
        self.assertEqual("en:step2", self.text_requests()[-1].message)
        self.assertEqual(4, len(self.text_requests()))
        self.assertEqual(test_before, rehearsal_file.read_bytes())

    async def test_unselected_recipient_keeps_production_route_and_state(self):
        self.policy()
        self.assertEqual("test", self.worker._conversation_route(101).scope)
        self.assertEqual("prod", self.worker._conversation_route(202).scope)
        await self.deliver(chat_id=202)
        await self.deliver("message:2", chat_id=202)
        self.assertEqual(["es:step1", "es:step2"],
                         [request.message for request in self.text_requests()])
        self.assertTrue(self.worker.INTERACTION_STATE_FILE.exists())
        self.assertFalse((self.worker.DATA_DIR / "conversation_tests").exists())

    async def test_new_generation_starts_clean_and_changes_mtproto_id(self):
        self.policy()
        old_route = self.worker._conversation_route(101)
        await self.deliver(language="fr")
        await self.deliver("message:2")
        old_file = state_path(self.worker.INTERACTION_STATE_FILE, old_route)
        old_bytes = old_file.read_bytes()
        first_random_id = self.text_requests()[0].random_id

        self.policy()
        new_route = self.worker._conversation_route(101)
        await self.deliver()
        self.assertNotEqual(old_route.revision, new_route.revision)
        self.assertEqual("es:step1", self.text_requests()[-1].message)
        self.assertNotEqual(first_random_id, self.text_requests()[-1].random_id)
        self.assertEqual(old_bytes, old_file.read_bytes())
        self.assertTrue(state_path(self.worker.INTERACTION_STATE_FILE, new_route).exists())
        self.assertFalse(self.worker.INTERACTION_STATE_FILE.exists())

    async def test_italian_rehearsal_uses_isolated_state(self):
        self.policy()
        await self.deliver(language="it")
        self.assertEqual("it:step1", self.text_requests()[-1].message)
        self.assertFalse(self.worker.INTERACTION_STATE_FILE.exists())

    async def test_reloading_dispatcher_preserves_rehearsal_deduplication(self):
        self.policy()
        await self.deliver()
        self.worker._test_dispatchers.clear()
        await self.deliver()
        await self.deliver("message:2")
        self.assertEqual(["es:step1", "es:step2"],
                         [request.message for request in self.text_requests()])

    async def test_invalid_policy_blocks_delivery_and_conversation_state(self):
        self.worker.CONVERSATION_POLICY_FILE.parent.mkdir(parents=True)
        self.worker.CONVERSATION_POLICY_FILE.write_text("{broken", encoding="utf-8")
        await self.deliver()
        self.client.get_input_entity.assert_not_awaited()
        self.assertEqual([], self.client.requests)
        self.assert_no_conversation_state()

    async def test_invalid_policy_blocks_handler_before_peer_resolution(self):
        self.worker.CONVERSATION_POLICY_FILE.parent.mkdir(parents=True)
        self.worker.CONVERSATION_POLICY_FILE.write_text("null", encoding="utf-8")
        event = SimpleNamespace(chat_id=101, get_input_chat=AsyncMock())
        await self.worker.handle_message(event)
        event.get_input_chat.assert_not_awaited()
        self.assert_no_conversation_state()

    async def test_revocation_during_handler_peer_lookup_blocks_dispatch(self):
        self.policy()
        peer = types.InputPeerUser(101, 7)
        event = SimpleNamespace(
            chat_id=101, is_private=True, message=SimpleNamespace(),
            get_input_chat=AsyncMock(),
        )
        self.worker.new_message_interaction = Mock(return_value=SimpleNamespace(
            contact_id=101, event_id="message:1", kind="content", text="", reply_peer=peer,
        ))

        async def lookup_then_revoke():
            self.policy(enabled=False)
            return peer

        event.get_input_chat.side_effect = lookup_then_revoke
        await self.worker.handle_message(event)
        event.get_input_chat.assert_awaited_once()
        self.client.get_input_entity.assert_not_awaited()
        self.assertEqual([], self.client.requests)
        self.assert_no_conversation_state()

    async def test_revocation_during_peer_resolution_blocks_message_rpc(self):
        self.policy()

        async def resolve_then_revoke(_peer):
            self.policy(enabled=False)
            return types.InputPeerUser(101, 7)

        self.client.get_input_entity.side_effect = resolve_then_revoke
        await self.deliver()
        self.assertEqual([], self.client.requests)
        self.assertFalse(self.worker.INTERACTION_STATE_FILE.exists())
        self.assertEqual([], list(self.worker.DATA_DIR.rglob("tg_interaction_state.json")))

    async def test_revocation_before_retry_prevents_second_rpc_and_state_commit(self):
        self.policy()
        self.client.rpc.side_effect = OSError("simulated unavailable transport")

        async def revoke_in_retry_delay(_seconds):
            self.policy(enabled=False)

        with patch.object(self.worker.asyncio, "sleep", side_effect=revoke_in_retry_delay):
            await self.deliver()
        self.assertEqual(1, len(self.client.requests))
        self.assertEqual([], list(self.worker.DATA_DIR.rglob("tg_interaction_state.json")))
        self.assertIsNone(self.worker._active_route.get())

    async def test_revocation_during_upload_blocks_media_rpc_and_further_uploads(self):
        self.policy()
        self.worker.AUDIO_DIR.mkdir(parents=True)
        (self.worker.AUDIO_DIR / "fixture.mp3").write_bytes(b"fixture")
        self.worker.get_response_components = Mock(return_value=("", "fixture.mp3", ""))

        async def upload_then_revoke(_path, **_kwargs):
            self.policy(enabled=False)
            return types.InputFile(1, 1, "fixture.mp3", "")

        self.client.upload_file.side_effect = upload_then_revoke
        with (
            patch.object(self.worker.utils, "get_attributes", return_value=([], "audio/mpeg")),
            patch.object(self.worker, "brand_audio_attributes", return_value=[]),
            patch.object(self.worker.asyncio, "sleep", new=AsyncMock()),
        ):
            await self.deliver()
        self.client.upload_file.assert_awaited_once()
        self.assertEqual([], self.client.requests)
        self.assertEqual([], list(self.worker.DATA_DIR.rglob("tg_interaction_state.json")))

    async def test_video_upload_revocation_blocks_video_and_follow_up_text(self):
        self.policy()
        self.worker.VIDEO_DIR.mkdir(parents=True)
        (self.worker.VIDEO_DIR / "fixture.mp4").write_bytes(b"fixture")
        self.worker.get_response_components = Mock(return_value=("text", "", "fixture.mp4"))

        async def upload_then_revoke(_path, **_kwargs):
            self.policy(enabled=False)
            return types.InputFile(1, 1, "fixture.mp4", "")

        self.client.upload_file.side_effect = upload_then_revoke
        with patch.object(self.worker.utils, "get_attributes", return_value=([], "video/mp4")):
            await self.deliver()

        self.client.upload_file.assert_awaited_once()
        self.assertEqual([], [request for request in self.client.requests if hasattr(request, "random_id")])
        self.assertEqual([], list(self.worker.DATA_DIR.rglob("tg_interaction_state.json")))

    async def test_revocation_after_delivery_prevents_state_commit(self):
        self.policy()

        async def deliver_then_revoke(_request):
            self.policy(enabled=False)

        self.client.rpc.side_effect = deliver_then_revoke
        await self.deliver()
        self.assertEqual(1, len(self.client.requests))
        self.assertEqual([], list(self.worker.DATA_DIR.rglob("tg_interaction_state.json")))
        self.assertIsNone(self.worker._active_route.get())

    async def test_revoked_call_route_does_not_reject_call(self):
        self.policy()
        route = self.worker._conversation_route(101)
        self.policy(enabled=False)
        result = await self.worker.reject_incoming_call(SimpleNamespace(), route)
        self.assertEqual("policy_changed", result)
        self.assertEqual([], self.client.requests)

    async def test_call_rejection_revalidates_after_waiting_for_coordinator(self):
        self.policy()
        route = self.worker._conversation_route(101)
        self.worker.incoming_call_discard_request = Mock(
            return_value=SimpleNamespace(peer=SimpleNamespace(id=900))
        )

        async def revoke_before_operation(_call_id, operation):
            self.policy(enabled=False)
            return await operation()

        self.worker.call_reject_coordinator = SimpleNamespace(execute=revoke_before_operation)
        await self.worker.reject_incoming_call(SimpleNamespace(), route)
        self.assertEqual([], self.client.requests)

    async def test_call_handler_revalidates_after_awaiting_rejection(self):
        self.policy()
        self.worker.phone_call_subtype = Mock(return_value="requested")
        self.worker.requested_call_interaction = Mock(return_value=SimpleNamespace(
            contact_id=101, event_id="call:1", kind="call"
        ))
        self.worker.resolve_reply_peer = AsyncMock()

        async def reject_then_revoke(_update, _route):
            self.policy(enabled=False)
            return "sent"

        self.worker.reject_incoming_call = AsyncMock(side_effect=reject_then_revoke)
        await self.worker.handle_phone_call(SimpleNamespace())
        self.worker.reject_incoming_call.assert_awaited_once()
        self.worker.resolve_reply_peer.assert_not_awaited()
        self.assertEqual([], self.client.requests)
        self.assert_no_conversation_state()

    async def test_concurrent_test_and_production_interactions_keep_their_contexts(self):
        self.policy()
        test_started, release_test = asyncio.Event(), asyncio.Event()
        observed = []

        async def resolve(peer):
            observed.append((peer, self.worker._active_route.get().scope))
            if peer == 101:
                test_started.set()
                await release_test.wait()
            return types.InputPeerUser(peer, 7)

        self.client.get_input_entity.side_effect = resolve
        rehearsal = asyncio.create_task(self.deliver())
        await test_started.wait()
        try:
            await self.deliver(chat_id=202)
        finally:
            release_test.set()
            await rehearsal
        self.assertEqual([(101, "test"), (202, "prod")], observed)
        self.assertEqual(2, len(self.client.requests))
        self.assertTrue(self.worker.INTERACTION_STATE_FILE.exists())
        route = self.worker._conversation_route(101)
        self.assertTrue(state_path(self.worker.INTERACTION_STATE_FILE, route).exists())
        self.assertIsNone(self.worker._active_route.get())


if __name__ == "__main__":
    unittest.main()
