#!/bin/sh

# Set up HOME if not already set (cron may not set it)
# This is needed for $HOME/syncthing and $HOME/.local/bin paths
if [ -z "$HOME" ]; then
    export HOME=$(getent passwd $(whoami) 2>/dev/null | cut -d: -f6)
    # Fallback if getent fails
    if [ -z "$HOME" ]; then
        export HOME="/home/$(whoami)"
    fi
fi

# Set up PATH to include common binary locations
# Cron jobs run with minimal PATH (/usr/bin:/bin on macOS), so we need to set it explicitly.
# Homebrew on Apple Silicon installs borg and cabinet under /opt/homebrew/bin.
export PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:$HOME/.local/bin:$HOME/bin:$PATH"

# Short hostname for archive names, prune globs, and offsite path scoping.
# Borg's {hostname} placeholder uses the same idea; keep them aligned.
HOSTNAME=$(hostname -s 2>/dev/null || hostname)
HOSTNAME=${HOSTNAME%%.*}

# Portable date helpers (GNU date on Linux; BSD date on macOS)
date_ymd_ago() {
    # $1 = days ago (0 = today)
    _days="$1"
    if date -u -d "1970-01-01" +%Y >/dev/null 2>&1; then
        date -d "$_days days ago" +%Y-%m-%d
    else
        date -v-"${_days}"d +%Y-%m-%d
    fi
}

date_ymd_last_month() {
    if date -u -d "1970-01-01" +%Y >/dev/null 2>&1; then
        date -d "-1 month" +%Y-%m
    else
        date -v-1m +%Y-%m
    fi
}

# Find borg command
BORG_CMD=""
if command -v borg >/dev/null 2>&1; then
    BORG_CMD="borg"
elif [ -x "/opt/homebrew/bin/borg" ]; then
    BORG_CMD="/opt/homebrew/bin/borg"
elif [ -x "/usr/local/bin/borg" ]; then
    BORG_CMD="/usr/local/bin/borg"
elif [ -x "$HOME/.local/bin/borg" ]; then
    BORG_CMD="$HOME/.local/bin/borg"
elif [ -x "/usr/bin/borg" ]; then
    BORG_CMD="/usr/bin/borg"
else
    echo "Error: borg command not found. Please install borgbackup." >&2
    echo "On Ubuntu/Debian: sudo apt-get install borgbackup" >&2
    echo "On macOS: brew install borgbackup" >&2
    exit 1
fi

# Parse command line arguments
REPLICATE_ONLY=false
if [ "$1" = "--replicate-only" ]; then
    REPLICATE_ONLY=true
fi

# Define paths. Cabinet is ~/.local/bin/cabinet on cloud and Homebrew on ice.
CABINET=""
if command -v cabinet >/dev/null 2>&1; then
    CABINET=$(command -v cabinet)
elif [ -x "$HOME/.local/bin/cabinet" ]; then
    CABINET="$HOME/.local/bin/cabinet"
elif [ -x "/opt/homebrew/bin/cabinet" ]; then
    CABINET="/opt/homebrew/bin/cabinet"
else
    echo "Error: cabinet command not found." >&2
    echo "Expected ~/.local/bin/cabinet (cloud) or /opt/homebrew/bin/cabinet (macOS)." >&2
    exit 1
fi

# Fetch Borg repo and passphrase securely
BORG_REPO=$("$CABINET" -g "keys" "borg" "repo") || {
    echo "Error: Failed to retrieve Borg repo path." >&2
    exit 1
}

BORG_PASSPHRASE=$("$CABINET" -g "keys" "borg" "passphrase") || {
    echo "Error: Failed to retrieve Borg passphrase." >&2
    exit 1
}

# Export for Borg to use
export BORG_REPO
export BORG_PASSPHRASE

# Log repo (never log the passphrase)
echo "Borg repository: $BORG_REPO (host=$HOSTNAME)"

# Logging functions
debug() { "$CABINET" --log "$*" --level 'debug'; }
info() { "$CABINET" --log "$*"; }
warning() { "$CABINET" --log "$*" --level 'warning'; }
error() { "$CABINET" --log "$*" --level 'error'; }
RAINBOW_PATH=$("$CABINET" -g "path" "rainbow-borg") || {
    echo "Error: Failed to retrieve rainbow path." >&2
    exit 1
}

# Graceful exit on SIGINT/SIGTERM
trap 'echo "$(date) Backup interrupted" >&2; exit 2' INT TERM

# Check if repository exists and initialize if needed
check_and_init_repo() {
    # Try to list the repository to see if it exists
    borg_list_output=$("$BORG_CMD" list :: 2>&1)
    borg_list_exit=$?
    
    # Check if the error is specifically about repository not existing
    if [ $borg_list_exit -ne 0 ]; then
        case "$borg_list_output" in
            *"does not exist"*|*"Repository"*"not found"*)
                info "Repository does not exist. Initializing repository..."
                
                # Determine if this is a local or remote repository
                case "$BORG_REPO" in
                    ssh://*|http://*|https://*)
                        # Remote repository - try to initialize
                        if ! "$BORG_CMD" init --encryption=repokey 2>&1; then
                            error "Failed to initialize remote repository. Please initialize manually:"
                            error "  $BORG_CMD init --encryption=repokey $BORG_REPO"
                            return 1
                        fi
                        ;;
                    *)
                        # Local repository - create directory if needed
                        if [ ! -d "$BORG_REPO" ]; then
                            info "Creating repository directory: $BORG_REPO"
                            mkdir -p "$BORG_REPO" || {
                                error "Failed to create repository directory: $BORG_REPO"
                                return 1
                            }
                        fi
                        
                        # Initialize the repository
                        if ! "$BORG_CMD" init --encryption=repokey 2>&1; then
                            error "Failed to initialize repository. Please initialize manually:"
                            error "  $BORG_CMD init --encryption=repokey $BORG_REPO"
                            return 1
                        fi
                        ;;
                esac
                
                info "Repository initialized successfully"
                ;;
            *)
                # Other error (permissions, network, etc.)
                error "Failed to access repository: $borg_list_output"
                return 1
                ;;
        esac
    else
        debug "Repository exists and is accessible"
    fi
    return 0
}

if [ "$REPLICATE_ONLY" = true ]; then
    info "Replicate-only mode: skipping backup, prune, compact, and check"
    global_exit=0
else
    info 'Starting Borg Backup...'

    # Check and initialize repository if needed
    check_and_init_repo
    repo_init_exit=$?
    if [ $repo_init_exit -ne 0 ]; then
        error "Repository initialization failed. Exiting."
        exit 1
    fi

    # Check if THIS HOST already has a backup from today (for idempotency).
    # Must be hostname-scoped so another machine's archive for today does not
    # suppress this host's create (and so shared-calendar greps stay accurate).
    today=$(date_ymd_ago 0)
    existing_today=$("$BORG_CMD" list --short --glob-archives "${HOSTNAME}-*" 2>/dev/null | grep -c "$today" 2>/dev/null || echo 0)
    
    # Ensure existing_today is numeric (default to 0 if empty or non-numeric)
    case "$existing_today" in
        ''|*[!0-9]*) existing_today=0 ;;
    esac

    if [ "$existing_today" -ge 1 ]; then
        info "Backup from today already exists for $HOSTNAME, skipping create step"
        backup_exit=0
    else
        # Create temporary directory for crontab backup
        # Use a fixed subdirectory name so the archive path is predictable
        CRONTAB_TMP_DIR=$(mktemp -d)
        CRONTAB_TMP="$CRONTAB_TMP_DIR/crontab.txt"
        crontab -l > "$CRONTAB_TMP" 2>/dev/null || touch "$CRONTAB_TMP"

        # Create temporary file to capture borg error output
        BORG_ERROR_TMP=$(mktemp)
        # Set trap to clean up temp files and directory
        trap "rm -rf $CRONTAB_TMP_DIR $BORG_ERROR_TMP" EXIT

        # Build list of paths to backup, checking if they exist
        BACKUP_PATHS=""
        
        # Helper function to add path if it exists
        add_backup_path() {
            local path="$1"
            if [ -e "$path" ]; then
                [ -n "$BACKUP_PATHS" ] && BACKUP_PATHS="$BACKUP_PATHS "
                BACKUP_PATHS="$BACKUP_PATHS$path"
            else
                debug "Skipping $path (does not exist)"
            fi
        }
        
        # Paths that matter on every host (machine-local state, not Syncthing content).
        add_backup_path "$HOME/.zshrc"
        add_backup_path "$HOME/.zprofile"
        add_backup_path "$HOME/.zshenv"
        add_backup_path "$HOME/.config"
        add_backup_path "$HOME/.openclaw"
        add_backup_path "$HOME/.ssh"
        add_backup_path "$HOME/.gnupg"
        add_backup_path "$HOME/.local/share/diary-llm"
        add_backup_path "$HOME/.local/share/cabinet"
        add_backup_path "$HOME/.cabinet"

        # Syncthing + git trees: authoritative on cloud. Darwin focuses on
        # machine-local secrets/config (accept risk that unpushed git is lost).
        case "$(uname -s)" in
            Darwin)
                debug "Skipping $HOME/syncthing on Darwin (backed up from cloud)"
                debug "Skipping $HOME/git on Darwin (unpushed work accepted as at-risk)"
                add_backup_path "$HOME/Library/LaunchAgents"
                add_backup_path "$HOME/Library/LaunchDaemons"
                ;;
            *)
                add_backup_path "$HOME/syncthing"
                add_backup_path "$HOME/git"
                ;;
        esac

        # Cloudflared (systemd e.g. docker/cloudflared/cloudflared@*.service): tunnel JSON + cert.pem
        # live under /etc/cloudflared and are usually root-readable only. Stage into the same temp
        # tree as crontab so one trap removes it; Borg stores paths under the temp dirname.
        # Narrow NOPASSWD: install tools/borg/install-stage-cloudflared-sudo.sh (helper in /usr/local/sbin).
        CLOUDFLARED_STAGED="$CRONTAB_TMP_DIR/etc-cloudflared"
        if [ -d /etc/cloudflared ]; then
            mkdir -p "$CLOUDFLARED_STAGED" || CLOUDFLARED_STAGED=""
            if [ -n "$CLOUDFLARED_STAGED" ]; then
                _cf_ok=false
                if cp -a /etc/cloudflared/. "$CLOUDFLARED_STAGED/" 2>/dev/null \
                    && [ -n "$(ls -A "$CLOUDFLARED_STAGED" 2>/dev/null)" ]; then
                    _cf_ok=true
                elif command -v sudo >/dev/null 2>&1 \
                    && [ -x /usr/local/sbin/borg-stage-cloudflared ] \
                    && sudo -n /usr/local/sbin/borg-stage-cloudflared "$CLOUDFLARED_STAGED" \
                    && [ -n "$(ls -A "$CLOUDFLARED_STAGED" 2>/dev/null)" ]; then
                    _cf_ok=true
                fi
                if [ "$_cf_ok" = true ]; then
                    add_backup_path "$CLOUDFLARED_STAGED"
                    debug "Staged /etc/cloudflared for Borg backup"
                else
                    rm -rf "$CLOUDFLARED_STAGED" 2>/dev/null
                    warning "Could not copy /etc/cloudflared; tunnel credentials missing from archive."
                    warning "Install NOPASS sudo helper once: sudo sh $HOME/git/tools/borg/install-stage-cloudflared-sudo.sh"
                fi
            fi
        else
            debug "Skipping /etc/cloudflared (does not exist)"
        fi

        # RustDesk systemd service config (root); tyler ~/.config/rustdesk is in ~/.config above.
        RUSTDESK_ROOT_STAGED="$CRONTAB_TMP_DIR/root-config-rustdesk"
        if [ -d /root/.config/rustdesk ]; then
            mkdir -p "$RUSTDESK_ROOT_STAGED" || RUSTDESK_ROOT_STAGED=""
            if [ -n "$RUSTDESK_ROOT_STAGED" ]; then
                _rd_ok=false
                if command -v sudo >/dev/null 2>&1 \
                    && [ -x /usr/local/sbin/borg-stage-rustdesk-root ] \
                    && sudo -n /usr/local/sbin/borg-stage-rustdesk-root "$RUSTDESK_ROOT_STAGED" \
                    && [ -n "$(ls -A "$RUSTDESK_ROOT_STAGED" 2>/dev/null)" ]; then
                    _rd_ok=true
                fi
                if [ "$_rd_ok" = true ]; then
                    add_backup_path "$RUSTDESK_ROOT_STAGED"
                    debug "Staged /root/.config/rustdesk for Borg backup"
                else
                    rm -rf "$RUSTDESK_ROOT_STAGED" 2>/dev/null
                    warning "Could not stage /root/.config/rustdesk; RustDesk service config missing from archive."
                    warning "Install NOPASS sudo helper once: sudo sh $HOME/git/tools/borg/install-stage-cloudflared-sudo.sh"
                fi
            fi
        else
            debug "Skipping /root/.config/rustdesk (does not exist)"
        fi

        # openGym data (db, passkey and session secrets) is root:root 0600. docker cp writes a copy owned
        # by this user. The live dir is excluded only if staging worked, so a failure stays visible.
        OPENGYM_DATA="$HOME/git/docker/opengym/data"
        OPENGYM_STAGED="$CRONTAB_TMP_DIR/opengym-data"
        OPENGYM_EXCLUDE=""
        if [ -d "$OPENGYM_DATA" ] && command -v docker >/dev/null 2>&1; then
            if docker cp opengym-api:/data "$OPENGYM_STAGED" >/dev/null 2>&1 \
                && [ -s "$OPENGYM_STAGED/db.json" ]; then
                add_backup_path "$OPENGYM_STAGED"
                OPENGYM_EXCLUDE="sh:**/docker/opengym/data"
                debug "Staged openGym data for Borg backup"
            else
                rm -rf "$OPENGYM_STAGED" 2>/dev/null
                warning "Could not stage openGym data; its database and secrets are missing from archive."
            fi
        fi

        # Export Immich database for backup (pg_dump - postgres data dir has restrictive perms)
        IMMICH_DIR="$HOME/git/docker/immich"
        IMMICH_BACKUP_DIR="$IMMICH_DIR/database-backup"
        if [ -d "$IMMICH_DIR" ] && command -v docker >/dev/null 2>&1; then
            mkdir -p "$IMMICH_BACKUP_DIR"
            if docker ps --format '{{.Names}}' 2>/dev/null | grep -q immich_postgres; then
                if docker exec -t immich_postgres pg_dumpall --clean --if-exists --username=postgres > "$IMMICH_BACKUP_DIR/immich-database.sql" 2>/dev/null; then
                    debug "Immich database dumped to database-backup/"
                else
                    warning "Failed to dump Immich database"
                fi
            else
                debug "Immich postgres not running, skipping database dump"
            fi
        fi

        # Export Authentik database (bind-mounted PG data is root-owned; unsafe to copy live)
        AUTHENTIK_DIR="$HOME/git/docker/authentik"
        AUTHENTIK_BACKUP_DIR="$AUTHENTIK_DIR/database-backup"
        if [ -d "$AUTHENTIK_DIR" ] && command -v docker >/dev/null 2>&1; then
            mkdir -p "$AUTHENTIK_BACKUP_DIR"
            if docker ps --format '{{.Names}}' 2>/dev/null | grep -q authentik_postgresql; then
                if docker exec -t authentik_postgresql sh -c 'pg_dump -U "$POSTGRES_USER" "$POSTGRES_DB"' > "$AUTHENTIK_BACKUP_DIR/authentik-database.sql" 2>/dev/null; then
                    debug "Authentik database dumped to database-backup/"
                else
                    warning "Failed to dump Authentik database"
                fi
            else
                debug "Authentik postgres not running, skipping database dump"
            fi
        fi

        # Export Miniflux database (same rationale as Authentik)
        MINIFLUX_DIR="$HOME/git/docker/miniflux"
        MINIFLUX_BACKUP_DIR="$MINIFLUX_DIR/database-backup"
        if [ -d "$MINIFLUX_DIR" ] && command -v docker >/dev/null 2>&1; then
            mkdir -p "$MINIFLUX_BACKUP_DIR"
            if docker ps --format '{{.Names}}' 2>/dev/null | grep -q miniflux-db; then
                if docker exec -t miniflux-db sh -c 'pg_dump -U "$POSTGRES_USER" "$POSTGRES_DB"' > "$MINIFLUX_BACKUP_DIR/miniflux-database.sql" 2>/dev/null; then
                    debug "Miniflux database dumped to database-backup/"
                else
                    warning "Failed to dump Miniflux database"
                fi
            else
                debug "Miniflux db not running, skipping database dump"
            fi
        fi

        # Hot SQLite snapshot for Vikunja (task tracker)
        VIKUNJA_DIR="$HOME/git/docker/vikunja"
        VIKUNJA_BACKUP_DIR="$VIKUNJA_DIR/database-backup"
        if [ -d "$VIKUNJA_DIR" ] && [ -f "$VIKUNJA_DIR/db/vikunja.db" ] && command -v docker >/dev/null 2>&1; then
            mkdir -p "$VIKUNJA_BACKUP_DIR"
            if docker ps --format '{{.Names}}' 2>/dev/null | grep -q '^vikunja$'; then
                if command -v sqlite3 >/dev/null 2>&1; then
                    if ! sqlite3 "$VIKUNJA_DIR/db/vikunja.db" ".backup $VIKUNJA_BACKUP_DIR/vikunja-snapshot.db" 2>/dev/null; then
                        warning "Failed sqlite3 .backup for Vikunja (host)"
                    else
                        debug "Vikunja SQLite snapshot written to database-backup/"
                    fi
                else
                    # Host network: DOCKER-USER drops NEW traffic from docker0, so apk add fails on the default bridge.
                    if ! docker run --rm --network host \
                        -v "$VIKUNJA_DIR/db:/data:ro" \
                        -v "$VIKUNJA_BACKUP_DIR:/out" \
                        alpine:3.20 sh -c "apk add -q sqlite && sqlite3 /data/vikunja.db '.backup /out/vikunja-snapshot.db'" 2>/dev/null; then
                        warning "Failed sqlite3 .backup for Vikunja (alpine container)"
                    else
                        debug "Vikunja SQLite snapshot written to database-backup/ (alpine)"
                    fi
                fi
            else
                debug "Vikunja not running, skipping SQLite snapshot"
            fi
        fi

        # Export MongoDB (WiredTiger live files under data/ are excluded from Borg; unsafe to copy hot)
        MONGODB_DIR="$HOME/git/docker/mongodb"
        MONGODB_BACKUP_DIR="$MONGODB_DIR/database-backup"
        if [ -d "$MONGODB_DIR" ] && command -v docker >/dev/null 2>&1; then
            mkdir -p "$MONGODB_BACKUP_DIR"
            if docker ps --format '{{.Names}}' 2>/dev/null | grep -q '^mongodb$'; then
                if docker exec -t mongodb mongodump --archive 2>/dev/null | gzip -c > "$MONGODB_BACKUP_DIR/mongodump.archive.gz"; then
                    debug "MongoDB archive dumped to database-backup/"
                else
                    warning "Failed to dump MongoDB (mongodump)"
                fi
            else
                debug "MongoDB not running, skipping mongodump"
            fi
        fi

        # Hot SQLite snapshot for Vaultwarden (avoids baking an inconsistent live db from Borg)
        VAULTWARDEN_DIR="$HOME/git/docker/vaultwarden"
        VAULTWARDEN_BACKUP_DIR="$VAULTWARDEN_DIR/database-backup"
        if [ -d "$VAULTWARDEN_DIR" ] && [ -f "$VAULTWARDEN_DIR/data/db.sqlite3" ] && command -v docker >/dev/null 2>&1; then
            mkdir -p "$VAULTWARDEN_BACKUP_DIR"
            if docker ps --format '{{.Names}}' 2>/dev/null | grep -q '^vaultwarden$'; then
                if command -v sqlite3 >/dev/null 2>&1; then
                    if ! sqlite3 "$VAULTWARDEN_DIR/data/db.sqlite3" ".backup $VAULTWARDEN_BACKUP_DIR/vaultwarden-snapshot.db" 2>/dev/null; then
                        warning "Failed sqlite3 .backup for Vaultwarden (host)"
                    else
                        debug "Vaultwarden SQLite snapshot written to database-backup/"
                    fi
                else
                    # Host network: DOCKER-USER drops NEW traffic from docker0, so apk add fails on the default bridge.
                    if ! docker run --rm --network host \
                        -v "$VAULTWARDEN_DIR/data:/data:ro" \
                        -v "$VAULTWARDEN_BACKUP_DIR:/out" \
                        alpine:3.20 sh -c "apk add -q sqlite && sqlite3 /data/db.sqlite3 '.backup /out/vaultwarden-snapshot.db'" 2>/dev/null; then
                        warning "Failed sqlite3 .backup for Vaultwarden (alpine container)"
                    else
                        debug "Vaultwarden SQLite snapshot written to database-backup/ (alpine)"
                    fi
                fi
            else
                debug "Vaultwarden not running, skipping SQLite snapshot"
            fi
        fi

        # Hot SQLite snapshot for RustDesk hbbs (peer registry; keys id_ed25519* still copied from data/)
        RUSTDESK_DIR="$HOME/git/docker/rustdesk"
        RUSTDESK_BACKUP_DIR="$RUSTDESK_DIR/database-backup"
        if [ -f "$RUSTDESK_DIR/data/db_v2.sqlite3" ]; then
            mkdir -p "$RUSTDESK_BACKUP_DIR"
            if docker ps --format '{{.Names}}' 2>/dev/null | grep -q '^hbbs$'; then
                if command -v sqlite3 >/dev/null 2>&1; then
                    if ! sqlite3 "$RUSTDESK_DIR/data/db_v2.sqlite3" ".backup $RUSTDESK_BACKUP_DIR/hbbs-snapshot.db" 2>/dev/null; then
                        warning "Failed sqlite3 .backup for RustDesk hbbs (host)"
                    else
                        debug "RustDesk hbbs SQLite snapshot written to database-backup/"
                    fi
                else
                    # Host network: DOCKER-USER drops NEW traffic from docker0, so apk add fails on the default bridge.
                    if ! docker run --rm --network host \
                        -v "$RUSTDESK_DIR/data:/data:ro" \
                        -v "$RUSTDESK_BACKUP_DIR:/out" \
                        alpine:3.20 sh -c "apk add -q sqlite && sqlite3 /data/db_v2.sqlite3 '.backup /out/hbbs-snapshot.db'" 2>/dev/null; then
                        warning "Failed sqlite3 .backup for RustDesk hbbs (alpine container)"
                    else
                        debug "RustDesk hbbs SQLite snapshot written to database-backup/ (alpine)"
                    fi
                fi
            else
                debug "RustDesk hbbs not running, skipping SQLite snapshot"
            fi
        fi

        # Pi-hole: full config trees as tar (live etc-pihole is excluded from Borg; avoids permission/FTL lock issues)
        # etc-pihole may contain root-only files (e.g. cli_pw, logrotate); GNU tar can still archive the rest
        PIHOLE_TAR_FLAGS=""
        if tar --version 2>/dev/null | grep -q 'GNU tar'; then
            PIHOLE_TAR_FLAGS='--ignore-failed-read'
        fi
        for PIHOLE_STACK_DIR in "$HOME/git/docker/pihole/cloud" "$HOME/git/docker/pihole/rainbow"; do
            if [ -d "$PIHOLE_STACK_DIR" ]; then
                PIHOLE_TAR_LIST=""
                [ -d "$PIHOLE_STACK_DIR/etc-pihole" ] && PIHOLE_TAR_LIST=etc-pihole
                [ -d "$PIHOLE_STACK_DIR/etc-dnsmasq.d" ] && PIHOLE_TAR_LIST="${PIHOLE_TAR_LIST:+$PIHOLE_TAR_LIST }etc-dnsmasq.d"
                if [ -n "$PIHOLE_TAR_LIST" ]; then
                    mkdir -p "$PIHOLE_STACK_DIR/pihole-backup"
                    if tar -C "$PIHOLE_STACK_DIR" $PIHOLE_TAR_FLAGS -czf "$PIHOLE_STACK_DIR/pihole-backup/pihole-etc.tar.gz" $PIHOLE_TAR_LIST; then
                        debug "Pi-hole archive: $PIHOLE_STACK_DIR/pihole-backup/pihole-etc.tar.gz"
                    else
                        warning "Failed to tar Pi-hole config under $PIHOLE_STACK_DIR"
                    fi
                fi
            fi
        done

        # Uptime Kuma (MariaDB mode): live files under data/mariadb change during Borg (rc 1).
        # Dump via container socket; exclude hot datadir (rest of ./data e.g. SQLite/kuma.db still backed up).
        UPTIME_KUMA_DIR="$HOME/git/docker/uptime-kuma"
        UPTIME_KUMA_BACKUP_DIR="$UPTIME_KUMA_DIR/database-backup"
        if [ -d "$UPTIME_KUMA_DIR/data/mariadb" ] && command -v docker >/dev/null 2>&1; then
            mkdir -p "$UPTIME_KUMA_BACKUP_DIR"
            KUMA_C=$(docker ps --format '{{.Names}}' 2>/dev/null | grep -E 'uptime-kuma' | head -n1)
            if [ -n "$KUMA_C" ]; then
                KUMA_SQL_TMP="$UPTIME_KUMA_BACKUP_DIR/.uptime-kuma-mariadb-inflight.$$"
                if docker exec "$KUMA_C" mariadb-dump -S /app/data/run/mariadb.sock --single-transaction kuma > "$KUMA_SQL_TMP" 2>/dev/null && [ -s "$KUMA_SQL_TMP" ]; then
                    gzip -c "$KUMA_SQL_TMP" > "$UPTIME_KUMA_BACKUP_DIR/uptime-kuma-mariadb.sql.gz"
                    rm -f "$KUMA_SQL_TMP"
                    debug "Uptime Kuma MariaDB dumped to database-backup/"
                else
                    rm -f "$KUMA_SQL_TMP" "$UPTIME_KUMA_BACKUP_DIR/uptime-kuma-mariadb.sql.gz"
                    warning "Failed to dump Uptime Kuma MariaDB"
                fi
            else
                debug "Uptime Kuma container not running, skipping MariaDB dump"
            fi
        fi

        # Always add crontab backup (only if file exists, is readable, and has content)
        # Check that file has content (not just empty from failed crontab -l)
        # Back up the temp directory; Borg will store it with the temp dir path,
        # but crontab.txt will be accessible in the archive
        if [ -r "$CRONTAB_TMP" ] && [ -s "$CRONTAB_TMP" ]; then
            add_backup_path "$CRONTAB_TMP_DIR"
        fi

        # Backup multiple paths
        # Exclude .git and .github directories recursively within ~/git
        # Also exclude files that typically have permission issues
        # docker/mongodb/data: WiredTiger live files; use mongodump in database-backup/ instead
        # docker/uptime-kuma/data/mariadb: live MariaDB; use mariadb-dump in database-backup/ instead
        # docker/vaultwarden/data db.sqlite* : use hot snapshot in database-backup/ instead
        # docker/rustdesk/data db_v2.sqlite3* : use hot snapshot in database-backup/ instead
        # docker/rustdesk/data/.config : root:root 0600 (hbbs); causes Borg rc 1 / skipped
        #   rainbow replicate. Service config is staged from /root/.config/rustdesk instead.
        # docker/reolink-ftp pureftpd.pdb: root:root 0600; the container rebuilds it from pureftpd.passwd
        # syncthing/roms: skip game images by extension; saves, states and anything unrecognised are kept.
        #   .bin is skipped only directly under ps2/, because PSP saves include SECURE.BIN.
        # Capture both stdout and stderr - stdout has "E path" lines for skipped files
        # (Borg --list sends file listing to stdout, errors/warnings to stderr)
        # Staged paths: crontab temp dir may include etc-cloudflared, root-config-rustdesk, opengym-data.
        "$BORG_CMD" create                         \
            --verbose                       \
            --filter AME                    \
            --list                          \
            --stats                         \
            --show-rc                       \
            --compression lz4               \
            --exclude-caches                \
            --exclude 'sh:**/.git'          \
            --exclude 'sh:**/.github'       \
            --exclude 'sh:**/ssh_host_*_key*' \
            --exclude 'sh:**/logrotate'     \
            --exclude 'sh:**/var/lib/postgresql*' \
            --exclude 'sh:**/postgres/pgdata' \
            --exclude 'sh:**/docker/immich/postgres' \
            --exclude 'sh:**/docker/authentik/postgresql' \
            --exclude 'sh:**/docker/authentik/redis' \
            --exclude 'sh:**/docker/miniflux/postgres' \
            --exclude 'sh:**/docker/mongodb/data' \
            --exclude 'sh:**/docker/uptime-kuma/data/mariadb' \
            --exclude 'sh:**/docker/vikunja/db/vikunja.db' \
            --exclude 'sh:**/docker/vikunja/db/vikunja.db-wal' \
            --exclude 'sh:**/docker/vikunja/db/vikunja.db-shm' \
            --exclude 'sh:**/docker/vaultwarden/data/db.sqlite3' \
            --exclude 'sh:**/docker/vaultwarden/data/db.sqlite3-wal' \
            --exclude 'sh:**/docker/vaultwarden/data/db.sqlite3-shm' \
            --exclude 'sh:**/docker/rustdesk/data/db_v2.sqlite3' \
            --exclude 'sh:**/docker/rustdesk/data/db_v2.sqlite3-wal' \
            --exclude 'sh:**/docker/rustdesk/data/db_v2.sqlite3-shm' \
            --exclude 'sh:**/docker/rustdesk/data/.config' \
            --exclude 'sh:**/docker/reolink-ftp/pure-ftpd/data/pureftpd.pdb' \
            ${OPENGYM_EXCLUDE:+--exclude "$OPENGYM_EXCLUDE"} \
            --exclude 're:(?i)/syncthing/roms/.*\.(nsp|nup|nsz|xci|iso|cso|chd|cci|cia|3ds|nds|gba|gbc|gb|nes|sfc|smc|z64|n64|zip|7z)$' \
            --exclude 're:(?i)/syncthing/roms/ps2/[^/]*\.bin$' \
            --exclude 'sh:**/etc-pihole/cli_pw'     \
            --exclude 'sh:**/etc-pihole/logrotate'  \
            --exclude 're:etc-pihole'               \
            --exclude 'sh:**/tmp_objdir-*'  \
            --exclude 'sh:**/syncthing-backups-borg-repo' \
            --exclude 'sh:**/.openclaw/tools' \
            --exclude 'sh:**/.openclaw/npm' \
            --exclude 'sh:**/.openclaw/cache' \
            --exclude 'sh:**/.openclaw/tmp' \
            --exclude 'sh:**/.openclaw/media' \
                                            \
            ::'{hostname}-{now}'            \
            $BACKUP_PATHS \
            >"$BORG_ERROR_TMP" 2>&1

        backup_exit=$?
        
        # Borg exit codes: 0=success, 1=warning (some files skipped), 2=fatal error
        if [ $backup_exit -eq 1 ]; then
            warning "Borg backup completed with warnings (rc 1)"
            if [ -s "$BORG_ERROR_TMP" ]; then
                WARN_LOG_DIR="$HOME/.cabinet/log/borg-errors"
                mkdir -p "$WARN_LOG_DIR"
                WARN_LOG_FILE="$WARN_LOG_DIR/borg-warning-$(date +%Y%m%d-%H%M%S).log"
                cp "$BORG_ERROR_TMP" "$WARN_LOG_FILE"
                warning "Full Borg transcript: $WARN_LOG_FILE"

                skipped_files=$(grep -E '^[[:space:]]*E[[:space:]]+' "$BORG_ERROR_TMP" | sed 's/^[[:space:]]*E[[:space:]]*//' | sort -u)
                changed_during=$(grep -F 'file changed while we backed it up' "$BORG_ERROR_TMP" | sort -u)
                # Diagnostics not covered above (exclude M/A/E file inventory and summary footer)
                actual_warnings=$(
                    grep -v -E '^[[:space:]]*[MAE][[:space:]]' "$BORG_ERROR_TMP" |
                    grep -v '^Creating archive' |
                    grep -v '^Repository:' |
                    grep -v '^Archive name:' |
                    grep -v '^Archive fingerprint:' |
                    grep -v '^Time (' |
                    grep -v '^Duration:' |
                    grep -v '^Number of files:' |
                    grep -v '^Utilization' |
                    grep -v '^Original size' |
                    grep -v '^This archive:' |
                    grep -v '^All archives:' |
                    grep -v '^Unique chunks' |
                    grep -v '^Chunk index:' |
                    grep -v '^---' |
                    grep -v '^$' |
                    grep -vF 'file changed while we backed it up' |
                    grep -iE '(stat:|No such file|\berror\b|failed|Permission denied|[Ww]arning|terminating|skipped|could not|unchanged file|lstat|OSError|read error|unsupported file type|not supported:|\bI/O error\b|Input/output error)' |
                    sort -u
                )

                if [ -n "$skipped_files" ]; then
                    warning "Paths Borg could not read (omitted from archive):"
                    echo "$skipped_files" | head -50 | while IFS= read -r line; do
                        warning "  $line"
                    done
                    skipped_count=$(echo "$skipped_files" | grep -c . 2>/dev/null || echo 0)
                    case "$skipped_count" in ''|*[!0-9]*) skipped_count=0 ;; esac
                    if [ "$skipped_count" -gt 50 ]; then
                        warning "  ... and $((skipped_count - 50)) more path(s) — see transcript"
                    fi
                fi
                if [ -n "$changed_during" ]; then
                    warning "Files changed while Borg read them (data may be internally inconsistent in the archive):"
                    echo "$changed_during" | head -50 | while IFS= read -r line; do
                        warning "  $line"
                    done
                    changed_count=$(echo "$changed_during" | grep -c . 2>/dev/null || echo 0)
                    case "$changed_count" in ''|*[!0-9]*) changed_count=0 ;; esac
                    if [ "$changed_count" -gt 50 ]; then
                        warning "  ... and $((changed_count - 50)) more — see transcript"
                    fi
                fi
                if [ -n "$actual_warnings" ]; then
                    warning "Other Borg messages:"
                    echo "$actual_warnings" | head -30 | while IFS= read -r line; do
                        warning "  $line"
                    done
                    warning_count=$(echo "$actual_warnings" | grep -c . 2>/dev/null || echo 0)
                    case "$warning_count" in ''|*[!0-9]*) warning_count=0 ;; esac
                    if [ "$warning_count" -gt 30 ]; then
                        warning "  ... and $((warning_count - 30)) more — see transcript"
                    fi
                fi
                if [ -z "$skipped_files" ] && [ -z "$changed_during" ] && [ -z "$actual_warnings" ]; then
                    hint_lines=$(grep -iE '(warning|error|skip|terminat|could not|permission denied|failed|file changed)' "$BORG_ERROR_TMP" | head -20)
                    if [ -n "$hint_lines" ]; then
                        warning "Unclassified Borg lines (grep fallback):"
                        echo "$hint_lines" | while IFS= read -r line; do
                            warning "  $line"
                        done
                    else
                        warning "No specific lines parsed; inspect transcript at $WARN_LOG_FILE"
                    fi
                fi
            fi
        elif [ $backup_exit -ne 0 ]; then
            error "Borg backup creation failed with exit code: $backup_exit"
            if [ -s "$BORG_ERROR_TMP" ]; then
                # Save full error output to permanent location for later review
                ERROR_LOG_DIR="$HOME/.cabinet/log/borg-errors"
                mkdir -p "$ERROR_LOG_DIR"
                ERROR_LOG_FILE="$ERROR_LOG_DIR/borg-error-$(date +%Y%m%d-%H%M%S).log"
                cp "$BORG_ERROR_TMP" "$ERROR_LOG_FILE"
                error "Full Borg error output saved to: $ERROR_LOG_FILE"
                
                # Extract only actual error messages (exclude normal borg output)
                actual_errors=$(grep -E '(stat:|No such file|Error|error|failed|Failed)' "$BORG_ERROR_TMP" | grep -v '^[MA] ' | sort -u)
                
                if [ -n "$actual_errors" ]; then
                    error "Borg error details (showing first 10):"
                    echo "$actual_errors" | head -10 | while IFS= read -r line; do
                        error "  $line"
                    done
                    # If there are more than 10 errors, summarize
                    error_count=$(echo "$actual_errors" | wc -l | tr -d ' ')
                    if [ "$error_count" -gt 10 ]; then
                        error "  ... and $((error_count - 10)) more error(s) - see full details in: $ERROR_LOG_FILE"
                    fi
                else
                    # If no clear errors found, log first few lines as context
                    error "Borg warning output (first 5 lines):"
                    head -5 "$BORG_ERROR_TMP" | while IFS= read -r line; do
                        error "  $line"
                    done
                    error "Full output available in: $ERROR_LOG_FILE"
                fi
            fi
        fi
        
        # Clean up temp files after Borg is done
        rm -f "$CRONTAB_TMP" "$BORG_ERROR_TMP"

        # Clean up exports (were captured in backup)
        for _dir in "${TAIGA_BACKUP_DIR:-}" "${IMMICH_BACKUP_DIR:-}" "${AFFINE_BACKUP_DIR:-}" "${AUTHENTIK_BACKUP_DIR:-}" "${MINIFLUX_BACKUP_DIR:-}" \
            "${MONGODB_BACKUP_DIR:-}" "${VAULTWARDEN_BACKUP_DIR:-}" "${RUSTDESK_BACKUP_DIR:-}" "${UPTIME_KUMA_BACKUP_DIR:-}" \
            "$HOME/git/docker/pihole/cloud/pihole-backup" \
            "$HOME/git/docker/pihole/rainbow/pihole-backup"; do
            [ -d "$_dir" ] && rm -rf "$_dir"
        done
    fi

    info "Pruning repository"

    # Use the `prune` subcommand to maintain 7 daily, 4 weekly and 6 monthly
    # archives of THIS machine. The '{hostname}-*' matching is very important to
    # limit prune's operation to this machine's archives and not apply to
    # other machines' archives also:

    "$BORG_CMD" prune                          \
        --list                          \
        --glob-archives '{hostname}-*'  \
        --show-rc                       \
        --keep-daily    7               \
        --keep-weekly   4               \
        --keep-monthly  6

    prune_exit=$?

    # Actually free repo disk space by compacting segments
    info "Compacting repository"
    "$BORG_CMD" compact

    compact_exit=$?

    # Check if backups are performing as expected
    check_backups() {
        # Only evaluate THIS host's archives. Other hosts may share a calendar day.
        backups=$("$BORG_CMD" list --short --glob-archives "${HOSTNAME}-*" 2>&1)
        borg_list_exit=$?
        
        if [ $borg_list_exit -ne 0 ]; then
            error "Failed to list backups: $backups"
            return 1
        fi
        
        # Check if backup list is empty
        if [ -z "$backups" ]; then
            error "No backups found in repository for $HOSTNAME"
            return 1
        fi
        
        today=$(date_ymd_ago 0)
        yesterday=$(date_ymd_ago 1)
        last_month=$(date_ymd_last_month)

        # Count backups matching dates (handle empty grep results)
        today_count=$(echo "$backups" | grep -c "$today" 2>/dev/null || echo 0)
        yesterday_count=$(echo "$backups" | grep -c "$yesterday" 2>/dev/null || echo 0)
        
        # Ensure counts are numeric (default to 0 if empty or non-numeric)
        case "$today_count" in
            ''|*[!0-9]*) today_count=0 ;;
        esac
        case "$yesterday_count" in
            ''|*[!0-9]*) yesterday_count=0 ;;
        esac
        
        week_count=0
        i=0
        while [ $i -le 6 ]; do
            day=$(date_ymd_ago $i)
            day_count=$(echo "$backups" | grep -c "$day" 2>/dev/null || echo 0)
            case "$day_count" in
                ''|*[!0-9]*) day_count=0 ;;
            esac
            week_count=$((week_count + day_count))
            i=$((i + 1))
        done

        month_count=$(echo "$backups" | grep -c "$last_month" 2>/dev/null || echo 0)
        case "$month_count" in
            ''|*[!0-9]*) month_count=0 ;;
        esac

        # Debug output
        debug "Backup check: today=$today_count, yesterday=$yesterday_count, week=$week_count, month=$month_count"
        debug "Recent backups: $(echo "$backups" | head -5 | tr '\n' ' ')"

        if [ "$today_count" -ge 1 ] || [ "$yesterday_count" -ge 1 ]; then
            info "Backup from today or yesterday found."
        else
            error "No backup from today or yesterday found."
            error "Today: $today, Yesterday: $yesterday"
            error "Available backups: $(echo "$backups" | head -10 | tr '\n' ' ')"
            return 1
        fi

        if [ "$week_count" -ge 2 ]; then
            info "At least 2 backups from this week found."
        else
            error "Less than 2 backups from this week found."
            return 1
        fi

        if [ "$month_count" -ge 1 ]; then
            info "Backup from last month found."
        else
            error "No backup from last month found."
            return 1
        fi

        return 0
    }

    # Check backups (always run to verify repository state)
    info "Checking backups"
    if [ "$backup_exit" -eq 1 ]; then
        info "Backup created with warnings (some files skipped), verifying existing backups"
    elif [ "$backup_exit" -ne 0 ]; then
        error "Backup creation failed (exit code: $backup_exit), but checking existing backups anyway"
    fi
    check_backups
    check_exit=$?
    info "check_exit=$check_exit"

    # Use highest exit code as global exit code
    # Note: exit code 1 from Borg is a warning (archive created successfully, some files skipped)
    # Only exit codes >= 2 are actual failures
    global_exit=$(( backup_exit > prune_exit ? backup_exit : prune_exit ))
    global_exit=$(( compact_exit > global_exit ? compact_exit : global_exit ))
    global_exit=$(( check_exit > global_exit ? check_exit : global_exit ))
    debug "global_exit=$global_exit (backup=$backup_exit, prune=$prune_exit, compact=$compact_exit, check=$check_exit)"

    if [ "$(date +%u)" -eq 7 ]; then  # Sunday
        info "Running borg check (weekly integrity verification)"
        "$BORG_CMD" check --verify-data --verbose
        integrity_check_exit=$?
        if [ ${integrity_check_exit} -ne 0 ]; then
            error "Integrity check failed"
            global_exit=$(( integrity_check_exit > global_exit ? integrity_check_exit : global_exit ))
        fi
    fi
fi

# Replicate on success or Borg warnings (rc 1 = archive OK, some paths skipped).
# Only skip offsite rsync on hard failures (rc >= 2).
debug "About to check if should replicate: global_exit=${global_exit}"
if [ ${global_exit} -le 1 ]; then
    # Verify local repository before replicating; avoids copying corruption offsite
    # (Sundays may already have run borg check --verify-data; this is a quick structural check.)
    info "Running borg check before offsite replication"
    "$BORG_CMD" check
    pre_replicate_check_exit=$?
    if [ ${pre_replicate_check_exit} -ne 0 ]; then
        error "Pre-replication borg check failed; skipping rsync to rainbow"
        global_exit=${pre_replicate_check_exit}
    fi
fi

if [ ${global_exit} -le 1 ]; then
    info "Replicating Borg repo to rainbow"

    # Convert ssh:// URI to rsync format if needed
    RSYNC_DEST="$RAINBOW_PATH"
    SSH_OPTS="-o StrictHostKeyChecking=no"

    # Host-scope the offsite replica so rsync --delete on one machine cannot
    # wipe another machine's rainbow copy.
    # - cloud keeps the legacy path (existing offsite history).
    # - every other host appends -<hostname> to the cabinet base path.
    case "$HOSTNAME" in
        cloud)
            info "Using legacy rainbow path for cloud: $RAINBOW_PATH"
            ;;
        *)
            case "$RAINBOW_PATH" in
                *-"$HOSTNAME"|*-"$HOSTNAME"/)
                    ;;
                *)
                    RAINBOW_PATH=$(echo "$RAINBOW_PATH" | sed "s|/*\$|-$HOSTNAME|")
                    info "Host-scoped rainbow path: $RAINBOW_PATH"
                    ;;
            esac
            ;;
    esac

    case "$RAINBOW_PATH" in
        ssh://*)
            # Extract components from ssh://[user@]host[:port]/path format
            # Remove ssh:// prefix
            TEMP="${RAINBOW_PATH#ssh://}"
            
            # Extract path (everything after first /)
            PATH_PART="${TEMP#*/}"
            HOST_PART="${TEMP%%/*}"
            
            # Check for port using case statement
            case "$HOST_PART" in
                *:[0-9]*)
                    PORT="${HOST_PART##*:}"
                    HOST_PART="${HOST_PART%:*}"
                    SSH_OPTS="$SSH_OPTS -p $PORT"
                    ;;
            esac
            
            # Format for rsync: user@host:path
            # Expand ~ to full home directory path (rsync doesn't expand ~ on remote)
            case "$PATH_PART" in
                ~*)
                    # Extract username from HOST_PART (format: user@host or just host)
                    if [ "${HOST_PART#*@}" != "$HOST_PART" ]; then
                        REMOTE_USER="${HOST_PART%%@*}"
                    else
                        # If no user specified, default to current user or extract from SSH config
                        REMOTE_USER="tyler"
                    fi
                    # Replace ~ with /home/username using sed
                    EXPANDED_PATH=$(echo "$PATH_PART" | sed "s|^~|/home/${REMOTE_USER}|")
                    RSYNC_DEST="${HOST_PART}:${EXPANDED_PATH}"
                    ;;
                *)
                    RSYNC_DEST="${HOST_PART}:/${PATH_PART}"
                    ;;
            esac
            ;;
        *)
            RSYNC_DEST="$RAINBOW_PATH"
            ;;
    esac

    rsync -av --delete \
        --partial --partial-dir=.rsync-partial \
        --progress \
        --timeout=300 \
        -e "ssh $SSH_OPTS" \
        "$BORG_REPO/" \
        "$RSYNC_DEST/"

    replicate_exit=$?
    
    if [ ${replicate_exit} -eq 0 ]; then
        info "Successfully replicated to rainbow"
    else
        error "Failed to replicate to rainbow"
    fi
    
    global_exit=$(( replicate_exit > global_exit ? replicate_exit : global_exit ))
fi


if [ "$REPLICATE_ONLY" = true ]; then
    if [ ${global_exit} -eq 0 ]; then
        info "Replication finished successfully"
    else
        info "Replication finished with errors"
    fi
else
    if [ ${global_exit} -eq 0 ]; then
        info "Backup, Prune, Compact, and Check finished successfully"
    elif [ ${global_exit} -eq 1 ]; then
        info "Backup, Prune, Compact, and/or Check finished with warnings"
    else
        info "Backup, Prune, Compact, and/or Check finished with errors"
    fi
fi

exit ${global_exit}
