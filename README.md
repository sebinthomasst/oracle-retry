# Oracle server retry, on GitHub

Oracle's free ARM servers are often full, and `create-server.py` retries until there is room. On a laptop
that sleeps, it barely runs. This folder lets GitHub run it around the clock instead.

It lives in its own small public repository (public repositories get unlimited free run time), holding
only `create-server.py` and `.github/workflows/retry.yml` (this folder's `retry.yml`). No Life OS code.

## What is kept where

| Name | Kind | Value |
|---|---|---|
| `OCI_USER`, `OCI_TENANCY`, `OCI_FINGERPRINT`, `OCI_REGION` | secret | the lines of the same name in `~/.oci/config` |
| `OCI_KEY` | secret | the contents of `~/.oci/oci_api_key.pem` |
| `SSH_PUBKEY` | variable | the contents of `~/.ssh/lifeos_ed25519.pub` (a public key) |

Secrets are encrypted and never shown in logs. The workflow runs only on its schedule or by hand, never on
pull requests, so nobody else can trigger it. Run logs are public, so the script hides the server's address
there.

## What happens

- Each run tries for 20 minutes, one request about every 90 seconds, alternating 2 OCPU / 12 GB and 1 OCPU / 6 GB.
- Still no room: the run ends green and starts the next one itself. A schedule every 30 minutes restarts
  the chain if it ever breaks (GitHub runs schedules on new repositories only every few hours).
- Created: the run opens an issue, "Oracle server created", which GitHub emails you, and switches the
  schedule off. Run `create-server.py --once` on the Mac to see the address.
- Anything unexpected: the run fails and GitHub emails you.

## Afterwards

Delete the API key in the Oracle console (it was made for this), or delete the repository's secrets, or the
whole repository. Keep the Mac's copy of the key only if you still need it.
