#Requires -Version 5.1
# Refresh table, code and (when configured) ORDS mirrors through independent
# read targets. -OrdsOnly is backup-ords: only the ORDS export, installed as
# database/<SCHEMA>/ords so the table and code mirrors stay as they are.
param([switch] $OrdsOnly)

$ErrorActionPreference = "Stop"
$repoRoot = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot "..")).Path
. (Join-Path $PSScriptRoot "load_env.ps1") -EnvFile $env:PROJECT_ENV_FILE
. (Join-Path $PSScriptRoot "invoke_sqlcl.ps1")
. (Join-Path $PSScriptRoot "resolve_python.ps1")

# A failed SPOOL inside the generated driver prints an SP2- message that does
# not stop SQLcl, so an object can go missing without any non-zero exit code.
# The manifest states how many objects each scope should have produced; refuse
# to install a mirror that does not have exactly that many files.
function Get-ScopeDirectory {
  param([Parameter(Mandatory = $true)][ValidateSet("tables", "code")][string] $Scope)
  if ($Scope -eq "tables") { return @("tables", "triggers", "sequences", "indexes", "materialized_views") }
  return @("views", "packages", "procedures", "functions", "triggers", "synonyms", "types")
}

function Get-SqlclSpoolSchemaName {
  param([Parameter(Mandatory = $true)][string] $Schema)
  # URL-safe Base64 is reversible, contains no SQLcl-significant '$', and is
  # short enough for a maximum-length Oracle identifier as one path component.
  $bytes = [System.Text.Encoding]::ASCII.GetBytes($Schema)
  $encoded = [Convert]::ToBase64String($bytes).TrimEnd([char[]]@('='))
  return ".sqlcl-schema-$($encoded.Replace('+', '-').Replace('/', '_'))"
}

# The staging directory of one scope's export. Each scope spools into its own
# directory, because both scopes can write triggers/ for the same schema.
function Get-ScopeStageName {
  param(
    [Parameter(Mandatory = $true)][string] $Schema,
    [Parameter(Mandatory = $true)][ValidateSet("tables", "code")][string] $Scope
  )
  return "$(Get-SqlclSpoolSchemaName -Schema $Schema)-$Scope"
}

function Test-ScopeComplete {
  param(
    [string] $Scope,
    [string] $Schema,
    [string] $StagingPath
  )
  $stageName = Get-ScopeStageName -Schema $Schema -Scope $Scope
  $manifestPath = Join-Path $StagingPath "database/$stageName/manifest-$Scope.txt"
  $mirrorPath = Join-Path $StagingPath "database/$stageName"
  $validator = Join-Path $PSScriptRoot "backup_manifest.py"
  $python = Resolve-TeamPython
  if ($null -eq $python) { throw "Python 3.10 or newer is required to validate backup manifests (python3, python or py -3)" }
  & $python.Path @($python.Prefix) $validator --scope $Scope --manifest $manifestPath --mirror $mirrorPath --schema $Schema
  if ($LASTEXITCODE -ne 0) {
    exit $LASTEXITCODE
  }
}

# Moves the files of each scope staging directory of one schema into its whole-schema staging directory, which is then
# installed as the mirror. A relative path that both scopes wrote is refused with exit 2 before any mirror is replaced.
function Merge-ScopeStage {
  param(
    [Parameter(Mandatory = $true)][string] $StagingPath,
    [Parameter(Mandatory = $true)][string] $Schema,
    [string[]] $ScopesRun
  )
  $mergedPath = Join-Path $StagingPath "database/$(Get-SqlclSpoolSchemaName -Schema $Schema)"
  [System.IO.Directory]::CreateDirectory($mergedPath) | Out-Null
  foreach ($scopeName in @("tables", "code")) {
    if ($ScopesRun -cnotcontains $scopeName) { continue }
    $stagePath = Join-Path $StagingPath "database/$(Get-ScopeStageName -Schema $Schema -Scope $scopeName)"
    # A link is moved as a link (never entered), so replace_mirror still sees and refuses it. The walk does not
    # enter a directory link, as Convert-MirrorToLf does.
    $pending = New-Object System.Collections.Generic.Stack[string]
    $pending.Push($stagePath)
    while ($pending.Count -gt 0) {
      $current = $pending.Pop()
      foreach ($entry in @(Get-ChildItem -LiteralPath $current -Force)) {
        $isLink = [bool]($entry.Attributes -band [System.IO.FileAttributes]::ReparsePoint)
        if ($entry.PSIsContainer -and -not $isLink) {
          $pending.Push($entry.FullName)
          continue
        }
        $relative = $entry.FullName.Substring($stagePath.Length).TrimStart([char[]]@('\', '/')).Replace('\', '/')
        $target = Join-Path $mergedPath $relative
        if (Test-Path -LiteralPath $target) {
          [Console]::Error.WriteLine("backup error: both the tables and code exports wrote $relative for $Schema; the mirror was not replaced")
          exit 2
        }
        [System.IO.Directory]::CreateDirectory((Split-Path -Parent $target)) | Out-Null
        Move-Item -LiteralPath $entry.FullName -Destination $target
      }
    }
  }
}

# Rewrite each .sql and .txt file under Directory with its CRLF pairs turned into LF. SQLcl's SPOOL writes the platform
# line ending, and the committed mirror is LF (.gitattributes forces eol=lf). ISO-8859-1 maps every byte to one character
# and back, so only the CRLF bytes change: the UTF-8 encoding, a byte-order mark and every other byte are kept. A lone CR
# stays, as Git's own text normalisation keeps it. A symbolic link or junction (a ReparsePoint) is never followed: writing
# through a link would change a file outside the mirror, so it is left as is, and a linked directory is not entered.
# replace_mirror.ps1 refuses a stage that holds a link. The walk goes one directory at a time, so no directory link is entered.
function Convert-MirrorToLf {
  param([Parameter(Mandatory = $true)][string] $Directory)
  $latin1 = [System.Text.Encoding]::GetEncoding("iso-8859-1")
  $root = Get-Item -LiteralPath $Directory -Force
  if ($root.Attributes -band [System.IO.FileAttributes]::ReparsePoint) {
    throw "refusing to convert a mirror that is a symbolic link or junction: $Directory"
  }
  $pending = New-Object System.Collections.Generic.Stack[string]
  $pending.Push($root.FullName)
  while ($pending.Count -gt 0) {
    $current = $pending.Pop()
    foreach ($entry in @(Get-ChildItem -LiteralPath $current -Force)) {
      if ($entry.Attributes -band [System.IO.FileAttributes]::ReparsePoint) { continue }
      if ($entry.PSIsContainer) {
        $pending.Push($entry.FullName)
        continue
      }
      if (@(".sql", ".txt") -notcontains $entry.Extension.ToLowerInvariant()) { continue }
      $text = $latin1.GetString([System.IO.File]::ReadAllBytes($entry.FullName))
      if ($text.IndexOf("`r`n", [System.StringComparison]::Ordinal) -lt 0) { continue }
      [System.IO.File]::WriteAllBytes($entry.FullName, $latin1.GetBytes($text.Replace("`r`n", "`n")))
    }
  }
}

function Split-BackupList([string] $Value) {
  # A function's output is unrolled, so callers must wrap the call in @( ):
  # that restores an array for zero or one entries. (Do not use `return ,@(...)`;
  # it emits the array as ONE object, and @( ) would then count it as one entry.)
  if ([string]::IsNullOrEmpty($Value)) { return }
  return $Value.Split(',')
}
$backupTargets = @()
foreach ($backupProfile in @(
    @{ Scope = "tables"; Schemas = $env:TABLES_SCHEMA; Connections = $env:TABLES_SQLCL_CONNECTION; Users = $env:TABLES_EXPECTED_USER; Prefixes = $env:TABLES_PREFIXES },
    @{ Scope = "code"; Schemas = $env:CODE_SCHEMA; Connections = $env:CODE_SQLCL_CONNECTION; Users = $env:CODE_EXPECTED_USER; Prefixes = $env:CODE_PREFIXES }
  )) {
  $schemaList = @(Split-BackupList $backupProfile.Schemas)
  $connectionList = @(Split-BackupList $backupProfile.Connections)
  $userList = @(Split-BackupList $backupProfile.Users)
  for ($index = 0; $index -lt $schemaList.Count; $index++) {
    $backupTargets += [PSCustomObject]@{
      Scope = $backupProfile.Scope
      Schema = $schemaList[$index]
      Connection = $connectionList[$index]
      ExpectedUser = $userList[$index]
      Prefixes = $backupProfile.Prefixes
    }
  }
}
# ORDS is optional. The loader leaves these empty when the profile is not
# configured, and, under --schema, when the profile does not list the schema.
$ordsTargets = @()
$ordsSchemaList = @(Split-BackupList $env:ORDS_SCHEMA)
$ordsConnectionList = @(Split-BackupList $env:ORDS_SQLCL_CONNECTION)
$ordsUserList = @(Split-BackupList $env:ORDS_EXPECTED_USER)
for ($index = 0; $index -lt $ordsSchemaList.Count; $index++) {
  $ordsTargets += [PSCustomObject]@{
    Scope = "ords"
    Schema = $ordsSchemaList[$index]
    Connection = $ordsConnectionList[$index]
    ExpectedUser = $ordsUserList[$index]
  }
}
if ($OrdsOnly) {
  $backupTargets = @()
  if ($env:PROJECT_ORDS_CONFIGURED -ne "true") {
    throw "backup-ords error: ORDS is not configured; set ORDS_SCHEMA, ORDS_SQLCL_CONNECTION and ORDS_EXPECTED_USER in .env"
  }
  if ($ordsTargets.Count -eq 0) {
    throw "backup-ords error: the ORDS profile does not list schema $($env:PROJECT_SCHEMA)"
  }
}
if ($backupTargets.Count -eq 0 -and $ordsTargets.Count -eq 0) { throw "backup error: no profile lists schema $($env:PROJECT_SCHEMA); nothing to back up" }
foreach ($target in @($backupTargets) + @($ordsTargets)) {
  & (Join-Path $PSScriptRoot "check_db_target.ps1") -Operation read -Target $target.Scope -Schema $target.Schema
}
$backupSchemas = @((@($backupTargets) + @($ordsTargets)) | ForEach-Object { $_.Schema } | Select-Object -Unique)
# A schema whose table or code scope runs is replaced as a whole mirror
# (database/<SCHEMA>). A schema that only has an ORDS scope in this run is not:
# only database/<SCHEMA>/ords is replaced, so mirrors this run did not export
# survive untouched.
$databaseSchemas = @($backupTargets | ForEach-Object { $_.Schema } | Select-Object -Unique)
$ordsSchemas = @($ordsTargets | ForEach-Object { $_.Schema })
# The schemas whose tables scope runs. The code scope passes TABLES_PREFIXES for these schemas only.
$tablesScopeSchemas = @($backupTargets | Where-Object { $_.Scope -eq "tables" } | ForEach-Object { $_.Schema })

# Refuse local mirror edits before making either database connection.
foreach ($schema in $backupSchemas) {
  $destination = if ($databaseSchemas -ccontains $schema) { "database/$schema" } else { "database/$schema/ords" }
  # Windows PowerShell 5.1 ends the script on any native stderr text (such as
  # git's "could not open directory" warning) under $ErrorActionPreference = "Stop".
  $previousErrorPreference = $ErrorActionPreference
  $ErrorActionPreference = "Continue"
  try {
    $dirty = @(git -C $repoRoot status --porcelain --untracked-files=all -- $destination 2>$null)
  } finally {
    $ErrorActionPreference = $previousErrorPreference
  }
  if ($LASTEXITCODE -ne 0) { throw "unable to inspect Git status for mirror: $destination" }
  if (-not [string]::IsNullOrWhiteSpace(($dirty -join "`n"))) {
    throw "refusing to back up over dirty mirror: $destination; commit, stash, or remove local changes first"
  }
}

$scratchPath = Join-Path $repoRoot "scratch"
# New-Item has no -LiteralPath parameter on either Windows PowerShell 5.1 or
# PowerShell 7. The .NET API is literal and has the same create-if-missing behavior.
[System.IO.Directory]::CreateDirectory($scratchPath) | Out-Null
$stagingPath = Join-Path $scratchPath ("db-backup-" + [Guid]::NewGuid().ToString("N"))
New-Item -ItemType Directory -Force -Path (Join-Path $stagingPath "scripts") | Out-Null
# The generated driver runs in the staging directory and calls this script for code with a source line over 4,000 bytes.
Copy-Item -LiteralPath (Join-Path $repoRoot "scripts/backup_db_long_lines.sql") -Destination (Join-Path $stagingPath "scripts")

try {
  $locationPushed = $false
  Push-Location -LiteralPath $stagingPath
  $locationPushed = $true

  # An unsupported SQLcl release fails here, before any export session opens.
  if ($ordsTargets.Count -gt 0) {
    Assert-SqlclOrdsVersion -WorkDirectory (Join-Path $stagingPath "sqlcl-version")
  }

  # Every export and manifest must complete before any generated mirror changes.
  foreach ($target in $backupTargets) {
    $stageName = Get-ScopeStageName -Schema $target.Schema -Scope $target.Scope
    foreach ($scopeDir in (Get-ScopeDirectory -Scope $target.Scope)) {
      New-Item -ItemType Directory -Force `
        -Path (Join-Path $stagingPath "database/$stageName/$scopeDir") | Out-Null
    }
    $transcriptPath = Join-Path $stagingPath ".sqlcl-transcript.txt"
    # The SQLcl launcher on Windows expands an unquoted * against the working
    # directory, which shifts every later argument. backup_db.sql treats % as the
    # same "every object" value, and % cannot occur in an identifier prefix.
    $isWindowsHost = (($PSVersionTable.PSEdition -eq "Desktop") -or ($null -ne $IsWindows -and $IsWindows))
    $prefixArgument = $target.Prefixes
    if ($prefixArgument -ceq "*" -and $isWindowsHost) {
      $prefixArgument = "%"
    }
    # The seventh driver argument: TABLES_PREFIXES when this run also exports the tables scope for the schema, otherwise
    # '-' (no tables scope, so the code scope keeps every trigger).
    $tablesPrefixArgument = "-"
    if ($tablesScopeSchemas -ccontains $target.Schema) { $tablesPrefixArgument = $env:TABLES_PREFIXES }
    if ($tablesPrefixArgument -ceq "*" -and $isWindowsHost) {
      $tablesPrefixArgument = "%"
    }
    $sqlclExit = Invoke-Sqlcl -WorkingDirectory $stagingPath `
      -StdInFile (Join-Path $stagingPath ".sqlcl-stdin") `
      -TranscriptFile $transcriptPath `
      -Arguments @(
        "-S", "-noupdates", "-name", $target.Connection,
        "@$(Join-Path $repoRoot 'scripts/backup_db.sql')",
        $target.Schema, $target.Scope, $env:DB_ENVIRONMENT,
        $target.ExpectedUser, $prefixArgument, $stageName, $tablesPrefixArgument
      )
    # backup_db.sql sets LONG far above SQLcl's ~2 MB warning threshold so the
    # largest package body is never truncated; drop that advisory, keep the rest.
    if (Test-Path -LiteralPath $transcriptPath -PathType Leaf) {
      $longAdvisory = @(
        "Warning: This LONG setting may cause Java memory problems.",
        "It is recommended to reduce the setting and/or increase the memory available to Java."
      )
      foreach ($line in [System.IO.File]::ReadAllLines($transcriptPath)) {
        if ($longAdvisory -cnotcontains $line) { Write-Output $line }
      }
      Remove-Item -LiteralPath $transcriptPath -Force -ErrorAction SilentlyContinue
    }
    if ($sqlclExit -ne 0) {
      throw "SQLcl $($target.Scope) metadata backup failed with exit code $sqlclExit"
    }
    $manifestPath = Join-Path $stagingPath "database/$stageName/manifest-$($target.Scope).txt"
    if (-not (Test-Path -LiteralPath $manifestPath -PathType Leaf)) {
      throw "database backup did not create manifest-$($target.Scope).txt for $($target.Schema)"
    }
    Test-ScopeComplete -Scope $target.Scope -Schema $target.Schema -StagingPath $stagingPath
  }

  # One schema's ORDS export, judged by scripts/ords_export.py: SQLcl's exit
  # status and a non-empty spool file prove nothing, so identity, completion,
  # the dictionary inventory and consistency between two exports are all checked.
  foreach ($target in $ordsTargets) {
    $spoolSchema = Get-SqlclSpoolSchemaName -Schema $target.Schema
    New-Item -ItemType Directory -Force -Path (Join-Path $stagingPath "database/$spoolSchema/ords") | Out-Null
    New-Item -ItemType Directory -Force -Path (Join-Path $stagingPath "verify/$spoolSchema") | Out-Null
    $ordsTranscript = Join-Path $stagingPath "ords-transcript-$spoolSchema.txt"
    $sqlclExit = Invoke-Sqlcl -WorkingDirectory $stagingPath `
      -StdInFile (Join-Path $stagingPath ".sqlcl-stdin") `
      -TranscriptFile $ordsTranscript `
      -Arguments @(
        "-S", "-noupdates", "-name", $target.Connection,
        "@$(Join-Path $repoRoot 'scripts/ords_export.sql')",
        $target.Schema, $env:DB_ENVIRONMENT, $target.ExpectedUser, $spoolSchema
      )
    $longAdvisory = @(
      "Warning: This LONG setting may cause Java memory problems.",
      "It is recommended to reduce the setting and/or increase the memory available to Java."
    )
    $kept = @()
    if (Test-Path -LiteralPath $ordsTranscript -PathType Leaf) {
      foreach ($line in [System.IO.File]::ReadAllLines($ordsTranscript)) {
        if ($longAdvisory -cnotcontains $line) { Write-Output $line; $kept += $line }
      }
      [System.IO.File]::WriteAllText($ordsTranscript, (($kept -join "`n") + "`n"), (New-Object System.Text.UTF8Encoding($false)))
    }
    if ($sqlclExit -ne 0) {
      throw "ORDS export for $($target.Schema) failed in SQLcl with exit code $sqlclExit; the mirror was not replaced"
    }
    $verified = Invoke-OrdsExportHelper -HelperArguments @(
      "verify", "--stage", $stagingPath, "--spool-schema", $spoolSchema,
      "--schema", $target.Schema, "--expected-user", $target.ExpectedUser,
      "--transcript", $ordsTranscript
    )
    if ($verified.Status -ne 0) { throw "$($verified.Text)`nthe mirror was not replaced" }
    Write-Output $verified.Text
  }

  Pop-Location
  $locationPushed = $false
  # Join the scope staging directories of each schema into its whole-schema staging directory. A relative path that both
  # scopes wrote is refused (exit 2) before anything is installed.
  foreach ($schema in $databaseSchemas) {
    $scopesRunForSchema = @($backupTargets | Where-Object { $_.Schema -ceq $schema } | ForEach-Object { $_.Scope })
    Merge-ScopeStage -StagingPath $stagingPath -Schema $schema -ScopesRun $scopesRunForSchema
  }
  $replaceArgs = @()
  foreach ($schema in $backupSchemas) {
    $spoolSchema = Get-SqlclSpoolSchemaName -Schema $schema
    if ($databaseSchemas -ccontains $schema) {
      Move-Item -LiteralPath (Join-Path $stagingPath "database/$spoolSchema") `
        -Destination (Join-Path $stagingPath "database/$schema")
      $liveOrds = Join-Path $repoRoot "database/$schema/ords"
      if (($ordsSchemas -cnotcontains $schema) -and (Test-Path -LiteralPath $liveOrds)) {
        # The whole schema mirror is replaced, and this run did not export ORDS
        # for the schema: carry its committed ORDS export over unchanged. Any
        # edit made since the dirty-mirror check is caught by the recheck in
        # replace_mirror, which refuses a dirty mirror.
        Copy-Item -LiteralPath $liveOrds -Destination (Join-Path $stagingPath "database/$schema/ords") -Recurse
      }
      # The whole schema mirror is replaced, so a scope this run did not export must be carried over from the committed
      # mirror, or it is deleted. Only the outputs of the scope that did not run are copied: tables/, triggers/,
      # sequences/ and manifest-tables.txt, or the code directories and manifest-code.txt (scope_directories in
      # backup_db.sh). Only what the committed mirror holds is copied. A scope that ran is replaced whole, so its stale
      # files still go. A folder a running scope also writes (triggers/) is not copied: that scope's export is authoritative.
      $liveMirror = Join-Path $repoRoot "database/$schema"
      $scopesRun = @($backupTargets | Where-Object { $_.Schema -ceq $schema } | ForEach-Object { $_.Scope })
      $runningDirectories = @($scopesRun | ForEach-Object { Get-ScopeDirectory -Scope $_ })
      foreach ($scopeName in @("tables", "code")) {
        if ($scopesRun -ccontains $scopeName) { continue }
        foreach ($entry in @(@(Get-ScopeDirectory -Scope $scopeName) + "manifest-$scopeName.txt")) {
          if ($runningDirectories -ccontains $entry) { continue }
          $liveEntry = Join-Path $liveMirror $entry
          $stagedEntry = Join-Path $stagingPath "database/$schema/$entry"
          if (Test-Path -LiteralPath $liveEntry -PathType Container) {
            Copy-Item -LiteralPath $liveEntry -Destination $stagedEntry -Recurse
          } elseif (Test-Path -LiteralPath $liveEntry -PathType Leaf) {
            Copy-Item -LiteralPath $liveEntry -Destination $stagedEntry
          }
        }
      }
      # A scope that produced no objects of one type leaves an empty directory
      # that would otherwise be installed. Prune after verification. Descending
      # order empties the deepest directories first, so a parent left empty by
      # its own pruned children is removed in the same pass.
      Get-ChildItem -LiteralPath (Join-Path $stagingPath "database/$schema") -Recurse -Directory |
        Sort-Object -Property FullName -Descending |
        ForEach-Object {
          if (-not (Get-ChildItem -LiteralPath $_.FullName -Force)) {
            Remove-Item -LiteralPath $_.FullName -Force
          }
        }
      $replaceArgs += (Join-Path $stagingPath "database/$schema")
      $replaceArgs += "database/$schema"
    } else {
      $installParent = Join-Path $stagingPath "ords-install"
      [System.IO.Directory]::CreateDirectory($installParent) | Out-Null
      Move-Item -LiteralPath (Join-Path $stagingPath "database/$spoolSchema/ords") `
        -Destination (Join-Path $installParent $schema)
      $replaceArgs += (Join-Path $installParent $schema)
      $replaceArgs += "database/$schema/ords"
    }
  }
  # Every staged pair is (staged directory, destination): each staged mirror is converted to LF before anything is installed.
  for ($pairIndex = 0; $pairIndex -lt $replaceArgs.Count; $pairIndex += 2) {
    Convert-MirrorToLf -Directory $replaceArgs[$pairIndex]
  }
  & (Join-Path $PSScriptRoot "replace_mirror.ps1") @replaceArgs
} finally {
  if ($locationPushed) { Pop-Location }
  if (Test-Path -LiteralPath $stagingPath) {
    # This runs after the mirrors are already installed. A file handle Windows
    # has not released yet must not convert a completed backup into a failure,
    # which is why Bash uses `rm -rf` in a trap and ignores the result.
    Remove-Item -LiteralPath $stagingPath -Recurse -Force -ErrorAction SilentlyContinue
  }
}
