# Molnheim API

Use HTTPS and the same server origin for every request. Paths below are relative to `/api/v1/`. Open **API documentation** from the sidebar or the top bar account menu. The signed-in documentation is at `/swagger/`, `/redoc/` and `/api/schema/`. Browser sessions require CSRF protection for writes. HTTP Basic is disabled.

## Compute placement

Supply an existing `datacenter` name when creating a compute. Use `Default` for the initial datacenter. The optional `customer` and `cluster` fields identify its placement within that datacenter. Live migration requires a matching datacenter, customer and nonempty cluster.

## Native sign-in

Trusted native clients can send an HTTPS JSON POST to `auth/login/` with `username`, `password`, a unique device `name`, and `otp_token` when enrolled. Optional `days` defaults to 90 and accepts 30, 90 or 365. The endpoint applies the web login form and account lockout rules. Complete required password changes in the panel first.

On 200, store only the returned `token` in the OS credential store. The response includes `token_type` and `expiry`. Never log the request or response, follow redirects or save passwords or OTPs. Use `GET auth/me/` to check the token and `DELETE auth/me/` to revoke it. A 409 indicates a duplicate name or device limit. On 429 wait before trying again.

## Browser pairing for mobile and desktop apps

1. Send `POST auth/device/` with JSON `{"name":"My phone","days":90}`. Choose 30, 90 (default) or 365 days. The server returns 201 with `user_code`, `device_code`, `verification_uri`, `expires_in` (300 seconds) and `interval` (5 seconds).
2. Display only the short user code. Open the same-origin HTTPS verification URL in the system browser. The user signs in to Molnheim, completes any required OTP, enters the code and checks the account, device and expiry before approving. Only approve requests you started yourself.
3. Keep the device code in memory. Every five seconds send `POST auth/device/token/` with JSON `{"device_code":"<device_code>"}`. Continue on 202 until expiry. Honor 429 and Retry-After. Stop on 400 (expired or denied), 403 (approval invalid) or 409 (duplicate device name or token limit).
4. On 200 store the returned `token` in the OS keychain or credential store. The response includes `expiry` and `token_type`. The exchange works once. Discard both codes. Do not collect passwords or OTPs, log the token, put it in a URL or forward it across redirects.
5. Send `Authorization: Token <token>`. Use `GET auth/me/` to check the account, permissions, server version, device and expiry. Pair again on expiry or revocation. On logout call `DELETE auth/me/` (204) and clear the local credential. If the device is lost or offline, revoke its token under **Profile → API Tokens**.

This is a Molnheim-specific device approval flow inspired by [RFC 8628](https://www.rfc-editor.org/rfc/rfc8628). Each paired token requires HTTPS and acts with the user's current permissions. Use a dedicated least-privilege account where appropriate. Scripts can also use a manually issued profile token. Up to ten active tokens are allowed per user.

## Client resources

| GET | Data |
| --- | --- |
| `dashboard/` | Visible VMs, templates, active and failed jobs, recent operations, plus host health and events with permission |
| `instances/` | Visible VMs, optionally filtered with `?tag=name` |
| `instances/{id}/access/` | Current VM permissions. State, read-only hosts, protection and quotas can further restrict an operation |
| `instances/{id}/statistics/` | CPU, memory, disk MB/s and network Mbit/s. URL-encode the last `sample` as `?sample=...` on the next poll. Missing rates are unknown |
| `instances/{id}/management/` | Administrator notes, cloud-init, baseline, snapshot policy and schedules. Add `?configuration=1` for current configuration and snapshots, or `?download=user-data` or `?download=seed` for files with saved cloud-init |
| `computes/{id}/history/?hours=24` | Chronological host samples over 1–168 hours, with availability, utilization percentages, temperature in °C and warnings |
| `computes/{id}/hardware/` | Latest cached sensors, BMC and TuneD information when available |
| `computes/{id}/live/` | Administrator-only on-demand Linux counters on enabled hosts. Poll at most once every five seconds while visible. Pause on 503 |
| `usage/?month=2026-12` | Administrators only. What each VM was given on the mean of the days counted, its hours running and its cost at the panel's prices. `&organization=name` for one organization |
| `services/` | Service checks of the VMs whose details the caller sees: `state` (`ok`, `soon`, `down`, `off` or `waiting`), response time, end of the certificate, and the tries answered on each of the last 30 days |
| `redundancy/`, `redundancy/{id}/` | Administrators only. The redundancy groups of all clusters: hosts on each side, whether room is kept, and their VMs. `POST redundancy/{id}/add/` or `remove/` with `{"instances":[42,43]}` puts VMs in or takes them out, and answers with the group. 400 tells why nothing changed, such as no room |
| `diagnostics/` | Sanitized ZIP with the download permission |
| `operations/` | Jobs visible to the caller |
| `features/` | Catalog of additional panel routes |

Live sample arrays use these column orders. Memory and filesystem sizes are bytes.

- `cores` — CPU name, busy percentage
- `net` — interface, receive and transmit bytes/s, receive and transmit byte totals
- `io` — device, read and write bytes/s, busy percentage
- `files` — mount point, size, used, utilization percentage
- `processes` — PID, executable name, threads, RSS, lifetime CPU percentage

Send one JSON action to `POST instances/{id}/management/` as an administrator. Saving replaces all three profile fields. Treat user-data as sensitive.

```json
{"action":"save","notes":"Application server","cloud":"","keep":3}
```

Other actions are `{"action":"baseline"}`, `{"action":"schedule","power":"start","due":"2030-01-02T03:04","daily":false}` (UTC, start/shutdown/reboot), and `{"action":"cancel","schedule":42}`.

## Additional panel actions

Prefer the dedicated resources in OpenAPI for computes, VMs, power, creation, migration, networks, interfaces, pools, volumes, backups and jobs. For other workflows, look up the route by name in `GET features/`, substitute path parameters and append the route to `features/`. Keep its trailing slash if present. For example, `GET features/instances/42/status/` reads the current state. `POST features/instances/bulk_power/` accepts `{"vm":[42,43],"action":"start"}`.

The catalog lists potential actions. Each call checks the underlying panel permissions. Forms accept panel field names as JSON or form data, including repeated values as arrays. True sends a checked box, false and null omit the field. Use multipart for uploads. Responses can contain `forms`, `tables`, `errors`, `messages` and job IDs in `jobs`. Check individual messages for partial bulk failures. File downloads and existing JSON responses retain their formats. Treat returned text as plain text. Only submit to catalog routes on the configured origin.

This compatibility layer follows panel forms and can change with them. It does not execute browser JavaScript. Login, credential changes, OTP setup, token management and interactive web console sessions use the browser. Widget layout and favorites are local to each browser. Native clients can keep their own preferences keyed by server and user.

## Jobs and errors

VM creation, migration and deletion use a new `submission_key` for each operation. Reuse it for retries of that operation. Follow a 202 response through `operations/`. A retry after deletion can return 404. Field errors identify the affected fields. Other common responses include 401 for a missing or invalid token, 403 for denied access, 404 for hidden or missing resources, 409 for conflicting operations and 503 for unavailable hosts.
