"""Portable POS1 login state shared with the Windows launcher."""
import base64
import hashlib
import hmac
import os
import struct
import subprocess
import tempfile
import time
from pathlib import Path

AUTO_ERASE, NEW = 1, 2
FLAGS, FAILURES, DEADLINE, PAYLOAD = 84, 85, 86, 94
KEY_FILE = "/proc/self/fd/0"


def utc_ticks():
    return 621355968000000000 + time.time_ns() // 100


def key_file(secret):
    # QEMU opens this anonymous memory file again on each graphics retry.
    stream = os.fdopen(os.memfd_create("PocketOS", os.MFD_CLOEXEC), "w+b")
    stream.write(secret)
    stream.seek(0)
    return stream


def header(path):
    if path.is_symlink() or not path.is_file():
        raise ValueError("Личный диск отсутствует или подменён.")
    with path.open("rb") as disk:
        data = disk.read(4096)
    if len(data) != 4096 or not data.startswith(b"LUKS\xba\xbe"):
        raise ValueError("Неверный заголовок личного диска.")
    return hashlib.sha256(data).digest()


class Profile:
    def __init__(self, root):
        self.root = Path(root)
        self.disk = self.root / "profile.luks"
        self.state = self.root / "profile.dat"
        if self.state.is_symlink() or self.disk.is_symlink():
            raise ValueError("Для профиля нужны обычные файлы.")
        self.new = not self.disk.exists() and not self.state.exists()
        if self.new:
            self.data = bytearray(PAYLOAD)
            self.data[:4] = b"POS1"
            self.data[4:20] = os.urandom(16)
            self.data[FLAGS] = NEW
        else:
            if self.state.stat().st_size != PAYLOAD + 32:
                raise ValueError("Неверный размер profile.dat.")
            raw = self.state.read_bytes()
            self.data = bytearray(raw[:PAYLOAD])
            if (self.data[:4] != b"POS1" or self.data[FLAGS] > 3 or
                    self.data[FAILURES] > 10 or
                    not hmac.compare_digest(hashlib.sha256(self.data).digest(), raw[PAYLOAD:])):
                raise ValueError("Повреждены настройки профиля.")
            self.check_disk()

    @property
    def needs_setup(self):
        return bool(self.data[FLAGS] & NEW)

    def check_disk(self):
        if not hmac.compare_digest(header(self.disk), self.data[52:84]):
            raise ValueError("Диск и настройки принадлежат разным профилям.")

    def save(self):
        with tempfile.NamedTemporaryFile(dir=self.root, prefix="profile.dat.", delete=False) as out:
            out.write(self.data + hashlib.sha256(self.data).digest())
            out.flush()
            os.fsync(out.fileno())
        os.replace(out.name, self.state)
        fd = os.open(self.root, os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)

    def remaining(self):
        until = struct.unpack_from("<q", self.data, DEADLINE)[0]
        return max(0, (until - utc_ticks() + 9999999) // 10000000)

    def login(self, password, erase=False):
        if self.data[FAILURES] == 10 and self.data[FLAGS] & AUTO_ERASE:
            raise ValueError("Автостирание было прервано. Проверьте копию профиля.")
        if self.remaining() or not password:
            return None
        key = hashlib.pbkdf2_hmac("sha256", password.encode(), self.data[4:20], 600000)
        verifier = hmac.digest(key, b"PocketOS login v1", "sha256")
        if not self.new and not hmac.compare_digest(verifier, self.data[20:52]):
            count = min(10, self.data[FAILURES] + 1)
            self.data[FAILURES] = count
            if count >= 5:
                until = utc_ticks() + 600000000 * (1 << (count - 5))
                struct.pack_into("<q", self.data, DEADLINE, until)
            self.save()
            if count == 10 and self.data[FLAGS] & AUTO_ERASE:
                self.check_disk()
                self.disk.unlink()
                self.state.unlink()
                raise ValueError("Личный диск PocketOS удалён после 10 ошибок входа.")
            return None
        secret = base64.b64encode(key)
        if self.new:
            if len(password.encode("utf-16-le")) < 24:
                raise ValueError("Нужен пароль от 12 символов.")
            self.data[20:52] = verifier
            if erase:
                self.data[FLAGS] |= AUTO_ERASE
            with tempfile.TemporaryDirectory(dir=self.root) as tmp, key_file(secret) as stream:
                image = Path(tmp) / "home.luks"
                subprocess.run(["qemu-img", "create", "--object", "secret,id=profile,file=" + KEY_FILE,
                                "-f", "luks", "-o", "key-secret=profile", str(image), "3G"],
                               stdin=stream, check=True, timeout=120)
                self.data[52:84] = header(image)
                if self.disk.exists() or self.state.exists():
                    raise ValueError("Профиль уже существует.")
                image.rename(self.disk)
            self.new = False
        self.data[FAILURES:PAYLOAD] = bytes(9)
        self.save()
        return secret

    def initialized(self):
        if self.data[FLAGS] & NEW:
            self.data[FLAGS] &= ~NEW
            self.save()
