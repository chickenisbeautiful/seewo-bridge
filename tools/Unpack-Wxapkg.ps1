[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [string]$InputFile,

    [Parameter(Mandatory = $true)]
    [string]$AppId,

    [Parameter(Mandatory = $true)]
    [string]$OutputDirectory
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

function Read-BigEndianUInt32 {
    param(
        [byte[]]$Data,
        [int]$Offset
    )

    return [uint32](
        ([uint32]$Data[$Offset] -shl 24) -bor
        ([uint32]$Data[$Offset + 1] -shl 16) -bor
        ([uint32]$Data[$Offset + 2] -shl 8) -bor
        [uint32]$Data[$Offset + 3]
    )
}

function Unprotect-PcWxapkg {
    param(
        [byte[]]$Data,
        [string]$MiniProgramAppId
    )

    $flag = [Text.Encoding]::ASCII.GetString($Data, 0, 6)
    if ($flag -ne 'V1MMWX') {
        throw '输入文件不是 V1MMWX 格式的 PC 微信小程序包。'
    }
    if ($Data.Length -lt 1030) {
        throw '加密包过小，文件可能不完整。'
    }

    $salt = [Text.Encoding]::ASCII.GetBytes('saltiest')
    $derive = New-Object System.Security.Cryptography.Rfc2898DeriveBytes($MiniProgramAppId, $salt, 1000)
    $key = $derive.GetBytes(32)

    $aes = [System.Security.Cryptography.Aes]::Create()
    $aes.Mode = [System.Security.Cryptography.CipherMode]::CBC
    $aes.Padding = [System.Security.Cryptography.PaddingMode]::None
    $aes.Key = $key
    $aes.IV = [Text.Encoding]::ASCII.GetBytes('the iv: 16 bytes')
    $decryptor = $aes.CreateDecryptor()
    $decryptedHead = $decryptor.TransformFinalBlock($Data, 6, 1024)

    $output = New-Object byte[] ($Data.Length - 6)
    [Array]::Copy($decryptedHead, 0, $output, 0, 1023)

    $xorKey = [byte]0x66
    if ($MiniProgramAppId.Length -ge 2) {
        $xorKey = [byte][char]$MiniProgramAppId[$MiniProgramAppId.Length - 2]
    }

    $remainingLength = $Data.Length - 1030
    for ($index = 0; $index -lt $remainingLength; $index++) {
        $output[1023 + $index] = $Data[1030 + $index] -bxor $xorKey
    }

    $derive.Dispose()
    $decryptor.Dispose()
    $aes.Dispose()
    return $output
}

$sourcePath = (Resolve-Path -LiteralPath $InputFile).Path
$package = [IO.File]::ReadAllBytes($sourcePath)
if ($package.Length -lt 14) {
    throw '输入文件过小，无法识别。'
}

if ($package[0] -ne 0xBE) {
    $package = Unprotect-PcWxapkg -Data $package -MiniProgramAppId $AppId
}

if ($package[0] -ne 0xBE -or $package[13] -ne 0xED) {
    $headerHex = (($package[0..13] | ForEach-Object { ([byte]$_).ToString('X2') }) -join ' ')
    throw "解包后的文件头校验失败，请检查 AppId 是否与小程序包匹配。Header: $headerHex"
}

$fileCount = Read-BigEndianUInt32 -Data $package -Offset 14
if ($fileCount -gt 100000) {
    throw "文件数量异常：$fileCount"
}

$entries = New-Object System.Collections.Generic.List[object]
$cursor = 18
for ($index = 0; $index -lt $fileCount; $index++) {
    if ($cursor + 4 -gt $package.Length) {
        throw '文件索引不完整。'
    }

    $nameLength = Read-BigEndianUInt32 -Data $package -Offset $cursor
    $cursor += 4
    if ($nameLength -eq 0 -or $nameLength -gt 4096 -or $cursor + $nameLength + 8 -gt $package.Length) {
        throw '文件名索引无效。'
    }

    $name = [Text.Encoding]::UTF8.GetString($package, $cursor, [int]$nameLength)
    $cursor += [int]$nameLength
    $offset = Read-BigEndianUInt32 -Data $package -Offset $cursor
    $cursor += 4
    $size = Read-BigEndianUInt32 -Data $package -Offset $cursor
    $cursor += 4

    if ([uint64]$offset + [uint64]$size -gt [uint64]$package.Length) {
        throw "文件 '$name' 的数据范围超出包大小。"
    }

    $entries.Add([pscustomobject]@{
        Name = $name
        Offset = [int]$offset
        Size = [int]$size
    })
}

$root = [IO.Path]::GetFullPath($OutputDirectory)
[void](New-Item -ItemType Directory -Path $root -Force)
$rootPrefix = $root.TrimEnd([IO.Path]::DirectorySeparatorChar) + [IO.Path]::DirectorySeparatorChar
$written = 0

foreach ($entry in $entries) {
    $relativePath = $entry.Name.TrimStart('/', '\').Replace('/', [IO.Path]::DirectorySeparatorChar)
    if ([string]::IsNullOrWhiteSpace($relativePath) -or $relativePath.Split([IO.Path]::DirectorySeparatorChar) -contains '..') {
        throw "不安全的包内路径：$($entry.Name)"
    }

    $destination = [IO.Path]::GetFullPath((Join-Path $root $relativePath))
    if (-not $destination.StartsWith($rootPrefix, [StringComparison]::OrdinalIgnoreCase)) {
        throw "包内路径越界：$($entry.Name)"
    }

    [void](New-Item -ItemType Directory -Path ([IO.Path]::GetDirectoryName($destination)) -Force)
    $content = New-Object byte[] $entry.Size
    if ($entry.Size -gt 0) {
        [Array]::Copy($package, $entry.Offset, $content, 0, $entry.Size)
    }
    [IO.File]::WriteAllBytes($destination, $content)
    $written++
}

[pscustomobject]@{
    Input = $sourcePath
    Output = $root
    Files = $written
} | ConvertTo-Json
