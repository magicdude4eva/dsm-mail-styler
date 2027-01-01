#!/bin/sh
#------------------------------------------------------------------------------
# DSM Mail Styler - setup
#
# Asks for a folder and the address of your NAS, downloads the script and shows
# which mails your NAS sends. It does not change any mail. Run it again to
# update the script: config.json and backups/ are kept.
#
# On the NAS, as root:
#   curl -fsSL https://github.com/magicdude4eva/dsm-mail-styler/releases/latest/download/install.sh | sudo sh
#------------------------------------------------------------------------------
SOURCE=${DSM_MAIL_STYLER_SOURCE:-https://github.com/magicdude4eva/dsm-mail-styler/releases/latest/download}
NAME=dsm_mail_styler.py
ACLTOOL=/usr/syno/bin/synoacltool

die() { echo "ERROR: $*" >&2; exit 1; }

# The answers come from the terminal, because stdin can be the download.
ask() {
    printf '%s' "$1" > /dev/tty
    IFS= read -r answer < /dev/tty || die "No answer. Nothing more was done."
}

# Print who, besides root and administrators, a Synology ACL lets change $1.
# The permission bits do not show this. An entry without a name belongs to a
# deleted account and is ignored.
acl_writers() {
    [ -x "$ACLTOOL" ] || return 0
    "$ACLTOOL" -get "$1" 2>/dev/null |
        sed -n 's/^[^]]*\] \([a-z_]*\):\([^:]*\):allow:\([^:]*\):.*/\1:\3:\2/p' |
        while IFS=: read -r kind perm name; do
            case $perm in *[wpdDCo]*) ;; *) continue ;; esac
            case $kind:$name in
                owner:*|user:|user:root|group:administrators) continue ;;
                user:*) case " $(id -Gn "$name" 2>/dev/null) " in *" administrators "*) continue ;; esac ;;
            esac
            echo "$kind:$name"
        done
}

# Print the first folder on the way to $1 that others than root may change.
unsafe() {
    part=$1
    while [ "$(dirname "$part")" != / ]; do
        if [ -e "$part" ] && [ -n "$(find "$part" -prune \( -perm -0002 -o ! -user root -o \( -perm -0020 ! -group root \) \))$(acl_writers "$part")" ]; then
            echo "$part"
            return
        fi
        part=$(dirname "$part")
    done
}

# Set $default: the current folder if it fits, otherwise a suggestion.
choose_default() {
    here=$(pwd -P)
    why=
    case $here in
        /volume[0-9]*/?*)
            if [ -f "$here/$NAME" ]; then
                default=$here
                return
            elif [ -f "$here/dsm-mail-styler/$NAME" ]; then
                default=$here/dsm-mail-styler
                return
            elif [ -n "$(unsafe "$here")" ]; then
                why="other users may be able to change it"
            elif [ -e "$here/config.json" ] || [ -e "$here/backups" ]; then
                why="it has a config.json or backups of something else"
            fi ;;
        *) why="it is not a folder on a volume" ;;
    esac
    default=$here
    if [ -n "$why" ]; then
        echo "The current folder $here does not fit: $why."
        for v in /volume[0-9]*; do [ -d "$v" ] && break; done
        default=$v/scripts/dsm-mail-styler
    fi
}

# In a function, so that a download that breaks off runs nothing.
main() {
    echo "DSM Mail Styler - setup"
    echo
    [ "$(id -u)" = 0 ] || die "Run this as root (sudo)."
    [ -f /etc/synoinfo.conf ] || die "This is not a Synology NAS. Run it on the NAS."
    python3 -I -c 'import sys; sys.exit(sys.version_info < (3, 8))' 2>/dev/null || die "Python 3.8 or newer is needed."
    ( : < /dev/tty ) 2>/dev/null || die "No terminal to ask questions in. With ssh, add -t."

    choose_default
    ask "Install folder [$default]: "
    dir=${answer:-$default}
    dir=${dir%/}
    case $dir in
        /volume[0-9]*/?*) ;;
        *) die "Use a full path on a volume, such as /volume1/scripts/dsm-mail-styler." ;;
    esac
    case $dir/ in */../*|*/./*) die "Use a path without '.' or '..'." ;; esac
    volume=/$(echo "$dir" | cut -d/ -f2)
    [ -d "$volume" ] || die "$volume does not exist."

    # The script runs as root, so nobody else should be able to replace it.
    open=$(unsafe "$dir")
    if [ -n "$open" ]; then
        echo "WARNING: other users may be able to change $open."
        ask "The script runs as root. Install there anyway? [y/N]: "
        case $answer in y|Y|yes) ;; *) die "Nothing was installed." ;; esac
    fi

    if [ ! -d "$dir" ]; then
        ask "$dir does not exist. Create it? [Y/n]: "
        case $answer in ''|y|Y|yes) ;; *) die "Nothing was installed." ;; esac
        ( umask 022; mkdir -p "$dir" ) || die "Cannot create $dir."
    fi

    new=$dir/.$NAME.new
    trap 'rm -f "$new"' EXIT
    echo "Downloading $NAME ..."
    curl -fsSL "$SOURCE/$NAME" -o "$new" || die "The download failed."
    python3 -I -c 'import ast, sys; ast.parse(open(sys.argv[1], encoding="utf-8").read())' "$new" 2>/dev/null \
        && grep -q '^VERSION = ' "$new" || die "The download is damaged."
    chown root:root "$new" && chmod 755 "$new" && mv -f "$new" "$dir/$NAME" || die "Cannot write to $dir."

    if [ -f "$dir/config.json" ]; then
        echo "Keeping the settings in $dir/config.json"
    else
        while :; do
            ask "Address of DSM for the buttons in the mails, e.g. https://nas.example.com (empty: no buttons): "
            [ -n "$answer" ] || break
            python3 -I - "$answer" "$dir/config.json" <<'PY' && break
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
