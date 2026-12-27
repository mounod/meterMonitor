param([switch]$Preview)

$ErrorActionPreference = 'Stop'

# 基本配置
$taskName = '宿舍电费监控'
$configPath = Join-Path $PSScriptRoot 'config.json'
$runnerPath = Join-Path $PSScriptRoot '执行一次.bat'
$launcherPath = Join-Path $PSScriptRoot '静默执行.vbs'

# 检查必要文件
if (!(Test-Path $configPath)) {
    throw "找不到配置文件：$configPath"
}
if (!(Test-Path $runnerPath)) {
    throw "找不到执行脚本：$runnerPath"
}
if (!(Test-Path $launcherPath)) {
    throw "找不到静默启动脚本：$launcherPath"
}
$monitorPath = Join-Path $PSScriptRoot 'meter_monitor.py'
if (!(Test-Path $monitorPath)) {
    throw "找不到监控程序：$monitorPath"
}

# 配置校验统一交给 Python，避免两份规则不同步
& py -3 $monitorPath --check-config
if ($LASTEXITCODE -ne 0) {
    throw '配置校验未通过，请先运行：py -3 meter_monitor.py --check-config'
}

# 读取配置
$config = Get-Content -Raw -Encoding UTF8 $configPath | ConvertFrom-Json

# 获取采集间隔，优先使用分钟配置
if ($null -ne $config.interval_minutes) {
    $interval = [int]$config.interval_minutes
}
elseif ($null -ne $config.interval_hours) {
    $interval = [int][math]::Round([double]$config.interval_hours * 60)
}
else {
    $interval = 30
}

# 读取运行时间窗口
$startHour = [int]$config.run_window.start_hour
$endHour = [int]$config.run_window.end_hour

# 当前 Windows 用户
$userId = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name

# 构造任务计划 XML
$today = (Get-Date).ToString('yyyy-MM-dd')
$startBoundary = "${today}T$($startHour.ToString('00')):00:00"
$durationHours = $endHour - $startHour

$xmlWorking = [System.Security.SecurityElement]::Escape($PSScriptRoot)
$xmlUser = [System.Security.SecurityElement]::Escape($userId)

# 通过 wscript 调用 VBS 启动器：控制台窗口完全隐藏，任务计划里看不到 cmd 黑框
$xmlCommand = 'wscript.exe'
$xmlArguments = [System.Security.SecurityElement]::Escape('"' + $launcherPath + '"')

$xml = @"
<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo>
    <Description>每隔 $interval 分钟静默运行一次宿舍电费采集程序，不显示窗口，运行完成后自动退出。</Description>
  </RegistrationInfo>
  <Triggers>
    <CalendarTrigger>
      <Enabled>true</Enabled>
      <StartBoundary>$startBoundary</StartBoundary>
      <Repetition>
        <Interval>PT$($interval)M</Interval>
        <Duration>PT$($durationHours)H</Duration>
        <StopAtDurationEnd>false</StopAtDurationEnd>
      </Repetition>
      <ScheduleByDay>
        <DaysInterval>1</DaysInterval>
      </ScheduleByDay>
    </CalendarTrigger>
    <LogonTrigger>
      <Enabled>true</Enabled>
      <UserId>$xmlUser</UserId>
    </LogonTrigger>
  </Triggers>
  <Principals>
    <Principal id="Author">
      <UserId>$xmlUser</UserId>
      <LogonType>InteractiveToken</LogonType>
      <RunLevel>LeastPrivilege</RunLevel>
    </Principal>
  </Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <StartWhenAvailable>true</StartWhenAvailable>
    <ExecutionTimeLimit>PT10M</ExecutionTimeLimit>
    <Enabled>true</Enabled>
    <Hidden>false</Hidden>
    <WakeToRun>false</WakeToRun>
  </Settings>
  <Actions Context="Author">
    <Exec>
      <Command>$xmlCommand</Command>
      <Arguments>$xmlArguments</Arguments>
      <WorkingDirectory>$xmlWorking</WorkingDirectory>
    </Exec>
  </Actions>
</Task>
"@

# 预览模式：只打印将要注册的任务定义，不修改系统
if ($Preview) {
    Write-Host $xml
    Write-Host '仅预览，未注册任务；去掉 -Preview 参数才会写入计划任务。'
    return
}

# 注册并启动计划任务
Register-ScheduledTask -TaskName $taskName -Xml $xml -Force | Out-Null
Start-ScheduledTask -TaskName $taskName

Write-Host "已创建定时任务：$taskName"
Write-Host "采集时间：$($startHour.ToString('00')):00 - $($endHour.ToString('00')):00"
Write-Host "采集间隔：$interval 分钟"
Write-Host '任务通过静默启动器运行，不会再弹出命令行窗口。'
Write-Host '已立即启动首轮任务。后续按计划运行，每次执行完成后自动退出。'
