Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

function Read-SharedFile {
    param([Parameter(Mandatory = $true)][string]$Path)

    $stream = New-Object IO.FileStream($Path, [IO.FileMode]::Open, [IO.FileAccess]::Read, [IO.FileShare]::ReadWrite)
    try {
        $memory = New-Object IO.MemoryStream
        $stream.CopyTo($memory)
        return $memory.ToArray()
    }
    finally {
        $stream.Dispose()
        if ($null -ne $memory) { $memory.Dispose() }
    }
}

function Read-MmkvVarInt {
    param(
        [Parameter(Mandatory = $true)][byte[]]$Data,
        [Parameter(Mandatory = $true)][int]$Offset
    )

    [uint64]$value = 0
    $shift = 0
    $cursor = $Offset
    while ($cursor -lt $Data.Length) {
        $current = $Data[$cursor]
        $cursor++
        $value = $value -bor ([uint64]($current -band 0x7F) -shl $shift)
        if (($current -band 0x80) -eq 0) {
            return [pscustomobject]@{ Value = $value; Offset = $cursor }
        }
        $shift += 7
        if ($shift -gt 63) { break }
    }
    throw 'Invalid MMKV varint.'
}

function Unprotect-WxaMmkvPayload {
    param(
        [Parameter(Mandatory = $true)][byte[]]$CipherText,
        [Parameter(Mandatory = $true)][byte[]]$Key,
        [Parameter(Mandatory = $true)][byte[]]$Vector
    )

    $aes = [Security.Cryptography.Aes]::Create()
    $aes.Mode = [Security.Cryptography.CipherMode]::ECB
    $aes.Padding = [Security.Cryptography.PaddingMode]::None
    $aes.Key = $Key
    $encryptor = $aes.CreateEncryptor()
    $plain = New-Object byte[] $CipherText.Length
    $feedback = New-Object byte[] 16
    [Array]::Copy($Vector, $feedback, 16)
    $keystream = New-Object byte[] 16

    try {
        for ($offset = 0; $offset -lt $CipherText.Length; $offset += 16) {
            [void]$encryptor.TransformBlock($feedback, 0, 16, $keystream, 0)
            $blockSize = [Math]::Min(16, $CipherText.Length - $offset)
            for ($index = 0; $index -lt $blockSize; $index++) {
                $plain[$offset + $index] = $CipherText[$offset + $index] -bxor $keystream[$index]
            }
            if ($blockSize -eq 16) {
                [Array]::Copy($CipherText, $offset, $feedback, 0, 16)
            }
        }
    }
    finally {
        $encryptor.Dispose()
        $aes.Dispose()
    }
    return $plain
}

function Unwrap-WxaStorageValue {
    param([Parameter(Mandatory = $true)][byte[]]$Raw)

    if ($Raw.Length -eq 0) { return $null }
    $prefix = Read-MmkvVarInt -Data $Raw -Offset 0
    $jsonOffset = [int]$prefix.Offset
    $utf8 = New-Object Text.UTF8Encoding($false, $true)
    $text = $utf8.GetString($Raw, $jsonOffset, $Raw.Length - $jsonOffset)

    try { $wrapper = $text | ConvertFrom-Json } catch { return $text }
    if ($null -eq $wrapper -or $null -eq $wrapper.PSObject.Properties['data']) { return $wrapper }

    $data = $wrapper.data
    $dataType = $null
    if ($null -ne $wrapper.PSObject.Properties['dataType']) { $dataType = $wrapper.dataType }
    if ($dataType -eq 'Object' -and $data -is [string]) {
        try { return ($data | ConvertFrom-Json) } catch { return $data }
    }
    if ($dataType -eq 'Boolean') { return $data -eq $true -or $data -eq 'true' }
    if ($dataType -eq 'Number' -and $data -is [string]) {
        $number = 0.0
        if ([double]::TryParse($data, [ref]$number)) { return $number }
    }
    return $data
}

function Read-WxaStorage {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory = $true)][string]$StorageDirectory,
        [Parameter(Mandatory = $true)][string]$AppId
    )

    if ($AppId -notmatch '^wx[0-9a-zA-Z]{16}$') { throw 'Invalid mini-program AppId.' }
    $mainPath = Join-Path $StorageDirectory $AppId
    $crcPath = "$mainPath.crc"
    $main = Read-SharedFile -Path $mainPath
    $crc = Read-SharedFile -Path $crcPath
    if ($main.Length -lt 4 -or $crc.Length -lt 40) { throw 'Incomplete MMKV files.' }

    $actualSize = [BitConverter]::ToUInt32($crc, 28)
    if ($actualSize -eq 0) { $actualSize = [BitConverter]::ToUInt32($main, 0) }
    if ($actualSize -eq 0 -or $actualSize + 4 -gt $main.Length) { throw 'Invalid MMKV data size.' }

    $characters = @('w')
    for ($index = 2; $index -lt $AppId.Length; $index += 2) { $characters += [string]$AppId[$index] }
    $cryptKey = [Text.Encoding]::ASCII.GetBytes(($characters -join ''))
    $key = New-Object byte[] 16
    [Array]::Copy($cryptKey, $key, [Math]::Min(16, $cryptKey.Length))
    $iv = New-Object byte[] 16
    [Array]::Copy($crc, 12, $iv, 0, 16)
    $cipherText = New-Object byte[] $actualSize
    [Array]::Copy($main, 4, $cipherText, 0, $actualSize)
    $plain = Unprotect-WxaMmkvPayload -CipherText $cipherText -Key $key -Vector $iv

    $latest = [ordered]@{}
    $entryCount = 0
    $cursor = 4
    $utf8 = New-Object Text.UTF8Encoding($false, $true)
    while ($cursor -lt $plain.Length) {
        try {
            $keyLengthResult = Read-MmkvVarInt -Data $plain -Offset $cursor
            [uint64]$keyLength = $keyLengthResult.Value
            $cursor = [int]$keyLengthResult.Offset
            if ($keyLength -eq 0 -or $keyLength -gt 1024 -or $cursor + $keyLength -gt $plain.Length) { break }
            $keyName = $utf8.GetString($plain, $cursor, [int]$keyLength)
            $cursor += [int]$keyLength
            $valueLengthResult = Read-MmkvVarInt -Data $plain -Offset $cursor
            [uint64]$valueLength = $valueLengthResult.Value
            $cursor = [int]$valueLengthResult.Offset
            if ($cursor + $valueLength -gt $plain.Length) { break }
            $raw = New-Object byte[] $valueLength
            if ($valueLength -gt 0) { [Array]::Copy($plain, $cursor, $raw, 0, $valueLength) }
            $latest[$keyName] = Unwrap-WxaStorageValue -Raw $raw
            $entryCount++
            $cursor += [int]$valueLength
        }
        catch { break }
    }

    if ($entryCount -eq 0 -and $actualSize -gt 16) {
        throw 'Storage decryption failed: no valid MMKV records were found.'
    }

    return [pscustomobject]@{
        AppId = $AppId
        EntryCount = $entryCount
        Data = $latest
    }
}
