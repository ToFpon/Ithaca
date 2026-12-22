"""Chasse aux défauts de décembre 2026 : chaque test échoue sur la version 1.5.0."""

import json
import os
import shutil
import tempfile
import time
import unittest

import test_backend as tb                     # dossiers XDG jetables, sortie son factice
from test_backend import wait
import media

from gi.repository import GLib
from ithaca.backend import logos, playlists, playqueue, song as song_mod
from ithaca.backend.controller import Controller
from ithaca.backend.playqueue import PlayQueue, load_saved
from ithaca.backend.song import Song
from ithaca.settings import Settings, settings

LIB = {}


def setUpModule():
    os.makedirs(tb.TMP, exist_ok=True)
    LIB.update(media.library(tempfile.mkdtemp(dir=tb.TMP)))


def tearDownModule():
    shutil.rmtree(tb.TMP, ignore_errors=True)


def bad_name(folder, name, source):
    path = os.fsdecode(os.path.join(os.fsencode(folder), name))
    shutil.copy(source, path)
    return path


class HuntPlayerTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(dir=tb.TMP)
        self.qfile = os.path.join(self.dir, "queue.json")
        settings.data.update({"repeat": "consecutive", "shuffle": False})
        self.c = Controller(self.qfile)

    def tearDown(self):
        self.c.shutdown()

    def add(self, paths, c=None, **kw):
        done = []
        (c or self.c).add_paths(paths, on_done=lambda r, s: done.append((r, s)), **kw)
        self.assertTrue(wait(lambda: done, 10))
        return done[0]

    def test_remove_current_keeps_playing(self):
        self.add([LIB["a1"], LIB["a2"], LIB["b1"]], play=True)
        self.c.remove([self.c.song])
        self.assertEqual(self.c.song.path, LIB["a2"])
        self.assertTrue(wait(lambda: self.c.song.path == LIB["b1"], 6), "le suivant s'enchaîne")

    def test_open_song_already_in_queue(self):
        self.add([LIB["a1"], LIB["a2"], LIB["b1"]], play=True)
        self.add([LIB["b1"]], play=True)
        self.assertEqual(self.c.song.path, LIB["b1"])
        self.c.pause()
        self.add([LIB["a2"]], enqueue=True)
        self.assertEqual(self.c.song.path, LIB["a2"])
        self.assertTrue(self.c.playing)

    def test_close_without_restoring_keeps_queue(self):
        self.add([LIB["a1"], LIB["a2"]])
        self.c.save()
        other = Controller(self.qfile)
        other.shutdown()
        self.assertEqual(len(load_saved(self.qfile)["songs"]), 2)
        self.c.clear()
        self.c.save()
        self.assertIsNone(load_saved(self.qfile), "vidée exprès : rien à restaurer")

    def test_open_while_restoring(self):
        self.add([LIB["a1"], LIB["a2"]])
        self.c.save()
        other = Controller(self.qfile)
        try:
            other.queue.add([Song(LIB["b1"])])
            done = []
            other.restore_saved(lambda: done.append(1))
            self.assertTrue(wait(lambda: done, 10))
            self.assertEqual({s.path for s in other.queue.items}, {LIB["a1"], LIB["a2"], LIB["b1"]})
        finally:
            other.shutdown()

    def test_seek_while_opening(self):
        self.add([LIB["a1"]], play=True)
        self.c.play_song(self.c.song)
        self.c.seek(1.2)
        self.assertAlmostEqual(self.c.player.position(), 1.2, delta=0.1)
        wait(lambda: False, 0.4)
        self.assertGreater(self.c.player.position(), 1.2)

    def pending(self):
        """Suivant déjà donné à GStreamer (dernières secondes du morceau)."""
        self.add([LIB["a1"], LIB["a2"], LIB["b1"]], play=True)
        self.assertTrue(wait(lambda: self.c.player._pending is not None, 6))
        self.assertEqual(self.c.song.path, LIB["a1"])

    def test_seek_back_near_the_end(self):
        self.pending()
        self.c.seek(0.2)
        wait(lambda: False, 0.6)
        self.assertEqual(self.c.song.path, LIB["a1"])
        self.assertAlmostEqual(self.c.player.position(), 0.8, delta=0.4)
        self.assertTrue(wait(lambda: self.c.song.path == LIB["a2"], 5), "puis le suivant")

    def test_next_removed_near_the_end(self):
        self.pending()
        started = []
        self.c.connect(lambda ev, *a: ev == "song" and started.append(self.c.player.song.path))
        self.c.remove([s for s in self.c.queue.items if s.path == LIB["a2"]])
        self.assertTrue(wait(lambda: self.c.player.song.path != LIB["a1"], 5))
        wait(lambda: False, 0.1)
        self.assertEqual(self.c.player.song.path, LIB["b1"], "le morceau retiré ne joue pas")
        self.assertEqual(self.c.song.path, LIB["b1"])

    def test_next_taken_back_before_stopping(self):
        """Suivant encore disponible pendant l'arrêt de playbin : les deux fils s'attendaient (figé, 1 fois sur 80)."""
        self.add([LIB["a1"], LIB["a2"]], play=True)
        self.assertIsNotNone(self.c.player.next_song)
        player, playbin, seen = self.c.player, self.c.player.playbin, []

        class Spy:
            def __getattr__(self, name):
                return getattr(playbin, name)

            def set_state(self, state):
                if state == playbin.get_state(0)[1].NULL:
                    seen.append(player.next_song)
                return playbin.set_state(state)
        player.playbin = Spy()
        try:
            self.c.next()
        finally:
            player.playbin = playbin
        self.assertEqual(seen, [None])

    def test_previous_leaves_a_radio(self):
        self.c.queue.add([Song("http://a.example/1"), Song("http://b.example/2")])
        self.c.queue.set_current(1)
        self.c.player.song = self.c.song
        self.c.player.position = lambda: 500.0
        self.c.player.load = lambda *a, **k: None
        self.c.previous()
        self.assertEqual(self.c.song.path, "http://a.example/1")

    def test_folder_with_old_file_name(self):
        folder = tempfile.mkdtemp(dir=self.dir)
        bad_name(folder, b"caf\xe9.flac", LIB["b1"])
        shutil.copy(LIB["b1"], folder)
        self.assertEqual(self.add([folder]), (2, 0))
        self.assertEqual(self.c.loading, 0)

    def test_old_file_name_in_mpris_and_tray(self):
        from ithaca.backend.mpris import Mpris
        from ithaca.backend.tray import Tray
        cover = bad_name(self.dir, b"pochett\xe9.png", LIB["a1"])
        self.c.queue.add([Song(bad_name(self.dir, b"\xe9.wav", LIB["bare"]), cover=cover)])
        self.c.queue.set_current(0)
        m = Mpris(self.c, None, None)._player_props()["Metadata"].unpack()
        self.assertEqual(m["xesam:title"], "\ufffd")
        self.assertTrue(m["mpris:artUrl"].endswith("%E9.png"))
        self.assertEqual(Tray(self.c, None, None)._tooltip().unpack()[3], "\ufffd")


class HuntFilesTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(dir=tb.TMP)

    def test_shuffled_order_survives_missing_file(self):
        paths = [os.path.join(self.dir, f"{i}.mp3") for i in range(6)]
        for p in paths:
            open(p, "w").close()
        q = PlayQueue()
        q.add([Song(p) for p in paths])
        q.set_shuffled(True)
        q.items = [q.original[i] for i in (4, 1, 5, 0, 3, 2)]
        f = os.path.join(self.dir, "q.json")
        q.save(path=f)
        os.unlink(paths[1])
        data = load_saved(f)
        r = PlayQueue()
        playqueue.restore(r, data, [Song(p) for p in data["songs"]])
        self.assertEqual([os.path.basename(s.path)[0] for s in r.items], list("45032"))

    def test_big_shuffled_queue_saves_fast(self):
        q = PlayQueue()
        q.add([Song(f"/x/{i}.mp3", title="t") for i in range(3000)])
        q.set_shuffled(True)
        start = time.monotonic()
        q.save(path=os.path.join(self.dir, "q.json"))
        self.assertLess(time.monotonic() - start, 0.5)
        with open(os.path.join(self.dir, "q.json")) as fh:
            self.assertEqual(sorted(json.load(fh)["order"]), list(range(3000)))

    def test_playlists_with_old_file_name(self):
        s = Song(bad_name(self.dir, b"caf\xe9.wav", LIB["bare"]))
        for ext in ("m3u", "xspf"):
            path = playlists.save([s], os.path.join(self.dir, "l." + ext))
            self.assertEqual([e.location for e in playlists.parse(path)], [s.path], ext)
            self.assertEqual(playlists.append([s, Song(LIB["a1"])], path), (1, 1), ext)
            self.assertEqual([e.location for e in playlists.parse(path)], [s.path, LIB["a1"]], ext)

    def test_line_break_and_control_characters(self):
        odd = os.path.join(self.dir, "un\ndeux.wav")
        shutil.copy(LIB["bare"], odd)
        for ext in ("m3u", "xspf"):
            path = playlists.save([Song(odd, title="x\x01y"), Song(LIB["a1"])], os.path.join(self.dir, "l." + ext))
            self.assertEqual([e.location for e in playlists.parse(path)], [odd, LIB["a1"]], ext)

    def test_playlist_through_symlink(self):
        real = os.path.join(self.dir, "vrai")
        os.mkdir(real)
        path = playlists.save([Song(LIB["a1"])], os.path.join(real, "l.m3u"))
        link = os.path.join(self.dir, "lien.m3u")
        os.symlink(path, link)
        playlists.append([Song(LIB["a2"])], link)
        self.assertTrue(os.path.islink(link))
        self.assertEqual([e.location for e in playlists.parse(path)], [LIB["a1"], LIB["a2"]])
        playlists.save([Song(LIB["b1"])], link)
        self.assertTrue(os.path.islink(link))
        self.assertEqual([e.location for e in playlists.parse(path)], [LIB["b1"]])

    def test_settings_with_old_file_name(self):
        path = os.path.join(self.dir, "settings.json")
        Settings(path)["previous_audio_apps"] = {"audio/mpeg": "\udce9.desktop"}
        self.assertEqual(Settings(path)["previous_audio_apps"], {"audio/mpeg": "\udce9.desktop"})


class HuntLogosTest(unittest.TestCase):
    def test_shared_logo_serves_both_radios(self):
        old, logos.fetch_logo = logos.fetch_logo, lambda url: (time.sleep(0.2), "/logo.png")[1]
        got = []
        try:
            for i in range(2):
                logos.fetcher.request("logo", "http://x.example/partage.png", lambda p, i=i: got.append(i))
            wait(lambda: len(got) == 2, 2)
        finally:
            logos.fetch_logo = old
        self.assertEqual(got, [0, 1])

    def test_site_without_scheme_found_in_cache(self):
        from gi.repository import GdkPixbuf
        pix = GdkPixbuf.Pixbuf.new(GdkPixbuf.Colorspace.RGB, False, 8, 64, 64)
        png = bytes(pix.save_to_bufferv("png", [], [])[1])
        old, logos._get = logos._get, lambda url: (png if url.endswith("ico") else b"", url)
        try:
            self.assertTrue(logos.fetch_site_icon("www.radio.example"))
        finally:
            logos._get = old
        self.assertTrue(logos.cached("www.radio.example"))


if __name__ == "__main__":
    unittest.main()
