#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
System Dashboard + Fan/Power Controller (Raspberry Pi / Linux SBC)

Keeps existing features, plus:
- Correct network KB/s (time-based)
- Thread-safe shared state (lock + snapshot)
- Disk details table actually populates
- Live load avg updates
- Persist fan/power settings across restarts (AND apply them on boot)
- Reset temp min/max/avg button
- More robust CPU temp reading (sysfs fallback)
- Pi throttling/undervoltage status via vcgencmd get_throttled
- Avoid frequent cpupower governor subprocess calls (cooldown + only when changed)

ADDED (per request):
- Auto-detect DS18B20 (Dallas 1-Wire) sensor and read it as Battery Temp
- Show Battery Temp as text in UPS/Battery section
- Add Battery Temp chart (ECharts) in the UPS/Battery chart area
"""

import os
import json
import psutil
import subprocess
import time
import threading
import logging
import glob
import socket
import shutil
import re
from flask import Flask, jsonify, render_template_string, request

# -----------------------------------------------------------------------------
# LOGGING SETUP (file + stdout so systemd journal also gets logs)
# -----------------------------------------------------------------------------
LOG_PATH = os.environ.get("FAN_LOG_PATH", os.path.join(os.path.dirname(__file__), "dashboard.log"))
logger = logging.getLogger()
logger.setLevel(logging.INFO)

# Avoid duplicate handlers if systemd restarts quickly
if not logger.handlers:
    fmt = logging.Formatter('%(asctime)s:%(levelname)s:%(message)s')

    fh = logging.FileHandler(LOG_PATH)
    fh.setLevel(logging.INFO)
    fh.setFormatter(fmt)
    logger.addHandler(fh)

    sh = logging.StreamHandler()
    sh.setLevel(logging.INFO)
    sh.setFormatter(fmt)
    logger.addHandler(sh)

# -----------------------------------------------------------------------------
# SETTINGS PERSISTENCE
# -----------------------------------------------------------------------------
SETTINGS_PATH = os.environ.get("FAN_SETTINGS_PATH", os.path.join(os.path.dirname(__file__), "settings.json"))

# -----------------------------------------------------------------------------
# DHT sensor (auto backend)
# -----------------------------------------------------------------------------
DHT_TYPE_NAME = os.environ.get("DHT_TYPE", "DHT22").strip().upper()
DHT_PIN = int(os.environ.get("DHT_PIN", "21"))  # BCM pin number
DHT_BACKEND = None
DHT_OBJ = None      # CircuitPython object
DHT_SENSOR = None   # Legacy constant

# Prefer CircuitPython backend
try:
    # Ensure Blinka uses libgpiod (works on Pi 4/5 without pulseio)
    os.environ.setdefault("LIBGPIOD_FORCE_PIN_FACTORY", "1")
    import board  # type: ignore
    import adafruit_dht  # type: ignore

    _board_pin = getattr(board, f"D{DHT_PIN}")
    DHT_OBJ = adafruit_dht.DHT22(_board_pin, use_pulseio=False) if DHT_TYPE_NAME == "DHT22" else adafruit_dht.DHT11(_board_pin, use_pulseio=False)
    DHT_BACKEND = "circuitpython"
    logging.info(f"DHT backend: CircuitPython on BCM GPIO{DHT_PIN}")
except Exception as e:
    logging.warning(f"CircuitPython DHT unavailable: {e}")
    # Fallback to legacy Adafruit_DHT if present
    try:
        import Adafruit_DHT  # type: ignore
        DHT_SENSOR = Adafruit_DHT.DHT22 if DHT_TYPE_NAME == "DHT22" else Adafruit_DHT.DHT11
        DHT_BACKEND = "legacy"
        logging.info(f"DHT backend: Adafruit_DHT (legacy) on BCM GPIO{DHT_PIN}")
    except Exception as e2:
        logging.warning(f"No DHT backend available: {e2}")
        DHT_BACKEND = None

# -----------------------------------------------------------------------------
# UPS / BATTERY CONSTANTS
# -----------------------------------------------------------------------------
try:
    import smbus  # type: ignore
    bus = smbus.SMBus(1)
except Exception as e:
    logging.error("Failed to initialize smbus: " + str(e))
    bus = None

ADDR = 0x2D
LOW_VOL = 3150  # mV

# -----------------------------------------------------------------------------
# DS18B20 (Dallas 1-Wire) - Battery temp (AUTO-DETECT)
# -----------------------------------------------------------------------------
DS18B20_SYSFS_BASE = "/sys/bus/w1/devices"
DS18B20_GLOB = os.environ.get("DS18B20_GLOB", os.path.join(DS18B20_SYSFS_BASE, "28-*"))
DS18B20_ID = None
DS18B20_LAST_DETECT = 0.0
DS18B20_DETECT_EVERY_SEC = 30.0   # re-scan periodically if missing
DS18B20_RETRIES = 6               # CRC retries
DS18B20_RETRY_DELAY = 0.20        # seconds


def detect_ds18b20_id():
    """
    Auto-detect the first DS18B20 sensor in /sys/bus/w1/devices/28-*
    Returns sensor id like '28-xxxxxxxxxxxx' or None.
    """
    try:
        candidates = sorted(glob.glob(DS18B20_GLOB))
        for p in candidates:
            base = os.path.basename(p)
            # Guard: must have w1_slave
            if os.path.isfile(os.path.join(p, "w1_slave")):
                return base
    except Exception as e:
        logging.error(f"DS18B20 detect error: {e}")
    return None


def read_ds18b20(sensor_id: str):
    """
    Read DS18B20 from sysfs w1_slave. Returns (celsius, fahrenheit) or None if not ready.
    Retries are handled in the caller for CRC readiness.
    """
    slave = os.path.join(DS18B20_SYSFS_BASE, sensor_id, "w1_slave")
    try:
        with open(slave, "r") as f:
            lines = f.read().strip().splitlines()
        if len(lines) < 2:
            return None
        if "YES" not in lines[0]:
            return None
        # second line ends with t=xxxxx
        if "t=" not in lines[1]:
            return None
        t_raw = int(lines[1].split("t=")[-1])
        c = t_raw / 1000.0
        f = (c * 9.0 / 5.0) + 32.0
        return c, f
    except FileNotFoundError:
        return None
    except Exception as e:
        logging.error(f"DS18B20 read error ({sensor_id}): {e}")
        return None


def get_battery_temp_ds18b20():
    """
    Ensures we have a detected DS18B20 id, then reads it with CRC retries.
    Returns dict update: battery_temp_c, battery_temp_f, battery_temp_sensor (or None values if unavailable)
    """
    global DS18B20_ID, DS18B20_LAST_DETECT

    now = time.time()

    # Detect if unknown (or periodically re-check if missing)
    if not DS18B20_ID:
        if (now - DS18B20_LAST_DETECT) >= DS18B20_DETECT_EVERY_SEC:
            DS18B20_LAST_DETECT = now
            DS18B20_ID = detect_ds18b20_id()
            if DS18B20_ID:
                logging.info(f"DS18B20 detected: {DS18B20_ID}")
            else:
                return {"battery_temp_c": None, "battery_temp_f": None, "battery_temp_sensor": None}

    # Try reading with retries for CRC readiness
    for _ in range(DS18B20_RETRIES):
        val = read_ds18b20(DS18B20_ID)
        if val is not None:
            c, f = val
            return {"battery_temp_c": c, "battery_temp_f": f, "battery_temp_sensor": DS18B20_ID}
        time.sleep(DS18B20_RETRY_DELAY)

    # If we repeatedly fail, drop the sensor id so it can re-detect later
    logging.warning(f"DS18B20 CRC/read not ready for {DS18B20_ID}; will re-detect later")
    DS18B20_ID = None
    DS18B20_LAST_DETECT = now
    return {"battery_temp_c": None, "battery_temp_f": None, "battery_temp_sensor": None}

# -----------------------------------------------------------------------------
# CONFIGURATION OPTIONS
# -----------------------------------------------------------------------------
TEMP_LOW_F = 115
TEMP_HIGH_F = 140
TEMP_CRITICAL_F = 150

HYSTERESIS_F = 5.0
TARGET_MODE_SCALE = 3.0
AUTO_MODE_SPEED_FACTOR = 0.85

CPU_USAGE_THRESHOLD = 85
MEM_USAGE_THRESHOLD = 70

# SMART mode guardrails
SMART_MIN_TARGET_F = 82
SMART_MAX_TARGET_F = 110

# Monitor loop timing (seconds)
MONITOR_INTERVAL = float(os.environ.get("FAN_MONITOR_INTERVAL", "1.5"))
GOVERNOR_REFRESH_SEC = 60.0

# SMART power governor change cooldown (prevents cpupower spam)
SMART_POWER_COOLDOWN_SEC = 15.0

# -----------------------------------------------------------------------------
# APP
# -----------------------------------------------------------------------------
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
app = Flask(__name__, static_folder=os.path.join(BASE_DIR, "static"))


# -----------------------------------------------------------------------------
# SHARED DATA (thread-safe with lock)
# -----------------------------------------------------------------------------
data_lock = threading.Lock()

data = {
    "temp_c": 0.0,
    "temp_f": 32.0,
    "temp_min_f": None,
    "temp_max_f": None,
    "temp_sum_f": 0.0,
    "temp_count": 0,
    "temp_avg_f": 0.0,

    "fan_speed": 0,
    "fan_rpm": 0,
    "fan_mode": "automatic",
    "manual_speed": 0,
    "target_temp_f": 100.0,
    "display_target_temp_f": None,

    "ambient_temp_f": None,
    "ambient_humidity": None,

    "cpu_usage": 0,
    "mem_usage": 0,
    "disk_usage": 0,
    "disks_info": [],

    "net_upload": 0.0,
    "net_download": 0.0,
    "ssid": "",
    "ip_address": "",
    "hotspot_ip": "",
    "signal_strength": "",
    "uptime": "",
    "health_status": "OK",
    "top_processes": [],

    "power_mode": "low_power",
    "power_modes": {
        "high_performance": "performance",
        "balanced": "ondemand",
        "low_power": "powersave",
        "conservative": "conservative",
        "on_demand": "ondemand",
        "smart_power": "ondemand"
    },
    "available_governors": [],
    "current_freq": 0,
    "min_freq": 0,
    "max_freq": 0,
    "load1": 0,
    "load5": 0,
    "load15": 0,
    "system_power": 0,

    "fan_pwm_path": None,
    "fan_pwm_enable_path": None,

    # UPS/Battery keys (raw in mV, mA, mW)
    "battery_state": "N/A",
    "battery_voltage": 0,
    "battery_current": 0,
    "battery_percent": 0,
    "battery_remaining": 0,
    "vbus_voltage": 0,
    "vbus_current": 0,
    "vbus_power": 0,
    "cell_voltages": [],
    "time_to_empty": None,
    "time_to_full": None,

    # DS18B20 (battery temp)
    "battery_temp_c": None,
    "battery_temp_f": None,
    "battery_temp_sensor": None,

    # SMART explainers
    "smart_fan_reason": "",
    "smart_power_reason": "",

    # Pi throttling
    "throttled_raw": "N/A",
    "throttled_flags": []
}

def _snapshot():
    with data_lock:
        return dict(data)

def _update(d):
    with data_lock:
        data.update(d)

def _set(k, v):
    with data_lock:
        data[k] = v

# -----------------------------------------------------------------------------
# SETTINGS LOAD/SAVE
# -----------------------------------------------------------------------------
def load_settings():
    try:
        with open(SETTINGS_PATH, "r") as f:
            s = json.load(f)
        changed = {}
        for k in ("fan_mode", "manual_speed", "target_temp_f", "power_mode"):
            if k in s:
                changed[k] = s[k]
        if changed:
            _update(changed)
            logging.info(f"Loaded settings from {SETTINGS_PATH}: {changed}")
    except Exception as e:
        logging.info(f"No settings loaded (ok): {e}")

def save_settings():
    try:
        s = _snapshot()
        out = {k: s.get(k) for k in ("fan_mode", "manual_speed", "target_temp_f", "power_mode")}
        tmp = SETTINGS_PATH + ".tmp"
        with open(tmp, "w") as f:
            json.dump(out, f)
        os.replace(tmp, SETTINGS_PATH)
    except Exception as e:
        logging.error(f"Failed to save settings: {e}")

def reset_temp_stats():
    with data_lock:
        data["temp_min_f"] = None
        data["temp_max_f"] = None
        data["temp_sum_f"] = 0.0
        data["temp_count"] = 0
        data["temp_avg_f"] = 0.0

# -----------------------------------------------------------------------------
# PI 5 FAN (SYSFS) SETUP
# -----------------------------------------------------------------------------
def initialize_pwm():
    candidates = glob.glob("/sys/class/hwmon/hwmon*/pwm1")
    pwm_path = candidates[0] if candidates else None
    if not pwm_path:
        logging.error("Could not find /sys/class/hwmon/.../pwm1.")
        return
    enable_path = pwm_path.replace("pwm1", "pwm1_enable")
    try:
        with open(enable_path, "w") as f:
            f.write("1\n")
        logging.info(f"Set {enable_path} to manual mode (1).")
    except Exception as e:
        logging.error(f"Failed to set pwm1_enable=1 at {enable_path}: {e}")
        return
    _update({"fan_pwm_path": pwm_path, "fan_pwm_enable_path": enable_path})
    logging.info(f"Found fan PWM path at {pwm_path} (enable={enable_path})")

def write_fan_pwm(duty_percent: float):
    s = _snapshot()
    if not s.get("fan_pwm_path"):
        return
    duty_percent = max(0.0, min(float(duty_percent), 100.0))
    pwm_value = int((duty_percent / 100.0) * 255.0)
    try:
        with open(s["fan_pwm_path"], "w") as f:
            f.write(str(pwm_value))
    except Exception as e:
        logging.error(f"Error writing fan PWM value {pwm_value} to {s['fan_pwm_path']}: {e}")

def read_fan_rpm() -> int:
    candidates = glob.glob("/sys/class/hwmon/hwmon*/fan1_input")
    if candidates:
        try:
            with open(candidates[0], "r") as f:
                return int(f.read().strip())
        except Exception as e:
            logging.error("Error reading fan RPM: " + str(e))
    return 0

# -----------------------------------------------------------------------------
# HELPERS
# -----------------------------------------------------------------------------
def _has_cmd(cmd: str) -> bool:
    return shutil.which(cmd) is not None

def run_cpupower(args):
    """
    Runs cpupower with or without sudo depending on current UID.
    Avoids pointless sudo when already root.
    """
    if not _has_cmd("cpupower"):
        raise FileNotFoundError("cpupower not found")
    cmd = ["cpupower"] + args
    if os.geteuid() != 0:
        cmd = ["sudo"] + cmd
    return subprocess.run(cmd, check=True)

def get_available_governors():
    """
    Robustly parse cpupower output.
    Typical:
      'available cpufreq governors: performance powersave ondemand ...'
    """
    if not _has_cmd("cpupower"):
        return []
    try:
        out = subprocess.check_output(['cpupower', 'frequency-info', '--governors'], stderr=subprocess.STDOUT).decode(errors="ignore")
        # Try to find the "available ... governors:" section
        m = re.search(r'available.*?governors:\s*(.+)', out, re.IGNORECASE)
        if m:
            govs = m.group(1).strip().split()
            return [g.strip() for g in govs if g.strip()]
        # fallback: collect token-like words that look like governors
        tokens = re.findall(r'\b[a-z][a-z0-9_-]+\b', out.lower())
        # common governors (filter to plausible)
        common = {"performance","powersave","ondemand","conservative","schedutil","userspace"}
        picked = [t for t in tokens if t in common]
        return sorted(set(picked))
    except Exception as e:
        logging.error(f"Error retrieving governors: {e}")
        return []

def _fmt_uptime(seconds: float) -> str:
    """
    Day-aware uptime formatter:
      - <1 day: HH:MM:SS
      - >=1 day: Xd HH:MM:SS
    """
    s = int(max(0.0, float(seconds)))
    days, rem = divmod(s, 86400)
    hours, rem = divmod(rem, 3600)
    mins, secs = divmod(rem, 60)
    if days:
        return f"{days}d {hours:02}:{mins:02}:{secs:02}"
    return f"{hours:02}:{mins:02}:{secs:02}"

def get_uptime():
    # FIX: previous implementation wrapped at 24h (strftime+gmtime).
    # This keeps days visible (e.g., "1d 07:24:10").
    try:
        uptime_seconds = time.time() - psutil.boot_time()
        return _fmt_uptime(uptime_seconds)
    except Exception:
        # Fallback: /proc/uptime first field is seconds since boot
        try:
            with open("/proc/uptime", "r") as f:
                uptime_seconds = float(f.read().split()[0])
            return _fmt_uptime(uptime_seconds)
        except Exception:
            return _fmt_uptime(0)

def _likely_hotspot_ip(all_ifaces):
    for _, ip in all_ifaces.items():
        if ip.startswith("10.0.0."):
            return "10.0.0.1"
        if ip.startswith("192.168.4."):
            return "192.168.4.1"
        if ip.startswith("172.20."):
            return ip.rsplit(".", 1)[0] + ".1"
    return ""

def get_network_info():
    ssid = 'N/A'
    ip_addresses = {}
    signal_strength_percent = 'N/A'

    try:
        ssid_output = subprocess.check_output(['iwgetid', '--raw'], stderr=subprocess.STDOUT).decode(errors="ignore").strip()
        if ssid_output:
            ssid = ssid_output
    except Exception:
        pass

    # FIX: psutil.AF_INET is not reliable; use socket.AF_INET
    try:
        interfaces = psutil.net_if_addrs()
        for iface_name, iface_addresses in interfaces.items():
            for addr in iface_addresses:
                if addr.family == socket.AF_INET and not addr.address.startswith('127.'):
                    ip_addresses[iface_name] = addr.address
    except Exception as e:
        logging.error(f"Error retrieving interfaces: {e}")

    try:
        iwconfig_output = subprocess.check_output(['iwconfig'], stderr=subprocess.STDOUT).decode(errors="ignore")
        for line in iwconfig_output.split('\n'):
            if 'Signal level' in line:
                parts = line.strip().split('Signal level=')
                if len(parts) > 1:
                    signal_level = parts[1].split(' ')[0]
                    try:
                        rssi = int(signal_level.replace('dBm', ''))
                        signal_strength_percent = max(0, min(2 * (rssi + 100), 100))
                        signal_strength_percent = int(signal_strength_percent)
                    except Exception:
                        pass
                break
    except Exception:
        pass

    ip_str = ", ".join([f"{i}: {ip}" for i, ip in ip_addresses.items()]) or "N/A"
    hotspot = _likely_hotspot_ip(ip_addresses)
    return ssid, ip_str, hotspot, signal_strength_percent

def set_power_mode(mode):
    s = _snapshot()
    power_modes = s["power_modes"]
    available = s.get("available_governors", [])

    if mode not in power_modes:
        logging.error(f"Invalid power mode: {mode}")
        return

    governor = power_modes[mode]
    if available and governor not in available:
        logging.error(f"Governor '{governor}' not available: {available}")
        return

    try:
        run_cpupower(["frequency-set", "--governor", governor])
        _set("power_mode", mode)
        logging.info(f"Power mode set to: {mode} ({governor})")
        save_settings()
    except Exception as e:
        logging.error(f"Error setting power mode: {e}")

def read_cpu_temp_c():
    temps = psutil.sensors_temperatures() or {}
    for key in ("cpu-thermal", "cpu_thermal", "thermal-fan-est"):
        if key in temps and temps[key]:
            try:
                return float(temps[key][0].current)
            except Exception:
                pass
    # Fallback to sysfs (typical on Pi)
    try:
        with open("/sys/class/thermal/thermal_zone0/temp", "r") as f:
            return int(f.read().strip()) / 1000.0
    except Exception:
        return 0.0

# -----------------------------------------------------------------------------
# UPS / BATTERY
# -----------------------------------------------------------------------------
def read_ups_info():
    ups = {}
    if bus is None:
        return ups

    try:
        state_data = bus.read_i2c_block_data(ADDR, 0x02, 1)
        if state_data[0] & 0x40:
            ups["battery_state"] = "Fast Charging"
        elif state_data[0] & 0x80:
            ups["battery_state"] = "Charging"
        elif state_data[0] & 0x20:
            ups["battery_state"] = "Discharge"
        else:
            ups["battery_state"] = "Idle"
    except Exception as e:
        ups["battery_state"] = "Error"
        logging.error("Error reading UPS state: " + str(e))

    try:
        vbus_data = bus.read_i2c_block_data(ADDR, 0x10, 6)
        ups["vbus_voltage"] = vbus_data[0] | (vbus_data[1] << 8)
        ups["vbus_current"] = vbus_data[2] | (vbus_data[3] << 8)
        ups["vbus_power"] = vbus_data[4] | (vbus_data[5] << 8)
    except Exception as e:
        ups["vbus_voltage"] = 0
        ups["vbus_current"] = 0
        ups["vbus_power"] = 0
        logging.error("Error reading VBUS: " + str(e))

    try:
        batt_data = bus.read_i2c_block_data(ADDR, 0x20, 12)
        ups["battery_voltage"] = batt_data[0] | (batt_data[1] << 8)
        current = batt_data[2] | (batt_data[3] << 8)
        if current > 0x7FFF:
            current -= 0xFFFF
        ups["battery_current"] = current
        ups["battery_percent"] = int(batt_data[4] | (batt_data[5] << 8))
        ups["battery_remaining"] = batt_data[6] | (batt_data[7] << 8)
        if current < 0:
            ups["time_to_empty"] = batt_data[8] | (batt_data[9] << 8)
            ups["time_to_full"] = None
        else:
            ups["time_to_empty"] = None
            ups["time_to_full"] = batt_data[10] | (batt_data[11] << 8)
    except Exception as e:
        ups["battery_voltage"] = 0
        ups["battery_current"] = 0
        ups["battery_percent"] = 0
        ups["battery_remaining"] = 0
        ups["time_to_empty"] = None
        ups["time_to_full"] = None
        logging.error("Error reading battery info: " + str(e))

    try:
        cell_data = bus.read_i2c_block_data(ADDR, 0x30, 8)
        ups["cell_voltages"] = [
            cell_data[0] | (cell_data[1] << 8),
            cell_data[2] | (cell_data[3] << 8),
            cell_data[4] | (cell_data[5] << 8),
            cell_data[6] | (cell_data[7] << 8)
        ]
    except Exception as e:
        ups["cell_voltages"] = []
        logging.error("Error reading cell voltages: " + str(e))

    return ups

# -----------------------------------------------------------------------------
# Pi throttling helpers
# -----------------------------------------------------------------------------
def get_throttled_raw():
    try:
        out = subprocess.check_output(["vcgencmd", "get_throttled"], stderr=subprocess.STDOUT).decode(errors="ignore").strip()
        return out
    except Exception:
        return "N/A"

def parse_throttled_flags(throttled_raw: str):
    """
    vcgencmd get_throttled returns like: 'throttled=0x50005'
    Bits (current):
      0x1 undervoltage now
      0x2 freq capped now
      0x4 throttled now
      0x8 soft temp limit now
    Bits (occurred):
      0x10000 undervoltage occurred
      0x20000 freq capped occurred
      0x40000 throttled occurred
      0x80000 soft temp limit occurred
    """
    if not throttled_raw or throttled_raw == "N/A" or "0x" not in throttled_raw:
        return [], 0
    try:
        hx = throttled_raw.split("0x", 1)[1]
        v = int(hx, 16)
    except Exception:
        return [], 0

    flags = []
    if v & 0x1: flags.append("UNDERVOLT_NOW")
    if v & 0x2: flags.append("FREQ_CAP_NOW")
    if v & 0x4: flags.append("THROTTLED_NOW")
    if v & 0x8: flags.append("SOFTTEMP_NOW")
    if v & 0x10000: flags.append("UNDERVOLT_OCC")
    if v & 0x20000: flags.append("FREQ_CAP_OCC")
    if v & 0x40000: flags.append("THROTTLED_OCC")
    if v & 0x80000: flags.append("SOFTTEMP_OCC")
    return flags, v

# -----------------------------------------------------------------------------
# SMART MODES
# -----------------------------------------------------------------------------
def _clamp(v, lo, hi):
    return max(lo, min(hi, v))

def smart_fan_target_and_reason(cpu_temp_f: float, ambient_f, battery_percent: int):
    base = 100.0
    reasons = []

    if ambient_f is None:
        reasons.append("ambient=N/A -> base 100F")
        target = base
    else:
        delta = ambient_f - 75.0
        target = base + (delta * 0.25)
        reasons.append(f"ambient {ambient_f:.0f}F -> target {target:.0f}F")

    if battery_percent <= 20:
        target += 4
        reasons.append("battery <=20% -> target+4")
    elif battery_percent <= 40:
        target += 2
        reasons.append("battery <=40% -> target+2")
    else:
        reasons.append("battery OK")

    if cpu_temp_f < target - 6:
        target += 3
        reasons.append(f"cpu {cpu_temp_f:.0f}F cool -> target+3")
    elif cpu_temp_f > target + 6:
        target -= 3
        reasons.append(f"cpu {cpu_temp_f:.0f}F hot -> target-3")

    target = _clamp(target, SMART_MIN_TARGET_F, SMART_MAX_TARGET_F)
    reasons.append(f"clamped {SMART_MIN_TARGET_F}-{SMART_MAX_TARGET_F}F -> {target:.0f}F")
    return target, "; ".join(reasons)

def smart_power_governor_and_reason(cpu_usage: float, battery_percent: int):
    if battery_percent <= 20 or cpu_usage < 10:
        gov = "powersave"
        reason = f"cpu {cpu_usage:.0f}% low or battery <=20% -> powersave"
    elif cpu_usage < 40:
        gov = "conservative"
        reason = f"cpu {cpu_usage:.0f}% moderate -> conservative"
    else:
        gov = "ondemand"
        reason = f"cpu {cpu_usage:.0f}% high -> ondemand"
    return gov, reason

# -----------------------------------------------------------------------------
# FAN CONTROL
# -----------------------------------------------------------------------------
def set_fan_speed(temp_c: float):
    temp_f = (temp_c * 9.0/5.0) + 32.0
    fan_duty = 0.0
    critical_c = (TEMP_CRITICAL_F - 32.0) * 5.0/9.0

    s = _snapshot()
    mode = s.get('fan_mode', 'automatic')

    if mode == 'manual':
        fan_duty = float(s.get('manual_speed', 0))
    elif mode == 'target':
        target_f = float(s.get('target_temp_f', 100.0))
        if temp_f < (target_f - HYSTERESIS_F):
            fan_duty = 0.0
        elif temp_f > (target_f + HYSTERESIS_F):
            diff = temp_f - target_f
            fan_duty = min(diff * TARGET_MODE_SCALE, 100.0)
        else:
            fan_duty = float(s.get('fan_speed', 0.0))
    elif mode == 'quiet':
        if temp_c >= critical_c:
            fan_duty = 100.0
        else:
            low_f_h = 70.0
            high_f_h = 120.0
            if temp_f <= low_f_h:
                fan_duty = 0.0
            elif temp_f >= high_f_h:
                fan_duty = 50.0
            else:
                fraction = (temp_f - low_f_h) / (high_f_h - low_f_h)
                fan_duty = fraction * 50.0
    elif mode == 'boost':
        cpu_usage = float(s.get('cpu_usage', 0.0))
        if cpu_usage >= 80.0 or temp_c > ((120.0-32.0)*5.0/9.0):
            fan_duty = 100.0
        else:
            base_speed = 50.0
            ramp = (cpu_usage / 100.0) * 50.0
            fan_duty = min(base_speed + ramp, 100.0)
    elif mode == 'smart_fan':
        ambient_f = s.get("ambient_temp_f")
        batt = int(s.get("battery_percent", 0))
        target, reason = smart_fan_target_and_reason(temp_f, ambient_f, batt)
        _update({"target_temp_f": float(target), "smart_fan_reason": reason})

        if temp_f < (target - HYSTERESIS_F):
            fan_duty = 0.0
        elif temp_f > (target + HYSTERESIS_F):
            diff = temp_f - target
            fan_duty = min(diff * TARGET_MODE_SCALE, 100.0)
        else:
            fan_duty = float(s.get('fan_speed', 0.0))
    else:
        low_f_h = TEMP_LOW_F - HYSTERESIS_F
        high_f_h = TEMP_HIGH_F + HYSTERESIS_F
        if temp_f <= low_f_h:
            fan_duty = 0.0
        elif temp_f >= high_f_h:
            fan_duty = 100.0
        else:
            fraction = (temp_f - low_f_h) / (high_f_h - low_f_h)
            raw_duty = fraction * 100.0
            fan_duty = min(raw_duty * AUTO_MODE_SPEED_FACTOR, 100.0)

    write_fan_pwm(fan_duty)
    return int(round(fan_duty))

def compute_display_target_temp_f():
    s = _snapshot()
    if s.get('fan_mode') in ('target', 'smart_fan'):
        return float(s.get('target_temp_f', 0.0))
    elif s.get('fan_mode') == 'automatic':
        return (TEMP_LOW_F + TEMP_HIGH_F) / 2.0
    else:
        return None

# -----------------------------------------------------------------------------
# DHT READER THREAD (uses selected backend)
# -----------------------------------------------------------------------------
def _dht_read_loop():
    if not DHT_BACKEND:
        return
    while True:
        try:
            if DHT_BACKEND == "circuitpython":
                t_c = DHT_OBJ.temperature
                h = DHT_OBJ.humidity
            else:
                import Adafruit_DHT  # type: ignore
                h, t_c = Adafruit_DHT.read_retry(DHT_SENSOR, DHT_PIN)

            if t_c is not None:
                _set("ambient_temp_f", round((float(t_c) * 9.0/5.0) + 32.0, 1))
            if h is not None:
                _set("ambient_humidity", round(float(h), 1))
        except RuntimeError:
            pass
        except Exception as e:
            logging.error(f"DHT read error: {e}")
        time.sleep(2.0)

# -----------------------------------------------------------------------------
# APPLY SAVED SETTINGS ON STARTUP (this was missing)
# -----------------------------------------------------------------------------
def apply_startup_settings():
    """
    Ensures saved power mode + manual fan speed are applied immediately on boot.
    """
    s = _snapshot()

    # Apply manual PWM immediately if configured
    if s.get("fan_mode") == "manual":
        ms = int(float(s.get("manual_speed", 50) or 50))
        ms = max(0, min(100, ms))
        _set("manual_speed", ms)
        write_fan_pwm(ms)
        logging.info(f"Startup apply: fan_mode=manual, manual_speed={ms}%")

    # Apply power governor immediately if configured (non-smart)
    pm = s.get("power_mode")
    if pm and pm != "smart_power":
        # only apply if we have governors
        av = s.get("available_governors", [])
        if av:
            set_power_mode(pm)
        else:
            logging.info("Startup apply: skipping power_mode apply (no governors list yet)")
    elif pm == "smart_power":
        logging.info("Startup apply: power_mode=smart_power (governor managed by loop)")

# -----------------------------------------------------------------------------
# FLASK ROUTES
# -----------------------------------------------------------------------------
@app.route("/", methods=["GET", "POST"])
def index():
    if request.method == "POST":
        # Reset stats button
        if request.form.get("reset_stats") == "1":
            reset_temp_stats()

        s = _snapshot()
        old_mode = s.get('fan_mode', 'automatic')

        # --- FAN MODE & SPEED ---
        if 'fan_mode' in request.form:
            new_mode = request.form['fan_mode']
            _set('fan_mode', new_mode)

            if new_mode == 'manual':
                raw = (request.form.get('manual_speed', '') or '').strip()
                if old_mode != 'manual' and (raw == '' or raw == '0'):
                    chosen = s.get('manual_speed', 50) or 50
                else:
                    try:
                        chosen = int(float(raw))
                    except Exception:
                        chosen = s.get('manual_speed', 50) or 50

                chosen = max(0, min(100, chosen))
                _set('manual_speed', chosen)
                write_fan_pwm(chosen)

            elif new_mode == 'target':
                try:
                    t = float(request.form.get('target_temp_f', 100))
                    if 50 <= t <= 200:
                        _set('target_temp_f', t)
                    else:
                        _update({'target_temp_f': 90.0, 'fan_mode': 'automatic'})
                except ValueError:
                    _set('fan_mode', 'automatic')
                    logging.error("Invalid target temp input.")

        if 'manual_speed' in request.form and _snapshot().get('fan_mode') == 'manual':
            try:
                speed = int(float(request.form['manual_speed']))
                speed = max(0, min(100, speed))
                _set('manual_speed', speed)
                write_fan_pwm(speed)
            except ValueError:
                logging.error("Invalid manual_speed value on update.")

        # --- POWER MODE ---
        if 'power_mode' in request.form:
            selected_mode = request.form.get('power_mode', 'balanced')
            if selected_mode == "smart_power":
                _set("power_mode", "smart_power")
                save_settings()
            else:
                set_power_mode(selected_mode)

        # Persist after any relevant POST changes
        save_settings()

    html = r"""
    <!DOCTYPE html>
    <html>
    <head>
        <meta charset="utf-8" />
        <title>System Dashboard</title>
        <style>
            body { font-family: Arial, sans-serif; margin: 0; padding: 12px; background: #fefefe; }
            h1 { text-align: center; margin-bottom: 8px; }
            .toplinks { text-align:center; margin-bottom: 10px; }
            .toplinks a { margin: 0 6px; text-decoration:none; color:#0366d6; }
            .container { display: grid; grid-template-columns: 1fr 1fr; grid-gap: 16px; max-width: 1200px; margin: 0 auto; }
            .section { border: 1px solid #ccc; border-radius: 6px; padding: 12px; background: #fff; }
            .full-width { grid-column: 1 / -1; }
            table { width: 100%; border-collapse: collapse; }
            th, td { padding: 6px; border-bottom: 1px solid #eee; }
            th { background-color: #f7f7f7; }
            .alert { color: red; font-weight: bold; }
            .button { padding: 6px 12px; margin-top: 8px; cursor: pointer; }
            input[type=number] { width: 70px; }
            .radio-group { margin-top: 6px; }
            .fan-detail { margin-top: 6px; font-size: 0.95em; }
            .chart-container { width: 100%; height: 360px; }
            .extra-charts { display: grid; grid-template-columns: 1fr 1fr; grid-gap: 16px; }
            @media (max-width: 900px) { .container { grid-template-columns: 1fr; } .extra-charts { grid-template-columns: 1fr; } }
        </style>
        <script src="/static/echarts.min.js"></script>
        <script>
            function nowLabel12h(){
              var d = new Date();
              return d.toLocaleTimeString([], { hour: 'numeric', minute: '2-digit', second: '2-digit', hour12: true });
            }
            function formatTime(minutes) {
              minutes = parseInt(minutes);
              if (isNaN(minutes)) return "N/A";
              if (minutes < 60) return minutes + " min";
              var hrs = Math.floor(minutes / 60);
              var mins = minutes % 60;
              return hrs + " hr " + mins + " min";
            }

            function toggleFanInputs(){
              var mode = document.querySelector('input[name="fan_mode"]:checked');
              mode = mode ? mode.value : 'automatic';
              document.getElementById('manual_settings').style.display = (mode === 'manual') ? '' : 'none';
              document.getElementById('target_settings').style.display = (mode === 'target' || mode === 'smart_fan') ? '' : 'none';
            }

            // Datasets
            var tempData=[], timeLabels=[], fanSpeedData=[], targetTempData=[];
            var netUploadData=[], netDownloadData=[], netTimeLabels=[];
            var memData=[], memTimeLabels=[];
            var cpuUsageData=[], cpuUsageTimeLabels=[];
            var powerData=[], powerTimeLabels=[];
            var diskData=[], diskTimeLabels=[];
            var signalData=[], signalTimeLabels=[];
            var freqData=[], freqTimeLabels=[];
            var load1Data=[], load5Data=[], load15Data=[], loadTimeLabels=[];
            var batteryPercentData=[], batteryPercentTimeLabels=[];
            var batteryCurrentData=[], batteryCurrentTimeLabels=[];
            var vbusVoltageData=[], vbusCurrentData=[], vbusPowerData=[], vbusTimeLabels=[];
            var fanRpmData=[], fanRpmTimeLabels=[];

            // NEW: Battery temp chart data
            var batteryTempData=[], batteryTempTimeLabels=[];

            // Charts
            var tempChart, netChart, memChart, cpuUsageChart, powerChart, diskChart, signalChart, freqChart, loadChart;
            var batteryPercentChart, batteryCurrentChart, vbusChart, cellVoltagesChart, fanRpmChart;
            var processPieChart, cpuGaugeChart;

            // NEW: Battery temp chart
            var batteryTempChart;

            function updateData() {
                fetch('/status')
                    .then(resp => resp.json())
                    .then(data => {
                        document.getElementById('temp').innerText = data.temp_f.toFixed(0) + '\u00B0F';
                        document.getElementById('fan_speed').innerText = data.fan_speed + '%';
                        document.getElementById('fan_rpm').innerText = data.fan_rpm ? data.fan_rpm : "N/A";
                        document.getElementById('cpu_usage').innerText = data.cpu_usage + '%';
                        document.getElementById('mem_usage').innerText = data.mem_usage + '%';
                        document.getElementById('disk_usage').innerText = data.disk_usage + '%';
                        document.getElementById('net_upload').innerText = data.net_upload.toFixed(2) + ' KB/s';
                        document.getElementById('net_download').innerText = data.net_download.toFixed(2) + ' KB/s';
                        document.getElementById('uptime').innerText = data.uptime;
                        document.getElementById('health_status').innerText = data.health_status;
                        document.getElementById('ssid').innerText = data.ssid || 'N/A';
                        document.getElementById('ip_address').innerText = data.ip_address || 'N/A';
                        document.getElementById('hotspot_ip').innerText = data.hotspot_ip || 'N/A';
                        document.getElementById('signal_strength').innerText = data.signal_strength + '%';
                        document.getElementById('current_power_mode').innerText = data.power_mode || 'N/A';
                        document.getElementById('smart_fan_reason').innerText = data.smart_fan_reason || '';
                        document.getElementById('smart_power_reason').innerText = data.smart_power_reason || '';
                        document.getElementById('throttled').innerText = (data.throttled_raw || 'N/A') + (data.throttled_flags && data.throttled_flags.length ? ' (' + data.throttled_flags.join(', ') + ')' : '');

                        // live load avg text
                        var l1 = (typeof data.load1 === 'number') ? data.load1.toFixed(2) : data.load1;
                        var l5 = (typeof data.load5 === 'number') ? data.load5.toFixed(2) : data.load5;
                        var l15 = (typeof data.load15 === 'number') ? data.load15.toFixed(2) : data.load15;
                        document.getElementById('load_avg').innerText = l1 + '/' + l5 + '/' + l15;

                        var displayTarget = data.display_target_temp_f;
                        document.getElementById('current_target_temp').innerText =
                            displayTarget !== null ? parseFloat(displayTarget).toFixed(0) + '\u00B0F' : '--';
                        document.getElementById('current_freq').innerText = data.current_freq + ' MHz';
                        document.getElementById('temp_min_f').innerText = data.temp_min_f ? parseFloat(data.temp_min_f).toFixed(0) : '--';
                        document.getElementById('temp_max_f').innerText = data.temp_max_f ? parseFloat(data.temp_max_f).toFixed(0) : '--';
                        document.getElementById('temp_avg_f').innerText = data.temp_avg_f ? parseFloat(data.temp_avg_f).toFixed(2) : '--';

                        document.getElementById('ambient_temp').innerText = (data.ambient_temp_f===null || data.ambient_temp_f===undefined) ? 'N/A' : data.ambient_temp_f.toFixed(1) + '\u00B0F';
                        document.getElementById('ambient_humidity').innerText = (data.ambient_humidity===null || data.ambient_humidity===undefined) ? 'N/A' : data.ambient_humidity.toFixed(1) + ' %';

                        var healthElem = document.getElementById('health_status');
                        healthElem.style.color = (data.health_status === 'CRITICAL') ? 'red' : 'green';

                        // Top processes table
                        var procHtml = '';
                        for (var i=0; i<data.top_processes.length; i++){
                            procHtml += '<tr><td>' + data.top_processes[i].name + '</td><td>' + data.top_processes[i].cpu + '%</td></tr>';
                        }
                        document.getElementById('top_processes').innerHTML = procHtml;

                        // Disk details table
                        var diskHtml = '';
                        for (var i=0; i<(data.disks_info||[]).length; i++){
                          diskHtml += '<tr><td>' + data.disks_info[i].mountpoint + '</td><td>' + data.disks_info[i].percent + '%</td></tr>';
                        }
                        document.getElementById('disk_details').innerHTML = diskHtml || '<tr><td colspan="2">N/A</td></tr>';

                        // UPS details (LIVE)
                        document.getElementById('battery_state').innerText = data.battery_state || "N/A";
                        document.getElementById('battery_voltage').innerText = (data.battery_voltage/1000).toFixed(2) + " V";
                        document.getElementById('battery_current').innerText = (data.battery_current/1000).toFixed(2) + " A";
                        document.getElementById('battery_percent').innerText = data.battery_percent;
                        document.getElementById('battery_remaining').innerText = data.battery_remaining + " mAh";

                        // NEW: Battery temp text (DS18B20)
                        var bt = data.battery_temp_f;
                        document.getElementById('battery_temp').innerText =
                          (bt===null || bt===undefined) ? "N/A" : (parseFloat(bt).toFixed(1) + "\u00B0F");

                        if(data.time_to_empty !== null) {
                           document.getElementById('time_remaining').innerText = formatTime(data.time_to_empty) + " (to empty)";
                        } else if(data.time_to_full !== null) {
                           document.getElementById('time_remaining').innerText = formatTime(data.time_to_full) + " (to full)";
                        } else {
                           document.getElementById('time_remaining').innerText = "N/A";
                        }
                        document.getElementById('vbus_voltage').innerText = (data.vbus_voltage/1000).toFixed(2) + " V";
                        document.getElementById('vbus_current').innerText = (data.vbus_current/1000).toFixed(2) + " A";
                        document.getElementById('vbus_power').innerText = (data.vbus_power/1000).toFixed(2) + " W";

                        if(data.cell_voltages && data.cell_voltages.length === 4) {
                            var cellVoltagesStr = data.cell_voltages.map(function(v) { return (v/1000).toFixed(2) + " V"; }).join(", ");
                            document.getElementById('cell_voltages').innerText = cellVoltagesStr;
                        } else {
                            document.getElementById('cell_voltages').innerText = "N/A";
                        }

                        var timeString = nowLabel12h();

                        // CPU Temp & Fan
                        if(timeLabels.length >= 90){ tempData.shift(); fanSpeedData.shift(); targetTempData.shift(); timeLabels.shift(); }
                        tempData.push(parseFloat(data.temp_f.toFixed(0)));
                        fanSpeedData.push(parseInt(data.fan_speed));
                        targetTempData.push(data.display_target_temp_f !== null ? parseFloat(data.display_target_temp_f).toFixed(0) : null);
                        timeLabels.push(timeString);
                        tempChart.setOption({ xAxis: { data: timeLabels }, series: [ { data: tempData }, { data: targetTempData }, { data: fanSpeedData } ] });

                        // Network
                        if(netTimeLabels.length >= 60){ netUploadData.shift(); netDownloadData.shift(); netTimeLabels.shift(); }
                        netUploadData.push(parseFloat(data.net_upload));
                        netDownloadData.push(parseFloat(data.net_download));
                        netTimeLabels.push(timeString);
                        netChart.setOption({ xAxis: { data: netTimeLabels }, series: [ { data: netUploadData }, { data: netDownloadData } ] });

                        // Memory
                        if(memTimeLabels.length >= 60){ memData.shift(); memTimeLabels.shift(); }
                        memData.push(parseFloat(data.mem_usage));
                        memTimeLabels.push(timeString);
                        memChart.setOption({ xAxis: { data: memTimeLabels }, series: [ { data: memData } ] });

                        // CPU usage
                        if(cpuUsageTimeLabels.length >= 60){ cpuUsageData.shift(); cpuUsageTimeLabels.shift(); }
                        cpuUsageData.push(data.cpu_usage);
                        cpuUsageTimeLabels.push(timeString);
                        cpuUsageChart.setOption({ xAxis: { data: cpuUsageTimeLabels }, series: [ { data: cpuUsageData } ] });

                        // System power
                        if(powerTimeLabels.length >= 60){ powerData.shift(); powerTimeLabels.shift(); }
                        powerData.push(data.system_power);
                        powerTimeLabels.push(timeString);
                        powerChart.setOption({ xAxis: { data: powerTimeLabels }, series: [ { data: powerData } ] });

                        // Disk
                        if(diskTimeLabels.length >= 60){ diskData.shift(); diskTimeLabels.shift(); }
                        diskData.push(data.disk_usage);
                        diskTimeLabels.push(timeString);
                        diskChart.setOption({ xAxis: { data: diskTimeLabels }, series: [ { data: diskData } ] });

                        // Signal
                        if(signalTimeLabels.length >= 60){ signalData.shift(); signalTimeLabels.shift(); }
                        var sig = (data.signal_strength === 'N/A') ? 0 : parseInt(data.signal_strength);
                        signalData.push(sig);
                        signalTimeLabels.push(timeString);
                        signalChart.setOption({ xAxis: { data: signalTimeLabels }, series: [ { data: signalData } ] });

                        // Frequency
                        if(freqTimeLabels.length >= 60){ freqData.shift(); freqTimeLabels.shift(); }
                        freqData.push(parseFloat(data.current_freq).toFixed(0));
                        freqTimeLabels.push(timeString);
                        freqChart.setOption({ xAxis: { data: freqTimeLabels }, series: [ { data: freqData } ] });

                        // Load averages
                        if(loadTimeLabels.length >= 60){ load1Data.shift(); load5Data.shift(); load15Data.shift(); loadTimeLabels.shift(); }
                        load1Data.push(parseFloat(data.load1).toFixed(2));
                        load5Data.push(parseFloat(data.load5).toFixed(2));
                        load15Data.push(parseFloat(data.load15).toFixed(2));
                        loadTimeLabels.push(timeString);
                        loadChart.setOption({ xAxis: { data: loadTimeLabels }, series: [ { data: load1Data }, { data: load5Data }, { data: load15Data } ] });

                        // Fan RPM
                        if(fanRpmTimeLabels.length >= 60){ fanRpmData.shift(); fanRpmTimeLabels.shift(); }
                        fanRpmData.push(parseInt(data.fan_rpm) || 0);
                        fanRpmTimeLabels.push(timeString);
                        fanRpmChart.setOption({ xAxis: { data: fanRpmTimeLabels }, series: [ { data: fanRpmData } ] });

                        // Processes (pie) and CPU gauge
                        var pieData = data.top_processes.map(p => ({ name: p.name, value: p.cpu }));
                        processPieChart.setOption({ series: [{ data: pieData }] });
                        cpuGaugeChart.setOption({ series: [{ data: [{ value: data.cpu_usage, name: 'CPU' }] }] });

                        // UPS charts
                        if(batteryPercentTimeLabels.length >= 60){ batteryPercentData.shift(); batteryPercentTimeLabels.shift(); }
                        batteryPercentData.push(parseFloat(data.battery_percent));
                        batteryPercentTimeLabels.push(timeString);
                        batteryPercentChart.setOption({ xAxis: { data: batteryPercentTimeLabels }, series: [ { data: batteryPercentData } ] });

                        if(batteryCurrentTimeLabels.length >= 60){ batteryCurrentData.shift(); batteryCurrentTimeLabels.shift(); }
                        batteryCurrentData.push(parseFloat((data.battery_current/1000).toFixed(3)));
                        batteryCurrentTimeLabels.push(timeString);
                        batteryCurrentChart.setOption({ xAxis: { data: batteryCurrentTimeLabels }, series: [ { data: batteryCurrentData } ] });

                        if(vbusTimeLabels.length >= 60){ vbusVoltageData.shift(); vbusCurrentData.shift(); vbusPowerData.shift(); vbusTimeLabels.shift(); }
                        vbusVoltageData.push(parseFloat((data.vbus_voltage/1000).toFixed(3)));
                        vbusCurrentData.push(parseFloat((data.vbus_current/1000).toFixed(3)));
                        vbusPowerData.push(parseFloat((data.vbus_power/1000).toFixed(3)));
                        vbusTimeLabels.push(timeString);
                        vbusChart.setOption({ xAxis: { data: vbusTimeLabels },
                            series: [
                                { name: 'VBUS Voltage (V)', data: vbusVoltageData },
                                { name: 'VBUS Current (A)', data: vbusCurrentData },
                                { name: 'VBUS Power (W)', data: vbusPowerData }
                            ] });

                        // NEW: Battery Temp chart
                        if(batteryTempTimeLabels.length >= 60){ batteryTempData.shift(); batteryTempTimeLabels.shift(); }
                        var btNum = (data.battery_temp_f===null || data.battery_temp_f===undefined) ? null : parseFloat(data.battery_temp_f);
                        // If null, push previous value or 0 to keep line stable
                        if (btNum === null || isNaN(btNum)) {
                          // keep continuity: reuse last if available else 0
                          btNum = (batteryTempData.length ? batteryTempData[batteryTempData.length-1] : 0);
                        }
                        batteryTempData.push(parseFloat(btNum.toFixed(2)));
                        batteryTempTimeLabels.push(timeString);
                        batteryTempChart.setOption({ xAxis: { data: batteryTempTimeLabels }, series: [ { data: batteryTempData } ] });

                        // Cell voltages bar
                        if(data.cell_voltages && data.cell_voltages.length === 4){
                            var cellVoltages = data.cell_voltages.map(function(v){ return v/1000.0; });
                            var cellData = cellVoltages.map(function(v) {
                                if(v < 3.2) {
                                    return { value: v.toFixed(2), itemStyle: { color: 'rgb(255,0,0)' } };
                                } else if(v >= 4.2) {
                                    return { value: v.toFixed(2), itemStyle: { color: 'rgb(255,165,0)' } };
                                } else {
                                    var ratio = (v - 3.2) / (4.2 - 3.2);
                                    var r = Math.round(255 * (1 - ratio));
                                    var g = Math.round(255 * ratio);
                                    return { value: v.toFixed(2), itemStyle: { color: 'rgb(' + r + ',' + g + ',0)' } };
                                }
                            });
                            var cellOption = {
                              xAxis: { type: 'category', data: ['Cell 1','Cell 2','Cell 3','Cell 4'] },
                              yAxis: { type: 'value', min: 3, max: 5 },
                              series: [{ type: 'bar', data: cellData, label: { show: true, formatter: '{c} V' } }]
                            };
                            cellVoltagesChart.setOption(cellOption);
                        }
                    })
                    .catch(err => { console.log("Error fetching /status:", err); });
            }

            function initCharts() {
                tempChart = echarts.init(document.getElementById('tempChart'));
                netChart = echarts.init(document.getElementById('netChart'));
                memChart = echarts.init(document.getElementById('memChart'));
                cpuUsageChart = echarts.init(document.getElementById('cpuUsageChart'));
                powerChart = echarts.init(document.getElementById('powerChart'));
                diskChart = echarts.init(document.getElementById('diskChart'));
                signalChart = echarts.init(document.getElementById('signalChart'));
                freqChart = echarts.init(document.getElementById('freqChart'));
                loadChart = echarts.init(document.getElementById('loadChart'));
                batteryPercentChart = echarts.init(document.getElementById('batteryPercentChart'));
                batteryCurrentChart = echarts.init(document.getElementById('batteryCurrentChart'));
                vbusChart = echarts.init(document.getElementById('vbusChart'));
                cellVoltagesChart = echarts.init(document.getElementById('cellVoltagesChart'));
                fanRpmChart = echarts.init(document.getElementById('fanRpmChart'));
                processPieChart = echarts.init(document.getElementById('processPieChart'));
                cpuGaugeChart = echarts.init(document.getElementById('cpuGaugeChart'));

                // NEW
                batteryTempChart = echarts.init(document.getElementById('batteryTempChart'));

                for(var i=0;i<90;i++){ tempData.push(0); targetTempData.push(null); fanSpeedData.push(0); timeLabels.push('--:--:--'); }
                tempChart.setOption({
                    color:['#ff7f0e','#d62728','#2ca02c'],
                    title:{text:'CPU Temp & Fan Speed',left:'center'},
                    tooltip:{trigger:'axis'},
                    legend:{data:['CPU Temp (\u00B0F)','Target Temp (\u00B0F)','Fan Speed (%)'],top:24},
                    grid:{top:56,left:48,right:48,bottom:36},
                    xAxis:{type:'category',data:timeLabels},
                    yAxis:[{type:'value',name:'Temperature (\u00B0F)'},
                           {type:'value',name:'Fan Speed (%)',max:100}],
                    series:[
                        {name:'CPU Temp (\u00B0F)',type:'line',data:tempData,smooth:true,lineStyle:{width:2}},
                        {name:'Target Temp (\u00B0F)',type:'line',data:targetTempData,smooth:true,lineStyle:{type:'dashed',width:2}},
                        {name:'Fan Speed (%)',type:'line',yAxisIndex:1,data:fanSpeedData,smooth:true,lineStyle:{width:2}}
                    ]
                });

                for(var i=0;i<60;i++){ netUploadData.push(0); netDownloadData.push(0); netTimeLabels.push('--:--:--'); }
                netChart.setOption({
                    color:['#1f77b4','#9467bd'],
                    title:{text:'Network Activity',left:'center'},
                    tooltip:{trigger:'axis'},
                    legend:{data:['Upload (KB/s)','Download (KB/s)'],top:24},
                    grid:{top:56,left:48,right:48,bottom:36},
                    xAxis:{type:'category',data:netTimeLabels},
                    yAxis:{type:'value',name:'KB/s'},
                    series:[
                        {name:'Upload (KB/s)',type:'line',data:netUploadData,smooth:true,lineStyle:{width:2}},
                        {name:'Download (KB/s)',type:'line',data:netDownloadData,smooth:true,lineStyle:{width:2}}
                    ]
                });

                for(var i=0;i<60;i++){ memData.push(0); memTimeLabels.push('--:--:--'); }
                memChart.setOption({
                    color:['#ff9896'],
                    title:{text:'Memory Usage (%)',left:'center'},
                    tooltip:{trigger:'axis'},
                    xAxis:{type:'category',data:memTimeLabels},
                    yAxis:{type:'value',max:100,name:'Usage %'},
                    series:[{name:'Memory Usage (%)',type:'line',data:memData,smooth:true,lineStyle:{width:2}}]
                });

                for(var i=0;i<60;i++){ cpuUsageData.push(0); cpuUsageTimeLabels.push('--:--:--'); }
                cpuUsageChart.setOption({
                    color:['#2ca02c'],
                    title:{text:'CPU Usage Over Time',left:'center'},
                    tooltip:{trigger:'axis'},
                    xAxis:{type:'category',data:cpuUsageTimeLabels},
                    yAxis:{type:'value',name:'% Usage',max:100},
                    series:[{name:'CPU Usage',type:'line',data:cpuUsageData,smooth:true,lineStyle:{width:2}}]
                });

                for(var i=0;i<60;i++){ powerData.push(0); powerTimeLabels.push('--:--:--'); }
                powerChart.setOption({
                    color:['#bcbd22'],
                    title:{text:'System Power Over Time',left:'center'},
                    tooltip:{trigger:'axis'},
                    xAxis:{type:'category',data:powerTimeLabels},
                    yAxis:{type:'value',name:'% Power',max:100},
                    series:[{name:'System Power',type:'line',data:powerData,smooth:true,lineStyle:{width:2}}]
                });

                for(var i=0;i<60;i++){ diskData.push(0); diskTimeLabels.push('--:--:--'); }
                diskChart.setOption({
                    color:['#e377c2'],
                    title:{text:'Disk Usage Over Time',left:'center'},
                    tooltip:{trigger:'axis'},
                    xAxis:{type:'category',data:diskTimeLabels},
                    yAxis:{type:'value',name:'% Usage',max:100},
                    series:[{name:'Disk Usage',type:'line',data:diskData,smooth:true,lineStyle:{width:2}}]
                });

                for(var i=0;i<60;i++){ signalData.push(0); signalTimeLabels.push('--:--:--'); }
                signalChart.setOption({
                    color:['#8c564b'],
                    title:{text:'Signal Strength Over Time',left:'center'},
                    tooltip:{trigger:'axis'},
                    xAxis:{type:'category',data:signalTimeLabels},
                    yAxis:{type:'value',name:'% Strength',max:100},
                    series:[{name:'Signal Strength',type:'line',data:signalData,smooth:true,lineStyle:{width:2}}]
                });

                for(var i=0;i<60;i++){ freqData.push(0); freqTimeLabels.push('--:--:--'); }
                freqChart.setOption({
                    color:['#7f7f7f'],
                    title:{text:'CPU Frequency (MHz) Over Time',left:'center'},
                    tooltip:{trigger:'axis'},
                    xAxis:{type:'category',data:freqTimeLabels},
                    yAxis:{type:'value',name:'MHz'},
                    series:[{name:'CPU Frequency',type:'line',data:freqData,smooth:true,lineStyle:{width:2}}]
                });

                for(var i=0;i<60;i++){ load1Data.push(0); load5Data.push(0); load15Data.push(0); loadTimeLabels.push('--:--:--'); }
                loadChart.setOption({
                    color:['#17becf','#ffbb78','#98df8a'],
                    title:{text:'Load Averages (1/5/15) Over Time',left:'center'},
                    tooltip:{trigger:'axis'},
                    legend:{data:['Load1','Load5','Load15'],top:24},
                    grid:{top:56,left:48,right:48,bottom:36},
                    xAxis:{type:'category',data:loadTimeLabels},
                    yAxis:{type:'value',name:'Load Avg'},
                    series:[
                        {name:'Load1',type:'line',data:load1Data,smooth:true,lineStyle:{width:2}},
                        {name:'Load5',type:'line',data:load5Data,smooth:true,lineStyle:{width:2}},
                        {name:'Load15',type:'line',data:load15Data,smooth:true,lineStyle:{width:2}}
                    ]
                });

                for(var i=0;i<60;i++){ batteryPercentData.push(0); batteryPercentTimeLabels.push('--:--:--'); }
                batteryPercentChart.setOption({
                    color:['#1f77b4'],
                    title:{text:'Battery Percent (%)',left:'center'},
                    tooltip:{trigger:'axis'},
                    xAxis:{type:'category',data:batteryPercentTimeLabels},
                    yAxis:{type:'value',max:100,name:'%'},
                    series:[{name:'Battery Percent',type:'line',data:batteryPercentData,smooth:true,lineStyle:{width:2}}]
                });

                for(var i=0;i<60;i++){ batteryCurrentData.push(0); batteryCurrentTimeLabels.push('--:--:--'); }
                batteryCurrentChart.setOption({
                    color:['#ff7f0e'],
                    title:{text:'Battery Current (A)',left:'center'},
                    tooltip:{trigger:'axis'},
                    xAxis:{type:'category',data:batteryCurrentTimeLabels},
                    yAxis:{type:'value',name:'A'},
                    series:[{name:'Battery Current',type:'line',data:batteryCurrentData,smooth:true,lineStyle:{width:2}}]
                });

                for(var i=0;i<60;i++){ vbusVoltageData.push(0); vbusCurrentData.push(0); vbusPowerData.push(0); vbusTimeLabels.push('--:--:--'); }
                vbusChart.setOption({
                    color:['#2ca02c','#d62728','#9467bd'],
                    title:{text:'VBUS Metrics',left:'center'},
                    tooltip:{trigger:'axis'},
                    legend:{data:['VBUS Voltage (V)','VBUS Current (A)','VBUS Power (W)'],top:24},
                    grid:{top:56,left:48,right:48,bottom:36},
                    xAxis:{type:'category',data:vbusTimeLabels},
                    yAxis:{type:'value',name:'Value'},
                    series:[
                        {name:'VBUS Voltage (V)',type:'line',data:vbusVoltageData,smooth:true,lineStyle:{width:2}},
                        {name:'VBUS Current (A)',type:'line',data:vbusCurrentData,smooth:true,lineStyle:{width:2}},
                        {name:'VBUS Power (W)',type:'line',data:vbusPowerData,smooth:true,lineStyle:{width:2}}
                    ]
                });

                for(var i=0;i<60;i++){ fanRpmData.push(0); fanRpmTimeLabels.push('--:--:--'); }
                fanRpmChart.setOption({
                    color:['#d62728'],
                    title:{text:'Fan RPM Over Time',left:'center'},
                    tooltip:{trigger:'axis'},
                    xAxis:{type:'category',data:fanRpmTimeLabels},
                    yAxis:{type:'value',name:'RPM'},
                    series:[{name:'Fan RPM',type:'line',data:fanRpmData,smooth:true,lineStyle:{width:2}}]
                });

                // NEW: Battery temp chart init
                for(var i=0;i<60;i++){ batteryTempData.push(0); batteryTempTimeLabels.push('--:--:--'); }
                batteryTempChart.setOption({
                    color:['#17becf'],
                    title:{text:'Battery Temp (DS18B20) \u00B0F',left:'center'},
                    tooltip:{trigger:'axis'},
                    xAxis:{type:'category',data:batteryTempTimeLabels},
                    yAxis:{type:'value',name:'\u00B0F'},
                    series:[{name:'Battery Temp (\u00B0F)',type:'line',data:batteryTempData,smooth:true,lineStyle:{width:2}}]
                });

                processPieChart.setOption({
                    title:{text:'Top Process CPU Usage',left:'center'},
                    tooltip:{trigger:'item'},
                    legend:{orient:'vertical',left:'left'},
                    series:[{
                        name:'CPU Usage',type:'pie',radius:['40%','70%'],avoidLabelOverlap:false,
                        label:{show:true,formatter:'{b}: {d}%'},
                        labelLine:{show:true}, data:[]
                    }]
                });

                cpuGaugeChart.setOption({
                    title:{text:'Overall CPU Usage',left:'center'},
                    tooltip:{formatter:'{a} <br/>{b}: {c}%'},
                    series:[{name:'CPU Usage',type:'gauge',min:0,max:100,
                             detail:{formatter:'{value}%',fontSize:18},
                             data:[{value:0,name:'CPU'}]}]
                });
            }

            window.onload = function(){
                document.getElementById('links').innerHTML =
                  ['5000','5001','5002','5003','5004','5005']
                    .map(p => '<a href="http://' + location.hostname + ':' + p + '" target="_blank">:' + p + '</a>')
                    .join(' | ');
                initCharts();
                toggleFanInputs();
                document.querySelectorAll('input[name="fan_mode"]').forEach(function(el){
                  el.addEventListener('change', toggleFanInputs);
                });
                setInterval(updateData, 2000);
            }
        </script>
    </head>
    <body>
        <h1>System Dashboard</h1>
        <div class="toplinks">Quick links: <span id="links"></span></div>
        <div class="container">
            <div class="section">
                <h2>System Health</h2>
                <p><strong>Status:</strong> <span id="health_status">{{ data.health_status or 'N/A' }}</span></p>
                {% if data.health_status != 'OK' %}
                <p class="alert">Warning: System parameters exceed safe thresholds!</p>
                {% endif %}
                <p><strong>Uptime:</strong> <span id="uptime">{{ data.uptime or 'N/A' }}</span></p>
                <p><strong>Load Average (1m/5m/15m):</strong> <span id="load_avg">{{ data.load1 }}/{{ data.load5 }}/{{ data.load15 }}</span></p>
                <p><strong>System Power:</strong> <span id="system_power">{{ data.system_power }}</span>%</p>
                <p><strong>Pi throttled:</strong> <span id="throttled">{{ data.throttled_raw }}</span></p>
            </div>

            <div class="section">
                <h2>Network Activity</h2>
                <p><strong>SSID:</strong> <span id="ssid">{{ data.ssid or 'N/A' }}</span></p>
                <p><strong>Current IPs:</strong> <span id="ip_address">{{ data.ip_address or 'N/A' }}</span></p>
                <p><strong>Hotspot IP:</strong> <span id="hotspot_ip">N/A</span></p>
                <p><strong>Signal Strength:</strong> <span id="signal_strength">{{ data.signal_strength or 'N/A' }}%</span></p>
                <p><strong>Upload:</strong> <span id="net_upload">{{ data.net_upload or '0' }} KB/s</span> |
                   <strong>Download:</strong> <span id="net_download">{{ data.net_download or '0' }} KB/s</span></p>
            </div>

            <div class="section">
                <h2>Memory & Disk Usage</h2>
                <p><strong>Memory Usage:</strong> <span id="mem_usage">{{ data.mem_usage or '0' }}%</span></p>
                <p><strong>Disk Usage (Root):</strong> <span id="disk_usage">{{ data.disk_usage or '0' }}%</span></p>
                <h3>All Mounted Drives</h3>
                <table>
                    <thead><tr><th>Mountpoint</th><th>Usage (%)</th></tr></thead>
                    <tbody id="disk_details"></tbody>
                </table>
            </div>

            <div class="section">
                <h2>CPU Metrics</h2>
                <p><strong>CPU Usage:</strong> <span id="cpu_usage">{{ data.cpu_usage or '0' }}%</span></p>
                <p><strong>Current Frequency:</strong> <span id="current_freq">{{ data.current_freq or 'N/A' }} MHz</span></p>
                <p><strong>Minimum Frequency:</strong> <span id="min_freq">{{ data.min_freq or 'N/A' }} MHz</span></p>
                <p><strong>Maximum Frequency:</strong> <span id="max_freq">{{ data.max_freq or 'N/A' }} MHz</span></p>
            </div>

            <div class="section full-width">
                <h2>CPU Temperature &amp; Fan Speed</h2>
                <div class="chart-container" id="tempChart"></div>
            </div>

            <div class="section full-width">
                <h2>Fan Control</h2>
                <p><strong>CPU Temperature:</strong> <span id="temp">{{ data.temp_f or 'N/A' }}&deg;F</span></p>
                <p><strong>Fan Speed:</strong> <span id="fan_speed">{{ data.fan_speed or '0' }}%</span>
                   &nbsp;&nbsp;<strong>Fan RPM:</strong> <span id="fan_rpm">{{ data.fan_rpm or 'N/A' }}</span></p>
                <p><strong>Current Target Temp:</strong> <span id="current_target_temp">--</span></p>
                <p><strong>Temp Low:</strong> <span id="temp_min_f">{{ data.temp_min_f }}</span>&deg;F |
                   <strong>Temp High:</strong> <span id="temp_max_f">{{ data.temp_max_f }}</span>&deg;F |
                   <strong>Temp Avg:</strong> <span id="temp_avg_f">{{ data.temp_avg_f }}</span>&deg;F</p>

                <form method="post">
                    <div class="radio-group">
                        <input type="radio" id="auto_mode" name="fan_mode" value="automatic" {% if data.fan_mode == 'automatic' %}checked{% endif %}>
                        <label for="auto_mode">Automatic Mode</label><br>
                        <input type="radio" id="manual_mode" name="fan_mode" value="manual" {% if data.fan_mode == 'manual' %}checked{% endif %}>
                        <label for="manual_mode">Manual Mode</label><br>
                        <input type="radio" id="target_mode" name="fan_mode" value="target" {% if data.fan_mode == 'target' %}checked{% endif %}>
                        <label for="target_mode">Target Temperature Mode</label><br>
                        <input type="radio" id="quiet_mode" name="fan_mode" value="quiet" {% if data.fan_mode == 'quiet' %}checked{% endif %}>
                        <label for="quiet_mode">Quiet Mode</label><br>
                        <input type="radio" id="boost_mode" name="fan_mode" value="boost" {% if data.fan_mode == 'boost' %}checked{% endif %}>
                        <label for="boost_mode">Boost Mode</label><br>
                        <input type="radio" id="smart_fan" name="fan_mode" value="smart_fan" {% if data.fan_mode == 'smart_fan' %}checked{% endif %}>
                        <label for="smart_fan">SMART (dynamic)</label>
                    </div>
                    <div id="manual_settings" {% if data.fan_mode != 'manual' %}style="display:none;"{% endif %}>
                        <label for="manual_speed">Fan Speed (%): </label>
                        <input type="number" id="manual_speed" name="manual_speed" min="0" max="100" value="{{ (data.manual_speed if data.manual_speed else 50) }}">
                    </div>
                    <div id="target_settings" {% if data.fan_mode not in ['target', 'smart_fan'] %}style="display:none;"{% endif %}>
                        <label for="target_temp_f">Target Temp (&deg;F): </label>
                        <input type="number" id="target_temp_f" name="target_temp_f" min="50" max="200" value="{{ data.target_temp_f }}">
                    </div>

                    <button type="submit" class="button">Apply Settings</button>
                </form>

                <form method="post" style="margin-top:10px;">
                    <input type="hidden" name="reset_stats" value="1">
                    <button type="submit" class="button">Reset Temp Min/Max/Avg</button>
                </form>

                <div class="fan-detail">
                    <p><strong>Ambient Temp (DHT):</strong> <span id="ambient_temp">N/A</span></p>
                    <p><strong>Ambient Humidity:</strong> <span id="ambient_humidity">N/A</span></p>
                    <p><strong>SMART Fan reason:</strong> <span id="smart_fan_reason"></span></p>
                    <p><strong>SMART Power reason:</strong> <span id="smart_power_reason"></span></p>
                </div>
            </div>

            <div class="section full-width">
                <h2>Power Mode Selection</h2>
                <form method="post">
                    <div class="radio-group">
                        <input type="radio" id="high_performance" name="power_mode" value="high_performance" {% if data.power_mode == 'high_performance' %}checked{% endif %}>
                        <label for="high_performance">High Performance</label><br>
                        <input type="radio" id="balanced" name="power_mode" value="balanced" {% if data.power_mode == 'balanced' %}checked{% endif %}>
                        <label for="balanced">Balanced</label><br>
                        <input type="radio" id="low_power" name="power_mode" value="low_power" {% if data.power_mode == 'low_power' %}checked{% endif %}>
                        <label for="low_power">Low Power</label><br>
                        <input type="radio" id="conservative" name="power_mode" value="conservative" {% if data.power_mode == 'conservative' %}checked{% endif %}>
                        <label for="conservative">Conservative</label><br>
                        <input type="radio" id="on_demand" name="power_mode" value="on_demand" {% if data.power_mode == 'on_demand' %}checked{% endif %}>
                        <label for="on_demand">On Demand</label><br>
                        <input type="radio" id="smart_power" name="power_mode" value="smart_power" {% if data.power_mode == 'smart_power' %}checked{% endif %}>
                        <label for="smart_power">SMART Power</label>
                    </div>
                    <button type="submit" class="button">Apply Power Mode</button>
                </form>
                <p><strong>Current Power Mode:</strong> <span id="current_power_mode">{{ data.power_mode }}</span></p>
            </div>

            <div class="section full-width">
                <h2>UPS/Battery &amp; Power Metrics</h2>
                <p><strong>UPS State:</strong> <span id="battery_state">{{ data.battery_state }}</span></p>
                <p><strong>Battery Voltage:</strong> <span id="battery_voltage">{{ data.battery_voltage }}</span></p>
                <p><strong>Battery Percent:</strong> <span id="battery_percent">{{ data.battery_percent }}</span>%</p>
                <p><strong>Battery Current:</strong> <span id="battery_current">{{ data.battery_current }}</span></p>
                <p><strong>Remaining Capacity:</strong> <span id="battery_remaining">{{ data.battery_remaining }}</span> mAh</p>

                <!-- NEW: Battery temp (DS18B20) -->
                <p><strong>Battery Temp (DS18B20):</strong> <span id="battery_temp">N/A</span></p>

                <p><strong>Cell Voltages:</strong> <span id="cell_voltages">N/A</span></p>
                <p><strong>VBUS Voltage:</strong> <span id="vbus_voltage">{{ data.vbus_voltage }}</span></p>
                <p><strong>VBUS Current:</strong> <span id="vbus_current">{{ data.vbus_current }}</span></p>
                <p><strong>VBUS Power:</strong> <span id="vbus_power">{{ data.vbus_power }}</span></p>
                <p><strong>Estimated Time:</strong> <span id="time_remaining">N/A</span></p>
                <div class="extra-charts">
                    <div><div class="chart-container" id="batteryPercentChart"></div></div>
                    <div><div class="chart-container" id="batteryCurrentChart"></div></div>
                    <div><div class="chart-container" id="vbusChart"></div></div>
                    <div><div class="chart-container" id="cellVoltagesChart"></div></div>

                    <!-- NEW: Battery temp chart -->
                    <div><div class="chart-container" id="batteryTempChart"></div></div>
                </div>
            </div>

            <div class="section full-width">
                <h2>Network Activity</h2>
                <div class="chart-container" id="netChart"></div>
            </div>

            <div class="section full-width">
                <h2>Memory Usage</h2>
                <div class="chart-container" id="memChart"></div>
            </div>

            <div class="section full-width">
                <h2>Top Processes by CPU Usage</h2>
                <table>
                    <thead><tr><th>Process</th><th>CPU %</th></tr></thead>
                    <tbody id="top_processes"></tbody>
                </table>
            </div>
        </div>

        <div class="section full-width" style="margin-top:18px;">
            <h2>Additional System Metrics</h2>
            <div class="extra-charts">
                <div><div class="chart-container" id="cpuUsageChart"></div></div>
                <div><div class="chart-container" id="powerChart"></div></div>
                <div><div class="chart-container" id="diskChart"></div></div>
                <div><div class="chart-container" id="signalChart"></div></div>
                <div><div class="chart-container" id="freqChart"></div></div>
                <div><div class="chart-container" id="loadChart"></div></div>
                <div><div class="chart-container" id="fanRpmChart"></div></div>
            </div>
        </div>

        <div class="section full-width" style="margin-top:18px;">
            <h2>Extra: Top Processes &amp; CPU Gauge</h2>
            <div class="container" style="grid-gap:16px;">
                <div class="section"><div style="height:360px" id="processPieChart"></div></div>
                <div class="section"><div style="height:360px" id="cpuGaugeChart"></div></div>
            </div>
        </div>
    </body>
    </html>
    """
    return render_template_string(html, data=_snapshot())

@app.route("/status")
def status():
    return jsonify(_snapshot())

@app.route("/healthz")
def healthz():
    snapshot = _snapshot()
    return jsonify({
        "ok": True,
        "health_status": snapshot.get("health_status", "UNKNOWN"),
        "uptime": snapshot.get("uptime", ""),
    })

# -----------------------------------------------------------------------------
# MONITOR THREAD
# -----------------------------------------------------------------------------
def monitor_system():
    # Prime per-process cpu_percent so values aren’t always 0 initially
    try:
        psutil.cpu_percent(interval=None)
        for p in psutil.process_iter(['pid']):
            try:
                p.cpu_percent(interval=None)
            except Exception:
                pass
    except Exception:
        pass

    net_io_prev = psutil.net_io_counters()
    t_prev = time.time()

    last_gov_refresh = 0.0
    last_smart_apply = 0.0
    last_smart_gov = None

    while True:
        loop_start = time.time()

        # Refresh governor list occasionally
        if (loop_start - last_gov_refresh) > GOVERNOR_REFRESH_SEC:
            _set("available_governors", get_available_governors())
            last_gov_refresh = loop_start

        # CPU temp (robust)
        temp_c = read_cpu_temp_c()
        temp_f = temp_c * 9.0/5.0 + 32.0

        # min/max/avg
        with data_lock:
            if data["temp_min_f"] is None or temp_f < data["temp_min_f"]:
                data["temp_min_f"] = temp_f
            if data["temp_max_f"] is None or temp_f > data["temp_max_f"]:
                data["temp_max_f"] = temp_f
            data["temp_sum_f"] += temp_f
            data["temp_count"] += 1
            data["temp_avg_f"] = data["temp_sum_f"] / max(1, data["temp_count"])

        # CPU/Memory/Disk
        cpu_usage = psutil.cpu_percent(interval=None)
        mem = psutil.virtual_memory()
        mem_usage = mem.percent
        root_usage = psutil.disk_usage('/')
        disk_usage = root_usage.percent

        # disks info
        disks_info = []
        for part in psutil.disk_partitions(all=False):
            try:
                usage = psutil.disk_usage(part.mountpoint)
                disks_info.append({'mountpoint': part.mountpoint, 'percent': usage.percent})
            except Exception:
                pass

        # Network KB/s (true per-second)
        net_io = psutil.net_io_counters()
        t_now = time.time()
        dt = max(0.25, t_now - t_prev)

        net_upload = (net_io.bytes_sent - net_io_prev.bytes_sent) / 1024.0 / dt
        net_download = (net_io.bytes_recv - net_io_prev.bytes_recv) / 1024.0 / dt

        net_io_prev = net_io
        t_prev = t_now

        # Uptime & network info
        uptime = get_uptime()
        ssid, ip_address, hotspot_ip, signal_strength = get_network_info()

        # Top processes (best-effort)
        processes = []
        for proc in psutil.process_iter(['pid','name']):
            try:
                processes.append({"name": proc.info.get("name",""), "cpu": proc.cpu_percent(interval=None)})
            except Exception:
                pass
        top_procs = sorted(processes, key=lambda x: x.get('cpu',0), reverse=True)[:5]
        top_procs = [{'name': p.get('name',''), 'cpu': round(p.get('cpu',0), 1)} for p in top_procs]

        # CPU freq
        cpu_freq = psutil.cpu_freq()
        if cpu_freq:
            current_freq = int(cpu_freq.current)
            min_freq = int(cpu_freq.min) if cpu_freq.min else 0
            max_freq = int(cpu_freq.max) if cpu_freq.max else 0
        else:
            current_freq = 0; min_freq = 0; max_freq = 0

        # Load average
        try:
            load1, load5, load15 = psutil.getloadavg()
        except Exception:
            load1 = load5 = load15 = 0.0

        # UPS
        ups = read_ups_info()

        # NEW: DS18B20 battery temperature
        batt_temp = get_battery_temp_ds18b20()

        # Pi throttling
        throttled_raw = get_throttled_raw()
        throttled_flags, throttled_val = parse_throttled_flags(throttled_raw)

        # Health & synthetic system power
        health_status = "OK"
        critical_c = (TEMP_CRITICAL_F - 32.0)*5.0/9.0
        if (temp_c >= critical_c or cpu_usage >= CPU_USAGE_THRESHOLD or mem_usage >= MEM_USAGE_THRESHOLD):
            health_status = "CRITICAL"
        # If Pi is currently undervoltage/throttled, also CRITICAL
        if throttled_val & (0x1 | 0x2 | 0x4 | 0x8):
            health_status = "CRITICAL"

        system_power = cpu_usage * 0.6 + mem_usage * 0.4
        system_power = int(min(system_power, 100))

        # FAN control
        fan_speed = set_fan_speed(temp_c)
        fan_rpm = read_fan_rpm()
        display_target = compute_display_target_temp_f()

        # SMART power: if selected, adjust governor (cooldown + only if changed)
        snap = _snapshot()
        if snap.get("power_mode") == "smart_power":
            gov, reason = smart_power_governor_and_reason(cpu_usage, int(snap.get("battery_percent", 0)))
            _set("smart_power_reason", reason)

            av = snap.get("available_governors", [])
            should_try = (gov in av) if av else True

            if should_try:
                now = time.time()
                if (gov != last_smart_gov) and ((now - last_smart_apply) >= SMART_POWER_COOLDOWN_SEC):
                    try:
                        run_cpupower(["frequency-set", "--governor", gov])
                        last_smart_gov = gov
                        last_smart_apply = now
                    except Exception as e:
                        logging.error(f"SMART power set governor failed: {e}")

        # Update shared data (one shot)
        upd = {
            "temp_c": temp_c,
            "temp_f": temp_f,

            "fan_speed": fan_speed,
            "fan_rpm": fan_rpm,
            "display_target_temp_f": display_target,

            "cpu_usage": cpu_usage,
            "mem_usage": mem_usage,
            "disk_usage": disk_usage,
            "disks_info": disks_info,

            "net_upload": net_upload,
            "net_download": net_download,
            "ssid": ssid,
            "ip_address": ip_address,
            "hotspot_ip": hotspot_ip,
            "signal_strength": signal_strength,

            "uptime": uptime,
            "health_status": health_status,
            "top_processes": top_procs,

            "current_freq": current_freq,
            "min_freq": min_freq,
            "max_freq": max_freq,
            "load1": load1,
            "load5": load5,
            "load15": load15,
            "system_power": system_power,

            "throttled_raw": throttled_raw,
            "throttled_flags": throttled_flags
        }
        upd.update(ups)
        upd.update(batt_temp)
        _update(upd)

        # Keep loop cadence steady-ish
        elapsed = time.time() - loop_start
        sleep_for = max(0.2, MONITOR_INTERVAL - elapsed)
        time.sleep(sleep_for)

# -----------------------------------------------------------------------------
# MAIN
# -----------------------------------------------------------------------------
if __name__ == "__main__":
    load_settings()
    initialize_pwm()

    # Initial governor list
    _set("available_governors", get_available_governors())

    # APPLY saved settings immediately on boot (this was missing)
    apply_startup_settings()

    if DHT_BACKEND:
        threading.Thread(target=_dht_read_loop, daemon=True).start()

    threading.Thread(target=monitor_system, daemon=True).start()
    logging.info("Started system monitoring thread.")

    bind_host = os.environ.get("FAN_BIND_HOST", "0.0.0.0")
    bind_port = int(os.environ.get("FAN_PORT", "5000"))
    app.run(host=bind_host, port=bind_port)
