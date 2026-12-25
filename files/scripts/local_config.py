#!/usr/bin/env python3
"""Literal, strict parser and validator for local .env configuration.

Matches the validation and semantics of scripts/load_env.sh and scripts/load_env.ps1:
- Strips UTF-8 byte-order mark (BOM) if present.
- Rejects UTF-16 files.
- Strips outer matching quotes without shell evaluation or command substitution.
- Never discloses secret values or invalid raw lines in error messages.
- Release switch (Phase 2): the 26.1 template keeps its uc-apx settings; the 26.2 template
  retired them and rejects them. Read from template-manifest.json (apexRelease, absent = 26.1).
  DBA alias validation follows the 26.2 wording on 26.2 and the 26.1 wording on 26.1.
- Rejects unknown or duplicate keys, and validates identifier, alias, prefix, and aligned profile lists.
"""

from __future__ import annotations

import re
import os
from collections.abc import Mapping
from pathlib import Path

from .template_release import is_apex_26_2

TEMPLATE_ROOT = Path(__file__).resolve().parents[1]
# Decided per template by apexRelease: True on the 26.2 template, False on 26.1. An unreadable manifest raises here.
APEX_26_2 = is_apex_26_2(TEMPLATE_ROOT)


class ConfigError(ValueError):
    """Configuration error without value disclosure."""


AGENT_STYLES = ("standard", "concise", "teaching", "asharif-style")
UC_APX_KEYS = frozenset({"INSTALL_UC_APX", "UC_APX_SKILLS_AGENT"})
UC_APX_RETIRED_MESSAGE = "uc-apx settings are retired; remove INSTALL_UC_APX and UC_APX_SKILLS_AGENT from .env"
# The base set is the same on both releases; 26.1 adds the uc-apx keys (see UC_APX_KEYS).
_BASE_ALLOWED_KEYS = frozenset({
    "PROJECT_NAME",
    "DEVELOPER_NAME",
    "DB_ENVIRONMENT",
    "APEX_APP_ID",
    "APEX_WORKSPACE_USERNAME",
    "AGENT_STYLE",
    "AGENT_STYLE_LEARNING",
    "TABLES_SCHEMA",
    "TABLES_PREFIXES",
    "TABLES_SQLCL_CONNECTION",
    "TABLES_EXPECTED_USER",
    "CODE_SCHEMA",
    "CODE_PREFIXES",
    "CODE_SQLCL_CONNECTION",
    "CODE_EXPECTED_USER",
    "APEX_PARSING_SCHEMA",
    "APEX_SQLCL_CONNECTION",
    "APEX_EXPECTED_USER",
    "PROD_SQLCL_CONNECTION",
    "PROD_EXPECTED_USER",
    "PROD_SCHEMA",
    "STAGING_SQLCL_CONNECTION",
    "STAGING_EXPECTED_USER",
    "STAGING_SCHEMA",
    "ORDS_SCHEMA",
    "ORDS_SQLCL_CONNECTION",
    "ORDS_EXPECTED_USER",
    "MIGRATION_APPLY_TIMEOUT_SECONDS",
    "MIGRATION_CHECK_TIMEOUT_SECONDS",
    "MIGRATION_CHECK_BATCH_BYTES",
    "MIGRATION_PREFLIGHT_INVENTORY_RETRIES",
    "SQLCL_PERSISTENT_SESSIONS",
    "SQLCL_POOL_MAX_READERS",
    "SQLCL_RESTRICTED",
    "DEV_DBA_SQLCL_CONNECTION",
    "STAGING_DBA_SQLCL_CONNECTION",
    "STAGING_NEUTRALIZE_PRINCIPALS",
    "PROD_DBA_SQLCL_CONNECTION",
    "DEV_SCHEMA",
    "DEV_SQLCL_CONNECTION",
    "DEV_EXPECTED_USER",
}) | frozenset(prefix + "MIGRATION_" + suffix
               for prefix in ("", "STAGING_", "PROD_")
               for suffix in ("SCHEMA", "SQLCL_CONNECTION", "EXPECTED_USER"))
# 26.1 accepts the uc-apx keys; 26.2 retired them, so they are not allowed there (see read_project_env).
ALLOWED_KEYS = _BASE_ALLOWED_KEYS if APEX_26_2 else _BASE_ALLOWED_KEYS | UC_APX_KEYS

REQUIRED_KEYS = (
    "PROJECT_NAME",
    "DEVELOPER_NAME",
    "DB_ENVIRONMENT",
    "APEX_APP_ID",
    "TABLES_SCHEMA",
    "TABLES_PREFIXES",
    "TABLES_SQLCL_CONNECTION",
    "TABLES_EXPECTED_USER",
    "CODE_SCHEMA",
    "CODE_PREFIXES",
    "CODE_SQLCL_CONNECTION",
    "CODE_EXPECTED_USER",
    "APEX_PARSING_SCHEMA",
    "APEX_SQLCL_CONNECTION",
    "APEX_EXPECTED_USER",
)

# DEV shorthand: all three keys fill the TABLES, CODE and APEX profiles that have none of their own keys.
DEV_TRIO_KEYS = ("DEV_SCHEMA", "DEV_SQLCL_CONNECTION", "DEV_EXPECTED_USER")
DEV_TRIO_MESSAGE = "configure DEV_SCHEMA, DEV_SQLCL_CONNECTION and DEV_EXPECTED_USER together"
# (profile, schema key, connection key, user key, prefixes key); APEX has no prefixes key.
DEV_FILLED_PROFILES = (
    ("TABLES", "TABLES_SCHEMA", "TABLES_SQLCL_CONNECTION", "TABLES_EXPECTED_USER", "TABLES_PREFIXES"),
    ("CODE", "CODE_SCHEMA", "CODE_SQLCL_CONNECTION", "CODE_EXPECTED_USER", "CODE_PREFIXES"),
    ("APEX", "APEX_PARSING_SCHEMA", "APEX_SQLCL_CONNECTION", "APEX_EXPECTED_USER", None),
)

RE_LINE = re.compile(r"^([A-Z][A-Z0-9_]*)=(.*)$")
RE_IDENTIFIER = re.compile(r"^[A-Z][A-Z0-9_$#]{0,127}$")
RE_ALIAS = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
RE_PREFIX_LIST = re.compile(r"^[A-Z][A-Z0-9_$#]*(,[A-Z][A-Z0-9_$#]*)*$")
RE_APP_ID_LIST = re.compile(r"^[1-9][0-9]{0,17}(,[1-9][0-9]{0,17})*$")
RE_DEVELOPER_NAME = re.compile(r"^[A-Z][A-Z0-9_]{0,29}$")
RE_NONNEGATIVE_INTEGER = re.compile(r"^(?:0|[1-9][0-9]*)$")


def validate_sqlcl_pool_settings(values: Mapping[str, object]) -> None:
    """Validate the two optional SQLcl pool settings used by shell and Python entry points."""
    if str(values.get("SQLCL_PERSISTENT_SESSIONS", "1")) not in ("0", "1"):
        raise ConfigError(
            "SQLCL_PERSISTENT_SESSIONS must be 1 (persistent SQLcl sessions) or 0 (one SQLcl per script)"
        )
    if str(values.get("SQLCL_POOL_MAX_READERS", "2")) not in ("1", "2", "3", "4"):
        raise ConfigError("SQLCL_POOL_MAX_READERS must be 1, 2, 3 or 4")
    if str(values.get("SQLCL_RESTRICTED", "1")) not in ("0", "1"):
        raise ConfigError("SQLCL_RESTRICTED must be 1 (SQLcl runs release files restricted) or 0 (no restriction)")


def _check_csv_shape(key: str, value: str) -> None:
    if value.startswith(",") or value.endswith(",") or ",," in value:
        raise ConfigError(f"{key} must not contain empty entries")


def _check_unique_csv(key: str, value: str) -> None:
    items = value.split(",")
    if len(items) != len(set(items)):
        raise ConfigError(f"{key} must not contain duplicate values")


def _check_identifier_list(key: str, value: str) -> None:
    _check_csv_shape(key, value)
    for item in value.split(","):
        if not RE_IDENTIFIER.fullmatch(item):
            raise ConfigError(f"{key} must be an uppercase Oracle identifier")


def _check_alias_list(key: str, value: str) -> None:
    _check_csv_shape(key, value)
    for item in value.split(","):
        if not RE_ALIAS.fullmatch(item):
            raise ConfigError(f"{key} contains unsupported characters")


def _check_aligned(schema_key: str, connection_key: str, user_key: str, values: dict[str, str]) -> None:
    schemas = values[schema_key].split(",")
    conns = values[connection_key].split(",")
    users = values[user_key].split(",")
    if len(schemas) != len(conns) or len(schemas) != len(users):
        raise ConfigError(f"{connection_key}, {user_key} and {schema_key} must list the same number of entries")
    _check_unique_csv(schema_key, values[schema_key])


def read_project_env(path: Path, *, environ: Mapping[str, str] | None = None) -> dict[str, str]:
    """Parse and strictly validate a project .env file.

    Returns the parsed key-value mapping. Raises ConfigError on any discrepancy,
    ensuring that values or raw invalid lines never appear in error messages.
    """
    if not path.is_file():
        raise ConfigError(f"configuration file not found: {path} (copy .env.example to .env)")

    try:
        raw_bytes = path.read_bytes()
    except OSError as exc:
        raise ConfigError(f"cannot read configuration file: {path}") from exc

    if raw_bytes.startswith((b"\xff\xfe", b"\xfe\xff")):
        raise ConfigError(f"{path} is UTF-16; save it as UTF-8 (a UTF-8 byte-order mark is fine)")

    if raw_bytes.startswith(b"\xef\xbb\xbf"):
        raw_bytes = raw_bytes[3:]

    try:
        content = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ConfigError(f"{path} contains invalid UTF-8 bytes") from exc

    values: dict[str, str] = {}
    seen_keys: set[str] = set()

    for line in content.splitlines():
        line = line.rstrip("\r")
        if not line or line.startswith("#") or not line.strip():
            continue

        match = RE_LINE.fullmatch(line)
        if match is None:
            raise ConfigError(f"invalid line in {path}")

        key = match.group(1)
        raw_val = match.group(2)

        if APEX_26_2 and key in UC_APX_KEYS:
            raise ConfigError(UC_APX_RETIRED_MESSAGE)

        if key not in ALLOWED_KEYS:
            raise ConfigError(f"unsupported setting in {path}: {key}")

        if key in seen_keys:
            raise ConfigError(f"duplicate setting in {path}: {key}")

        quoted = False
        val = raw_val
        if len(val) >= 2 and (
            (val.startswith('"') and val.endswith('"')) or
            (val.startswith("'") and val.endswith("'"))
        ):
            val = val[1:-1]
            quoted = True
        elif val == '"' or val == "'":
            raise ConfigError(f"{key} has an unterminated quoted value")

        if not quoted and re.search(r"\s#", val):
            raise ConfigError(
                f"{key} has an inline comment; .env values are parsed literally, "
                "so put the comment on its own line, or quote the value to keep a literal '#'"
            )

        values[key] = val
        seen_keys.add(key)

    # Explicit process settings override the project file for SQLcl session-pool behavior. Keep this limited
    # to the two documented runtime controls; the remaining project profile stays file-backed.
    explicit = os.environ if environ is None else environ
    for key in ("SQLCL_PERSISTENT_SESSIONS", "SQLCL_POOL_MAX_READERS"):
        if key in explicit:
            values[key] = str(explicit[key])

    # DEV shorthand: all three or none. A profile with none of its own keys takes the DEV values, and
    # its prefixes default to '*' when absent. A profile with some of its keys keeps today's errors.
    dev_present = [key for key in DEV_TRIO_KEYS if key in seen_keys]
    if dev_present and len(dev_present) != len(DEV_TRIO_KEYS):
        raise ConfigError(DEV_TRIO_MESSAGE)
    if len(dev_present) == len(DEV_TRIO_KEYS):
        for _profile, schema_key, connection_key, user_key, prefixes_key in DEV_FILLED_PROFILES:
            if any(key in seen_keys for key in (schema_key, connection_key, user_key)):
                continue
            values[schema_key] = values["DEV_SCHEMA"]
            values[connection_key] = values["DEV_SQLCL_CONNECTION"]
            values[user_key] = values["DEV_EXPECTED_USER"]
            seen_keys.update((schema_key, connection_key, user_key))
            if prefixes_key is not None and prefixes_key not in seen_keys:
                values[prefixes_key] = "*"
                seen_keys.add(prefixes_key)

    # Required keys verification
    for key in REQUIRED_KEYS:
        if key not in values or not values[key].strip():
            raise ConfigError(f"{key} is required in {path}")

    retry_key = "MIGRATION_PREFLIGHT_INVENTORY_RETRIES"
    if retry_key in values and not RE_NONNEGATIVE_INTEGER.fullmatch(values[retry_key]):
        raise ConfigError(f"{retry_key} must be a non-negative integer")
    validate_sqlcl_pool_settings(values)

    # Developer name validation
    if not RE_DEVELOPER_NAME.fullmatch(values["DEVELOPER_NAME"]):
        raise ConfigError("DEVELOPER_NAME must be uppercase letters, digits, or underscores (at most 30), such as ASHARIF")

    # DB Environment validation
    if values["DB_ENVIRONMENT"] not in ("development", "test", "staging", "production"):
        raise ConfigError("DB_ENVIRONMENT must be development, test, staging, or production")

    if not APEX_26_2:  # 26.1 keeps and validates its uc-apx settings
        if values.get("INSTALL_UC_APX", "false") not in ("true", "false"):
            raise ConfigError("INSTALL_UC_APX must be true or false")
        if values.get("UC_APX_SKILLS_AGENT", "universal") not in ("universal", "claude-code"):
            raise ConfigError("UC_APX_SKILLS_AGENT must be universal or claude-code")
    if values.get("AGENT_STYLE", "standard") not in AGENT_STYLES:
        raise ConfigError("AGENT_STYLE must be one of: " + ", ".join(AGENT_STYLES))
    if values.get("AGENT_STYLE_LEARNING", "on") not in ("on", "off"):
        raise ConfigError("AGENT_STYLE_LEARNING must be on or off")

    # APEX_APP_ID validation
    if not RE_APP_ID_LIST.fullmatch(values["APEX_APP_ID"]):
        raise ConfigError("APEX_APP_ID must be a comma-separated list of positive integers of at most 18 digits, without spaces")
    _check_unique_csv("APEX_APP_ID", values["APEX_APP_ID"])

    # Prefix lists validation
    for key in ("TABLES_PREFIXES", "CODE_PREFIXES"):
        val = values[key]
        if val == "*":
            continue
        if not RE_PREFIX_LIST.fullmatch(val):
            raise ConfigError(f"{key} must be * or a comma-separated list of uppercase Oracle identifier prefixes without spaces")
        _check_unique_csv(key, val)
        for prefix in val.split(","):
            if len(prefix) > 128:
                raise ConfigError(f"{key} prefixes must be at most 128 characters")

    # Base profile lists validation
    for key in (
        "TABLES_SCHEMA", "TABLES_EXPECTED_USER",
        "CODE_SCHEMA", "CODE_EXPECTED_USER",
        "APEX_PARSING_SCHEMA", "APEX_EXPECTED_USER",
    ):
        _check_identifier_list(key, values[key])

    for key in ("TABLES_SQLCL_CONNECTION", "CODE_SQLCL_CONNECTION", "APEX_SQLCL_CONNECTION"):
        _check_alias_list(key, values[key])

    _check_aligned("TABLES_SCHEMA", "TABLES_SQLCL_CONNECTION", "TABLES_EXPECTED_USER", values)
    _check_aligned("CODE_SCHEMA", "CODE_SQLCL_CONNECTION", "CODE_EXPECTED_USER", values)
    _check_aligned("APEX_PARSING_SCHEMA", "APEX_SQLCL_CONNECTION", "APEX_EXPECTED_USER", values)

    for prefix in ("", "STAGING_", "PROD_"):
        schema_key, conn_key, user_key = (prefix + "MIGRATION_" + suffix
                                         for suffix in ("SCHEMA", "SQLCL_CONNECTION", "EXPECTED_USER"))
        present = sum(key in seen_keys for key in (schema_key, conn_key, user_key))
        if present not in (0, 3):
            raise ConfigError(f"{schema_key}, {conn_key} and {user_key} must be configured together")
        if present:
            for key in (schema_key, conn_key, user_key):
                if not values[key].strip():
                    raise ConfigError(f"{key} must not be empty")
            _check_identifier_list(schema_key, values[schema_key])
            _check_identifier_list(user_key, values[user_key])
            _check_alias_list(conn_key, values[conn_key])
            _check_aligned(schema_key, conn_key, user_key, values)

    # Optional PROD and STAGING profiles validation
    for prefix in ("PROD", "STAGING"):
        conn_key = f"{prefix}_SQLCL_CONNECTION"
        user_key = f"{prefix}_EXPECTED_USER"
        schema_key = f"{prefix}_SCHEMA"
        has_conn = conn_key in seen_keys
        has_user = user_key in seen_keys
        has_schema = schema_key in seen_keys

        if has_conn != has_user:
            raise ConfigError(f"{conn_key} and {user_key} must be configured together")
        if has_schema and not has_conn:
            raise ConfigError(f"{schema_key} requires {conn_key} and {user_key}")

        if has_conn:
            if not values[conn_key].strip() or not values[user_key].strip():
                raise ConfigError(f"{conn_key} and {user_key} must not be empty")
            _check_alias_list(conn_key, values[conn_key])
            _check_identifier_list(user_key, values[user_key])
            if has_schema:
                _check_identifier_list(schema_key, values[schema_key])
                _check_aligned(schema_key, conn_key, user_key, values)
            else:
                conns = values[conn_key].split(",")
                users = values[user_key].split(",")
                if len(conns) != len(users):
                    raise ConfigError(f"{conn_key} and {user_key} must list the same number of entries")
                if len(conns) > 1:
                    raise ConfigError(f"{schema_key} is required when {conn_key} lists several connections")

    # Optional ORDS profile validation
    ords_keys = ("ORDS_SCHEMA", "ORDS_SQLCL_CONNECTION", "ORDS_EXPECTED_USER")
    ords_count = sum(1 for k in ords_keys if k in seen_keys)
    if ords_count not in (0, 3):
        raise ConfigError("ORDS_SCHEMA, ORDS_SQLCL_CONNECTION and ORDS_EXPECTED_USER must be configured together (all three, or none to leave ORDS disabled)")

    if ords_count == 3:
        for k in ords_keys:
            if not values[k].strip():
                raise ConfigError(f"{k} must not be empty; remove all three ORDS_* settings to leave ORDS disabled")
        _check_identifier_list("ORDS_SCHEMA", values["ORDS_SCHEMA"])
        _check_identifier_list("ORDS_EXPECTED_USER", values["ORDS_EXPECTED_USER"])
        _check_alias_list("ORDS_SQLCL_CONNECTION", values["ORDS_SQLCL_CONNECTION"])
        _check_aligned("ORDS_SCHEMA", "ORDS_SQLCL_CONNECTION", "ORDS_EXPECTED_USER", values)
        ords_schemas = values["ORDS_SCHEMA"].split(",")
        ords_users = values["ORDS_EXPECTED_USER"].split(",")
        for s_item, u_item in zip(ords_schemas, ords_users, strict=True):
            if s_item != u_item:
                raise ConfigError("ORDS_EXPECTED_USER must equal ORDS_SCHEMA entry for entry: the ORDS export needs the schema owner; use a connection that logs in as that schema")

    # Extra database users whose jobs and grants staging-neutralize also disables (optional, a comma list).
    if "STAGING_NEUTRALIZE_PRINCIPALS" in seen_keys:
        if not values["STAGING_NEUTRALIZE_PRINCIPALS"].strip():
            raise ConfigError("STAGING_NEUTRALIZE_PRINCIPALS must not be empty when configured")
        _check_identifier_list("STAGING_NEUTRALIZE_PRINCIPALS", values["STAGING_NEUTRALIZE_PRINCIPALS"])
        _check_unique_csv("STAGING_NEUTRALIZE_PRINCIPALS", values["STAGING_NEUTRALIZE_PRINCIPALS"])

    for dba_key in ("DEV_DBA_SQLCL_CONNECTION", "STAGING_DBA_SQLCL_CONNECTION", "PROD_DBA_SQLCL_CONNECTION"):
        if dba_key in seen_keys:
            if APEX_26_2:
                # 26.2 wording: one saved SQLcl alias, checked as an alias list.
                if not values[dba_key].strip():
                    raise ConfigError(f"{dba_key} must not be empty when configured")
                _check_alias_list(dba_key, values[dba_key])
                if "," in values[dba_key]:
                    raise ConfigError(f"{dba_key} accepts one saved SQLcl connection alias")
                continue
            # 26.1 wording, unchanged.
            if not values[dba_key].strip():
                raise ConfigError(f"{dba_key} must not be empty")
            if not RE_ALIAS.fullmatch(values[dba_key]):
                raise ConfigError(f"{dba_key} contains unsupported characters")

    return values
