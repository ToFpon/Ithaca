"""Lecture avec GStreamer (playbin), dans la boucle GLib.

- Audio seulement : le drapeau vidéo de playbin est coupé (sinon une pochette intégrée à un MP3,
  vue comme un flux vidéo, ouvrait une fenêtre).
- Sans blanc entre deux morceaux : au signal « about-to-finish » (fil de GStreamer), l'adresse du
  suivant, préparée d'avance dans la boucle GLib, est donnée à playbin ; le changement effectif
  arrive par le message « stream-start ».
- ReplayGain : un élément « volume » en audio-filter, réglé par nous d'après les étiquettes du
  morceau (album, morceau ou rien), en direct, sans interrompre la lecture ; crête respectée.
- Égaliseur 10 bandes (equalizer-10bands) avant lui, dans le même audio-filter ; sa plus forte hausse
  est retirée du volume ReplayGain (jamais de saturation).
- Sortie : ITHACA_AUDIO_SINK (« fakesink sync=true » dans les tests), sinon celle du système.
"""

from __future__ import annotations

import math
import os
import threading
import time
from typing import Callable, Optional

import gi

gi.require_version("Gst", "1.0")
gi.require_version("GstAudio", "1.0")
from gi.repository import GLib, Gst, GstAudio  # noqa: E402

from .equalizer import BANDS as EQ_BANDS, clean as clean_bands, headroom as eq_headroom  # noqa: E402
from .song import Song  # noqa: E402

Gst.init(None)

PLAY_FLAG_AUDIO = 1 << 1
PLAY_FLAG_SOFT_VOLUME = 1 << 4
TICK_MS = 200
PREAMP_DB = 0.0
GIVEN_S = 0.1                # le temps que playbin prépare le morceau qu'on vient de lui donner
MAX_VOLUME = 1.5             # curseur cubique : 150 % au plus (« Volume maximal »)


def replaygain_factor(song: Optional[Song], mode: str) -> float:
    """Facteur de volume ReplayGain (1.0 : rien) ; repli album ↔ morceau quand l'un manque, et la
    crête n'est jamais dépassée (pas de saturation)."""
    if song is None or mode not in ("album", "track"):
        return 1.0
    if mode == "album":
        gain = song.album_gain if song.album_gain is not None else song.track_gain
        peak = song.album_peak if song.album_peak is not None else song.track_peak
    else:
        gain = song.track_gain if song.track_gain is not None else song.album_gain
        peak = song.track_peak if song.track_peak is not None else song.album_peak
    if gain is None:
        return 1.0
    factor = math.pow(10.0, (gain + PREAMP_DB) / 20.0)
    if peak and peak > 0:
        factor = min(factor, 1.0 / peak)
    return max(0.0, min(factor, 10.0))


class Player:
    """Callbacks (boucle GLib) : on_state(playing), on_position(secondes), on_song_started(song),
    on_ended() (fin de la file), on_error(song, message), on_need_next() → Song suivant ou None."""

    def __init__(self):
        self.playbin = Gst.ElementFactory.make("playbin", "ithaca-player")
        self.playbin.set_property("flags", PLAY_FLAG_AUDIO | PLAY_FLAG_SOFT_VOLUME)
        sink = os.environ.get("ITHACA_AUDIO_SINK")
        if sink:
            self.playbin.set_property("audio-sink", Gst.parse_bin_from_description(sink, True))
        # audio-filter : égaliseur 10 bandes (s'il est là : gst-plugins-good) puis volume ReplayGain
        try:
            self.filter = Gst.parse_bin_from_description(
                "audioconvert ! equalizer-10bands name=eq ! volume name=replaygain", True)
            self.eq = self.filter.get_by_name("eq")
            self.rg = self.filter.get_by_name("replaygain")
        except GLib.Error:
            self.filter = self.rg = Gst.ElementFactory.make("volume", "replaygain")
            self.eq = None
        self.playbin.set_property("audio-filter", self.filter)
        self.eq_gains = [0.0] * len(EQ_BANDS)
        bus = self.playbin.get_bus()
        bus.add_signal_watch()
        bus.connect("message", self._on_message)
        self.playbin.connect("about-to-finish", self._on_about_to_finish)
        self.song: Optional[Song] = None
        self.next_song: Optional[Song] = None       # préparé pour l'enchaînement sans blanc
        self._handover = threading.Lock()           # « suivant » : donné par GStreamer ou repris par _halt
        self._given = 0.0                           # quand il a été donné
        self._pending: Optional[Song] = None        # donné à playbin, pas encore commencé
        self.playing = False
        self.replaygain = "album"
        self._tick = 0
        self._seek_after_load: Optional[float] = None
        self.ready = False                          # fichier ouvert : avant, GStreamer refuse tout saut
        self.on_state: Callable[[bool], None] = lambda playing: None
        self.on_position: Callable[[float], None] = lambda pos: None
        self.on_song_started: Callable[[Song], None] = lambda song: None
        self.on_ended: Callable[[], None] = lambda: None
        self.on_error: Callable[[Optional[Song], str], None] = lambda song, msg: None
        self.on_stream_title: Callable[[Song], None] = lambda song: None
        self.on_stream_site: Callable[[Song, str], None] = lambda song, site: None

    def _halt(self):
        """Arrêt de playbin. À la fin d'un fichier, son fil prépare le morceau suivant qu'on lui donne ; arrêté au
        même instant, il attend un verrou que l'arrêt détient, et l'arrêt attend ce fil : Ithaca figé pour de bon
        (« Suivant » ou fermeture près de la fin, vu sous gdb). Le suivant est donc repris avant l'arrêt, et une
        préparation à peine commencée a le temps de finir."""
        with self._handover:
            self.next_song = None
            wait = self._given + GIVEN_S - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        self.playbin.set_state(Gst.State.NULL)

    # -- commandes ------------------------------------------------------------------------
    def load(self, song: Song, play: bool = True, position: float = 0.0):
        self._halt()
        self.ready = False
        self.song = song
        self._pending = None
        self.next_song = None
        self._apply_replaygain()
        self.playbin.set_property("uri", song.uri)
        self._seek_after_load = position if position > 0 else None
        self.playbin.set_state(Gst.State.PLAYING if play else Gst.State.PAUSED)
        self._set_playing(play)

    def play(self):
        if self.song is None:
            return
        self.playbin.set_state(Gst.State.PLAYING)
        self._set_playing(True)

    def pause(self):
        self.playbin.set_state(Gst.State.PAUSED)
        self._set_playing(False)

    def toggle(self):
        self.pause() if self.playing else self.play()

    def stop(self):
        self._halt()
        self.ready, self._seek_after_load = False, None
        self.song = None
        self.next_song = self._pending = None
        self._set_playing(False)
        self.on_position(0.0)

    def seek(self, seconds: float):
        if self.song is None:
            return
        seconds = max(0.0, seconds)
        if self._pending is not None:
            # dernières secondes : le suivant est déjà donné à playbin, un saut l'aurait lancé. Morceau rouvert
            nxt = self.next_song
            self.load(self.song, play=self.playing, position=seconds)
            self.next_song = nxt
        elif not self.ready:                         # pas encore ouvert, ou fini : saut fait à l'ouverture
            self._seek_after_load = seconds
        else:
            self.playbin.seek_simple(Gst.Format.TIME, Gst.SeekFlags.FLUSH | Gst.SeekFlags.ACCURATE,
                                     int(seconds * Gst.SECOND))
        self.on_position(seconds)

    def position(self) -> float:
        if self._seek_after_load is not None:        # position visée, pas encore atteinte
            return self._seek_after_load
        ok, pos = self.playbin.query_position(Gst.Format.TIME)
        return pos / Gst.SECOND if ok and pos >= 0 else 0.0

    def duration(self) -> float:
        ok, dur = self.playbin.query_duration(Gst.Format.TIME)
        if ok and dur > 0:
            return dur / Gst.SECOND
        return self.song.duration if self.song else 0.0

    def set_volume(self, cubic: float, muted: bool = False):
        """Volume du curseur (échelle cubique, comme GNOME) → linéaire pour playbin. Jusqu'à 1,5
        (« Volume maximal » 150 %) : le son est alors amplifié, comme VLC."""
        linear = GstAudio.StreamVolume.convert_volume(GstAudio.StreamVolumeFormat.CUBIC,
                                                      GstAudio.StreamVolumeFormat.LINEAR,
                                                      max(0.0, min(MAX_VOLUME, cubic)))
        self.playbin.set_property("volume", linear)
        self.playbin.set_property("mute", muted)

    def set_replaygain(self, mode: str):
        self.replaygain = mode
        self._apply_replaygain()

    def set_equalizer(self, gains):
        """Gains des 10 bandes (dB), en direct ; tout à 0 = égaliseur neutre."""
        self.eq_gains = clean_bands(gains) if self.eq is not None else [0.0] * len(EQ_BANDS)
        if self.eq is not None:
            for i, g in enumerate(self.eq_gains):
                self.eq.set_property(f"band{i}", g)
        self._apply_replaygain()

    def _apply_replaygain(self):
        # la marge de l'égaliseur (sa plus forte hausse) s'ajoute : jamais de saturation
        margin = math.pow(10.0, -eq_headroom(self.eq_gains) / 20.0)
        self.rg.set_property("volume", replaygain_factor(self.song, self.replaygain) * margin)

    def shutdown(self):
        self._halt()
        self.playbin.get_bus().remove_signal_watch()
        self._stop_tick()

    # -- état -------------------------------------------------------------------------------
    def _set_playing(self, value: bool):
        if value and not self._tick:
            self._tick = GLib.timeout_add(TICK_MS, self._on_tick)
        elif not value:
            self._stop_tick()
        if value != self.playing:
            self.playing = value
            self.on_state(value)

    def _stop_tick(self):
        if self._tick:
            GLib.source_remove(self._tick)
            self._tick = 0

    def _on_tick(self):
        self.on_position(self.position())
        return True

    # -- GStreamer --------------------------------------------------------------------------
    def _on_about_to_finish(self, playbin):
        # fil de GStreamer : seulement lire next_song (préparé dans la boucle GLib) et le donner
        with self._handover:
            nxt = self.next_song
            if nxt is not None:
                self._pending, self._given = nxt, time.monotonic()
        if nxt is not None:
            playbin.set_property("uri", nxt.uri)

    def _on_message(self, _bus, msg):
        t = msg.type
        if t == Gst.MessageType.STREAM_START:
            if self._pending is not None:              # enchaînement sans blanc : le suivant commence
                self.song, self._pending, self.next_song = self._pending, None, None
                self._apply_replaygain()
                self.on_song_started(self.song)
        elif t == Gst.MessageType.TAG and self.song is not None and self.song.stream:
            # webradio : la station annonce le morceau en cours (étiquette ICY « title ») et parfois son
            # site (en-tête « icy-url » : souphttpsrc le range dans l'étiquette location) : son icône
            # sert de logo
            tags = msg.parse_tag()
            ok, title = tags.get_string(Gst.TAG_TITLE)
            if ok and title and title.strip() != self.song.now_playing:
                self.song.now_playing = title.strip()
                self.on_stream_title(self.song)
            for tag in (Gst.TAG_HOMEPAGE, Gst.TAG_LOCATION):
                ok, site = tags.get_string(tag)
                site = site.strip() if ok and site else ""
                if site and site != self.song.path and site != self.song.site and "." in site:
                    self.on_stream_site(self.song, site)
                    break
        elif t == Gst.MessageType.ASYNC_DONE:
            self.ready = True
            if self._seek_after_load is not None:
                pos, self._seek_after_load = self._seek_after_load, None
                self.seek(pos)
        elif t == Gst.MessageType.EOS:
            self._halt()
            self.ready = False
            self._set_playing(False)
            self.on_ended()
        elif t == Gst.MessageType.ERROR:
            err, _debug = msg.parse_error()
            song = self._pending or self.song
            self._halt()
            self._pending = self._seek_after_load = None
            self.ready = False
            self._set_playing(False)
            self.on_error(song, err.message)
