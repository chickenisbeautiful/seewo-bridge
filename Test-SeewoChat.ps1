[CmdletBinding()]
param(
    [string]$StorageDirectory,

    [string]$AppId = 'wx8fdf1039b3280099',
    [string]$ChildUid,
    [string]$SchoolUid,
    [string]$ClassUid,
    [ValidateRange(1, 100)]
    [int]$PageSize = 20,
    [switch]$ShowContent,
    [string]$SendText,
    [ValidatePattern('^(?:[1-9]|1[0-9]|2[0-4])$')]
    [string]$EmojiId,
    [string]$ImagePath,
    [switch]$SendImage,
    [switch]$SendGreetingCard,
    [string]$CardText,
    [switch]$AllowSend
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = New-Object Text.UTF8Encoding($false)
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12

. (Join-Path $PSScriptRoot 'tools\WxaStorage.ps1')

if (-not $StorageDirectory) {
    $searchPath = Join-Path $env:APPDATA "Tencent\xwechat\radium\users\*\applet\local\$AppId\usrmmkvstorage0"
    $matches = @(Get-ChildItem -Path $searchPath -Directory -ErrorAction SilentlyContinue)
    if ($matches.Count -eq 0) { throw 'Seewo storage was not found. Open and sign in to the mini-program first.' }
    if ($matches.Count -gt 1) { throw 'Multiple WeChat accounts contain this mini-program; specify -StorageDirectory.' }
    $StorageDirectory = $matches[0].FullName
}

function Get-SeewoCookieHeader {
    param(
        [Parameter(Mandatory = $true)]$Storage,
        [Parameter(Mandatory = $true)][string]$Token
    )

    $cookies = @()
    if ($Storage.Data.Contains('PAGE_COOKIE') -and $Storage.Data['PAGE_COOKIE']) {
        # PS 5.1 ConvertFrom-Json rejects the mini-program's WAF entry with an
        # empty domain name; JavaScriptSerializer keeps it as a dictionary key.
        Add-Type -AssemblyName System.Web.Extensions
        $serializer = New-Object System.Web.Script.Serialization.JavaScriptSerializer
        $cookieMap = $serializer.DeserializeObject([string]$Storage.Data['PAGE_COOKIE'])
        $now = [DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds()
        foreach ($domainName in $cookieMap.Keys) {
            if ($domainName -ne 'm-campus.seewo.com') { continue }
            foreach ($pathName in $cookieMap[$domainName].Keys) {
                if ($pathName -ne '/' -and '/class/apis.json'.IndexOf($pathName) -ne 0) { continue }
                foreach ($cookieName in $cookieMap[$domainName][$pathName].Keys) {
                    $entry = $cookieMap[$domainName][$pathName][$cookieName]
                    if ($null -ne $entry['expires'] -and [int64]$entry['expires'] -le $now) { continue }
                    if ($null -ne $entry['maxAge'] -and [int64]$entry['createTime'] + [int64]$entry['maxAge'] -le $now) { continue }
                    $cookies += [pscustomobject]@{ key = $cookieName; value = [string]$entry['value']; createTime = [int64]$entry['createTime'] }
                }
            }
        }
    }
    if (-not ($cookies | Where-Object { $_.key -eq 'x-auth-token' })) {
        $cookies += [pscustomobject]@{ key = 'x-auth-token'; value = $Token; createTime = 0 }
    }
    return (($cookies | Sort-Object createTime | ForEach-Object { "$($_.key)=$($_.value)" }) -join '; ')
}

function Invoke-SeewoAction {
    param(
        [Parameter(Mandatory = $true)][string]$Action,
        [Parameter(Mandatory = $true)][hashtable]$Params,
        [Parameter(Mandatory = $true)][string]$CookieHeader
    )

    $uri = 'https://m-campus.seewo.com/class/apis.json?action=' + [Uri]::EscapeDataString($Action)
    $body = @{ action = $Action; params = $Params } | ConvertTo-Json -Depth 12 -Compress
    $session = New-Object Microsoft.PowerShell.Commands.WebRequestSession
    foreach ($part in ($CookieHeader -split ';')) {
        $pair = $part.Trim() -split '=', 2
        if ($pair.Count -ne 2 -or -not $pair[0]) { continue }
        $cookie = New-Object Net.Cookie($pair[0], $pair[1], '/')
        $session.Cookies.Add([Uri]$uri, $cookie)
    }
    try {
        $response = Invoke-WebRequest -UseBasicParsing -Uri $uri -Method Post -WebSession $session -ContentType 'application/json; charset=utf-8' -Body ([Text.Encoding]::UTF8.GetBytes($body)) -TimeoutSec 30
    }
    catch [Net.WebException] {
        $webResponse = $_.Exception.Response
        if ($null -eq $webResponse) { throw }
        $reader = New-Object IO.StreamReader($webResponse.GetResponseStream(), [Text.Encoding]::UTF8)
        $errorBody = $reader.ReadToEnd()
        $reader.Dispose()
        throw "Seewo HTTP error $([int]$webResponse.StatusCode): $errorBody"
    }
    $response.RawContentStream.Position = 0
    $responseReader = New-Object IO.StreamReader($response.RawContentStream, [Text.Encoding]::UTF8, $true)
    $responseText = $responseReader.ReadToEnd()
    $responseReader.Dispose()
    $payload = $responseText | ConvertFrom-Json
    if ($null -ne $payload.PSObject.Properties['data'] -and $payload.data -is [string] -and $payload.data.StartsWith('scData:')) {
        $encoded = $payload.data.Substring(7)
        $decoded = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($encoded))
        $payload.data = $decoded | ConvertFrom-Json
    }
    $failed = ($null -ne $payload.PSObject.Properties['code'] -and $payload.code -and $payload.code -ne '000000') -or ($null -ne $payload.PSObject.Properties['statusCode'] -and $payload.statusCode -ne 200)
    if ($failed) {
        throw "Seewo API rejected the request: HTTP $($response.StatusCode), statusCode=$($payload.statusCode), code=$($payload.code), message=$($payload.message)"
    }
    return [pscustomobject]@{ HttpStatus = $response.StatusCode; Payload = $payload }
}

function Invoke-SeewoImageUpload {
    param(
        [Parameter(Mandatory = $true)][string]$CookieHeader,
        [Parameter(Mandatory = $true)][string]$Path,
        [Parameter(Mandatory = $true)][string]$ClientId
    )

    $file = Get-Item -LiteralPath $Path
    if ($file.Length -gt 20MB) { throw 'Image cannot exceed 20 MB.' }
    $extension = $file.Extension.ToLowerInvariant()
    if ($extension -notin @('.png', '.jpg', '.jpeg')) { throw 'Only PNG and JPEG images are supported.' }

    $ipResponse = Invoke-WebRequest -UseBasicParsing -Uri 'https://m-campus.seewo.com/class/getIp' -TimeoutSec 30
    $ipResponse.RawContentStream.Position = 0
    $ipReader = New-Object IO.StreamReader($ipResponse.RawContentStream, [Text.Encoding]::UTF8, $true)
    $ipText = $ipReader.ReadToEnd()
    $ipReader.Dispose()
    $ipPayload = $ipText | ConvertFrom-Json
    $clientIp = [string]$ipPayload.data
    if (-not $clientIp) { throw 'Unable to obtain the client IP for upload.' }

    $policy = Invoke-SeewoAction -Action 'POST_FILE_V1_FILE_UPLOADPOLICY' -CookieHeader $CookieHeader -Params @{
        clientId = $ClientId
        clientIp = $clientIp
        requestId = [Guid]::NewGuid().ToString('N')
        isQuickPolicy = $false
    }
    $policyData = $policy.Payload.data.policyResult
    if ($null -eq $policyData -or -not $policyData.uploadUrl -or $null -eq $policyData.formFields) {
        throw 'The upload policy response is incomplete.'
    }

    $boundary = '----SeewoBridge' + [Guid]::NewGuid().ToString('N')
    $bodyStream = New-Object IO.MemoryStream
    try {
        foreach ($field in @($policyData.formFields)) {
            $name = if ($null -ne $field.PSObject.Properties['name']) { [string]$field.name } else { [string]$field.key }
            $header = "--$boundary`r`nContent-Disposition: form-data; name=`"$name`"`r`n`r`n"
            $headerBytes = [Text.Encoding]::UTF8.GetBytes($header)
            $bodyStream.Write($headerBytes, 0, $headerBytes.Length)
            $valueBytes = [Text.Encoding]::UTF8.GetBytes([string]$field.value)
            $bodyStream.Write($valueBytes, 0, $valueBytes.Length)
            $lineBreak = [Text.Encoding]::ASCII.GetBytes("`r`n")
            $bodyStream.Write($lineBreak, 0, $lineBreak.Length)
        }

        $mimeType = if ($extension -eq '.png') { 'image/png' } else { 'image/jpeg' }
        $fileHeader = "--$boundary`r`nContent-Disposition: form-data; name=`"file`"; filename=`"$($file.Name)`"`r`nContent-Type: $mimeType`r`n`r`n"
        $fileHeaderBytes = [Text.Encoding]::UTF8.GetBytes($fileHeader)
        $bodyStream.Write($fileHeaderBytes, 0, $fileHeaderBytes.Length)
        $fileBytes = [IO.File]::ReadAllBytes($file.FullName)
        $bodyStream.Write($fileBytes, 0, $fileBytes.Length)
        $footerBytes = [Text.Encoding]::ASCII.GetBytes("`r`n--$boundary--`r`n")
        $bodyStream.Write($footerBytes, 0, $footerBytes.Length)
        $bodyBytes = $bodyStream.ToArray()

        try {
            $uploadResponse = Invoke-WebRequest -UseBasicParsing -Uri ([string]$policyData.uploadUrl) -Method Post -ContentType "multipart/form-data; boundary=$boundary" -Body $bodyBytes -TimeoutSec 60
        }
        catch [Net.WebException] {
            $webResponse = $_.Exception.Response
            if ($null -eq $webResponse) { throw }
            $reader = New-Object IO.StreamReader($webResponse.GetResponseStream(), [Text.Encoding]::UTF8)
            $errorBody = $reader.ReadToEnd()
            $reader.Dispose()
            throw "Image upload HTTP error $([int]$webResponse.StatusCode): $errorBody"
        }
        $uploadResponse.RawContentStream.Position = 0
        $uploadReader = New-Object IO.StreamReader($uploadResponse.RawContentStream, [Text.Encoding]::UTF8, $true)
        $uploadText = $uploadReader.ReadToEnd()
        $uploadReader.Dispose()
        $uploadPayload = $uploadText | ConvertFrom-Json
        if ($null -eq $uploadPayload.data -or -not $uploadPayload.data.downloadUrl -or -not $uploadPayload.data.fileKey) {
            throw "Image upload returned an incomplete response: $uploadText"
        }
        return [pscustomobject]@{
            DownloadUrl = [string]$uploadPayload.data.downloadUrl
            FileKey = [string]$uploadPayload.data.fileKey
            AppId = 32475
            HttpStatus = [int]$uploadResponse.StatusCode
        }
    }
    finally {
        $bodyStream.Dispose()
    }
}

$storage = Read-WxaStorage -StorageDirectory $StorageDirectory -AppId $AppId
if (-not $storage.Data.Contains('AppUserInfo')) { throw 'AppUserInfo was not found. Open and sign in to the mini-program first.' }
$userInfo = $storage.Data['AppUserInfo'] | ConvertFrom-Json
$token = [string]$userInfo.token
$parentUid = [string]$userInfo.seewoUser.uid
if (-not $ChildUid -and $storage.Data.Contains('optionUID')) { $ChildUid = [string]$storage.Data['optionUID'] }
if (-not $token -or -not $parentUid -or -not $ChildUid) { throw 'Token, parent UID, or selected child UID is missing.' }

$action = 'GET_KIDNOTE_V1_BYPARENTUID_BYCHILDUID_NOTES'
$cookieHeader = Get-SeewoCookieHeader -Storage $storage -Token $token
$result = Invoke-SeewoAction -Action $action -CookieHeader $cookieHeader -Params @{
    start = 1
    pageSize = $PageSize
    parentUid = $parentUid
    childUid = $ChildUid
}

$apiCode = $null
$apiStatusCode = $null
if ($null -ne $result.Payload.PSObject.Properties['code']) { $apiCode = $result.Payload.code }
if ($null -ne $result.Payload.PSObject.Properties['statusCode']) { $apiStatusCode = $result.Payload.statusCode }
$data = $result.Payload.data
$totalCount = $null
if ($null -ne $data -and $null -ne $data.PSObject.Properties['totalCount']) { $totalCount = $data.totalCount }
$items = @()
if ($null -ne $data -and $null -ne $data.PSObject.Properties['result']) { $items = @($data.result) }
$summary = @()
foreach ($item in $items) {
    $content = ''
    if ($null -ne $item.PSObject.Properties['content']) { $content = [string]$item.content }
    $row = [ordered]@{
        Type = $item.type
        SendTime = $item.sendTime
        IsOwn = ([string]$item.senderUid -eq $parentUid)
        ContentLength = $content.Length
        HasResource = ($null -ne $item.PSObject.Properties['resUrl'] -and -not [string]::IsNullOrWhiteSpace([string]$item.resUrl))
        HasCardConfig = ($null -ne $item.PSObject.Properties['resConfig'] -and -not [string]::IsNullOrWhiteSpace([string]$item.resConfig))
    }
    if ($ShowContent) {
        $row['Content'] = $content
        if ($row.HasResource) {
            $row['ResourceUrl'] = [string]$item.resUrl
            $row['ResourceFileKey'] = [string]$item.resFileKey
        }
        if ($item.type -eq 6 -and $row.HasCardConfig) {
            try {
                $card = [string]$item.resConfig | ConvertFrom-Json
                $cardItems = $card.content
                if ($cardItems -is [string]) { $cardItems = $cardItems | ConvertFrom-Json }
                $body = @($cardItems | Where-Object { $_.type -eq 2 } | Select-Object -First 1)
                if ($body.Count -gt 0) { $row['CardText'] = [string]$body[0].text }
            }
            catch { $row['CardText'] = $null }
        }
    }
    $summary += [pscustomobject]$row
}

function Send-SeewoOperation {
    param(
        [Parameter(Mandatory = $true)][hashtable]$BaseParams,
        [Parameter(Mandatory = $true)][hashtable]$SpecificParams,
        [Parameter(Mandatory = $true)][string]$CookieHeader
    )

    $params = @{}
    foreach ($entry in $BaseParams.GetEnumerator()) { $params[$entry.Key] = $entry.Value }
    foreach ($entry in $SpecificParams.GetEnumerator()) { $params[$entry.Key] = $entry.Value }
    return Invoke-SeewoAction -Action 'POST_KIDNOTE_V1_NOTE' -CookieHeader $CookieHeader -Params $params
}

$sendRequested = $PSBoundParameters.ContainsKey('SendText') -or $EmojiId -or $SendImage -or $SendGreetingCard
if ($sendRequested -and -not $AllowSend) { throw 'All send operations require -AllowSend.' }
$operations = @()
$lastSendResult = $null

if ($sendRequested) {
    $context = $items | Where-Object {
        $null -ne $_.PSObject.Properties['schoolUid'] -and $_.schoolUid -and
        $null -ne $_.PSObject.Properties['classUid'] -and $_.classUid
    } | Select-Object -First 1
    if (-not $SchoolUid -and $null -ne $context) { $SchoolUid = [string]$context.schoolUid }
    if (-not $ClassUid -and $null -ne $context) { $ClassUid = [string]$context.classUid }
    if (-not $SchoolUid) { $SchoolUid = [string]$userInfo.seewoUser.unitId }
    if (-not $SchoolUid -or -not $ClassUid) { throw 'SchoolUid or ClassUid is missing; provide them explicitly.' }

    $baseMessageParams = @{
        senderUid = $parentUid
        receiverUid = $ChildUid
        senderType = 'parent'
        schoolUid = $SchoolUid
        classUid = $ClassUid
    }

    if ($PSBoundParameters.ContainsKey('SendText')) {
        if ([string]::IsNullOrWhiteSpace($SendText)) { throw 'SendText cannot be empty.' }
        if ($SendText.Length -gt 200) { throw 'SendText cannot exceed 200 characters.' }
        $lastSendResult = Send-SeewoOperation -BaseParams $baseMessageParams -CookieHeader $cookieHeader -SpecificParams @{ type = 1; content = $SendText }
        $operations += [pscustomobject]@{ Kind = 'text'; Accepted = $true; HttpStatus = $lastSendResult.HttpStatus }
    }

    if ($EmojiId) {
        $lastSendResult = Send-SeewoOperation -BaseParams $baseMessageParams -CookieHeader $cookieHeader -SpecificParams @{ type = 5; content = $EmojiId }
        $operations += [pscustomobject]@{ Kind = 'emoji'; EmojiId = $EmojiId; Accepted = $true; HttpStatus = $lastSendResult.HttpStatus }
    }

    if ($SendImage -or $SendGreetingCard) {
        if (-not $ImagePath) { throw 'Image and greeting-card operations require -ImagePath.' }
        $uploaded = Invoke-SeewoImageUpload -CookieHeader $cookieHeader -Path $ImagePath -ClientId $parentUid
        $resourceParams = @{
            resUrl = $uploaded.DownloadUrl
            resFileKey = $uploaded.FileKey
            appId = $uploaded.AppId
        }

        if ($SendImage) {
            $specific = @{ type = 4 }
            foreach ($entry in $resourceParams.GetEnumerator()) { $specific[$entry.Key] = $entry.Value }
            $lastSendResult = Send-SeewoOperation -BaseParams $baseMessageParams -CookieHeader $cookieHeader -SpecificParams $specific
            $operations += [pscustomobject]@{ Kind = 'image'; Accepted = $true; HttpStatus = $lastSendResult.HttpStatus; UploadHttpStatus = $uploaded.HttpStatus }
        }

        if ($SendGreetingCard) {
            if (-not $CardText) { $CardText = $SendText }
            if ([string]::IsNullOrWhiteSpace($CardText)) { throw 'Greeting-card operations require -CardText or -SendText.' }
            $cardContent = @(
                @{
                    type = 2
                    text = $CardText
                    xp = 8
                    yp = 38
                    w = 84
                    h = 100
                    lineHeight = 40
                    fontSize = 28
                    fontColor = '#19191a'
                }
            )
            $cardConfig = ConvertTo-Json -InputObject @{
                bgUrl = $uploaded.DownloadUrl
                width = 960
                height = 540
                templateId = ''
                content = (ConvertTo-Json -InputObject $cardContent -Depth 8 -Compress)
            } -Depth 10 -Compress
            $specific = @{ type = 6; tips = $CardText; resConfig = $cardConfig }
            foreach ($entry in $resourceParams.GetEnumerator()) { $specific[$entry.Key] = $entry.Value }
            $lastSendResult = Send-SeewoOperation -BaseParams $baseMessageParams -CookieHeader $cookieHeader -SpecificParams $specific
            $operations += [pscustomobject]@{ Kind = 'greetingCard'; Accepted = $true; HttpStatus = $lastSendResult.HttpStatus; UploadHttpStatus = $uploaded.HttpStatus }
        }
    }
}

[pscustomobject]@{
    Success = $true
    Mode = if ($operations.Count -gt 0) { 'read-and-send' } else { 'read-only' }
    Action = $action
    HttpStatus = $result.HttpStatus
    ApiStatusCode = $apiStatusCode
    ApiCode = $apiCode
    TotalCount = $totalCount
    ReturnedCount = $items.Count
    MessageProperties = if ($items.Count -gt 0) { @($items[0].PSObject.Properties.Name) } else { @() }
    Messages = $summary
    SendAccepted = ($operations.Count -gt 0)
    SendHttpStatus = if ($null -ne $lastSendResult) { $lastSendResult.HttpStatus } else { $null }
    Operations = $operations
} | ConvertTo-Json -Depth 10
