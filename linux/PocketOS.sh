#!/bin/sh
set -eu
base=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd -P)
# GTK 3 can exit when wl_display_flush reports EAGAIN under rapid redraw.
# Prefer XWayland on niri if available. Honour an explicit backend selection.
if [ -z "${GDK_BACKEND:-}" ] && [ -n "${DISPLAY:-}" ] && [ -n "${WAYLAND_DISPLAY:-}" ]; then
    case "${XDG_CURRENT_DESKTOP:-}" in
        *niri*|*Niri*) export GDK_BACKEND=x11,wayland ;;
    esac
fi
exec python3 -uEBs "$base/pocketos.py" "$@"
