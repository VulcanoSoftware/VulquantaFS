---
sidebar_position: 8.7
title: GitLab access tokens
description: How VulquantaFS renews the GitLab access token of a metadata store before it expires, and what to do when it cannot.
---

# GitLab access tokens

A GitLab access token nearly always has an expiry date. VulquantaFS renews the token of every `gitlab_repo` metadata store, primary or mirror, before that date. This is **on by default**, also for a config that does not mention it.

```yaml
gitlab_repo:
  repo: group/project
  branch: main
  access_token: glpat-...
  token_rotation:
    enabled: true          # false turns the renewal off
    renew_days_before: 30  # renew this many days before the expiry date
    lifetime_days: 365     # how long the new token is valid
```

The expiry date is checked when the server starts and then once a day. All stores go on with the new token at once; no restart is needed. When your GitLab server allows a shorter lifetime than `lifetime_days`, the new token gets the server's maximum if GitLab says what that is, and otherwise a shorter life that it does accept. A token without an expiry date is left alone.

## What it needs

- **The right scope**: `api`, or `self_rotate` (GitLab 17.9 and newer) next to the scopes the store needs. The metadata stores use GitLab's REST API, for which `write_repository` alone is not enough.
- **GitLab 16.10 or newer**, and a personal, project or group access token.
- **A data directory that stays.** GitLab revokes the old token the moment the new one is made, so the token in your config no longer works by itself after the first renewal. In Docker the data directory has to be on a volume (see [Deployment](./deployment.md)). VulquantaFS checks this first, and does not renew when the directory is not writable or is plainly inside the container. It cannot see everything: an unnamed volume that Docker removes together with the container (`--rm`) looks like any other. Use a folder of the host or a named volume.

When one of these is missing, the log has a warning that says what to do, at most once a day, and the server keeps running.

## Where the new token is

In `gitlab-tokens.json` in the data directory, readable by the server's user only. It is encrypted with the token it replaced, so keep the `access_token` in your config as it is: the server needs it to open the file. Include the file in your backups, and replace an older backup soon after a renewal.

Turning the renewal off later does not change which token is in use: the stored one stays valid until its own expiry date.

## Putting in a token of your own

Create it in GitLab, put it in the config as `access_token` and restart. A new token in the config always takes priority over a stored one. This is also the way out of every problem below.

## One token, one server

GitLab treats the renewal of a token that was renewed already as a sign of theft, and then revokes the newest token too. VulquantaFS never sends such a request on purpose: it asks GitLab whether the token is still active right before it renews it, stores that share a token are renewed together, and servers that share a data directory take turns.

Two servers with the **same token but separate data directories** cannot both go on: the first one to renew it makes it useless for the other. They keep each other out by briefly creating a branch `vulquantafs-token-rotation-...` in the metadata repository, so that at least one keeps working when both use the same repository. That protection is missing when the token may not create branches there or the repository is still empty; the log then says so at a renewal. So give every server its own token, or turn the renewal off:

```yaml
token_rotation: {enabled: false}
```

Do the same for a token that other programs use as well. When stores of one server share a token, turning it off for one of them turns it off for that token.

## When something goes wrong

| The log says | What happened |
| :--- | :--- |
| `it has expired` | The server was off, or could not renew it in time. |
| `was revoked. Another server with the same token may have renewed it` | See above. The same happens when the data directory was lost. |
| `was revoked. The data directory may be an older copy` | A backup from before the last renewal was put back. |
| `was revoked. A renewal was interrupted` | The server or the connection stopped between GitLab making the new token and the server saving it. Nobody has the new token any more. |
| `could NOT be saved` | The disk failed right after the renewal. The server goes on with the new token and tries to save it every minute; fix the disk before you restart. |

When a renewal gets no answer, the server waits an hour before it tries again, because the request may still be at work at GitLab. For a token that expires sooner it waits half of the time that is left.

A renewal takes about a second, and by default happens about once a year. When you stop the server in that second, it waits for the new token and saves it, even beyond the shutdown timeout. If GitLab happens to be slow then, Docker's 10 seconds may not be enough, and being killed would lose the token. A longer [stop grace period](./resources-and-shutdown.md#graceful-shutdown) (such as 90 seconds) makes that much less likely.

A token that is not renewed in time makes the store unavailable. With [metadata mirrors](./redundancy-and-mirroring.md) the file system keeps working from the others meanwhile.

The behaviour of GitLab described here is documented in its [personal access tokens API](https://docs.gitlab.com/api/personal_access_tokens/).
