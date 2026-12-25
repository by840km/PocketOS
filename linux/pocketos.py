#!/usr/bin/env python3
"""Linux desktop entry point for PocketOS."""
import argparse
import contextlib
import fcntl
import os
from pathlib import Path
import shutil
import signal
import socket
import tempfile
import threading
import subprocess
import sys

from profile_store import Profile, KEY_FILE, key_file

HERE = Path(__file__).resolve().parent
ICONS = HERE / "icons" if (HERE / "icons").is_dir() else HERE.parent / "launcher-ui/icons"
BROWSERS = {"firefox": "Firefox ESR", "tor": "Tor Browser", "chrome": "Chrome",
            "librewolf": "LibreWolf", "waterfox": "Waterfox", "brave": "Brave", "zen": "Zen"}
STAGES = {"SOFTWARE": "Графика · программный режим", "VIRGL": "Графика · VirGL", "START": "Запускаем QEMU…", "KERNEL": "Запускаем ядро Linux…",
          "ROOT": "Подключаем систему…", "PROFILE": "Личный диск подключён",
          "DESKTOP_START": "Подготавливаем KDE Plasma…", "READY": "Рабочий стол готов",
          "RETRY": "Повторяем запуск с программной графикой…"}


def kvm_status():
    try:
        with open("/dev/kvm", "r+b", buffering=0) as device:
            if fcntl.ioctl(device, 0xAE00) == 12:  # KVM_GET_API_VERSION
                return "KVM", ""
    except PermissionError:
        return "TCG", "Нет доступа к /dev/kvm. Проверьте права на KVM в Linux."
    except OSError:
        pass
    try:
        cpu = Path("/proc/cpuinfo").read_text().split("\n\n", 1)[0].split()
    except OSError:
        cpu = []
    if "svm" in cpu or "vmx" in cpu:
        return "TCG", "Проверьте модуль kvm_amd или kvm_intel и доступ к /dev/kvm."
    option = "SVM Mode (AMD-V)" if "AuthenticAMD" in cpu else "Intel Virtualization Technology (VT-x)" if "GenuineIntel" in cpu else "аппаратную виртуализацию"
    return "TCG", f"Включите {option} в UEFI/BIOS и перезагрузите компьютер."


def live_session(root):
    """Offer to reattach only to a screen owned by this user and this USB root."""
    for folder in Path("/tmp").glob("pocketos-*"):
        try:
            if folder.is_symlink() or not folder.is_dir():
                continue
            stat = folder.stat()
            if stat.st_uid != os.getuid() or stat.st_mode & 0o077:
                continue
            if (folder / "runtime").read_text() != str(root):
                continue
            gui = int((folder / "gui").read_text())
            if Path(f"/proc/{gui}").exists():
                continue
            pid = int((folder / "core").read_text())
            if pid <= 1 or not Path(f"/proc/{pid}").exists():
                continue
            if (folder / "screen").is_socket() and (folder / "control").is_socket():
                return str(folder), pid
        except (ValueError, OSError):
            continue
    return None


def watch_core(pid, stop):
    """A disconnected window can be restored while the same core still owns QEMU."""
    import select
    descriptor = os.pidfd_open(pid)
    try:
        while not stop.is_set() and not select.select([descriptor], [], [], 0.4)[0]:
            pass
    finally:
        os.close(descriptor)


def render_node():
    """Only enable GPU rendering with a usable DRM device and both QEMU modules."""
    if os.environ.get("POCKETOS_GRAPHICS", "software") != "virgl":
        return None
    nodes = sorted(p for p in Path("/dev/dri").glob("renderD*") if os.access(p, os.R_OK | os.W_OK))
    preferred = os.environ.get("POCKETOS_GPU")
    if preferred:
        nodes = [p for p in nodes if str(p) == preferred]
    if not nodes:
        return None
    for flags, needle in ((["-display", "help"], "egl-headless"), (["-device", "virtio-vga-gl,help"], "virtio-vga-gl options")):
        result = subprocess.run(["qemu-system-x86_64", *flags], text=True, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, timeout=5)
        if needle not in result.stdout.lower():
            return None
    return str(nodes[0])


def priority_command(command):
    """Raise relative CPU share in the user's current slice, without requiring root."""
    if os.environ.get("POCKETOS_PRIORITY") == "normal" or not shutil.which("systemd-run"):
        return command
    try:
        controllers = Path("/sys/fs/cgroup/cgroup.controllers").read_text().split()
        if "cpu" not in controllers:
            return command
        prefix = ["systemd-run", "--user", "--scope", "--quiet", "--collect",
                  "--property=CPUWeight=400", "--"]
        check = subprocess.run(prefix + ["/usr/bin/true"], capture_output=True, timeout=4)
        if check.returncode == 0:
            return prefix + command
    except (OSError, subprocess.TimeoutExpired):
        pass
    return command


def session_env(personal, browser=None):
    env = os.environ.copy()
    for name in ("POCKETOS_RENDER_NODE", "POCKETOS_ADMIN_INITRD", "POCKETOS_EMBED_DIR", "POCKETOS_TEMP_INITRD", "POCKETOS_PROFILE_PIPE", "POCKETOS_PROFILE_NEW", "POCKETOS_BROWSER"):
        env.pop(name, None)
    if personal:
        env["POCKETOS_PROFILE_PIPE"] = KEY_FILE
        env["POCKETOS_PROFILE_NEW"] = "1" if personal.needs_setup else "0"
    if browser:
        env["POCKETOS_BROWSER"] = browser
    return env


def ram_initrd(root, password, sudo=None):
    """Supply only per-boot password hashes in a RAM-only initramfs."""
    entries = []
    for name, value in ((b"pocketos-session", password), (b"pocketos-admin", sudo)):
        if not value:
            continue
        if not 8 <= len(value.encode()) <= 128 or any(c in value for c in "\n\r\0"):
            raise ValueError("Пароль должен содержать от 8 до 128 байт без переноса строки.")
        hashed = subprocess.check_output(["openssl", "passwd", "-6", "-stdin"],
                                         input=value.encode() + b"\n").strip()
        if not hashed.startswith(b"$6$") or b"\n" in hashed or b":" in hashed:
            raise ValueError("Не удалось подготовить пароль сеанса.")
        entries.append((name, hashed))
    stream = os.fdopen(os.memfd_create("PocketOS-boot", os.MFD_CLOEXEC), "w+b")
    for number, (name, data) in enumerate(entries + [(b"TRAILER!!!", b"")], 1):
        fields = (number, 0o100600, 0, 0, 1, 0, len(data), 0, 0, 0, 0, len(name) + 1, 0)
        stream.write(b"070701" + b"".join(b"%08x" % value for value in fields) + name + b"\0")
        stream.write(bytes(-stream.tell() % 4))
        stream.write(data)
        stream.write(bytes(-stream.tell() % 4))
    with (root / "system/initrd.img").open("rb") as base:
        shutil.copyfileobj(base, stream)
    stream.seek(0)
    return stream


def request_shutdown(directory):
    # QMP power button: let the guest flush its home volume before exiting.
    with contextlib.suppress(OSError), socket.socket(socket.AF_UNIX) as control:
        control.settimeout(0.5)
        control.connect(directory + "/control")
        with control.makefile("rb") as replies:
            replies.readline()
            control.sendall(b'{"execute":"qmp_capabilities"}\r\n')
            replies.readline()
            control.sendall(b'{"execute":"system_powerdown"}\r\n')
            replies.readline()


def run_vm(command, profile, secret, browser, show=print, directory=None, cancel=None, admin=None):
    env = session_env(profile, browser)
    if directory:
        env["POCKETOS_EMBED_DIR"] = directory
        if "kvm" in command:
            node = render_node()
            if node:
                env["POCKETOS_RENDER_NODE"] = node
    if profile:
        source = key_file(secret)
    elif secret or admin:
        root = Path(command[command.index("--root") + 1])
        source = ram_initrd(root, secret, admin)
        env["POCKETOS_TEMP_INITRD"] = "1"
    else:
        source = open(os.devnull, "rb")
    with contextlib.ExitStack() as stack:
        stream = stack.enter_context(source)
        if profile and admin:
            root = Path(command[command.index("--root") + 1])
            boot = stack.enter_context(ram_initrd(root, None, admin))
            env["POCKETOS_ADMIN_INITRD"] = f"/proc/{os.getpid()}/fd/{boot.fileno()}"
        process = subprocess.Popen(priority_command(command), stdin=stream, stdout=subprocess.PIPE,
                                   env=env, text=True, start_new_session=True)
        if directory:
            (Path(directory) / "core").write_text(str(process.pid))
        if cancel is not None:
            def cancel_start():
                cancel.wait()
                if process.poll() is None:
                    with contextlib.suppress(ProcessLookupError):
                        os.killpg(process.pid, signal.SIGTERM)
            threading.Thread(target=cancel_start, daemon=True).start()
        try:
            for line in process.stdout:
                if not line.startswith("UI:"):
                    continue
                stage = line.strip()[3:]
                if stage == "PROFILE" and profile:
                    profile.initialized()
                show(STAGES.get(stage, stage))
            if process.wait() and not (cancel and cancel.is_set()):
                raise RuntimeError("Ошибка запуска QEMU. Проверьте комплект, доступ к GTK и свободную память.")
        finally:
            if cancel is not None:
                cancel.set()
            if process.poll() is None:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGTERM)
                process.wait()


class Wizard:
    def __init__(self):
        try:
            import gi
            gi.require_version("Gtk", "3.0")
            gi.require_version("GtkVnc", "2.0")
        except (ImportError, ValueError):
            raise RuntimeError("Установите GTK 3, PyGObject и gtk-vnc2 (Debian: gir1.2-gtk-vnc-2.0).") from None
        from gi.repository import Gtk
        if not Gtk.init_check()[0]:
            raise RuntimeError("Требуется графический сеанс Linux.")
        self.gtk = Gtk
        self.window = Gtk.Dialog(title="PocketOS", modal=True)
        self.window.set_default_size(510, -1)
        self.window.set_position(Gtk.WindowPosition.CENTER)
        self.window.set_border_width(18)
        self.window.fullscreen()
        theme = Gtk.CssProvider()
        theme.load_from_data(b"""
        dialog.pocket { background: #1e1e2e; color: #cdd6f4; }
        .pocket label { color: #cdd6f4; }
        .pocket button, .pocket entry { background: #313244; color: #cdd6f4;
            border: 1px solid #585b70; border-radius: 6px; padding: 10px; }
        .pocket button:hover, .pocket button:focus, .pocket entry:focus {
            background: #45475a; border-color: #89b4fa; }
        """)
        self.window.get_style_context().add_class("pocket")
        Gtk.StyleContext.add_provider_for_screen(self.window.get_screen(), theme, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
        # Keep the dialog's native action area alive between setup pages.
        self.box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12,
                           halign=Gtk.Align.CENTER, valign=Gtk.Align.CENTER)
        self.box.set_size_request(500, -1)
        self.window.get_content_area().pack_start(self.box, True, True, 0)
        self.box.set_spacing(12)

    def label(self, text):
        label = self.gtk.Label(label=text, xalign=0, wrap=True, max_width_chars=58)
        self.box.add(label)
        return label

    def start(self, command, profile, secret, browser, admin=None, resume=None):
        from gi.repository import GLib, GtkVnc
        from threading import Thread

        # Keep the same native window throughout setup, boot and the Plasma session.
        gtk = self.gtk
        for child in self.box.get_children():
            child.destroy()
        self.box.set_size_request(-1, -1)
        self.box.set_halign(gtk.Align.FILL)
        self.box.set_valign(gtk.Align.FILL)
        self.window.set_modal(False)
        self.window.set_border_width(0)
        self.box.set_spacing(0)
        self.box.set_size_request(-1, -1)
        self.box.set_halign(gtk.Align.FILL)
        self.box.set_valign(gtk.Align.FILL)
        pages = gtk.Stack()
        self.box.pack_start(pages, True, True, 0)
        status = gtk.Box(orientation=gtk.Orientation.VERTICAL, spacing=14,
                         halign=gtk.Align.CENTER, valign=gtk.Align.CENTER)
        spinner = gtk.Spinner()
        spinner.set_size_request(32, 32)
        spinner.start()
        status.add(spinner)
        label = gtk.Label(label="Подготовка системы…")
        status.add(label)
        pages.add_named(status, "boot")
        screen = GtkVnc.Display.new()
        screen.set_scaling(True)
        screen.set_keep_aspect_ratio(True)
        screen.set_pointer_grab(False)
        screen.set_keyboard_grab(False)
        screen.set_allow_resize(False)
        screen.set_lossy_encoding(False)
        pages.add_named(screen, "desktop")
        pages.set_visible_child(status)
        self.window.show_all()
        error = []
        connected = ready = stopped = False
        cancel = threading.Event()

        def present(*_):
            if connected and ready:
                spinner.stop()
                pages.set_visible_child(screen)
                screen.grab_focus()
                self.window.set_title("PocketOS · KDE Plasma")

        def initialized(*_):
            nonlocal connected
            connected = True
            present()

        def display(stage):
            nonlocal ready
            if stage == STAGES["READY"]:
                ready = True
                present()
            else:
                label.set_text(stage)
            return False

        def worker():
            try:
                if resume:
                    watch_core(resume[1], cancel)
                    return
                run_vm(command, profile, secret, browser,
                       lambda text: GLib.idle_add(display, text), directory, cancel, admin)
            except Exception as exc:
                error.append(exc)
            finally:
                GLib.idle_add(gtk.main_quit)

        def connect():
            if stopped or connected:
                return False
            client = socket.socket(socket.AF_UNIX)
            try:
                client.connect(directory + "/screen")
            except (FileNotFoundError, ConnectionRefusedError):
                client.close()
                return True
            except OSError as exc:
                client.close()
                error.append(exc)
                cancel.set()
                return False
            if not screen.open_fd(client.detach()):
                error.append(RuntimeError("Не удалось подключить экран PocketOS."))
                cancel.set()
            return False

        def disconnected(*_):
            nonlocal connected
            connected = False
            if not stopped:
                GLib.timeout_add(300, connect)

        def close(*_):
            if not ready and not resume:
                cancel.set()
                label.set_text("Останавливаем запуск…")
            else:
                self.window.set_title("PocketOS · Выключите систему через меню KDE")
                request_shutdown(directory)
            return True

        def fullscreen(_, event):
            from gi.repository import Gdk
            if event.keyval != Gdk.KEY_F11:
                return False
            if self.window.get_window().get_state() & Gdk.WindowState.FULLSCREEN:
                self.window.unfullscreen()
            else:
                self.window.fullscreen()
            return True

        context = contextlib.nullcontext(resume[0]) if resume else tempfile.TemporaryDirectory(prefix="pocketos-", dir="/tmp")
        with context as directory:
            folder = Path(directory)
            if not resume:
                (folder / "runtime").write_text(str(Path(command[command.index("--root") + 1]).resolve()))
            else:
                ready = True
                label.set_text("Возвращаем рабочий стол…")
            (folder / "gui").write_text(str(os.getpid()))
            screen.connect("vnc-initialized", initialized)
            screen.connect("vnc-disconnected", disconnected)
            close_handle = self.window.connect("delete-event", close)
            key_handle = self.window.connect("key-press-event", fullscreen)
            thread = Thread(target=worker)
            thread.start()
            GLib.timeout_add(150, connect)
            gtk.main()
            stopped = True
            self.window.disconnect(close_handle)
            self.window.disconnect(key_handle)
            thread.join()
            screen.close()
            if resume:
                with contextlib.suppress(OSError):
                    (folder / "gui").unlink()
                if not Path(f"/proc/{resume[1]}").exists():
                    for name in ("runtime", "core", "screen", "control"):
                        with contextlib.suppress(OSError):
                            (folder / name).unlink()
                    with contextlib.suppress(OSError):
                        folder.rmdir()
        if error:
            raise error[0]
        self.window.set_title("PocketOS")
        spinner.stop()
        pages.set_visible_child(status)
        label.set_text("Сеанс завершён. Теперь можно безопасно извлечь флешку.")
        finish = gtk.Button(label="Закрыть")
        finish.connect("clicked", lambda *_: self.window.response(gtk.ResponseType.OK))
        status.add(finish)
        finish.show()
        self.window.run()

    def choose(self, title, choices, icons=False):
        self.label(title)
        grid = self.gtk.Grid(column_spacing=8, row_spacing=8, column_homogeneous=True)
        self.box.add(grid)
        for index, (value, label) in enumerate(choices.items()):
            button = self.gtk.Button(label=label)
            if icons:
                from gi.repository import GdkPixbuf
                path = ICONS / ("browser-" + value + ".png")
                pix = GdkPixbuf.Pixbuf.new_from_file_at_scale(str(path), 48, 48, True)
                button.set_image(self.gtk.Image.new_from_pixbuf(pix))
                button.set_always_show_image(True)
                button.set_image_position(self.gtk.PositionType.TOP)
            button.connect("clicked", lambda _, n=index: self.window.response(n + 1))
            grid.attach(button, index % 3, index // 3, 1, 1)
        self.window.show_all()
        result = self.window.run()
        if result <= 0:
            raise SystemExit(0)
        for widget in self.box.get_children():
            widget.destroy()
        return list(choices)[result - 1]

    def action(self, title, response):
        button = self.gtk.Button(label=title)
        button.connect("clicked", lambda *_: self.window.response(response))
        self.box.add(button)
        return button

    def password_entry(self, hint):
        field = self.gtk.Entry(visibility=False, placeholder_text=hint)
        icon = self.gtk.EntryIconPosition.SECONDARY
        def toggle(*_):
            field.set_visibility(not field.get_visibility())
            field.set_icon_from_icon_name(icon, "view-conceal-symbolic" if field.get_visibility() else "view-reveal-symbolic")
            field.set_icon_tooltip_text(icon, "Скрыть пароль" if field.get_visibility() else "Показать пароль")
        field.set_icon_from_icon_name(icon, "view-reveal-symbolic")
        field.set_icon_tooltip_text(icon, "Показать пароль")
        field.connect("icon-release", toggle)
        return field

    def temporary_password(self, personal=False):
        gtk = self.gtk
        fields = []
        if not personal:
            self.label("Блокировка экрана KDE · по желанию")
            fields.append(("KDE", self.password_entry("Пароль экрана"), self.password_entry("Повторите пароль экрана")))
        fields.append(("sudo", self.password_entry("Пароль sudo"), self.password_entry("Повторите пароль sudo")))
        for name, first, second in fields:
            if name == "sudo":
                self.label("Администратор Debian · по желанию")
                self.label("Пароль sudo действует только до выключения. Он также задаёт пароль root внутри гостевой системы. Оставьте поля пустыми для запуска без sudo.")
            self.box.add(first)
            self.box.add(second)
        status = self.label("")
        skip = self.action("Пропустить", gtk.ResponseType.NO)
        submit = self.action("Далее", gtk.ResponseType.OK)
        fields[-1][2].connect("activate", lambda _: submit.clicked())
        self.window.show_all()
        fields[0][1].grab_focus()
        try:
            while True:
                answer = self.window.run()
                if answer == gtk.ResponseType.NO:
                    return None, None
                if answer != gtk.ResponseType.OK:
                    raise SystemExit(0)
                values = {}
                for name, first, second in fields:
                    value = first.get_text()
                    if value != second.get_text():
                        status.set_text(f"{name}: пароли не совпадают.")
                        break
                    if value and (not 8 <= len(value.encode()) <= 128 or any(c in value for c in "\r\n")):
                        status.set_text(f"{name}: введите от 8 до 128 байт без переноса строки.")
                        break
                    values[name] = value or None
                else:
                    return values.get("KDE"), values["sudo"]
        finally:
            for _, first, second in fields:
                first.set_text("")
                second.set_text("")
            for widget in self.box.get_children():
                widget.destroy()

    def login(self, profile):
        gtk = self.gtk
        self.label("Создание личного диска · 3 ГиБ" if profile.new else "Вход в личный профиль")
        password = self.password_entry("Пароль")
        self.box.add(password)
        confirm = self.password_entry("Повторите пароль")
        erase = gtk.CheckButton(label="Удалить личный диск после 10 ошибок входа подряд")
        if profile.new:
            self.label("Минимум 12 символов. Восстановление пароля недоступно.")
            self.box.add(confirm)
            self.box.add(erase)
        status = self.label("")
        submit = self.action("Создать профиль" if profile.new else "Войти", gtk.ResponseType.OK)
        submit.set_can_default(True)
        password.connect("activate", lambda _: submit.clicked() if submit.get_sensitive() else None)
        confirm.connect("activate", lambda _: submit.clicked() if submit.get_sensitive() else None)
        self.window.show_all()
        password.grab_focus()
        from gi.repository import GLib

        def update():
            wait = profile.remaining()
            submit.set_sensitive(not wait)
            password.set_sensitive(not wait)
            if wait:
                status.set_text(f"Повторите через {wait // 60:02d}:{wait % 60:02d}")
            elif status.get_text().startswith("Повторите через"):
                status.set_text("")
                password.grab_focus()
            return True

        timer = GLib.timeout_add_seconds(1, update)
        try:
            while True:
                update()
                if self.window.run() != gtk.ResponseType.OK:
                    raise SystemExit(0)
                text = password.get_text()
                if not text or profile.remaining():
                    continue
                if profile.new and (len(text) < 12 or text != confirm.get_text()):
                    status.set_text("Пароли должны совпадать и содержать минимум 12 символов.")
                    continue
                if erase.get_active():
                    warning = gtk.MessageDialog(transient_for=self.window, modal=True,
                        message_type=gtk.MessageType.WARNING, buttons=gtk.ButtonsType.YES_NO,
                        text="Включить безвозвратное удаление личного профиля после 10 ошибок входа? Любой человек с флешкой сможет вызвать удаление.")
                    warning.set_default_response(gtk.ResponseType.NO)
                    answer = warning.run()
                    warning.destroy()
                    if answer != gtk.ResponseType.YES:
                        erase.set_active(False)
                        continue
                password.set_text("")
                confirm.set_text("")
                secret = profile.login(text, erase.get_active())
                if secret:
                    return secret
                status.set_text("Неверный пароль.")
        finally:
            GLib.source_remove(timer)
            for widget in self.box.get_children():
                widget.destroy()
            submit.destroy()


def main():
    parser = argparse.ArgumentParser(description="PocketOS for Linux x86_64")
    parser.add_argument("--root", type=Path, default=HERE)
    parser.add_argument("--temporary", action="store_true", help="Чистый сеанс без записи профиля")
    parser.add_argument("--doctor", action="store_true")
    args = parser.parse_args()
    root = args.root.resolve(strict=True)
    core = HERE / "pocketos-core"
    if not core.exists():
        core = HERE.parent / "target/release/PocketOS"
        if root == HERE:
            root = HERE.parent
    command = [str(core), "doctor" if args.doctor else "start", "--root", str(root)]
    if not core.is_file():
        raise RuntimeError("Соберите ядро командой cargo build --release -p pocketos-launcher.")
    if not os.access(core, os.X_OK):
        raise RuntimeError("Отключён запуск с USB. Скопируйте загрузчик на ПК и задайте --root с путём к PocketOS на флешке.")
    for tool in ("qemu-system-x86_64", "qemu-img"):
        if not shutil.which(tool):
            raise RuntimeError("Не найден " + tool + ". Установите QEMU и qemu-utils / qemu-img.")
    backends = subprocess.check_output(["qemu-system-x86_64", "-display", "help"], text=True)
    if args.temporary and "gtk" not in backends.split():
        raise RuntimeError("Установите модуль GTK для QEMU (qemu-ui-gtk или qemu-system-gui).")
    accelerator, advice = kvm_status()
    if not args.temporary:
        try:
            import gi
            gi.require_version("GtkVnc", "2.0")
        except (ValueError, ImportError):
            raise RuntimeError("Установите gtk-vnc2 (Debian: gir1.2-gtk-vnc-2.0).") from None
        check = subprocess.run(["qemu-system-x86_64", "-vnc", "help"],
                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        if "vnc options" not in check.stdout.lower() and "display=" not in check.stdout:
            raise RuntimeError("В QEMU отсутствует поддержка встроенного экрана VNC.")
    if args.doctor:
        print("Ускорение:", accelerator, advice)
        print("Графика:", (render_node() if accelerator == "KVM" else None) or "Программная")
        print("Планировщик:", "CPUWeight=400" if len(priority_command(command)) > len(command) else "обычный")
        return subprocess.call(command, env=session_env(None))
    command += ["--accel", accelerator.lower()]
    if accelerator == "TCG":
        command += ["--cpus", "2"]
        print("Программная эмуляция TCG: возможны задержки. " + advice, file=sys.stderr)
    resume = live_session(root)
    if resume:
        ui = Wizard()
        try:
            ui.start(command, None, None, None, resume=resume)
            return 0
        finally:
            ui.window.destroy()
    if args.temporary:
        run_vm(command, None, None, "firefox")
        return 0
    ui = Wizard()
    try:
        if advice:
            ui.label("Медленный режим TCG · аппаратное ускорение недоступно. " + advice)
        mode = ui.choose("Как запустить PocketOS?\n\nВременный сеанс хранит изменения в памяти до выхода. "
                         "Личный сохраняет домашнюю папку KDE на флешке.",
                         {"temporary": "Временный сеанс", "personal": "Личный сеанс"})
        with contextlib.ExitStack() as stack:
            profile = secret = browser = admin = None
            if mode == "personal":
                lock = stack.enter_context(open(root / "profile.lock", "a+b", opener=lambda p, f: os.open(p, f | os.O_NOFOLLOW, 0o600)))
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    raise RuntimeError("Профиль уже открыт.") from None
                profile = Profile(root)
                secret = ui.login(profile)
                _, admin = ui.temporary_password(personal=True)
                if profile.needs_setup:
                    browser = ui.choose("Браузер при первом запуске\nFirefox ESR доступен без сети. Остальные загрузятся из Flathub. Для Tor используется Tor Browser Launcher.", BROWSERS, True)
            if mode == "temporary":
                secret, admin = ui.temporary_password()
                browser = ui.choose("Браузер на этот сеанс\nFirefox ESR уже установлен. Остальные загрузятся из сети и исчезнут после выключения.", BROWSERS, True)
                if browser != "firefox":
                    command += ["--memory", "8192"]
            ui.start(command, profile, secret, browser, admin)
        return 0
    finally:
        ui.window.destroy()


if __name__ == "__main__":
    os.umask(0o077)
    try:
        sys.exit(main())
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        print("PocketOS:", error, file=sys.stderr)
        if "gi.repository.Gtk" in sys.modules and os.environ.get("DISPLAY", os.environ.get("WAYLAND_DISPLAY")):
            from gi.repository import Gtk
            if not Gtk.init_check()[0]:
                sys.exit(1)
            notice = Gtk.MessageDialog(message_type=Gtk.MessageType.ERROR, buttons=Gtk.ButtonsType.CLOSE, text=str(error))
            notice.run()
            notice.destroy()
        sys.exit(1)
