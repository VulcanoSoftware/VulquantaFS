---
sidebar_position: 8
title: Proxies
description: Route Telegram, Discord, GitHub and GitLab traffic through per-service proxies, with a kill switch.
---

# Proxies

Each outgoing service can use its own proxy. Without a `network:` block nothing changes.

No proxy yet? [Free proxy with Cloudflare WARP](./cloudflare-warp-proxy.md) sets one up from scratch.

```yaml
network:
  enabled: true            # master switch, default true
  proxies:
    telegram:
      url: socks5h://user:pass@127.0.0.1:9050
      kill_switch: true
    discord: {protocol: http, host: proxy.lan, port: 3128}
    github:  {protocol: https, host: proxy.lan, port: 8443, username: me, password: secret}
    gitlab:  {url: "socks4://10.0.0.2:1080", enabled: false}
```

Give either `url`, or `protocol`, `host`, `port` and optional `username`/`password`. `enabled: false` on one service keeps its settings but turns it off.

| Service | Protocols |
|---|---|
| `telegram`, `discord` | `socks4`, `socks5`, `socks5h`, `http` |
| `github`, `gitlab` | `socks4`, `socks5`, `socks5h`, `http`, `https` |

`https` (a TLS connection to the proxy itself) is not available for Telegram and Discord because their libraries cannot speak it; the config is rejected at startup with a message that names the setting.

## Kill switch

Every client of a service that has a proxy is built with that proxy, so traffic never silently leaves directly while the process runs. If the proxy goes down later, the affected operations fail; they are not retried without it.

The `kill_switch` (per service, default `false`) decides what happens when the proxy is already unreachable **at startup**:

- **on**: VulquantaFS refuses to start.
- **off**: that service connects directly and a warning is logged.

When a service has several destinations (several GitLab instances), the proxy counts as unreachable only if it can reach none of them. A destination it cannot reach is logged and keeps using the proxy, so requests to it fail rather than going direct.

## Limits

- With `socks4` and `socks5` the DNS lookup happens on the VulquantaFS host; use `socks5h` (or `http`) to resolve on the proxy.
- The startup check opens a connection to the proxy and asks it for a tunnel to the service: for Telegram to its five data centers (MTProto, port 443; the proxy counts as reachable when it reaches at least one, since a saved session stays on its own data center, and the others are logged), for the others to their API host. It does not prove that every address the service later uses is allowed.
- The proxy settings apply to the Telethon and Pyrogram clients, the Discord client and its CDN downloads, and the GitHub and GitLab metadata repositories. Other outgoing traffic (for example your own `docker pull`) is not covered.
- GitHub support sets the connection class of the PyGithub library, which is process-wide; one GitHub proxy applies to all GitHub repositories.

## A proxy on the Docker host

Inside a container, `127.0.0.1` and `localhost` are the container itself, not the machine Docker runs on. A proxy that runs on the host is therefore not reachable as `127.0.0.1`; the startup check then says so. Pick one of these:

1. **Use `host.docker.internal`** as the proxy host. Docker Desktop provides it; on Linux add it yourself:

   ```yaml
   services:
     vulquantafs:
       extra_hosts:
         - "host.docker.internal:host-gateway"
   ```

   (`docker run --add-host=host.docker.internal:host-gateway ...`). The proxy on the host must then listen on the Docker bridge, not only on `127.0.0.1`: bind it to `0.0.0.0` (behind a firewall) or to the bridge address (usually `172.17.0.1`).

2. **Share the host network** with `network_mode: host` (`docker run --network host`). Then `127.0.0.1` is the host, and a proxy bound to `127.0.0.1` works as is. The VulquantaFS ports are then published directly on the host.

3. **Run the proxy as its own container** in the same Compose project and use its service name as the host, for example `host: tor` with `protocol: socks5h` and `port: 9050`.

In the config generator, choose **On the Docker host** under *Where does the proxy run?*: it writes `host.docker.internal` as the proxy host and adds the `host-gateway` mapping to the generated `docker run` command and `docker-compose.yml`.

`127.0.0.1` inside the container is right only when the proxy shares the container's network (for example `network_mode: "service:proxy"`).

## Downgrading

The `network` block and the kill switch are enforced by this version of VulquantaFS, not by the config file. An older version ignores the block and starts its clients without a proxy, even with the same config. If you need traffic to go only through the proxy, enforce that outside the application as well (firewall or container network), especially before running an older version.

## Credentials

Proxy passwords are never logged. They are redacted in the startup report and in error messages, which show `socks5h://user:***@host:port`. The config file itself holds them in plain text, so protect it like the rest of the config.
