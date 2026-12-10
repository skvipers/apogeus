"""Модуль «Музыка»: кнопки плейлистов, запуск только после «да», без секретов в журнале."""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from apogeus.app import App
from apogeus.modsystem.api import module_language
from test_folders import Scripted, quiet_home

SECRET_URL = "https://music.example/playlist/abc?token=SUPERSECRET"


class MusicTests(unittest.TestCase):
    def setUp(self):
        self._t = tempfile.TemporaryDirectory()
        self.root = Path(self._t.name)
        self.home = Path(quiet_home(self.root / "home"))
        self.mdir = self.home / "data" / "modules" / "music"
        self.mdir.mkdir(parents=True)

    def tearDown(self):
        self._t.cleanup()

    def config(self, **cfg):
        (self.mdir / "config.json").write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")

    def app(self, replies=("ok",)):
        self.provider = Scripted(replies)
        a = App(self.home, provider=self.provider, send=lambda t: None)
        a.assistant.render = False
        return a

    def test_no_playlists_explains_how_to_add(self):
        r = self.app().assistant.handle_full("/music")
        self.assertIn("/music add", r.text)
        self.assertEqual(r.buttons, [])

    def test_buttons_max_three_with_playlist_names_no_paths(self):
        self.config(default="Бодрая", playlists={"Спокойная": SECRET_URL, "Бодрая": "https://a.example/b",
                                                 "Джаз": "https://c.example/d", "Рок": "https://e.example/f"})
        r = self.app().assistant.handle_full("/music")
        labels = [b[0][0] for b in r.buttons]
        self.assertEqual(len(labels), 3)
        self.assertEqual(labels[0], "Включить: Бодрая")  # Preferred playlist first
        self.assertNotIn("http", r.text + "".join(labels))

    def test_query_picks_matching_playlist_first(self):
        self.config(default="Бодрая", playlists={"Бодрая": "https://a.example/b", "Спокойная": "https://c.example/d"})
        r = self.app().assistant.handle_full("/music что-нибудь спокойное")
        self.assertEqual(r.buttons[0][0][0], "Включить: Спокойная")

    def test_play_needs_yes_and_then_says_started_only(self):
        self.config(playlists={"Спокойная": SECRET_URL})
        a = self.app()
        with mock.patch("webbrowser.open", return_value=True) as op:
            r = a.assistant.handle_full("/music play Спокойная")
            self.assertIn("Нужно подтверждение", r.text)
            op.assert_not_called()  # Nothing launched before confirmation
            self.assertEqual(r.buttons[0][0][1][:8], "perm:yes")
            pid = r.text.split("[")[1].split("]")[0]
            self.assertEqual(a.assistant.handle(f"/yes {pid}"), "Запустил.")
            op.assert_called_once_with(SECRET_URL)

    def test_no_cancels(self):
        self.config(playlists={"Спокойная": SECRET_URL})
        a = self.app()
        with mock.patch("webbrowser.open", return_value=True) as op:
            pid = a.assistant.handle("/music play Спокойная").split("[")[1].split("]")[0]
            self.assertIn("Отменено", a.assistant.handle(f"/no {pid}"))
            op.assert_not_called()

    def test_journal_has_no_url_or_token(self):
        self.config(playlists={"Спокойная": SECRET_URL})
        a = self.app()
        with mock.patch("webbrowser.open", return_value=True):
            pid = a.assistant.handle("/music play Спокойная").split("[")[1].split("]")[0]
            a.assistant.handle(f"/yes {pid}")
        log = (self.mdir / "music.log").read_text(encoding="utf-8")
        self.assertIn("Спокойная", log)
        self.assertNotIn("SUPERSECRET", log)
        self.assertNotIn("http", log)

    def test_browser_failure_is_readable(self):
        self.config(playlists={"Спокойная": SECRET_URL})
        a = self.app()
        with mock.patch("webbrowser.open", return_value=False):
            pid = a.assistant.handle("/music play Спокойная").split("[")[1].split("]")[0]
            out = a.assistant.handle(f"/yes {pid}")
        self.assertTrue(out.startswith("Не запустил:"))
        self.assertNotIn("SUPERSECRET", out)

    def test_in_app_queue_uses_only_configured_audio_and_prioritizes_query(self):
        library = self.root / "library"
        library.mkdir()
        (library / "Calm.wav").write_bytes(b"wave")
        (library / "Jazz.mp3").write_bytes(b"mp3")
        (library / "private.txt").write_text("private")
        self.config(folders=[str(library)])
        app = self.app()
        card = app.assistant.handle_full("/music player jazz").cards[0]
        self.assertEqual(card["type"], "music_player")
        self.assertEqual([t["title"] for t in card["tracks"]], ["Jazz"])
        self.assertFalse(app.assistant.handle_full("/music player Bill Evans").cards[0]["tracks"])
        reply = app.assistant._finish("Ставлю джаз.\n@musicplayer Bill Evans")
        self.assertFalse(reply.cards)
        self.assertIn("нет совпадений", reply.text)
        self.assertNotIn(str(library), str(card))
        track = card["tracks"][0]["id"]
        self.assertEqual(app.registry.call_service("music.track", track), library / "Jazz.mp3")
        self.config(folders=[])
        self.assertIsNone(app.registry.call_service("music.track", track))

    def test_missing_local_track_requests_configured_spotify(self):
        self.config(spotify_client_id="b" * 32)
        card = self.app().assistant._finish("@musicplayer Bill Evans").cards[0]
        self.assertEqual(card["spotify_query"], "Bill Evans")
        self.assertEqual(card["tracks"], [])

    def test_guide_resolves_in_order_and_keeps_cues_out_of_text(self):
        library = self.root / "library"
        library.mkdir()
        for title in ("One", "Two"):
            (library / (title + ".wav")).touch()
        self.config(folders=[str(library)])
        app = self.app(["Вечер джаза.\n@musicguide Two | Слушай бас.\n@musicguide One |"])
        reply = app.assistant.handle_full("Познакомь меня с джазом")
        self.assertEqual(reply.text, "Вечер джаза.")
        card, = reply.cards
        self.assertEqual([t["title"] for t in card["tracks"]], ["Two", "One"])
        self.assertEqual([s["comment"] for s in card["guide"]], ["Слушай бас.", ""])

    def test_guide_can_resolve_the_whole_program_on_spotify(self):
        self.config(spotify_client_id="b" * 32)
        card = self.app().assistant._finish("@musicguide Artist - One | Hello\n@musicguide Artist - Two").cards[0]
        self.assertEqual(len(card["guide"]), 2)
        self.assertEqual(card["tracks"], [])

    def test_unknown_external_playlist(self):
        self.config(playlists={"Спокойная": SECRET_URL})
        self.assertIn("нет", self.app().assistant.handle("/music play Нету"))

    def test_bad_schemes_rejected(self):
        self.config(playlists={"a": "file:///C:/Windows/System32/calc.exe", "b": "javascript:alert(1)",
                               "c": "https://user:pass@x.example/p"})
        a = self.app()
        for n in "abc":
            out = a.assistant.handle(f"/music play {n}")
            self.assertIn("не настроен", out)
            self.assertNotIn("Нужно подтверждение", out)

    def test_exe_not_opened_as_playlist(self):
        exe = self.root / "evil.exe"
        exe.write_bytes(b"MZ")
        self.config(playlists={"x": str(exe)})
        a = self.app()
        pid = a.assistant.handle("/music play x").split("[")[1].split("]")[0]
        with mock.patch("subprocess.Popen") as po:
            out = a.assistant.handle(f"/yes {pid}")
        po.assert_not_called()
        self.assertIn("Не запустил", out)

    def test_local_player_runs_in_module_dir_with_clean_env(self):
        pl = self.root / "list.m3u"
        pl.write_text("#EXTM3U\n", encoding="utf-8")
        self.config(player=sys.executable, playlists={"Лок": str(pl)})
        a = self.app()
        pid = a.assistant.handle("/music play Лок").split("[")[1].split("]")[0]
        with mock.patch("subprocess.Popen") as po:
            po.return_value.wait.side_effect = __import__("subprocess").TimeoutExpired("p", 3)
            with mock.patch.dict("os.environ", {"TELEGRAM_TOKEN": "tg-secret", "PATH": "x"}):
                self.assertEqual(a.assistant.handle(f"/yes {pid}"), "Запустил.")
        args, kw = po.call_args
        self.assertEqual(args[0], [sys.executable, str(pl)])
        self.assertEqual(Path(kw["cwd"]), self.mdir)
        self.assertNotIn("TELEGRAM_TOKEN", kw["env"])

    def test_player_crash_reported(self):
        pl = self.root / "list.m3u"
        pl.write_text("x", encoding="utf-8")
        self.config(player=sys.executable, playlists={"Лок": str(pl)})
        a = self.app()
        pid = a.assistant.handle("/music play Лок").split("[")[1].split("]")[0]
        with mock.patch("subprocess.Popen") as po:
            po.return_value.wait.return_value = 1
            self.assertIn("закрылся с ошибкой", a.assistant.handle(f"/yes {pid}"))

    def test_add_playlist_needs_yes_and_saves(self):
        a = self.app()
        out = a.assistant.handle("/music add Джаз | https://j.example/p")
        self.assertIn("Нужно подтверждение", out)
        self.assertFalse((self.mdir / "config.json").exists())
        a.assistant.handle(f"/yes {out.split('[')[1].split(']')[0]}")
        cfg = json.loads((self.mdir / "config.json").read_text(encoding="utf-8"))
        self.assertEqual(cfg["playlists"], {"Джаз": "https://j.example/p"})
        self.assertEqual(cfg["default"], "Джаз")

    def test_add_rejects_bad_target(self):
        out = self.app().assistant.handle("/music add Х | javascript:alert(1)")
        self.assertIn("Не добавил", out)

    def test_model_offer_gets_readable_label_up_to_three(self):
        self.config(playlists={"Спокойная": SECRET_URL, "Бодрая": "https://a.example/b", "Джаз": "https://c.example/d",
                               "Рок": "https://e.example/f"})
        reply = ("Нашёл пару вариантов.\n@offer /music play Спокойная\n@offer /music play Бодрая\n"
                 "@offer /music play Джаз\n@offer /music play Рок")
        a = self.app([reply])
        r = a.assistant.handle_full("включи что-нибудь спокойное")
        self.assertNotIn("@offer", r.text)
        self.assertEqual([b[0][0] for b in r.buttons],
                         ["Включить: Спокойная", "Включить: Бодрая", "Включить: Джаз"])

    def test_context_only_for_music_requests(self):
        self.config(playlists={"Спокойная": SECRET_URL})
        a = self.app(["ok", "ok"])
        a.assistant.handle("включи музыку")
        a.assistant.handle("какая завтра погода")
        self.assertIn("/music play Спокойная", self.provider.calls[0][0] + self.provider.calls[0][1])
        self.assertNotIn("SUPERSECRET", self.provider.calls[0][0] + self.provider.calls[0][1])
        self.assertNotIn("@offer /music", self.provider.calls[1][0] + self.provider.calls[1][1])

    def test_en_music_commands_player_card_and_guide_localize_captions_only(self):
        library = self.root / "library"
        library.mkdir()
        (library / "Ночной джаз.mp3").write_bytes(b"mp3")
        (library / "Спокойная ночь.wav").write_bytes(b"wav")

        # 1. Empty playlists help in EN
        app = self.app()
        with module_language("en"):
            empty_reply = app.assistant.handle_full("/music")
            self.assertIn("No playlists yet.", empty_reply.text)
            self.assertIn("/music add Calm", empty_reply.text)

            # 2. Playlist buttons & offer labels preserve personal playlist name
            self.config(default="Спокойная", playlists={"Спокойная": SECRET_URL})
            btn_reply = app.assistant.handle_full("/music")
            self.assertEqual(btn_reply.text, "What would you like to play?")
            self.assertEqual(btn_reply.buttons[0][0][0], "Play: Спокойная")

            offer_app = self.app(["Here is a match.\n@offer /music play Спокойная"])
            offer_reply = offer_app.assistant.handle_full("play something calm")
            self.assertEqual(offer_reply.text, "Here is a match.")
            self.assertEqual(offer_reply.buttons[0][0][0], "Play: Спокойная")

            # 3. Play / add confirmation and execution captions in EN, personal names intact
            with mock.patch("webbrowser.open", return_value=True):
                ask = app.assistant.handle_full("/music play Спокойная")
                self.assertIn("play music: Спокойная", ask.text)
                pid = ask.text.split("[")[1].split("]")[0]
                self.assertEqual(app.assistant.handle(f"/yes {pid}"), "Started.")

            with mock.patch("webbrowser.open", return_value=False):
                ask_fail = app.assistant.handle_full("/music play Спокойная")
                pid_fail = ask_fail.text.split("[")[1].split("]")[0]
                self.assertEqual(
                    app.assistant.handle(f"/yes {pid_fail}"),
                    "Could not start: could not open link in browser.",
                )

            self.assertEqual(
                app.assistant.handle("/music play Нету"),
                "No such playlist. /music to list.",
            )
            self.assertIn("Example: /music add", app.assistant.handle("/music add"))
            self.assertIn(
                "Could not add: only http(s) links and file paths are supported.",
                app.assistant.handle("/music add Х | javascript:alert(1)"),
            )
            ask_add = app.assistant.handle("/music add Вечерний джаз | https://j.example/p")
            self.assertIn('save playlist "Вечерний джаз"', ask_add)
            pid_add = ask_add.split("[")[1].split("]")[0]
            self.assertEqual(
                app.assistant.handle(f"/yes {pid_add}"),
                'Playlist "Вечерний джаз" saved.',
            )

            # 4. player_card and @musicplayer captions in EN, personal track titles intact
            self.config(folders=[str(library)], spotify_client_id="b" * 32)
            local_reply = app.assistant.handle_full("/music player джаз")
            self.assertEqual(local_reply.text, "First track: Ночной джаз")
            self.assertEqual([t["title"] for t in local_reply.cards[0]["tracks"]], ["Ночной джаз"])

            spotify_reply = app.assistant.handle_full("/music player Bill Evans")
            self.assertEqual(spotify_reply.text, "Searching in connected Spotify.")
            self.assertEqual(spotify_reply.cards[0]["spotify_query"], "Bill Evans")

            self.config(folders=[])
            empty_card = app.assistant.handle_full("/music player")
            self.assertEqual(empty_card.text, "Select music on this device.")
            no_match = app.assistant.handle_full("/music player Bill Evans")
            self.assertEqual(no_match.text, "No matches in the library.")
            no_track = app.assistant._finish("@musicplayer")
            self.assertIn("No track selected to play.", no_track.text)

            # 5. @musicguide captions in EN, model-authored text & comments & track names intact
            self.config(folders=[str(library)])
            bad_count = app.assistant._finish("@musicguide Ночной джаз | Only one")
            self.assertIn("A music tour needs between 2 and 12 tracks.", bad_count.text)
            missing_guide = app.assistant._finish("@musicguide Ночной джаз | A\n@musicguide Unknown | B")
            self.assertIn("Not all tour tracks were found in the library.", missing_guide.text)

            guide_out = app.registry.directives["musicguide"].handler(
                ["Ночной джаз | Авторский рассказ.", "Спокойная ночь | Вторая история."]
            )
            self.assertEqual(str(guide_out), "Music tour")
            guide_reply = app.assistant._finish(
                "@musicguide Ночной джаз | Авторский рассказ.\n@musicguide Спокойная ночь | Вторая история."
            )
            self.assertEqual(
                [t["title"] for t in guide_reply.cards[0]["tracks"]],
                ["Ночной джаз", "Спокойная ночь"],
            )
            self.assertEqual(
                [s["comment"] for s in guide_reply.cards[0]["guide"]],
                ["Авторский рассказ.", "Вторая история."],
            )

            # Model-authored intro text is kept intact while guide card stays attached
            authored_app = self.app([
                "Late-night jazz session.\n@musicguide Ночной джаз | Listen to the bass.\n@musicguide Спокойная ночь |"
            ])
            authored_reply = authored_app.assistant.handle_full("включи музыку")
            self.assertEqual(authored_reply.text, "Late-night jazz session.")
            self.assertEqual(
                [t["title"] for t in authored_reply.cards[0]["tracks"]],
                ["Ночной джаз", "Спокойная ночь"],
            )

        # Back outside module_language("en"), defaults to RU
        self.assertEqual(app.assistant.handle_full("/music player джаз").text, "Первый трек: Ночной джаз")


if __name__ == "__main__":
    unittest.main()
