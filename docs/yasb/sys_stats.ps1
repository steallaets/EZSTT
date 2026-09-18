# Merged system stats for the YASB "stats" widget (one process every poll instead of two).
#   CPU  -> HWiNFO64 registry sensors (temp, load, avg clock)
#   GPU  -> nvidia-smi (temp, utilization, VRAM)
#   RAM  -> CIM Win32_OperatingSystem (used / total / percent)
# Every field falls back to "--" independently so one failing source never blanks the others.

$out = [ordered]@{
  cpu_temp = '--'; cpu_usage = '--'; cpu_freq = '--'
  gpu_temp = '--'; gpu_util = '--'; gpu_mem_used = '--'; gpu_mem_total = '--'
  ram_used = '--'; ram_used_1 = '--'; ram_total = '--'; ram_pct = '--'
}

# ── CPU via HWiNFO ───────────────────────────────────────────────────────────
try {
  # Self-heal: HWiNFO's logon autostart can lose a boot-timing race and exit. Kick its
  # elevated scheduled task if it is not running, throttled so launchers don't stack.
  if (-not (Get-Process HWiNFO64 -ErrorAction SilentlyContinue)) {
    $marker = Join-Path $env:TEMP 'yasb_hwinfo_kick.txt'
    $last = if (Test-Path $marker) { (Get-Item $marker).LastWriteTime } else { [datetime]::MinValue }
    if (((Get-Date) - $last).TotalSeconds -gt 20) {
      Start-ScheduledTask -TaskName 'HWiNFO' -ErrorAction SilentlyContinue
      Set-Content -Path $marker -Value (Get-Date) -ErrorAction SilentlyContinue
    }
  }

  $key = 'HKCU:\SOFTWARE\HWiNFO64\VSB'
  if (-not (Test-Path $key)) { throw 'HWiNFO VSB key not present' }
  $props = Get-ItemProperty -Path $key

  $entries = @{}
  foreach ($p in $props.PSObject.Properties) {
    if ($p.Name -match '^(Label|Value|ValueRaw|Sensor)(\d+)$') {
      $kind = $matches[1]; $idx = [int]$matches[2]
      if (-not $entries.ContainsKey($idx)) { $entries[$idx] = @{} }
      $entries[$idx][$kind] = $p.Value
    }
  }

  function Parse-Num($t) {
    if ($t -and ($t -match '(-?[\d]+(?:[.,]\d+)?)')) { return [double]($matches[1] -replace ',', '.') }
    return $null
  }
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

  if ($temp -ne $null) { $out.cpu_temp  = "$([int]$temp)" }
  if ($load -ne $null) { $out.cpu_usage = "$([int]$load)" }
  if ($freq -ne $null) { $out.cpu_freq  = "$([int]$freq)" }
} catch {}

# ── GPU via nvidia-smi ───────────────────────────────────────────────────────
try {
  # nvidia-smi always targets the NVIDIA dGPU regardless of DXGI adapter order,
  # which is not stable across reboots on this hybrid (Intel iGPU + NVIDIA) laptop.
  $smi = & nvidia-smi --query-gpu=temperature.gpu,utilization.gpu,memory.used,memory.total --format=csv,noheader,nounits 2>$null
  if ($smi) {
    $f = (($smi | Select-Object -First 1) -split ',') | ForEach-Object { $_.Trim() }
    $out.gpu_temp      = "$([int]$f[0])"
    $out.gpu_util      = "$([int]$f[1])"
    $out.gpu_mem_used  = "$([math]::Round(([double]$f[2]) / 1024, 1))"   # MiB -> GiB
    $out.gpu_mem_total = "$([math]::Round(([double]$f[3]) / 1024, 0))"
  }
} catch {}

# ── RAM via CIM ──────────────────────────────────────────────────────────────
try {
  $os = Get-CimInstance Win32_OperatingSystem -Property FreePhysicalMemory, TotalVisibleMemorySize
  $totalKB = [double]$os.TotalVisibleMemorySize
  $usedKB  = $totalKB - [double]$os.FreePhysicalMemory
  $out.ram_used   = "$([math]::Round($usedKB / 1MB, 0))"      # KB / 1MB == GiB
  $out.ram_used_1 = "$([math]::Round($usedKB / 1MB, 1))"
  $out.ram_total  = "$([math]::Round($totalKB / 1MB, 0))"
  $out.ram_pct    = "$([int][math]::Round(100 * $usedKB / $totalKB))"
} catch {}

$out | ConvertTo-Json -Compress
