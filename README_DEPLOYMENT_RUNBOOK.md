# Heat Forecast Self-Hosted Deployment Runbook

This runbook deploys the Las Vegas heat-related death forecast app to a self-hosted server using Docker, nginx, and Cloudflare. No cloud provider is required.

## 1. Clone or copy the repo

```bash
sudo mkdir -p /opt/heat-forecast
sudo chown -R "$USER:$USER" /opt/heat-forecast
cd /opt/heat-forecast
# Copy this generated project folder into /opt/heat-forecast, or clone your Git repo here.
```

Expected structure:

```text
heat-forecast/
├── Dockerfile
├── docker-compose.yml
├── .env.example
├── requirements.txt
├── app/
├── data/
├── cache/
├── output/
├── templates/
├── nginx/
├── scripts/
└── systemd/
```

## 2. Place source data files

Copy the coroner source files into `./data/`:

```bash
cd /opt/heat-forecast
mkdir -p data cache output
cp /path/to/Heat_Related_2021-2024.csv data/
cp /path/to/Heat_Related_2024_EOY_Coroner-dataset.xlsx data/
cp /path/to/Heat_Deaths_EOY_2025_*.xlsx data/
```

The loader accepts both current filenames and versioned alternatives such as:

```text
Heat_Related_2021-2024_v2.csv
Heat_Related_2024_EOY_Coroner-dataset_v2.xlsx
Heat_Deaths_EOY_2025_v2.xlsx
```

Within each logical file family, the latest modified file is selected automatically. Records are deduplicated by `Case #`.

## 3. Configure environment variables

```bash
cd /opt/heat-forecast
cp .env.example .env
nano .env
```

Use a strong refresh token:

```env
REFRESH_TOKEN=replace-with-a-long-random-token
PRESENT_DAY_OVERRIDE=
TZ=America/Los_Angeles
CLOUDFLARE_TUNNEL_TOKEN
```

`PRESENT_DAY_OVERRIDE` should stay empty in production. Use it only for testing fixed dates.

## 4. Build and start Docker

```bash
cd /opt/heat-forecast
docker compose build
docker compose up -d
```

Check logs:

```bash
docker compose logs -f --tail=100 heat-forecast
```

Verify locally:

```bash
curl http://127.0.0.1:8000/health
curl http://127.0.0.1:8000/api/forecast | python3 -m json.tool
```

Trigger an immediate refresh:

```bash
TOKEN=$(grep '^REFRESH_TOKEN=' .env | cut -d= -f2-)
curl -X POST http://127.0.0.1:8000/api/refresh \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" | python3 -m json.tool
```

## 5. Install and configure nginx

Install nginx if needed:

```bash
sudo apt-get update
sudo apt-get install -y nginx openssl
```

Copy the config:

```bash
sudo cp nginx/heat-forecast.conf /etc/nginx/sites-available/heat-forecast
sudo ln -sf /etc/nginx/sites-available/heat-forecast /etc/nginx/sites-enabled/heat-forecast
```

Edit the hostname:

```bash
sudo sed -i 's/heatforecast.yourdomain.com/heatforecast.example.com/g' /etc/nginx/sites-available/heat-forecast
```

Create an origin certificate path. For Cloudflare SSL mode **Full**, a self-signed certificate is acceptable:

```bash
sudo mkdir -p /etc/ssl/cloudflare-origin
sudo openssl req -x509 -newkey rsa:2048 -nodes -days 3650 \
  -keyout /etc/ssl/cloudflare-origin/heatforecast.example.com.key \
  -out /etc/ssl/cloudflare-origin/heatforecast.example.com.pem \
  -subj "/CN=heatforecast.example.com"
```

For better origin validation, create a Cloudflare Origin Certificate in Cloudflare and place the certificate/key at the same paths. Then Cloudflare SSL mode can be upgraded to **Full (strict)**.

Test and reload nginx:

```bash
sudo nginx -t
sudo systemctl reload nginx
```

The nginx config limits access to Cloudflare IP ranges and requires the `CF-Connecting-IP` header for all routes except `/health`. Update the Cloudflare IP list periodically from:

```text
https://www.cloudflare.com/ips-v4
https://www.cloudflare.com/ips-v6
```

## 6. Move GoDaddy DNS to Cloudflare

1. In Cloudflare, add your apex domain, such as `example.com`.
2. Cloudflare will show two assigned nameservers during onboarding. Copy them exactly.
3. Log into GoDaddy.
4. Open your domain, then go to **Manage DNS** or **Nameservers**.
5. Choose **Change Nameservers** and enter the two Cloudflare nameservers.
6. Return to Cloudflare and click **Re-check nameservers** when available.

DNS propagation can take time. Keep old DNS records visible in Cloudflare before switching nameservers to reduce downtime.

## 7. Add the proxied Cloudflare DNS record

In Cloudflare DNS:

```text
Type: A
Name: heatforecast
IPv4 address: your server public IP
Proxy status: Proxied / orange cloud
TTL: Auto
```

Then configure SSL/TLS:

1. Go to **SSL/TLS > Overview**.
2. Set mode to **Full** if using a self-signed origin certificate.
3. Use **Full (strict)** only if the origin certificate is trusted by Cloudflare, such as a Cloudflare Origin Certificate.
4. Go to **SSL/TLS > Edge Certificates**.
5. Enable **Always Use HTTPS**.

## 8. Optional: use Cloudflare Tunnel instead of opening ports

Use Cloudflare Tunnel if:

- The server is behind CGNAT.
- The ISP blocks inbound 80/443.
- You do not want to expose a public origin IP.
- You prefer outbound-only connectivity from the server to Cloudflare.

High-level setup:

```bash
# Install cloudflared using the command shown in Cloudflare Zero Trust.
cloudflared tunnel login
cloudflared tunnel create heat-forecast
cloudflared tunnel route dns heat-forecast heatforecast.example.com
```

Example `/etc/cloudflared/config.yml`:

```yaml
tunnel: heat-forecast
credentials-file: /root/.cloudflared/<tunnel-id>.json

ingress:
  - hostname: heatforecast.example.com
    service: http://127.0.0.1:8000
  - service: http_status:404
```

Run it as a service:

```bash
sudo cloudflared service install
sudo systemctl enable --now cloudflared
```

When using Tunnel, nginx is optional because cloudflared can route directly to the Docker-bound localhost port.

## 9. Dynamic residential IP updates

Create a Cloudflare API token with permission to edit DNS for the zone.

Create `/etc/cloudflare-dns.env`:

```bash
sudo tee /etc/cloudflare-dns.env >/dev/null <<'EOF'
CF_API_TOKEN=replace-with-cloudflare-token
CF_ZONE_ID=replace-with-zone-id
CF_RECORD_ID=replace-with-dns-record-id
DOMAIN=heatforecast.example.com
EOF
sudo chmod 600 /etc/cloudflare-dns.env
```

Install the script:

```bash
sudo mkdir -p /opt/scripts
sudo cp scripts/update_cloudflare_dns.sh /opt/scripts/update_cloudflare_dns.sh
sudo chmod +x /opt/scripts/update_cloudflare_dns.sh
```

Cron entry:

```bash
sudo crontab -e
```

Add:

```cron
*/5 * * * * /opt/scripts/update_cloudflare_dns.sh
```

The script is idempotent. It checks the current public IP, compares it to `/tmp/last_known_ip.txt` and the Cloudflare DNS record, and only calls the update API when needed. It logs to `/var/log/cf_dns_update.log`.

## 10. Install the systemd unit

```bash
sudo cp systemd/heat-forecast.service /etc/systemd/system/heat-forecast.service
sudo systemctl daemon-reload
sudo systemctl enable --now heat-forecast.service
sudo systemctl status heat-forecast.service
```

View logs:

```bash
journalctl -u heat-forecast.service -f
```

## 11. Data update workflow

When a new CSV/XLSX drop arrives:

```bash
cd /opt/heat-forecast
./scripts/update_data.sh /path/to/new/Heat_Deaths_EOY_2025_v2.xlsx
```

The script:

1. Copies new files to `./data/`.
2. Calls `POST /api/refresh` with the bearer token from `.env`.
3. Tails Docker logs for 60 seconds.

If total loaded cases increase by more than 10% compared with the previous run, the app performs full cross-validated model selection and appends the selected model plus AIC/MAE to:

```text
output/model_selection_log.jsonl
```

## 12. Verify the public endpoint

After DNS is active and nginx is reloaded:

```bash
curl -I https://heatforecast.example.com/health
curl https://heatforecast.example.com/api/forecast | python3 -m json.tool
```

Open the dashboard:

```text
https://heatforecast.example.com/
```

Expected endpoints:

```text
GET  /                  Dashboard
GET  /api/forecast      Forecast JSON
GET  /map               Folium map HTML
GET  /health            Basic health JSON
POST /api/refresh       Manual refresh, bearer-token protected
```

## 13. Security and privacy checks

- Docker only binds the app to `127.0.0.1:8000`.
- nginx is the public reverse proxy.
- Cloudflare proxy should be enabled for the public DNS record.
- Case-level names and exact addresses are not returned from any API response.
- The map uses ZIP-level aggregate heat-death counts only.
- The refresh endpoint requires `Authorization: Bearer <REFRESH_TOKEN>`.
- Keep `data/` read-only inside the container.
- Keep `cache/` and `output/` mounted as persistent writable volumes.
