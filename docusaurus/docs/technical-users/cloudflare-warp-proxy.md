---
sidebar_position: 8.5
title: Free proxy with Cloudflare WARP
description: Set up a free SOCKS5 proxy from scratch with Cloudflare WARP over WireGuard (wgcf and wireproxy) and use it in VulquantaFS.
---

# Free proxy with Cloudflare WARP

Cloudflare WARP is a free service that carries traffic through an encrypted tunnel to Cloudflare's network. This page turns it into a SOCKS5 proxy on your own Linux server, for the [`network.proxies`](./proxies.md) settings of VulquantaFS. You need no domain, no Cloudflare login and no payment.

```
VulquantaFS ──socks5h──> wireproxy (:40000) ══WireGuard══> Cloudflare ──> Telegram, Discord, ...
```

| Part | What it does |
|---|---|
| [wgcf](https://github.com/ViRb3/wgcf) | Registers a free WARP device and writes its WireGuard profile. Needed once. |
| [wireproxy](https://github.com/windtf/wireproxy) | Opens the WireGuard tunnel and offers it as a SOCKS5 proxy. Runs all the time. |

Both are unofficial tools that Cloudflare does not support.

## Is this for you?

It helps when your provider's route to Telegram or Discord is slow or blocked, or when those services should not see your server's own address. On the connection this setup was first used on, one speed test gave about 73 Mbit/s down through WARP against about 30 without it; upload stayed the same at about 26. Yours can turn out faster or slower, so [measure it](#7-compare-the-speed).

It is not an anonymity service: Cloudflare knows your address and sees which servers you connect to. You share the outgoing address with other WARP users, so a service may be stricter with it.

## Why WireGuard, and not the official client?

The official client (`warp-cli`) has a proxy mode of its own, and it is the obvious first choice. We started there and moved away from it:

- **Its proxy mode cannot use WireGuard.** Since the Linux release of October 2025, proxy mode [only works with the MASQUE protocol](https://developers.cloudflare.com/changelog/post/2025-10-07-warp-linux-ga/). If MASQUE is unstable on your line, there is no other protocol to switch to. On our server the tunnel dropped during long runs, and every transfer going through it failed with it.
- **It only listens on `127.0.0.1`.** A Docker container on its own network cannot reach that address on the host. wireproxy can listen on any address.
- **WireGuard has little to go wrong.** It has no session that needs to be set up again after a hiccup: once the line is back, it continues with a new handshake.
- **It leaves the rest of the server alone.** wireproxy runs WireGuard inside its own process, without a network interface, routes or DNS changes. SSH and everything else keep their normal connection; only programs you point at the proxy use the tunnel.

MASQUE is not a bad protocol, and Cloudflare's own tests show it to be fast in proxy mode. If the official client is stable for you and VulquantaFS runs outside Docker, you can keep it.

**One tunnel for everything.** Telegram and Discord share one proxy port. A second port on the same tunnel would not add bandwidth.

## Setup from scratch

The commands are for a Linux server with systemd. Run them as `root`, in one session.

### 1. Turn off the official client

Skip this if you never installed it. It uses port 40000 by default, the same port as below.

```bash
systemctl disable --now warp-svc
```

### 2. Install wgcf and wireproxy

Newer versions are on the release pages of [wgcf](https://github.com/ViRb3/wgcf/releases) and [wireproxy](https://github.com/windtf/wireproxy/releases). The checksum lines have to end in `OK`; stop if one does not.

```bash
WGCF=2.3.1
WIREPROXY=1.1.3
case "$(uname -m)" in x86_64) ARCH=amd64 ;; aarch64) ARCH=arm64 ;; *) echo "Pick the right file by hand" ;; esac

cd "$(mktemp -d)"
curl -fLO "https://github.com/ViRb3/wgcf/releases/download/v$WGCF/wgcf_${WGCF}_linux_$ARCH"
curl -fL "https://github.com/ViRb3/wgcf/releases/download/v$WGCF/checksums.txt" | sha256sum --ignore-missing -c -
curl -fLO "https://github.com/windtf/wireproxy/releases/download/v$WIREPROXY/wireproxy_linux_$ARCH.tar.gz"
curl -fL "https://github.com/windtf/wireproxy/releases/download/v$WIREPROXY/checksums.txt" | sha256sum --ignore-missing -c -

tar xzf "wireproxy_linux_$ARCH.tar.gz" wireproxy
install -m 755 "wgcf_${WGCF}_linux_$ARCH" /usr/local/bin/wgcf
install -m 755 wireproxy /usr/local/bin/wireproxy
```

### 3. Create the WARP profile

`--accept-tos` accepts [Cloudflare's terms](https://www.cloudflare.com/application/terms/) for you. `--keepalive` sends a small packet every 25 seconds, so a router in between does not forget a quiet tunnel.

```bash
mkdir -p /etc/wireproxy && cd /etc/wireproxy
umask 077
wgcf register --accept-tos
wgcf generate --keepalive
```

This writes `wgcf-account.toml` (the registration) and `wgcf-profile.conf` (the tunnel). Both contain secret keys: never share or commit them.

### 4. Configure the proxy

This also makes a random password and prints it. You need it in the steps below.

```bash
PROXY_PASSWORD="$(od -An -N24 -tx1 /dev/urandom | tr -d ' \n')"
cat > /etc/wireproxy/wireproxy.conf <<CONF
WGConfig = /etc/wireproxy/wgcf-profile.conf

[Socks5]
BindAddress = 0.0.0.0:40000
Username = vulquantafs
Password = $PROXY_PASSWORD
CONF
wireproxy -n -c /etc/wireproxy/wireproxy.conf
echo "Proxy password: $PROXY_PASSWORD"
```

The check has to print `Config OK`. The password stays readable in `/etc/wireproxy/wireproxy.conf`.

:::warning Keep the password
`0.0.0.0` makes the proxy reachable for Docker containers, but also for everyone who can reach your server. The password keeps strangers from sending traffic through it. SOCKS5 does not encrypt the password, so never forward port 40000 in your router. If VulquantaFS does not run in Docker, use `127.0.0.1:40000` instead. Step 8 adds a firewall as a second lock.
:::

### 5. Start it at boot

The service runs as its own user, which can read the profile but not change it.

```bash
useradd --system --no-create-home --shell /usr/sbin/nologin wireproxy
chown -R root:wireproxy /etc/wireproxy
chmod 750 /etc/wireproxy
chmod 640 /etc/wireproxy/wireproxy.conf /etc/wireproxy/wgcf-profile.conf
chmod 600 /etc/wireproxy/wgcf-account.toml

cat > /etc/systemd/system/wireproxy.service <<'UNIT'
[Unit]
Description=Cloudflare WARP as a SOCKS5 proxy
Wants=network-online.target
After=network-online.target

[Service]
User=wireproxy
ExecStart=/usr/local/bin/wireproxy -c /etc/wireproxy/wireproxy.conf
Restart=always
RestartSec=5
NoNewPrivileges=true
ProtectSystem=strict
ProtectHome=true
PrivateTmp=true

[Install]
WantedBy=multi-user.target
UNIT
systemctl daemon-reload
systemctl enable --now wireproxy
```

### 6. Test it

In a new shell, first set `PROXY_PASSWORD` to the password from step 4.

```bash
curl -x "socks5h://vulquantafs:$PROXY_PASSWORD@127.0.0.1:40000" https://www.cloudflare.com/cdn-cgi/trace
```

`warp=on` means that the tunnel works. `ip=` shows the address other services see.

### 7. Compare the speed

```bash
URL='https://speed.cloudflare.com/__down?bytes=50000000'
curl -o /dev/null -w 'direct: %{speed_download} bytes/s\n' "$URL"
curl -o /dev/null -w 'WARP:   %{speed_download} bytes/s\n' -x "socks5h://vulquantafs:$PROXY_PASSWORD@127.0.0.1:40000" "$URL"
```

Multiply by 8 for bits. Run it a few times, because single results differ a lot.

### 8. Optional: close the port with a firewall

The password is the first lock, a firewall the second. This uses `ufw`; skip it if you have another firewall and make the same rules there.

First see whether `ufw` is on, because rules do nothing while it is off:

```bash
ufw status numbered
```

If it says `inactive`, leave this step out. Turning a firewall on affects the whole server and can lock you out of SSH, so set `ufw` up for your server first and come back afterwards. Until then the password protects the proxy.

Remove every existing rule for port 40000 with `ufw delete NUMBER`; the numbers shift after each one. Then let in only containers on Docker's default network:

```bash
ufw prepend deny 40000/tcp
ufw prepend allow in on docker0 to any port 40000 proto tcp
ufw status numbered
```

The `docker0` rule and the `DENY` rules have to be the only ones for port 40000, with `docker0` on top. A Compose project has its own network, with an interface named `br-` and the first 12 characters of the network ID from `docker network ls`; use that name instead of `docker0`. The name changes when the network is created again.

Check both sides while the proxy is running. From **another device**, this must fail:

```bash
nc -vz -w 5 SERVER_ADDRESS 40000
```

On the server, from a **container**, it must say that the port is open:

```bash
docker run --rm --add-host=host.docker.internal:host-gateway alpine nc -vz -w 5 host.docker.internal 40000
```

For a Compose network, add `--network NETWORK_NAME` to the last command.

## Use it in VulquantaFS

```yaml
network:
  proxies:
    telegram:
      url: socks5h://vulquantafs:PASSWORD@host.docker.internal:40000
      kill_switch: true
    discord:
      url: socks5h://vulquantafs:PASSWORD@host.docker.internal:40000
      kill_switch: true
```

- Replace `PASSWORD` with the one from step 4.
- On Linux the container needs `--add-host=host.docker.internal:host-gateway`, see [A proxy on the Docker host](./proxies.md#a-proxy-on-the-docker-host). Outside Docker, use `127.0.0.1`.
- `socks5h` (with the `h`) also sends the DNS lookups through the tunnel.
- With `kill_switch: true` VulquantaFS refuses to start when the proxy is unreachable, instead of connecting directly.
- `github` and `gitlab` can use the same address. Leave them out if their direct connection works well.

## When something is wrong

| What you see | What to do |
|---|---|
| `connection refused` on port 40000 | See whether it runs: `systemctl status wireproxy`. The log is in `journalctl -u wireproxy -n 50`. |
| `address already in use` | Something else has the port, often the official client: `ss -ltnp \| grep 40000`, then step 1. |
| The test hangs until it times out | The tunnel gets no answer. Your network may block outgoing UDP port 2408: in `wgcf-profile.conf`, try port `500`, `1701` or `4500` in the `Endpoint` line and restart the service. |
| The test works on the host, VulquantaFS says the proxy is unreachable | `BindAddress` is `127.0.0.1`, the `host-gateway` mapping is missing, or the firewall blocks Docker. |
| It worked for a long time and now never connects | Register again: move `wgcf-account.toml` away, repeat step 3, then the `chown` and `chmod` lines of step 5, and restart. |

To update, repeat step 2 with new version numbers and run `systemctl restart wireproxy`. Transfers that are running at that moment are interrupted.

To remove everything:

```bash
systemctl disable --now wireproxy
rm -r /etc/wireproxy /etc/systemd/system/wireproxy.service /usr/local/bin/wireproxy /usr/local/bin/wgcf
systemctl daemon-reload
userdel wireproxy
```
