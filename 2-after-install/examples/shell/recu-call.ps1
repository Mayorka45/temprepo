<#
  Call the reçu API from Windows PowerShell (5.1 or 7), as BeeSpace's server does: API key + HMAC-SHA256 signature.

    $env:RECU_API            = "https://recu.munisys.example/beespace/v1"   # given by Munisys IT
    $env:RECU_API_KEY        = "bsk_..."                                    # given by Munisys IT
    $env:RECU_SIGNING_SECRET = "bss_..."                                    # given by Munisys IT, never sent
    $env:RECU_REVOKED_KEY    = "bsk_..."                                    # optional, for revoked-key
    .\recu-call.ps1 -Scenario valid -Image .\receipt.jpg [-Employee EMP-042]

  Scenarios: valid, csv, no-key, unknown-key, malformed-key, revoked-key, wrong-secret, no-signature, tampered,
             expired, replay   (see recu-call.sh for what each one does)
#>
param(
  [Parameter(Mandatory)] [ValidateSet("valid", "csv", "no-key", "unknown-key", "malformed-key", "revoked-key",
    "wrong-secret", "no-signature", "tampered", "expired", "replay")] [string] $Scenario,
  [Parameter(Mandatory)] [string] $Image,
  [string] $Employee = "EMP-042"
)
$ErrorActionPreference = "Stop"
Add-Type -AssemblyName System.Net.Http
$api = if ($env:RECU_API) { $env:RECU_API } else { "http://127.0.0.1:4100/beespace/v1" }
if (-not $env:RECU_API_KEY -or -not $env:RECU_SIGNING_SECRET) { throw "Set RECU_API_KEY and RECU_SIGNING_SECRET first." }
$imagePath = (Resolve-Path $Image).Path
$utf8 = New-Object System.Text.UTF8Encoding($false)

# 1. the body, serialised ONCE: these exact bytes are signed and sent
$b64 = [Convert]::ToBase64String([IO.File]::ReadAllBytes($imagePath))
$name = [IO.Path]::GetFileName($imagePath)
$json = '{"employee_ref":"' + $Employee + '","images":[{"filename":"' + $name + '","content":"' + $b64 + '"}]}'
$body = $utf8.GetBytes($json)

# 2. the timestamp: now, in Unix seconds (10 minutes ago for "expired")
$ts = [DateTimeOffset]::UtcNow.ToUnixTimeSeconds()
if ($Scenario -eq "expired") { $ts -= 600 }
$ts = "$ts"

# 3-5. the signature: hex( HMAC-SHA256( secret, timestamp + "." + body ) )
$secret = if ($Scenario -eq "wrong-secret") { "bss_this_is_not_beespace_secret_0000000000000" } else { $env:RECU_SIGNING_SECRET }
$hmac = New-Object System.Security.Cryptography.HMACSHA256 (, $utf8.GetBytes($secret))
$signed = $utf8.GetBytes("$ts.") + $body
$sig = -join ($hmac.ComputeHash($signed) | ForEach-Object { $_.ToString("x2") })

# the key for this scenario
$key = switch ($Scenario) {
  "unknown-key"   { $r = New-Object byte[] 32; [Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($r)
                    "bsk_" + ([Convert]::ToBase64String($r).Replace("+", "-").Replace("/", "_").TrimEnd("=")) }
  "malformed-key" { "hello-i-am-beespace" }
  "revoked-key"   { if (-not $env:RECU_REVOKED_KEY) { throw "Set RECU_REVOKED_KEY to a revoked key." }; $env:RECU_REVOKED_KEY }
  default         { $env:RECU_API_KEY }
}

# "tampered": the body is changed AFTER signing
if ($Scenario -eq "tampered") { $body = $utf8.GetBytes($json.Replace("`"employee_ref`":`"$Employee`"", "`"employee_ref`":`"EMP-999`"")) }

$url = "$api/receipts" + $(if ($Scenario -eq "csv") { "?format=csv" } else { "" })
Write-Host "POST $url"
Write-Host ("  X-API-Key:   " + $(if ($Scenario -eq "no-key") { "(not sent)" } else { $key.Substring(0, [Math]::Min(12, $key.Length)) + "..." }))
Write-Host ("  X-Timestamp: " + $(if ($Scenario -eq "no-signature") { "(not sent)" } else { $ts }))
Write-Host ("  X-Signature: " + $(if ($Scenario -eq "no-signature") { "(not sent)" } else { "v1=$sig" }))
Write-Host "  body:        $($body.Length) bytes ($name, employee_ref $Employee)"

$client = New-Object System.Net.Http.HttpClient
$client.Timeout = [TimeSpan]::FromSeconds(120)
function Send-Receipt {
  $req = New-Object System.Net.Http.HttpRequestMessage ([System.Net.Http.HttpMethod]::Post), $url
  $req.Content = New-Object System.Net.Http.ByteArrayContent (, $body)
  $req.Content.Headers.ContentType = New-Object System.Net.Http.Headers.MediaTypeHeaderValue "application/json"
  if ($Scenario -ne "no-key") { [void]$req.Headers.TryAddWithoutValidation("X-API-Key", $key) }
  if ($Scenario -ne "no-signature") {
    [void]$req.Headers.TryAddWithoutValidation("X-Timestamp", $ts)
    [void]$req.Headers.TryAddWithoutValidation("X-Signature", "v1=$sig")
  }
  $res = $client.SendAsync($req).Result
  Write-Host ""
  Write-Host $res.Content.ReadAsStringAsync().Result
  Write-Host "HTTP $([int]$res.StatusCode)"
}
Send-Receipt
if ($Scenario -eq "replay") { Write-Host "`nSame request again:"; Send-Receipt }
