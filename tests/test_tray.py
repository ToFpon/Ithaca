"""Icône de la barre système (StatusNotifierItem + dbusmenu) face à une fausse barre
(org.kde.StatusNotifierWatcher), et arrêt propre d'Ithaca sur Ctrl+C. Sauté sans bus de session :

    dbus-run-session -- python3.12 -m unittest discover -s tests -p "test_tray.py"
"""

import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest

TMP = tempfile.mkdtemp(prefix="ithaca-tray-")
for var, sub in (("XDG_CONFIG_HOME", "config"), ("XDG_DATA_HOME", "data"), ("XDG_CACHE_HOME", "cache")):
    os.environ[var] = os.path.join(TMP, sub)
os.environ["ITHACA_AUDIO_SINK"] = "fakesink sync=true"
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from gi.repository import Gio, GLib  # noqa: E402

import media  # noqa: E402
from ithaca.backend import tray as tray_mod  # noqa: E402
from ithaca.backend.controller import Controller  # noqa: E402
from test_backend import wait  # noqa: E402

WATCHER_XML = """<node><interface name="org.kde.StatusNotifierWatcher">
  <method name="RegisterStatusNotifierItem"><arg name="service" type="s" direction="in"/></method>
</interface></node>"""


class MenuLabelTest(unittest.TestCase):
    def test_underscores_survive_the_extension(self):
        """Titre avec « _ » dans le menu de l'icône : l'extension AppIndicator d'Ubuntu retire le premier
        « _ » suivi d'autre chose qu'un « _ » (`replace(/_([^_])/, '$1')`) ; menu_label le double, et
        seulement lui (audit : « 01_Intro » s'affichait « 01Intro »)."""
        import re
        shown = lambda s: re.sub(r"_([^_])", r"\1", s, count=1)    # noqa: E731  (l'extension)
        for t in ("01_Intro", "a_b_c", "__x", "x_", "sans", "_debut", "a__b", "fin__", "_", "x__y_z"):
            self.assertEqual(shown(tray_mod.menu_label(t)), t, t)


@unittest.skipUnless(os.environ.get("DBUS_SESSION_BUS_ADDRESS"), "pas de bus de session")
class TrayTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.lib = media.library(os.path.join(TMP, "lib"))
        cls.registered = []
        info = Gio.DBusNodeInfo.new_for_xml(WATCHER_XML).interfaces[0]

        def acquired(conn, _name):
            def call(_c, _s, _p, _i, method, params, inv):
                cls.registered.append(params.unpack()[0])
                inv.return_value(None)
            conn.register_object("/StatusNotifierWatcher", info, call, None, None)
            cls.watcher_ready = True
        cls.watcher_ready = False
        cls.owner = Gio.bus_own_name(Gio.BusType.SESSION, tray_mod.WATCHER, Gio.BusNameOwnerFlags.NONE,
                                     acquired, None, None)
        assert wait(lambda: cls.watcher_ready, 5)

    def setUp(self):
        self.c = Controller(os.path.join(TMP, "q.json"))
        done = []
        self.c.add_paths([self.lib["album_a"]], on_done=lambda *a: done.append(1))
        self.assertTrue(wait(lambda: done, 20))
        self.shown, self.quit = [], []
        self.t = tray_mod.Tray(self.c, lambda: self.shown.append(1), lambda: self.quit.append(1))
        self.t.show()
        self.assertTrue(wait(lambda: self.t.registered, 5), "icône enregistrée auprès de la barre")
        bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        flags = Gio.DBusProxyFlags.DO_NOT_LOAD_PROPERTIES
        self.menu = Gio.DBusProxy.new_sync(bus, flags, None, self.t.name, tray_mod.MENU_PATH,
                                           "com.canonical.dbusmenu", None)
        self.item = Gio.DBusProxy.new_sync(bus, flags, None, self.t.name, tray_mod.ITEM_PATH,
                                           "org.kde.StatusNotifierItem", None)

    def tearDown(self):
        self.t.hide()
        self.c.shutdown()

    def call(self, proxy, method, args=None):
        out = []
        proxy.call(method, args, Gio.DBusCallFlags.NONE, 2000, None, lambda p, r: out.append(p.call_finish(r)))
        self.assertTrue(wait(lambda: out, 3), method)
        return out[0].unpack() if out[0] is not None else None

    def labels(self):
        rev, (root, props, children) = self.call(self.menu, "GetLayout", GLib.Variant("(iias)", (0, -1, [])))
        return {i: p.get("label", p.get("type")) for i, p, _c in children}

    def test_hidden_icon_leaves_the_bar(self):
        """L'extension suit le nom UNIQUE de la connexion qui a enregistré l'icône (vu chez Tof dans Sirène) :
        fenêtre revenue, ce nom doit disparaître du bus, sinon l'icône restait dans la barre."""
        bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)

        def ask(method, name):
            return bus.call_sync("org.freedesktop.DBus", "/org/freedesktop/DBus", "org.freedesktop.DBus", method,
                                 GLib.Variant("(s)", (name,)), None, 0, 2000, None).unpack()[0]
        unique = ask("GetNameOwner", self.t.name)
        self.t.hide()
        self.assertTrue(wait(lambda: not ask("NameHasOwner", unique), 3))
        self.assertFalse(self.t.active)
        self.t.show()
        self.assertTrue(wait(lambda: self.t.registered, 5), "revient à la prochaine fermeture")

    def test_icon_resolvable(self):
        """L'icône doit se trouver comme la cherche l'extension AppIndicator (St.IconTheme, logique de
        GTK 3) : chemin vide = thème du système, sinon un dossier de thème AVEC index.theme."""
        name = self.call(self.item, "org.freedesktop.DBus.Properties.Get",
                         GLib.Variant("(ss)", ("org.kde.StatusNotifierItem", "IconName")))[0]
        path = self.call(self.item, "org.freedesktop.DBus.Properties.Get",
                         GLib.Variant("(ss)", ("org.kde.StatusNotifierItem", "IconThemePath")))[0]
        self.assertEqual(name, tray_mod.ICON_NAME)
        if path:
            index = os.path.join(path, "hicolor", "index.theme")
            self.assertTrue(os.path.exists(index), "sans index.theme, la barre montre « ••• »")
            keys = GLib.KeyFile()
            keys.load_from_file(index, GLib.KeyFileFlags.NONE)
            dirs = keys.get_string("Icon Theme", "Directories").split(",")    # virgules (spécification)
            # l'icône de l'application, et sa variante symbolique (note) pour un shell en icônes symboliques
            for variant in (name, name + "-symbolic"):
                self.assertTrue(any(os.path.exists(os.path.join(path, "hicolor", d, variant + ".svg")) for d in dirs),
                                f"{variant} absente des dossiers déclarés")

    def test_menu_and_actions(self):
        self.assertIn(self.t.name, self.registered)
        labels = self.labels()
        self.assertEqual(labels[tray_mod.SONG], "Ouverture — Les Testeurs")
        self.assertEqual(labels[tray_mod.SEP], "separator")
        self.assertIn(tray_mod.QUIT, labels)
        self.call(self.menu, "Event", GLib.Variant("(isvu)", (tray_mod.PLAY, "clicked", GLib.Variant("s", ""), 0)))
        self.assertTrue(wait(lambda: self.c.playing, 5), "Lire depuis le menu")
        self.call(self.menu, "Event", GLib.Variant("(isvu)", (tray_mod.NEXT, "clicked", GLib.Variant("s", ""), 0)))
        self.assertTrue(wait(lambda: self.c.queue.pos == 1, 3))
        self.call(self.item, "Activate", GLib.Variant("(ii)", (0, 0)))
        self.assertTrue(wait(lambda: self.shown, 3), "clic sur l'icône : fenêtre")
        self.call(self.menu, "Event", GLib.Variant("(isvu)", (tray_mod.QUIT, "clicked", GLib.Variant("s", ""), 0)))
        self.assertTrue(wait(lambda: self.quit, 3), "Quitter")

    def test_hide(self):
        self.t.hide()
        self.assertFalse(self.t.active)
        self.t.show()
        self.assertTrue(wait(lambda: self.t.registered, 5))


@unittest.skipUnless(shutil.which("xvfb-run"), "xvfb-run absent")
class SigintTest(unittest.TestCase):
    def test_ctrl_c_quits_cleanly(self):
        lib = media.library(os.path.join(TMP, "lib2"))
        env = dict(os.environ)
        env.pop("DBUS_SESSION_BUS_ADDRESS", None)
        # sortie dans un fichier : un tuyau non lu se remplissait et bloquait Ithaca (signal jamais traité)
        log_path = os.path.join(TMP, "ithaca.log")
        log = open(log_path, "wb")
        p = subprocess.Popen(["xvfb-run", "-a", sys.executable, os.path.join(ROOT, "bin", "ithaca"), lib["album_a"]],
                             env=env, stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
        # dossier XDG réellement transmis (test_backend, importé ici, redéfinit les siens à l'import)
        qfile = os.path.join(env["XDG_DATA_HOME"], "ithaca", "queue.json")
        if os.path.exists(qfile):
            os.remove(qfile)
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline and not os.path.exists(qfile):
            time.sleep(0.2)
        time.sleep(1.0)
        # l'Ithaca lancé par xvfb-run : enfant de son groupe de processus, pas un autre resté ouvert
        # (le motif commence par l'interpréteur : la ligne de commande de xvfb-run contient aussi
        # « python…bin/ithaca », et c'est lui qui recevait le signal)
        child = subprocess.run(["pgrep", "-g", str(p.pid), "-f", "^[^ ]*python[0-9.]* .*bin/ithaca"],
                               capture_output=True, text=True).stdout.split()
        self.assertTrue(child, "Ithaca lancé")
        pid = int(child[0])
        os.kill(pid, signal.SIGINT)
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline and os.path.exists(f"/proc/{pid}"):
            time.sleep(0.1)
        stopped = not os.path.exists(f"/proc/{pid}")
        os.killpg(p.pid, signal.SIGTERM)                 # xvfb-run et son Xvfb
        p.wait(timeout=10)
        log.close()
        with open(log_path, "rb") as fh:
            err = fh.read()
        self.assertTrue(stopped, "Ithaca ne s'est pas arrêté sur Ctrl+C")
        self.assertNotIn(b"Traceback", err, err.decode(errors="replace")[-800:])
        self.assertNotIn(b"KeyboardInterrupt", err)
        self.assertTrue(os.path.exists(qfile), err.decode(errors="replace")[-1500:])
        with open(qfile) as fh:
            self.assertEqual(len(json.load(fh)["songs"]), 3, "file enregistrée en quittant")


def tearDownModule():
    shutil.rmtree(TMP, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
