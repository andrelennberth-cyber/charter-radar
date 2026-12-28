#!/bin/bash
# Körs av GitHub. Låser resedatan och prisdatabasen med RADAR_PASSWORD.
set -euo pipefail
: "${RADAR_PASSWORD:?RADAR_PASSWORD saknas}"
[ "${#RADAR_PASSWORD}" -ge 14 ] || { echo "RADAR_PASSWORD måste ha minst 14 tecken" >&2; exit 1; }
crypt() { openssl enc -aes-256-cbc -pbkdf2 -iter 600000 -md sha256 -pass env:RADAR_PASSWORD "$@"; }
case "$1" in
  restore)
    # Saknas grenen är det första körningen. Alla andra fel stoppar, så att historiken aldrig skrivs över.
    rc=0; git ls-remote --exit-code --heads origin data >/dev/null || rc=$?
    if [ $rc -eq 2 ]; then echo "Ingen sparad historik än"; exit 0; fi
    [ $rc -eq 0 ]
    git fetch --depth 1 origin data
    git show FETCH_HEAD:priser.enc > priser.enc
    crypt -d -in priser.enc | gunzip > priser.db ;;
  site)
    crypt -salt -in site/data.json -out site/data.enc
    rm site/data.json ;;
  save)
    sqlite3 priser.db "PRAGMA integrity_check" | grep -qx ok
    gzip -9c priser.db | crypt -salt -out priser.enc
    t=$(mktemp -d); cp priser.enc "$t/"; url=$(git remote get-url origin); auth=$(git config --get http.https://github.com/.extraheader || true)
    cd "$t"; git init -q -b data; git add priser.enc
    git -c user.name=charter-radar -c user.email=charter-radar@users.noreply.github.com commit -qm "Prishistorik"
    git ${auth:+-c http.https://github.com/.extraheader="$auth"} push -qf "$url" data ;;
esac
