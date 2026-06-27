# Deployment Guide

## Install

```bash
git clone https://github.com/prokyle123/pi-power-thermal-dashboard.git
cd pi-power-thermal-dashboard
sudo bash install.sh
```

The service starts automatically after installation.

## Service commands

```bash
sudo systemctl status pi-power-dashboard.service --no-pager -l
sudo systemctl restart pi-power-dashboard.service
sudo systemctl stop pi-power-dashboard.service
sudo systemctl disable --now pi-power-dashboard.service
sudo journalctl -u pi-power-dashboard.service -f
```

## Update from GitHub

```bash
cd /opt/pi-power-dashboard
sudo git pull
sudo bash install.sh
```

If you cloned the repo elsewhere, run the installer from that checkout instead. The installer synchronizes the project to `/opt/pi-power-dashboard`.

## Network access

The service binds to all interfaces by default at port `5000`.

Use it from a trusted local device:

```text
http://PI-IP-ADDRESS:5000
```

For access outside your home network, put it behind an authenticated VPN or reverse proxy. Do not expose the service publicly without adding your own authentication and transport security.

## Systemd override example

```bash
sudo systemctl edit pi-power-dashboard.service
```

```ini
[Service]
Environment=FAN_PORT=5050
Environment=FAN_MONITOR_INTERVAL=2.0
Environment=DHT_TYPE=DHT22
Environment=DHT_PIN=21
```

Apply:

```bash
sudo systemctl daemon-reload
sudo systemctl restart pi-power-dashboard.service
```
