# tesla-mcp-template

A read-only MCP server for your own Tesla, using the official Fleet API. Ask Claude about battery,
range, charging, odometer, tire pressure and location.

It never wakes the car and cannot send commands.

## 1. Deploy to Railway
1. Railway -> New Project -> Deploy from GitHub repo.
2. Add a **volume** to the service with mount path `/data`. Your private key, Tesla tokens and last
   readings are stored there, and the server refuses to start on Railway without it.
3. Settings -> Networking -> Generate Domain.
4. Check that `https://<your-domain>/.well-known/appspecific/com.tesla.3p.public-key.pem` shows a public key.

## 2. Create a Tesla developer app
At https://developer.tesla.com (your account needs a verified email and multi-factor authentication):

- Grant type: Authorization Code and Machine-to-Machine
- Allowed origin: `https://<your-domain>`
- Redirect URI: `https://<your-domain>/auth/callback`
- Scopes: Vehicle Information, and Vehicle Location if you want the location tool
- Add a payment method

## 3. Register your domain
From your own computer, with your app's credentials:

    pip install -r requirements.txt
    export TESLA_CLIENT_ID=...  TESLA_CLIENT_SECRET=...
    python register.py <your-domain>

The default region is North America. Set `TESLA_API_BASE` for another region.

## 4. Add variables in Railway

| Variable | Value |
|---|---|
| `TESLA_CLIENT_ID` | from your Tesla app |
| `TESLA_CLIENT_SECRET` | from your Tesla app |
| `SETUP_SECRET` | a random string, used once to connect your Tesla account |
| `MCP_SECRET` | a **different** random string, part of your connector URL |
| `TESLA_API_BASE` | only outside North America |
| `TESLA_CACHE_SECONDS` | optional, default 300, minimum 60 |

Generate each secret with `python -c "import secrets; print(secrets.token_urlsafe(32))"`.

## 5. Connect
1. Open `https://<your-domain>/auth/login`, enter your `SETUP_SECRET`, and sign in to Tesla.
2. In Claude: Settings -> Connectors -> Add custom connector, URL `https://<your-domain>/<MCP_SECRET>/mcp`

## Tools
- `list_vehicles`
- `get_vehicle_status`
- `get_vehicle_location`

## Cost
Tesla bills your developer account per request, after a monthly discount, and failed requests below
HTTP 500 count too. Readings are cached for 5 minutes, "the car is asleep" for 1 minute, and the vehicle list
for an hour. The cache is in memory, so it resets on redeploy. Railway hosting is billed separately.

## Security
- **The connector URL is the only thing protecting your car's data, including its location.** Treat it like
  a password. To rotate it, change `MCP_SECRET` and update the connector.
- The app writes no access logs, but Railway's HTTP logs record request paths, so anyone with access to
  your Railway project can see the secret.
- Tesla tokens and the last readings are stored unencrypted on the volume, readable by the service only.
- To disconnect, remove the app's access in your Tesla account and delete `tokens.json` and `snapshot-*.json`.

## Development
    pip install -r requirements.txt pytest httpx
    python -m pytest -q tests

Not affiliated with or endorsed by Tesla.
