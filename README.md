# Vincario MCP Server

An [MCP (Model Context Protocol)](https://modelcontextprotocol.io) server that exposes the
[Vincario API](https://vincario.com/) to AI agents and LLM clients. Enables AI assistants to
decode VINs, check stolen vehicle databases, and retrieve market valuations through natural language.

## Tools

| Tool | Cost | Description |
|---|---|---|
| `vincario_decode_vin` | paid | Decode a VIN into vehicle attributes. Concise by default; `response_format="detailed"` or `fields` for more |
| `vincario_decode_info` | free | List the fields a decode of a VIN will return |
| `vincario_oem_lookup` | paid | Manufacturer (OEM) data: equipment, colour codes, build date, EV battery, ... |
| `vincario_oem_history` | paid | Manufacturer service history: dates, mileage, location, actions |
| `vincario_stolen_check` | paid | Check police databases (cz, hu, ro, si, sk, it) and Vincario's own database |
| `vincario_market_value` | paid* | Market value from the last 365 days of listings in Europe and North America (optional `odometer`, `odometer_unit`, `response_format`) |
| `vincario_get_balance` | free | Remaining lookups per service |
| `vincario_list_enum` | free | Value lists: make, model, make_model, body, color, drive, fuel, product_type, transmission |

\* Not charged when fewer than 10 similar vehicles are found.

`vincario_market_value` returns price and odometer statistics by default. The individual market listings (often hundreds
of records, tens of kilobytes) are left out; pass `response_format="detailed"` to get them in `records`. With an `odometer`, the adjusted
price is in `market_price.<region>.price_odometer_adjusted`.

Tools marked *free* only read data. *Paid* tools use up a lookup from your account on every call, so they are not
marked read-only or idempotent and an MCP client may ask for confirmation before running them.

All tools return structured output with an output schema. Errors (invalid VIN, missing or unknown API key, no
lookups left, rate limit, timeouts, API failures) are returned as tool errors with an actionable message.
The `make_logo` field is removed from every response (a detailed decode still lists "Make Logo" among the vehicle attributes). `balance` is returned by `vincario_stolen_check`, `vincario_market_value` and
`vincario_oem_history`, and by `vincario_decode_vin` and `vincario_oem_lookup` only with `response_format="detailed"`.

> **Upgrading from 1.x:** tools were renamed with a `vincario_` prefix (`vin_decode` -> `vincario_decode_vin`,
> `vin_decode_info` -> `vincario_decode_info`, `stolen_check` -> `vincario_stolen_check`,
> `vehicle_market_value` -> `vincario_market_value`). Decode results are now a flat `{label: value}` object,
> with ids as extra keys such as `Make ID`. `vincario_market_value` no longer returns the individual listings unless
> `response_format="detailed"` is passed.

## Requirements

- [Vincario API key](https://vincario.com/vin-decoder/) — passed via `X-API-Key` HTTP header
- Docker (recommended), or Python 3.12+ with [uv](https://github.com/astral-sh/uv)

## Running with Docker

```bash
docker build -t vincario-mcp .
docker run -p 8080:8080 vincario-mcp
```

The server starts on `http://localhost:8080`.

## Running locally

```bash
pip install uv
uv sync
uv run main.py
```

## Connecting to an MCP client

Pass your Vincario API key as an HTTP header with each request:

```
X-API-Key: your_api_key_here
```

### Claude Code

Add to your project's `.mcp.json` (or run `claude mcp add --transport http vincario http://localhost:8080/mcp --header "X-API-Key: your_api_key_here"`):

```json
{
  "mcpServers": {
    "vincario": {
      "type": "http",
      "url": "http://localhost:8080/mcp",
      "headers": {
        "X-API-Key": "your_api_key_here"
      }
    }
  }
}
```

### Hosted endpoint

To use the hosted server, set `"url": "https://mcp.vincario.com/mcp"` in the config above.

## Example usage

Once connected, you can ask your AI assistant:

- *"Decode VIN WBAFR9C54BC780006"*
- *"Is this vehicle stolen? VIN: WBAFR9C54BC780006"*
- *"What is the market value of VIN WBAFR9C54BC780006 with 85000 km?"*
- *"Show the service history of VIN WBAFR9C54BC780006"*
- *"How many lookups do I have left?"*

## Transport

The server uses **streamable HTTP** transport (`stateless_http=True`), which means no persistent session is required. Each request is independent, making it straightforward to deploy behind a reverse proxy or load balancer.

For HTTPS deployment, place a reverse proxy (nginx, Caddy, Cloudflare) in front of the server — the application itself runs on plain HTTP port 8080.

## License

See [Vincario API Terms of Service](https://vincario.com/terms-and-conditions/) for usage terms.
