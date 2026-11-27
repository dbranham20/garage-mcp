# tesla-mcp-template

An MCP server for your own Tesla, using the official Fleet API. **Work in progress.**

Working so far: serving the public key and registering your domain with Tesla. Sign-in and MCP tools
come next.

## 1. Deploy to Railway
1. Railway -> New Project -> Deploy from GitHub repo.
2. Add a **volume** to the service with mount path `/data`. The private key is stored there, and the server
   refuses to start on Railway without it.
3. Settings -> Networking -> Generate Domain.
4. Check that `https://<your-domain>/.well-known/appspecific/com.tesla.3p.public-key.pem` shows a public key.

## 2. Create a Tesla developer app
At https://developer.tesla.com (your account needs a verified email and multi-factor authentication):

- Allowed origin: `https://<your-domain>`
- Redirect URI: `https://<your-domain>/auth/callback` (not served yet; used by sign-in later)
- Scopes: vehicle information (read only)

Tesla also requires a payment method. Usage is billed to your account, after a monthly discount.

## 3. Register your domain
From your own computer, with your app's credentials:

    pip install -r requirements.txt
    export TESLA_CLIENT_ID=...  TESLA_CLIENT_SECRET=...
    python register.py <your-domain>

The default region is North America. Set `TESLA_API_BASE` for another region.

**Not yet confirmed:** that Tesla accepts a `*.up.railway.app` domain. If registration rejects it, a custom
domain is the fallback.

## Development
    pip install -r requirements.txt pytest httpx
    python -m pytest -q tests
    python server.py   # stores a throwaway key in .data/

Not affiliated with or endorsed by Tesla.
