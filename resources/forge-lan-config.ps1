param([switch]$Restore)

$ErrorActionPreference = 'Stop'
$utf8 = [Text.UTF8Encoding]::new($false)
if ($Restore) { [Console]::OutputEncoding = $utf8 }
$caVariable = 'CODEX_CA_CERTIFICATE'
$userScope = [EnvironmentVariableTarget]::User
$codexHome = [Environment]::GetEnvironmentVariable('CODEX_HOME', $userScope)
if (!$codexHome) { $codexHome = $env:CODEX_HOME }
if (!$codexHome) { $codexHome = Join-Path $env:USERPROFILE '.codex' }
$codexHome = [IO.Path]::GetFullPath($codexHome)
$stateDir = Join-Path $codexHome 'forge-lan'
$statePath = Join-Path $stateDir 'settings.json'
$installedCa = Join-Path $stateDir 'forge-gateway-ca.pem'
$configPath = Join-Path $codexHome 'config.toml'
$codex = $null
$lock = $null
$rpcId = 0

function Invoke-CodexRpc($Method, $Parameters, [switch]$Notification) {
    $request = @{ method = $Method; params = $Parameters }
    if (!$Notification) { $request.id = ++$script:rpcId }
    $codex.StandardInput.WriteLine(($request | ConvertTo-Json -Compress -Depth 8))
    $codex.StandardInput.Flush()
    if ($Notification) { return }

    $timeout = [Diagnostics.Stopwatch]::StartNew()
    while ($timeout.ElapsedMilliseconds -lt 15000) {
        $line = $codex.StandardOutput.ReadLineAsync()
        if (!$line.Wait([int][Math]::Max(1, 15000 - $timeout.ElapsedMilliseconds))) { break }
        if ($null -eq $line.Result) { throw 'Codex 配置进程已退出。' }
        $response = $rpcJson.DeserializeObject($line.Result)
        if ($response.id -ne $request.id) { continue }
        if ($response.error) {
            throw "Codex 无法完成配置操作 $Method（$($response.error.code)）。请检查配置或更新 Codex。"
        }
        return $response.result
    }
    throw "Codex 配置操作 $Method 超时。"
}

function Set-GatewayAddress($Value, $Layer) {
    $result = Invoke-CodexRpc 'config/value/write' @{
        keyPath = 'openai_base_url'
        value = $Value
        mergeStrategy = 'replace'
        expectedVersion = $Layer.version
    }
    if ($result.status -eq 'okOverridden') {
        throw '当前网关地址被其他配置覆盖。请先处理覆盖项，再执行恢复或重新配置。'
    }
}

function Get-FileOption($Name) {
    # Only interpret unambiguous root strings. Leave complex TOML to the Codex app server.
    $key = [regex]::Escape($Name)
    $option = [regex]::Match($configText, ('(?m)^[ \t]*(?:{0}|"{0}"|''{0}'')[ \t]*=[ \t]*(?:"([^"\\\r\n]*)"|''([^''\r\n]*)'')[ \t]*(?:#[^\r\n]*)?(?:\r?\n|\z)' -f $key))
    $mentions = [regex]::Matches($configKeys, ('(?m)^[ \t]*(?:\[\[?[ \t]*)?(?:{0}|"{0}"|''{0}'')[ \t]*(?=[.=\]])' -f $key)).Count
    if (!$option.Success -and !$mentions) { return }
    if (!$option.Success -or $mentions -ne 1 -or
        $configText.Substring(0, $option.Index) -match '(?m)^[ \t]*\[|"""|''{3}') {
        throw "无法安全识别 Codex 配置中的 $Name，请检查配置或更新 Codex 后重试。"
    }
    return $option
}

function Get-OptionValue($Option) {
    if ($Option) { return $Option.Groups[1].Value + $Option.Groups[2].Value }
    return $null
}

function Set-FileGatewayAddress($Value) {
    if ($configExisted -ne [IO.File]::Exists($configPath) -or
        ($configExisted -and [IO.File]::ReadAllText($configPath, $configEncoding) -cne $configText)) {
        throw 'Codex 配置刚被其他程序修改，请重试。'
    }
    if ($gatewayOption) {
        $updated = $configText.Remove($gatewayOption.Index, $gatewayOption.Length)
    } else {
        $updated = $configText
    }
    if ($Value) {
        $newline = if ($configText -match '\r?\n') { $Matches[0] } else { [Environment]::NewLine }
        $updated = 'openai_base_url = ' + (ConvertTo-Json -InputObject $Value -Compress) + $newline + $updated
    }
    if (!$updated -and $state.fileConfig -and !$state.configExisted) {
        [IO.File]::Delete($configPath)
        return
    }
    $temporary = Join-Path $codexHome ('.forge-config-' + [Guid]::NewGuid().ToString('N') + '.tmp')
    try {
        [IO.File]::WriteAllText($temporary, $updated, $configEncoding)
        if ($configExisted) { [IO.File]::Replace($temporary, $configPath, [NullString]::Value) }
        else { [IO.File]::Move($temporary, $configPath) }
    } finally {
        [IO.File]::Delete($temporary)
    }
}

try {
    if ($Restore -and !(Test-Path -LiteralPath $statePath)) {
        Write-Host '当前用户没有需要恢复的 Forge 网关配置。'
        exit 0
    }
    if (Get-Process -Name 'ChatGPT', 'Codex' -ErrorAction SilentlyContinue) {
        throw '请完全退出 Codex（包括后台进程），然后重新运行此配置工具。'
    }
    $package = Get-AppxPackage -Name OpenAI.Codex | Select-Object -First 1
    if (!$package) { throw '未找到当前用户安装的原版 Windows Codex 桌面端。' }
    $executable = Join-Path $package.InstallLocation 'app\resources\codex.exe'
    if (!(Test-Path -LiteralPath $executable -PathType Leaf)) {
        throw '找不到 Codex 的配置程序，请更新或重新安装原版 Codex。'
    }

    [IO.Directory]::CreateDirectory($stateDir) | Out-Null
    $lock = [IO.File]::Open((Join-Path $stateDir 'settings.lock'), 'OpenOrCreate', 'ReadWrite', 'None')
    $state = $null
    if (Test-Path -LiteralPath $statePath) {
        $state = Get-Content -LiteralPath $statePath -Raw -Encoding UTF8 | ConvertFrom-Json
    }
    $useFile = [bool]$state.fileConfig
    if (!$useFile) {
        $start = [Diagnostics.ProcessStartInfo]::new($executable, 'app-server -c analytics.enabled=false')
        $start.UseShellExecute = $false
        $start.CreateNoWindow = $true
        $start.RedirectStandardInput = $true
        $start.RedirectStandardOutput = $true
        $start.RedirectStandardError = $true
        $start.StandardOutputEncoding = $utf8
        $start.EnvironmentVariables['CODEX_HOME'] = $codexHome
        # Windows PowerShell uses the console input encoding for redirected stdin.
        [Console]::InputEncoding = $utf8
        try {
            $codex = [Diagnostics.Process]::Start($start)
        } catch {
            $cause = $_.Exception.GetBaseException()
            if ($cause -isnot [ComponentModel.Win32Exception] -or $cause.NativeErrorCode -ne 5) { throw }
            $useFile = $true
        }
    }

    if ($useFile) {
        Write-Host '使用本地配置文件完成 Forge 网关设置。'
        $configExisted = [IO.File]::Exists($configPath)
        [byte[]]$bytes = @()
        if ($configExisted) { $bytes = [IO.File]::ReadAllBytes($configPath) }
        $bom = $bytes.Length -ge 3 -and $bytes[0] -eq 239 -and $bytes[1] -eq 187 -and $bytes[2] -eq 191
        $configEncoding = [Text.UTF8Encoding]::new($bom, $true)
        $offset = if ($bom) { 3 } else { 0 }
        $configText = $configEncoding.GetString($bytes, $offset, $bytes.Length - $offset)
        $configKeys = [regex]::Replace($configText, '\\(?:u[0-9a-fA-F]{4}|U[0-9a-fA-F]{8})', {
            param($escape)
            $code = [Convert]::ToInt64($escape.Value.Substring(2), 16)
            if ($code -lt 128) { return [string][char]$code }
            return $escape.Value
        })
        $gatewayOption = Get-FileOption 'openai_base_url'
        $currentUrl = Get-OptionValue $gatewayOption
        $provider = Get-OptionValue (Get-FileOption 'model_provider')
        $profile = Get-OptionValue (Get-FileOption 'profile')
        $store = Get-OptionValue (Get-FileOption 'cli_auth_credentials_store')
        if ($profile -or ($store -and $store -cne 'file') -or
            (Get-ChildItem -LiteralPath $codexHome -Filter '*.config.toml' -File) -or
            (Test-Path -LiteralPath (Join-Path $env:ProgramData 'OpenAI\Codex\managed_config.toml'))) {
            throw '检测到 Codex 配置档、托管配置或其他登录存储方式，请先恢复配置进程的访问权限。'
        }
    } else {
        # Codex project keys can differ only in case, which ConvertFrom-Json rejects.
        Add-Type -AssemblyName System.Web.Extensions
        $rpcJson = [System.Web.Script.Serialization.JavaScriptSerializer]::new()
        $rpcJson.MaxJsonLength = [int]::MaxValue
        [void]$codex.StandardError.ReadToEndAsync()
        Invoke-CodexRpc 'initialize' @{ clientInfo = @{ name = 'codex-forge-lan-config'; version = '1' } } | Out-Null
        Invoke-CodexRpc 'initialized' @{} -Notification

        $settings = Invoke-CodexRpc 'config/read' @{ includeLayers = $true }
        $userLayer = $settings.layers | Where-Object { $_.name.type -eq 'user' -and !$_.name.profile } | Select-Object -First 1
        $currentUrl = $userLayer.config.openai_base_url
        $provider = $settings.config.model_provider
    }

    $currentCa = [Environment]::GetEnvironmentVariable($caVariable, $userScope)
    if ($state) {
        if (($currentUrl -cne $state.baseUrl -and $currentUrl -cne $state.previousUrl) -or
            ($currentCa -ine $installedCa -and $currentCa -ine $state.previousCa)) {
            throw 'Codex 的网关地址或证书设置已被其他操作修改，请先核对现有设置。'
        }
    }

    if ($Restore) {
        if ($useFile) {
            $authPath = Join-Path $codexHome 'auth.json'
            $auth = if (Test-Path -LiteralPath $authPath) {
                Get-Content -LiteralPath $authPath -Raw -Encoding UTF8 | ConvertFrom-Json
            }
            $loggedInWithKey = $auth.OPENAI_API_KEY -or $auth.auth_mode -in 'apikey', 'api_key'
        } else {
            $account = Invoke-CodexRpc 'account/read' @{ refreshToken = $false }
            $loggedInWithKey = $account.account.type -eq 'apiKey'
        }
        if ($loggedInWithKey) {
            throw '请先打开 Codex 退出 API Key 登录，再完全关闭 Codex 并运行恢复工具。'
        }
        if ($currentUrl -cne $state.previousUrl) {
            if ($useFile) { Set-FileGatewayAddress $state.previousUrl }
            else { Set-GatewayAddress $state.previousUrl $userLayer }
        }
        [Environment]::SetEnvironmentVariable($caVariable, $state.previousCa, $userScope)
        if ($state.previousCa -ine $installedCa -and (Test-Path -LiteralPath $installedCa)) {
            Remove-Item -LiteralPath $installedCa
        }
        Remove-Item -LiteralPath $statePath
        Write-Host '已恢复 Codex 原有网关设置。可以照常打开 Codex 登录。'
        exit 0
    }

    $manifest = Get-Content -LiteralPath (Join-Path $PSScriptRoot 'gateway.json') -Raw -Encoding UTF8 | ConvertFrom-Json
    $baseUrl = [string]$manifest.baseUrl
    $endpoint = [Uri]$baseUrl
    if (!$endpoint.IsAbsoluteUri -or $endpoint.Scheme -ne 'https' -or $endpoint.HostNameType -ne 'IPv4' -or
        $baseUrl -match '\s' -or $endpoint.AbsolutePath -ne '/v1' -or
        $endpoint.UserInfo -or $endpoint.Query -or $endpoint.Fragment) {
        throw '配置包中的网关地址无效，请从 Forge 重新导出。'
    }
    $packageCa = Join-Path $PSScriptRoot 'forge-gateway-ca.pem'
    $sha = [Security.Cryptography.SHA256]::Create()
    try { $certificateHash = [Convert]::ToBase64String($sha.ComputeHash([IO.File]::ReadAllBytes($packageCa))) }
    finally { $sha.Dispose() }
    if ($state -and ($state.baseUrl -cne $baseUrl -or $state.certificateHash -cne $certificateHash)) {
        throw '当前用户已配置另一台 Forge 网关或另一份证书。请先恢复原设置，再应用新配置包。'
    }
    if ($provider -and $provider -cne 'openai') {
        throw '当前 Codex 使用自定义模型提供方。请先在 Codex 切回默认 OpenAI 提供方。'
    }
    $overrides = @($settings.layers | Where-Object {
        $_.name.type -ne 'user' -or $_.name.profile
    } | ForEach-Object { $_.config.openai_base_url })
    $overrides += @($env:OPENAI_BASE_URL, $env:CODEX_APP_SERVER_OPENAI_BASE_URL)
    if ($useFile) {
        foreach ($name in 'OPENAI_BASE_URL', 'CODEX_APP_SERVER_OPENAI_BASE_URL') {
            foreach ($scope in 'User', 'Machine') {
                $overrides += [Environment]::GetEnvironmentVariable($name, $scope)
            }
        }
    }
    if (@($overrides | Where-Object { $_ -and $_ -cne $baseUrl }).Count) {
        throw '发现其他 Codex 网关地址覆盖项，请先恢复默认地址。'
    }
    if (!$state -and (($currentUrl -and $currentUrl -cne $baseUrl) -or
        (@($currentCa, $env:CODEX_CA_CERTIFICATE, $env:SSL_CERT_FILE) | Where-Object { $_ -and $_ -ine $installedCa }))) {
        throw '发现已有的 Codex 网关或 CA 配置，请先核对现有设置。'
    }

    $curl = Join-Path $env:SystemRoot 'System32\curl.exe'
    # The private Forge CA has no revocation endpoint. The CA and host are still verified.
    $curlArgs = @('--silent', '--show-error', '--head', '--noproxy', '*', '--connect-timeout', '4',
        '--max-time', '8', '--ssl-revoke-best-effort', '--cacert', $packageCa,
        '--output', 'NUL', '--write-out', '%{http_code}', "$baseUrl/models")
    $status = & $curl @curlArgs
    if ($LASTEXITCODE -ne 0 -or $status -ne '401') {
        throw "无法通过 HTTPS 验证 $baseUrl。请确认 Forge 正在共享，且现在位于同一局域网。"
    }

    if (!$state) {
        $state = @{
            baseUrl = $baseUrl; certificateHash = $certificateHash
            previousUrl = $currentUrl; previousCa = $currentCa
        }
        if ($useFile) {
            $state.fileConfig = $true
            $state.configExisted = $configExisted
        }
        $pending = Join-Path $stateDir 'settings.pending.json'
        [IO.File]::WriteAllText($pending, ($state | ConvertTo-Json), $utf8)
        [IO.File]::Move($pending, $statePath)
        $state = Get-Content -LiteralPath $statePath -Raw -Encoding UTF8 | ConvertFrom-Json
    }
    Copy-Item -LiteralPath $packageCa -Destination $installedCa -Force
    try {
        [Environment]::SetEnvironmentVariable($caVariable, $installedCa, $userScope)
        if ($currentUrl -cne $baseUrl) {
            if ($useFile) { Set-FileGatewayAddress $baseUrl }
            else { Set-GatewayAddress $baseUrl $userLayer }
        }
    } catch {
        [Environment]::SetEnvironmentVariable($caVariable, $state.previousCa, $userScope)
        throw
    }
    Write-Host "已配置 Forge 网关 $baseUrl。"
    Write-Host '照常打开原版 Codex，选择 API Key 登录并粘贴管理员发给你的个人 Key。'
} catch {
    Write-Host $_.Exception.Message -ForegroundColor Red
    exit 1
} finally {
    if ($codex) {
        if (!$codex.HasExited) {
            $codex.StandardInput.Close()
            if (!$codex.WaitForExit(2500)) { $codex.Kill(); $codex.WaitForExit() }
        }
        $codex.Dispose()
    }
    if ($lock) { $lock.Dispose() }
}
