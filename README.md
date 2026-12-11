# serverDash

A private, real-time dashboard for this Ubuntu NAS. It reports CPU load, RAM, CPU temperature, CPU package power when a sensor is available, system disk usage, simplified SMART health, network link speed and live traffic, internet reachability and latency, Tailscale, Samba shares, and key NAS services.

## Install on the NAS

Copy or clone this repository on the NAS, then run the installer from the Linux account that should be allowed to sign in:

```sh
sudo sh ./install.sh
```

The installer uses that invoking account as the only dashboard login. The web app checks the username and password against the NAS's PAM account rules and does not store the password. It installs `smartmontools`, `python3-pam`, and `speedtest-cli`, and creates a dedicated unprivileged web service plus a narrowly scoped local helper for PAM and read-only hardware data.

Open the dashboard at `https://<nas-lan-address>:8443` or `https://<nas-tailscale-address>:8443`. The server binds to IPv4 interfaces so it can be reached directly over the LAN and through Tailscale. The installation creates a self-signed TLS certificate using the NAS's current addresses and hostnames. Traffic is encrypted, but browsers will show a trust warning until that certificate is trusted on the device.

## What the readings mean

- CPU and memory refresh every three seconds.
- Power is CPU package power from Intel RAPL; it is not the whole NAS's wall power.
- Disk usage shows the system volume. SMART details are read only when the health dropdown is opened.
- Live receive/send rates measure all traffic on the NAS's primary network interface, including local transfers. Link speed is the negotiated Ethernet speed.
- Internet status checks DNS resolution and a connection to Cloudflare's public resolver. The speed test button runs from the NAS and transfers data; it is limited to one run every five minutes.
- Service indicators cover Pi-hole DNS, Samba, Tailscale, SSH, Cockpit, and the host firewall. Samba share names are shown without revealing their filesystem paths.

## Update

Pull the latest repository changes and run `sudo ./install.sh` again. The installer preserves the current TLS certificate and account configuration.

The dashboard uses port `8443` so it does not conflict with Pi-hole on ports `80` and `443`, or Cockpit on `9090`.
