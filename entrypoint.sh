#!/bin/sh
# Starts the bgutil PO Token provider's HTTP server (localhost:4416) in the
# background, then runs the bot. yt-dlp's bgutil-ytdlp-pot-provider plugin
# finds the server at that default address automatically — no extra
# extractor-args needed in cogs/music.py.
#
# If the PO token server fails to start for any reason, don't take the whole
# bot down with it: log it and continue. yt-dlp still works without a PO
# token for clients that don't require one (it just loses the extra
# reliability this is meant to add).
set -e

node /opt/bgutil-ytdlp-pot-provider/server/build/main.js &
POT_PID=$!
echo "[entrypoint] Started bgutil PO Token provider (pid $POT_PID) on 127.0.0.1:4416"

cleanup() {
    kill "$POT_PID" 2>/dev/null || true
}
trap cleanup EXIT INT TERM

exec python bot.py
