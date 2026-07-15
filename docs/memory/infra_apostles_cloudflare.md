---
name: infra-apostles-cloudflare
description: apostles.realtimedata.ai = deathstar app :8080 exposed via Cloudflare named tunnel; realtimedata.ai zone migrated GoDaddy→Cloudflare.
metadata: 
  node_type: memory
  type: reference
  originSessionId: 60a494ad-48dc-4d0d-a871-103055fc3598
---

Public demo URL **apostles.realtimedata.ai** → deathstar local app (`apostles-web-1` :8080) via a **Cloudflare named tunnel**. Part of [[project-apostles]].

- **Cloudflare account id** `f58e8c0af21fb89dd77a5f22ac1c51e3`; creds (API token, account id, tunnel run token) in `~/.config/cloudflare/apostles.env` (chmod 600 — HARD RULE: never commit/echo). Token is `cfat_` **account-owned** → verify at `/accounts/{id}/tokens/verify`, NOT `/user/tokens/verify`.
- **Zone** `realtimedata.ai` id `90811afaa28227d3b39bac04fdf5252e`. Migrated GoDaddy→Cloudflare. CF nameservers: **bryce.ns.cloudflare.com / nataly.ns.cloudflare.com**.
- **Email safety (Proton + MailerLite):** all 20 scanned records set **DNS-only (grey cloud)** so CF answers DNS identically to GoDaddy — MX (protonmail.ch), SPF (`_spf.protonmail.ch`+`_spf.mlsend.com`), DMARC p=quarantine, 3 Proton DKIM CNAMEs + MailerLite `litesrv._domainkey`. NEVER proxy DKIM CNAMEs (breaks signing). Only `apostles` is proxied (required for the tunnel).
- **Tunnel** name `apostles` id `2861720e-ca64-4cb8-8d2e-c67d5e9a4c5b`; run via `cloudflared tunnel --protocol http2 run --token <CLOUDFLARE_TUNNEL_TOKEN>` (QUIC historically blocked on box — use http2). Currently a **nohup** (`/tmp/cloudflared-apostles.log`) → dies on reboot; needs systemd.
- **STATUS (2026-07-09): awaiting NS cutover** — user must switch nameservers at GoDaddy (ns67/ns68.domaincontrol.com → bryce/nataly.ns.cloudflare.com). Zero email downtime (records already replicated). Until then apostles.realtimedata.ai NXDOMAINs.
- **Security TODO before public:** app has `allow_origins=["*"]` + `X-Student-Email` auth bypass — anyone can pull the test student's data. Gate with Cloudflare Access or basic-auth; demo data is throwaway GME/tdayton25 (theology text, low PII).
- GoDaddy: have API key `h2Jxqdyww5yd_…`, still missing the **secret** (needed to script NS/records via API; else user does NS change in GoDaddy dashboard).
