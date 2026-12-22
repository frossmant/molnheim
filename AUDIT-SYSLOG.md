# Audit history and syslog forwarding proposal

This is a design for a future release. The environment keys below are proposed and have no effect today.

## Administration → Audit log

Keep the current log history. Add time, outcome, action, actor, target, source IP and channel columns. Filter by date range, actor, host, VM UUID, category, outcome and request or job ID. Use stable time and event ID ordering. Open a row to see a timeline linking a request to its queued job, start, worker steps and final outcome. Show changed fields side by side, with units. Keep the existing VM history scoped to that VM. Restrict global search, export and forwarding settings to administrators. Audit exports and changes to retention or forwarding.

Extend logs.audit.write and Logs with an immutable event UUID, schema version, UTC timestamp, stable action key, category, phase, actor ID and display name, channel (web, API, scheduler or worker), target type and stable ID, request ID, job ID, reason code and allowlisted changes. Keep the legacy message and nullable success for older readers. Display unknown values as unknown. Do not infer structured fields by parsing translated messages.

Example of a forwarded payload

```json
{"schema":1,"id":"8bcd0ab6-a24e-46ae-81a2-65c997cc71ac","at":"2026-12-22T20:01:02Z","action":"vm.resize","phase":"completed","actor":"operator","target":"vm-17","channel":"web","outcome":"success","changes":{"memory_mib":{"before":2048,"after":4096}}}
```

Start with sign-in and denied access, permission grants, VM power and configuration, migration, backups, restore, host changes and forwarding configuration. Record the requester separately from the worker. Use trusted request metadata and the existing IP resolver. Never include request bodies, raw XML, console data, tokens, credentials, private keys or arbitrary exception text. Apply per-action field allowlists before persistence. Test redaction in local rows, exports, the queue and collector output.

## Administration → Settings → Syslog

Use one destination initially. Show enablement, transport, destination, port, facility, minimum severity, categories, server trust, optional client identity and delivery health. Default to disabled. Offer a test event with a unique ID, a preview of the redacted payload and a separate Save action. Show the effective source beside each field.

| Transport | Default port | Behavior |
| --- | --- | --- |
| TLS over TCP | 6514 | Verify server identity and chain with system roots or an explicitly mounted CA or trusted self-signed certificate. Optionally present a client certificate and key. |
| TCP | 514 | Plaintext with octet counting. Require explicit acknowledgement in the UI. |
| UDP | 514 | Plaintext, one event per datagram. Warn about loss and disclosure. |

Use [RFC 5424](https://www.rfc-editor.org/rfc/rfc5424) messages with JSON in MSG, [RFC 5425](https://www.rfc-editor.org/rfc/rfc5425) TLS framing, [RFC 6587](https://www.rfc-editor.org/rfc/rfc6587) TCP framing and [RFC 5426](https://www.rfc-editor.org/rfc/rfc5426) UDP transport. Use bounded payloads and mark omitted fields. Never split a JSON document across UDP datagrams.

For private trust, mount PEM files read-only. Select named files from the dedicated trust directory in the UI. Verify the DNS name or IP against the certificate SAN even for a self-signed collector. Reject expired, mismatched and untrusted certificates. Never downgrade after a failed handshake. Support overlapping old and new trust certificates during rotation. Show expiry and certificate fingerprints. Keep key material outside the database, environment, logs and UI.

## Install and update

Both Compose variants should use their existing .env mechanism. An explicit deployment setting wins over its saved UI value. Lock managed fields in the UI. Removing an override restores its saved value after container recreation. Validate the complete effective configuration. If invalid, suspend forwarding and raise a local alarm while keeping local audit writes available.

```dotenv
MOLNHEIM_SYSLOG_ENABLED=true
MOLNHEIM_SYSLOG_TRANSPORT=tls
MOLNHEIM_SYSLOG_HOST=logs.example.internal
MOLNHEIM_SYSLOG_PORT=6514
MOLNHEIM_SYSLOG_FACILITY=local5
MOLNHEIM_SYSLOG_MIN_SEVERITY=info
MOLNHEIM_SYSLOG_CA=collector.pem
# Optional mutual TLS
MOLNHEIM_SYSLOG_CLIENT_CERT=client.pem
MOLNHEIM_SYSLOG_CLIENT_KEY=client-key.pem
```

An example Compose override for a managed destination follows. Use the same service name as the deployed file.

```yaml
services:
  molnheim:
    environment:
      MOLNHEIM_SYSLOG_TRANSPORT: tls
    volumes:
      - /etc/molnheim/syslog:/run/molnheim/syslog:ro
```

Omit the CA setting for public trust. For plaintext choose tcp or udp explicitly, set port 514 and omit all certificate settings. Validate ports, facility, severity, file names and paired client credentials. On updates, preserve saved settings and pending events. Do not replay old audit history automatically.

## Delivery and acceptance tests

Insert a durable outbox entry alongside the local log row when enabled. Use a separate supervised sender with bounded connection and write timeouts, leased batches, exponential backoff and jitter. Keep event IDs stable across retries for deduplication. TCP writes do not establish collector ingestion. Report last successful write, last error, queue age and dropped count. Bound queue size and retention independently from local history. Raise a local alarm on overflow. Avoid forwarding sender failures back into the same queue. Pause old queued events when changing destinations until an administrator explicitly chooses to drain or discard them.

Test fresh install and upgrade, environment overrides and removal, UI permissions, redaction, invalid configuration, CA trust, self-signed trust, wrong hostname, expiration, mutual TLS, rotation, plaintext framing, collector downtime, restart recovery, duplicates and queue saturation. Verify VM operations remain available during an outage.
