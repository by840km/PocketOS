"""Replace just the init executable of PocketOS's gzip/newc RAM root."""
import gzip
from pathlib import Path
import sys


def update(image, content):
    archive = gzip.decompress(image)
    offset = 0
    while offset + 110 <= len(archive):
        header = bytearray(archive[offset:offset+110])
        if header[:6] != b"070701":
            raise ValueError("Ожидается initrd PocketOS в формате cpio newc")
        length = int(header[54:62], 16)
        name_end = offset + 110 + int(header[94:102], 16)
        name = archive[offset+110:name_end-1]
        begin = (name_end + 3) & ~3
        end = (begin + length + 3) & ~3
        if name == b"TRAILER!!!":
            break
        if name in (b"init", b"./init"):
            if b"pocketos.profile=1" not in archive[begin:begin+length]:
                raise ValueError("Нужен образ PocketOS с поддержкой личного диска (beta.2).")
            header[54:62] = b"%08x" % len(content)
            data = archive[:offset] + header + archive[offset+110:begin] + content
            return gzip.compress(data + bytes(-len(content) % 4) + archive[end:], mtime=0)
        offset = end
    raise ValueError("В initrd отсутствует init")


if __name__ == "__main__":
    target = Path(sys.argv[1])
    script = Path(__file__).resolve().parents[1] / "system/ramroot/init"
    target.write_bytes(update(target.read_bytes(), script.read_bytes()))
