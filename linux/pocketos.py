#!/usr/bin/env python3
"""Linux desktop entry point for PocketOS."""
import argparse
import contextlib
import fcntl
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys

from profile_store import Profile, KEY_FILE, key_file

HERE = Path(__file__).resolve().parent
ICONS = HERE / "icons" if (HERE / "icons").is_dir() else HERE.parent / "launcher-ui/icons"
BROWSERS = {"firefox": "Firefox ESR", "tor": "Tor Browser", "chrome": "Chrome",
            "librewolf": "LibreWolf", "waterfox": "Waterfox", "brave": "Brave", "zen": "Zen"}
STAGES = {"START": "Запускаем QEMU…", "KERNEL": "Запускаем ядро Linux…",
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


def session_env(personal, browser=None):
    env = os.environ.copy()
    for name in ("POCKETOS_TEMP_INITRD", "POCKETOS_PROFILE_PIPE", "POCKETOS_PROFILE_NEW", "POCKETOS_BROWSER"):
        env.pop(name, None)
    if personal:
        env["POCKETOS_PROFILE_PIPE"] = KEY_FILE
        env["POCKETOS_PROFILE_NEW"] = "1" if personal.needs_setup else "0"
    if browser:
        env["POCKETOS_BROWSER"] = browser
    return env


def ram_initrd(root, password):
    """Add a per-boot newc entry before the normal compressed initramfs."""
    hashed = subprocess.check_output(["openssl", "passwd", "-6", "-stdin"],
                                     input=password.encode("utf-8") + b"\n").strip()
    if not hashed.startswith(b"$6$") or b"\n" in hashed or b":" in hashed:
        raise ValueError("Не удалось подготовить пароль KDE.")
    stream = os.fdopen(os.memfd_create("PocketOS-boot", os.MFD_CLOEXEC), "w+b")
    for number, (name, data) in enumerate(((b"pocketos-session", hashed), (b"TRAILER!!!", b"")), 1):
        fields = (number, 0o100600, 0, 0, 1, 0, len(data), 0, 0, 0, 0, len(name) + 1, 0)
        stream.write(b"070701" + b"".join(b"%08x" % value for value in fields) + name + b"\0")
        stream.write(bytes(-stream.tell() % 4))
        stream.write(data)
        stream.write(bytes(-stream.tell() % 4))
    with (root / "system/initrd.img").open("rb") as base:
        shutil.copyfileobj(base, stream)
    stream.seek(0)
    return stream


def run_vm(command, profile, secret, browser, show=print):
    env = session_env(profile, browser)
    if profile:
        source = key_file(secret)
    elif secret:
        root = Path(command[command.index("--root") + 1])
        source = ram_initrd(root, secret)
        env["POCKETOS_TEMP_INITRD"] = "1"
    else:
        source = open(os.devnull, "rb")
    with source as stream:
        process = subprocess.Popen(command, stdin=stream, stdout=subprocess.PIPE,
                                   env=env, text=True, start_new_session=True)
        try:
            for line in process.stdout:
                if not line.startswith("UI:"):
                    continue
                stage = line.strip()[3:]
                if stage == "PROFILE" and profile:
                    profile.initialized()
                show(STAGES.get(stage, stage))
            if process.wait():
                raise RuntimeError("Ошибка запуска QEMU. Проверьте комплект, доступ к GTK и свободную память.")
        finally:
            if process.poll() is None:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGTERM)
                process.wait()


class Wizard:
    def __init__(self):
        try:
            import gi
            gi.require_version("Gtk", "3.0")
        except (ImportError, ValueError):
            raise RuntimeError("Установите Python PyGObject и GTK 3 или используйте --temporary.") from None
        from gi.repository import Gtk
        if not Gtk.init_check()[0]:
            raise RuntimeError("Требуется графический сеанс Linux.")
        self.gtk = Gtk
        self.window = Gtk.Dialog(title="PocketOS", modal=True)
        self.window.set_default_size(510, -1)
        self.window.set_position(Gtk.WindowPosition.CENTER)
        self.window.set_border_width(18)
        self.box = self.window.get_content_area()
        self.box.set_spacing(12)

    def label(self, text):
        label = self.gtk.Label(label=text, xalign=0, wrap=True, max_width_chars=58)
        self.box.add(label)
        return label

    def start(self, command, profile, secret, browser):
        from gi.repository import GLib
        from threading import Thread

        self.window.hide()
        progress = self.gtk.Window(title="PocketOS")
        progress.set_border_width(24)
        progress.set_position(self.gtk.WindowPosition.CENTER)
        progress.set_default_size(360, -1)
        progress.connect("delete-event", lambda *_: True)
        label = self.gtk.Label(label="Подготовка системы…")
        progress.add(label)
        progress.show_all()
        error = []

        def display(stage):
            if stage == STAGES["READY"]:
                progress.hide()
            else:
                label.set_text(stage)
            return False

        def worker():
            try:
                run_vm(command, profile, secret, browser, lambda text: GLib.idle_add(display, text))
            except Exception as exc:
                error.append(exc)
            finally:
                GLib.idle_add(self.gtk.main_quit)

        thread = Thread(target=worker)
        thread.start()
        self.gtk.main()
        thread.join()
        progress.destroy()
        if error:
            raise error[0]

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

    def temporary_password(self):
        gtk = self.gtk
        self.label("Пароль блокировки экрана KDE · по желанию")
        self.label("Действует только до выключения. Личный профиль остаётся закрытым. Чтобы продолжить без пароля, нажмите «Пропустить».")
        first = gtk.Entry(visibility=False, placeholder_text="Пароль на этот сеанс")
        second = gtk.Entry(visibility=False, placeholder_text="Повторите пароль")
        self.box.add(first)
        self.box.add(second)
        status = self.label("")
        skip = self.window.add_button("Пропустить", gtk.ResponseType.NO)
        submit = self.window.add_button("Далее", gtk.ResponseType.OK)
        second.connect("activate", lambda _: submit.clicked())
        self.window.show_all()
        first.grab_focus()
        try:
            while True:
                answer = self.window.run()
                if answer == gtk.ResponseType.NO:
                    return None
                if answer != gtk.ResponseType.OK:
                    raise SystemExit(0)
                value = first.get_text()
                if not 8 <= len(value.encode()) <= 128 or "\n" in value or "\r" in value:
                    status.set_text("Введите от 8 до 128 байт без переноса строки.")
                elif value != second.get_text():
                    status.set_text("Пароли не совпадают.")
                else:
                    return value
        finally:
            first.set_text("")
            second.set_text("")
            for widget in self.box.get_children():
                widget.destroy()
            skip.destroy()
            submit.destroy()

    def login(self, profile):
        gtk = self.gtk
        self.label("Создание личного диска · 3 ГиБ" if profile.new else "Вход в личный профиль")
        password = gtk.Entry(visibility=False, activates_default=False, placeholder_text="Пароль")
        self.box.add(password)
        confirm = gtk.Entry(visibility=False, activates_default=False, placeholder_text="Повторите пароль")
        erase = gtk.CheckButton(label="Удалить личный диск после 10 ошибок входа подряд")
        if profile.new:
            self.label("Минимум 12 символов. Восстановление пароля недоступно.")
            self.box.add(confirm)
            self.box.add(erase)
        status = self.label("")
        submit = self.window.add_button("Создать профиль" if profile.new else "Войти", gtk.ResponseType.OK)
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
    if "gtk" not in backends.split():
        raise RuntimeError("Установите модуль GTK для QEMU (qemu-ui-gtk или qemu-system-gui).")
    accelerator, advice = kvm_status()
    if args.doctor:
        print("Ускорение:", accelerator, advice)
        return subprocess.call(command, env=session_env(None))
    command += ["--accel", accelerator.lower()]
    if accelerator == "TCG":
        command += ["--cpus", "2"]
        print("Программная эмуляция TCG: возможны задержки. " + advice, file=sys.stderr)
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
            profile = secret = browser = None
            if mode == "personal":
                lock = stack.enter_context(open(root / "profile.lock", "a+b", opener=lambda p, f: os.open(p, f | os.O_NOFOLLOW, 0o600)))
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    raise RuntimeError("Профиль уже открыт.") from None
                profile = Profile(root)
                secret = ui.login(profile)
                if profile.needs_setup:
                    browser = ui.choose("Браузер при первом запуске\nFirefox ESR доступен без сети. Остальные загрузятся из Flathub. Для Tor используется Tor Browser Launcher.", BROWSERS, True)
            if mode == "temporary":
                secret = ui.temporary_password()
                browser = ui.choose("Браузер на этот сеанс\nFirefox ESR уже установлен. Остальные загрузятся из сети и исчезнут после выключения.", BROWSERS, True)
                if browser != "firefox":
                    command += ["--memory", "8192"]
            ui.start(command, profile, secret, browser)
        notice = ui.gtk.MessageDialog(buttons=ui.gtk.ButtonsType.OK,
                                      text="Сеанс завершён. После закрытия окна безопасно извлеките флешку.")
        notice.run()
        notice.destroy()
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
