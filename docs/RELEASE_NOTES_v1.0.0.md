# Raspberry Pi Power & Thermal Dashboard v1.0.0

Initial public release of a local Raspberry Pi / Linux SBC monitoring, cooling, and power-control dashboard.

## Highlights

- Local Flask dashboard with live system telemetry
- PWM fan control, fan RPM, and six fan modes
- CPU governor profiles and adaptive Smart Power
- Raspberry Pi thermal/throttling/undervoltage visibility
- Compatible I²C UPS telemetry at address `0x2D`
- DS18B20 battery-temperature auto-detection and graphs
- Optional DHT11/DHT22 ambient sensor support
- Network, storage, process, load, frequency, VBUS, battery, and thermal charts
- systemd unit plus installer

## Notes

This is intended for trusted local networks. The service controls local hardware and runs as root to access PWM, I²C, and CPU-governor interfaces. Verify your hardware wiring and UPS register-map compatibility before unattended use.
