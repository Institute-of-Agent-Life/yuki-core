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
for item in "$data/yuki.db" "$models" "$data/.python-upgrade.json" "$data"/.python-upgrade-*; do
    if [ -e "$item" ]; then asked=yes; fi
done
if [ -n "$asked" ]; then
    taken=$(yuki-core --data "$data" upgrade --deployment-root "$app")
    printf '%s\n' "$taken"
    # Going on would give this directory a new, empty Host that every later upgrade leaves alone.
    case "$taken" in
        *waiting_for_the_python_bot_to_stop*)
            printf '%s\n' "The Python Bot of this deployment still runs. Stop it, then start this one." >&2
            exit 1 ;;
        *data_directory_busy*)
            printf '%s\n' "Another process uses the data directory of this deployment. Stop it, then start this one." >&2
            exit 1 ;;
    esac
fi
# The upgrade's own model file. The one the previous image reads stays as it is.
if [ -f "$app/webui-config/yuki-core/model_profiles.toml" ]; then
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
# What the Host writes becomes its own. What only the previous image reads keeps its owner: the files an
# upgrade left as they were, and upstream's databases.
chown -R "$yuki_uid:$yuki_gid" "$app/character"
# Let the Host pass through every directory from the deployment down to this one.
pass() {
    step=$1
    while case "$step" in "$app"/?*) true ;; *) false ;; esac; do
        if [ -d "$step" ] &&
            [ -z "$(find -H "$step" -prune \( -perm -001 -o -user "$yuki_uid" -perm -100 \))" ]; then
            chown ":$yuki_gid" "$step"
            chmod g+x "$step"
        fi
        step=${step%/*}
    done
}
# Let the Host read a file that is somebody else's.
readable() {
    pass "${1%/*}"
    if [ -z "$(find -H "$1" -prune \( -perm -004 -o -user "$yuki_uid" \))" ]; then
        chown ":$yuki_gid" "$1"
        chmod g+r "$1"
    fi
}
# A directory where the Host replaces its files by renaming new ones, beside files that are not its own. Those
# keep their owner and content.
share() {
    pass "${1%/*}"
    chown "$yuki_uid:$yuki_gid" "$1"
    chmod u+rwx "$1"
    for name in platforms.toml platforms.secrets.json command.secrets.json .command.secrets.lock \
        .command.secrets.staged; do
        if [ -f "$1/$name" ] && [ ! -L "$1/$name" ]; then
            chown "$yuki_uid:$yuki_gid" "$1/$name"
        fi
    done
}
# The admin API writes model settings here; the installer created them as its own user. After an upgrade the
# Host has its own model file, and the user's beside it is the previous image's.
if [ -d "$app/webui-config/yuki-core" ]; then
    share "$app/webui-config"
    chown -R "$yuki_uid:$yuki_gid" "$app/webui-config/yuki-core"
else
    chown -R "$yuki_uid:$yuki_gid" "$app/webui-config"
fi
# Files the settings name elsewhere in the deployment.
for named in "${MODEL_PROFILES_FILE:-}" "${PLATFORMS_FILE:-}" "${CONTROL_OPERATORS_FILE:-}"; do
    case "$named" in
        ''|../*|*/../*) continue ;;
        /*) ;;
        *) named="$app/$named" ;;
    esac
    folder=${named%/*}
    case "$folder" in
        "$app/webui-config"|"$app/webui-config/yuki-core"|"$data"|"$data"/*) continue ;;
        "$app"/?*) ;;
        *) continue ;;
    esac
    if [ "$named" != "$app/${CONTROL_OPERATORS_FILE:-}" ] && [ "$named" != "${CONTROL_OPERATORS_FILE:-}" ] &&
        [ -d "$folder" ]; then
        share "$folder"
        # The keys beside a model file are the Host's to replace, and it takes them only as its own.
        if [ -f "$folder/model_profiles.secrets.json" ] && [ ! -L "$folder/model_profiles.secrets.json" ]; then
            chown "$yuki_uid:$yuki_gid" "$folder/model_profiles.secrets.json"
        fi
    fi
    if [ -f "$named" ]; then
        readable "$named"
    fi
done
chmod 750 "$app/character"
chown "$yuki_uid:$yuki_gid" "$app/workspace" "$app/social-transfer"
chmod 755 "$app/social-transfer"
# The memory plugin keeps its job files here and refuses a directory anyone else can read.
if [ -n "${YUKI_MEMORY_WORKFLOW_JOBS:-}" ]; then
    mkdir -p "$YUKI_MEMORY_WORKFLOW_JOBS"
    chmod 700 "$YUKI_MEMORY_WORKFLOW_JOBS"
fi
chown "$yuki_uid:$yuki_gid" "$data"
own_data() {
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
        chown -R "$snowluma_uid:$snowluma_gid" "$app/snowluma-data/config"
        chmod 600 "$SNOWLUMA_CONFIG_OUTPUT"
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
