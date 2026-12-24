"""Create the USB archive from a built Linux runtime, excluding session data."""
import argparse
import hashlib
from pathlib import Path
import zipfile


def package(runtime, output):
    # Do not accidentally include a profile or the user's local files on re-pack.
    files = ["PocketOS.sh", "pocketos-core", "pocketos.py", "profile_store.py",
             "README.md", "LICENSE", "THIRD_PARTY.md", "system/vmlinuz",
             "system/initrd.img", "system/pocketos.qcow2"]
    files.extend("icons/" + p.name for p in sorted(Path("launcher-ui/icons").glob("browser-*.png")))
    if len(files) != 17:
        raise ValueError("Expected seven browser icons")
    for name in files:
        path = runtime / name
        if not path.is_file() or path.is_symlink() or path.stat().st_size == 0:
            raise ValueError("Missing or invalid runtime file: " + name)
    output.mkdir(parents=True, exist_ok=True)
    target = output / "PocketOS-0.4.0-beta.2-linux-x86_64-usb.zip"
    with zipfile.ZipFile(target, "x", compression=zipfile.ZIP_DEFLATED, compresslevel=1) as archive:
        for name in files:
            archive.write(runtime / name, "PocketOS/" + name)
    with zipfile.ZipFile(target) as archive:
        damaged = archive.testzip()
        if damaged:
            raise ValueError("Archive verification failed: " + damaged)
    if target.stat().st_size >= 2**31:
        raise ValueError("Archive exceeds the GitHub single-file limit")
    with target.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    (output / "SHA256SUMS.txt").write_text(f"{digest}  {target.name}\\n", encoding="ascii")
    print(target.name, target.stat().st_size, digest)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--runtime", type=Path, default=Path("dist/PocketOS"))
    parser.add_argument("--out", type=Path, default=Path("dist/linux-release"))
    args = parser.parse_args()
    package(args.runtime, args.out)
