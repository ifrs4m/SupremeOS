"""Unit tests for the /clone BotFather wizard + username planning helpers."""
import unittest

from bot_creator import (_flood_seconds, _is_name_prompt,
                         _is_username_prompt, build_bot_usernames,
                         confirm_phrase, display_name_for, normalize_username)
import management_bot as mb


class UsernamePlanningTests(unittest.TestCase):
    def test_normalize_lowercase_and_strip_at(self):
        self.assertEqual(normalize_username("@ABCBot"), "abcbot")
        self.assertEqual(normalize_username("  Sam  Help  "), "sam_helpbot")

    def test_normalize_invalid_chars_become_underscore(self):
        self.assertEqual(normalize_username("My Food Bot"), "my_food_bot")
        self.assertEqual(normalize_username("hello.world!"),
                         "hello_worldbot")

    def test_normalize_adds_bot_suffix_and_leading_letter(self):
        self.assertEqual(normalize_username("sammmyhelp"), "sammmyhelpbot")
        self.assertEqual(normalize_username("1234"), "b1234bot")

    def test_normalize_truncates_but_keeps_bot(self):
        raw = "a" * 40
        out = normalize_username(raw)
        self.assertLessEqual(len(out), 32)
        self.assertTrue(out.endswith("bot"))

    def test_build_numbers_style_first_no_suffix(self):
        got = build_bot_usernames("sammmyhelp", 3, "numbers")
        self.assertEqual(got, ["sammmyhelpbot", "sammmyhelp1bot",
                               "sammmyhelp2bot"])

    def test_build_letters_style(self):
        got = build_bot_usernames("sammmyhelp", 3, "letters")
        self.assertEqual(got, ["sammmyhelpbot", "sammmyhelpabot",
                               "sammmyhelpbbot"])

    def test_build_repeat_letter_style(self):
        got = build_bot_usernames("sammmyhelp", 3, "repeat", "x")
        self.assertEqual(got, ["sammmyhelpbot", "sammmyhelpxbot",
                               "sammmyhelpxxbot"])

    def test_build_handles_base_that_ends_with_bot(self):
        got = build_bot_usernames("sammmyhelpbot", 3, "numbers")
        self.assertEqual(got, ["sammmyhelpbot", "sammmyhelp1bot",
                               "sammmyhelp2bot"])

    def test_display_name(self):
        self.assertEqual(display_name_for("sammmyhelp", 0, 3),
                         "Sammmyhelp #1")
        self.assertEqual(display_name_for("sammmyhelp", 1, 1),
                         "Sammmyhelp")


class WizardStepTests(unittest.TestCase):
    def _st(self, **over):
        base = {"mode": None, "base": None, "count": 0, "style": None,
                "letter": None, "custom": [], "step": "base"}
        base.update(over)
        return base

    def _getter(self):
        class M:
            pass
        m = M.__new__(mb.ManagementBot)
        return m._create_step

    def test_base_flow_numbers(self):
        step = self._getter()
        st = self._st()
        step(st, "sammmyhelp", "sammmyhelp")
        self.assertEqual((st["mode"], st["base"], st["step"]),
                         ("base", "sammmyhelpbot", "count"))
        step(st, "3", "3")
        self.assertEqual(st["count"], 3)
        self.assertEqual(st["step"], "name")
        step(st, "help", "My Help Bot")
        self.assertEqual((st["name"], st["step"]), ("My Help Bot", "style"))
        step(st, "2", "2")   # letters
        self.assertEqual((st["style"], st["step"]), ("letters", "ready"))

    def test_base_flow_repeat_letter(self):
        step = self._getter()
        st = self._st()
        step(st, "help", "help")
        step(st, "2", "2")
        step(st, "my bot", "My Bot")
        step(st, "3", "3")   # repeat style
        self.assertEqual(st["step"], "letter")
        step(st, "zzz", "zzz")
        self.assertEqual(st["letter"], "z")
        self.assertEqual(st["step"], "ready")

    def test_custom_flow_collects_all_usernames(self):
        step = self._getter()
        st = self._st(step="base")
        step(st, "custom", "custom")
        self.assertEqual((st["mode"], st["step"]), ("custom", "count"))
        step(st, "2", "2")
        self.assertEqual(st["step"], "name")
        step(st, "bot", "Bot Box")
        self.assertEqual((st["name"], st["step"]), ("Bot Box", "custom"))
        step(st, "my first bot", "My First Bot")
        self.assertEqual(st["step"], "custom")
        self.assertEqual(st["custom"], ["my_first_bot"])
        step(st, "second one", "Second One")
        self.assertEqual(st["step"], "ready")
        self.assertEqual(st["custom"], ["my_first_bot", "second_onebot"])

    def test_count_bounds(self):
        step = self._getter()
        st = self._st(mode="base", step="count")
        out = step(st, "0", "0")
        self.assertIn("1", out)
        out = step(st, "abc", "abc")
        self.assertIn("number", out)


class BotFatherPromptTests(unittest.TestCase):
    def test_flood_seconds(self):
        self.assertEqual(
            _flood_seconds("Sorry, too many attempts. Please try again "
                           "in 275 seconds."), 275)
        self.assertIsNone(_flood_seconds("Done! Congratulations on your "
                                         "new bot."))

    def test_name_prompt(self):
        self.assertTrue(_is_name_prompt(
            "Alright, a new bot. How are we going to call it? Please choose "
            "a name for your bot."))
        self.assertFalse(_is_name_prompt(
            "I can help you create and manage Telegram bots."))

    def test_username_prompt(self):
        self.assertTrue(_is_username_prompt(
            "Good. Now let's choose a username for your bot. It must end "
            "in `bot`."))
        self.assertFalse(_is_username_prompt(
            "Alright, a new bot. How are we going to call it?"))


class ConfirmPhraseTests(unittest.TestCase):
    def test_double_quoted(self):
        self.assertEqual(
            confirm_phrase('Send "Yes, delete it." to confirm'),
            "Yes, delete it.")

    def test_single_quoted(self):
        self.assertEqual(
            confirm_phrase("Reply 'Yes, I am absolutely sure' to proceed"),
            "Yes, I am absolutely sure")

    def test_fallback(self):
        self.assertEqual(confirm_phrase("totally unrelated text"),
                         "Yes, I am totally sure.")

    def test_totally_sure_extracted(self):
        self.assertEqual(
            confirm_phrase("Are you sure? Please send "
                           "'Yes, I am totally sure.' to confirm"),
            "Yes, I am totally sure.")


class DeleteKeyboardTests(unittest.TestCase):
    def _bot(self):
        class M:
            pass
        m = M.__new__(mb.ManagementBot)

        class FakeHost:
            def tenant_bot_list(self, owner):
                return [{"id": 11, "username": "foo_bot", "running": True},
                        {"id": 12, "username": None, "running": False}]
        m.host = FakeHost()
        return m

    def test_pick_kb_lists_bots(self):
        kb = self._bot()._botdel_pick_kb(123)
        flat = [(row[0].text, row[0].callback_data)
                for row in kb.inline_keyboard]
        self.assertIn(("🗑 @foo_bot", "botdel:foo_bot"), flat)
        self.assertIn(("🗑 id 12", "botdel:12"), flat)
        self.assertIn(("❌ Cancel", "botdel:cancel"), flat)

    def test_pick_kb_none_when_no_bots(self):
        class M:
            pass
        m = M.__new__(mb.ManagementBot)

        class FakeHost:
            def tenant_bot_list(self, owner):
                return []
        m.host = FakeHost()
        self.assertIsNone(m._botdel_pick_kb(123))


if __name__ == "__main__":
    unittest.main()