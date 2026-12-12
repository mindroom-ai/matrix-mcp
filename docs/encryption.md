---
icon: lucide/lock
---

# End-to-End Encryption

In stdio mode, Matrix MCP is its own Matrix device with end-to-end encryption.
Encrypted rooms work with the same tools as any other room: reads are decrypted and sends are encrypted, including files.

!!! note "Local mode only"

    Authenticated HTTP mode holds no device keys and does not support encrypted rooms.

## Setup

Every `matrix-mcp auth` login publishes the device's encryption keys and prints its fingerprint; `auth token` does so only when given `--device-id`.
If that step fails, unencrypted rooms still work; retry it with:

```bash
matrix-mcp e2ee setup
```

SSO, password, and login-token logins create a new device for Matrix MCP.
`auth token` reuses the device the access token belongs to, which works with encryption only if no other client has published keys for that device.

## Reading Older Messages

Other clients share a room's keys only with devices that exist when they send.
Messages sent before your login come back with a null `body` and `decryption_error: "missing room key"`.
To read them, export your room keys from another Matrix client to a passphrase-protected file and import it:

```bash
matrix-mcp e2ee import-keys element-keys.txt
```

## Verifying the Device

If your account has cross-signing and secret storage (the recovery key or passphrase other clients ask for), sign the device with your self-signing key:

```bash
matrix-mcp e2ee verify
```

It prompts for the recovery key; pass `--passphrase` to use the secret storage passphrase instead.
Your other clients then list the device as verified.

Without the recovery key, compare emoji (or numbers, if that's what the other client offers) with another verified client instead:

```bash
matrix-mcp e2ee verify --emoji
```

While it waits, open the session list in the other client, select the Matrix MCP device, and choose to verify it; confirm in the terminal when both show the same emoji or numbers.
The command waits up to 5 minutes and holds the device's encryption store while it waits. Pause other `matrix-mcp` calls using that device until verification finishes.

## Encrypted Direct Chats and Search

`matrix_create_dm` with `encrypted=true` opens an end-to-end encrypted direct chat.
Other new rooms are created unencrypted.

The homeserver cannot read encrypted messages, so `matrix_search_messages` never finds them.
To look through an encrypted room, page through it with `matrix_read_history`.

## Files

Attachments in encrypted rooms show `media.encrypted: true`.
To download one, pass its `media_url` together with the `room_id` and `event_id` of its message to `matrix_download_media`.

To share a file in an encrypted room, use `matrix_send_message` with `file_path`; it uploads an encrypted copy.

!!! warning

    `matrix_upload_media` stores files unencrypted, and `matrix_send_media` refuses encrypted rooms.

## Where the Keys Live

Keys are stored per device, and only your user can read them.
Use the same `--config` path for login, `serve`, and `e2ee` commands when running several accounts side by side.
Existing state beside the selected config takes precedence. Otherwise, an exact matching legacy store is reused in place; if none exists, new state is created beside the config.
Legacy state directories include the platform config directory and `~/.config/matrix-mcp`, plus `~/Library/Application Support/matrix-mcp` on macOS, even after setting `XDG_CONFIG_HOME`.
Among legacy locations, matching state in the pre-upgrade active default directory (the first default candidate with a config present) takes precedence over other matching state. A stale native macOS map without a config cannot override an active `~/.config` map.
Inaccessible optional legacy directories are skipped; errors accessing the selected config or adjacent state are still reported.
Encryption filenames identify the homeserver, user, and device. Numeric-ID filenames identify the homeserver and user, so the same map can serve multiple devices without changing existing refs.
Path selection never moves or copies state, and legacy state lookup never selects another credentials file.
Several `matrix-mcp serve` processes on one machine can share the device; they take turns using the keys.
!!! tip "One device per machine"

    Log in separately on each machine instead of copying the config directory: two machines sharing one device would split its room keys between them.

`matrix-mcp auth logout` deletes the keys but leaves the device registered on the homeserver.
Remove it from your session list in another client if you no longer need it.

## Limitations

- Until `matrix-mcp e2ee verify` runs, the device is not verified, so other clients list it as an unverified session. Clients set to withhold keys from unverified devices will not share room keys with it.
- Matrix MCP does not verify other devices either, so it trusts the homeserver to name the sender of each message.
- Room keys go to joined members and, unless the room's history visibility is `joined`, to invited members, so people can read what was sent while their invitation was pending; if the invited members cannot be looked up, the message is not sent. Users invited by other clients after a message was sent cannot read it.
- A message is not sent when its room key fails to reach a device that should get it. Devices that cannot be reached at all, such as devices out of one-time keys or on an unreachable server, are skipped, as in other clients.
- Edits of encrypted messages count only when the edit is encrypted too.
- The encryption check and the send are separate requests, so a room that turns on encryption between them can receive one plaintext message.
- Replayed encrypted messages are detected only within a single tool call.
- Repairing a broken encryption session with another device is best effort.
