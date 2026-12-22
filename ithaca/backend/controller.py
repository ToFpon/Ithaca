"""Le lecteur et sa file ensemble (boucle GLib, sans GTK : testable seul).

Événements envoyés aux écouteurs : song (morceau courant changé), state (lecture / pause),
position, queue (contenu ou ordre de la file), modes (aléatoire, répétition), error, cover (logo
d'une webradio arrivé : song en argument), seeked (saut : position en secondes).
"""

from __future__ import annotations

from typing import Callable, Optional

from gi.repository import GLib

from .logos import cached, fetcher
from .player import Player
from .playqueue import REPEAT_MODES, PlayQueue, load_saved, restore
from .song import Song, load_paths
from ..settings import settings

RESTART_AFTER = 3.0          # « Précédent » après 3 s : retour au début du morceau
SAVE_EVERY_MS = 5000


class Controller:
    def __init__(self, queue_file: str = ""):
        self.queue = PlayQueue()
        # mode inconnu (réglage retouché à la main) : comme par défaut — sinon la file s'arrêtait sans raison
        self.queue.repeat = settings["repeat"] if settings["repeat"] in REPEAT_MODES else "consecutive"
        self.queue.shuffled = bool(settings["shuffle"])
        self.queue.connect(self._on_queue)
        self.player = Player()
        self.player.set_volume(settings["volume"], settings["muted"])
        self.player.set_replaygain(settings["replaygain"])
        self._apply_equalizer()
        self.player.on_state = lambda playing: self._emit("state")
        self.player.on_position = self._on_position
        self.player.on_song_started = self._on_song_started
        self.player.on_ended = self._on_ended
        self.player.on_error = self._on_error
        self.player.on_stream_title = lambda song: self._emit("song")
        self.player.on_stream_site = self._on_stream_site
        self.queue_file = queue_file
        self.loading = 0
        self._errors = 0
        self._touched = False        # file vide au démarrage : celle d'avant reste à restaurer (save)
        self._listeners: list[Callable] = []
        self._save_timer = 0
        self._autosave = GLib.timeout_add(SAVE_EVERY_MS, self._periodic_save)
        settings.connect(self._on_setting)

    # -- écouteurs --------------------------------------------------------------------------
    def connect(self, cb: Callable):
        self._listeners.append(cb)

    def disconnect(self, cb):
        if cb in self._listeners:
            self._listeners.remove(cb)

    def _emit(self, event: str, *args):
        for cb in list(self._listeners):
            cb(event, *args)

    @property
    def song(self) -> Optional[Song]:
        return self.queue.current

    @property
    def playing(self) -> bool:
        return self.player.playing

    # -- ajout ------------------------------------------------------------------------------
    def add_paths(self, paths: list[str], play: bool = False, on_done: Optional[Callable] = None,
                  enqueue: bool = False):
        """Ajoute fichiers et dossiers (lus dans un fil). play : lancer le premier morceau ajouté.
        enqueue (`ithaca --enqueue`, « Ajouter à la file d'Ithaca » d'Odysseus, demande de Tof) : au bout de la file
        sans couper ce qui joue ; lecteur arrêté ou en pause → la lecture démarre sur le premier morceau ajouté."""
        state = {"first": None}
        self.loading += 1
        self._emit("loading")

        def got(songs):
            new = self.queue.add(songs)
            for s in new:
                self._want_logo(s)
            if state["first"] is not None or not songs:
                return
            # déjà dans la file : c'est lui qu'on joue (avant, l'ouvrir ne faisait rien)
            first = new[0] if enqueue and new else next(
                (s for s in self.queue.original if s.path == songs[0].path), None)
            state["first"] = first
            start = play or (enqueue and not self.player.playing)
            if start and first is self.queue.current and self.player.song is first:
                self.play()                                    # déjà le morceau en cours : pas de retour au début
            elif first is not None and (start or (new and self.queue.current is None
                                                  and not self.player.playing)):
                self.play_song(first, play=start)

        def done(read, skipped):
            self.loading -= 1
            self._emit("loading")
            self.save_soon()
            if on_done:
                on_done(read, skipped)
        load_paths(paths, got, done)

    def restore_saved(self, on_done: Optional[Callable] = None) -> bool:
        """Remet la file enregistrée, sur le morceau et à la position où on l'avait laissée (en pause)."""
        data = load_saved(self.queue_file) if self.queue_file else load_saved()
        if data is None:
            return False
        read: list[Song] = []
        self.loading += 1
        self._emit("loading")

        def got(songs):
            read.extend(songs)

        def done(_n, _skipped):
            self.loading -= 1
            for song in read:                       # nom, logo et site des webradios, retenus avec la file
                if not song.stream:
                    continue
                for key, attr in (("titles", "title"), ("logos", "logo"), ("sites", "site")):
                    value = (data.get(key) or {}).get(song.path)
                    if isinstance(value, str) and value:
                        setattr(song, attr, value)
                song.cover = song.cover or cached(song.logo) or cached(song.site)
            if len(self.queue):                    # morceaux ouverts entre-temps : gardés, la file s'y ajoute
                self.queue.add(read)
                self._emit("loading")
                if on_done:
                    on_done()
                return
            restore(self.queue, data, read)
            for song in read:
                self._want_logo(song)
            settings["shuffle"] = self.queue.shuffled
            settings["repeat"] = self.queue.repeat
            if self.queue.current is not None:
                saved = data.get("position")
                # queue.json retouché : une position qui n'est pas un nombre ne doit pas bloquer la reprise
                position = float(saved) if isinstance(saved, (int, float)) and not self.queue.current.stream \
                    else 0.0
                self.player.load(self.queue.current, play=False, position=position)
                self._prepare_next()
            self._emit("loading")
            if on_done:
                on_done()
        load_paths(data["songs"], got, done)
        return True

    # -- commandes --------------------------------------------------------------------------
    def play_song(self, song: Song, play: bool = True):
        if song not in self.queue.items:
            return
        self.queue.set_current(self.queue.items.index(song))
        self.player.load(song, play=play)
        self._prepare_next()

    def play_index(self, index: int):
        if 0 <= index < len(self.queue):
            self.play_song(self.queue.items[index])

    def toggle(self):
        if self.player.song is None:
            if self.queue.current is not None:
                self.play_song(self.queue.current)
            elif len(self.queue):
                self.play_index(0)
            return
        self.player.toggle()

    def play(self):
        if not self.player.playing:
            self.toggle()

    def pause(self):
        if self.player.playing:
            self.player.pause()

    def next(self):
        i = self.queue.next_index()
        if self.queue.repeat == "one" and len(self.queue) > 1:       # « Suivant » change de morceau
            i = (self.queue.pos + 1) % len(self.queue)
        if i is not None:
            self.play_song(self.queue.items[i], play=self.player.playing or self.player.song is None)

    def previous(self):
        # une radio n'a pas de début : après 3 s, « Précédent » n'en sortait plus jamais
        if self.player.position() > RESTART_AFTER and not (self.player.song and self.player.song.stream):
            self.seek(0)
            return
        i = self.queue.previous_index()
        if i is not None:
            self.play_song(self.queue.items[i], play=self.player.playing or self.player.song is None)

    def seek(self, seconds: float):
        """Tout saut (forme d'onde, Maj+← / →, « Précédent » qui revient au début, MPRIS) : événement
        « seeked » → MPRIS annonce Seeked ; avant, seuls les sauts demandés par MPRIS l'étaient et le
        panneau de GNOME gardait une position fausse (audit)."""
        if self.player.song is None or self.player.song.stream:      # direct : rien où aller
            return
        seconds = max(0.0, seconds)
        self.player.seek(seconds)
        self._emit("seeked", seconds)

    def remove(self, songs: list[Song]):
        was_current = self.queue.current
        self.queue.remove(songs)
        if was_current is not None and was_current in songs:
            if self.queue.current is not None:
                self.player.load(self.queue.current, play=self.player.playing)
                self._prepare_next()               # load l'oublie : la musique s'arrêtait à la fin du morceau
            else:
                self.player.stop()
        self.save_soon()

    def move(self, song: Song, index: int):
        """Déplace un morceau dans la file (glisser dans la liste) ; le suivant est recalculé."""
        if song in self.queue.items:
            self.queue.move(song, index)

    def clear(self):
        self.player.stop()
        self.queue.clear()
        self.save_soon()

    def set_shuffled(self, value: bool):
        self.queue.set_shuffled(value)
        settings["shuffle"] = value

    def cycle_repeat(self) -> str:
        mode = self.queue.cycle_repeat()
        settings["repeat"] = mode
        return mode

    def set_volume(self, cubic: float):
        """0..max_volume() (1,5 avec « Volume maximal » à 150 %)."""
        settings["volume"] = round(max(0.0, min(self.max_volume(), cubic)), 3)

    @staticmethod
    def max_volume() -> float:
        return 1.5 if settings["volume_max"] == 150 else 1.0

    def change_volume(self, percent: float):
        """Molette, menu de l'icône : ± percent % (le son revient s'il était coupé)."""
        self.set_muted(False)
        self.set_volume(settings["volume"] + percent / 100)

    def set_muted(self, muted: bool):
        settings["muted"] = muted

    # -- réactions --------------------------------------------------------------------------
    def _on_setting(self, key, value):
        if key == "volume_max" and settings["volume"] > self.max_volume():
            settings["volume"] = self.max_volume()        # 150 → 100 % : le son redescend à 100 %
        if key in ("volume", "muted", "volume_max"):
            self.player.set_volume(settings["volume"], settings["muted"])
            self._emit("volume")
        elif key == "replaygain":
            self.player.set_replaygain(value)
        elif key in ("eq_bands", "features"):
            self._apply_equalizer()

    def _apply_equalizer(self):
        """Égaliseur coupé (fonctionnalité « equalizer ») : gains à 0 ; sinon ceux du réglage."""
        from .. import features
        self.player.set_equalizer(settings["eq_bands"] if features.enabled("equalizer") else [])

    def _on_queue(self, what: str):
        if what == "items":
            self._touched = self._touched or len(self.queue) > 0
            self._emit("queue")
            self._prepare_next()
            self.save_soon()
        elif what == "current":
            self._emit("song")
        elif what == "modes":
            self._prepare_next()
            self._emit("modes")

    # -- logos des webradios ------------------------------------------------------------------
    def _want_logo(self, song: Song):
        """Webradio sans logo : celui de la liste, à défaut (ou s'il est introuvable) l'icône du site."""
        if not song.stream or song.cover:
            return
        if song.logo:
            fetcher.request("logo", song.logo, lambda path: self._got_logo(song, path),
                            lambda: self._want_site_icon(song))
        else:
            self._want_site_icon(song)

    def _want_site_icon(self, song: Song):
        if song.site and not song.cover:
            fetcher.request("site", song.site, lambda path: self._got_logo(song, path))

    def _got_logo(self, song: Song, path: str):
        if song.cover == path or song not in self.queue.original:
            return
        song.cover = path
        self._emit("cover", song)

    def _on_stream_site(self, song: Song, site: str):
        """Le flux annonce le site de la station (« icy-url ») : retenu, et son icône sert de logo."""
        song.site = site
        self.save_soon()
        if not song.cover and (not song.logo or not fetcher.busy("logo", song.logo)):
            self._want_site_icon(song)

    def _prepare_next(self):
        """Morceau suivant donné d'avance au lecteur, pour l'enchaîner sans blanc."""
        i = self.queue.next_index()
        self.player.next_song = self.queue.items[i] if i is not None and self.queue.current else None

    def _on_position(self, pos: float):
        if pos > 0 and self.player.playing and self.player.ready:
            self._errors = 0                       # un morceau joue pour de bon
        self._emit("position", pos)

    def _on_song_started(self, song: Song):
        i = self.queue.next_index()
        expected = self.queue.items[i] if i is not None and self.queue.current else None
        if song is not expected:
            # file changée dans les dernières secondes (suivant retiré, déplacé, répétition) alors que
            # l'ancien suivant était déjà donné à GStreamer
            if expected is not None:
                self.play_song(expected)
            elif self.queue.current is not None:
                self.player.load(self.queue.current, play=False)
                self._on_ended()
            else:
                self.player.stop()
            return
        if song in self.queue.items:
            self.queue.set_current(self.queue.items.index(song))
        self._prepare_next()

    def _on_ended(self):
        """Fin de la file (aucun suivant) : arrêt, retour au début du dernier morceau."""
        i = self.queue.next_index()
        if i is not None and self.queue.current is not None:
            self.play_song(self.queue.items[i])          # suivant ajouté dans les toutes dernières secondes
            return
        self._emit("position", 0.0)
        self._emit("ended")

    def _on_error(self, song: Optional[Song], message: str):
        self._emit("error", song, message)
        self._errors += 1
        if self._errors > len(self.queue):         # tout est illisible : on s'arrête
            return
        if song is not None and song in self.queue.items:
            self.queue.set_current(self.queue.items.index(song))
        i = self.queue.next_index()
        if i is not None and self.queue.items[i] is not song:
            self.play_song(self.queue.items[i])

    # -- enregistrement ---------------------------------------------------------------------
    def save(self):
        if self._save_timer:
            GLib.source_remove(self._save_timer)
            self._save_timer = 0
        if not self._touched:
            return                       # rien ouvert : fermer aussitôt effaçait la file à restaurer
        args = (self.player.position(),) + ((self.queue_file,) if self.queue_file else ())
        self.queue.save(*args)

    def save_soon(self):
        if not self._save_timer:
            self._save_timer = GLib.timeout_add(700, self._save_timeout)

    def _save_timeout(self):
        self._save_timer = 0
        self.save()
        return False

    def _periodic_save(self):
        if self.player.playing:
            self.save()
        return True

    def shutdown(self):
        self.save()
        if self._autosave:
            GLib.source_remove(self._autosave)
            self._autosave = 0
        settings.disconnect(self._on_setting)
        self.player.shutdown()
