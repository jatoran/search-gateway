# Search Gateway dashboard

A Next.js page that shows the gateway's usage, costs, providers, clients and egress, and sends test requests.

```bash
npm ci
npm run dev      # http://localhost:4000
```

It proxies `/gateway/*` to the API at `GATEWAY_URL`, or `http://127.0.0.1:7083` in development.
`docker compose up` in the repository root builds and starts it beside the API.
