#!/bin/sh
#------------------------------------------------------------------------------
# DSM Mail Styler - setup
#
# Asks for a folder and the address of your NAS, downloads the script and shows
# which mails your NAS sends. It does not change any mail. Run it again to
# update the script: config.json and backups/ are kept.
#
# On the NAS, as root:
#   curl -fsSL https://raw.githubusercontent.com/magicdude4eva/dsm-mail-styler/main/install.sh | sudo sh
#------------------------------------------------------------------------------
SOURCE=${DSM_MAIL_STYLER_SOURCE:-https://raw.githubusercontent.com/magicdude4eva/dsm-mail-styler/main}
NAME=dsm_mail_styler.py

die() { echo "ERROR: $*" >&2; exit 1; }

# The answers come from the terminal, because stdin can be the download.
ask() {
    printf '%s' "$1" > /dev/tty
    IFS= read -r answer < /dev/tty || die "No answer. Nothing more was done."
}

# In a function, so that a download that breaks off runs nothing.
main() {
    echo "DSM Mail Styler - setup"
    echo
    [ "$(id -u)" = 0 ] || die "Run this as root (sudo)."
    [ -f /etc/synoinfo.conf ] || die "This is not a Synology NAS. Run it on the NAS."
    python3 -c 'import sys; sys.exit(sys.version_info < (3, 8))' 2>/dev/null || die "Python 3.8 or newer is needed."
    ( : < /dev/tty ) 2>/dev/null || die "No terminal to ask questions in. With ssh, add -t."

    default=/volume1/scripts/dsm-mail-styler
    ask "Install folder [$default]: "
    dir=${answer:-$default}
    dir=${dir%/}
    case $dir in
        /volume[0-9]*/?*) ;;
        *) die "Use a full path on a volume, such as $default." ;;
    esac
    case $dir/ in */../*|*/./*) die "Use a path without '.' or '..'." ;; esac
    volume=/$(echo "$dir" | cut -d/ -f2)
    [ -d "$volume" ] || die "$volume does not exist."

    # The script runs as root, so nobody else should be able to replace it.
    part=$dir
    while [ "$part" != "$volume" ]; do
        if [ -e "$part" ] && [ -n "$(find "$part" -prune \( -perm -0002 -o ! -user root \))" ]; then
            echo "WARNING: other users may be able to change $part."
            ask "The script runs as root. Install there anyway? [y/N]: "
            case $answer in y|Y|yes) break ;; *) die "Nothing was installed." ;; esac
        fi
        part=$(dirname "$part")
    done

    if [ ! -d "$dir" ]; then
        ask "$dir does not exist. Create it? [Y/n]: "
        case $answer in ''|y|Y|yes) ;; *) die "Nothing was installed." ;; esac
        ( umask 022; mkdir -p "$dir" ) || die "Cannot create $dir."
    fi

    new=$dir/.$NAME.new
    trap 'rm -f "$new"' EXIT
    echo "Downloading $NAME ..."
    curl -fsSL "$SOURCE/$NAME" -o "$new" || die "The download failed."
    python3 -c 'import ast, sys; ast.parse(open(sys.argv[1], encoding="utf-8").read())' "$new" 2>/dev/null \
        && grep -q '^VERSION = ' "$new" || die "The download is damaged."
    chown root:root "$new" && chmod 755 "$new" && mv -f "$new" "$dir/$NAME" || die "Cannot write to $dir."

    if [ -f "$dir/config.json" ]; then
        echo "Keeping the settings in $dir/config.json"
    else
        while :; do
            ask "Address of DSM for the buttons in the mails, e.g. https://nas.example.com (empty: no buttons): "
            [ -n "$answer" ] || break
            python3 - "$answer" "$dir/config.json" <<'PY' && break
import json, re, sys
url, path = sys.argv[1].strip(), sys.argv[2]
if not re.match(r"https?://[^\s\"'<>%]+$", url):
    sys.exit("Start with http:// or https://, without spaces.")
with open(path, "w", encoding="utf-8") as f:
    json.dump({"url": url}, f, indent=2)
    f.write("\n")
PY
        done
    fi

    echo "Installed in $dir"
    echo
    "$dir/$NAME" list || exit 1
    echo
    echo "No mail was changed. Next, as root:"
    echo "  $dir/$NAME preview -o $dir/preview.html"
    echo "  $dir/$NAME apply"
}

main
