---
sidebar_position: 4.7
title: Post-quantum security
description: Which parts of VulquantaFS are safe against a future quantum computer, and how to get the most out of it.
---

# Post-quantum security

Somebody can record encrypted traffic today and decrypt it once a large quantum computer exists. VulquantaFS as a whole is **not** safe against that by itself: it depends on how you connect and on services it does not control.

| Part | Safe against later decryption? |
| :--- | :--- |
| SFTP | **Yes**, when the connection uses a post-quantum [key exchange](./sftp-security.md#post-quantum-key-exchange). The app decides, so [check the log](#checking-it), or set `classical_kex_fallback: false` to refuse everything else. |
| WebDAV, `/login` and the Manager API | **Not by themselves**: they have no encryption at all. It depends on what you [put in front](./https.md). |
| Contents of stored files | **Yes, with [encryption](./encryption.md) on** and a strong passphrase. It uses AES-256. It is off by default, and only protects what is uploaded after you turn it on. |
| File names | Only with `encrypt_names` on as well. |
| Connection to Telegram | **No**: Telegram's own protocol decides this. |
| Connections to Discord, GitHub and GitLab | Depends on their servers. The OpenSSL in the Docker image supports it. |

Certificates, SSH host keys and SSH user keys still use classical signatures. A future quantum computer could imitate a server or a user with them, but not decrypt an old recording.

## Getting the most out of it

**1. Turn on encryption**, including the names:

```yaml
vulquantafs:
  encryption:
    enabled: true
    encrypt_names: true
```

Telegram and Discord then only get encrypted files, so the connection to them matters much less. Read the [encryption guide](./encryption.md) first: you choose where the passphrase comes from, and without the passphrase and `master.salt` your files are lost.

:::caution Files you uploaded before stay unencrypted

Turning encryption on changes nothing about files that are already there; they stay readable for Telegram or Discord, and so do their names.

**Do you still need older versions of a file? Download them first.** They are in the old messages, and a new upload starts without them, so removing those messages or the old folders destroys them for good. When you upload a file again, as described below, upload its versions from oldest to newest, with the current one last: what you upload last is what everybody gets. Do you have to make new folders? Then make those first, and upload every version there.

To protect those too, upload them again with encryption on, check that they open, **and** remove their old messages from the channel and from the channel of every [mirror](./redundancy-and-mirroring.md): overwriting a file leaves the old version there.

Folders you made before also keep their readable name in a GitHub or GitLab metadata store with `layout: tree`, the default. Make new folders, upload the files there with the older versions you want to keep, check that they open and have the right content, and only then remove the old folders. With `layout: document` this is not needed, because the next change encrypts the whole tree, names included. In both cases the history of that repository still has the old names.

:::

**2. Use post-quantum connections only.** Choose one:

- **SFTP:** refuse apps that do not support it.

  ```yaml
  vulquantafs:
    sftp:
      classical_kex_fallback: false
  ```

- **WebDAV through Caddy** 2.10 or later: [the guides](./https.md) use it by default, and your app has to support it too. To refuse apps that do not, change the `Caddyfile`:

  ```text title="Caddyfile"
  files.example.com {
  	tls {
  		curves x25519mlkem768
  	}
  	reverse_proxy vulquantafs:1900
  }
  ```

  With an IP address, write `tls internal {` instead of `tls {`.

- **Tailscale:** version 1.106 or later on **every** device. With an older one it falls back to the classical method. See [Tailscale's explanation](https://tailscale.com/docs/concepts/post-quantum-cryptography).

## Checking it

**SFTP:** the log of VulquantaFS names the method of every connection:

```text
SFTP connection from 192.0.2.7: key exchange mlkem768x25519-sha256 (post-quantum)
```

**HTTPS:** on a computer with OpenSSL 3.5 or later:

```bash
openssl s_client -connect files.example.com:443 -groups X25519MLKEM768 -brief < /dev/null
```

`Negotiated TLS1.3 group: X25519MLKEM768` means the server supports it. Whether your app uses it is up to the app; the strict setting above is the sure way to find out.
