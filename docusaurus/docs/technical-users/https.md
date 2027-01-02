---
sidebar_position: 2.5
title: HTTPS for WebDAV
description: Step-by-step guides for HTTPS with Caddy or Tailscale, with your own domain, a free one, or none at all.
---

# HTTPS for WebDAV

WebDAV, `/login` and the Manager API on port `1900` use plain HTTP: anybody on the way can read your password and files. The guides on this page put HTTPS in front. SFTP is encrypted already and does not need this.

| Your situation | Guide |
| :--- | :--- |
| You have a domain, and the server is reachable from the internet | [Your own domain](#your-own-domain) |
| No domain, and the server is reachable from the internet | [A free DuckDNS name](#a-free-duckdns-name) |
| Only for your own devices, at home and elsewhere | [Tailscale](#tailscale) |
| Only at home, without any other service | [An IP address at home](#an-ip-address-at-home) |

The first, second and last use [Caddy](https://caddyserver.com/), a web server that arranges the certificates itself. You need a running [Docker Compose installation](./deployment.md#2-docker-compose-deployment).

## Your own domain

**1.** In the DNS settings of your domain, add an `A` record for a name such as `files.example.com` with the public IP address of your server.

**2.** Open ports `80` and `443` (TCP) in the firewall. Is the server at home, then forward both in your router to the server. Caddy needs them to get the certificate.

**3.** Make a file named `Caddyfile` next to `docker-compose.yml`, with your own name in it:

```text title="Caddyfile"
files.example.com {
	reverse_proxy vulquantafs:1900
}
```

`vulquantafs` is the name of the service in `docker-compose.yml`.

**4.** Add Caddy to `docker-compose.yml`. The first block goes under the existing `services:`, and `volumes:` at the very bottom, without indentation:

```yaml title="docker-compose.yml"
services:
  # ...the services you have already...

  caddy:
    image: caddy:2
    container_name: caddy
    restart: unless-stopped
    logging:
      driver: json-file
      options:
        max-size: 10m
        max-file: "3"
    ports:
      - "80:80"
      - "443:443"
    volumes:
      - ./Caddyfile:/etc/caddy/Caddyfile:ro
      - caddy_data:/data   # the certificates

volumes:
  caddy_data:
```

**5.** Remove the line `- "1900:1900"` under `ports` of `vulquantafs`, so the unencrypted port is closed. Caddy still reaches it inside Docker. Keep `- "2222:2222"` if you use SFTP.

**6.** Start everything:

```bash
docker compose up -d
```

**7.** Connect your app to `https://files.example.com/webdav/`, port `443`. Opening that address in a browser should ask for your username and password, without a warning about the certificate.

Everybody on the internet can now try to log in, and VulquantaFS limits wrong passwords [for SFTP only](./sftp-security.md#wrong-passwords). Use long, random passwords.

## A free DuckDNS name

[DuckDNS](https://www.duckdns.org/) gives you a name such as `yourname.duckdns.org` for free.

**1.** Sign in at DuckDNS, add a name and copy your **token**.

**2.** Put both in the file `.env` next to `docker-compose.yml`. Keep the token secret: with it anybody can change where your name points to.

```text title=".env"
DUCKDNS_NAME=yourname
DUCKDNS_TOKEN=your-token
```

**3.** Follow steps 2 to 5 of [Your own domain](#your-own-domain), with `yourname.duckdns.org` instead of `files.example.com`.

**4.** An internet connection at home often gets a new address now and then. This service under `services:` tells DuckDNS about it:

```yaml title="docker-compose.yml"
  duckdns:
    image: lscr.io/linuxserver/duckdns:latest
    container_name: duckdns
    restart: unless-stopped
    logging:
      driver: json-file
      options:
        max-size: 10m
        max-file: "3"
    environment:
      - SUBDOMAINS=${DUCKDNS_NAME}
      - TOKEN=${DUCKDNS_TOKEN}
```

Leave it out when your server has a fixed address, and enter that address on the DuckDNS site.

**5.** Start everything with `docker compose up -d` and connect to `https://yourname.duckdns.org/webdav/`.

This does not work when your provider shares one address between customers (CGNAT): the WAN address in your router then differs from the one that DuckDNS shows. Use Tailscale in that case.

## Tailscale

[Tailscale](https://tailscale.com/) is a private network between your own devices. Nothing is open to the internet and no router settings are needed, but every device needs the Tailscale app. It gets you HTTPS without Caddy.

**1.** Install Tailscale on the server itself (not in a container) and on your devices, and sign in with the same account.

**2.** In `docker-compose.yml`, change the `ports` of `vulquantafs`. A port without an address in front is open to everybody who can reach the server:

```yaml
    ports:
      - "127.0.0.1:1900:1900"     # only the server itself; Tailscale adds the HTTPS
      - "100.x.y.z:2222:2222"     # SFTP, only through Tailscale
```

`100.x.y.z` is the Tailscale address of the server; `tailscale ip -4` shows it. Leave the SFTP line out if you do not use SFTP. Do you have the service `frontend` too, then change its `"8080:80"` to `"100.x.y.z:8080:80"`, or remove that service if you do not use it.

This needs Docker Engine 28 or newer (`docker version` shows it). [In older versions](https://docs.docker.com/engine/network/port-publishing/) other devices on the same local network can still reach a port on `127.0.0.1`.

Then run `docker compose up -d`.

**3.** Turn on HTTPS on the server:

```bash
sudo tailscale serve --bg 1900
```

The first time, this may show a link where you allow HTTPS for your network; run the command again afterwards. It keeps working after a restart. The name of your server becomes visible in the public certificate logs, but the server does not become reachable.

**4.** The command shows an address such as `https://server.your-network.ts.net`. Connect your app to that address followed by `/webdav/`, on a device where Tailscale is on.

SFTP works as well, on the same name and port `2222`. Docker can only open a port on the Tailscale address while Tailscale is running. If a container is not running after a restart of the server, run `docker compose up -d` once more.

To turn HTTPS off again: `sudo tailscale serve --https=443 off`.

## An IP address at home

Here Caddy makes its own certificate. No device trusts it until you install it there, and some apps never do; Tailscale is then easier.

**1.** Give the server a fixed address in your router, for example `192.168.1.10`.

**2.** Make the `Caddyfile`, with that address in both places:

```text title="Caddyfile"
{
	default_sni 192.168.1.10
}

https://192.168.1.10 {
	tls internal
	reverse_proxy vulquantafs:1900
}
```

**3.** Follow steps 4 to 6 of [Your own domain](#your-own-domain). Do not open ports in your router.

**4.** Copy the certificate out of the container:

```bash
docker compose cp caddy:/data/caddy/pki/authorities/local/root.crt .
```

**5.** Install `root.crt` on every device:

- **Windows:** open it, choose *Install Certificate*, *Local Machine*, and place it in *Trusted Root Certification Authorities*.
- **macOS:** open it in Keychain Access and set it to *Always Trust*.
- **iPhone and iPad:** open it, install the profile in *Settings*, then turn it on under *General → About → Certificate Trust Settings*.
- **Android:** search in *Settings* for *CA certificate*. Many apps ignore it.
- **rclone:** add `--ca-cert root.crt`.

Never share the other files in that directory: with the private key somebody can imitate any website to your devices.

**6.** Connect to `https://192.168.1.10/webdav/`.

Keep the `caddy_data` volume. Without it Caddy makes a new certificate, which you have to install everywhere again.

## When it does not work

| What you see | What to check |
| :--- | :--- |
| No certificate, or a time-out | `docker compose logs caddy` gives the reason. Nearly always the name points to another address, or port 80 or 443 is closed. |
| `502 Bad Gateway` | VulquantaFS is not running yet, or its service has another name than in the `Caddyfile`. |
| `404` | The address has to end in `/webdav/`. |
| It works elsewhere but not at home | Some routers cannot reach their own public address from inside. Use Tailscale, or let your router or DNS server point the name to the local address. |
| The app gives up at the end of a big upload | Raise its time-out. Through a proxy, VulquantaFS [cannot tell it to wait](./redundancy-and-mirroring.md). |

After a change to the `Caddyfile`, run `docker compose restart caddy`.
