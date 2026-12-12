#!/usr/bin/env bash

OUT_DIR="./backup"
VERBOSE=false
CLEAN_BACKUP=false
_idx=
_fidx=
args=()
SECTIONS=(
    "pre-data"
    "data"
    "post-data"
)
declare -A SECTIONS_MAP

KEEP_DATA_FOR_TABLE=(
    "assets.media_asset_type"
    "authority.role"
    "catalog.age_rating"
    "catalog.identifier_type"
    "catalog.media_format"
    "catalog.release_type"
    "catalog.screen_format"
    "catalog.work_relationship_type"
    "catalog.work_type"
    "inventory.item_condition"
    "storage.location_type"
)
declare -A KEEP_DATA_FOR_TABLE_MAP

while getopts ":hcd:v" opt; do
    case $opt in
        h)
            sed 's/^[[:space:]][[:space:]]*/    /;' <<-EOF
				$0 [-v] [-c] [-d <dir>]
	    			-v       Enable verbose logging
	    			-c       Enable a "clean" database dump (no data from staging or users)
	    			-d <dir> Specify the directory to dump the data into.  Default: ./backup
	    			-h       Usage help
				EOF
            exit 0
            ;;
        v)
            VERBOSE=true
            ;;

        c)
            CLEAN_BACKUP=true
            ;;

        d)
            OUT_DIR="${OPTARG}"
            ;;

        \?)
            echo "Error: Invalid option -$OPTARG" >&2
            exit 1
            ;;

        :)
            echo "Error: Option -$OPTARG requires an argument." >&2
            exit 1
            ;;
    esac
done

keep_table_data() {
    [[ -n "${KEEP_DATA_FOR_TABLE_MAP[$1]+set}" ]] || return 1
    return 0
}

next_idx() {

    if [[ -z "${_idx}" || -n $1 ]]; then
        _idx=${1:-0}
    else
        _idx=$((_idx + 1))
    fi
    _fidx=$(printf "%02d" ${_idx})
}

schemas2args() {
    [[ "${#args[*]}" -gt 0 ]] && return

    local var="${1}"
    local switch="${2}"

    mapfile -t words <<< "${var}"

    for w in "${words[@]}"; do
        args+=("${switch}" "$w")
    done
    unset words
}

log() {
    $VERBOSE || return 0

    printf "$@"
    return 0
}

error() {
    printf "$@" >&2
}

fail() {
    error "$@"
    exit 1
}

abort() {
    error "\n\n Ctrl+C detected. Aborting script...\n"
    exit 130
}

trap abort INT

filter() {
    # If not worried about a clean backup
    #     or not in the data stage
    # just return the pipe data immediately
    if ! $CLEAN_BACKUP || [[ "$1" != "data" ]]; then
        cat
        return
    fi

    local data_start_pattern="^COPY[[:space:]]+([^[:space:]]+)[[:space:]]+\\(([^,\\)]+).*[[:space:]]+FROM[[:space:]]+.*;$"
    #COPY ai.release_embedding (release_embedding_id, release_id, model_name, embedding, generated_at) FROM stdin;

    local data_end_pattern="^\\\.$"
    local set_pattern="^SELECT pg_catalog.setval\\('([^']+)',[[:space:]]+([[:digit:]]+),[[:space:]]+([^\\)]+)\\);$"
    #SELECT pg_catalog.setval('staging.stg_music_stg_music_id_seq', 1, false);

    local line
    local in_data_block=false
    local table
    local id_field
    local id_seq
    local idx
    local bool
    local -A id_seq_fields

    while IFS= read -r line; do
        # IF we are processing a data block
        if $in_data_block; then
            # IF we found the end of data
            # - clear the table variable
            # - reset in_data_block to false
            if [[ "$line" =~ $data_end_pattern ]]; then
                in_data_block=false
                table=""

            # ELSE IF we don't need to keep the data
            # - short the loop to the next line
            elif ! keep_table_data "$table"; then
                continue
            fi
        fi

        # IF we found the start of a data block
        # - set in_data_block to true
        # - save the table name
        # - get the id_field name
        # - map the table_id_field to the table
        if [[ "$line" =~ $data_start_pattern ]]; then
            in_data_block=true
            table="${BASH_REMATCH[1]}"
            id_field="${BASH_REMATCH[2]}"
            id_seq_fields["${table}_${id_field}_seq"]="$table"
        fi

        # IF we found a setval statement
        # - save the id_seq
        # - save the table, by way of the lookup we created at the data block start
        # - save the index value
        # - save to true/false state
        if [[ "$line" =~ $set_pattern ]]; then
            id_seq="${BASH_REMATCH[1]}"
            table="${id_seq_fields["$id_seq"]}"
            idx="${BASH_REMATCH[2]}"
            bool="${BASH_REMATCH[3]}"

            # IF the table shouldn't have data
            #    AND the idx value is not 1
            #    AND the bool is true
            # - update the line to set idx to 1 and bool to false
            if [[ -z "${KEEP_DATA_FOR_TABLE_MAP["$table"]+set}" && "$idx" -gt 1 && "$bool" =~ true ]]; then
                line=$(sed -E 's/, [[:digit:]]+, true/, 1, false/;' <<<"${line}")
            fi
        fi

        printf '%s\n' "$line"
    done

    return 0
}

next_idx # Initialize the index counter

# Fetch all user-defined schemas, but don't need public
SCHEMAS=$(
    psql -U "$DB_USER" \
         -h "${DB_HOST}" \
         -d "$DB_NAME" \
         -Atc "SELECT schema_name FROM information_schema.schemata WHERE schema_name NOT IN ('information_schema', 'pg_catalog', 'pg_toast') AND schema_name NOT LIKE 'pg_temp_%';"\
    | sort \
    | sed '/public/d;'
)

schemas2args "${SCHEMAS}" "-N"

mkdir -vp "${OUT_DIR}" \
    || fail "Error creating directory ${OUT_DIR}\n"

log "Dumping to ${OUT_DIR}\n"

# Dump the global info
log "Global\n"
pg_dumpall -h "${DB_HOST}" \
           -U "${DB_USER}" \
           --roles-only \
           --no-role-passwords \
           --restrict-key="DisableCodeExecution" \
           -f "${OUT_DIR}/${_fidx}_roles.sql" && next_idx || fail "\n"

# Dump the non-schema info for the database
log "DB '${DB_NAME}'\n"
pg_dump    -h "${DB_HOST}" \
           -U "${DB_USER}" \
           -d "${DB_NAME}" \
           -C \
           -c \
           -s \
           -O \
           -x \
           --if-exists "${args[@]}" \
           --restrict-key="DisableCodeExecution" \
           -f "${OUT_DIR}/${_fidx}_database_globals.sql" && next_idx || fail "\n"

# Create the *data subdirectories, and store their names
for section in "${SECTIONS[@]}"; do
    sub_dir="${_fidx}_${section}"
    mkdir -p "${OUT_DIR}/${sub_dir}" &>/dev/null && next_idx || fail "Error creating directory ${OUT_DIR}/${sub_dir}\n"
    SECTIONS_MAP+=(["${section}"]="${sub_dir}")
done

# Create the keep_data_in_table map
for schema_table in "${KEEP_DATA_FOR_TABLE[@]}"; do
    KEEP_DATA_FOR_TABLE_MAP["${schema_table}"]=1
done

# Dump the pre-data, data, post-data for each schema
for SCHEMA in $SCHEMAS; do
    log "SCHEMA %15s > " "'${SCHEMA}'"

    for section in "${SECTIONS[@]}"; do
        sub_dir="${OUT_DIR}/${SECTIONS_MAP["${section}"]}"
    
        pg_dump -h "${DB_HOST}" \
                -U "$DB_USER" \
                -d "$DB_NAME" \
                -n "$SCHEMA" \
                --restrict-key="DisableCodeExecution" \
                --section="${section}" \
                "${sargs[@]}" \
                -O \
                -x \
        | filter $section \
        > "${sub_dir}/${_fidx}_${SCHEMA}.sql" || fail "\n"

    done

    log "%6d lines %7d bytes\n" $(wc -cl --total only "${OUT_DIR}/"*data"/${_fidx}_${SCHEMA}.sql")

    next_idx
done

