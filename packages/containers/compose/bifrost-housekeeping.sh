#!/bin/sh
# Sidecar housekeeping for Bifrost accounting storage:
#   1. Ages large payload columns in PostgreSQL logs in bounded batches while preserving metrics.
#   2. Deduplicates derived payload columns when the raw request/response payload is present.
#   3. Exports verified metric CSV snapshots and integrity-checked SQLite config backups.
#   4. Reclaims bloated table storage with a bounded lock timeout only above size and bloat gates.
#
# Usage: /bin/sh /housekeeping.sh [loop|once|check|snapshot-db]
set -eu

MODE="${1:-loop}"

PGHOST="${BIFROST_PG_HOST:-bifrost-postgres}"
PGUSER="${BIFROST_PG_USER:-bifrost}"
PGDATABASE="${BIFROST_PG_DB:-bifrost}"
export PGHOST PGUSER PGDATABASE

PASSWORD_FILE="${BIFROST_PG_PASSWORD_FILE:-/run/secrets/bifrost_pg_password}"
RETENTION_DAYS="${BIFROST_CONTENT_RETENTION_DAYS:-3}"
BATCH="${BIFROST_PRUNE_BATCH:-2000}"
INTERVAL_S="${BIFROST_HOUSEKEEP_INTERVAL_S:-21600}"
VACUUM_BLOAT_RATIO="${BIFROST_VACUUM_BLOAT_RATIO:-2}"
VACUUM_MIN_BYTES="${BIFROST_VACUUM_MIN_BYTES:-2147483648}"
SNAPSHOT_DIR="${BIFROST_SNAPSHOT_DIR:-/snapshots}"
SNAPSHOT_KEEP="${BIFROST_SNAPSHOT_KEEP:-7}"
CONFIG_DB="${BIFROST_CONFIG_DB:-/gateway-data/config.db}"

CONTENT_COLS="input_history raw_request output_message raw_response
    passthrough_request_body passthrough_response_body
    responses_input_history responses_output embedding_input embedding_output
    tools tool_calls content_summary list_models_output
    speech_input speech_output transcription_input transcription_output
    image_generation_input image_generation_output image_edit_input image_variation_input
    video_generation_input video_generation_output video_edit_input video_retrieve_output
    video_download_output video_list_output video_delete_output
    ocr_input ocr_output rerank_output"
ONE_COPY_PAIRS="input_history:raw_request output_message:raw_response"
SNAP_COLS="id, timestamp, created_at, provider, model, alias, canonical_model_name,
    virtual_key_name, user_name, object_type, status, stop_reason, stream,
    latency, cost, prompt_tokens, completion_tokens, total_tokens,
    cached_read_tokens, token_usage, service_tier, speed, inference_geo"

_log() {
    printf '[bifrost-housekeeper] %s\n' "$*"
}

_require_uint() {
    case "$1" in
        ''|*[!0-9]*)
            _log "Invalid integer parameter: $2"
            return 1
            ;;
    esac
    return 0
}

_validate_stamp() {
    case "$1" in
        ''|*[!0-9A-Za-z._-]*)
            _log "Invalid snapshot stamp."
            return 1
            ;;
    esac
    return 0
}

_validate_safe_path() {
    _val="$1"
    _label="$2"
    if [ -z "$_val" ]; then
        _log "Empty path parameter: $_label"
        return 1
    fi
    _tab="$(printf '\t')"
    _cr="$(printf '\r')"
    _nl='
'
    case "$_val" in
        *\'*|*\"*|*\?*|*\#*|*' '*|*"$_tab"*|*"$_cr"*|*"$_nl"*)
            _log "Invalid characters in path parameter: $_label"
            return 1
            ;;
    esac
    return 0
}

_load_pg_password() {
    if [ -n "${PGPASSWORD:-}" ]; then
        return 0
    fi
    if [ -f "$PASSWORD_FILE" ] && [ ! -L "$PASSWORD_FILE" ]; then
        PGPASSWORD="$(tr -d '\r\n' < "$PASSWORD_FILE")"
        export PGPASSWORD
    fi
}

_psql_query() {
    psql -v ON_ERROR_STOP=1 -tAc "$1"
}

_psql_scalar() {
    _out="$(_psql_query "$1")" || return $?
    printf '%s' "$_out" | tr -d ' \r\n'
}

resolve_columns() {
    if ! present_raw="$(_psql_query "select string_agg(column_name, ' ') from information_schema.columns where table_schema = current_schema() and table_name = 'logs'" 2>/dev/null)"; then
        return 1
    fi
    present=" ${present_raw} "
    HAS_CONTENT=""
    SET_NULL=""
    DEDUP_WHERE=""
    DEDUP_SET=""
    missing=""
    if [ "$present" = "  " ]; then
        return 1
    fi
    for col in $CONTENT_COLS; do
        case "$present" in
            *" $col "*)
                HAS_CONTENT="${HAS_CONTENT:+$HAS_CONTENT or }coalesce($col,'') <> ''"
                SET_NULL="${SET_NULL:+$SET_NULL, }$col = null"
                ;;
            *)
                missing="$missing $col"
                ;;
        esac
    done
    for pair in $ONE_COPY_PAIRS; do
        derived="${pair%%:*}"
        raw="${pair#*:}"
        case "$present" in *" $derived "*) ;; *) continue ;; esac
        case "$present" in *" $raw "*) ;; *) continue ;; esac
        DEDUP_WHERE="${DEDUP_WHERE:+$DEDUP_WHERE or }(coalesce($raw,'') <> '' and coalesce($derived,'') <> '')"
        DEDUP_SET="${DEDUP_SET:+$DEDUP_SET, }$derived = case when coalesce($raw,'') <> '' then null else $derived end"
    done
    if [ -n "$missing" ]; then
        _log "Skipping absent logs columns:${missing}"
    fi
    if [ -z "$HAS_CONTENT" ]; then
        return 1
    fi
    HAS_CONTENT="(${HAS_CONTENT})"
    return 0
}

snapshot_stats_csv() {
    stamp="$1"
    _validate_stamp "$stamp" || return 1
    _validate_safe_path "$SNAPSHOT_DIR" "BIFROST_SNAPSHOT_DIR" || return 1
    if [ ! -d "$SNAPSHOT_DIR" ] || [ -L "$SNAPSHOT_DIR" ]; then
        _log "Skipping stats snapshot: invalid snapshot directory $SNAPSHOT_DIR"
        return 1
    fi
    tmp="$SNAPSHOT_DIR/.bifrost-stats-$stamp.csv.gz.tmp"
    out="$SNAPSHOT_DIR/bifrost-stats-$stamp.csv.gz"
    rcf="${TMPDIR:-/tmp}/.bifrost-stats-psql.$$.rc"
    errf="${TMPDIR:-/tmp}/.bifrost-stats-psql.$$.err"
    rm -f "$tmp" "$rcf" "$errf"

    if { psql -v ON_ERROR_STOP=1 -tAc "COPY (SELECT $SNAP_COLS FROM logs) TO STDOUT WITH CSV HEADER" 2>"$errf"; echo $? > "$rcf"; } \
        | gzip -6 > "$tmp" 2>/dev/null; then
        grc=0
    else
        grc=$?
    fi
    prc="$(cat "$rcf" 2>/dev/null || echo missing)"
    nlines="$(gzip -dc "$tmp" 2>/dev/null | head -n 2 | wc -l | tr -d ' ')"

    if [ "$prc" = "0" ] && [ "$grc" = "0" ] && [ "${nlines:-0}" -ge 2 ]; then
        mv "$tmp" "$out"
        _log "Published stats snapshot: $(basename "$out")"
        rm -f "$rcf" "$errf"
        return 0
    fi

    rm -f "$tmp"
    err_snippet="$(head -c 200 "$errf" 2>/dev/null | tr '\n' ' ' || true)"
    rm -f "$rcf" "$errf"
    _log "Stats snapshot rejected (psql_rc=$prc gzip_rc=$grc lines=${nlines:-0}); existing snapshot retained. $err_snippet"
    return 1
}

snapshot_config_db() {
    stamp="$1"
    _validate_stamp "$stamp" || return 1
    _validate_safe_path "$SNAPSHOT_DIR" "BIFROST_SNAPSHOT_DIR" || return 1
    _validate_safe_path "$CONFIG_DB" "BIFROST_CONFIG_DB" || return 1
    if [ ! -d "$SNAPSHOT_DIR" ] || [ -L "$SNAPSHOT_DIR" ]; then
        _log "Skipping config DB snapshot: invalid snapshot directory $SNAPSHOT_DIR"
        return 1
    fi
    if [ ! -f "$CONFIG_DB" ] || [ -L "$CONFIG_DB" ]; then
        _log "Skipping config DB snapshot: source missing or symlink ($CONFIG_DB)"
        return 1
    fi
    if ! command -v sqlite3 >/dev/null 2>&1; then
        _log "Skipping config DB snapshot: sqlite3 binary unavailable"
        return 1
    fi

    dbtmp="$SNAPSHOT_DIR/.bifrost-config-$stamp.db.tmp.$$"
    dbout="$SNAPSHOT_DIR/bifrost-config-$stamp.db"
    rm -f "$dbtmp"

    # Preferred: consistent online .backup of the live DB. Works on the read-only mount whenever the
    # gateway holds the WAL database open (its -shm exists).
    if ! sqlite3 "file:$CONFIG_DB?mode=ro" ".backup '$dbtmp'" >/dev/null 2>&1; then
        rm -f "$dbtmp"
        # Fallback: a WAL database without a pre-existing -shm (gateway stopped or crashed) cannot be
        # opened read-only in place. Stage main DB plus -wal/-shm sidecars into writable /tmp and back
        # up from the staged copy; integrity verification below still gates promotion.
        stage_dir="$(mktemp -d "${TMPDIR:-/tmp}/bifrost-config-stage.XXXXXX")" || {
            _log "Failed to create SQLite staging directory."
            return 1
        }
        stage_db="$stage_dir/config.db"
        if ! cp "$CONFIG_DB" "$stage_db"; then
            rm -rf "$stage_dir"
            _log "Config DB staging copy failed; existing snapshot retained."
            return 1
        fi
        for sidecar in "-wal" "-shm"; do
            src_sidecar="${CONFIG_DB}${sidecar}"
            if [ -f "$src_sidecar" ] && [ ! -L "$src_sidecar" ]; then
                if ! cp "$src_sidecar" "${stage_db}${sidecar}"; then
                    rm -rf "$stage_dir"
                    _log "Config DB sidecar staging copy failed; existing snapshot retained."
                    return 1
                fi
            fi
        done
        if ! sqlite3 "$stage_db" ".backup '$dbtmp'" >/dev/null 2>&1; then
            rm -rf "$stage_dir"
            rm -f "$dbtmp"
            _log "Config DB backup failed; existing snapshot retained."
            return 1
        fi
        rm -rf "$stage_dir"
    fi

    if [ ! -s "$dbtmp" ]; then
        rm -f "$dbtmp"
        _log "Config DB backup produced empty file; existing snapshot retained."
        return 1
    fi

    pages=""
    if pages_raw="$(sqlite3 "file:$dbtmp?mode=ro&immutable=1" "PRAGMA page_count;" 2>/dev/null)"; then
        pages="$(printf '%s' "$pages_raw" | tr -d ' \r\n')"
    else
        pages="0"
    fi
    integrity="$(sqlite3 "file:$dbtmp?mode=ro&immutable=1" "PRAGMA integrity_check;" 2>&1 || true)"
    integrity="$(printf '%s' "$integrity" | tr -d '\r')"
    if [ "${pages:-0}" -gt 0 ] 2>/dev/null && [ "$integrity" = "ok" ]; then
        mv "$dbtmp" "$dbout"
        _log "Published verified config DB snapshot: $(basename "$dbout") (pages=$pages)"
        return 0
    fi

    rm -f "$dbtmp"
    _log "Config DB integrity verification failed (pages=${pages:-0} integrity=$(printf '%s' "$integrity" | tr '\n' ' ' | cut -c1-160)); existing snapshot retained."
    return 1
}

prune_snapshots() {
    _require_uint "$SNAPSHOT_KEEP" "BIFROST_SNAPSHOT_KEEP" || return 1
    _validate_safe_path "$SNAPSHOT_DIR" "BIFROST_SNAPSHOT_DIR" || return 1
    if [ ! -d "$SNAPSHOT_DIR" ] || [ -L "$SNAPSHOT_DIR" ]; then
        return 0
    fi
    for prefix in "bifrost-stats-" "bifrost-config-"; do
        suffix=".csv.gz"
        if [ "$prefix" = "bifrost-config-" ]; then
            suffix=".db"
        fi
        # Sort by mtime newest-first via ls -1t piped into IFS= read -r (no word splitting).
        (
            ls -1t "$SNAPSHOT_DIR"/"${prefix}"*"${suffix}" 2>/dev/null || true
        ) | {
            count=0
            while IFS= read -r candidate; do
                [ -n "$candidate" ] || continue
                [ -f "$candidate" ] && [ ! -L "$candidate" ] || continue
                count=$((count + 1))
                if [ "$count" -gt "$SNAPSHOT_KEEP" ]; then
                    rm -f -- "$candidate"
                    _log "Pruned expired snapshot: $(basename "$candidate")"
                fi
            done
        }
    done
    return 0
}

_batch_update_logs() {
    where_clause="$1"
    set_clause="$2"
    total=0
    while :; do
        if ! batch_raw="$(_psql_query "
            with victim as (
                select id from logs
                where ${where_clause}
                limit ${BATCH}
            )
            update logs set ${set_clause} where id in (select id from victim) returning 1" 2>/dev/null)"; then
            return 1
        fi
        if [ -z "$batch_raw" ]; then
            batch_count=0
        else
            batch_count="$(printf '%s\n' "$batch_raw" | grep -c '^1$' || true)"
        fi
        batch_count="${batch_count:-0}"
        if [ "$batch_count" -eq 0 ]; then
            break
        fi
        total=$((total + batch_count))
    done
    printf '%s' "$total"
}

run_housekeeping_once() {
    run_mode="$1"
    _require_uint "$RETENTION_DAYS" "BIFROST_CONTENT_RETENTION_DAYS" || return 1
    _require_uint "$BATCH" "BIFROST_PRUNE_BATCH" || return 1
    _require_uint "$VACUUM_BLOAT_RATIO" "BIFROST_VACUUM_BLOAT_RATIO" || return 1
    _require_uint "$VACUUM_MIN_BYTES" "BIFROST_VACUUM_MIN_BYTES" || return 1
    _validate_safe_path "$SNAPSHOT_DIR" "BIFROST_SNAPSHOT_DIR" || return 1
    _validate_safe_path "$CONFIG_DB" "BIFROST_CONFIG_DB" || return 1

    _load_pg_password
    if ! _psql_query "select 1" >/dev/null 2>&1; then
        _log "PostgreSQL unavailable; skipping housekeeping pass."
        return 1
    fi
    if ! resolve_columns; then
        _log "Could not resolve logs payload columns; skipping housekeeping pass."
        return 1
    fi

    pending="$(_psql_scalar "select count(*) from logs where timestamp < now() - interval '${RETENTION_DAYS} days' and ${HAS_CONTENT}")" || return 1
    pending="${pending:-0}"
    _require_uint "$pending" "pending_count" || return 1

    if [ "$run_mode" = "check" ]; then
        _log "Pending payload ageing rows: ${pending} (retention=${RETENTION_DAYS}d)"
        if [ -n "$DEDUP_WHERE" ]; then
            dup_count="$(_psql_scalar "select count(*) from logs where ${DEDUP_WHERE}")" || return 1
            _log "Pending deduplication rows: ${dup_count:-0}"
        fi
        return 0
    fi

    if [ "$pending" -gt 0 ]; then
        aged="$(_batch_update_logs "timestamp < now() - interval '${RETENTION_DAYS} days' and ${HAS_CONTENT}" "${SET_NULL}")" || return 1
        _log "Aged payload columns on ${aged} rows."
    fi

    if [ -n "$DEDUP_WHERE" ]; then
        dup_count="$(_psql_scalar "select count(*) from logs where ${DEDUP_WHERE}")" || return 1
        dup_count="${dup_count:-0}"
        _require_uint "$dup_count" "dedup_count" || return 1
        if [ "$dup_count" -gt 0 ]; then
            deduped="$(_batch_update_logs "${DEDUP_WHERE}" "${DEDUP_SET}")" || return 1
            _log "Deduplicated derived payload columns on ${deduped} rows."
        fi
    fi

    stamp="$(date +%Y%m%d)"
    stats_ok=0
    db_ok=0
    if snapshot_stats_csv "$stamp"; then
        stats_ok=1
    fi
    if snapshot_config_db "$stamp"; then
        db_ok=1
    fi
    if [ "$stats_ok" -eq 1 ] || [ "$db_ok" -eq 1 ]; then
        prune_snapshots
    fi

    size_bytes="$(_psql_scalar "select pg_total_relation_size('logs')")" || return 1
    size_bytes="${size_bytes:-0}"
    _require_uint "$size_bytes" "logs_total_bytes" || return 1
    if [ "$size_bytes" -lt "$VACUUM_MIN_BYTES" ]; then
        return 0
    fi

    table_bytes="$(_psql_scalar "select pg_table_size('logs')")" || return 1
    table_bytes="${table_bytes:-0}"
    _require_uint "$table_bytes" "logs_table_bytes" || return 1
    needed="$(_psql_scalar "
        with full_rows as (
            select avg(pg_column_size(t.*)) w from (
                select * from logs where ${HAS_CONTENT} order by random() limit 2000
            ) t
        ),
        empty_rows as (
            select avg(pg_column_size(t.*)) w from (
                select * from logs where not ${HAS_CONTENT} order by random() limit 2000
            ) t
        ),
        counts as (
            select count(*) filter (where ${HAS_CONTENT}) nf,
                   count(*) filter (where not ${HAS_CONTENT}) ne
            from logs
        )
        select coalesce(round(
            coalesce((select w from full_rows), 0) * (select nf from counts) +
            coalesce((select w from empty_rows), 0) * (select ne from counts)
        ), 0)::bigint")" || return 1
    needed="${needed:-0}"
    _require_uint "$needed" "logs_needed_bytes" || return 1

    if [ "$needed" -gt 0 ] && [ "$table_bytes" -gt $((needed * VACUUM_BLOAT_RATIO)) ]; then
        _log "Reclaiming bloated logs table (table=$((table_bytes / 1048576))MB est=$((needed / 1048576))MB)"
        if ! PGOPTIONS="${PGOPTIONS:-} -c lock_timeout=10s" psql -v ON_ERROR_STOP=1 -c "VACUUM (FULL, ANALYZE) logs" >/dev/null 2>&1; then
            _log "VACUUM FULL skipped or timed out; will retry next cycle."
        fi
    fi
    return 0
}

case "$MODE" in
    once|check)
        run_housekeeping_once "$MODE"
        ;;
    snapshot-db)
        snapshot_config_db "${2:-$(date +%Y%m%d)}"
        ;;
    loop)
        _require_uint "$INTERVAL_S" "BIFROST_HOUSEKEEP_INTERVAL_S"
        _log "Starting loop (interval=${INTERVAL_S}s retention=${RETENTION_DAYS}d)"
        sleep 60
        while :; do
            if ! run_housekeeping_once once; then
                _log "Housekeeping cycle reported an error; continuing on schedule."
            fi
            sleep "$INTERVAL_S"
        done
        ;;
    *)
        printf 'Usage: %s [loop|once|check|snapshot-db]\n' "$0" >&2
        exit 1
        ;;
esac
