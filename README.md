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

## 3. Add variables in Railway

| Variable | Value |
|---|---|
| `TESLA_CLIENT_ID` | from your Tesla app |
| `TESLA_CLIENT_SECRET` | from your Tesla app |
| `SETUP_SECRET` | a random string of 32+ characters, entered once when you first connect |
| `TESLA_API_BASE` | only outside North America |
| `TESLA_CACHE_SECONDS` | optional, default 300, minimum 60 |

Generate the secret with `python -c "import secrets; print(secrets.token_urlsafe(32))"`.

Saving the variables redeploys the service, which then **registers your domain with Tesla automatically**.
Look for `Verified: Tesla holds the same public key` in the deploy logs. If it fails, the log says why. The
server retries a few times; to try again, redeploy or reconnect from Claude. The default region is North
America. To register by hand for troubleshooting, run `python register.py <your-domain>`.

## 4. Connect
1. In Claude: Settings -> Connectors -> Add custom connector, URL `https://<your-domain>/mcp`
2. Click Connect. Enter your `SETUP_SECRET` (first time only) and sign in to Tesla.

The first Tesla account to connect owns the server. Later connections must sign in with that same account,
so a stranger who finds your URL can't get in.

## Tools
- `list_vehicles`
- `get_vehicle_status`
- `get_vehicle_location`

## Cost
Tesla bills your developer account per request, after a monthly discount, and failed requests below
HTTP 500 count too. Readings are cached for 5 minutes, "the car is asleep" for 1 minute, and the vehicle list
for an hour. The cache is in memory, so it resets on redeploy. Railway hosting is billed separately.

## Security
- Claude connects with OAuth. Access tokens last an hour, refresh tokens rotate, and only their hashes are
  stored. Only Claude's callback address and Claude Code's localhost callback can receive access.
- Tesla tokens and the last readings (including location) are stored unencrypted on the volume, readable by
  the service only. Anyone with access to your Railway project can read them and your variables.
- To switch Tesla accounts, enter `SETUP_SECRET` on the connect page. This ends existing connections.
- To disconnect everything, remove the app's access in your Tesla account and delete `tokens.json`,
  `oauth.json`, `owner.json` and `snapshot-*.json`.

## Development
    pip install -r requirements.txt pytest httpx
    python -m pytest -q tests

Not affiliated with or endorsed by Tesla.
