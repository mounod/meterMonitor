# Meter Monitor

面向 Windows 的宿舍电表余量监控工具。定时查询已配置电表的剩余电量，保存历史记录，并通过飞书机器人发送低电量提醒、采集异常通知和用电报告。

## 功能

- **电量记录**：将每轮读数和采集结果保存到 SQLite。
- **飞书提醒**：支持低电量、连续采集失败、用电异常及恢复通知。
- **用电报告**：支持简报、周报和月报，可预览或手动推送。
- **定时运行**：通过 Windows 任务计划程序定期执行，每轮结束后自动退出。
- **日常维护**：支持数据库备份、日志轮转和配置检查。

## 环境要求

- Windows，已安装 Python 3.10 或更高版本
- Python 启动器 `py -3` 可用
- 可访问SDUFE学校电费查询服务的网络环境
- 如需飞书通知，准备飞书群自定义机器人的 Webhook 地址

程序使用 Python 标准库，无需安装第三方 Python 依赖。

## 快速开始

### 1. 配置电表

编辑 `config.json`，根据学校提供的查询服务填写 `base_url`，并在 `groups` 中配置宿舍组和电表。
（默认配置为SDUFE学校数据）

| 字段 | 说明 |
| --- | --- |
| `groups[].name` | 宿舍组名称 |
| `groups[].webhook_env` | 飞书 Webhook 对应的环境变量名 |
| `groups[].targets[].name` | 电表显示名称 |
| `groups[].targets[].lh` / `fj` | 查询服务使用的楼栋和表位参数 |
| `groups[].targets[].threshold_kwh` | 低电量预警阈值，单位 kWh |

配置中的下划线开头字段用于注释，程序会忽略它们。请使用你有权查询的电表信息。

### 2. 设置飞书通知

在项目根目录创建 UTF-8 编码的 `.env` 文件，填写与 `webhook_env` 对应的变量。以下仅为格式示例，请替换为自己的地址。

```dotenv
FEISHU_WEBHOOK_EXAMPLE=https://open.feishu.cn/open-apis/bot/v2/hook/YOUR_KEY
```

程序优先使用系统中已有的同名环境变量。每组可配置独立的变量名。

### 3. 检查并运行

在项目目录打开 PowerShell。

```powershell
py -3 meter_monitor.py --check-config
py -3 meter_monitor.py --dry-run
py -3 meter_monitor.py --preview-report
```

确认配置后，可发送一条飞书测试消息。

```powershell
py -3 meter_monitor.py --test-feishu
```

手动运行一轮可双击 `启动监控.bat`，或执行：

```powershell
py -3 meter_monitor.py
```

### 4. 安装定时任务

双击 `安装开机启动.bat`，按提示安装 Windows 定时任务。任务会在用户登录时运行一次，并在配置的时间窗口内定时执行。运行时使用隐藏窗口。

修改采集间隔或时间窗口后，重新运行安装脚本以更新任务。双击 `卸载开机启动.bat` 可移除任务。

如需预览任务定义，可执行：

```powershell
powershell -NoProfile -File .\安装开机启动.ps1 -Preview
```

## 常用操作

| 操作 | 命令 |
| --- | --- |
| 检查配置 | `py -3 meter_monitor.py --check-config` |
| 预览采集 | `py -3 meter_monitor.py --dry-run` |
| 预览报告 | `py -3 meter_monitor.py --preview-report` |
| 发送周报 | `py -3 meter_monitor.py --send-report 周报` |
| 预览周报推送内容 | `py -3 meter_monitor.py --send-report 周报 --dry-run` |

也可以双击 `推送周报.bat` 手动发送周报。手动发送会重置对应报告的统计周期起点。

## 配置与统计

- `interval_minutes` 控制采集间隔，默认 30 分钟，允许范围为 5–1440 分钟。
- `run_window` 设置每日采集时间窗口，结束时刻不包含在内。
- `retry_attempts` 和 `retry_delay_seconds` 控制单次采集失败后的重试。
- `notify` 和 `reports` 控制简报、报告等通知设置。
- 低电量告警使用滞回阈值，减少临界值附近的重复提醒。
- 充值量根据相邻成功读数的上升推测，仅供参考。采集间隔内发生的充值和用电无法精确拆分。
- 缺失期间的用电会在恢复采集后合并统计。历史数据不足时不提供剩余天数预测。

电脑关机、休眠或断网期间可能缺少读数。程序不会补造历史记录。

## 项目结构

```text
.
├── meter_monitor.py       # 单轮采集、告警、报告和备份
├── config.json            # 项目配置
├── 启动监控.bat           # 手动运行
├── 执行一次.bat           # 单轮执行入口
├── 静默执行.vbs           # 定时任务的隐藏窗口入口
├── 安装开机启动.bat
├── 安装开机启动.ps1
├── 卸载开机启动.bat
└── 推送周报.bat
```

## 本地数据

运行后会生成 SQLite 数据库、日志、备份和报告。默认备份保存在 `backups/`，报告保存在 `reports/`。数据库历史记录不会自动清理。建议定期将重要数据备份到其他存储位置。
