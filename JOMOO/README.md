# 九牧 SQ9650 座温 BLE 定时控制服务

为九牧 SQ9650 轻智能马桶提供**按时间自动开关座圈加热**的能力。通过 Mac mini 蓝牙直接下发 BLE 指令，由 macOS `launchd` 守护，开机自启、崩溃自恢复。

## 工作原理

```
┌─ Mac mini (7×24h) ──────────────────────────────┐
│                                                  │
│  launchd ──守护──▶ jomoo-launcher.sh             │
│                        │                         │
│                    等待外挂卷就绪                   │
│                        │                         │
│                        ▼                         │
│               jomoo_seat_service.py              │
│                   │          │                   │
│          内置调度器           BLE 控制层            │
│          (config.json)   (bleak 库)              │
│                              │                   │
└──────────────────────────────│───────────────────┘
                               │ BLE (短连接)
                               ▼
                    ┌───────────────────┐
                    │  九牧 SQ9650 马桶  │
                    │  JOMOO_SMART_*    │
                    └───────────────────┘
```

**短连接模式**：每次操作 扫描→连接→下发→断开，全程 ~4 秒，不抢占微信小程序 / NFC 的日常使用。

## 目录结构

```
JOMOO/
├── jomoo_seat_service.py   # 守护服务（BLE 控制 + 内置调度器）
├── config.json             # 时间表 & BLE 参数配置
├── .venv/                  # Python 虚拟环境 (bleak)
├── logs/
│   └── service.log         # 按天轮转，保留 30 天
└── README.md

~/jomoo-launcher.sh                                    # 本地启动器（等待外挂卷）
~/Library/LaunchAgents/com.jomoo.seat.service.plist    # launchd 守护配置
~/Library/Logs/jomoo/service.{out,err}                 # launchd stdout/stderr
```

> 脚本和配置在外挂卷，启动器和 launchd plist 在本地磁盘 — 解决 macOS launchd 对 `/Volumes/` 的写限制及开机挂载时序问题。

## 配置说明

编辑 `config.json`：

```json
{
  "enabled": true,
  "schedule": {
    "weekday": [
      {"hour": 7,  "minute": 0,  "mode": "mid",  "label": "晨起加热"},
      {"hour": 8,  "minute": 0,  "mode": "off",  "label": "晨起关闭"},
      {"hour": 18, "minute": 30, "mode": "mid",  "label": "晚间加热"},
      {"hour": 23, "minute": 59, "mode": "off",  "label": "睡前关闭"}
    ],
    "weekend": [
      {"hour": 8,  "minute": 30, "mode": "mid",  "label": "晨起加热"},
      {"hour": 23, "minute": 59, "mode": "off",  "label": "睡前关闭"}
    ]
  },
  "ble": {
    "device_prefix": "JOMOO_SMART",
    "scan_timeout": 15,
    "connect_timeout": 15,
    "max_retries": 3,
    "retry_delay": 5
  }
}
```

### enabled — 全局开关

| 值 | 行为 |
|------|------|
| `true` | 正常调度，按时间表下发 BLE 指令 |
| `false` | 服务待机，自动下发 `off`（常温）关闭加热，等待重新启用 |

支持热更新：修改后保存即可，无需重启服务。

### schedule — 按星期分组时间表

| 分组 | 适用日 | 说明 |
|------|--------|------|
| `weekday` | 周一 ~ 周五 | 工作日时间表 |
| `weekend` | 周六、周日 | 周末时间表 |

每个条目的字段：

| 字段 | 类型 | 说明 |
|------|------|------|
| `hour` | int (0-23) | 触发小时 |
| `minute` | int (0-59) | 触发分钟 |
| `mode` | string | `off` = 常温(关) / `mid` = 中温 / `high` = 高温 |
| `label` | string | 日志中的显示标签 |

每组可添加任意数量的时间点，服务会自动按时间排序。跨日时自动切换到对应日的时间表（如周五最后一个任务执行完，下一个任务取自周末时间表）。

> **向下兼容**：如果 `schedule` 写成数组（旧格式），会被视为全周统一时间表。

### ble 字段

| 字段 | 默认值 | 说明 |
|------|--------|------|
| `device_prefix` | `JOMOO_SMART` | BLE 广播名前缀，用于扫描过滤 |
| `scan_timeout` | 15 | 扫描超时（秒） |
| `connect_timeout` | 15 | 连接超时（秒） |
| `max_retries` | 3 | 失败重试次数 |
| `retry_delay` | 5 | 重试间隔（秒） |

## 热更新配置

修改 `config.json` 后**无需重启服务**，两种方式生效：

```bash
# 方式 1：SIGHUP 信号 — 立即生效
kill -HUP $(pgrep -f jomoo_seat_service)

# 方式 2：直接保存文件 — 下次心跳自动检测（最长 1 小时）
```

热更新后服务会自动同步当前应处于的座温档位。配置解析失败时保留旧配置继续运行，不会中断服务。

## 常用运维命令

```bash
# 查看服务状态
launchctl list | grep jomoo

# 查看实时日志
tail -f /Volumes/ACASIS/home/JOMOO/logs/service.log

# 手动重启服务
launchctl kickstart -k gui/$(id -u)/com.jomoo.seat.service

# 停止服务
launchctl bootout gui/$(id -u)/com.jomoo.seat.service

# 启动服务
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.jomoo.seat.service.plist

# 查看 launchd 层日志（启动器输出）
cat ~/Library/Logs/jomoo/service.out
cat ~/Library/Logs/jomoo/service.err
```

## 首次部署

```bash
# 1. 创建虚拟环境
cd /Volumes/ACASIS/home/JOMOO
python3 -m venv .venv
.venv/bin/pip install bleak

# 2. 加载 launchd 守护（自动启动服务）
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.jomoo.seat.service.plist

# 3. 首次运行时 macOS 会弹出蓝牙权限弹窗，点击允许
#    若未弹窗：系统设置 → 隐私与安全性 → 蓝牙 → 勾选 Python

# 4. 确认服务运行
launchctl list | grep jomoo
tail -f /Volumes/ACASIS/home/JOMOO/logs/service.log
```

## BLE 协议

基于开源项目 [sxz799/jomoo_sq9650_ble](https://github.com/sxz799/jomoo_sq9650_ble) 逆向的私有协议：

| 参数 | 值 |
|------|-----|
| Service UUID | `0000ffe0-0000-1000-8000-00805f9b34fb` |
| Characteristic UUID | `0000ffe1-0000-1000-8000-00805f9b34fb` |
| 帧格式 | `FC <SUM> 01 00 00 00 <CMD> [<SUB>] FC` |
| 校验和 | `SUM = sum(frame[2..-2]) & 0xFF` |

座温指令：

| 档位 | CMD | SUB | 完整帧 |
|------|-----|-----|--------|
| 常温(关) | 0x3C | 0x00 | `FC 3D 01 00 00 00 3C 00 FC` |
| 中温 | 0x3C | 0x03 | `FC 40 01 00 00 00 3C 03 FC` |
| 高温 | 0x3C | 0x05 | `FC 42 01 00 00 00 3C 05 FC` |

## 注意事项

- **蓝牙单连接**：BLE 同一时间仅允许一个主机连接。若定时触发时手机正在小程序连接界面，当次会扫描超时，服务会自动重试（默认 3 次）。
- **防休眠**：系统设置 → 节能 → 开启「显示器关闭时防止自动进入睡眠」，避免夜间蓝牙不可用。
- **外挂卷**：服务依赖外挂卷 `/Volumes/ACASIS`，启动器会等待最长 120 秒。若卷始终未挂载，launchd 会在 10 秒后重试。
