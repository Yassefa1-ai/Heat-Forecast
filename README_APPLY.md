# Bottom info card update

This package replaces only `templates/dashboard.html`.

Apply on server:

```bash
cd /opt/heat-forecast
cp /tmp/heat-forecast-bottom-info-update/templates/dashboard.html templates/dashboard.html
docker compose up -d --build heat-forecast
```
