#!/usr/bin/env python3
"""九牧 SQ9650 座温 BLE 定时守护服务.

单进程长驻服务，由 launchd 守护（KeepAlive + RunAtLoad），开机自启、崩溃自恢复。
内置调度器，根据 config.json 中的时间表自动下发 BLE 座温指令。

协议源自 https://github.com/sxz799/jomoo_sq9650_ble
"""

from __future__ import annotations

import asyncio
import json
import logging
import logging.handlers
import os
import signal
import sys
from dataclasses import dataclass
from datetime import datetime, time as dtime, timedelta
from pathlib import Path
from typing import Any

from bleak import BleakClient, BleakScanner

# ═══════════════════════════════════════════════════════════
# BLE 协议层（与开源仓库 protocol.py 一致）
# ═══════════════════════════════════════════════════════════

SERVICE_UUID = "0000ffe0-0000-1000-8000-00805f9b34fb"
WRITE_UUID = "0000ffe1-0000-1000-8000-00805f9b34fb"

SEAT_TEMP_MAP: dict[int, str] = {0: "常温", 3: "中温", 5: "高温"}
MODE_LABEL: dict[str, str] = {"off": "常温(关)", "mid": "中温", "high": "高温"}


def _build(cmd: int, *values: int) -> bytes:
    """构造 BLE 指令帧: FC <SUM> 01 00 00 00 <CMD> [<SUB> <VAL>] FC."""
    frame = bytearray((0xFC, 0x00, 0x01, 0x00, 0x00, 0x00, cmd, *values, 0xFC))
    frame[1] = sum(frame[2:-1]) & 0xFF
    return bytes(frame)


COMMANDS: dict[str, bytes] = {
    "off":  _build(60, 0),   # 常温（关闭加热）
    "mid":  _build(60, 3),   # 中温
    "high": _build(60, 5),   # 高温
}

QUERY_STATE = _build(17, 0)


def _parse_seat_temp(frame: bytes) -> str | None:
    """从 0x30 状态上报帧中解析座温档位."""
    if len(frame) < 26 or frame[0] != 0xFC or frame[6] != 0x30:
        return None
    raw = (frame[7 + 10] >> 3) & 0x07
    return SEAT_TEMP_MAP.get(raw, f"未知({raw})")


# ═══════════════════════════════════════════════════════════
# 配置
# ═══════════════════════════════════════════════════════════

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "config.json"
LOG_DIR = BASE_DIR / "logs"


@dataclass
class ScheduleEntry:
    hour: int
    minute: int
    mode: str
    label: str

    @property
    def time(self) -> dtime:
        return dtime(self.hour, self.minute)

    @property
    def mode_text(self) -> str:
        return MODE_LABEL.get(self.mode, self.mode)


@dataclass
class BleConfig:
    device_prefix: str = "JOMOO_SMART"
    scan_timeout: float = 15.0
    connect_timeout: float = 15.0
    max_retries: int = 3
    retry_delay: float = 5.0


def load_config() -> tuple[list[ScheduleEntry], BleConfig]:
    with open(CONFIG_PATH, encoding="utf-8") as f:
        raw: dict[str, Any] = json.load(f)

    entries = [
        ScheduleEntry(
            hour=s["hour"], minute=s["minute"],
            mode=s["mode"], label=s.get("label", ""),
        )
        for s in raw.get("schedule", [])
    ]
    if not entries:
        raise ValueError("config.json 中 schedule 为空")

    entries.sort(key=lambda e: (e.hour, e.minute))

    ble_raw = raw.get("ble", {})
    ble = BleConfig(
        device_prefix=ble_raw.get("device_prefix", "JOMOO_SMART"),
        scan_timeout=ble_raw.get("scan_timeout", 15.0),
        connect_timeout=ble_raw.get("connect_timeout", 15.0),
        max_retries=ble_raw.get("max_retries", 3),
        retry_delay=ble_raw.get("retry_delay", 5.0),
    )
    return entries, ble


# ═══════════════════════════════════════════════════════════
# 日志
# ═══════════════════════════════════════════════════════════

def setup_logging() -> logging.Logger:
    LOG_DIR.mkdir(exist_ok=True)

    logger = logging.getLogger("jomoo")
    logger.setLevel(logging.DEBUG)

    fmt = logging.Formatter(
        "%(asctime)s [%(levelname)s] %(message)s", datefmt="%Y-%m-%d %H:%M:%S",
    )

    # 按天轮转，保留 30 天
    fh = logging.handlers.TimedRotatingFileHandler(
        LOG_DIR / "service.log", when="midnight", backupCount=30, encoding="utf-8",
    )
    fh.setLevel(logging.DEBUG)
    fh.setFormatter(fmt)
    logger.addHandler(fh)

    # stderr（launchd 会捕获到 service.err）
    sh = logging.StreamHandler(sys.stderr)
    sh.setLevel(logging.INFO)
    sh.setFormatter(fmt)
    logger.addHandler(sh)

    return logger


# ═══════════════════════════════════════════════════════════
# BLE 控制层
# ═══════════════════════════════════════════════════════════

async def ble_send(mode: str, cfg: BleConfig, log: logging.Logger) -> bool:
    """扫描 → 连接 → 下发座温指令 → 验证 → 断开，返回是否成功."""
    if mode not in COMMANDS:
        log.error("不支持的档位: %s，可选: %s", mode, "/".join(COMMANDS))
        return False

    cmd_frame = COMMANDS[mode]

    for attempt in range(1, cfg.max_retries + 1):
        try:
            log.info(
                "[尝试 %d/%d] 扫描 %s* ...", attempt, cfg.max_retries, cfg.device_prefix,
            )
            device = await BleakScanner.find_device_by_filter(
                lambda d, _ad: d.name is not None and d.name.startswith(cfg.device_prefix),
                timeout=cfg.scan_timeout,
            )
            if device is None:
                raise RuntimeError("未扫描到设备，请确认马桶通电且蓝牙未被占用")

            log.info("发现设备: %s (%s)", device.name, device.address)

            verified_temp: str | None = None

            def on_notify(_ch: int, data: bytearray) -> None:
                nonlocal verified_temp
                temp = _parse_seat_temp(bytes(data))
                if temp is not None:
                    verified_temp = temp

            async with BleakClient(device, timeout=cfg.connect_timeout) as client:
                await client.start_notify(WRITE_UUID, on_notify)
                await client.write_gatt_char(WRITE_UUID, cmd_frame, response=False)
                await asyncio.sleep(0.3)
                await client.write_gatt_char(WRITE_UUID, QUERY_STATE, response=False)
                await asyncio.sleep(1.0)
                await client.stop_notify(WRITE_UUID)

            if verified_temp is not None:
                log.info("✅ 座温已切换为 [%s]（状态帧验证通过）", verified_temp)
            else:
                log.info("✅ 指令已下发（设备未返回状态帧，请手动确认）")
            return True

        except Exception as exc:
            log.warning("第 %d 次尝试失败: %s", attempt, exc)
            if attempt < cfg.max_retries:
                log.info("%.0f 秒后重试...", cfg.retry_delay)
                await asyncio.sleep(cfg.retry_delay)

    log.error("❌ 经 %d 次重试仍失败", cfg.max_retries)
    return False


# ═══════════════════════════════════════════════════════════
# 调度器
# ═══════════════════════════════════════════════════════════

def _next_occurrence(entry: ScheduleEntry, now: datetime) -> datetime:
    """计算某个 ScheduleEntry 的下一次触发时间."""
    target_today = now.replace(
        hour=entry.hour, minute=entry.minute, second=0, microsecond=0,
    )
    if target_today > now:
        return target_today
    return target_today + timedelta(days=1)


def _find_next(entries: list[ScheduleEntry], now: datetime) -> tuple[ScheduleEntry, datetime]:
    """从所有条目中找出最近的下一次触发."""
    best_entry = entries[0]
    best_time = _next_occurrence(entries[0], now)
    for entry in entries[1:]:
        t = _next_occurrence(entry, now)
        if t < best_time:
            best_entry = entry
            best_time = t
    return best_entry, best_time


def _current_expected_mode(entries: list[ScheduleEntry], now: datetime) -> ScheduleEntry | None:
    """根据当前时间判断应处于哪个档位（最近一个已过时间点的 mode）."""
    now_time = now.time()
    past: ScheduleEntry | None = None
    for entry in reversed(entries):
        if entry.time <= now_time:
            past = entry
            break
    if past is None:
        past = entries[-1]
    return past


def _format_schedule_table(entries: list[ScheduleEntry]) -> str:
    lines = ["┌─────────┬──────────┬────────────┐",
             "│  时间   │   档位   │    标签    │",
             "├─────────┼──────────┼────────────┤"]
    for e in entries:
        lines.append(f"│  {e.hour:02d}:{e.minute:02d}  │ {e.mode_text:^8s} │ {e.label:^10s} │")
    lines.append("└─────────┴──────────┴────────────┘")
    return "\n".join(lines)


class ServiceState:
    """可变服务状态，支持热更新."""

    def __init__(self, entries: list[ScheduleEntry], ble_cfg: BleConfig) -> None:
        self.entries = entries
        self.ble_cfg = ble_cfg
        self.reload_event = asyncio.Event()
        self._config_mtime: float = 0.0
        self._update_mtime()

    def _update_mtime(self) -> None:
        try:
            self._config_mtime = CONFIG_PATH.stat().st_mtime
        except OSError:
            pass

    def check_file_changed(self) -> bool:
        """检测 config.json 文件是否被修改."""
        try:
            current = CONFIG_PATH.stat().st_mtime
        except OSError:
            return False
        return current != self._config_mtime

    def reload(self, log: logging.Logger) -> bool:
        """重新加载配置，成功返回 True."""
        try:
            new_entries, new_ble = load_config()
        except Exception as exc:
            log.error("🔴 热更新失败，配置无效: %s（继续使用旧配置）", exc)
            return False

        old_table = _format_schedule_table(self.entries)
        new_table = _format_schedule_table(new_entries)

        self.entries = new_entries
        self.ble_cfg = new_ble
        self._update_mtime()

        if old_table != new_table:
            log.info("🔄 配置已热更新，新时间表:\n%s", new_table)
        else:
            log.info("🔄 配置已重新加载（时间表未变，BLE 参数可能已更新）")
        return True

    def request_reload(self) -> None:
        """设置 reload 事件，唤醒调度循环."""
        self.reload_event.set()


async def run_scheduler(
    state: ServiceState, log: logging.Logger,
) -> None:
    """主调度循环：计算下一触发时间 → sleep → 执行 → 循环.

    支持热更新：
    - SIGHUP 信号触发立即重载
    - 每次心跳自动检测 config.json 文件变更
    两种方式均会中断当前等待，立即用新配置重新计算调度。
    """
    log.info("=" * 60)
    log.info("九牧 SQ9650 座温定时服务启动")
    log.info("配置文件: %s", CONFIG_PATH)
    log.info("热更新: 支持 SIGHUP 信号 / config.json 文件变更自动检测")
    log.info("时间表:\n%s", _format_schedule_table(state.entries))

    # 启动时立即同步到当前应处于的档位
    now = datetime.now()
    current = _current_expected_mode(state.entries, now)
    if current is not None:
        log.info(
            "当前时间 %s，应处于 [%s] 档位（来自 %02d:%02d %s），立即同步...",
            now.strftime("%H:%M"), current.mode_text,
            current.hour, current.minute, current.label,
        )
        await ble_send(current.mode, state.ble_cfg, log)

    # 进入调度循环
    while True:
        now = datetime.now()
        entry, fire_at = _find_next(state.entries, now)
        wait_secs = (fire_at - now).total_seconds()

        log.info(
            "⏳ 下一任务: %02d:%02d %s [%s]，距现在 %s",
            entry.hour, entry.minute, entry.label, entry.mode_text,
            _format_duration(wait_secs),
        )

        # 等待循环：每小时心跳 + 文件变更检测 + reload 事件监听
        reloaded = False
        while True:
            now = datetime.now()
            remaining = (fire_at - now).total_seconds()
            if remaining <= 0:
                break

            sleep_duration = min(remaining, 3600.0)
            if sleep_duration > 60:
                log.debug(
                    "💤 等待中... 距 %02d:%02d 还剩 %s",
                    entry.hour, entry.minute, _format_duration(remaining),
                )

            # 同时等待 sleep 超时 或 reload 事件
            state.reload_event.clear()
            try:
                await asyncio.wait_for(state.reload_event.wait(), timeout=sleep_duration)
                # reload 事件触发
                log.info("📨 收到重载信号")
                state.reload(log)
                reloaded = True
                break
            except asyncio.TimeoutError:
                pass

            # 心跳时检测文件变更
            if state.check_file_changed():
                log.info("📄 检测到 config.json 文件变更")
                state.reload(log)
                reloaded = True
                break

        if reloaded:
            # 配置已更新，重新判断当前档位并同步
            now = datetime.now()
            current = _current_expected_mode(state.entries, now)
            if current is not None:
                log.info(
                    "热更新后同步档位: 当前应处于 [%s]（来自 %02d:%02d %s）",
                    current.mode_text, current.hour, current.minute, current.label,
                )
                await ble_send(current.mode, state.ble_cfg, log)
            continue  # 回到外层循环，用新配置重新计算下一任务

        log.info(
            "🔔 触发: %02d:%02d %s → %s",
            entry.hour, entry.minute, entry.label, entry.mode_text,
        )
        await ble_send(entry.mode, state.ble_cfg, log)

        # 执行完毕后输出全部时间表状态
        now = datetime.now()
        log.info("── 当前时间表状态 ──")
        for e in state.entries:
            nxt = _next_occurrence(e, now)
            tag = "（刚执行）" if e is entry else ""
            log.info(
                "  %02d:%02d %s [%s] → 下次: %s %s",
                e.hour, e.minute, e.label, e.mode_text,
                nxt.strftime("%m-%d %H:%M"), tag,
            )
        log.info("─" * 40)

        # 避免同一秒重复触发
        await asyncio.sleep(1)


def _format_duration(seconds: float) -> str:
    h = int(seconds) // 3600
    m = (int(seconds) % 3600) // 60
    if h > 0:
        return f"{h}小时{m}分钟"
    return f"{m}分钟"


# ═══════════════════════════════════════════════════════════
# 入口
# ═══════════════════════════════════════════════════════════

def main() -> None:
    log = setup_logging()

    try:
        entries, ble_cfg = load_config()
    except Exception as exc:
        log.error("加载配置失败: %s", exc)
        sys.exit(1)

    state = ServiceState(entries, ble_cfg)

    loop = asyncio.new_event_loop()

    # SIGTERM / SIGINT → 优雅退出
    def _shutdown(sig: signal.Signals) -> None:
        log.info("收到信号 %s，服务即将退出...", sig.name)
        for task in asyncio.all_tasks(loop):
            task.cancel()

    # SIGHUP → 热更新配置（不中断服务）
    def _reload(_sig: signal.Signals) -> None:
        log.info("收到 SIGHUP 信号，触发配置热更新...")
        state.request_reload()

    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, _shutdown, sig)
    loop.add_signal_handler(signal.SIGHUP, _reload, signal.SIGHUP)

    try:
        loop.run_until_complete(run_scheduler(state, log))
    except asyncio.CancelledError:
        log.info("服务已停止。")
    except KeyboardInterrupt:
        log.info("服务被中断。")
    finally:
        loop.close()


if __name__ == "__main__":
    main()
