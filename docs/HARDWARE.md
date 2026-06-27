# Hardware and Sensor Notes

## Supported host

The dashboard is intended for Raspberry Pi and Linux SBC builds. It also works in a reduced monitoring-only mode on general Linux hosts.

## PWM fan control

The app searches for Linux hwmon fan files:

```text
/sys/class/hwmon/hwmon*/pwm1
/sys/class/hwmon/hwmon*/pwm1_enable
/sys/class/hwmon/hwmon*/fan1_input
```

A fan that does not expose those paths will not be controllable by this code. The rest of the dashboard still runs.

Because the service changes PWM and CPU governors, it runs as `root` in the supplied systemd unit. Review that choice before modifying the service for your own security model.

## I²C UPS reader

The source expects a compatible UPS controller at I²C address `0x2D`.

Before using it:

```bash
sudo i2cdetect -y 1
```

The device address should appear as `2d`. The project reads VBUS, battery, state, time estimates, and four cell voltages using the register map included in `fan_dashboard.py`.

The address alone does not guarantee compatibility. Check your UPS documentation and validate readings against the hardware.

## DS18B20 / 1-Wire

The app does not hard-code the DS18B20 bus pin. It looks for the Linux sysfs device created after you enable 1-Wire and wire the sensor.

Verify detection:

```bash
ls /sys/bus/w1/devices/28-*
cat /sys/bus/w1/devices/28-*/w1_slave
```

Once a `28-*` device is present, the dashboard should identify it automatically.

## DHT11 / DHT22

The default expected sensor is a DHT22 on BCM GPIO 21. Set a different pin/type with a systemd override:

```bash
sudo systemctl edit pi-power-dashboard.service
```

```ini
[Service]
Environment=DHT_TYPE=DHT11
Environment=DHT_PIN=4
```

Then reload and restart:

```bash
sudo systemctl daemon-reload
sudo systemctl restart pi-power-dashboard.service
```
