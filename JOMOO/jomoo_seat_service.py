#!/usr/bin/env python3
"""九牧 SQ9650 座温 BLE 定时守护服务.

单进程长驻服务，由 launchd 守护（KeepAlive + RunAtLoad），开机自启、崩溃自恢复。
内置调度器，根据 config.json 中的时间表自动下发 BLE 座温指令。

特性：
- 工作日 (周一~五) / 周末 (周六日) 独立时间表
- 全局 enabled 开关（关闭时自动下发常温指令）
- SIGHUP 热更新 / config.json 文件变更自动检测

协议源自 https://github.com/sxz799/jomoo_sq9650_ble
"""

from __future__ import annotations

import asyncio
import json
import logging
import logging.handlers
import signal
import sys
from dataclasses import dataclass, field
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

WEEKDAY_NAMES = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"]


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


@dataclass
class ScheduleConfig:
    enabled: bool = True
    weekday: list[ScheduleEntry] = field(default_factory=list)  # 周一~五
    weekend: list[ScheduleEntry] = field(default_factory=list)  # 周六日
    ble: BleConfig = field(default_factory=BleConfig)


def _parse_entries(raw_list: list[dict[str, Any]]) -> list[ScheduleEntry]:
    entries = [
        ScheduleEntry(
            hour=s["hour"], minute=s["minute"],
            mode=s["mode"], label=s.get("label", ""),
        )
        for s in raw_list
    ]
    entries.sort(key=lambda e: (e.hour, e.minute))
    return entries


def load_config() -> ScheduleConfig:
    with open(CONFIG_PATH, encoding="utf-8") as f:
        raw: dict[str, Any] = json.load(f)

    enabled = raw.get("enabled", True)

    schedule_raw = raw.get("schedule", {})

    # 兼容旧格式：schedule 为数组时视为全周统一时间表
    if isinstance(schedule_raw, list):
        entries = _parse_entries(schedule_raw)
        weekday = entries
        weekend = list(entries)
    else:
        weekday = _parse_entries(schedule_raw.get("weekday", []))
        weekend = _parse_entries(schedule_raw.get("weekend", []))

    if not weekday and not weekend:
        raise ValueError("config.json 中 weekday 和 weekend 时间表均为空")

    ble_raw = raw.get("ble", {})
    ble = BleConfig(
        device_prefix=ble_raw.get("device_prefix", "JOMOO_SMART"),
        scan_timeout=ble_raw.get("scan_timeout", 15.0),
        connect_timeout=ble_raw.get("connect_timeout", 15.0),
        max_retries=ble_raw.get("max_retries", 3),
        retry_delay=ble_raw.get("retry_delay", 5.0),
    )
    return ScheduleConfig(enabled=enabled, weekday=weekday, weekend=weekend, ble=ble)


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

    fh = logging.handlers.TimedRotatingFileHandler(
        LOG_DIR / "service.log", when="midnight", backupCount=30, encoding="utf-8",
    )
    fh.setLevel(logging.DEBUG)
    fh.setFormatter(fmt)
    logger.addHandler(fh)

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

def _entries_for_date(cfg: ScheduleConfig, dt: datetime) -> list[ScheduleEntry]:
    """返回指定日期适用的时间表（周一~五 → weekday，周六日 → weekend）."""
    if dt.weekday() < 5:
        return cfg.weekday
    return cfg.weekend


def _entries_for_date_label(dt: datetime) -> str:
    return "工作日" if dt.weekday() < 5 else "周末"


def _find_next(cfg: ScheduleConfig, now: datetime) -> tuple[ScheduleEntry, datetime] | None:
    """在未来 7 天内找到最近的下一个触发点，跨日自动切换时间表."""
    for day_offset in range(8):
        check_date = now + timedelta(days=day_offset)
        entries = _entries_for_date(cfg, check_date)
        if not entries:
            continue
        for entry in entries:
            fire_at = check_date.replace(
                hour=entry.hour, minute=entry.minute, second=0, microsecond=0,
            )
            if day_offset > 0:
                fire_at = fire_at.replace(
                    year=check_date.year, month=check_date.month, day=check_date.day,
                )
            if fire_at > now:
                return entry, fire_at
    return None


def _current_expected_mode(cfg: ScheduleConfig, now: datetime) -> ScheduleEntry | None:
    """根据当前时间判断应处于哪个档位.

    优先查今天已过的最晚条目；若今天无已过条目（如凌晨），
    回溯最多 7 天找到最近一个已过的条目。
    """
    for day_offset in range(8):
        check_date = now - timedelta(days=day_offset)
        entries = _entries_for_date(cfg, check_date)
        if not entries:
            continue

        if day_offset == 0:
            now_time = now.time()
            for entry in reversed(entries):
                if entry.time <= now_time:
                    return entry
        else:
            return entries[-1]  # 前一天的最后一条

    return None


def _format_schedule_table(entries: list[ScheduleEntry], title: str) -> str:
    if not entries:
        return f"  {title}: (空)"
    lines = [
        f"  {title}:",
        "  ┌─────────┬──────────┬────────────┐",
        "  │  时间   │   档位   │    标签    │",
        "  ├─────────┼──────────┼────────────┤",
    ]
    for e in entries:
        lines.append(f"  │  {e.hour:02d}:{e.minute:02d}  │ {e.mode_text:^8s} │ {e.label:^10s} │")
    lines.append("  └─────────┴──────────┴────────────┘")
    return "\n".join(lines)


def _format_full_schedule(cfg: ScheduleConfig) -> str:
    parts = [
        f"  全局开关: {'✅ 已启用' if cfg.enabled else '⛔ 已禁用'}",
        _format_schedule_table(cfg.weekday, "工作日 (周一~五)"),
        _format_schedule_table(cfg.weekend, "周末 (周六~日)"),
    ]
    return "\n".join(parts)


class ServiceState:
    """可变服务状态，支持热更新."""

    def __init__(self, cfg: ScheduleConfig) -> None:
        self.cfg = cfg
        self.reload_event = asyncio.Event()
        self._config_mtime: float = 0.0
        self._update_mtime()

    def _update_mtime(self) -> None:
        try:
            self._config_mtime = CONFIG_PATH.stat().st_mtime
        except OSError:
            pass

    def check_file_changed(self) -> bool:
        try:
            current = CONFIG_PATH.stat().st_mtime
        except OSError:
            return False
        return current != self._config_mtime

    def reload(self, log: logging.Logger) -> bool:
        """重新加载配置，成功返回 True."""
        try:
            new_cfg = load_config()
        except Exception as exc:
            log.error("🔴 热更新失败，配置无效: %s（继续使用旧配置）", exc)
            return False

        old_enabled = self.cfg.enabled
        self.cfg = new_cfg
        self._update_mtime()

        log.info("🔄 配置已热更新:\n%s", _format_full_schedule(new_cfg))
        if old_enabled != new_cfg.enabled:
            log.info(
                "⚡ 全局开关变更: %s → %s",
                "启用" if old_enabled else "禁用",
                "启用" if new_cfg.enabled else "禁用",
            )
        return True

    def request_reload(self) -> None:
        self.reload_event.set()


async def run_scheduler(state: ServiceState, log: logging.Logger) -> None:
    """主调度循环."""
    log.info("=" * 60)
    log.info("九牧 SQ9650 座温定时服务启动")
    log.info("配置文件: %s", CONFIG_PATH)
    log.info("热更新: SIGHUP 信号 / config.json 文件变更自动检测")
    log.info("时间表:\n%s", _format_full_schedule(state.cfg))

    # 启动时同步
    await _sync_current_mode(state, log)

    while True:
        # ── 全局开关检查 ──
        if not state.cfg.enabled:
            log.info("⛔ 全局开关已关闭，服务待机中（等待热更新重新启用）...")
            await _wait_for_reload(state, log)
            if state.cfg.enabled:
                log.info("✅ 全局开关已重新启用，恢复调度...")
                await _sync_current_mode(state, log)
            continue

        # ── 计算下一任务 ──
        now = datetime.now()
        result = _find_next(state.cfg, now)

        if result is None:
            log.warning("未找到可调度的任务，等待配置更新...")
            await _wait_for_reload(state, log)
            continue

        entry, fire_at = result
        wait_secs = (fire_at - now).total_seconds()
        day_label = _entries_for_date_label(fire_at)
        day_name = WEEKDAY_NAMES[fire_at.weekday()]

        log.info(
            "⏳ 下一任务: %s %s %02d:%02d %s [%s]，距现在 %s",
            fire_at.strftime("%m-%d"), day_name, entry.hour, entry.minute,
            entry.label, entry.mode_text, _format_duration(wait_secs),
        )

        # ── 等待循环 ──
        reloaded = await _wait_until(state, log, fire_at, entry)

        if reloaded:
            if not state.cfg.enabled:
                log.info("⛔ 热更新后全局开关已关闭，下发常温关闭指令...")
                await ble_send("off", state.cfg.ble, log)
            else:
                await _sync_current_mode(state, log)
            continue

        # ── 触发执行 ──
        if not state.cfg.enabled:
            continue

        log.info(
            "🔔 触发: %s %02d:%02d %s → %s",
            day_name, entry.hour, entry.minute, entry.label, entry.mode_text,
        )
        await ble_send(entry.mode, state.cfg.ble, log)

        # 执行后输出时间表状态
        _log_schedule_status(state.cfg, log, entry)

        await asyncio.sleep(1)


async def _sync_current_mode(state: ServiceState, log: logging.Logger) -> None:
    """同步到当前时间应处于的档位."""
    if not state.cfg.enabled:
        return
    now = datetime.now()
    current = _current_expected_mode(state.cfg, now)
    day_label = _entries_for_date_label(now)
    if current is not None:
        log.info(
            "当前 %s %s %s，应处于 [%s]（来自 %02d:%02d %s），立即同步...",
            day_label, WEEKDAY_NAMES[now.weekday()], now.strftime("%H:%M"),
            current.mode_text, current.hour, current.minute, current.label,
        )
        await ble_send(current.mode, state.cfg.ble, log)
    else:
        log.info("当前时间段无对应档位，跳过同步。")


async def _wait_for_reload(state: ServiceState, log: logging.Logger) -> None:
    """阻塞等待直到收到热更新信号或检测到文件变更."""
    while True:
        state.reload_event.clear()
        try:
            await asyncio.wait_for(state.reload_event.wait(), timeout=3600.0)
            log.info("📨 收到重载信号")
            state.reload(log)
            return
        except asyncio.TimeoutError:
            if state.check_file_changed():
                log.info("📄 检测到 config.json 文件变更")
                state.reload(log)
                return


async def _wait_until(
    state: ServiceState, log: logging.Logger,
    fire_at: datetime, entry: ScheduleEntry,
) -> bool:
    """等待到目标时间，返回是否中途被热更新中断."""
    while True:
        now = datetime.now()
        remaining = (fire_at - now).total_seconds()
        if remaining <= 0:
            return False

        sleep_duration = min(remaining, 3600.0)
        if sleep_duration > 60:
            log.debug(
                "💤 等待中... 距 %02d:%02d 还剩 %s",
                entry.hour, entry.minute, _format_duration(remaining),
            )

        state.reload_event.clear()
        try:
            await asyncio.wait_for(state.reload_event.wait(), timeout=sleep_duration)
            log.info("📨 收到重载信号")
            state.reload(log)
            return True
        except asyncio.TimeoutError:
            pass

        if state.check_file_changed():
            log.info("📄 检测到 config.json 文件变更")
            state.reload(log)
            return True


def _log_schedule_status(
    cfg: ScheduleConfig, log: logging.Logger, just_ran: ScheduleEntry | None = None,
) -> None:
    now = datetime.now()
    today_entries = _entries_for_date(cfg, now)
    day_label = _entries_for_date_label(now)

    log.info("── 今日（%s %s）时间表状态 ──", day_label, WEEKDAY_NAMES[now.weekday()])
    if not today_entries:
        log.info("  (无计划)")
    else:
        for e in today_entries:
            fire = now.replace(hour=e.hour, minute=e.minute, second=0, microsecond=0)
            if fire <= now:
                status = "✓ 已过" if e is not just_ran else "✓ 刚执行"
            else:
                status = f"… 待执行（{_format_duration((fire - now).total_seconds())}后）"
            log.info(
                "  %02d:%02d %s [%s] %s", e.hour, e.minute, e.label, e.mode_text, status,
            )

    nxt = _find_next(cfg, now)
    if nxt:
        ne, nt = nxt
        log.info(
            "  ▸ 下一任务: %s %s %02d:%02d %s",
            nt.strftime("%m-%d"), WEEKDAY_NAMES[nt.weekday()],
            ne.hour, ne.minute, ne.label,
        )
    log.info("─" * 40)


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
        cfg = load_config()
    except Exception as exc:
        log.error("加载配置失败: %s", exc)
        sys.exit(1)

    state = ServiceState(cfg)
    loop = asyncio.new_event_loop()

    def _shutdown(sig: signal.Signals) -> None:
        log.info("收到信号 %s，服务即将退出...", sig.name)
        for task in asyncio.all_tasks(loop):
            task.cancel()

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
