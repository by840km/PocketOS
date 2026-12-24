#!/bin/bash
# Build a Linux directory from the shared Debian guest, never from a user's profile.
set -euo pipefail
cd "$(dirname "$0")/.."
dest=${2:-dist/PocketOS}
source_dir=${1:-system}
if [[ -e "$dest" ]]; then
    echo "Каталог $dest уже существует. Выберите новую папку для сборки." >&2
    exit 1
fi
cargo build --offline --release -p pocketos-launcher
mkdir -p "$(dirname "$dest")"
stage=$(mktemp -d "$(dirname "$dest")/.linux-build.XXXXXXXX")
trap 'rm -rf -- "$stage"' EXIT
mkdir -p "$stage/PocketOS/system" "$stage/PocketOS/icons"
out=$stage/PocketOS
install -m 755 target/release/PocketOS "$out/pocketos-core"
install -m 755 linux/PocketOS.sh "$out/"
install -m 644 linux/pocketos.py linux/profile_store.py README.md LICENSE THIRD_PARTY.md "$out/"
install -m 644 launcher-ui/icons/browser-*.png "$out/icons/"
if [[ -d "$source_dir" ]]; then
    for name in vmlinuz initrd.img pocketos.qcow2; do
        test -s "$source_dir/$name" || { echo "Не найден $source_dir/$name" >&2; exit 1; }
        cp --reflink=auto --sparse=always "$source_dir/$name" "$out/system/"
    done
else
    python3 - "$source_dir" "$out/system" <<'PY'
import pathlib, shutil, sys, zipfile
with zipfile.ZipFile(sys.argv[1]) as archive:
    for name in ("vmlinuz","initrd.img","pocketos.qcow2"):
        with archive.open("PocketOS/system/" + name) as src, (pathlib.Path(sys.argv[2]) / name).open("xb") as dst:
            shutil.copyfileobj(src, dst, 1024*1024)
PY
fi
python3 packaging/update-linux-initrd.py "$out/system/initrd.img"
"$out/PocketOS.sh" --doctor
mv -T "$out" "$dest"
echo "Готово: $dest/PocketOS.sh"
