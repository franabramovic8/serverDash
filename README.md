# serverDash

A private, real-time dashboard for this Ubuntu NAS. It reports CPU load, RAM, CPU temperature, CPU package power when a sensor is available, system disk usage, simplified SMART health, network link speed and live traffic, internet reachability and latency, Tailscale, Samba shares, running NAS services, and live listening ports. It has a persistent light/dark theme, colorblind-friendly charts, and responsive layouts for phones and tablets.

## Install on the NAS

Copy or clone this repository on the NAS, then run the installer from the Linux account that should be allowed to sign in:

```sh
sudo sh ./install.sh
```

The installer uses that invoking account as the only dashboard login. The web app checks the username and password against the NAS's PAM account rules and does not store the password. It installs `smartmontools`, `python3-pam`, and `speedtest-cli`, and creates a dedicated unprivileged web service plus a narrowly scoped local helper for PAM and read-only hardware data.

Open the dashboard at `https://<nas-lan-address>:8443` or `https://<nas-tailscale-address>:8443`. The server binds to IPv4 interfaces so it can be reached directly over the LAN and through Tailscale. The installation creates a self-signed TLS certificate using the NAS's current addresses and hostnames. Traffic is encrypted, but browsers will show a trust warning until that certificate is trusted on the device.

## What the readings mean

- CPU and memory refresh every three seconds. The CPU card also has an optional 30-second all-thread stress test that starts only when clicked and can be stopped early.
- Power is CPU package power from Intel RAPL; it is not the whole NAS's wall power.
- Disk usage shows the system volume. SMART details are read only when the health dropdown is opened.
- Live receive/send rates measure all traffic on the NAS's primary network interface, including local transfers. Link speed is the negotiated Ethernet speed.
- Internet status checks DNS resolution and a connection to Cloudflare's public resolver. The speed test button runs from the NAS and transfers data; it has no cooldown.
- Service indicators cover Pi-hole DNS, Samba, Tailscale, SSH, Cockpit, Transmission, Jellyfin, and the host firewall. The live ports list shows listening port numbers, protocols, service purposes, bound interfaces, and links for web services.
- Use the theme button in the header to switch light/dark mode. The choice is saved in this browser.

## Media services

The NAS media setup stores Transmission downloads in `/srv/nas/shared/Downloads`. Completed downloads are under `complete`, and in-progress files are under `incomplete`. This is inside the existing Samba `[shared]` share, so it appears under `/shared/Downloads` for SMB users. Transmission creates group-readable files; Jellyfin can read completed files from `complete`.

Transmission's web interface uses port `9091` with RPC authentication. Jellyfin uses port `8096`. The configured peer port is `51413` over TCP and UDP; router port forwarding remains disabled unless you choose to enable it separately. The Jellyfin library is named `Downloads` and monitors the completed-download folder as mixed content; dedicated movie, TV, and music libraries can be added later if media is sorted into separate folders.

## Change media service passwords

Run the interactive password changer on the NAS from the repository folder:

```sh
sudo python3 ./scripts/change_service_passwords.py
```

It asks for the current Jellyfin password and prompts twice for each new password without echoing them. It updates Jellyfin through its local API and changes Transmission's RPC password in its settings, restarting Transmission only if it was already running. The script does not change the NAS/SSH or dashboard login. Existing saved credentials are updated only when the root-only note uses recognizable `Jellyfin password:` and `Transmission password:` lines. For non-standard installs, set `JELLYFIN_URL`, `TRANSMISSION_SERVICE`, `TRANSMISSION_SETTINGS`, or `SERVICE_CREDENTIALS_FILE` before running it.

## Update

Pull the latest repository changes and run `sudo ./install.sh` again. The installer preserves the current TLS certificate and account configuration.

The dashboard uses port `8443` so it does not conflict with Pi-hole on ports `80` and `443`, or Cockpit on `9090`.

## Docker deployment

The dashboard app can run in Docker with `docker compose up -d --build`. It uses host networking and read-only mounts for host metrics and TLS files. The existing `serverdash-privileged.service` remains on the host because it provides the restricted hardware and PAM socket. The included `serverdash-compose.service` starts Compose after Docker and the helper are ready, and the container uses `restart: unless-stopped`.

