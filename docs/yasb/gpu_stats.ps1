try {
  # nvidia-smi always targets the NVIDIA dGPU regardless of DXGI adapter order,
  # which is not stable across reboots on this hybrid (Intel iGPU + NVIDIA) laptop.
  $out = & nvidia-smi --query-gpu=temperature.gpu,utilization.gpu,memory.used,memory.total --format=csv,noheader,nounits 2>$null
  if (-not $out) { throw 'no nvidia-smi output' }
  $f = (($out | Select-Object -First 1) -split ',') | ForEach-Object { $_.Trim() }

  $temp = [int]$f[0]
  $util = [int]$f[1]
  $memUsedGB = [math]::Round(([double]$f[2]) / 1024, 1)   # MiB -> GiB
  $memTotalGB = [math]::Round(([double]$f[3]) / 1024, 1)

  function Color-Temp($v) {
    if ($v -lt 50) { '#a6e3a1' } elseif ($v -lt 70) { '#f9e2af' }
    elseif ($v -lt 83) { '#fab387' } else { '#f38ba8' }
  }
  function Color-Pct($v) {
    if ($v -lt 25) { '#a6e3a1' } elseif ($v -lt 50) { '#f9e2af' }
    elseif ($v -lt 90) { '#fab387' } else { '#f38ba8' }
  }

  @{
    temp = "$temp"
    utilization = "$util"
    mem_used = "${memUsedGB}GB"
    mem_total = "${memTotalGB}GB"
    temp_color = Color-Temp $temp
    util_color = Color-Pct $util
  } | ConvertTo-Json -Compress
} catch {
  '{"temp":"--","utilization":"--","mem_used":"--","mem_total":"--","temp_color":"#cdd6f4","util_color":"#cdd6f4"}'
}
