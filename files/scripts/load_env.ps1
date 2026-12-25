#Requires -Version 5.1
# Dot-source this file to load a strict KEY=VALUE .env file without executing it.
#
# Dot-sourcing runs in the CALLER's scope, so every variable defined here is
# visible to the caller afterwards. Internals are prefixed with `projectEnv`
# and removed at the end to keep that surface small. The one unavoidable
# exception is the `$EnvFile` parameter itself: a caller that also uses a
# variable named `$EnvFile` (PowerShell names are case-insensitive, so
# `$envFile` too) will have it overwritten. Do not use that name in a script
# that dot-sources this one.
param([string]$EnvFile = $env:PROJECT_ENV_FILE)

$ErrorActionPreference = "Stop"
try {
$projectEnvProcess = [Environment]::GetEnvironmentVariables("Process")
$projectEnvInheritedPool = @{}
foreach ($projectEnvPoolKey in @("SQLCL_PERSISTENT_SESSIONS", "SQLCL_POOL_MAX_READERS")) {
  $projectEnvInheritedPool[$projectEnvPoolKey] = @{
    Present = $projectEnvProcess.Contains($projectEnvPoolKey)
    Value = [Environment]::GetEnvironmentVariable($projectEnvPoolKey, "Process")
  }
}
Remove-Item -Path Env:PROD_SQLCL_CONNECTION, Env:PROD_EXPECTED_USER,
  Env:PROD_SCHEMA, Env:STAGING_SQLCL_CONNECTION, Env:STAGING_EXPECTED_USER,
  Env:STAGING_SCHEMA,
  Env:ORDS_SCHEMA, Env:ORDS_SQLCL_CONNECTION, Env:ORDS_EXPECTED_USER,
  Env:INSTALL_UC_APX, Env:UC_APX_SKILLS_AGENT, Env:AGENT_STYLE, Env:AGENT_STYLE_LEARNING, Env:APEX_WORKSPACE_USERNAME -ErrorAction SilentlyContinue
foreach ($projectEnvMigrationPrefix in @("", "STAGING_", "PROD_")) {
  foreach ($projectEnvSuffix in @("SCHEMA", "SQLCL_CONNECTION", "EXPECTED_USER")) {
    Remove-Item -LiteralPath "Env:${projectEnvMigrationPrefix}MIGRATION_${projectEnvSuffix}" -ErrorAction SilentlyContinue
  }
}
Remove-Item -Path Env:MIGRATION_APPLY_TIMEOUT_SECONDS, Env:MIGRATION_CHECK_TIMEOUT_SECONDS,
  Env:MIGRATION_CHECK_BATCH_BYTES, Env:MIGRATION_PREFLIGHT_INVENTORY_RETRIES -ErrorAction SilentlyContinue
# A DBA connection comes only from the file: an inherited value must not reach the caller.
Remove-Item -Path Env:DEV_DBA_SQLCL_CONNECTION, Env:STAGING_DBA_SQLCL_CONNECTION,
  Env:PROD_DBA_SQLCL_CONNECTION, Env:STAGING_NEUTRALIZE_PRINCIPALS -ErrorAction SilentlyContinue
# SQLcl's restriction for release files can be switched off in the file only, never by an inherited value.
Remove-Item -Path Env:SQLCL_RESTRICTED -ErrorAction SilentlyContinue
# The DEV shorthand comes only from the file too; an inherited value must not reach the caller.
Remove-Item -Path Env:DEV_SCHEMA, Env:DEV_SQLCL_CONNECTION, Env:DEV_EXPECTED_USER -ErrorAction SilentlyContinue
$projectEnvRepoRoot = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot "..")).Path
# Phase 2 release switch: the rule lives in scripts/template_release.ps1 (apexRelease; absent is 26.1).
. (Join-Path $PSScriptRoot "template_release.ps1")
try {
  $projectEnvApexRelease = Get-TemplateApexRelease -RepoRoot $projectEnvRepoRoot
} catch {
  throw "project environment error: $($_.Exception.Message)"
}
if ([string]::IsNullOrWhiteSpace($EnvFile)) { $EnvFile = Join-Path $projectEnvRepoRoot ".env" }
# Mirror load_env.sh: a relative PROJECT_ENV_FILE resolves against the
# repository root when it is not found relative to the caller's location.
if (-not [System.IO.Path]::IsPathRooted($EnvFile) -and
    -not (Test-Path -LiteralPath $EnvFile -PathType Leaf)) {
  $projectEnvRootRelative = Join-Path $projectEnvRepoRoot $EnvFile
  if (Test-Path -LiteralPath $projectEnvRootRelative -PathType Leaf) {
    $EnvFile = $projectEnvRootRelative
  }
}
if (-not (Test-Path -LiteralPath $EnvFile -PathType Leaf)) {
  throw "project environment error: configuration file not found: $EnvFile (copy .env.example to .env)"
}

# [System.IO.File]::ReadAllLines decodes UTF-16 from its byte-order mark, which
# Windows PowerShell 5.1 writes for `>` and Out-File. load_env.sh cannot read it,
# so refuse it here too instead of passing doctor and failing in Bash later.
$projectEnvHead = [byte[]]::new(2)
$projectEnvStream = [System.IO.File]::OpenRead($EnvFile)
try { $null = $projectEnvStream.Read($projectEnvHead, 0, 2) } finally { $projectEnvStream.Dispose() }
if (($projectEnvHead[0] -eq 0xFF -and $projectEnvHead[1] -eq 0xFE) -or ($projectEnvHead[0] -eq 0xFE -and $projectEnvHead[1] -eq 0xFF)) {
  throw "project environment error: $EnvFile is UTF-16; save it as UTF-8 (a UTF-8 byte-order mark is fine)"
}

$projectEnvSeen = @{}
$projectEnvAllowed = @(
  "PROJECT_NAME", "DEVELOPER_NAME", "DB_ENVIRONMENT", "APEX_APP_ID", "APEX_WORKSPACE_USERNAME",
  "AGENT_STYLE", "AGENT_STYLE_LEARNING",
  "TABLES_SCHEMA", "TABLES_PREFIXES", "TABLES_SQLCL_CONNECTION", "TABLES_EXPECTED_USER",
  "CODE_SCHEMA", "CODE_PREFIXES", "CODE_SQLCL_CONNECTION", "CODE_EXPECTED_USER",
  "APEX_PARSING_SCHEMA", "APEX_SQLCL_CONNECTION", "APEX_EXPECTED_USER",
  "PROD_SQLCL_CONNECTION", "PROD_EXPECTED_USER", "PROD_SCHEMA",
  "STAGING_SQLCL_CONNECTION", "STAGING_EXPECTED_USER", "STAGING_SCHEMA",
  "ORDS_SCHEMA", "ORDS_SQLCL_CONNECTION", "ORDS_EXPECTED_USER",
  "MIGRATION_APPLY_TIMEOUT_SECONDS", "MIGRATION_CHECK_TIMEOUT_SECONDS", "MIGRATION_CHECK_BATCH_BYTES",
  "MIGRATION_PREFLIGHT_INVENTORY_RETRIES", "SQLCL_PERSISTENT_SESSIONS", "SQLCL_POOL_MAX_READERS",
  "SQLCL_RESTRICTED",
  "DEV_DBA_SQLCL_CONNECTION", "STAGING_DBA_SQLCL_CONNECTION", "PROD_DBA_SQLCL_CONNECTION",
  "STAGING_NEUTRALIZE_PRINCIPALS",
  "DEV_SCHEMA", "DEV_SQLCL_CONNECTION", "DEV_EXPECTED_USER"
)
if ($projectEnvApexRelease -eq "26.1") { $projectEnvAllowed += @("INSTALL_UC_APX", "UC_APX_SKILLS_AGENT") }
foreach ($projectEnvMigrationPrefix in @("", "STAGING_", "PROD_")) {
  foreach ($projectEnvSuffix in @("SCHEMA", "SQLCL_CONNECTION", "EXPECTED_USER")) {
    $projectEnvAllowed += "${projectEnvMigrationPrefix}MIGRATION_${projectEnvSuffix}"
  }
}
foreach ($projectEnvLine in [System.IO.File]::ReadAllLines($EnvFile)) {
  $projectEnvLine = $projectEnvLine.TrimEnd("`r")
  if ([string]::IsNullOrWhiteSpace($projectEnvLine) -or $projectEnvLine.StartsWith("#")) { continue }
  if ($projectEnvLine -cnotmatch '^([A-Z][A-Z0-9_]*)=(.*)$') {
    throw "project environment error: invalid line in ${EnvFile}"
  }
  $projectEnvKey = $Matches[1]
  $projectEnvValue = $Matches[2]
  if (($projectEnvApexRelease -eq "26.2") -and ($projectEnvKey -in @("INSTALL_UC_APX", "UC_APX_SKILLS_AGENT"))) {
    throw "project environment error: uc-apx settings are retired; remove INSTALL_UC_APX and UC_APX_SKILLS_AGENT from .env"
  }
  if ($projectEnvKey -notin $projectEnvAllowed) { throw "project environment error: unsupported setting in ${EnvFile}: $projectEnvKey" }
  if ($projectEnvSeen.ContainsKey($projectEnvKey)) { throw "project environment error: duplicate setting in ${EnvFile}: $projectEnvKey" }
  # The length guard matters: a one-character value of '"' satisfies both
  # StartsWith and EndsWith, and Substring(1, -1) throws.
  $projectEnvQuoted = $false
  if ($projectEnvValue.Length -ge 2 -and
      (($projectEnvValue.StartsWith('"') -and $projectEnvValue.EndsWith('"')) -or
       ($projectEnvValue.StartsWith("'") -and $projectEnvValue.EndsWith("'")))) {
    $projectEnvValue = $projectEnvValue.Substring(1, $projectEnvValue.Length - 2)
    $projectEnvQuoted = $true
  } elseif ($projectEnvValue -eq '"' -or $projectEnvValue -eq "'") {
    throw "project environment error: $projectEnvKey has an unterminated quoted value"
  }
  if (-not $projectEnvQuoted -and $projectEnvValue -match '\s#') {
    throw "project environment error: $projectEnvKey has an inline comment; .env values are parsed literally, so put the comment on its own line, or quote the value to keep a literal '#'"
  }
  Set-Item -LiteralPath "Env:$projectEnvKey" -Value $projectEnvValue
  $projectEnvSeen[$projectEnvKey] = $true
}

# An explicitly supplied process value wins over the project file for these two runtime controls.
foreach ($projectEnvPoolKey in @("SQLCL_PERSISTENT_SESSIONS", "SQLCL_POOL_MAX_READERS")) {
  if ($projectEnvInheritedPool[$projectEnvPoolKey].Present) {
    [Environment]::SetEnvironmentVariable($projectEnvPoolKey, [string]$projectEnvInheritedPool[$projectEnvPoolKey].Value, "Process")
  }
}
if ($projectEnvSeen.ContainsKey("SQLCL_PERSISTENT_SESSIONS") -or $projectEnvInheritedPool["SQLCL_PERSISTENT_SESSIONS"].Present) {
  $projectEnvPoolValue = [Environment]::GetEnvironmentVariable("SQLCL_PERSISTENT_SESSIONS", "Process")
  if (@("0", "1") -cnotcontains $projectEnvPoolValue) {
    throw "project environment error: SQLCL_PERSISTENT_SESSIONS must be 1 (persistent SQLcl sessions) or 0 (one SQLcl per script)"
  }
}
if ($projectEnvSeen.ContainsKey("SQLCL_POOL_MAX_READERS") -or $projectEnvInheritedPool["SQLCL_POOL_MAX_READERS"].Present) {
  $projectEnvPoolValue = [Environment]::GetEnvironmentVariable("SQLCL_POOL_MAX_READERS", "Process")
  if (@("1", "2", "3", "4") -cnotcontains $projectEnvPoolValue) {
    throw "project environment error: SQLCL_POOL_MAX_READERS must be 1, 2, 3 or 4"
  }
}
if ($projectEnvSeen.ContainsKey("SQLCL_RESTRICTED") -and (@("0", "1") -cnotcontains $env:SQLCL_RESTRICTED)) {
  throw "project environment error: SQLCL_RESTRICTED must be 1 (SQLcl runs release files restricted) or 0 (no restriction)"
}

# DEV shorthand: DEV_SCHEMA, DEV_SQLCL_CONNECTION and DEV_EXPECTED_USER are all or none. A profile
# with none of its own three keys takes the DEV values, and its prefixes default to '*' when absent.
# A profile with some of its keys keeps today's validation and errors. Runs before the required check.
$projectEnvDevKeys = @("DEV_SCHEMA", "DEV_SQLCL_CONNECTION", "DEV_EXPECTED_USER")
$projectEnvDevPresent = @($projectEnvDevKeys | Where-Object { $projectEnvSeen.ContainsKey($_) }).Count
if ($projectEnvDevPresent -ne 0 -and $projectEnvDevPresent -ne 3) {
  throw "project environment error: configure DEV_SCHEMA, DEV_SQLCL_CONNECTION and DEV_EXPECTED_USER together"
}
function Set-ProjectEnvFromDev([string]$SchemaKey, [string]$ConnectionKey, [string]$UserKey, [string]$PrefixesKey) {
  # Fill a profile only when it has none of its own three keys.
  $projectEnvOwnKeys = @($SchemaKey, $ConnectionKey, $UserKey | Where-Object { $projectEnvSeen.ContainsKey($_) })
  if ($projectEnvOwnKeys.Count -ne 0) { return }
  $projectEnvPairs = @(@($SchemaKey, "DEV_SCHEMA"), @($ConnectionKey, "DEV_SQLCL_CONNECTION"), @($UserKey, "DEV_EXPECTED_USER"))
  foreach ($projectEnvPair in $projectEnvPairs) {
    # [string] turns a missing (empty) DEV value into "", which keeps the key defined but empty.
    $projectEnvDevValue = [string][Environment]::GetEnvironmentVariable($projectEnvPair[1], "Process")
    [Environment]::SetEnvironmentVariable($projectEnvPair[0], $projectEnvDevValue, "Process")
    $projectEnvSeen[$projectEnvPair[0]] = $true
  }
  if ($PrefixesKey -and -not $projectEnvSeen.ContainsKey($PrefixesKey)) {
    [Environment]::SetEnvironmentVariable($PrefixesKey, "*", "Process")
    $projectEnvSeen[$PrefixesKey] = $true
  }
}
if ($projectEnvDevPresent -eq 3) {
  Set-ProjectEnvFromDev "TABLES_SCHEMA" "TABLES_SQLCL_CONNECTION" "TABLES_EXPECTED_USER" "TABLES_PREFIXES"
  Set-ProjectEnvFromDev "CODE_SCHEMA" "CODE_SQLCL_CONNECTION" "CODE_EXPECTED_USER" "CODE_PREFIXES"
  Set-ProjectEnvFromDev "APEX_PARSING_SCHEMA" "APEX_SQLCL_CONNECTION" "APEX_EXPECTED_USER" $null
}

if ($projectEnvApexRelease -eq "26.1") {
  if (-not $projectEnvSeen.ContainsKey("INSTALL_UC_APX")) { $env:INSTALL_UC_APX = "false" }
  if (-not $projectEnvSeen.ContainsKey("UC_APX_SKILLS_AGENT")) { $env:UC_APX_SKILLS_AGENT = "universal" }
}
if (-not $projectEnvSeen.ContainsKey("AGENT_STYLE")) { $env:AGENT_STYLE = "standard" }
if (-not $projectEnvSeen.ContainsKey("AGENT_STYLE_LEARNING")) { $env:AGENT_STYLE_LEARNING = "on" }

$projectEnvRequired = @(
  "PROJECT_NAME", "DEVELOPER_NAME", "DB_ENVIRONMENT", "APEX_APP_ID",
  "TABLES_SCHEMA", "TABLES_PREFIXES", "TABLES_SQLCL_CONNECTION", "TABLES_EXPECTED_USER",
  "CODE_SCHEMA", "CODE_PREFIXES", "CODE_SQLCL_CONNECTION", "CODE_EXPECTED_USER",
  "APEX_PARSING_SCHEMA", "APEX_SQLCL_CONNECTION", "APEX_EXPECTED_USER"
)
foreach ($projectEnvKey in $projectEnvRequired) {
  if (-not $projectEnvSeen.ContainsKey($projectEnvKey) -or
      [string]::IsNullOrWhiteSpace([Environment]::GetEnvironmentVariable($projectEnvKey, "Process"))) {
    throw "project environment error: $projectEnvKey is required in $EnvFile"
  }
}
function Assert-ProjectEnvUniqueCsv([string]$Name, [string]$Value) {
  $projectEnvCsvSeen = @{}
  foreach ($projectEnvCsvItem in $Value.Split(',')) {
    if ($projectEnvCsvSeen.ContainsKey($projectEnvCsvItem)) {
      throw "project environment error: $Name must not contain duplicate values: $projectEnvCsvItem"
    }
    $projectEnvCsvSeen[$projectEnvCsvItem] = $true
  }
}

function Split-ProjectEnvList([string]$Value) {
  # A function's output is unrolled, so callers must wrap the call in @( ):
  # that restores an array for zero or one entries. (Do not use `return ,@(...)`;
  # it emits the array as ONE object, and @( ) would then count it as one entry.)
  if ([string]::IsNullOrEmpty($Value)) { return }
  return $Value.Split(',')
}
function Assert-ProjectEnvList([string]$Name, [string]$Kind) {
  $projectEnvListValue = [Environment]::GetEnvironmentVariable($Name, "Process")
  if ([string]::IsNullOrEmpty($projectEnvListValue)) { return }
  if ($projectEnvListValue -cmatch '(^,|,$|,,)') { throw "project environment error: $Name must not contain empty entries" }
  foreach ($projectEnvListItem in @(Split-ProjectEnvList $projectEnvListValue)) {
    if ($Kind -eq "identifier" -and $projectEnvListItem -cnotmatch '^[A-Z][A-Z0-9_$#]{0,127}$') {
      throw "project environment error: $Name must be an uppercase Oracle identifier"
    }
    if ($Kind -eq "alias" -and $projectEnvListItem -notmatch '^[A-Za-z0-9][A-Za-z0-9._-]*$') {
      throw "project environment error: $Name contains unsupported characters"
    }
  }
}
function Assert-ProjectEnvTriple([string]$SchemaKey, [string]$ConnectionKey, [string]$UserKey) {
  $projectEnvSchemas = @(Split-ProjectEnvList ([Environment]::GetEnvironmentVariable($SchemaKey, "Process")))
  $projectEnvConnections = @(Split-ProjectEnvList ([Environment]::GetEnvironmentVariable($ConnectionKey, "Process")))
  $projectEnvUsers = @(Split-ProjectEnvList ([Environment]::GetEnvironmentVariable($UserKey, "Process")))
  if ($projectEnvSchemas.Count -ne $projectEnvConnections.Count -or $projectEnvSchemas.Count -ne $projectEnvUsers.Count) {
    throw "project environment error: $ConnectionKey, $UserKey and $SchemaKey must list the same number of entries"
  }
  Assert-ProjectEnvUniqueCsv -Name $SchemaKey -Value ([Environment]::GetEnvironmentVariable($SchemaKey, "Process"))
}
foreach ($projectEnvMigrationPrefix in @("", "STAGING_", "PROD_")) {
  $projectEnvMigrationKeys = @("SCHEMA", "SQLCL_CONNECTION", "EXPECTED_USER" | ForEach-Object { "${projectEnvMigrationPrefix}MIGRATION_$_" })
  $projectEnvMigrationPresent = @($projectEnvMigrationKeys | Where-Object { $projectEnvSeen.ContainsKey($_) }).Count
  Set-Item -LiteralPath "Env:PROJECT_${projectEnvMigrationPrefix}MIGRATION_CONFIGURED" -Value "false"
  if ($projectEnvMigrationPresent -notin @(0, 3)) {
    throw "project environment error: $($projectEnvMigrationKeys -join ', ') must be configured together"
  }
  if ($projectEnvMigrationPresent -eq 3) {
    foreach ($projectEnvKey in $projectEnvMigrationKeys) {
      if ([string]::IsNullOrWhiteSpace([Environment]::GetEnvironmentVariable($projectEnvKey, "Process"))) {
        throw "project environment error: $projectEnvKey must not be empty"
      }
    }
    Assert-ProjectEnvList -Name $projectEnvMigrationKeys[0] -Kind identifier
    Assert-ProjectEnvList -Name $projectEnvMigrationKeys[1] -Kind alias
    Assert-ProjectEnvList -Name $projectEnvMigrationKeys[2] -Kind identifier
    Assert-ProjectEnvTriple -SchemaKey $projectEnvMigrationKeys[0] -ConnectionKey $projectEnvMigrationKeys[1] -UserKey $projectEnvMigrationKeys[2]
    Set-Item -LiteralPath "Env:PROJECT_${projectEnvMigrationPrefix}MIGRATION_CONFIGURED" -Value "true"
  }
}
foreach ($projectEnvPrefix in @("PROD", "STAGING")) {
  $projectEnvConnectionKey = "${projectEnvPrefix}_SQLCL_CONNECTION"
  $projectEnvUserKey = "${projectEnvPrefix}_EXPECTED_USER"
  $projectEnvSchemaKey = "${projectEnvPrefix}_SCHEMA"
  $projectEnvConnectionSeen = $projectEnvSeen.ContainsKey($projectEnvConnectionKey)
  $projectEnvUserSeen = $projectEnvSeen.ContainsKey($projectEnvUserKey)
  $projectEnvSchemaSeen = $projectEnvSeen.ContainsKey($projectEnvSchemaKey)
  if ($projectEnvConnectionSeen -ne $projectEnvUserSeen) {
    throw "project environment error: $projectEnvConnectionKey and $projectEnvUserKey must be configured together"
  }
  if ($projectEnvSchemaSeen -and -not $projectEnvConnectionSeen) {
    throw "project environment error: $projectEnvSchemaKey requires $projectEnvConnectionKey and $projectEnvUserKey"
  }
  if ($projectEnvConnectionSeen) {
    $projectEnvConnectionValue = [Environment]::GetEnvironmentVariable($projectEnvConnectionKey, "Process")
    $projectEnvUserValue = [Environment]::GetEnvironmentVariable($projectEnvUserKey, "Process")
    if ([string]::IsNullOrWhiteSpace($projectEnvConnectionValue) -or
        [string]::IsNullOrWhiteSpace($projectEnvUserValue)) {
      throw "project environment error: $projectEnvConnectionKey and $projectEnvUserKey must not be empty"
    }
    Assert-ProjectEnvList -Name $projectEnvConnectionKey -Kind alias
    Assert-ProjectEnvList -Name $projectEnvUserKey -Kind identifier
    if ($projectEnvSchemaSeen) {
      Assert-ProjectEnvTriple -SchemaKey $projectEnvSchemaKey -ConnectionKey $projectEnvConnectionKey -UserKey $projectEnvUserKey
    } else {
      $projectEnvConnectionCount = @(Split-ProjectEnvList $projectEnvConnectionValue).Count
      if ($projectEnvConnectionCount -ne @(Split-ProjectEnvList $projectEnvUserValue).Count) {
        throw "project environment error: $projectEnvConnectionKey and $projectEnvUserKey must list the same number of entries"
      }
      if ($projectEnvConnectionCount -gt 1) {
        throw "project environment error: $projectEnvSchemaKey is required when $projectEnvConnectionKey lists several connections"
      }
    }
  }
}
# The optional ORDS metadata profile. All three keys omitted means ORDS is
# disabled and an existing project behaves exactly as before; any one of them
# without the others is a configuration error, never a silent partial setup.
$projectEnvOrdsKeys = @("ORDS_SCHEMA", "ORDS_SQLCL_CONNECTION", "ORDS_EXPECTED_USER")
$projectEnvOrdsPresent = @($projectEnvOrdsKeys | Where-Object { $projectEnvSeen.ContainsKey($_) }).Count
if ($projectEnvOrdsPresent -ne 0 -and $projectEnvOrdsPresent -ne 3) {
  throw "project environment error: ORDS_SCHEMA, ORDS_SQLCL_CONNECTION and ORDS_EXPECTED_USER must be configured together (all three, or none to leave ORDS disabled)"
}
$env:PROJECT_ORDS_CONFIGURED = "false"
if ($projectEnvOrdsPresent -eq 3) {
  foreach ($projectEnvKey in $projectEnvOrdsKeys) {
    if ([string]::IsNullOrWhiteSpace([Environment]::GetEnvironmentVariable($projectEnvKey, "Process"))) {
      throw "project environment error: $projectEnvKey must not be empty; remove all three ORDS_* settings to leave ORDS disabled"
    }
  }
  Assert-ProjectEnvList -Name ORDS_SCHEMA -Kind identifier
  Assert-ProjectEnvList -Name ORDS_EXPECTED_USER -Kind identifier
  Assert-ProjectEnvList -Name ORDS_SQLCL_CONNECTION -Kind alias
  Assert-ProjectEnvTriple -SchemaKey ORDS_SCHEMA -ConnectionKey ORDS_SQLCL_CONNECTION -UserKey ORDS_EXPECTED_USER
  # ORDS authorizes the actual login user, so the session user must be the REST
  # schema owner itself: a profile whose expected user differs can never succeed.
  $projectEnvOrdsSchemas = @(Split-ProjectEnvList $env:ORDS_SCHEMA)
  $projectEnvOrdsUsers = @(Split-ProjectEnvList $env:ORDS_EXPECTED_USER)
  for ($projectEnvOrdsIndex = 0; $projectEnvOrdsIndex -lt $projectEnvOrdsSchemas.Count; $projectEnvOrdsIndex++) {
    if ($projectEnvOrdsSchemas[$projectEnvOrdsIndex] -cne $projectEnvOrdsUsers[$projectEnvOrdsIndex]) {
      throw "project environment error: ORDS_EXPECTED_USER must equal ORDS_SCHEMA entry for entry (found $($projectEnvOrdsUsers[$projectEnvOrdsIndex]) for $($projectEnvOrdsSchemas[$projectEnvOrdsIndex])): the ORDS export needs the schema owner; use a connection that logs in as that schema"
    }
  }
  $env:PROJECT_ORDS_CONFIGURED = "true"
}
if ($env:APEX_APP_ID -notmatch '^[1-9][0-9]{0,17}(,[1-9][0-9]{0,17})*$') {
  throw "project environment error: APEX_APP_ID must be a comma-separated list of positive integers of at most 18 digits, without spaces"
}
Assert-ProjectEnvUniqueCsv -Name "APEX_APP_ID" -Value $env:APEX_APP_ID
foreach ($projectEnvKey in @("TABLES_PREFIXES", "CODE_PREFIXES")) {
  $projectEnvPrefixValue = [Environment]::GetEnvironmentVariable($projectEnvKey, "Process")
  if ($projectEnvPrefixValue -eq "*") { continue }
  if ($projectEnvPrefixValue -cnotmatch '^[A-Z][A-Z0-9_$#]*(,[A-Z][A-Z0-9_$#]*)*$') {
    throw "project environment error: $projectEnvKey must be * or a comma-separated list of uppercase Oracle identifier prefixes without spaces"
  }
  Assert-ProjectEnvUniqueCsv -Name $projectEnvKey -Value $projectEnvPrefixValue
  foreach ($projectEnvPrefixItem in $projectEnvPrefixValue.Split(',')) {
    if ($projectEnvPrefixItem.Length -gt 128) {
      throw "project environment error: $projectEnvKey prefixes must be at most 128 characters"
    }
  }
}
# DEV publish stamps this name into the app version tag, where '-' separates it
# from the date.
if ($env:DEVELOPER_NAME -cnotmatch '^[A-Z][A-Z0-9_]{0,29}$') {
  throw "project environment error: DEVELOPER_NAME must be uppercase letters, digits, or underscores (at most 30), such as ASHARIF"
}
# -cnotin: -notin ignores case, but load_env.sh and the Bash helpers do not.
if ($env:DB_ENVIRONMENT -cnotin @("development", "test", "staging", "production")) {
  throw "project environment error: DB_ENVIRONMENT must be development, test, staging, or production"
}
if ($projectEnvApexRelease -eq "26.1") {
  if ($env:INSTALL_UC_APX -cnotin @("true", "false")) { throw "project environment error: INSTALL_UC_APX must be true or false" }
  if ($env:UC_APX_SKILLS_AGENT -cnotin @("universal", "claude-code")) {
    throw "project environment error: UC_APX_SKILLS_AGENT must be universal or claude-code"
  }
}
if ($env:AGENT_STYLE -cnotin @("standard", "concise", "teaching", "asharif-style")) {
  throw "project environment error: AGENT_STYLE must be one of: standard, concise, teaching, asharif-style"
}
if ($env:AGENT_STYLE_LEARNING -cnotin @("on", "off")) {
  throw "project environment error: AGENT_STYLE_LEARNING must be on or off"
}
foreach ($projectEnvKey in @("TABLES_SCHEMA", "TABLES_EXPECTED_USER", "CODE_SCHEMA", "CODE_EXPECTED_USER",
    "APEX_PARSING_SCHEMA", "APEX_EXPECTED_USER", "STAGING_SCHEMA", "PROD_SCHEMA")) {
  Assert-ProjectEnvList -Name $projectEnvKey -Kind identifier
}
foreach ($projectEnvKey in @("TABLES_SQLCL_CONNECTION", "CODE_SQLCL_CONNECTION", "APEX_SQLCL_CONNECTION")) {
  Assert-ProjectEnvList -Name $projectEnvKey -Kind alias
}
# 26.2 DBA connection check (its position in 26.2 is kept; the 26.1 check follows the APEX checks).
if ($projectEnvApexRelease -eq "26.2") {
  foreach ($projectEnvKey in @("DEV_DBA_SQLCL_CONNECTION", "STAGING_DBA_SQLCL_CONNECTION", "PROD_DBA_SQLCL_CONNECTION")) {
    if ($projectEnvSeen.ContainsKey($projectEnvKey)) {
      $projectEnvValue = [Environment]::GetEnvironmentVariable($projectEnvKey, "Process")
      if ([string]::IsNullOrWhiteSpace($projectEnvValue)) { throw "project environment error: $projectEnvKey must not be empty when configured" }
      if ($projectEnvValue.Contains(",")) { throw "project environment error: $projectEnvKey accepts one saved SQLcl connection alias" }
      Assert-ProjectEnvList -Name $projectEnvKey -Kind alias
    }
  }
}
Assert-ProjectEnvTriple -SchemaKey TABLES_SCHEMA -ConnectionKey TABLES_SQLCL_CONNECTION -UserKey TABLES_EXPECTED_USER
Assert-ProjectEnvTriple -SchemaKey CODE_SCHEMA -ConnectionKey CODE_SQLCL_CONNECTION -UserKey CODE_EXPECTED_USER
Assert-ProjectEnvTriple -SchemaKey APEX_PARSING_SCHEMA -ConnectionKey APEX_SQLCL_CONNECTION -UserKey APEX_EXPECTED_USER

if ($projectEnvApexRelease -eq "26.1") {
  # Decide by the keys read from the file: Windows PowerShell 5.1 deletes an empty environment variable, so Test-Path misses a blank value.
  foreach ($projectEnvDbaKey in @("DEV_DBA_SQLCL_CONNECTION", "STAGING_DBA_SQLCL_CONNECTION", "PROD_DBA_SQLCL_CONNECTION")) {
    if ($projectEnvSeen.ContainsKey($projectEnvDbaKey)) {
      $projectEnvDbaVal = [Environment]::GetEnvironmentVariable($projectEnvDbaKey, "Process")
      if ([string]::IsNullOrWhiteSpace($projectEnvDbaVal)) {
        throw "project environment error: $projectEnvDbaKey must not be empty"
      }
      if ($projectEnvDbaVal -cnotmatch '^[A-Za-z0-9][A-Za-z0-9._-]*$') {
        throw "project environment error: $projectEnvDbaKey contains unsupported characters"
      }
    }
  }
}

# The configured schemas, and whether any list names more than one.
$projectEnvUnion = @()
$projectEnvMulti = $false
# Whether the lists that map a DEV schema onto a staging or production schema
# name several schemas. The independent ORDS list does not count: it makes the
# project multi-schema for the commands that need a --schema, but it says
# nothing about the one-DEV-schema mapping.
$projectEnvMultiMapping = $false
foreach ($projectEnvKey in @("TABLES_SCHEMA", "CODE_SCHEMA", "APEX_PARSING_SCHEMA", "ORDS_SCHEMA", "MIGRATION_SCHEMA", "STAGING_MIGRATION_SCHEMA", "PROD_MIGRATION_SCHEMA")) {
  $projectEnvItems = @(Split-ProjectEnvList ([Environment]::GetEnvironmentVariable($projectEnvKey, "Process")))
  if ($projectEnvItems.Count -gt 1) {
    $projectEnvMulti = $true
    if ($projectEnvKey -ne "ORDS_SCHEMA" -and $projectEnvKey -notlike "*MIGRATION_SCHEMA") { $projectEnvMultiMapping = $true }
  }
  foreach ($projectEnvItem in $projectEnvItems) {
    if ($projectEnvUnion -cnotcontains $projectEnvItem) { $projectEnvUnion += $projectEnvItem }
  }
}
foreach ($projectEnvKey in @("STAGING_SCHEMA", "PROD_SCHEMA", "STAGING_SQLCL_CONNECTION", "PROD_SQLCL_CONNECTION")) {
  if (@(Split-ProjectEnvList ([Environment]::GetEnvironmentVariable($projectEnvKey, "Process"))).Count -gt 1) {
    $projectEnvMulti = $true
    $projectEnvMultiMapping = $true
  }
}
# The project's one DEV schema (CODE_SCHEMA with exactly one entry), captured
# before narrowing rewrites it. Only that schema may map to a differently named
# staging or production schema; the Python resolver applies the same rule.
$projectEnvDevSchema = ""
if (@(Split-ProjectEnvList $env:CODE_SCHEMA).Count -eq 1) { $projectEnvDevSchema = $env:CODE_SCHEMA }
$env:PROJECT_SCHEMAS = ($projectEnvUnion -join ",")
$env:PROJECT_MULTI_SCHEMA = if ($projectEnvMulti) { "true" } else { "false" }
$env:PROJECT_CODE_SCHEMAS = $env:CODE_SCHEMA
$env:PROJECT_MIGRATION_SCHEMAS = if ($env:PROJECT_MIGRATION_CONFIGURED -eq "true") { $env:MIGRATION_SCHEMA } else { $env:CODE_SCHEMA }
$env:PROJECT_STAGING_MIGRATION_SCHEMAS = if ($env:PROJECT_STAGING_MIGRATION_CONFIGURED -eq "true") { $env:STAGING_MIGRATION_SCHEMA } else { $env:STAGING_SCHEMA }
$env:PROJECT_PROD_MIGRATION_SCHEMAS = if ($env:PROJECT_PROD_MIGRATION_CONFIGURED -eq "true") { $env:PROD_MIGRATION_SCHEMA } else { $env:PROD_SCHEMA }
$projectEnvDevMigrationSchema = ""
if (@(Split-ProjectEnvList $env:PROJECT_MIGRATION_SCHEMAS).Count -eq 1) { $projectEnvDevMigrationSchema = $env:PROJECT_MIGRATION_SCHEMAS }

function Set-ProjectEnvNarrow([string]$SchemaKey, [string]$ConnectionKey, [string]$UserKey, [string]$Mode) {
  $schemas = @(Split-ProjectEnvList ([Environment]::GetEnvironmentVariable($SchemaKey, "Process")))
  $connections = @(Split-ProjectEnvList ([Environment]::GetEnvironmentVariable($ConnectionKey, "Process")))
  $users = @(Split-ProjectEnvList ([Environment]::GetEnvironmentVariable($UserKey, "Process")))
  $index = -1
  for ($i = 0; $i -lt $schemas.Count; $i++) {
    if ($schemas[$i] -ceq $env:PROJECT_SCHEMA) { $index = $i; break }
  }
  if ($index -ge 0) {
    Set-Item -LiteralPath "Env:$SchemaKey" -Value $schemas[$index]
    Set-Item -LiteralPath "Env:$ConnectionKey" -Value $connections[$index]
    Set-Item -LiteralPath "Env:$UserKey" -Value $users[$index]
  } elseif ($Mode -eq "migration" -and $schemas.Count -eq 1 -and $projectEnvDevMigrationSchema -ne "" -and $env:PROJECT_SCHEMA -ceq $projectEnvDevMigrationSchema) {
    # A single migration owner maps independently of metadata mirror owners.
  } elseif ($Mode -eq "lenient" -and -not $projectEnvMultiMapping -and $schemas.Count -eq 1 -and
      $projectEnvDevSchema -ne "" -and $env:PROJECT_SCHEMA -ceq $projectEnvDevSchema) {
    # A project with one DEV schema may name staging or production differently,
    # for that schema only.
  } else {
    # An empty value would be removed by Set-Item on some hosts, so set it
    # through the .NET API, which keeps a defined-but-empty variable.
    foreach ($name in @($SchemaKey, $ConnectionKey, $UserKey)) {
      [Environment]::SetEnvironmentVariable($name, "", "Process")
    }
  }
}

if (-not [string]::IsNullOrEmpty($env:PROJECT_SCHEMA)) {
  if ($env:PROJECT_SCHEMA -cnotmatch '^[A-Z][A-Z0-9_$#]{0,127}$') {
    throw "project environment error: PROJECT_SCHEMA must be an uppercase Oracle identifier"
  }
  if (@($projectEnvUnion) -cnotcontains $env:PROJECT_SCHEMA) {
    throw "project environment error: schema $($env:PROJECT_SCHEMA) is not configured; configured schemas: $($env:PROJECT_SCHEMAS)"
  }
  Set-ProjectEnvNarrow TABLES_SCHEMA TABLES_SQLCL_CONNECTION TABLES_EXPECTED_USER strict
  Set-ProjectEnvNarrow CODE_SCHEMA CODE_SQLCL_CONNECTION CODE_EXPECTED_USER strict
  Set-ProjectEnvNarrow APEX_PARSING_SCHEMA APEX_SQLCL_CONNECTION APEX_EXPECTED_USER strict
  # With ORDS disabled the three variables stay unset: nothing for a child process to inherit.
  if ($env:PROJECT_ORDS_CONFIGURED -eq "true") { Set-ProjectEnvNarrow ORDS_SCHEMA ORDS_SQLCL_CONNECTION ORDS_EXPECTED_USER strict }
  if ($env:PROJECT_MIGRATION_CONFIGURED -eq "true") { Set-ProjectEnvNarrow MIGRATION_SCHEMA MIGRATION_SQLCL_CONNECTION MIGRATION_EXPECTED_USER strict }
  foreach ($projectEnvPrefix in @("STAGING", "PROD")) {
    if ([Environment]::GetEnvironmentVariable("PROJECT_${projectEnvPrefix}_MIGRATION_CONFIGURED", "Process") -eq "true") {
      Set-ProjectEnvNarrow "${projectEnvPrefix}_MIGRATION_SCHEMA" "${projectEnvPrefix}_MIGRATION_SQLCL_CONNECTION" "${projectEnvPrefix}_MIGRATION_EXPECTED_USER" migration
    }
  }
  foreach ($projectEnvPrefix in @("STAGING", "PROD")) {
    if (-not [string]::IsNullOrEmpty([Environment]::GetEnvironmentVariable("${projectEnvPrefix}_SCHEMA", "Process"))) {
      Set-ProjectEnvNarrow "${projectEnvPrefix}_SCHEMA" "${projectEnvPrefix}_SQLCL_CONNECTION" "${projectEnvPrefix}_EXPECTED_USER" lenient
    }
  }
}

# Kept after the load so a script can refuse to guess between schemas.
function Assert-ProjectEnvSingleSchema([string]$Label) {
  if ($env:PROJECT_MULTI_SCHEMA -eq "true" -and [string]::IsNullOrEmpty($env:PROJECT_SCHEMA)) {
    throw "project environment error: $Label needs one schema because several are configured ($($env:PROJECT_SCHEMAS)); pass --schema <NAME>"
  }
}

# Mirror load_env.sh, which unsets its own temporaries after a successful load.
Remove-Variable -Name projectEnvRepoRoot, projectEnvSeen, projectEnvAllowed,
  projectEnvRequired, projectEnvLine, projectEnvKey, projectEnvValue,
  projectEnvPrefixValue, projectEnvPrefixItem, projectEnvQuoted,
  projectEnvPrefix, projectEnvConnectionKey, projectEnvUserKey, projectEnvSchemaKey,
  projectEnvConnectionSeen, projectEnvUserSeen, projectEnvConnectionValue,
  projectEnvUserValue, projectEnvSchemaSeen, projectEnvSchemaValue,
  projectEnvRootRelative, projectEnvUnion, projectEnvMulti, projectEnvDevSchema, projectEnvItems,
  projectEnvItem, projectEnvConnectionCount, projectEnvHead, projectEnvStream,
  projectEnvMultiMapping, projectEnvOrdsKeys, projectEnvOrdsPresent, projectEnvOrdsSchemas, projectEnvOrdsUsers, projectEnvOrdsIndex `
  -ErrorAction SilentlyContinue
Remove-Variable -Name projectEnvMigrationPrefix, projectEnvMigrationKeys, projectEnvMigrationPresent, projectEnvSuffix, projectEnvDevMigrationSchema -ErrorAction SilentlyContinue
Remove-Variable -Name projectEnvDevKeys, projectEnvDevPresent, projectEnvDevValue, projectEnvOwnKeys -ErrorAction SilentlyContinue
Remove-Variable -Name projectEnvProcess, projectEnvInheritedPool, projectEnvPoolKey, projectEnvPoolValue -ErrorAction SilentlyContinue
Remove-Item -Path Function:Assert-ProjectEnvUniqueCsv, Function:Split-ProjectEnvList,
  Function:Assert-ProjectEnvList, Function:Assert-ProjectEnvTriple,
  Function:Set-ProjectEnvNarrow, Function:Set-ProjectEnvFromDev -ErrorAction SilentlyContinue
}
finally {
  Remove-Variable -Name projectEnvRepoRoot, projectEnvRootRelative, projectEnvProcess,
    projectEnvInheritedPool, projectEnvPoolKey, projectEnvPoolValue -ErrorAction SilentlyContinue
}
