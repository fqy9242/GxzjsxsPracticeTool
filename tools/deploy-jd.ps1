[CmdletBinding()]
param(
    [ValidatePattern('^[a-zA-Z0-9][a-zA-Z0-9_.-]*$')]
    [string]$SshHost = 'jd',
    [switch]$ExistingProxy,
    [ValidatePattern('^[a-zA-Z0-9][a-zA-Z0-9_.-]*$')]
    [string]$ProxyContainer,
    [ValidatePattern('^[a-zA-Z0-9][a-zA-Z0-9._/:@-]*$')]
    [string]$PythonImage
)

$ErrorActionPreference = 'Stop'
if ($ProxyContainer -and -not $ExistingProxy) { throw '-ProxyContainer requires -ExistingProxy.' }
$project = Split-Path -Parent $PSScriptRoot
$archive = Join-Path ([IO.Path]::GetTempPath()) ('practice-tool-' + [Guid]::NewGuid().ToString('N') + '.tar.gz')
$mode = if ($ProxyContainer) { 'shared' } elseif ($ExistingProxy) { 'existing' } else { 'caddy' }
$proxy = if ($ProxyContainer) { $ProxyContainer } else { '-' }
$image = if ($PythonImage) { $PythonImage } else { '-' }
$sshOptions = @('-o', 'BatchMode=yes', '-o', 'StrictHostKeyChecking=yes', '-o', 'ConnectTimeout=10')
$remoteArchive = $null
try {
    $runtime = @(git -C $project ls-files --cached --others --exclude-standard -- practice_tool)
    if ($LASTEXITCODE -ne 0 -or $runtime.Count -eq 0) { throw 'Unable to list the PracticeTool runtime files.' }
    $files = @('Dockerfile', 'requirements.txt', '.dockerignore', 'docker-compose.yml',
               'docker-compose.public.yml', 'docker-compose.proxy.yml', 'deploy/Caddyfile', 'tools/deploy-jd.sh') + $runtime
    tar.exe -czf $archive -C $project @files
    if ($LASTEXITCODE -ne 0) { throw 'Unable to package the deployment.' }

    $remotePath = ssh @sshOptions $SshHost 'mktemp /tmp/practice-tool.XXXXXXXX'
    if ($LASTEXITCODE -ne 0 -or $remotePath -notmatch '^/tmp/practice-tool\.[a-zA-Z0-9]{8}$') {
        throw "Unable to prepare a temporary upload on SSH host '$SshHost'."
    }
    $remoteArchive = $remotePath
    scp @sshOptions $archive "${SshHost}:$remoteArchive"
    if ($LASTEXITCODE -ne 0) { throw 'Source upload failed.' }

    ssh @sshOptions $SshHost "tar -xOzf '$remoteArchive' tools/deploy-jd.sh | bash -s -- '$remoteArchive' '$mode' '$proxy' '$image'"
    if ($LASTEXITCODE -ne 0) { throw 'Deployment stopped. Review the server output above.' }
} finally {
    if ($remoteArchive) { ssh @sshOptions $SshHost "rm -f -- '$remoteArchive'" }
    if (Test-Path -LiteralPath $archive) { Remove-Item -LiteralPath $archive -Force }
}
