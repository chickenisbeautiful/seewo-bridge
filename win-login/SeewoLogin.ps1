#requires -Version 5.1
<#
.SYNOPSIS
  希沃亲情留言桥接服务（seewo-bridge）的 Windows 登录器。

.DESCRIPTION
  它从本机微信里「希沃云班」小程序的加密存储中只读提取当前登录会话（token、家长/孩子标识、
  未过期的 Cookie），推送给局域网内的 seewo-bridge 服务端；之后持续监听存储变化并自动重新同步。
  服务端报告登录态失效时提醒你打开小程序换证——换证本身仍需在微信里完成，登录器不会、也不能代替登录。

  不会修改微信文件，不会把 token 写入磁盘或日志。

.PARAMETER Configure
  保存服务端地址和访问密钥（密钥用 DPAPI 加密，仅当前 Windows 用户可解密），并测试连接。
.PARAMETER ServerUrl
  服务端地址，例如 http://127.0.0.1:8787 或 http://192.168.1.100:8787。
.PARAMETER AccessKey
  与服务端 ACCESS_KEY 相同的访问密钥；省略时会安全提示输入。
.PARAMETER Unconfigure
  删除保存的配置。
.PARAMETER Once
  只同步一次并退出。退出码：0 = 会话正常，2 = 需要重新登录，1 = 失败。
.PARAMETER Status
  打印服务端当前状态后退出。
.PARAMETER NoTray
  不显示托盘图标，只在控制台窗口里运行（默认显示托盘图标）。
.PARAMETER StorageDirectory
  小程序 MMKV 存储目录；省略时在 %APPDATA%\Tencent\xwechat\radium 下自动定位。
.PARAMETER AppId
  小程序 AppId（默认 wx8fdf1039b3280099）。
.PARAMETER ChildUid
  覆盖小程序里当前选中的孩子。
.PARAMETER SchoolUid, ClassUid
  显式指定发送留言所需的学校/班级标识；省略时由服务端从历史留言推断。
.PARAMETER HeartbeatSec
  即使会话没变，也至少每隔多少秒向服务端报一次到（默认 300 秒）。
.PARAMETER PollSec
  每隔多少秒读取一次服务端状态（默认 20 秒）。

.EXAMPLE
  powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\SeewoLogin.ps1 -Configure -ServerUrl http://127.0.0.1:8787

.EXAMPLE
  powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\SeewoLogin.ps1
#>
[CmdletBinding(DefaultParameterSetName = 'Watch')]
param(
    [Parameter(ParameterSetName = 'Once')][switch]$Once,
    [Parameter(ParameterSetName = 'Status')][switch]$Status,
    [Parameter(ParameterSetName = 'Configure', Mandatory = $true)][switch]$Configure,
    [Parameter(ParameterSetName = 'Configure', Mandatory = $true)][string]$ServerUrl,
    [Parameter(ParameterSetName = 'Configure')][string]$AccessKey,
    [Parameter(ParameterSetName = 'Unconfigure', Mandatory = $true)][switch]$Unconfigure,
    [Parameter(ParameterSetName = 'Watch')][switch]$NoTray,

    [string]$StorageDirectory,
    [string]$AppId = 'wx8fdf1039b3280099',
    [string]$ChildUid,
    [string]$SchoolUid,
    [string]$ClassUid,
    [ValidateRange(30, 86400)][int]$HeartbeatSec = 300,
    [ValidateRange(5, 3600)][int]$PollSec = 20,
    [string]$ConfigPath
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
if ([Console]::IsOutputRedirected) { [Console]::OutputEncoding = New-Object Text.UTF8Encoding($false) }

$script:Version = '1.0.0'
$script:RetrySec = 30
$script:CookieDomain = 'm-campus.seewo.com'
$script:LogLines = New-Object System.Collections.ArrayList
if (-not $ConfigPath) { $ConfigPath = Join-Path $env:LOCALAPPDATA 'SeewoBridge\login-tool.json' }

# ------------------------------------------------------------------ helpers
function Get-Field($InputObject, [string]$Name) {
    # Strict-mode-safe property access: returns $null when the property is absent.
    if ($null -eq $InputObject) { return $null }
    # Cookie JSON is parsed into dictionaries (see Get-LocalSession), whose keys
    # are not exposed as PSObject properties in Windows PowerShell 5.1.
    if ($InputObject -is [System.Collections.IDictionary]) {
        foreach ($key in $InputObject.Keys) { if ($key -eq $Name) { return $InputObject[$key] } }
        return $null
    }
    $property = $InputObject.PSObject.Properties[$Name]
    if ($null -ne $property) { return $property.Value }
    return $null
}

function Write-Log {
    param([string]$Message, [ValidateSet('INFO', 'WARN', 'ERROR', 'OK')][string]$Level = 'INFO')
    $line = '[{0:HH:mm:ss}] {1}' -f (Get-Date), $Message
    [void]$script:LogLines.Add($line)
    if ($script:LogLines.Count -gt 40) { $script:LogLines.RemoveAt(0) }
    $color = switch ($Level) { 'WARN' { 'Yellow' } 'ERROR' { 'Red' } 'OK' { 'Green' } default { 'Gray' } }
    Write-Host $line -ForegroundColor $color
}

function Format-Time($Milliseconds) {
    if ($null -eq $Milliseconds) { return '—' }
    return [DateTimeOffset]::FromUnixTimeMilliseconds([int64]$Milliseconds).ToLocalTime().ToString('yyyy-MM-dd HH:mm:ss')
}

function Show-Status($Status) {
    $state = Get-Field $Status 'state'
    if ($null -eq $Status) {
        Write-Host '服务端状态：无法连接' -ForegroundColor Red
        return
    }
    $label = Get-StateLabel $state
    $server = Get-Field (Get-Field $Status 'lastError') 'message'
    Write-Host ('服务端状态     ：{0}（{1}）' -f $label, $state)
    Write-Host ('孩子 UID       ：{0}' -f (Get-Field $Status 'childUid'))
    Write-Host ('最近同步       ：{0}' -f (Format-Time (Get-Field $Status 'syncedAt')))
    Write-Host ('最近成功检查   ：{0}' -f (Format-Time (Get-Field $Status 'lastOkAt')))
    Write-Host ('下次检查       ：{0}' -f (Format-Time (Get-Field $Status 'nextProbeAt')))
    Write-Host ('本地 Cookie 过期：{0}' -f (Format-Time (Get-Field $Status 'localCookieExpiresAt')))
    if ($server) { Write-Host ('最近一次错误   ：{0}' -f $server) -ForegroundColor Yellow }
    Write-Host ('服务端允许发送 ：{0}' -f $(if (Get-Field $Status 'allowSend') { '是' } else { '否' }))
    if ($state -eq 'needs_relogin') { Write-Host '请在微信里打开「希沃云班」小程序完成换证，登录器会自动同步新会话。' -ForegroundColor Yellow }
}

function Get-StateLabel([string]$State) {
    switch ($State) {
        'ok' { return '会话正常' }
        'needs_relogin' { return '需要重新登录' }
        'error' { return '请求出错（会自动重试）' }
        'no_session' { return '服务端还没有会话' }
        'starting' { return '正在验证会话' }
        'offline' { return '无法连接服务端' }
        default { return $State }
    }
}

# ------------------------------------------------------------------ configuration
function Save-LoginConfig([string]$Url, [string]$Key) {
    Add-Type -AssemblyName System.Security
    $protected = [Security.Cryptography.ProtectedData]::Protect([Text.Encoding]::UTF8.GetBytes($Key), $null, [Security.Cryptography.DataProtectionScope]::CurrentUser)
    $config = [ordered]@{ serverUrl = $Url.TrimEnd('/'); accessKeyProtected = [Convert]::ToBase64String($protected) }
    $directory = Split-Path -Parent $ConfigPath
    [void](New-Item -ItemType Directory -Force -Path $directory)
    [IO.File]::WriteAllText($ConfigPath, ($config | ConvertTo-Json), (New-Object Text.UTF8Encoding($false)))
}

function Read-LoginConfig {
    if (-not (Test-Path -LiteralPath $ConfigPath)) { throw '尚未配置服务端。请先运行：SeewoLogin.ps1 -Configure -ServerUrl <服务端地址> -AccessKey <访问密钥>' }
    $config = [IO.File]::ReadAllText($ConfigPath) | ConvertFrom-Json
    $url = Get-Field $config 'serverUrl'
    $protected = Get-Field $config 'accessKeyProtected'
    if (-not $url -or -not $protected) { throw "配置文件不完整：$ConfigPath。请重新运行 -Configure。" }
    Add-Type -AssemblyName System.Security
    try { $plain = [Security.Cryptography.ProtectedData]::Unprotect([Convert]::FromBase64String($protected), $null, [Security.Cryptography.DataProtectionScope]::CurrentUser) }
    catch { throw "无法解密保存的访问密钥（可能是由另一个 Windows 账户保存的）：$ConfigPath。请重新运行 -Configure。" }
    return [pscustomobject]@{ ServerUrl = ([string]$url).TrimEnd('/'); AccessKey = [Text.Encoding]::UTF8.GetString($plain) }
}

# ------------------------------------------------------------------ HTTP
function Invoke-Bridge {
    param(
        [ValidateSet('GET', 'POST', 'DELETE')][string]$Method,
        [Parameter(Mandatory = $true)][string]$Path,
        $Body,
        [Parameter(Mandatory = $true)]$Config,
        [int]$TimeoutSec = 15
    )
    $url = $Config.ServerUrl + $Path
    $request = [Net.HttpWebRequest]::Create($url)
    $request.Method = $Method
    $request.Timeout = $TimeoutSec * 1000
    $request.ReadWriteTimeout = $TimeoutSec * 1000
    $request.Proxy = $null                 # the bridge is on this machine or the LAN: never go through a system proxy
    $request.AllowAutoRedirect = $false
    $request.ServicePoint.Expect100Continue = $false
    $request.UserAgent = "win-login/$script:Version"
    $request.Headers.Add('Authorization', 'Bearer ' + $Config.AccessKey)
    if ($null -ne $Body) {
        $bytes = [Text.Encoding]::UTF8.GetBytes(($Body | ConvertTo-Json -Depth 8 -Compress))
        $request.ContentType = 'application/json; charset=utf-8'
    }
    else { $bytes = [byte[]]@() }
    $request.ContentLength = $bytes.Length
    if ($bytes.Length -gt 0) {
        $stream = $request.GetRequestStream()
        try { $stream.Write($bytes, 0, $bytes.Length) } finally { $stream.Dispose() }
    }
    $response = $null
    try { $response = $request.GetResponse() }
    catch [Net.WebException] {
        if ($null -eq $_.Exception.Response) { throw "无法连接服务端 $url（服务端没启动，或地址/端口不对）" }
        $response = $_.Exception.Response
    }
    try {
        $reader = New-Object IO.StreamReader($response.GetResponseStream(), [Text.Encoding]::UTF8)
        $text = $reader.ReadToEnd()
        $reader.Dispose()
        $status = [int]$response.StatusCode
    }
    finally { $response.Dispose() }
    $json = $null
    try { $json = $text | ConvertFrom-Json } catch { $json = $null }
    if ($status -lt 200 -or $status -ge 300) {
        if ($status -eq 401) { throw '访问密钥不正确（服务端返回 401），请用 -Configure 重新配置' }
        $detail = Get-Field (Get-Field $json 'error') 'message'
        if (-not $detail) { $detail = $text }
        throw "服务端返回 HTTP $status：$detail"
    }
    return $json
}

# ------------------------------------------------------------------ local session
function Find-StorageDirectory {
    $searchPath = Join-Path $env:APPDATA "Tencent\xwechat\radium\users\*\applet\local\$AppId\usrmmkvstorage0"
    $found = @(Get-ChildItem -Path $searchPath -Directory -ErrorAction SilentlyContinue)
    if ($found.Count -eq 0) { throw '未找到希沃云班小程序的本地存储。请先在微信里打开「希沃云班」小程序并登录。' }
    if ($found.Count -gt 1) { throw '多个微信账号都有这个小程序的存储，请用 -StorageDirectory 指定其中一个。' }
    return $found[0].FullName
}

function Get-Fingerprint($Payload) {
    $material = [ordered]@{}
    foreach ($name in $Payload.Keys) { if ($name -ne 'syncedAtMs') { $material[$name] = $Payload[$name] } }
    $json = $material | ConvertTo-Json -Depth 8 -Compress
    $sha = [Security.Cryptography.SHA256]::Create()
    try { return ([BitConverter]::ToString($sha.ComputeHash([Text.Encoding]::UTF8.GetBytes($json)))).Replace('-', '').ToLowerInvariant() }
    finally { $sha.Dispose() }
}

function Get-LocalSession {
    # Same selection rules as Test-SeewoChat.ps1: the Seewo domain, path "/" or a prefix of /class/apis.json, not expired.
    $storage = Read-WxaStorage -StorageDirectory $StorageDirectory -AppId $AppId
    if (-not $storage.Data.Contains('AppUserInfo')) { throw '小程序存储里还没有登录信息。请先在微信里打开「希沃云班」小程序并登录。' }
    $userInfo = $storage.Data['AppUserInfo'] | ConvertFrom-Json
    $seewoUser = Get-Field $userInfo 'seewoUser'
    $token = [string](Get-Field $userInfo 'token')
    $parentUid = [string](Get-Field $seewoUser 'uid')
    $defaultSchoolUid = [string](Get-Field $seewoUser 'unitId')
    $child = $ChildUid
    if (-not $child -and $storage.Data.Contains('optionUID')) { $child = [string]$storage.Data['optionUID'] }
    if (-not $token -or -not $parentUid -or -not $child) { throw '小程序存储里缺少 token、家长 UID 或选中的孩子 UID。请在小程序里重新登录并选中孩子。' }

    $now = [DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds()
    $rows = New-Object System.Collections.ArrayList
    $expiresAt = $null
    $rawCookies = $storage.Data['PAGE_COOKIE']
    if ($storage.Data.Contains('PAGE_COOKIE') -and $rawCookies) {
        # Windows PowerShell 5.1 ConvertFrom-Json turns JSON keys into property
        # names and fails on the mini-program's WAF entry with an empty domain
        # name (""). JavaScriptSerializer returns dictionaries, which allow it.
        try {
            Add-Type -AssemblyName System.Web.Extensions
            $serializer = New-Object System.Web.Script.Serialization.JavaScriptSerializer
            $cookieMap = $serializer.DeserializeObject([string]$rawCookies)
            $domains = Get-Field $cookieMap $script:CookieDomain
            if ($null -ne $domains) {
                foreach ($pathName in $domains.Keys) {
                    if ($pathName -ne '/' -and '/class/apis.json'.IndexOf($pathName) -ne 0) { continue }
                    foreach ($cookieName in $domains[$pathName].Keys) {
                        $entry = $domains[$pathName][$cookieName]
                        # The mini-program's own rule: maxAge wins when present, else the expiry date.
                        $expiring = $null
                        $maxAge = Get-Field $entry 'maxAge'
                        if ($null -ne $maxAge) { $expiring = [int64](Get-Field $entry 'createTime') + [int64]$maxAge }
                        else {
                            $expires = Get-Field $entry 'expires'
                            if ($null -ne $expires) { $expiring = [int64]$expires }
                        }
                        if ($null -ne $expiring -and $expiring -le $now) { continue }
                        if ($cookieName -eq 'x-auth-token') {
                            $expiresAt = $expiring      # the live token is always sent separately; keep the date as a hint
                            continue
                        }
                        [void]$rows.Add([pscustomobject]@{ createTime = [int64](Get-Field $entry 'createTime'); cookie = [ordered]@{ name = [string]$cookieName; value = [string](Get-Field $entry 'value'); expiresAtMs = $expiring } })
                    }
                }
            }
        }
        catch { Write-Log "本地 Cookie 存储解析失败，改用 token 单独登录：$($_.Exception.Message)" 'WARN' }
    }
    $cookies = @($rows | Sort-Object createTime | ForEach-Object { $_.cookie })
    $payload = [ordered]@{
        schema = 1
        token = $token
        parentUid = $parentUid
        childUid = $child
        defaultSchoolUid = $defaultSchoolUid
        schoolUid = $SchoolUid
        classUid = $ClassUid
        cookies = $cookies
        expiresAtMs = $expiresAt
        syncedAtMs = $now
        source = "win-login/$script:Version"
    }
    return [pscustomobject]@{ Payload = $payload; Fingerprint = (Get-Fingerprint $payload); ChildUid = $child; LocalCookieExpired = ($null -ne $expiresAt -and $expiresAt -le $now) }
}

function Get-StorageStamp {
    $main = Get-Item -LiteralPath (Join-Path $StorageDirectory $AppId)
    $crc = Get-Item -LiteralPath (Join-Path $StorageDirectory "$AppId.crc")
    return '{0}|{1}|{2}|{3}' -f $main.Length, $main.LastWriteTimeUtc.Ticks, $crc.Length, $crc.LastWriteTimeUtc.Ticks
}

# ------------------------------------------------------------------ sync + state
function Sync-Session {
    param([switch]$Force)
    $session = Get-LocalSession
    $script:ChildSuffix = $session.ChildUid.Substring([Math]::Max(0, $session.ChildUid.Length - 6))
    if (-not $Force -and $session.Fingerprint -eq $script:LastFingerprint -and (Get-Date) -lt $script:NextSyncAt) { return $null }
    try {
        $response = Invoke-Bridge -Method POST -Path '/api/session' -Body $session.Payload -Config $script:Config
    }
    catch {
        $script:NextSyncAt = (Get-Date).AddSeconds($script:RetrySec)
        throw
    }
    $script:LastFingerprint = $session.Fingerprint
    $script:NextSyncAt = (Get-Date).AddSeconds($HeartbeatSec)
    if ($session.LocalCookieExpired -and $script:WarnedFingerprint -ne $session.Fingerprint) {
        $script:WarnedFingerprint = $session.Fingerprint
        Write-Log '本地 x-auth-token Cookie 已过期；只要 token 仍被接受就能继续，出现「需要重新登录」时再打开小程序换证即可。' 'WARN'
    }
    return $response
}

function Show-ServerState($Status) {
    $state = 'offline'
    $text = '无法连接服务端，正在重试'
    if ($null -ne $Status) {
        $state = [string](Get-Field $Status 'state')
        $text = Get-StateLabel $state
        if ($state -eq 'needs_relogin') { $text += '：请在微信里打开「希沃云班」小程序完成换证，登录器会自动同步' }
    }
    if ($state -ne $script:DisplayedState) {
        $previous = $script:DisplayedState
        $script:DisplayedState = $state
        switch ($state) {
            'ok' { Write-Log "服务端会话正常（孩子 UID …$($script:ChildSuffix)）" 'OK' }
            'needs_relogin' { Write-Log $text 'ERROR' }
            default { Write-Log $text 'WARN' }
        }
        Update-Tray $state $text
        if ($state -eq 'needs_relogin' -and $script:UseTray) {
            Show-Balloon '希沃留言：需要重新登录' '请在微信里打开「希沃云班」小程序完成换证，登录器会自动同步。' 'Error'
            [Console]::Beep(880, 250); [Console]::Beep(880, 250); [Console]::Beep(880, 250)
        }
        elseif ($state -eq 'ok' -and $previous -eq 'needs_relogin' -and $script:UseTray) {
            Show-Balloon '希沃留言：会话已恢复' '新会话已同步，服务端工作正常。' 'Info'
        }
    }
}

# ------------------------------------------------------------------ tray
function Open-Dashboard {
    if (-not $script:Config) { return }
    # "#key=" is a URL fragment: browsers never send it to the server and the page drops it from the address bar.
    Start-Process ($script:Config.ServerUrl + '/#key=' + [Uri]::EscapeDataString($script:Config.AccessKey))
}

function Update-Tray([string]$State, [string]$Text) {
    if (-not $script:UseTray) { return }
    $icon = [System.Drawing.SystemIcons]::Information
    if ($State -eq 'needs_relogin') { $icon = [System.Drawing.SystemIcons]::Error }
    elseif ($State -ne 'ok') { $icon = [System.Drawing.SystemIcons]::Warning }
    $script:TrayIcon.Icon = $icon
    $label = Get-StateLabel $State
    if ($label.Length -gt 56) { $label = $label.Substring(0, 56) }
    $script:TrayIcon.Text = "希沃留言：$label"
}

function Show-Balloon([string]$Title, [string]$Text, [string]$Kind) {
    if (-not $script:UseTray) { return }
    try {
        $script:TrayIcon.BalloonTipTitle = $Title
        $script:TrayIcon.BalloonTipText = $Text
        $script:TrayIcon.BalloonTipIcon = switch ($Kind) {
            'Error' { [System.Windows.Forms.ToolTipIcon]::Error }
            'Warning' { [System.Windows.Forms.ToolTipIcon]::Warning }
            default { [System.Windows.Forms.ToolTipIcon]::Info }
        }
        $script:TrayIcon.ShowBalloonTip(15000)
    }
    catch { Write-Log "气泡通知失败：$($_.Exception.Message)" 'WARN' }
}

function Start-Tray {
    Add-Type -AssemblyName System.Windows.Forms, System.Drawing
    $menu = New-Object System.Windows.Forms.ContextMenuStrip

    $sync = $menu.Items.Add('立即同步会话')
    $sync.add_Click({
        try {
            $response = Sync-Session -Force
            if ($response) { Write-Log '已按请求同步会话' 'OK'; Show-ServerState (Get-Field $response 'Status') }
        }
        catch { Write-Log "同步失败：$($_.Exception.Message)" 'ERROR' }
    })

    $open = $menu.Items.Add('打开面板')
    $open.add_Click({ Open-Dashboard })

    $show = $menu.Items.Add('查看状态')
    $show.add_Click({
        try { $bridgeStatus = Invoke-Bridge -Method GET -Path '/api/status' -Config $script:Config; $text = Get-StateLabel ([string](Get-Field $bridgeStatus 'state')) }
        catch { $text = '无法连接服务端' }
        [void][System.Windows.Forms.MessageBox]::Show("服务端：$text`n地址：$($script:Config.ServerUrl)", '希沃留言登录器')
    })

    $log = $menu.Items.Add('查看最近日志')
    $log.add_Click({ [void][System.Windows.Forms.MessageBox]::Show(($script:LogLines -join "`n"), '希沃留言登录器日志') })

    $exit = $menu.Items.Add('退出')
    $exit.add_Click({ $script:Quit = $true })

    $script:TrayIcon = New-Object System.Windows.Forms.NotifyIcon
    $script:TrayIcon.ContextMenuStrip = $menu
    $script:TrayIcon.Text = '希沃留言：正在启动'
    $script:TrayIcon.Icon = [System.Drawing.SystemIcons]::Information
    $script:TrayIcon.Visible = $true
    $script:TrayIcon.add_MouseClick({ param($sender, $eventArgs) if ($eventArgs.Button -eq [System.Windows.Forms.MouseButtons]::Left) { Open-Dashboard } })
    $script:TrayIcon.add_BalloonTipClicked({ Open-Dashboard })
}

# ------------------------------------------------------------------ entry points
if ($Configure) {
    try {
        if (-not $ServerUrl.StartsWith('http://') -and -not $ServerUrl.StartsWith('https://')) { throw 'ServerUrl 必须以 http:// 或 https:// 开头' }
        if (-not $AccessKey) {
            $secure = Read-Host -AsSecureString '输入服务端访问密钥（ACCESS_KEY）'
            $AccessKey = (New-Object Net.NetworkCredential('', $secure)).Password
        }
        if ($AccessKey.Length -lt 16) { throw '访问密钥至少 16 个字符（与服务端的 ACCESS_KEY 相同）' }
        Save-LoginConfig -Url $ServerUrl -Key $AccessKey
        Write-Host "已保存配置：服务端 $ServerUrl（访问密钥已用 DPAPI 加密，仅当前 Windows 用户可解密）" -ForegroundColor Green
        try {
            # Not $status: PowerShell variable names are case-insensitive and $Status is a switch parameter of this script.
            $bridgeStatus = Invoke-Bridge -Method GET -Path '/api/status' -Config (Read-LoginConfig)
            Show-Status $bridgeStatus
        }
        catch {
            Write-Warning "配置已保存，但现在连不上服务端：$($_.Exception.Message)"
            Write-Verbose $_.ScriptStackTrace
        }
        exit 0
    }
    catch { Write-Error $_.Exception.Message; exit 1 }
}

if ($Unconfigure) {
    if (Test-Path -LiteralPath $ConfigPath) { Remove-Item -LiteralPath $ConfigPath -Force }
    Write-Host '已删除登录器配置。'
    exit 0
}

try {
    $script:Config = Read-LoginConfig
    . (Join-Path $PSScriptRoot '..\tools\WxaStorage.ps1')
    if (-not $StorageDirectory) { $StorageDirectory = Find-StorageDirectory }
    $script:ChildSuffix = ''

    if ($Status) {
        Show-Status (Invoke-Bridge -Method GET -Path '/api/status' -Config $script:Config)
        exit 0
    }

    $script:LastFingerprint = $null
    $script:WarnedFingerprint = $null
    $script:NextSyncAt = [DateTime]::MinValue
    $script:DisplayedState = $null
    $script:Quit = $false
    $script:UseTray = (-not $NoTray) -and (-not $Once)

    if ($Once) {
        $response = Sync-Session -Force
        Show-Status (Get-Field $response 'Status')
        switch ([string](Get-Field (Get-Field $response 'Status') 'state')) {
            'ok' { exit 0 }
            'needs_relogin' { exit 2 }
            default { exit 1 }
        }
    }

    if ($script:UseTray) {
        try { Start-Tray }
        catch {
            Write-Log "托盘图标不可用，改为仅控制台模式：$($_.Exception.Message)" 'WARN'
            $script:UseTray = $false
        }
    }
    $stamp = Get-StorageStamp
    $pendingAt = $null
    $nextStatusAt = [DateTime]::MinValue
    Write-Log ("登录器已启动：服务端 {0}；每 {1} 秒心跳同步，每 {2} 秒读取状态。托盘左键或菜单「打开面板」可打开网页。" -f $script:Config.ServerUrl, $HeartbeatSec, $PollSec) 'OK'
    try {
        while (-not $script:Quit) {
            try {
                $current = Get-StorageStamp
                if ($current -ne $stamp) { $stamp = $current; $pendingAt = Get-Date }   # WeChat rewrites the files; wait for it to settle
                if ($null -ne $pendingAt -and ((Get-Date) - $pendingAt).TotalSeconds -ge 2) {
                    $pendingAt = $null
                    $response = Sync-Session
                    if ($response) { Write-Log '检测到小程序会话变化，已同步。' 'OK'; Show-ServerState (Get-Field $response 'Status') }
                }
                elseif ((Get-Date) -ge $script:NextSyncAt) {
                    $response = Sync-Session
                    if ($response) { Show-ServerState (Get-Field $response 'Status') }
                }
            }
            catch { Write-Log "同步失败：$($_.Exception.Message)" 'WARN'; Show-ServerState $null }

            if ((Get-Date) -ge $nextStatusAt) {
                $nextStatusAt = (Get-Date).AddSeconds($PollSec)
                try { Show-ServerState (Invoke-Bridge -Method GET -Path '/api/status' -Config $script:Config -TimeoutSec 8) }
                catch { Show-ServerState $null }
            }
            if ($script:UseTray) { [System.Windows.Forms.Application]::DoEvents() }
            Start-Sleep -Milliseconds 500
        }
    }
    finally {
        if ($script:UseTray) {
            $script:TrayIcon.Visible = $false
            $script:TrayIcon.Dispose()
        }
        Write-Log '登录器已退出。'
    }
    exit 0
}
catch {
    Write-Error $_.Exception.Message
    exit 1
}
