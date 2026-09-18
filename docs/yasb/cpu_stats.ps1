try {
  # Self-heal: HWiNFO's own logon-triggered autostart can lose a boot-timing race and exit.
  # yasb only runs this once the desktop is settled, so if HWiNFO isn't up, (re)start it via
  # its elevated scheduled task. Throttled so we don't stack launchers during the ~6s startup.
  if (-not (Get-Process HWiNFO64 -ErrorAction SilentlyContinue)) {
    $marker = Join-Path $env:TEMP 'yasb_hwinfo_kick.txt'
    $last = if (Test-Path $marker) { (Get-Item $marker).LastWriteTime } else { [datetime]::MinValue }
    if (((Get-Date) - $last).TotalSeconds -gt 20) {
      Start-ScheduledTask -TaskName 'HWiNFO' -ErrorAction SilentlyContinue
      Set-Content -Path $marker -Value (Get-Date) -ErrorAction SilentlyContinue
    }
  }

  # HWiNFO publishes flagged sensors to this key every poll (~2s) while running.
  # The key only exists while HWiNFO is running with Gadget/registry reporting enabled.
  $key = 'HKCU:\SOFTWARE\HWiNFO64\VSB'
  if (-not (Test-Path $key)) { throw 'HWiNFO VSB key not present' }
  $props = Get-ItemProperty -Path $key

  # Group the flat Label0/Value0/ValueRaw0/Sensor0 values by index.
  $entries = @{}
  foreach ($p in $props.PSObject.Properties) {
    if ($p.Name -match '^(Label|Value|ValueRaw|Sensor)(\d+)$') {
      $kind = $matches[1]; $idx = [int]$matches[2]
      if (-not $entries.ContainsKey($idx)) { $entries[$idx] = @{} }
      $entries[$idx][$kind] = $p.Value
    }
  }

  function Color-Temp($v) {
    if ($v -lt 60) { '#a6e3a1' } elseif ($v -lt 75) { '#f9e2af' }
    elseif ($v -lt 85) { '#fab387' } else { '#f38ba8' }
  }
  function Color-Pct($v) {
    if ($v -lt 25) { '#a6e3a1' } elseif ($v -lt 50) { '#f9e2af' }
    elseif ($v -lt 90) { '#fab387' } else { '#f38ba8' }
  }
  function Parse-Num($t) {
    if ($t -and ($t -match '(-?[\d]+(?:[.,]\d+)?)')) { return [double]($matches[1] -replace ',', '.') }
    return $null
  }

  # Find a sensor value by matching its Label against a preference list.
  function Find-ByLabel($names) {
    foreach ($n in $names) {
      foreach ($idx in ($entries.Keys | Sort-Object)) {
        if ($entries[$idx].Label -eq $n) {
          $raw = $entries[$idx].ValueRaw
          if (-not $raw) { $raw = $entries[$idx].Value }
          $num = Parse-Num $raw
          if ($num -ne $null) { return $num }
        }
      }
    }
    return $null
  }

  # Default HWiNFO labels; adjust if you rename the sensors in HWiNFO.
  $temp = Find-ByLabel @('CPU Package', 'CPU (PECI)', 'Core Max', 'CPU', 'Core (Tctl/Tdie)')
  $load = Find-ByLabel @('Total CPU Usage', 'CPU Total', 'CPU Usage')
  $freq = Find-ByLabel @('Core Clocks (avg)', 'CPU Clock', 'Perf-core Clocks (avg)', 'Core 0 Clock')

  $tempStr = if ($temp -ne $null) { "$([int]$temp)" } else { '--' }
  $loadStr = if ($load -ne $null) { "$([int]$load)" } else { '--' }
  $freqStr = if ($freq -ne $null) { "$([int]$freq)" } else { '--' }

  @{
    temp = $tempStr
    usage = $loadStr
    freq = $freqStr
    temp_color = if ($temp -ne $null) { Color-Temp ([int]$temp) } else { '#cdd6f4' }
    usage_color = if ($load -ne $null) { Color-Pct ([int]$load) } else { '#cdd6f4' }
  } | ConvertTo-Json -Compress
} catch {
  '{"temp":"--","usage":"--","freq":"--","temp_color":"#cdd6f4","usage_color":"#cdd6f4"}'
}
