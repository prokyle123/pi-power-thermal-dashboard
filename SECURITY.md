# Security

This dashboard binds to a local network interface by default and has no built-in login.

- Do not expose it directly to the public internet.
- Use a trusted LAN, VPN, or an authenticated reverse proxy for remote access.
- The supplied service runs as root because PWM fan control, I²C access, and CPU governor changes typically require elevated privileges.
- Review the code and systemd service before deploying on hardware you care about.
- Do not share `settings.json`, logs, network addresses, or screenshots containing sensitive host details in public issues.
