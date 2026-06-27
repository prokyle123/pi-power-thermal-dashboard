# Raspberry Pi Power & Thermal Dashboard

![Python](https://img.shields.io/badge/Python-3.9%2B-blue)
![Flask](https://img.shields.io/badge/Web-Flask-black)
![Raspberry Pi](https://img.shields.io/badge/Hardware-Raspberry%20Pi-red)
![Local First](https://img.shields.io/badge/Telemetry-Local--First-success)
![License](https://img.shields.io/badge/License-MIT-green)

A local web dashboard and control service for Raspberry Pi and Linux SBC builds that need **thermal management, fan control, CPU governor control, power/UPS telemetry, sensor monitoring, and live system visibility** in one place.

This project turns a Pi into a small command center: it monitors CPU temperature, load, memory, storage, networking, fan RPM, optional DHT temperature/humidity, an auto-detected DS18B20 battery sensor, compatible I²C UPS data, and Raspberry Pi undervoltage/throttling status. It also gives you fan modes and power modes from a browser.

![Dashboard preview](assets/dashboard-preview.svg)

> **Local-first:** The dashboard is meant for a trusted local network. It has no built-in authentication and should not be exposed directly to the public internet.

---

## What It Does

- Real-time Flask dashboard on port `5000`
- CPU temperature, CPU load, memory, disk, uptime, process usage, CPU frequency, and load averages
- Network SSID, IP addresses, Wi-Fi signal, upload/download rate, and hotspot hint
- Raspberry Pi active-cooler PWM fan output and fan RPM monitoring
- Fan modes: **Automatic, Manual, Target Temperature, Quiet, Boost, and Smart Fan**
- CPU power modes: **High Performance, Balanced, Low Power, Conservative, On Demand, and Smart Power**
- Persistent fan and governor selections across restarts
- Raspberry Pi `vcgencmd get_throttled` parsing for current and historical undervoltage / throttling flags
- I²C UPS telemetry from a compatible device at address `0x2D`
- Battery percentage, voltage, current, estimated charging/discharging time, VBUS metrics, and individual cell voltages
- Auto-detected DS18B20 / Dallas 1-Wire battery temperature with graphing
- Optional DHT11/DHT22 ambient temperature and humidity sensor support
- Live ECharts graphs for thermal, fan, network, CPU, storage, UPS, VBUS, battery, fan RPM, signal, frequency, and load data
- `systemd` service and one-command installer

---

## How It Works

The dashboard runs as a local Python service on the Pi or Linux SBC.

1. **The monitoring thread collects system data**  
   `psutil`, Linux sysfs files, networking tools, and Raspberry Pi utilities provide temperature, CPU, memory, disk, network, frequency, and throttle telemetry.

2. **Hardware telemetry is added when available**  
   The app attempts to read a compatible I²C UPS at `0x2D`, auto-detects DS18B20 sensors exposed through Linux 1-Wire sysfs, and can read an optional DHT11/DHT22 sensor.

3. **Fan control applies the selected strategy**  
   The app looks for the Raspberry Pi PWM fan sysfs interface, writes an appropriate duty cycle, and reads fan RPM when available.

4. **Power mode controls CPU frequency governors**  
   Selected modes are applied with `cpupower`. Smart Power selects a governor based on CPU use and battery state while using a cooldown so it does not repeatedly spam governor changes.

5. **The browser dashboard refreshes from `/status`**  
   The UI requests JSON telemetry every two seconds and updates cards, tables, charts, sensor data, and controller state without a page reload.

```text
Raspberry Pi / Linux SBC
        ↓
CPU + Network + Disk + Load + Sysfs Fan + vcgencmd
        ↓
Optional DHT11/DHT22 + DS18B20 + I²C UPS
        ↓
Local Python Monitoring + Fan / Governor Controller
        ↓
Flask + ECharts Dashboard on Port 5000
```

---

## Dashboard Highlights

| Area | What You See |
| --- | --- |
| **System Health** | Uptime, load averages, calculated system-load score, and Pi throttling/undervoltage flags |
| **CPU & Thermal** | CPU temp, min/max/average temperature, live graph, fan speed, RPM, and target temperature |
| **Fan Controls** | Automatic, manual, target, quiet, boost, and smart fan modes |
| **Power Controls** | CPU governor presets plus adaptive Smart Power |
| **UPS & Battery** | Battery state, percent, voltage/current, remaining capacity, VBUS, cells, and time estimates |
| **Sensors** | DHT ambient temperature/humidity and auto-detected DS18B20 battery temperature |
| **Network** | SSID, interface addresses, signal strength, live upload/download graph |
| **Storage & Processes** | Mounted disks, root usage, memory, top CPU processes, frequency and load graphs |

---

## Hardware Support

### Raspberry Pi fan

The fan controller is designed around the PWM/fan sysfs interface used by Raspberry Pi active-cooler style fan hardware:

```text
/sys/class/hwmon/hwmon*/pwm1
/sys/class/hwmon/hwmon*/pwm1_enable
/sys/class/hwmon/hwmon*/fan1_input
```

When those files are not present, the dashboard continues to run but fan control and RPM telemetry will be unavailable.

### I²C UPS

The UPS reader expects a compatible I²C telemetry device at address `0x2D`. It reads battery state, VBUS values, battery measurements, and four cell voltages using the register layout implemented in `fan_dashboard.py`.

This is hardware-specific. Confirm your UPS uses the same address and register layout before relying on it.

### DS18B20 battery sensor

The app scans Linux 1-Wire sysfs for the first matching `28-*` device and reads:

```text
/sys/bus/w1/devices/28-*/w1_slave
```

Enable 1-Wire in your Pi configuration first. The dashboard detects the sensor ID automatically once it is exposed by the kernel.

### DHT11 / DHT22 sensor

DHT support is optional. The default is `DHT22` on BCM GPIO `21`. Override it through systemd environment variables:

```ini
Environment=DHT_TYPE=DHT22
Environment=DHT_PIN=21
```

---

## Quick Start

Clone the repository onto the Linux machine that will host the dashboard:

```bash
git clone https://github.com/prokyle123/pi-power-thermal-dashboard.git
cd pi-power-thermal-dashboard
```

Run the installer:

```bash
sudo bash install.sh
```

The installer deploys the app to:

```text
/opt/pi-power-dashboard
```

Then open the dashboard from a trusted device on the same network:

```text
http://YOUR-PI-IP:5000
```

Check the service:

```bash
sudo systemctl status pi-power-dashboard.service --no-pager -l
```

---

## Install Details

The installer:

1. Installs needed system packages where they are available.
2. Creates a virtual environment with access to system packages so `python3-smbus` can be used.
3. Installs Python requirements.
4. Downloads a local copy of ECharts for the dashboard graphs.
5. Installs and starts the `pi-power-dashboard.service` unit.
6. Stores persisted settings in `/var/lib/pi-power-dashboard/settings.json`.
7. Sends logs to `/var/log/pi-power-dashboard/dashboard.log` and the systemd journal.

After install:

```bash
sudo systemctl restart pi-power-dashboard.service
sudo journalctl -u pi-power-dashboard.service -f
```

Health endpoint:

```text
http://YOUR-PI-IP:5000/healthz
```

Raw telemetry endpoint:

```text
http://YOUR-PI-IP:5000/status
```

---

## Configuration

The dashboard is primarily configured through environment variables in the systemd unit or an override.

Create an override:

```bash
sudo systemctl edit pi-power-dashboard.service
```

Example:

```ini
[Service]
Environment=FAN_PORT=5000
Environment=FAN_BIND_HOST=0.0.0.0
Environment=FAN_MONITOR_INTERVAL=1.5
Environment=DHT_TYPE=DHT22
Environment=DHT_PIN=21
Environment=DS18B20_GLOB=/sys/bus/w1/devices/28-*
```

Apply the changes:

```bash
sudo systemctl daemon-reload
sudo systemctl restart pi-power-dashboard.service
```

### Available environment variables

| Variable | Default | Purpose |
| --- | --- | --- |
| `FAN_PORT` | `5000` | Dashboard web port |
| `FAN_BIND_HOST` | `0.0.0.0` | Interface the server listens on |
| `FAN_MONITOR_INTERVAL` | `1.5` | Telemetry loop interval in seconds |
| `FAN_SETTINGS_PATH` | app folder | Persistent fan/power preference file |
| `FAN_LOG_PATH` | app folder | Dashboard log file |
| `DHT_TYPE` | `DHT22` | Choose `DHT22` or `DHT11` |
| `DHT_PIN` | `21` | DHT BCM pin number |
| `DS18B20_GLOB` | `/sys/bus/w1/devices/28-*` | Sensor discovery glob |

See [Hardware and Sensors](docs/HARDWARE.md) and [Deployment Guide](docs/DEPLOYMENT.md) for more.

---

## Fan Modes

| Mode | Behavior |
| --- | --- |
| **Automatic** | Ramps fan speed based on configured low/high temperature thresholds. |
| **Manual** | Holds a selected PWM duty percentage. |
| **Target** | Ramps around a selected target temperature with hysteresis. |
| **Quiet** | Keeps noise lower until a thermal safety threshold is reached. |
| **Boost** | Favors higher cooling based on temperature and CPU load. |
| **Smart Fan** | Adjusts the target using ambient temperature and battery percentage. |

## Power Modes

| Mode | Governor |
| --- | --- |
| **High Performance** | `performance` |
| **Balanced** | `ondemand` |
| **Low Power** | `powersave` |
| **Conservative** | `conservative` |
| **On Demand** | `ondemand` |
| **Smart Power** | Picks a governor from CPU load and battery level |

Governor availability varies by kernel and distribution. The dashboard checks what the host reports before attempting a change.

---

## Important Notes

- **System Power** is a calculated CPU/memory load score for quick visual health, not a physical watt meter reading.
- The I²C UPS implementation is tailored to the registers in this source. Verify compatibility before using it with other UPS HATs.
- CPU governors and PWM fan control usually require root privileges. The supplied systemd service runs as root for that reason.
- The dashboard has no login screen. Keep it on a trusted network or place it behind an authenticated VPN/reverse proxy.
- Do not expose port `5000` directly to the public internet.
- This project monitors and controls the local host. Test fan modes and governor behavior on your own hardware before leaving it unattended.

---

## Project Layout

```text
pi-power-thermal-dashboard/
├── fan_dashboard.py             # Flask dashboard, telemetry loop, and controller
├── install.sh                   # Linux installer
├── requirements.txt             # Python dependencies
├── systemd/
│   └── pi-power-dashboard.service
├── static/
│   └── .gitkeep                 # ECharts is downloaded during install
├── assets/
│   └── dashboard-preview.svg
├── docs/
│   ├── DEPLOYMENT.md
│   ├── HARDWARE.md
│   └── TROUBLESHOOTING.md
├── .github/
│   └── workflows/python-check.yml
├── CHANGELOG.md
├── SECURITY.md
└── LICENSE
```

---

## Not Affiliated

This is an independent Raspberry Pi / Linux SBC project. It is not affiliated with Raspberry Pi Ltd., Waveshare, or any specific UPS HAT vendor.

---

## License

Released under the [MIT License](LICENSE).
