---
sidebar_position: 4.5
title: Logins and SFTP security
description: Argon2id password hashes, SSH keys, limits on password guessing and post-quantum key exchange.
---

# Logins and SFTP security

An existing config keeps working without changes. Post-quantum key exchange and the limit on wrong passwords are on by default.

## Password hashes

A user's `password` can be an **Argon2id hash**. Whoever reads the config then does not have the password. This holds for WebDAV, `/login` and SFTP alike; users keep typing the same password.

The [config generator](https://vulcanosoftware.github.io/VulquantaFS/config-generator/) writes hashes by itself. To make one on the server:

```bash
docker exec -it vulquantafs python -m vulquantafs.passwords
```

```yaml
vulquantafs:
  users:
    alice:
      password: '$argon2id$v=19$m=65536,t=3,p=4$...'
```

Without Docker, run `python -m vulquantafs.passwords` in the project directory.

### Replacing plain-text passwords

A plain-text password keeps working. At startup the log names the users that still have one, never the password itself. To replace them:

1. Show the new lines for all those users. This changes nothing.

   ```bash
   docker exec vulquantafs python -m vulquantafs.passwords --from-config
   ```

2. Put them in `config.yaml` in place of the old `password` lines. Loading the config into the config generator and downloading it again does the same.
3. Restart the server.

Good to know:

- A hash cannot be turned back into the password, so keep the password somewhere else.
- Delete old copies of the config, and choose a new password if others could read it.
- An administrator who logged in through `/login` before the change has to log in again to use the administrator pages.

### Parameters

The defaults are 64 MiB of memory (`m`), 3 passes (`t`) and 4 lanes (`p`), the second recommendation of [RFC 9106](https://www.rfc-editor.org/rfc/rfc9106.html#name-parameter-choice). They are part of each hash, so old and new ones can be mixed. Use other values with `--memory-mib`, `--time-cost` and `--parallelism`; the server needs the same memory for every check. It makes at most two at a time.

WebDAV sends the password with every request. A password that was right is therefore recognised in memory afterwards, without calculating the hash again.

## SSH keys

Set `authorized_keys_dir` and put one file per user in it, named after the username, in the format of OpenSSH's `authorized_keys`:

```yaml
vulquantafs:
  sftp:
    authorized_keys_dir: sftp_authorized_keys
```

```text title="sftp_authorized_keys/alice"
ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAA... alice@laptop
from="192.0.2.0/24" ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAA... alice@desktop
```

- Every line is one **public** key; a user can have several. Never put a private key here.
- Changes apply to the next login, without a restart.
- A line that cannot be read is skipped with a warning that gives its line number. The other keys keep working.
- The user has to exist under `users`, which also decides about `readonly`. Passwords keep working next to keys.

## Wrong passwords

Failed SFTP passwords are counted per client address and per username. Every failure doubles the wait before the next attempt, and too many lead to a lockout.

```yaml
vulquantafs:
  sftp:
    rate_limit:
      enabled: true
      max_attempts_per_ip: 20       # then the address is refused; 0 = no limit
      max_attempts_per_user: 10     # then the username is refused; 0 = no limit
      initial_backoff_s: 1          # wait after the first failure
      max_backoff_s: 30             # longest wait
      lockout_s: 900                # how long the refusal lasts
      forget_failures_after_s: 900  # without new failures
      max_tracked: 10000            # most addresses and usernames to remember
```

These are the defaults. `rate_limit: false` switches everything off.

- A successful login takes back the failures of that user from that address, not those of others.
- Strangers can make a username run into its limit. Its owner still gets in from an address they logged in from before, and with an SSH key from anywhere. The server remembers the last `max_tracked` of those logins, until it restarts.
- IPv6 addresses count per /64 network.
- Everything is in memory: a restart clears it.
- During a lockout the client only sees a wrong password. The log has the reason.

:::caution All clients behind one address

Docker Desktop, rootless containers and some proxies hide the real address, so every client looks the same. The limit per address then hits everybody at once. Set `max_attempts_per_ip: 0` in that case. The log shows the address of each connection.

:::

The limit covers SFTP only. Put a reverse proxy with its own limit in front of the HTTP port if it is reachable from the internet, or make it [reachable for your own devices only](./https.md#tailscale).

## Post-quantum key exchange

An attacker can record a connection now and decrypt it once a large quantum computer exists. The SFTP server therefore prefers two hybrid algorithms, which are at least as strong as the classical one they contain:

| Algorithm | Known to OpenSSH |
| :--- | :--- |
| `mlkem768x25519-sha256` | since 9.9 |
| `sntrup761x25519-sha512` | since 9.9, and since 8.5 as `sntrup761x25519-sha512@openssh.com`, which is offered too |

```yaml
vulquantafs:
  sftp:
    classical_kex_fallback: true   # false refuses clients without post-quantum support
    # kex_algorithms:              # only these, in this order
    #   - mlkem768x25519-sha256
    #   - sntrup761x25519-sha512
    #   - curve25519-sha256
```

The log shows what each connection uses:

```text
SFTP connection from 192.0.2.7: key exchange mlkem768x25519-sha256 (post-quantum)
```

- In SSH the **client's** order decides: the first algorithm in its list that the server offers too is used. OpenSSH prefers post-quantum since 9.0. To force it, set `classical_kex_fallback: false`, after checking in the log that all your clients support it.
- An algorithm that is not available is left out with a warning. When none is left, SFTP does not start and the log says why; WebDAV keeps running.
- This protects the key exchange. The host key and users' keys are still classical signatures, which a later quantum computer cannot use against a recorded connection.
- For WebDAV and the rest, see [Post-quantum security](./post-quantum.md).

### Installations without Docker

ML-KEM works out of the box. For `sntrup761` the [liboqs](https://github.com/open-quantum-safe/liboqs) library has to be installed; the Docker image has it. With a C compiler, `cmake` and `ninja`:

```bash
sudo ./scripts/build_liboqs.sh
```

Without it the server starts normally, offers the other algorithms and says so in the log.
