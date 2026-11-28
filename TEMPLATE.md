# Deploy and Host Garage MCP with Railway

Garage MCP lets Claude answer questions about your car: battery, range, charging, odometer, tire pressure and
location. It is a self-hosted, read-only MCP server that works with Tesla vehicles through the official Fleet
API. It never wakes the car or sends commands. Independent project, not affiliated with or endorsed by Tesla.

## About Hosting Garage MCP

The template runs one small Python service with a volume for your keys and tokens, and a public domain.
`SETUP_SECRET` is generated for you. After deploying, open your domain: a setup page gives you the exact
values to paste into a Tesla developer app. Add that app's client ID and secret to the service variables, and
the server registers itself with Tesla. Then add `https://<your-domain>/mcp` as a custom connector in Claude,
enter your `SETUP_SECRET` and sign in. You need a Tesla developer account with a payment method. Tesla bills API requests to you, after
a monthly discount, separately from Railway.

## Common Use Cases

- Check battery level and range before a trip
- See whether the car is charging and when it will finish
- Check tire pressure, lock state and software version
- Ask where the car is parked
- Combine car data with your calendar or other connectors in Claude

## Dependencies for Garage MCP Hosting

- A Tesla account with a vehicle, and a Tesla developer app
- Claude, or another MCP client that runs on your computer and supports OAuth

### Deployment Dependencies

- [Tesla developer portal](https://developer.tesla.com)
- [Source code and full setup guide](https://github.com/dbranham20/garage-mcp)

### Implementation Details

- Official Fleet API only, with your own developer app
- OAuth for the connector; each new connection needs your setup code and a sign-in to the owning Tesla account
- Readings are cached to limit billed requests, and a sleeping car is left asleep
- Tokens and last readings stay on your volume; tool results go to your MCP client and its AI provider

### Why Deploy Garage MCP on Railway?

Railway is a singular platform to deploy your infrastructure stack. Railway will host your infrastructure so
you don't have to deal with configuration, while allowing you to vertically and horizontally scale it.

By deploying Garage MCP on Railway, you are one step closer to supporting a complete full-stack application with
minimal burden. Host your servers, databases, AI agents, and more on Railway.
