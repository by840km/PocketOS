"""Opt-in smoke test of the actual portable launcher, display and guest."""
import os
from pathlib import Path
import subprocess
import sys
import unittest


@unittest.skipUnless(os.environ.get("POCKETOS_TEST_ROOT"), "requires a built USB directory and a graphical session")
class DesktopTest(unittest.TestCase):
    def test_one_window_from_setup_to_plasma(self):
        root = Path(os.environ["POCKETOS_TEST_ROOT"]).resolve()
        result = subprocess.run([sys.executable, "-B", __file__, "--guest", str(root)],
                                cwd=root, timeout=220)
        self.assertEqual(result.returncode, 0)


    def test_return_to_same_desktop_after_window_exit(self):
        root = Path(os.environ["POCKETOS_TEST_ROOT"]).resolve()
        for phase, expected in (("interrupt", 53), ("resume", 0)):
            result = subprocess.run([sys.executable, "-B", __file__, "--guest", str(root)],
                                    cwd=root, env=dict(os.environ, POCKETOS_UI_TEST=phase),
                                    timeout=220)
            self.assertEqual(result.returncode, expected)


def boot(root):
    import gi
    gi.require_version("Gtk", "3.0")
    gi.require_version("GtkVnc", "2.0")
    from gi.repository import GLib, Gtk, GtkVnc
    sys.path.insert(0, str(root))
    import pocketos

    original = pocketos.Wizard.choose
    password = pocketos.Wizard.temporary_password
    observed = []
    phase = os.environ.get("POCKETOS_UI_TEST", "")
    windows = []
    closed = False
    failures = []

    def choose(self, title, choices, icons=False):
        GLib.timeout_add(200, lambda: self.window.response(1))
        value = original(self, title, choices, icons)
        windows.append(self.window.get_window())
        observed.append(value)
        print(value, hash(windows[-1]), flush=True)
        return value

    def skip(self):
        GLib.timeout_add(200, lambda: self.window.response(Gtk.ResponseType.NO))
        value = password(self)
        windows.append(self.window.get_window())
        return value

    def visit(widget):
        yield widget
        if isinstance(widget, Gtk.Container):
            for child in widget.get_children():
                yield from visit(child)

    def verify():
        nonlocal closed
        visible = [w for w in Gtk.Window.list_toplevels() if w.get_visible()]
        if len(visible) != 1 or (not windows and phase != "resume"):
            return True
        window = visible[0]
        if isinstance(window, Gtk.MessageDialog):
            failures.append(window.get_property("text"))
            window.response(Gtk.ResponseType.CLOSE)
            return False
        if windows and window.get_window() != windows[0]:
            failures.append("Launcher window changed")
        if "KDE Plasma" in window.get_title() and not closed:
            view = next(w for w in visit(window) if isinstance(w, GtkVnc.Display))
            pix = view.get_pixbuf()
            if not pix or len(set(pix.get_pixels()[::127])) < 10:
                return True
            print("Plasma", hash(window.get_window()), pix.get_width(), pix.get_height(), flush=True)
            observed.append("desktop")
            if phase == "interrupt":
                os._exit(53)  # Only the test window; the core must continue.
            closed = True
            window.close()
        if closed and any(isinstance(w, Gtk.Button) and w.get_label() == "Закрыть" for w in visit(window)):
            window.response(Gtk.ResponseType.OK)
            return False
        return True

    pocketos.Wizard.choose = choose
    pocketos.Wizard.temporary_password = skip
    GLib.timeout_add(700, verify)
    sys.argv = ["PocketOS.sh"]
    assert pocketos.main() == 0
    if phase == "resume":
        assert observed == ["desktop"], observed
        assert not failures, failures
        return
    assert observed == ["temporary", "firefox", "desktop"], observed
    assert len(set(windows)) == 1 and not failures, failures


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--guest":
        boot(Path(sys.argv[2]))
    else:
        unittest.main()
