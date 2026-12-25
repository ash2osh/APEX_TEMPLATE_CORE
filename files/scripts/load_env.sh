#!/usr/bin/env bash
# Source this file to load a strict KEY=VALUE .env file without executing it.

project_env_repo_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd -P)"
PROJECT_ENV_FILE="${1:-${PROJECT_ENV_FILE:-$project_env_repo_root/.env}}"
# The SQLcl pool controls are the only project-file values an operator may override explicitly per process.
project_env_inherited_pool_sessions_present=${SQLCL_PERSISTENT_SESSIONS+x}
project_env_inherited_pool_sessions=${SQLCL_PERSISTENT_SESSIONS-}
project_env_inherited_pool_readers_present=${SQLCL_POOL_MAX_READERS+x}
project_env_inherited_pool_readers=${SQLCL_POOL_MAX_READERS-}
unset PROD_SQLCL_CONNECTION PROD_EXPECTED_USER PROD_SCHEMA
unset STAGING_SQLCL_CONNECTION STAGING_EXPECTED_USER STAGING_SCHEMA
unset ORDS_SCHEMA ORDS_SQLCL_CONNECTION ORDS_EXPECTED_USER
unset INSTALL_UC_APX UC_APX_SKILLS_AGENT AGENT_STYLE AGENT_STYLE_LEARNING
unset APEX_WORKSPACE_USERNAME
unset MIGRATION_SCHEMA MIGRATION_SQLCL_CONNECTION MIGRATION_EXPECTED_USER
unset STAGING_MIGRATION_SCHEMA STAGING_MIGRATION_SQLCL_CONNECTION STAGING_MIGRATION_EXPECTED_USER
unset PROD_MIGRATION_SCHEMA PROD_MIGRATION_SQLCL_CONNECTION PROD_MIGRATION_EXPECTED_USER
unset MIGRATION_APPLY_TIMEOUT_SECONDS MIGRATION_CHECK_TIMEOUT_SECONDS MIGRATION_CHECK_BATCH_BYTES
unset MIGRATION_PREFLIGHT_INVENTORY_RETRIES
# A DBA connection comes only from the file: an inherited value must not reach the caller.
unset DEV_DBA_SQLCL_CONNECTION STAGING_DBA_SQLCL_CONNECTION PROD_DBA_SQLCL_CONNECTION STAGING_NEUTRALIZE_PRINCIPALS
# SQLcl's restriction for release files can be switched off in the file only, never by an inherited value.
unset SQLCL_RESTRICTED
# The DEV shorthand comes only from the file too; an inherited value must not reach the caller.
unset DEV_SCHEMA DEV_SQLCL_CONNECTION DEV_EXPECTED_USER

# README.md documents a relative PROJECT_ENV_FILE. Resolve it against the
# repository root when it is not found relative to the caller's directory, so a
# wrapper run from a subdirectory finds the same file as one run from the root.
# The drive-letter arm keeps Git Bash from treating C:/... as relative.
case "$PROJECT_ENV_FILE" in
  /*|[A-Za-z]:[/\\]*) ;;
  *)
    if [ ! -f "$PROJECT_ENV_FILE" ] && [ -f "$project_env_repo_root/$PROJECT_ENV_FILE" ]; then
      PROJECT_ENV_FILE="$project_env_repo_root/$PROJECT_ENV_FILE"
    fi
    ;;
esac

# Git Bash (MSYS) hands a native Windows program such as python.exe an unconverted
# /c/... path when the path holds glob characters like [1], and python then looks
# for C:\c\.... Shadow python3 on Windows shells only: absolute POSIX paths that
# exist (or whose parent exists, for an output location) go through cygpath -m.
# Every other argument, and every other platform, is passed through untouched.
case "$(uname -s 2>/dev/null)" in
  MINGW*|MSYS*|CYGWIN*)
    if command -v cygpath >/dev/null 2>&1; then
      python3() {
        local python_arg python_args=()
        for python_arg in "$@"; do
          case "$python_arg" in
            /*)
              if [ -e "$python_arg" ] || [ -d "${python_arg%/*}" ]; then
                python_args+=("$(cygpath -m -- "$python_arg")")
              else
                python_args+=("$python_arg")
              fi
              ;;
            *) python_args+=("$python_arg") ;;
          esac
        done
        command python3 "${python_args[@]}"
      }
    fi
    ;;
esac

project_env_fail() {
  unset project_env_repo_root
  echo "project environment error: $*" >&2
  return 1
}

# Bash matches [A-Z], [A-Za-z] and [[:alnum:]] by the user's locale: under
# en_US.UTF-8 they accept accented letters, which load_env.ps1 and the Python
# resolver reject. Match in the C locale so all three agree.
project_env_match() {
  local LC_ALL=C
  [[ "$1" =~ $2 ]]
}

# Phase 2 release switch: the template release is apexRelease in template-manifest.json, and a
# manifest without the key is the 26.1 template. sed reads it because this loader must not need
# Python. scripts/template_release.py applies the same rule. An unreadable manifest is refused.
project_env_read_apex_release() {
  local manifest="$project_env_repo_root/template-manifest.json" value=""
  if [ ! -f "$manifest" ]; then
    project_env_fail "template manifest not found: $manifest"
    return 1
  fi
  if grep -q '"apexRelease"' "$manifest"; then
    value="$(sed -n 's/^[[:space:]]*"apexRelease"[[:space:]]*:[[:space:]]*"\([^"]*\)"[[:space:]]*,\{0,1\}[[:space:]]*$/\1/p' "$manifest" | head -n 1)"
  else
    value=26.1
  fi
  case "$value" in
    26.1|26.2) project_env_apex_release="$value" ;;
    *) project_env_fail "cannot read apexRelease (26.1 or 26.2) from $manifest"; return 1 ;;
  esac
}
if ! project_env_read_apex_release; then
  return 1 2>/dev/null || exit 1
fi

if [ ! -f "$PROJECT_ENV_FILE" ]; then
  project_env_fail "configuration file not found: $PROJECT_ENV_FILE (copy .env.example to .env)"
  return 1 2>/dev/null || exit 1
fi

# Windows PowerShell 5.1 writes UTF-16 for `>` and Out-File, and PowerShell
# decodes it, but Bash would read garbage and fail with an unreadable
# "invalid line" message. Say what is wrong instead.
project_env_bom="$(head -c 2 "$PROJECT_ENV_FILE" | od -An -tx1 | tr -d ' \n')"
if [ "$project_env_bom" = fffe ] || [ "$project_env_bom" = feff ]; then
  project_env_fail "$PROJECT_ENV_FILE is UTF-16; save it as UTF-8 (a UTF-8 byte-order mark is fine)"
  unset project_env_bom
  return 1 2>/dev/null || exit 1
fi
unset project_env_bom

project_env_seen_keys=()
project_env_first_line=true
project_env_oracle_identifier_regex='^[A-Z][A-Z0-9_$#]{0,127}$'
project_env_oracle_prefix_regex='^[A-Z][A-Z0-9_$#]*(,[A-Z][A-Z0-9_$#]*)*$'
while IFS= read -r project_env_line || [ -n "$project_env_line" ]; do
  project_env_line="${project_env_line%$'\r'}"
  if [ "$project_env_first_line" = true ]; then
    project_env_line="${project_env_line#$'\xEF\xBB\xBF'}"
    project_env_first_line=false
  fi
  case "$project_env_line" in
    '#'*) continue ;;
  esac
  # A line of only whitespace is not a configuration error. PowerShell's
  # IsNullOrWhiteSpace already skips one, so Bash must agree, or a .env
  # authored on Windows loads there and fails on Linux.
  if [ -z "${project_env_line//[[:space:]]/}" ]; then
    continue
  fi
  if ! project_env_match "$project_env_line" '^([A-Z][A-Z0-9_]*)=(.*)$'; then
    project_env_fail "invalid line in $PROJECT_ENV_FILE"
    return 1 2>/dev/null || exit 1
  fi
  project_env_key="${BASH_REMATCH[1]}"
  project_env_value="${BASH_REMATCH[2]}"
  case "$project_env_key" in
    INSTALL_UC_APX|UC_APX_SKILLS_AGENT)
      # 26.1 keeps its uc-apx settings; 26.2 retired them and refuses them.
      if [ "$project_env_apex_release" = 26.2 ]; then
        project_env_fail "uc-apx settings are retired; remove INSTALL_UC_APX and UC_APX_SKILLS_AGENT from .env"
        return 1 2>/dev/null || exit 1
      fi
      ;;
    PROJECT_NAME|DEVELOPER_NAME|DB_ENVIRONMENT|APEX_APP_ID|APEX_WORKSPACE_USERNAME|\
    AGENT_STYLE|AGENT_STYLE_LEARNING|\
    TABLES_SCHEMA|TABLES_PREFIXES|TABLES_SQLCL_CONNECTION|TABLES_EXPECTED_USER|\
    CODE_SCHEMA|CODE_PREFIXES|CODE_SQLCL_CONNECTION|CODE_EXPECTED_USER|\
    APEX_PARSING_SCHEMA|APEX_SQLCL_CONNECTION|APEX_EXPECTED_USER|\
    PROD_SQLCL_CONNECTION|PROD_EXPECTED_USER|PROD_SCHEMA|\
    STAGING_SQLCL_CONNECTION|STAGING_EXPECTED_USER|STAGING_SCHEMA|\
    ORDS_SCHEMA|ORDS_SQLCL_CONNECTION|ORDS_EXPECTED_USER|\
    MIGRATION_SCHEMA|MIGRATION_SQLCL_CONNECTION|MIGRATION_EXPECTED_USER|\
    STAGING_MIGRATION_SCHEMA|STAGING_MIGRATION_SQLCL_CONNECTION|STAGING_MIGRATION_EXPECTED_USER|\
    PROD_MIGRATION_SCHEMA|PROD_MIGRATION_SQLCL_CONNECTION|PROD_MIGRATION_EXPECTED_USER|\
    MIGRATION_APPLY_TIMEOUT_SECONDS|MIGRATION_CHECK_TIMEOUT_SECONDS|MIGRATION_CHECK_BATCH_BYTES|\
    MIGRATION_PREFLIGHT_INVENTORY_RETRIES|SQLCL_PERSISTENT_SESSIONS|SQLCL_POOL_MAX_READERS|SQLCL_RESTRICTED|\
    DEV_DBA_SQLCL_CONNECTION|STAGING_DBA_SQLCL_CONNECTION|PROD_DBA_SQLCL_CONNECTION|STAGING_NEUTRALIZE_PRINCIPALS|\
    DEV_SCHEMA|DEV_SQLCL_CONNECTION|DEV_EXPECTED_USER) ;;
    *)
      project_env_fail "unsupported setting in $PROJECT_ENV_FILE: $project_env_key"
      return 1 2>/dev/null || exit 1
      ;;
  esac
  for project_env_seen_key in "${project_env_seen_keys[@]}"; do
    if [ "$project_env_seen_key" = "$project_env_key" ]; then
      project_env_fail "duplicate setting in $PROJECT_ENV_FILE: $project_env_key"
      return 1 2>/dev/null || exit 1
    fi
  done
  project_env_quoted=false
  if [ "${#project_env_value}" -ge 2 ]; then
    if [[ "$project_env_value" == \"*\" ]] || [[ "$project_env_value" == \'*\' ]]; then
      project_env_value="${project_env_value:1:${#project_env_value}-2}"
      project_env_quoted=true
    fi
  elif [[ "$project_env_value" == \" || "$project_env_value" == \' ]]; then
    project_env_fail "$project_env_key has an unterminated quoted value"
    return 1 2>/dev/null || exit 1
  fi
  # Values are parsed literally, so an unquoted inline comment would be stored
  # verbatim. For the settings with a format rule that surfaces as a confusing
  # error; for PROJECT_NAME, which has none, it is stored silently.
  if [ "$project_env_quoted" != true ] && project_env_match "$project_env_value" '[[:space:]]#'; then
    project_env_fail "$project_env_key has an inline comment; .env values are parsed literally, so put the comment on its own line, or quote the value to keep a literal '#'"
    return 1 2>/dev/null || exit 1
  fi
  export "$project_env_key=$project_env_value"
  project_env_seen_keys+=("$project_env_key")
done < "$PROJECT_ENV_FILE"

# An explicitly supplied process value wins over the project file for these two runtime controls.
if [ "$project_env_inherited_pool_sessions_present" = x ]; then
  export "SQLCL_PERSISTENT_SESSIONS=$project_env_inherited_pool_sessions"
fi
if [ "$project_env_inherited_pool_readers_present" = x ]; then
  export "SQLCL_POOL_MAX_READERS=$project_env_inherited_pool_readers"
fi
if [ "${SQLCL_PERSISTENT_SESSIONS+x}" = x ] && [ "$SQLCL_PERSISTENT_SESSIONS" != 0 ] && [ "$SQLCL_PERSISTENT_SESSIONS" != 1 ]; then
  project_env_fail "SQLCL_PERSISTENT_SESSIONS must be 1 (persistent SQLcl sessions) or 0 (one SQLcl per script)"
  return 1 2>/dev/null || exit 1
fi
if [ "${SQLCL_POOL_MAX_READERS+x}" = x ] && ! [[ "$SQLCL_POOL_MAX_READERS" =~ ^[1-4]$ ]]; then
  project_env_fail "SQLCL_POOL_MAX_READERS must be 1, 2, 3 or 4"
  return 1 2>/dev/null || exit 1
fi
if [ "${SQLCL_RESTRICTED+x}" = x ] && [ "$SQLCL_RESTRICTED" != 0 ] && [ "$SQLCL_RESTRICTED" != 1 ]; then
  project_env_fail "SQLCL_RESTRICTED must be 1 (SQLcl runs release files restricted) or 0 (no restriction)"
  return 1 2>/dev/null || exit 1
fi

# DEV shorthand: DEV_SCHEMA, DEV_SQLCL_CONNECTION and DEV_EXPECTED_USER are all or none. A profile
# with none of its own three keys takes the DEV values, and its prefixes default to '*' when absent.
# A profile with some of its keys keeps today's validation and errors. Runs before the required check.
project_env_dev_present=0
for project_env_key in DEV_SCHEMA DEV_SQLCL_CONNECTION DEV_EXPECTED_USER; do
  for project_env_seen_key in "${project_env_seen_keys[@]}"; do
    [ "$project_env_seen_key" = "$project_env_key" ] && project_env_dev_present=$((project_env_dev_present + 1))
  done
done
if [ "$project_env_dev_present" -ne 0 ] && [ "$project_env_dev_present" -ne 3 ]; then
  project_env_fail "configure DEV_SCHEMA, DEV_SQLCL_CONNECTION and DEV_EXPECTED_USER together"
  return 1 2>/dev/null || exit 1
fi
project_env_fill_from_dev() {
  # <schema-key> <connection-key> <user-key> [prefixes-key]: copy the DEV values into a profile
  # that has none of its own three keys. A missing prefixes key defaults to '*'.
  local schema_key="$1" connection_key="$2" user_key="$3" prefixes_key="${4:-}"
  local key seen_key own_count=0 prefixes_seen=false
  for key in "$schema_key" "$connection_key" "$user_key"; do
    for seen_key in "${project_env_seen_keys[@]}"; do
      [ "$seen_key" = "$key" ] && own_count=$((own_count + 1))
    done
  done
  [ "$own_count" -eq 0 ] || return 0
  export "$schema_key=$DEV_SCHEMA" "$connection_key=$DEV_SQLCL_CONNECTION" "$user_key=$DEV_EXPECTED_USER"
  project_env_seen_keys+=("$schema_key" "$connection_key" "$user_key")
  if [ -n "$prefixes_key" ]; then
    for seen_key in "${project_env_seen_keys[@]}"; do
      [ "$seen_key" = "$prefixes_key" ] && prefixes_seen=true
    done
    if [ "$prefixes_seen" != true ]; then
      export "$prefixes_key=*"
      project_env_seen_keys+=("$prefixes_key")
    fi
  fi
}
if [ "$project_env_dev_present" -eq 3 ]; then
  project_env_fill_from_dev TABLES_SCHEMA TABLES_SQLCL_CONNECTION TABLES_EXPECTED_USER TABLES_PREFIXES
  project_env_fill_from_dev CODE_SCHEMA CODE_SQLCL_CONNECTION CODE_EXPECTED_USER CODE_PREFIXES
  project_env_fill_from_dev APEX_PARSING_SCHEMA APEX_SQLCL_CONNECTION APEX_EXPECTED_USER
fi

if [ "$project_env_apex_release" != 26.2 ]; then
  if [ "${INSTALL_UC_APX+x}" != x ]; then INSTALL_UC_APX=false; fi
  if [ "${UC_APX_SKILLS_AGENT+x}" != x ]; then UC_APX_SKILLS_AGENT=universal; fi
  export INSTALL_UC_APX UC_APX_SKILLS_AGENT
fi
if [ "${AGENT_STYLE+x}" != x ]; then AGENT_STYLE=standard; fi
if [ "${AGENT_STYLE_LEARNING+x}" != x ]; then AGENT_STYLE_LEARNING=on; fi
export AGENT_STYLE AGENT_STYLE_LEARNING

project_env_required=(
  PROJECT_NAME DEVELOPER_NAME DB_ENVIRONMENT APEX_APP_ID
  TABLES_SCHEMA TABLES_PREFIXES TABLES_SQLCL_CONNECTION TABLES_EXPECTED_USER
  CODE_SCHEMA CODE_PREFIXES CODE_SQLCL_CONNECTION CODE_EXPECTED_USER
  APEX_PARSING_SCHEMA APEX_SQLCL_CONNECTION APEX_EXPECTED_USER
)
for project_env_key in "${project_env_required[@]}"; do
  project_env_seen_present=false
  for project_env_seen_key in "${project_env_seen_keys[@]}"; do
    if [ "$project_env_seen_key" = "$project_env_key" ]; then
      project_env_seen_present=true
      break
    fi
  done
  project_env_value="${!project_env_key:-}"
  if [ "$project_env_seen_present" != true ] || [ -z "${project_env_value//[[:space:]]/}" ]; then
    project_env_fail "$project_env_key is required in $PROJECT_ENV_FILE"
    return 1 2>/dev/null || exit 1
  fi
done

project_env_validate_unique_csv() {
  local project_env_csv_key="$1"
  local project_env_csv_value="$2"
  local project_env_csv_item project_env_csv_seen_item
  local project_env_csv_items=() project_env_csv_seen_items=()
  IFS=',' read -r -a project_env_csv_items <<< "$project_env_csv_value"
  for project_env_csv_item in "${project_env_csv_items[@]}"; do
    for project_env_csv_seen_item in "${project_env_csv_seen_items[@]}"; do
      if [ "$project_env_csv_item" = "$project_env_csv_seen_item" ]; then
        project_env_fail "$project_env_csv_key must not contain duplicate values: $project_env_csv_item"
        return 1
      fi
    done
    project_env_csv_seen_items+=("$project_env_csv_item")
  done
}


# Comma lists. One value is the classic single-schema setup; several values
# are position-aligned across a profile's schema, connection and user keys.
project_env_csv_shape_ok() {
  # `read -a` silently drops a trailing empty field, so reject empties here.
  case "$1" in ,*|*,|*,,*) return 1 ;; esac
  return 0
}
project_env_split_csv() {
  local -n project_env_split_out="$1"
  project_env_split_out=()
  [ -z "$2" ] || IFS=',' read -r -a project_env_split_out <<< "$2"
  return 0
}
project_env_count() {
  local -a project_env_count_items=()
  project_env_split_csv project_env_count_items "$1"
  printf '%s' "${#project_env_count_items[@]}"
}
project_env_check_list() {
  local key="$1" kind="$2" value item
  local -a items=()
  value="${!key:-}"
  [ -n "$value" ] || return 0
  project_env_csv_shape_ok "$value" || { project_env_fail "$key must not contain empty entries"; return 1; }
  project_env_split_csv items "$value"
  for item in "${items[@]}"; do
    if [ "$kind" = identifier ] && ! project_env_match "$item" "$project_env_oracle_identifier_regex"; then
      project_env_fail "$key must be an uppercase Oracle identifier"
      return 1
    fi
    if [ "$kind" = alias ] && ! project_env_match "$item" '^[A-Za-z0-9][A-Za-z0-9._-]*$'; then
      project_env_fail "$key contains unsupported characters"
      return 1
    fi
  done
}
project_env_check_aligned() {
  local schema_key="$1" connection_key="$2" user_key="$3"
  local -a schemas=() connections=() users=()
  project_env_split_csv schemas "${!schema_key:-}"
  project_env_split_csv connections "${!connection_key:-}"
  project_env_split_csv users "${!user_key:-}"
  if [ "${#schemas[@]}" -ne "${#connections[@]}" ] || [ "${#schemas[@]}" -ne "${#users[@]}" ]; then
    project_env_fail "$connection_key, $user_key and $schema_key must list the same number of entries"
    return 1
  fi
  project_env_validate_unique_csv "$schema_key" "${!schema_key}"
}

# Optional migration profiles are independent of mirror and APEX profiles.
for project_env_migration_prefix in '' STAGING_ PROD_; do
  project_env_migration_present=0
  for project_env_key in SCHEMA SQLCL_CONNECTION EXPECTED_USER; do
    project_env_key="${project_env_migration_prefix}MIGRATION_${project_env_key}"
    for project_env_seen_key in "${project_env_seen_keys[@]}"; do
      [ "$project_env_seen_key" != "$project_env_key" ] || project_env_migration_present=$((project_env_migration_present + 1))
    done
  done
  export "PROJECT_${project_env_migration_prefix}MIGRATION_CONFIGURED=false"
  if [ "$project_env_migration_present" -ne 0 ] && [ "$project_env_migration_present" -ne 3 ]; then
    project_env_fail "${project_env_migration_prefix}MIGRATION_SCHEMA, SQLCL_CONNECTION and EXPECTED_USER must be configured together"
    return 1 2>/dev/null || exit 1
  fi
  if [ "$project_env_migration_present" -eq 3 ]; then
    for project_env_key in SCHEMA SQLCL_CONNECTION EXPECTED_USER; do
      project_env_key="${project_env_migration_prefix}MIGRATION_${project_env_key}"
      project_env_value="${!project_env_key}"
      if [ -z "${project_env_value//[[:space:]]/}" ]; then
        project_env_fail "$project_env_key must not be empty"
        return 1 2>/dev/null || exit 1
      fi
    done
    project_env_check_list "${project_env_migration_prefix}MIGRATION_SCHEMA" identifier || { return 1 2>/dev/null || exit 1; }
    project_env_check_list "${project_env_migration_prefix}MIGRATION_EXPECTED_USER" identifier || { return 1 2>/dev/null || exit 1; }
    project_env_check_list "${project_env_migration_prefix}MIGRATION_SQLCL_CONNECTION" alias || { return 1 2>/dev/null || exit 1; }
    project_env_check_aligned "${project_env_migration_prefix}MIGRATION_SCHEMA" "${project_env_migration_prefix}MIGRATION_SQLCL_CONNECTION" "${project_env_migration_prefix}MIGRATION_EXPECTED_USER" || { return 1 2>/dev/null || exit 1; }
    export "PROJECT_${project_env_migration_prefix}MIGRATION_CONFIGURED=true"
  fi
done

# 26.2 DBA connection check (its position in 26.2 is kept; the 26.1 check follows the APEX checks).
if [ "$project_env_apex_release" = 26.2 ]; then
  for project_env_dba_key in DEV_DBA_SQLCL_CONNECTION STAGING_DBA_SQLCL_CONNECTION PROD_DBA_SQLCL_CONNECTION; do
    project_env_dba_seen=false
    for project_env_seen_key in "${project_env_seen_keys[@]}"; do
      [ "$project_env_seen_key" != "$project_env_dba_key" ] || project_env_dba_seen=true
    done
    if [ "$project_env_dba_seen" = true ]; then
      project_env_dba_value="${!project_env_dba_key:-}"
      if [ -z "${project_env_dba_value//[[:space:]]/}" ]; then
        project_env_fail "$project_env_dba_key must not be empty when configured"
        return 1 2>/dev/null || exit 1
      fi
      if [[ "$project_env_dba_value" == *,* ]]; then
        project_env_fail "$project_env_dba_key accepts one saved SQLcl connection alias"
        return 1 2>/dev/null || exit 1
      fi
      project_env_check_list "$project_env_dba_key" alias || { return 1 2>/dev/null || exit 1; }
    fi
  done
fi

for project_env_prefix in PROD STAGING; do
  project_env_connection_key="${project_env_prefix}_SQLCL_CONNECTION"
  project_env_user_key="${project_env_prefix}_EXPECTED_USER"
  project_env_schema_key="${project_env_prefix}_SCHEMA"
  project_env_connection_seen=false
  project_env_user_seen=false
  project_env_schema_seen=false
  for project_env_seen_key in "${project_env_seen_keys[@]}"; do
    [ "$project_env_seen_key" = "$project_env_connection_key" ] && project_env_connection_seen=true
    [ "$project_env_seen_key" = "$project_env_user_key" ] && project_env_user_seen=true
    [ "$project_env_seen_key" = "$project_env_schema_key" ] && project_env_schema_seen=true
  done
  if [ "$project_env_connection_seen" != "$project_env_user_seen" ]; then
    project_env_fail "$project_env_connection_key and $project_env_user_key must be configured together"
    return 1 2>/dev/null || exit 1
  fi
  if [ "$project_env_schema_seen" = true ] && [ "$project_env_connection_seen" != true ]; then
    project_env_fail "$project_env_schema_key requires $project_env_connection_key and $project_env_user_key"
    return 1 2>/dev/null || exit 1
  fi
  if [ "$project_env_connection_seen" = true ]; then
    project_env_connection_value="${!project_env_connection_key:-}"
    project_env_user_value="${!project_env_user_key:-}"
    if [ -z "${project_env_connection_value//[[:space:]]/}" ] || \
       [ -z "${project_env_user_value//[[:space:]]/}" ]; then
      project_env_fail "$project_env_connection_key and $project_env_user_key must not be empty"
      return 1 2>/dev/null || exit 1
    fi
    project_env_check_list "$project_env_connection_key" alias || { return 1 2>/dev/null || exit 1; }
    project_env_check_list "$project_env_user_key" identifier || { return 1 2>/dev/null || exit 1; }
    if [ "$project_env_schema_seen" = true ]; then
      project_env_check_aligned "$project_env_schema_key" "$project_env_connection_key" "$project_env_user_key" || {
        return 1 2>/dev/null || exit 1
      }
    else
      if [ "$(project_env_count "$project_env_connection_value")" -ne "$(project_env_count "$project_env_user_value")" ]; then
        project_env_fail "$project_env_connection_key and $project_env_user_key must list the same number of entries"
        return 1 2>/dev/null || exit 1
      fi
      if [ "$(project_env_count "$project_env_connection_value")" -gt 1 ]; then
        project_env_fail "$project_env_schema_key is required when $project_env_connection_key lists several connections"
        return 1 2>/dev/null || exit 1
      fi
    fi
  fi
done
# The optional ORDS metadata profile. All three keys omitted means ORDS is
# disabled and an existing project behaves exactly as before; any one of them
# without the others is a configuration error, never a silent partial setup.
project_env_ords_present=0
for project_env_key in ORDS_SCHEMA ORDS_SQLCL_CONNECTION ORDS_EXPECTED_USER; do
  for project_env_seen_key in "${project_env_seen_keys[@]}"; do
    [ "$project_env_seen_key" = "$project_env_key" ] && project_env_ords_present=$((project_env_ords_present + 1))
  done
done
if [ "$project_env_ords_present" -ne 0 ] && [ "$project_env_ords_present" -ne 3 ]; then
  project_env_fail "ORDS_SCHEMA, ORDS_SQLCL_CONNECTION and ORDS_EXPECTED_USER must be configured together (all three, or none to leave ORDS disabled)"
  return 1 2>/dev/null || exit 1
fi
PROJECT_ORDS_CONFIGURED=false
if [ "$project_env_ords_present" -eq 3 ]; then
  for project_env_key in ORDS_SCHEMA ORDS_SQLCL_CONNECTION ORDS_EXPECTED_USER; do
    project_env_value="${!project_env_key:-}"
    if [ -z "${project_env_value//[[:space:]]/}" ]; then
      project_env_fail "$project_env_key must not be empty; remove all three ORDS_* settings to leave ORDS disabled"
      return 1 2>/dev/null || exit 1
    fi
  done
  project_env_check_list ORDS_SCHEMA identifier || { return 1 2>/dev/null || exit 1; }
  project_env_check_list ORDS_EXPECTED_USER identifier || { return 1 2>/dev/null || exit 1; }
  project_env_check_list ORDS_SQLCL_CONNECTION alias || { return 1 2>/dev/null || exit 1; }
  project_env_check_aligned ORDS_SCHEMA ORDS_SQLCL_CONNECTION ORDS_EXPECTED_USER || { return 1 2>/dev/null || exit 1; }
  # ORDS authorizes the actual login user, so the session user must be the REST
  # schema owner itself: a profile whose expected user differs can never succeed.
  project_env_ords_schemas=()
  project_env_ords_users=()
  project_env_split_csv project_env_ords_schemas "$ORDS_SCHEMA"
  project_env_split_csv project_env_ords_users "$ORDS_EXPECTED_USER"
  for ((project_env_ords_index = 0; project_env_ords_index < ${#project_env_ords_schemas[@]}; project_env_ords_index++)); do
    if [ "${project_env_ords_schemas[$project_env_ords_index]}" != "${project_env_ords_users[$project_env_ords_index]}" ]; then
      project_env_fail "ORDS_EXPECTED_USER must equal ORDS_SCHEMA entry for entry (found ${project_env_ords_users[$project_env_ords_index]} for ${project_env_ords_schemas[$project_env_ords_index]}): the ORDS export needs the schema owner; use a connection that logs in as that schema"
      return 1 2>/dev/null || exit 1
    fi
  done
  PROJECT_ORDS_CONFIGURED=true
else
  ORDS_SCHEMA=""
  ORDS_SQLCL_CONNECTION=""
  ORDS_EXPECTED_USER=""
fi
export ORDS_SCHEMA ORDS_SQLCL_CONNECTION ORDS_EXPECTED_USER PROJECT_ORDS_CONFIGURED
project_env_match "$APEX_APP_ID" '^[1-9][0-9]{0,17}(,[1-9][0-9]{0,17})*$' || {
  project_env_fail "APEX_APP_ID must be a comma-separated list of positive integers of at most 18 digits, without spaces"
  return 1 2>/dev/null || exit 1
}

project_env_validate_unique_csv APEX_APP_ID "$APEX_APP_ID" || {
  return 1 2>/dev/null || exit 1
}

for project_env_key in TABLES_PREFIXES CODE_PREFIXES; do
  project_env_value="${!project_env_key}"
  if [ "$project_env_value" = "*" ]; then
    continue
  fi
  if ! project_env_match "$project_env_value" "$project_env_oracle_prefix_regex"; then
    project_env_fail "$project_env_key must be * or a comma-separated list of uppercase Oracle identifier prefixes without spaces"
    return 1 2>/dev/null || exit 1
  fi
  project_env_validate_unique_csv "$project_env_key" "$project_env_value" || {
    return 1 2>/dev/null || exit 1
  }
  IFS=',' read -r -a project_env_prefix_items <<< "$project_env_value"
  for project_env_prefix_item in "${project_env_prefix_items[@]}"; do
    if [ "${#project_env_prefix_item}" -gt 128 ]; then
      project_env_fail "$project_env_key prefixes must be at most 128 characters"
      return 1 2>/dev/null || exit 1
    fi
  done
done
# DEV publish stamps this name into the app version tag, where '-' separates it
# from the date.
if ! project_env_match "$DEVELOPER_NAME" '^[A-Z][A-Z0-9_]{0,29}$'; then
  project_env_fail "DEVELOPER_NAME must be uppercase letters, digits, or underscores (at most 30), such as ASHARIF"
  return 1 2>/dev/null || exit 1
fi
case "$DB_ENVIRONMENT" in
  development|test|staging|production) ;;
  *)
    project_env_fail "DB_ENVIRONMENT must be development, test, staging, or production"
    return 1 2>/dev/null || exit 1
    ;;
esac
if [ "$project_env_apex_release" != 26.2 ]; then
  case "$INSTALL_UC_APX" in
    true|false) ;;
    *) project_env_fail "INSTALL_UC_APX must be true or false"; return 1 2>/dev/null || exit 1 ;;
  esac
  case "$UC_APX_SKILLS_AGENT" in
    universal|claude-code) ;;
    *) project_env_fail "UC_APX_SKILLS_AGENT must be universal or claude-code"; return 1 2>/dev/null || exit 1 ;;
  esac
fi
case "$AGENT_STYLE" in
  standard|concise|teaching|asharif-style) ;;
  *) project_env_fail "AGENT_STYLE must be one of: standard, concise, teaching, asharif-style"; return 1 2>/dev/null || exit 1 ;;
esac
case "$AGENT_STYLE_LEARNING" in
  on|off) ;;
  *) project_env_fail "AGENT_STYLE_LEARNING must be on or off"; return 1 2>/dev/null || exit 1 ;;
esac
for project_env_key in TABLES_SCHEMA TABLES_EXPECTED_USER CODE_SCHEMA \
  CODE_EXPECTED_USER APEX_PARSING_SCHEMA APEX_EXPECTED_USER STAGING_SCHEMA PROD_SCHEMA; do
  project_env_check_list "$project_env_key" identifier || { return 1 2>/dev/null || exit 1; }
done
for project_env_key in TABLES_SQLCL_CONNECTION CODE_SQLCL_CONNECTION APEX_SQLCL_CONNECTION; do
  project_env_check_list "$project_env_key" alias || { return 1 2>/dev/null || exit 1; }
done
project_env_check_aligned TABLES_SCHEMA TABLES_SQLCL_CONNECTION TABLES_EXPECTED_USER || { return 1 2>/dev/null || exit 1; }
project_env_check_aligned CODE_SCHEMA CODE_SQLCL_CONNECTION CODE_EXPECTED_USER || { return 1 2>/dev/null || exit 1; }
project_env_check_aligned APEX_PARSING_SCHEMA APEX_SQLCL_CONNECTION APEX_EXPECTED_USER || { return 1 2>/dev/null || exit 1; }

if [ "$project_env_apex_release" != 26.2 ]; then
  for project_env_dba_key in DEV_DBA_SQLCL_CONNECTION STAGING_DBA_SQLCL_CONNECTION PROD_DBA_SQLCL_CONNECTION; do
    if [ "${!project_env_dba_key+x}" = x ]; then
      project_env_dba_value="${!project_env_dba_key}"
      if [ -z "${project_env_dba_value//[[:space:]]/}" ]; then
        project_env_fail "$project_env_dba_key must not be empty"
        return 1 2>/dev/null || exit 1
      fi
      if ! project_env_match "$project_env_dba_value" '^[A-Za-z0-9][A-Za-z0-9._-]*$'; then
        project_env_fail "$project_env_dba_key contains unsupported characters"
        return 1 2>/dev/null || exit 1
      fi
      export "$project_env_dba_key=$project_env_dba_value"
    fi
  done
fi

# The configured schemas, and whether any list names more than one.
project_env_union=()
project_env_multi=false
# Whether the lists that map a DEV schema onto a staging or production schema
# name several schemas. The independent ORDS list does not count: it makes the
# project multi-schema for the commands that need a --schema, but it says
# nothing about the one-DEV-schema mapping.
project_env_multi_mapping=false
for project_env_key in TABLES_SCHEMA CODE_SCHEMA APEX_PARSING_SCHEMA ORDS_SCHEMA MIGRATION_SCHEMA STAGING_MIGRATION_SCHEMA PROD_MIGRATION_SCHEMA; do
  project_env_items=()
  project_env_split_csv project_env_items "${!project_env_key:-}"
  if [ "${#project_env_items[@]}" -gt 1 ]; then
    project_env_multi=true
    case "$project_env_key" in ORDS_SCHEMA|*MIGRATION_SCHEMA) ;; *) project_env_multi_mapping=true ;; esac
  fi
  for project_env_item in "${project_env_items[@]}"; do
    project_env_known=false
    for project_env_union_item in ${project_env_union[@]+"${project_env_union[@]}"}; do
      [ "$project_env_union_item" = "$project_env_item" ] && project_env_known=true
    done
    [ "$project_env_known" = true ] || project_env_union+=("$project_env_item")
  done
done
for project_env_key in STAGING_SCHEMA PROD_SCHEMA STAGING_SQLCL_CONNECTION PROD_SQLCL_CONNECTION; do
  if [ "$(project_env_count "${!project_env_key:-}")" -gt 1 ]; then project_env_multi=true; project_env_multi_mapping=true; fi
done
# The project's one DEV schema (CODE_SCHEMA with exactly one entry), captured
# before narrowing rewrites it. Only that schema may map to a differently named
# staging or production schema; the Python resolver applies the same rule.
project_env_dev_schema=""
[ "$(project_env_count "$CODE_SCHEMA")" -ne 1 ] || project_env_dev_schema="$CODE_SCHEMA"
PROJECT_SCHEMAS="$(IFS=,; printf '%s' "${project_env_union[*]}")"
PROJECT_MULTI_SCHEMA="$project_env_multi"
PROJECT_CODE_SCHEMAS="$CODE_SCHEMA"
PROJECT_MIGRATION_SCHEMAS="${MIGRATION_SCHEMA-$CODE_SCHEMA}"
PROJECT_STAGING_MIGRATION_SCHEMAS="${STAGING_MIGRATION_SCHEMA-${STAGING_SCHEMA:-}}"
PROJECT_PROD_MIGRATION_SCHEMAS="${PROD_MIGRATION_SCHEMA-${PROD_SCHEMA:-}}"
project_env_dev_migration_schema=""
[ "$(project_env_count "$PROJECT_MIGRATION_SCHEMAS")" -ne 1 ] || project_env_dev_migration_schema="$PROJECT_MIGRATION_SCHEMAS"
export PROJECT_SCHEMAS PROJECT_MULTI_SCHEMA PROJECT_CODE_SCHEMAS PROJECT_MIGRATION_SCHEMAS PROJECT_STAGING_MIGRATION_SCHEMAS PROJECT_PROD_MIGRATION_SCHEMAS

project_env_narrow() {
  # <schema-key> <connection-key> <user-key> <strict|lenient>
  local schema_key="$1" connection_key="$2" user_key="$3" mode="$4"
  local index=-1 i
  local -a schemas=() connections=() users=()
  project_env_split_csv schemas "${!schema_key:-}"
  project_env_split_csv connections "${!connection_key:-}"
  project_env_split_csv users "${!user_key:-}"
  for ((i = 0; i < ${#schemas[@]}; i++)); do
    if [ "${schemas[$i]}" = "$PROJECT_SCHEMA" ]; then index="$i"; break; fi
  done
  if [ "$index" -ge 0 ]; then
    export "$schema_key=${schemas[$index]}" "$connection_key=${connections[$index]}" "$user_key=${users[$index]}"
  elif [ "$mode" = migration ] && [ "${#schemas[@]}" -eq 1 ] && [ -n "$project_env_dev_migration_schema" ] \
      && [ "$PROJECT_SCHEMA" = "$project_env_dev_migration_schema" ]; then
    :
  elif [ "$mode" = lenient ] && [ "$project_env_multi_mapping" != true ] && [ "${#schemas[@]}" -eq 1 ] \
      && [ -n "$project_env_dev_schema" ] && [ "$PROJECT_SCHEMA" = "$project_env_dev_schema" ]; then
    # A project with one DEV schema may name staging or production differently,
    # for that schema only.
    :
  else
    export "$schema_key=" "$connection_key=" "$user_key="
  fi
}

if [ -n "${PROJECT_SCHEMA:-}" ]; then
  if ! project_env_match "$PROJECT_SCHEMA" "$project_env_oracle_identifier_regex"; then
    project_env_fail "PROJECT_SCHEMA must be an uppercase Oracle identifier"
    return 1 2>/dev/null || exit 1
  fi
  project_env_selected_known=false
  project_env_items=()
  project_env_split_csv project_env_items "$PROJECT_SCHEMAS"
  for project_env_item in "${project_env_items[@]}"; do
    [ "$project_env_item" = "$PROJECT_SCHEMA" ] && project_env_selected_known=true
  done
  if [ "$project_env_selected_known" != true ]; then
    project_env_fail "schema $PROJECT_SCHEMA is not configured; configured schemas: $PROJECT_SCHEMAS"
    return 1 2>/dev/null || exit 1
  fi
  project_env_narrow TABLES_SCHEMA TABLES_SQLCL_CONNECTION TABLES_EXPECTED_USER strict
  project_env_narrow CODE_SCHEMA CODE_SQLCL_CONNECTION CODE_EXPECTED_USER strict
  project_env_narrow APEX_PARSING_SCHEMA APEX_SQLCL_CONNECTION APEX_EXPECTED_USER strict
  project_env_narrow ORDS_SCHEMA ORDS_SQLCL_CONNECTION ORDS_EXPECTED_USER strict
  [ "${PROJECT_MIGRATION_CONFIGURED}" != true ] || project_env_narrow MIGRATION_SCHEMA MIGRATION_SQLCL_CONNECTION MIGRATION_EXPECTED_USER strict
  for project_env_prefix in STAGING PROD; do
    project_env_key="PROJECT_${project_env_prefix}_MIGRATION_CONFIGURED"
    [ "${!project_env_key}" != true ] || project_env_narrow "${project_env_prefix}_MIGRATION_SCHEMA" "${project_env_prefix}_MIGRATION_SQLCL_CONNECTION" "${project_env_prefix}_MIGRATION_EXPECTED_USER" migration
  done
  for project_env_prefix in STAGING PROD; do
    project_env_schema_key="${project_env_prefix}_SCHEMA"
    if [ -n "${!project_env_schema_key:-}" ]; then
      project_env_narrow "$project_env_schema_key" "${project_env_prefix}_SQLCL_CONNECTION" "${project_env_prefix}_EXPECTED_USER" lenient
    fi
  done
fi

# Kept after the load so a script can refuse to guess between schemas.
project_env_require_single() {
  if [ "${PROJECT_MULTI_SCHEMA:-false}" = true ] && [ -z "${PROJECT_SCHEMA:-}" ]; then
    project_env_fail "$1 needs one schema because several are configured ($PROJECT_SCHEMAS); pass --schema <NAME>"
    return 1
  fi
  return 0
}
unset project_env_line project_env_key project_env_value project_env_required
unset project_env_seen_keys project_env_seen_key project_env_seen_present
unset project_env_prefix_items project_env_prefix_item project_env_quoted
unset project_env_prefix project_env_connection_key project_env_user_key
unset project_env_connection_seen project_env_user_seen project_env_connection_value
unset project_env_user_value project_env_schema_key project_env_schema_seen
unset project_env_first_line project_env_oracle_identifier_regex project_env_oracle_prefix_regex
unset project_env_migration_prefix project_env_migration_present project_env_dev_migration_schema
unset project_env_union project_env_multi project_env_items project_env_item
unset project_env_known project_env_union_item project_env_selected_known project_env_count_items
unset project_env_dev_schema project_env_multi_mapping project_env_ords_present project_env_ords_schemas project_env_ords_users project_env_ords_index
unset project_env_repo_root project_env_apex_release project_env_dev_present
unset project_env_inherited_pool_sessions_present project_env_inherited_pool_sessions
unset project_env_inherited_pool_readers_present project_env_inherited_pool_readers
# project_env_fail and project_env_require_single stay defined for callers that
# refuse an ambiguous schema; the parsing helpers do not.
unset -f project_env_validate_unique_csv project_env_csv_shape_ok project_env_split_csv \
  project_env_count project_env_check_list project_env_check_aligned project_env_narrow \
  project_env_match project_env_read_apex_release project_env_fill_from_dev
