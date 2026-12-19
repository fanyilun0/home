# 九牧 SQ9650 轻智能马桶座温定时控制实施文档（Mac mini 原生方案）

## 1. 方案概述

* **核心目标**：为仅支持微信小程序低功耗蓝牙（BLE）手动控制的九牧轻智能马桶 SQ9650，增加按时间自动开启/关闭座圈加热及调节档位（常温/中温/高温）的能力。
* **技术路线**：在 7×24 小时运行的 Mac mini 上，使用 macOS 原生 Python（`bleak` 蓝牙库）直接调用本机蓝牙下发 BLE 指令，并通过 macOS `launchd` 实现系统级定时调度。
* **方案优势**：
  * **零硬件成本**：复用现有 Mac mini 蓝牙，无需采购 ESP32 或蓝牙网关。
  * **绕开 Docker 限制**：直接运行在宿主机，规避 macOS 下 Docker 虚拟机无法直通蓝牙的问题。
  * **不抢占连接**：脚本采用“扫描 → 连接 → 下发指令 → 立即断开”的短连接模式，不影响日常手机贴 NFC 使用微信小程序。

---

## 2. 环境与前置条件

| 项目 | 要求 / 现状 | 验证状态 |
| :--- | :--- | :--- |
| **宿主机** | 7×24 小时开机的 Mac mini（隔壁书房） | 已就绪 |
| **目标设备** | 九牧轻智能马桶 SQ9650（支持常温、中温、高温三档） | 已就绪 |
| **蓝牙信号** | 可搜到 `JOMOO_SMART` 前缀广播，RSSI 强于 -80 dBm | 已实测（-70 dBm，稳定） |
| **依赖软件** | Git、Python 3、macOS 系统蓝牙权限 | 实施时配置 |

---

## 3. 实施步骤

### 步骤一：拉取开源协议并提取指令

复用开源项目 `sxz799/jomoo_sq9650_ble` 中已逆向的 BLE 协议定义，创建工作目录并拉取代码：

```bash
mkdir -p ~/jomoo-auto && cd ~/jomoo-auto
git clone https://github.com/sxz799/jomoo_sq9650_ble.git
```

查看以下文件并记录关键参数：
* 文件路径：`custom_components/jomoo_sq9650_ble/protocol.py` 与 `const.py`
* 需提取的 4 项参数：
  1. **写特征 UUID**（主控服务通常在 `0000ffe0-...` 下）
  2. **常温（关闭）** 十六进制指令帧
  3. **中温** 十六进制指令帧
  4. **高温** 十六进制指令帧

---

### 步骤二：搭建独立 Python 虚拟环境

在工作目录中创建虚拟环境并安装 `bleak` 库：

```bash
cd ~/jomoo-auto
python3 -m venv .venv
source .venv/bin/activate
pip install bleak
```

**验证**：执行 `python3 -c "import bleak; print(bleak.__version__)"`，正常输出版本号即表示安装成功。

---

### 步骤三：编写控制脚本 `seat_control.py`

在 `~/jomoo-auto/seat_control.py` 中创建脚本，并将顶部的 `WRITE_UUID` 和 `COMMANDS` 替换为步骤一提取的实际值：

```python
import asyncio
import sys
from datetime import datetime
from bleak import BleakScanner, BleakClient

DEVICE_PREFIX = "JOMOO_SMART"
# TODO: 替换为 protocol.py / const.py 中的实际写特征 UUID 和十六进制指令
WRITE_UUID = "0000ffe1-0000-1000-8000-00805f9b34fb"
COMMANDS = {
    "off": bytes.fromhex("替换为常温关闭HEX"),
    "mid": bytes.fromhex("替换为中温HEX"),
    "high": bytes.fromhex("替换为高温HEX"),
}

async def set_seat_temp(mode: str):
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    if mode not in COMMANDS:
        print(f"[{now}] 不支持的档位: {mode}，可选: off / mid / high")
        sys.exit(1)

    print(f"[{now}] 正在扫描设备 ({DEVICE_PREFIX})...")
    device = await BleakScanner.find_device_by_filter(
        lambda d, ad: d.name and d.name.startswith(DEVICE_PREFIX),
        timeout=15.0,
    )
    if not device:
        print(f"[{now}] 未扫描到设备，请确认马桶通电且未被小程序占用。")
        sys.exit(1)

    async with BleakClient(device, timeout=15.0) as client:
        # 注：若 protocol.py 要求先开启 notify 或使用 response=True，按 client.py 调整此处
        await client.write_gatt_char(WRITE_UUID, COMMANDS[mode], response=False)
        await asyncio.sleep(0.5)
        print(f"[{now}] 已下发座温指令: {mode}，蓝牙连接已释放。")

if __name__ == "__main__":
    target = sys.argv[1] if len(sys.argv) > 1 else "mid"
    asyncio.run(set_seat_temp(target))
```

---

### 步骤四：蓝牙授权与手动联调

1. **手动执行测试**：
   ```bash
   ~/jomoo-auto/.venv/bin/python3 ~/jomoo-auto/seat_control.py mid
   ```
2. **授予蓝牙权限**：首次运行时在系统弹窗中点击**允许**；若未弹窗或报权限错误，前往 **系统设置 → 隐私与安全性 → 蓝牙**，手动勾选当前终端应用以及 `.venv/bin/python3` 对应的 Python 解释器。
3. **结果验证**：终端打印下发成功日志后，用手机贴 NFC 打开微信小程序确认座温档位已切换为“中温”（或体感确认座圈开始加热），随后再测试一次 `off` 档位。

---

### 步骤五：配置 `launchd` 定时任务

先执行 `whoami` 确认当前 macOS 用户名，并将下方配置中的 `YOUR_USERNAME` 替换为实际用户名。

#### 1. 创建定时开启任务（示例：每天 07:00 切中温）
保存为 `~/Library/LaunchAgents/com.jomoo.seat.on.plist`：

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>com.jomoo.seat.on</string>
    <key>ProgramArguments</key>
    <array>
        <string>/Users/YOUR_USERNAME/jomoo-auto/.venv/bin/python3</string>
        <string>/Users/YOUR_USERNAME/jomoo-auto/seat_control.py</string>
        <string>mid</string>
    </array>
    <key>StartCalendarInterval</key>
    <dict>
        <key>Hour</key>
        <integer>7</integer>
        <key>Minute</key>
        <integer>0</integer>
    </dict>
    <key>StandardOutPath</key>
    <string>/Users/YOUR_USERNAME/jomoo-auto/seat.log</string>
    <key>StandardErrorPath</key>
    <string>/Users/YOUR_USERNAME/jomoo-auto/seat.err</string>
</dict>
</plist>
```

#### 2. 创建定时关闭任务（示例：每天 23:30 切常温）
保存为 `~/Library/LaunchAgents/com.jomoo.seat.off.plist`：

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>com.jomoo.seat.off</string>
    <key>ProgramArguments</key>
    <array>
        <string>/Users/YOUR_USERNAME/jomoo-auto/.venv/bin/python3</string>
        <string>/Users/YOUR_USERNAME/jomoo-auto/seat_control.py</string>
        <string>off</string>
    </array>
    <key>StartCalendarInterval</key>
    <dict>
        <key>Hour</key>
        <integer>23</integer>
        <key>Minute</key>
        <integer>30</integer>
    </dict>
    <key>StandardOutPath</key>
    <string>/Users/YOUR_USERNAME/jomoo-auto/seat.log</string>
    <key>StandardErrorPath</key>
    <string>/Users/YOUR_USERNAME/jomoo-auto/seat.err</string>
</dict>
</plist>
```

#### 3. 加载并启用定时任务

```bash
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.jomoo.seat.on.plist
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.jomoo.seat.off.plist
```

#### 4. 防休眠设置
前往 **系统设置 → 节能**，开启 **显示器关闭时防止自动进入睡眠**，避免夜间系统休眠导致定时任务延迟或蓝牙调用失败。

---

## 4. 验收与常用运维命令

* **立即模拟触发后台任务（验证 `launchd` 权限与路径）**：
  ```bash
  launchctl kickstart -k gui/$(id -u)/com.jomoo.seat.on
  ```
* **查看执行日志与错误输出**：
  ```bash
  cat ~/jomoo-auto/seat.log
  cat ~/jomoo-auto/seat.err
  ```
* **修改时间或脚本参数后的重载流程**：
  ```bash
  launchctl bootout gui/$(id -u) ~/Library/LaunchAgents/com.jomoo.seat.on.plist
  launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.jomoo.seat.on.plist
  ```

---

## 5. 注意事项与后续扩展

* **蓝牙单连接冲突**：BLE 设备同一时间仅允许一个主机连接。若定时触发瞬间手机正停留在微信小程序连接界面，当次任务会扫描超时；后续可在脚本中增加 1~2 次失败重试逻辑提高容错。
* **多时段配置**：如需在一天内设置多个开关时段，可在 `StartCalendarInterval` 中使用 `<array>` 包含多个 `<dict>`，无需新建多个 plist 文件。
* **进阶联动（米家生态）**：若后续希望实现“离家自动关座温”“睡眠模式自动降档”等联动，可在 Mac mini 上通过 Python 虚拟环境原生安装 **Home Assistant Core**（不走 Docker），直接加载 `jomoo_sq9650_ble` 与小米官方 `Xiaomi Home` 插件，即可打通马桶与米家设备的自动化联动。