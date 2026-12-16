# Egress - the optional VPN route

How requests leave the gateway, the status and usage it reports for the VPN route, and the `/v1/egress/vpn` endpoint.

## Scope

- In: the two ways out (direct, or the VPN route), VPN status, per-provider request counts, the API and the dashboard's Egress tab.
- Out: how `use_proxy` is resolved per request and wired into each adapter: [01_ARCHITECTURE.md § 9](./01_ARCHITECTURE.md#9-egress-proxy-optional-vpn).

## The two ways out

| | Direct | VPN route (`mullvad`) |
|---|---|---|
| When | The default for every provider | Opt-in, per request or per provider; off while `GATEWAY_PROXY_URL` is unset |
| Path | The gateway's own connection | The `gluetun` sidecar's HTTP proxy (`GATEWAY_PROXY_URL=http://gluetun:8888`), a Mullvad WireGuard tunnel |
| Turned on by | nothing | `use_proxy: true` on a request, `GATEWAY_PROXY_PROVIDERS`, or `use_proxy` in the provider's catalog entry |
| Accounting | none | Request counts per provider |

Two providers choose for themselves and ignore `use_proxy`:

- **`x`** reads x.com's pages directly unless `X_WEB_EGRESS` (default `direct`) opts in to the VPN route, for example `vpn,direct`: the entries are tried in order, the next one when a read fails.
  Its X API calls always go direct.
  See [02_PROVIDERS.md § X](./02_PROVIDERS.md#x-twitter).
- **`reddit`** always goes direct.
  See [02_PROVIDERS.md § Reddit](./02_PROVIDERS.md#reddit).

Media bytes never pass through the gateway: it returns URLs, and the consumer fetches them.

## Usage accounting

- One request is recorded when `/v1/search` or `/v1/extract` sets `use_proxy: true`, and one per page the `x` provider reads through the VPN (`record_vpn_request()` in `util/egress.py`).
- Rows live in the `egress_usage` daily-aggregate table (`storage/storage.py`), keyed `(day, egress, provider, target)`.
- Prometheus: `gateway_egress_requests_total{provider,egress,outcome}`.

## VPN status (gluetun control server)

- `/v1/egress/vpn` queries `GLUETUN_CONTROL_URL` (default `http://gluetun:8000`), route `GET /v1/publicip/ip`, which gives the tunnel's state and its exit IP, country and city.
- Recent gluetun **denies all control routes by default**; `gluetun/auth/config.toml` (mounted at `/gluetun/auth/config.toml` by `docker-compose.yml`) grants read access without authentication to that one route.
  Alternative: set the role to `auth = "apikey"` with an `apikey`, and `GLUETUN_CONTROL_APIKEY` on the gateway, which sends it as `X-API-Key`.

## Interface

```
GET /v1/egress/vpn?range=month|week|all
 -> { vpn: { configured, proxy_url, default_routed_providers:[…],
             control_reachable, status:"up"|"unknown", public_ip, country, city,
             requests, active, by_provider:[…] }, range }
```

The dashboard's **Egress tab** (`frontend/src/app/page.tsx`) shows this status and the request counts; a badge in the header shows `VPN active|idle|off`.

## Failure modes

- **The tunnel is down:** gluetun fails closed, so requests on the VPN route fail instead of leaving over the gateway's own address.
  Direct requests are unaffected.
- **The control server is unreachable or denies the route:** `control_reachable: false` and `status: "unknown"`; the panel shows it and requests keep working.
  Fix: mount `gluetun/auth/config.toml` and set `HTTP_CONTROL_SERVER_ADDRESS=:8000`, or set `GLUETUN_CONTROL_APIKEY`.

## References

- `use_proxy` routing, per-adapter wiring and the sidecar's topology: [01_ARCHITECTURE.md § 9](./01_ARCHITECTURE.md#9-egress-proxy-optional-vpn)
- Client-facing controls: [API_USAGE.md § Routing requests through a VPN](../API_USAGE.md#routing-requests-through-a-vpn)
- Code: `util/egress.py`, `storage/storage.py` (`egress_usage`), `routers/api.py` (`/v1/egress/vpn`, `_gluetun_status`), `gluetun/auth/config.toml`
