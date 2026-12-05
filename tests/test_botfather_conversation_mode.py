"""Offline Bot API rehearsal tests; no worker sessions, tokens, or network."""

from copy import deepcopy
import json
import os
from pathlib import Path
import sys
import tempfile
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from conversation_test_policy import configure_policy


class BotFatherConversationModeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        root = Path(self.temporary.name)
        messages = {
            language: {
                "steps": [
                    {"text": f"{language}-step1", "audio": "audio.ogg"},
                    {"text": f"{language}-step2", "audio": "audio.ogg"},
                ],
                "call": {"text": f"{language}-call", "audio": "audio.ogg"},
            }
            for language in ("es", "en", "fr", "it")
        }
        (root / "messages.json").write_text(json.dumps(messages), encoding="utf-8")
        (root / "data" / "audios").mkdir(parents=True)
        (root / "data" / "audios" / "audio.ogg").write_bytes(b"offline-audio")
        (root / "data" / "videos").mkdir(parents=True)
        (root / "data" / "videos" / "video.mp4").write_bytes(b"offline-video")
        self.bot = ModuleType("offline_botfather_worker")
        self.bot.__file__ = str(root / "botfather_bot.py")
        source = Path(__file__).resolve().parents[1] / "botfather_bot.py"
        # Execute the real handler implementation with a disposable data root.
        # Even an operator's local environment file is outside this fixture.
        with patch.dict(sys.modules, {
            "telegram": SimpleNamespace(Update=object),
            "telegram.ext": SimpleNamespace(
                Application=object, CommandHandler=object, MessageHandler=object,
                filters=SimpleNamespace(), ContextTypes=SimpleNamespace(DEFAULT_TYPE=object),
            ),
            "telegram_audio_branding": SimpleNamespace(
                resolve_audio_branding=lambda **_kwargs: ("Audio", "PecadosVIP"),
            ),
        }), patch.dict(os.environ, {"AUTOREPLY_BOT_TOKEN": ""}, clear=True):
            exec(compile(source.read_text(encoding="utf-8"), str(source), "exec"), self.bot.__dict__)

    def configure(self, *, enabled=True):
        return configure_policy(
            self.bot.CONVERSATION_POLICY_FILE,
            enabled=enabled,
            telegram_bot_ids=[7],
        )

    @staticmethod
    def update(message_id=1, *, chat_id=7, chat_type="private", text="bonjour", caption=None):
        return SimpleNamespace(
            effective_chat=SimpleNamespace(id=chat_id, type=chat_type),
            message=SimpleNamespace(
                message_id=message_id, text=text, caption=caption,
                reply_text=AsyncMock(), reply_audio=AsyncMock(), reply_video=AsyncMock(),
            ),
        )

    async def test_targets_have_separate_phase_language_and_dedupe_from_production(self):
        original = self.update()
        await self.bot.handle_message(original, None)
        production = deepcopy(self.bot.user_state[7])
        policy = self.configure()

        rehearsal = self.update(text="I need help")
        await self.bot.handle_message(rehearsal, None)
        rehearsal.message.reply_text.assert_awaited_once_with("en-step1")
        self.assertEqual(production, self.bot.user_state[7])
        self.assertEqual("en", self.bot.test_user_states[policy.revision][7]["lang"])

        duplicate = self.update(text="I need help")
        await self.bot.handle_message(duplicate, None)
        duplicate.message.reply_text.assert_not_awaited()
        second = self.update(2, text="I need help")
        await self.bot.handle_message(second, None)
        second.message.reply_text.assert_awaited_once_with("en-step2")

        outsider = self.update(chat_id=8)
        await self.bot.handle_message(outsider, None)
        outsider.message.reply_text.assert_awaited_once_with("fr-step1")
        self.assertIn(8, self.bot.user_state)
        self.assertNotIn(8, self.bot.test_user_states[policy.revision])

        self.configure(enabled=False)
        resumed = self.update(3, text="ok")
        await self.bot.handle_message(resumed, None)
        resumed.message.reply_text.assert_awaited_once_with("fr-step2")

    async def test_start_only_resets_selected_scope_and_is_deduplicated_in_test(self):
        await self.bot.handle_message(self.update(), None)
        production = deepcopy(self.bot.user_state[7])
        policy = self.configure()
        await self.bot.handle_message(self.update(2), None)
        command = self.update(3, text="/start")
        await self.bot.start(command, None)
        self.assertNotIn(7, self.bot.test_user_states[policy.revision])
        self.assertEqual(production, self.bot.user_state[7])
        next_message = self.update(4)
        await self.bot.handle_message(next_message, None)
        next_message.message.reply_text.assert_awaited_once_with("fr-step1")
        await self.bot.start(command, None)
        self.assertIn(7, self.bot.test_user_states[policy.revision])

    async def test_new_generation_starts_fresh_phase_and_duplicate_history(self):
        old_policy = self.configure()
        await self.bot.handle_message(self.update(), None)
        policy = self.configure()
        self.assertNotEqual(old_policy.revision, policy.revision)
        fresh = self.update()
        await self.bot.handle_message(fresh, None)
        fresh.message.reply_text.assert_awaited_once_with("fr-step1")
        self.assertEqual({}, self.bot.user_state)

    async def test_italian_rehearsal_keeps_its_language_separate_from_production(self):
        policy = self.configure()
        update = self.update(text="Buongiorno, quanto costa?")
        await self.bot.handle_message(update, None)
        update.message.reply_text.assert_awaited_once_with("it-step1")
        self.assertEqual("it", self.bot.test_user_states[policy.revision][7]["lang"])
        self.assertEqual({}, self.bot.user_state)

    async def test_groups_keep_production_behavior_and_cannot_enter_test(self):
        policy = self.configure()
        group = self.update(chat_id=-700, chat_type="group")
        await self.bot.handle_message(group, None)
        group.message.reply_text.assert_awaited_once_with("fr-step1")
        self.assertIn(-700, self.bot.user_state)
        self.assertNotIn(policy.revision, self.bot.test_user_states)

    async def test_private_type_required_even_when_id_matches_target(self):
        self.configure()
        unknown = self.update(chat_type=None)
        await self.bot.handle_message(unknown, None)
        unknown.message.reply_text.assert_not_awaited()
        self.assertEqual({}, self.bot.user_state)
        self.assertEqual({}, self.bot.test_user_states)

    async def test_corrupt_policy_blocks_content_media_and_start_without_mutation(self):
        await self.bot.handle_message(self.update(), None)
        production = deepcopy(self.bot.user_state)
        self.bot.CONVERSATION_POLICY_FILE.write_text("{broken", encoding="utf-8")
        for handler in (self.bot.start, self.bot.handle_message, self.bot.handle_call):
            update = self.update(2)
            await handler(update, None)
            update.message.reply_text.assert_not_awaited()
            update.message.reply_audio.assert_not_awaited()
        self.assertEqual(production, self.bot.user_state)
        self.assertEqual({}, self.bot.test_user_states)

    async def test_new_generation_during_text_stops_audio_and_restarts_next_event(self):
        for handler in (self.bot.handle_message, self.bot.handle_call):
            self.configure()
            update = self.update()

            async def renew_after_text(_text):
                self.configure()

            update.message.reply_text.side_effect = renew_after_text
            await handler(update, None)
            update.message.reply_text.assert_awaited_once()
            update.message.reply_audio.assert_not_awaited()
            fresh = self.update()
            await self.bot.handle_message(fresh, None)
            fresh.message.reply_text.assert_awaited_once_with("fr-step1")
            fresh.message.reply_audio.assert_awaited_once()
        self.assertEqual({}, self.bot.user_state)

    async def test_revocation_after_text_stops_audio_for_content_and_voice(self):
        for handler in (self.bot.handle_message, self.bot.handle_call):
            self.configure()
            update = self.update()

            async def revoke_after_text(_text):
                self.configure(enabled=False)

            update.message.reply_text.side_effect = revoke_after_text
            await handler(update, None)
            update.message.reply_text.assert_awaited_once()
            update.message.reply_audio.assert_not_awaited()
        self.assertEqual({}, self.bot.user_state)

    async def test_revocation_after_audio_stops_video_for_content_and_voice(self):
        self.bot.load_messages_fresh = Mock()
        for language in self.bot.MESSAGES.values():
            text, audio, loop, *_ = language["steps"][0]
            language["steps"][0] = (text, audio, loop, "video.mp4")
            language["call"]["video"] = "video.mp4"

        for handler in (self.bot.handle_message, self.bot.handle_call):
            self.configure()
            update = self.update()

            async def revoke_after_audio(**_kwargs):
                self.configure(enabled=False)

            update.message.reply_audio.side_effect = revoke_after_audio
            await handler(update, None)
            update.message.reply_audio.assert_awaited_once()
            update.message.reply_video.assert_not_awaited()
        self.assertEqual({}, self.bot.user_state)

if __name__ == "__main__":
    unittest.main()
