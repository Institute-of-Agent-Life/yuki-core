#!/bin/sh
# The Bot container's entry point: upstream 4.2.1's scripts/start.sh for the Rust Host.
# It runs as root only to hand the mounted directories to the account the Host runs as.
set -eu

app=/app
bundled=/usr/local/share/yuki
gateway_scripts=/run/yuki-snowluma-runtime

yuki_uid=${YUKI_RUNTIME_UID:-10001}
yuki_gid=${YUKI_RUNTIME_GID:-10001}
data="$app/data"
cd "$app"

# Compose passes the proxy variables itself. A start with only a .env takes those from it, before
# anything else runs, and exports nothing else the file holds.
if [ -f .env ]; then
    exports=$(python -P -c '
import os, shlex
from yuki.http_environment import load_http_environment
known = set(os.environ)
load_http_environment()
for name in sorted(set(os.environ) - known):
    print(f"export {name}={shlex.quote(os.environ[name])}")
')
    eval "$exports"
fi

# The Host never opens upstream's database, and an empty one beside it would look like lost memory.
# `upgrade` takes the directory over, or names what it cannot carry over and changes nothing. It also
# decides whether a model file Python Yuki never used needs its new form.
models=${MODEL_PROFILES_FILE:-webui-config/model_profiles.toml}
asked=
# What an earlier upgrade left is looked at too, when the database and the model file are gone.
for item in \
    "$data/yuki.db" \
    "$data/yuki.db.application.lock" \
    "$models" \
    "$data/.python-upgrade.json" \
    "$data"/.python-upgrade-*; do
    if [ -e "$item" ]; then asked=yes; fi
done
if [ -n "$asked" ]; then
    taken=$(yuki-core --data "$data" upgrade --deployment-root "$app")
    # Going on would give this directory a new, empty Host that every later upgrade leaves alone.
    # The answer also holds names and settings of the deployment, so the log gets its status and how much there
    # was. The names are in the file it gives as left_out_in, which only the Host's account reads.
    state=$(printf '%s' "$taken" | python -P -c '
import json, re, sys
answer = json.load(sys.stdin)
status = str(answer.get("status", ""))
shown = {"status": status if re.fullmatch("[a-z_]+", status) else "", "left_out": len(answer.get("left_out") or [])}
named = str(answer.get("left_out_in", ""))
if re.fullmatch("data/[a-z.-]+", named):
    shown["left_out_in"] = named
if answer.get("replayed") is True:
    shown["replayed"] = True
live = answer.get("live")
tables = list(((live if isinstance(live, dict) else {}).get("tables") or {}).values())
if tables:
    shown["tables"], shown["rows"] = len(tables), sum(table["rows"] for table in tables)
    shown["taken_over"] = {}
    for table in tables:
        for what, count in (table.get("taken_over") or {}).items():
            shown["taken_over"][what] = shown["taken_over"].get(what, 0) + count
print(shown["status"], json.dumps(shown))
')
    printf '%s\n' "${state#* }"
    state=${state%% *}
    case "$state" in
        waiting_for_the_python_bot_to_stop)
            printf '%s\n' "The Python Bot of this deployment still runs. Stop it, then start this one." >&2
            exit 1 ;;
        data_directory_busy)
            printf '%s\n' "Another process uses the data directory of this deployment. Stop it, then start this one." >&2
            exit 1 ;;
    esac
fi
# The upgrade's own model file. The one the previous image reads stays as it is.
if [ -f "$app/webui-config/yuki-core/model_profiles.toml" ]; then
    # The credentials of commands stay beside the operator's own model file, where the previous image saved them.
    YUKI_COMMAND_SECRETS_BESIDE=$models
    export YUKI_COMMAND_SECRETS_BESIDE
    MODEL_PROFILES_FILE="$app/webui-config/yuki-core/model_profiles.toml"
    export MODEL_PROFILES_FILE
fi

# A TOML string.
quoted() {
    printf '"%s"' "$(printf '%s' "$1" | sed 's/[\\"]/\\&/g')"
}
# A deployment path as the data directory names it.
from_data() {
    case "$1" in
        /*) quoted "$1" ;;
        *) quoted "../$1" ;;
    esac
}
# The model file replaces protocol, endpoint, model and output limit at every start.
profile() {
    printf '%s\n' "profile_task = \"$1\"" 'endpoint = "http://127.0.0.1:9/v1/chat/completions"' \
        'model = "model-profiles"' 'name = "Yuki"' "timezone = $(quoted "${DEFAULT_TIMEZONE:-Asia/Shanghai}")" \
        'merge_ms = 450' 'root_slots = 64' 'max_input_units = 4000000' 'max_output = 32768' 'allow_remote = true'
}
# The settings `yuki setup desktop-configure` writes, for a deployment started without it.
settings() {
    models=${MODEL_PROFILES_FILE:-webui-config/model_profiles.toml}
    printf '%s\n' 'format_version = 1' 'listen = "0.0.0.0:8080"'
    if [ -n "${CONTROL_OPERATORS_FILE:-}" ]; then
        printf 'operator_registry_file = %s\n' "$(from_data "$CONTROL_OPERATORS_FILE")"
    fi
    if [ -f "$models" ]; then
        printf 'model_profiles_file = %s\n' "$(from_data "$models")"
    fi
    printf '\n%s\n' '[memory]' 'mode = "lexical-only"'
    if [ -f "$models" ]; then
        printf '\n[main]\n'
        profile chat_agent
        printf '\n[extraction]\nmode = "function_tool"\n\n[extraction.profile]\n'
        profile memory_extraction
    fi
}

mkdir -p "$data" "$app/workspace" "$app/social-transfer" "$app/character" "$app/webui-config"
# An upgrade has already made the store, and still needs its settings.
if [ ! -e "$data/yuki.toml" ] && { [ ! -e "$data/core.sqlite" ] || [ -e "$data/.python-upgrade.json" ]; }; then
    settings > "$data/.yuki.toml.new"
    chmod 600 "$data/.yuki.toml.new"
    mv "$data/.yuki.toml.new" "$data/yuki.toml"
fi
# One persona file counts: the one SOUL_FILE names, else data/SOUL.md. A second, different copy is
# kept and named, never merged.
if [ -n "${SOUL_FILE:-}" ]; then
    if [ ! -e "$SOUL_FILE" ]; then
        soul="$data/SOUL.md"
        [ -f "$soul" ] || soul="$bundled/SOUL.md"
        mkdir -p "$(dirname "$SOUL_FILE")"
        cp "$soul" "$SOUL_FILE.new"
        mv "$SOUL_FILE.new" "$SOUL_FILE"
    elif [ -f "$data/SOUL.md" ] && ! cmp -s "$data/SOUL.md" "$SOUL_FILE"; then
        printf '%s\n' "Two personas differ. The one SOUL_FILE names is used; data/SOUL.md is kept and not used." >&2
    fi
elif [ ! -e "$data/SOUL.md" ]; then
    soul="$app/character/SOUL.md"
    [ -f "$soul" ] || soul="$bundled/SOUL.md"
    cp "$soul" "$data/.SOUL.md.new"
    mv "$data/.SOUL.md.new" "$data/SOUL.md"
fi
# From here on the Host is given what it cannot reach yet: the folders and files it writes, a way to those it
# only reads. Everything beside them keeps its owner and mode, for the previous image and the installer's account.
real_app=$(readlink -f "$app")
say() {
    printf '%s\n' "$*" >&2
}
# Where a path of the deployment really is. Behind a link that leads out of it is somebody else's.
place() {
    found=$(readlink -f "$1") || found=
    case "$found" in
        "$real_app"/?*) printf '%s\n' "$app${found#"$real_app"}" ;;
        *) say "$1 is outside the deployment${found:+, at $found}. Its owner and mode are left alone." ;;
    esac
}
as_host() {
    setpriv --reuid="$yuki_uid" --regid="$yuki_gid" --clear-groups "$@"
}
# Give the Host a whole folder, as upstream does. A mount that refuses is named, and the start goes on.
give() {
    whole=$1
    shift
    chown "$@" || say "$whole keeps its owner. What the Host writes there must be writable for UID $yuki_uid."
}
# Whether the Host can use a path in each of these ways: -r, -w, -x. Then nothing is changed.
able() {
    looked=$1
    shift
    for way in "$@"; do
        as_host test "$way" "$looked" || return 1
    done
}
# Let the Host pass through every directory from the deployment down to this one. A change a mount refuses is
# not the end of the start: what the Host still cannot use is named afterwards.
pass() {
    case "$1" in "$app"/?*) ;; *) return 0 ;; esac
    pass "${1%/*}"
    if ! able "$1" -x && chown ":$yuki_gid" "$1" 2>/dev/null; then
        chmod g+x "$1" 2>/dev/null || true
    fi
}
# Make the Host the owner of a directory it writes in. Being the owner counts by itself: the `yuki` command, run as
# root, leaves its files to whoever owns the directory.
enter() {
    if [ -z "$(find "$1" -prune -user "$yuki_uid")" ] || ! able "$1" -r -w -x; then
        if chown "$yuki_uid" "$1" 2>/dev/null; then
            chmod u+rwx,go+x "$1" 2>/dev/null || true
        fi
        able "$1" -r -w -x ||
            say "The Host cannot write in $1. To change settings there, make it writable for UID $yuki_uid."
    fi
}
shared=
# A directory where the Host replaces its files by renaming new ones, and the names of those files. Whoever had
# the directory can still pass through it to files of its own.
share() {
    folder=$(place "$1")
    shift
    case "$folder" in ''|"$data"|"$data"/*) return 0 ;; esac
    case "$shared" in
        *"|$folder|"*) ;;
        *) shared="$shared|$folder|"
            pass "${folder%/*}"
            enter "$folder" ;;
    esac
    for name in "$@"; do
        if [ -f "$folder/$name" ]; then
            hand "$folder/$name"
        fi
    done
}
# One of the Host's own files.
hand() {
    ways=-r
    case "$1" in *.lock) ways="-r -w" ;; esac
    # shellcheck disable=SC2086
    if able "$1" $ways; then return 0; fi
    file=$(place "$1")
    if [ -n "$file" ]; then
        chown "$yuki_uid" "$file" 2>/dev/null || true
    fi
    # shellcheck disable=SC2086
    able "$1" $ways || unread "$1"
}
# A file the Host only reads.
readable() {
    if [ ! -e "$1" ] || able "$1" -r; then return 0; fi
    file=$(place "$1")
    if [ -n "$file" ]; then
        pass "${file%/*}"
        if ! able "$file" -r && chown ":$yuki_gid" "$file" 2>/dev/null; then
            chmod g+r "$file" 2>/dev/null || true
        fi
    fi
    able "$1" -r || unread "$1"
}
unread() {
    say "The Host cannot read $1. Make it readable for UID $yuki_uid or GID $yuki_gid on the machine that holds it, then start again."
}
character=$(place "$app/character")
if [ -n "$character" ]; then
    give "$character" -R "$yuki_uid:$yuki_gid" "$character"
fi
# The admin API writes platform settings here, and model settings too. After an upgrade the Host has its own model
# file, and the one beside the platforms is the previous image's.
# The credentials of commands are beside whichever model file the environment, yuki.toml or the operator before an
# upgrade names, and in both of these; src/privacy/secrets.rs looks for them in the same places.
configured=
if [ -f "$data/yuki.toml" ]; then
    configured=$(sed -n '/^\[/q; s/^model_profiles_file *= *"\(.*\)" *$/\1/p' "$data/yuki.toml")
fi
case "$configured" in ''|/*) ;; *) configured="$data/$configured" ;; esac
models=${MODEL_PROFILES_FILE:-${configured:-webui-config/model_profiles.toml}}
share "$app/webui-config" platforms.toml platforms.secrets.json \
    command.secrets.json .command.secrets.lock .command.secrets.staged
if [ -d "$app/webui-config/yuki-core" ]; then
    converted=$(place "$app/webui-config/yuki-core")
    if [ -n "$converted" ]; then
        give "$converted" -R "$yuki_uid:$yuki_gid" "$converted"
        shared="$shared|$converted|"
    fi
fi
# The folder of a file a setting names, if it is there and below the deployment's own.
folder_of() {
    case "$1" in
        /*) set -- "${1%/*}" ;;
        */*) set -- "$app/${1%/*}" ;;
        *) return 0 ;;
    esac
    if [ -d "$1" ]; then printf '%s\n' "$1"; fi
}
folder=$(folder_of "$models")
if [ -n "$folder" ]; then
    share "$folder" "${models##*/}" model_profiles.secrets.json \
        command.secrets.json .command.secrets.lock .command.secrets.staged
fi
folder=$(folder_of "${YUKI_COMMAND_SECRETS_BESIDE:-}")
if [ -n "$folder" ]; then
    share "$folder" command.secrets.json .command.secrets.lock .command.secrets.staged
fi
folder=$(folder_of "$configured")
if [ -n "$folder" ]; then
    share "$folder" command.secrets.json .command.secrets.lock .command.secrets.staged
fi
folder=$(folder_of "${PLATFORMS_FILE:-}")
if [ -n "$folder" ]; then
    share "$folder" platforms.toml platforms.secrets.json
fi
if [ -n "$character" ]; then
    chmod 750 "$character" || true
fi
set --
for item in "$app/workspace" "$app/social-transfer"; do
    item=$(place "$item")
    if [ -n "$item" ]; then
        set -- "$@" "$item"
    fi
done
if [ "$#" -gt 0 ]; then
    give "$*" "$yuki_uid:$yuki_gid" "$@"
fi
transfer=$(place "$app/social-transfer" 2>/dev/null)
if [ -n "$transfer" ]; then
    chmod 755 "$transfer" || true
fi
# The memory plugin keeps its job files here and refuses a directory anyone else can read.
if [ -n "${YUKI_MEMORY_WORKFLOW_JOBS:-}" ]; then
    mkdir -p "$YUKI_MEMORY_WORKFLOW_JOBS"
    jobs=$(place "$YUKI_MEMORY_WORKFLOW_JOBS")
    if [ -n "$jobs" ]; then
        chmod 700 "$jobs"
    fi
fi
own_data() {
    if [ -z "$(place "$data")" ]; then return 0; fi
    chown "$yuki_uid:$yuki_gid" "$data"
    set --
    for item in "$data"/* "$data"/.[!.]*; do
        case "${item##*/}" in
            yuki.db|yuki.db[-.]*|web-search-bridge.sqlite3*|participation.sqlite3*) continue ;;
        esac
        if [ -e "$item" ]; then
            set -- "$@" "$item"
        fi
    done
    if [ "$#" -gt 0 ]; then
        chown -R "$yuki_uid:$yuki_gid" "$@"
    fi
}
own_data
# Each file a setting names is looked at by itself, also where its folder has been handled.
for named in "${CONTROL_OPERATORS_FILE:-}" "${SOUL_FILE:-}"; do
    if [ -n "$named" ]; then
        readable "$named"
    fi
done

if [ -d "$gateway_scripts" ]; then
    yuki-core render-snowluma-runtime --output "$gateway_scripts"
fi

case ",${COMPOSE_PROFILES:-}," in
  *,snowluma,*)
    if [ -n "${SNOWLUMA_CONFIG_OUTPUT:-}" ]; then
        mkdir -p "$app/snowluma-data/config"
        snowluma_uid=${SNOWLUMA_UID:-1000}
        snowluma_gid=${SNOWLUMA_GID:-1000}
        case "$snowluma_uid" in
            ''|*[!0-9]*) printf '%s\n' "Invalid SnowLuma UID" >&2; exit 1 ;;
        esac
        case "$snowluma_gid" in
            ''|*[!0-9]*) printf '%s\n' "Invalid SnowLuma GID" >&2; exit 1 ;;
        esac
        yuki-core render-snowluma-config --output "$SNOWLUMA_CONFIG_OUTPUT"
        written=$(place "$app/snowluma-data/config")
        if [ -n "$written" ]; then
            chown -R "$snowluma_uid:$snowluma_gid" "$written"
            chmod 600 "$SNOWLUMA_CONFIG_OUTPUT"
        fi
    fi
    ;;
esac
# The Host writes this file itself when it is named. It no longer may: the file is SnowLuma's now.
unset SNOWLUMA_CONFIG_OUTPUT

# `migrate` creates the database of a new deployment. The installer records the name of a new
# deployment's character; an existing character keeps its own.
set -- setpriv --reuid="$yuki_uid" --regid="$yuki_gid" --clear-groups yuki-core --data "$data"
if [ -n "${YUKI_CHARACTER_NAME:-}" ]; then
    "$@" migrate --character-name="$YUKI_CHARACTER_NAME"
else
    "$@" migrate
fi
exec "$@" run
