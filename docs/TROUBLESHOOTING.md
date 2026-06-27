# Troubleshooting

## Dashboard does not open

```bash
sudo systemctl status pi-power-dashboard.service --no-pager -l
sudo journalctl -u pi-power-dashboard.service -n 100 --no-pager
ss -ltnp | grep ':5000'
curl -fsS http://127.0.0.1:5000/healthz
```

## ECharts are missing or graphs are blank

The installer downloads `static/echarts.min.js`.

```bash
ls -lh /opt/pi-power-dashboard/static/echarts.min.js
sudo bash /opt/pi-power-dashboard/install.sh
```

## Fan says unavailable

Verify the hardware exposes a PWM path:

```bash
find /sys/class/hwmon -name pwm1 -o -name fan1_input
```

Some fan HATs use different drivers or paths and cannot be controlled by this implementation without an adapter layer.

## UPS data is zero or unavailable

Check I²C visibility:

```bash
sudo i2cdetect -y 1
```

The code expects a compatible device at `0x2D`. If it appears at another address or uses a different register map, update the reader before relying on the values.

## DS18B20 is not detected

```bash
ls -la /sys/bus/w1/devices/
find /sys/bus/w1/devices -name w1_slave -print
```

Enable the 1-Wire interface in your firmware configuration and verify sensor wiring, pull-up resistor requirements, and power.

## CPU governor controls do not work

```bash
cpupower frequency-info --governors
```

The host must expose a supported CPU frequency governor and the `cpupower` utility. The dashboard continues to monitor even when a requested governor is unavailable.

## Throttling flags remain after fixing power

`vcgencmd get_throttled` includes both current conditions and historical flags. A historical undervoltage flag can remain until reboot even after power is stable.
