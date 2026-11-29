# Standards for this repository

Garage MCP is a read-only MCP server for Tesla vehicles, deployed on Railway (also as a public Railway
template) and used from Claude. It holds Tesla tokens, a private key and the car's location, so
**security rules here are requirements, not suggestions.** If a request conflicts with them, stop and say
so instead of working around them.

## Before you say a change is done

Run all of these and fix every failure. Don't silence a check to make it pass.

```
pip install -r requirements-dev.txt
ruff check .          # lint + Bandit security rules
ruff format --check . # formatting (run `ruff format .` to fix)
mypy                  # strict type check
python -m pytest      # tests; fails below 90% coverage
pip-audit -r requirements-dev.txt
```

CI also runs Semgrep and gitleaks. A change is done only when CI is green.

## Never

- Weaken, skip, delete or loosen a test in `tests/test_oauth.py`, `tests/test_tools.py` or
  `tests/test_limits.py`, or lower the coverage threshold. If one fails, the code is wrong.
- Add `# noqa`, `# type: ignore`, `# nosemgrep` or `# gitleaks:allow` without a comment on the same line
  saying why it is safe. Never use them to hide a security finding.
- Add a tool or code path that changes anything: no vehicle commands, no `wake_up`, no writes to the Tesla
  account. `tesla.py` must contain no call to a command or wake endpoint. Tools read data and nothing else.
- Remove or weaken either sign-in check in `auth.py`: `SETUP_SECRET` on every new connection, and a Tesla
  sign-in as the owning account (the owner changes only when the user also ticks the switch box). Never make
  any route other than `/`, `/health`, the public key, `/connect`, `/auth/callback` and the OAuth endpoints
  reachable without a token.
- Allow new OAuth redirect addresses in `oauth.redirect_allowed`.
- Store Claude's tokens in plain text. OAuth tokens are stored only as SHA-256 hashes.
- Overwrite, regenerate or serve the private key. `keys.load_or_create` must keep `O_EXCL` and mode 0600.
- Put secrets, API keys, tokens, full URLs with query strings, or raw response bodies in log lines, error
  messages, tool results, pages or exceptions.
- Show secrets, IDs, vehicle data, error details, or whether an account is connected on the public setup
  page (`/`), and never call Tesla from it. Anyone who finds the domain can open it.
- Use "Tesla" or a model name in the app's name or page headings (Tesla's terms). Use `APP_NAME`.
- Commit secrets, `.env` files or anything under `.data/`. Use Railway variables; document new ones in
  `.env.example` with an empty value.
- Use `eval`, `exec`, `pickle`, `subprocess` with `shell=True`, `yaml.load` without `SafeLoader`, or
  `verify=False` on requests.
- Remove `limits.BodyLimit` or raise its limit: every route but `/mcp` takes only a small form or JSON body.
- Turn on access logs or INFO logging for uvicorn or the MCP library: request paths carry one-time codes.
- Lower the cache below 60 seconds or add uncached reads. Every Tesla request is billed to the user.
- Add a dependency without a reason. Prefer the standard library and what's already in `requirements.txt`.

## Always

### Tools (`server.py`)
- `async def`, decorated with `@mcp.tool(annotations=READ_ONLY)`. `tests/test_tools.py` enforces this.
- Blocking work (HTTP, files) goes through `await to_thread.run_sync(...)` so it can't stall other requests.
- A docstring that tells the model what the tool returns, what each argument means and its format, and
  when to use it. Location is sensitive: only fetch it when location is asked for.
- Return a small `dict` in miles, psi and Fahrenheit, with empty fields dropped (see `fmt.py`).
- Validate every argument before it reaches Tesla. A VIN goes into URLs only after matching `_VIN`.

### Talking to Tesla (`tesla.py`, `register.py`)
- Every request: a timeout, HTTPS only, credentials in headers (never in the URL).
- Catch `requests.RequestException` and raise `TeslaError` with a fixed, safe message.
- Map HTTP errors to a short explanation plus the status code. Never include the response body.
- Persist a new refresh token before using it: Tesla's refresh tokens are single use.
- Never wake a sleeping car. Return the last reading with its time instead.

### Settings (`config.py`)
- Read every setting from an environment variable. A missing setting disables a feature with a clear
  message; it must not crash the server or open anything up.
- Add each new variable to `.env.example`, the README's variables table and, if users set it, `TEMPLATE.md`.

### Tests
- Every new tool and client method gets tests: normal result, bad input, Tesla error, and a check that
  no secret appears in the output.
- Tests never touch the network. Use the fakes in `tests/conftest.py`.
- Every bug fix gets a test that would have caught it.

### Code style
- Python 3.12+, full type hints (mypy strict), small functions, plain names.
- Comments explain why, not what. Module docstrings say what the module is for.
- Keep the flat layout: one module per concern, no frameworks beyond what's here.

## Security-sensitive files

`auth.py`, `oauth.py`, `storage.py`, `limits.py`, `config.py`, `server.py`, `keys.py`, `tesla.py`, `register.py`,
`registrar.py`, `setup_page.py`, `tests/test_oauth.py`, `tests/test_tools.py`, `tests/test_limits.py`,
`tests/conftest.py`, `pyproject.toml`, `requirements*.txt`, `railway.json`, `.github/` and this file.

Change these only when the task requires it, keep the change minimal, and say in the pull request which
of them changed and why. CI flags them on every pull request so the owner reviews them by hand.
