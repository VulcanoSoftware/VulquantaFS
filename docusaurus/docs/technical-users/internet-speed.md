---
sidebar_position: 8.8
title: Internet speed
description: Limit how much of your internet connection VulquantaFS uses, in Mbps or in percent, and how the speed test works.
---

# Internet speed

Without a limit, VulquantaFS sends and fetches files as fast as the connection allows. At home that can make everything else slow: video calls stutter and web pages take long to open. A limit keeps part of the connection free.

```yaml
vulquantafs:
  bandwidth:
    upload_limit: 20 Mbps    # to Telegram and Discord
    download_limit: 80%      # from Telegram and Discord
    speedtest:
      enabled: true
      interval_hours: 12
```

The [config generator](https://vulcanosoftware.github.io/VulquantaFS/config-generator/) has these settings under **Internet Speed**.

## Choosing a limit

| You write | Meaning |
| --- | --- |
| nothing, or `0` | No limit. |
| `20 Mbps`, or just `20` | Never faster than 20 megabits per second, about 2.5 MB per second. At least 1, decimals are allowed. |
| `80%` | 80% of what the speed test measured. From 1 to 100. Moves along with every new test. |

Upload and download are set apart, and one may be a speed while the other is a percentage.

- A **fixed speed** is the simplest when you know what your connection can do.
- A **percentage** suits a connection whose speed changes, or a server that moves between places.

Providers give the speed in megabits (Mbps). File programs often show megabytes (MB/s), which is eight times as large a unit: 20 Mbps is 2.5 MB/s.

### What counts

The limits count the contents of files between VulquantaFS and Telegram or Discord, of all file systems, users and bots together. That includes work in the background, such as copies to a mirror; clients go before it.

These do not count:

- Traffic between VulquantaFS and your own devices over WebDAV, SFTP or the web page. At home it does not use the internet connection. If you connect from outside, it does: a download then also uses your *upload*. Without the local cache it can never be faster than `download_limit`, because the file has to come from the store first.
- Metadata: file names, folders, descriptors and pinned metadata, GitHub and GitLab. These are small, and other work waits for them.
- Copies that Telegram makes by itself (`forward`), which do not pass your connection.

The limits are an average. Data goes out in pieces of up to 1 MB, so a graph of your router shows short peaks above it.

### Low limits

Every program has its own patience with a server that is slow. Below about 5 Mbps, some of them may give up on large files. A file that goes to several stores at once (`sync: tee`) shares the upload limit between them, so a limit of 20 Mbps leaves about 10 for each. A store that is too late is filled in the background afterwards, as on any slow connection.

## The speed test

At the start VulquantaFS measures the connection and shows the result on the startup screen:

```text
[Internet]
  Download        94.3 Mbps
  Upload          21.4 Mbps
  Ping            12 ms
  Measured        just now
  Download limit  75.4 Mbps (80% of 94.3 Mbps)
  Upload limit    20.0 Mbps
  Next tests      every 12 hours
```

- **How long:** about 10 seconds, and at most 20. The server waits with starting. A server that restarts within 15 minutes uses the last result, without a new test.
- **Again:** every `interval_hours`. `0` is only at the start; otherwise from `0.25` (every 15 minutes) upwards. Later results are in the log. With limits in Mbps a new test changes nothing. With percentages, a shorter interval follows a changing connection better.
- **Busy:** a later test waits until no files are being transferred, for an hour at most. After that it runs anyway, and counts what the transfers use as part of the connection.
- **Data use:** about 4 seconds at full speed in each direction, and never more than about 400 MB per test. On a connection of 100 Mbps down and 20 Mbps up that is about 60 MB. **On a connection that is paid per GB, set `enabled: false`** and give the limits in Mbps.
- **Other use:** what others in the house use during the test is not available to VulquantaFS at that moment, so the result is lower.

The test uses the public measuring server behind [speed.cloudflare.com](https://speed.cloudflare.com). It needs no account or extra program. Cloudflare sees the IP address of your connection, as every website does; nothing about your files or configuration is sent. If Telegram or Discord has a [proxy](./proxies.md), the test goes through it (Telegram's, when both have one), and measures the speed through the proxy. It never goes past a proxy that is in use.

### When the test fails

The server starts anyway.

- Limits in Mbps work as usual.
- Limits in percent use the last successful result, which is kept in `speedtest.json` in the data directory. Put that directory on a volume, as for the other data.
- If there has never been a result, **a limit in percent does not work yet**. The startup screen and the log say so, and the test is repeated every 15 minutes until it succeeds.

A firewall has to allow `https://speed.cloudflare.com`. If that is not possible, use limits in Mbps with `enabled: false`; a percentage without the test is refused at the start.
