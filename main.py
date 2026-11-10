import re
import unicodedata
from contextlib import asynccontextmanager
from typing import Annotated, Any, Literal
from urllib.parse import quote

import httpx
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.server.dependencies import get_http_headers
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_serializer
from starlette.requests import Request
from starlette.responses import JSONResponse

# ---- Config ----
VERSION = "2.0.0"
API_BASE = "https://api.vincario.com/3.2"
ALLOWED_ORIGINS = ["https://mcp.vincario.com"]
TIMEOUT = httpx.Timeout(15.0, connect=5.0)

INSTRUCTIONS = """\
Vehicle data from the Vincario API v3.2: VIN decoding, OEM lookups, stolen-vehicle checks and market value.

VIN format: exactly 17 characters, letters A-Z (except I, O, Q) and digits. Whitespace is stripped and \
letters are upper-cased automatically.

Pricing: vincario_decode_info, vincario_get_balance and vincario_list_enum are free. \
vincario_decode_vin, vincario_oem_lookup, vincario_oem_history, vincario_stolen_check and \
vincario_market_value consume lookups from the account balance (check it with vincario_get_balance). \
Use vincario_decode_info first if you only need to know which fields a decode would return.

Limits: 60 requests per minute by default. When an error says the limit was reached, wait a minute before retrying.

Odometer: vincario_market_value accepts an odometer value and a unit, 'km' (default) or 'mi'.

Large responses: vincario_decode_vin and vincario_oem_lookup return a concise field set by default; \
ask for response_format='detailed' or pass 'fields' to get more. vincario_market_value returns price and \
odometer statistics by default (response_format='concise'); response_format='detailed' adds the individual listings \
(hundreds of records).
"""

VIN_PATTERN = re.compile(r"^[A-HJ-NPR-Z0-9]{17}$")

# Known API error messages -> what the caller should do about it.
ERROR_HINTS = (
    ("unknown api key", "The API key was not recognised. Check the X-API-Key header."),
    ("invalid control sum", "The API rejected the request credentials. Check the X-API-Key header."),
    ("not enough lookups", "The account has no lookups left for this service. Top up credit at https://vincario.com."),
    ("requests per minute", "Rate limit reached. Wait a minute and retry."),
    ("not recognized", "The VIN is not in the Vincario database. Check it for typos; do not retry unchanged."),
    ("insufficient statistical data", "Not enough similar vehicles on the market (at least 10 are needed). The request was not charged."),
    ("terms and conditions", "The account must accept the new Terms and Conditions at https://vincario.com/terms-and-conditions/."),
    ("can be looked up only at", "This vehicle belongs to a market that is not enabled for the account. Contact Vincario support."),
)
VIN_REASONS = {
    "char": "contains an invalid character (I, O and Q are not allowed)",
    "length": "is not 17 characters long",
    "invalid": "is not a valid VIN (check digit or structure)",
}

# Decode labels kept in concise responses.
CONCISE_DECODE_FIELDS = (
    "VIN", "Make", "Model", "Model Year", "Series", "Product Type", "Body", "Drive", "Transmission",
    "Fuel Type - Primary", "Engine Displacement (ccm)", "Engine Power (kW)", "Engine (full)",
    "Number of Doors", "Number of Seats", "Manufacturer", "Plant Country",
)
CONCISE_OEM_FIELDS = CONCISE_DECODE_FIELDS + (
    "Vehicle Specification", "Engine Code", "Transmission Code", "Made", "Steering",
    "Color", "Color Code", "Color (interior)", "Color Code (interior)",
)

ENUM_PATHS = {
    "make": "enum_make",
    "model": "enum_model",
    "make_model": "enum_make_model",
    "body": "enum_body",
    "color": "enum_color",
    "drive": "enum_drive",
    "fuel": "enum_fuel",
    "product_type": "enum_product_type",
    "transmission": "enum_transmission",
}

# Free lookups only read data. Paid lookups consume account credit on every call, so they are
# neither read-only nor idempotent.
FREE_TOOL = {
    "readOnlyHint": True,
    "destructiveHint": False,
    "idempotentHint": True,
    "openWorldHint": True,
}
PAID_TOOL = {
    "readOnlyHint": False,
    "destructiveHint": False,
    "idempotentHint": False,
    "openWorldHint": True,
}

# Options shared by the real server and the HTTP tests. "auto" rejects a foreign Origin and
# validates Host only for loopback connections, so /health keeps working behind a proxy or in Docker.
HTTP_OPTIONS = {
    "stateless_http": True,
    "host_origin_protection": "auto",
    "allowed_origins": ALLOWED_ORIGINS,
}

# ---- HTTP client ----

_client: httpx.AsyncClient | None = None


def _get_client() -> httpx.AsyncClient:
    global _client
    if _client is None:
        _client = httpx.AsyncClient(base_url=API_BASE, timeout=TIMEOUT)
    return _client


@asynccontextmanager
async def lifespan(server: FastMCP):
    try:
        yield
    finally:
        global _client
        if _client is not None:
            await _client.aclose()
            _client = None


mcp = FastMCP(name="Vincario Vehicle Data", instructions=INSTRUCTIONS, version=VERSION, lifespan=lifespan)

# ---- Helpers ----


def _get_api_key() -> str:
    key = get_http_headers().get("x-api-key", "").strip()
    if not key:
        raise ToolError(
            "Missing X-API-Key header. Configure the MCP client to send your Vincario API key "
            "in the 'X-API-Key' HTTP header (get a key at https://vincario.com/vin-decoder/)."
        )
    return key


def _clean_vin(vin: str) -> str:
    cleaned = "".join(vin.split())
    if not cleaned.isascii():
        # upper() would silently turn e.g. "ß" into "SS" and send a different VIN to the paid API.
        raise ToolError("Invalid VIN: only letters A-Z (except I, O, Q) and digits are allowed.")
    cleaned = cleaned.upper()
    if len(cleaned) != 17:
        raise ToolError(f"Invalid VIN '{cleaned}': a VIN has exactly 17 characters, got {len(cleaned)}.")
    if not VIN_PATTERN.match(cleaned):
        raise ToolError(
            f"Invalid VIN '{cleaned}': only letters A-Z (except I, O, Q) and digits are allowed."
        )
    return cleaned


def _api_error_message(data: dict[str, Any]) -> str:
    message = str(data.get("message") or "Unknown error")
    reasons = data.get("reasons")
    if isinstance(reasons, list) and reasons:
        details = "; ".join(f"VIN {VIN_REASONS.get(str(r), str(r))}" for r in reasons)
        return f"Vincario API rejected the VIN: {details}."
    for needle, hint in ERROR_HINTS:
        if needle in message.lower():
            return f"Vincario API error: {message.rstrip('.')}. {hint}"
    return f"Vincario API error: {message.rstrip('.')}."


async def _get_json(path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
    headers = {"X-API-Key": _get_api_key()}
    try:
        res = await _get_client().get(path, headers=headers, params=params)
    except httpx.TimeoutException:
        raise ToolError("The Vincario API did not respond in time. Try again in a moment.") from None
    except httpx.RequestError as exc:
        raise ToolError(f"Could not reach the Vincario API ({type(exc).__name__}). Try again later.") from None

    try:
        data = res.json()
    except ValueError:
        data = None

    if isinstance(data, dict) and data.get("error") is True:
        raise ToolError(_api_error_message(data))
    if res.status_code == 404:
        raise ToolError("The Vincario API returned 404: the requested resource or route was not found.")
    if res.status_code >= 500:
        raise ToolError(f"The Vincario API had an internal error (HTTP {res.status_code}). Try again later.")
    if res.status_code >= 400:
        raise ToolError(f"The Vincario API returned HTTP {res.status_code}.")
    if not isinstance(data, dict):
        raise ToolError("The Vincario API returned an unexpected (non-JSON object) response.")
    return data


def _flatten_decode(items: Any) -> dict[str, Any]:
    """[{label, value, id?}, ...] -> {label: value}, with an extra "<label> ID" key where an id is given."""
    flat: dict[str, Any] = {}
    if not isinstance(items, list):
        return flat
    for item in items:
        if not isinstance(item, dict) or "label" not in item:
            continue
        flat[item["label"]] = item.get("value")
        if "id" in item:
            flat.setdefault(f"{item['label']} ID", item["id"])
    return flat


def _select(
    decode: dict[str, Any], response_format: str, fields: list[str] | None, concise: tuple[str, ...]
) -> tuple[dict[str, Any], list[str]]:
    """Pick decode labels: explicit `fields` win, then the concise set, else everything."""
    if fields:
        by_lower = {k.lower(): k for k in decode}
        picked = {by_lower[f.lower()]: decode[by_lower[f.lower()]] for f in fields if f.lower() in by_lower}
        return picked, [f for f in fields if f.lower() not in by_lower]
    if response_format == "concise":
        return {k: decode[k] for k in concise if k in decode}, []
    return decode, []


def _drop_logo(data: dict[str, Any]) -> dict[str, Any]:
    """Remove `make_logo` (a URL that is useless to an AI) from the top level and from `vehicle`."""
    out = {k: v for k, v in data.items() if k != "make_logo"}
    if isinstance(out.get("vehicle"), dict):
        out["vehicle"] = {k: v for k, v in out["vehicle"].items() if k != "make_logo"}
    return out


def _build(model: type[BaseModel], **fields: Any) -> Any:
    """Build an output model; an unexpected API response shape becomes a readable tool error."""
    try:
        return model(**fields)
    except ValidationError as exc:
        problems = ", ".join(".".join(str(part) for part in err["loc"]) for err in exc.errors())
        raise ToolError(
            f"The Vincario API returned an unexpected response (missing or invalid: {problems}). "
            "The lookup may already have been charged; check vincario_get_balance."
        ) from None


def _fold(text: Any) -> str:
    """Case- and accent-insensitive form, so "skoda" finds "Škoda"."""
    decomposed = unicodedata.normalize("NFKD", str(text))
    return "".join(c for c in decomposed if not unicodedata.combining(c)).casefold()


def _enum_item(entry: Any) -> dict[str, Any] | None:
    """Normalise one enum entry. make_model entries describe a vehicle, all others are {id, value}."""
    if not isinstance(entry, dict):
        return None
    if "vehicle_id" in entry:
        return {
            "id": entry["vehicle_id"],
            "value": f"{entry.get('make', '')} {entry.get('model', '')}".strip(),
            "make_id": entry.get("make_id"),
            "model_id": entry.get("model_id"),
            "make": entry.get("make"),
            "model": entry.get("model"),
        }
    if "id" in entry and "value" in entry:
        return {"id": entry["id"], "value": entry["value"]}
    return None


# ---- Output models ----


class _Result(BaseModel):
    model_config = ConfigDict(extra="allow")

    @model_serializer(mode="wrap")
    def _omit_nulls(self, handler):
        return {k: v for k, v in handler(self).items() if v is not None}


class DecodeResult(_Result):
    price: float | None = Field(None, description="Cost of this request in price_currency (0 if not charged).")
    price_currency: str | None = None
    balance: dict[str, Any] | None = Field(None, description="Remaining lookups per service (detailed format only).")
    decode: dict[str, Any] = Field(description="Vehicle attributes keyed by label, e.g. {'Make': 'Ford', 'Make ID': 30}.")
    unavailable_fields: list[str] = Field(default_factory=list, description="Requested fields that are not available.")


class DecodeInfoResult(_Result):
    price: float | None = None
    price_currency: str | None = None
    decode: list[str] = Field(description="Labels a full decode of this VIN will return.")


class StolenEntry(_Result):
    code: str = Field(description="Database: cz, hu, ro, si, sk, it or vincario.")
    status: str = Field(description="'stolen', 'not-stolen' or 'could-not-verify' (that database did not respond).")


class StolenCheckResult(_Result):
    vin: str | None = None
    price: float | None = None
    price_currency: str | None = None
    balance: dict[str, Any] | None = Field(None, description="Remaining lookups per service.")
    stolen: list[StolenEntry]


class MarketValueResult(_Result):
    vin: str | None = None
    price: float | None = None
    price_currency: str | None = None
    balance: dict[str, Any] | None = Field(None, description="Remaining lookups per service.")
    vehicle: dict[str, Any] | None = None
    period: dict[str, Any] | None = None
    market_price: dict[str, Any] | None = Field(
        None,
        description=(
            "Price statistics per region (europe, north_america). When an odometer was sent, each region also "
            "has price_odometer_adjusted: {odometer, odometer_unit, price, price_currency}."
        ),
    )
    market_odometer: dict[str, Any] | None = Field(None, description="Odometer statistics per region.")
    records: list[dict[str, Any]] | None = Field(
        None, description="Individual market listings used. Only present with response_format='detailed'."
    )


class OemLookupResult(_Result):
    vin: str | None = None
    price: float | None = None
    price_currency: str | None = None
    balance: dict[str, Any] | None = Field(None, description="Remaining lookups per service (detailed format only).")
    decode: dict[str, Any] = Field(description="Manufacturer data keyed by label.")
    unavailable_fields: list[str] = Field(default_factory=list)


class OemHistoryResult(_Result):
    vin: str | None = None
    price: float | None = None
    price_currency: str | None = None
    balance: dict[str, Any] | None = Field(None, description="Remaining lookups per service.")
    history: list[dict[str, Any]] = Field(description="Service visits: date, mileage, location, serviceActions, type.")


class BalanceResult(_Result):
    balance: dict[str, Any] = Field(description="Remaining lookups per service, e.g. {'API VIN Decode': 218}.")


class EnumItem(_Result):
    id: int
    value: str
    make_id: int | None = Field(None, description="make_model only.")
    model_id: int | None = Field(None, description="make_model only.")
    make: str | None = Field(None, description="make_model only.")
    model: str | None = Field(None, description="make_model only.")


class EnumResult(_Result):
    type: str
    total: int = Field(description="Number of matching entries before the limit was applied.")
    returned: int
    items: list[EnumItem]


# ---- Custom route ----

@mcp.custom_route("/health", methods=["GET"])
async def health_check(request: Request) -> JSONResponse:
    return JSONResponse({"status": "ok"})

# ---- Tools ----

Vin = Annotated[str, Field(description="17-character VIN (letters except I, O, Q, and digits). Whitespace and case are normalised.")]
ResponseFormat = Annotated[
    Literal["concise", "detailed"],
    Field(description="'concise' (default): key fields only. 'detailed': every available field."),
]
Fields = Annotated[
    list[str] | None,
    Field(description="Exact field labels to return instead of the preset, e.g. ['Make', 'Engine Power (kW)']. Use vincario_decode_info to list labels."),
]


@mcp.tool(
    name="vincario_decode_vin",
    title="VIN Decode",
    description=(
        "Decode a VIN into vehicle attributes (make, model, year, body, engine, transmission, dimensions, ...). "
        "PAID: consumes one decode lookup. Returns concise key fields by default; use "
        "response_format='detailed' for every field (including ids such as 'Make ID') or 'fields' to pick specific labels. "
        "Call vincario_decode_info first (free) to see which fields exist for this VIN."
    ),
    annotations=PAID_TOOL,
)
async def vincario_decode_vin(
    vin: Vin, response_format: ResponseFormat = "concise", fields: Fields = None
) -> DecodeResult:
    data = await _get_json(f"decode/{quote(_clean_vin(vin), safe='')}.json")
    decode, missing = _select(_flatten_decode(data.get("decode")), response_format, fields, CONCISE_DECODE_FIELDS)
    return _build(
        DecodeResult,
        price=data.get("price"),
        price_currency=data.get("price_currency"),
        balance=data.get("balance") if response_format == "detailed" else None,
        decode=decode,
        unavailable_fields=missing,
    )


@mcp.tool(
    name="vincario_decode_info",
    title="VIN Decode Info",
    description=(
        "FREE. Lists the field labels that vincario_decode_vin will return for this VIN, without "
        "consuming a lookup. Use it to check data coverage before paying for a decode, or to find "
        "label names for the 'fields' filter."
    ),
    annotations=FREE_TOOL,
)
async def vincario_decode_info(vin: Vin) -> DecodeInfoResult:
    data = await _get_json(f"decode/info/{quote(_clean_vin(vin), safe='')}.json")
    return _build(DecodeInfoResult, **data)


@mcp.tool(
    name="vincario_stolen_check",
    title="Stolen Check",
    description=(
        "Check whether a VIN is reported stolen. PAID: consumes one stolen-check lookup. Checks police "
        "databases of Czechia (cz), Hungary (hu), Romania (ro), Slovenia (si), Slovakia (sk), Italy (it) "
        "and Vincario's own database ('vincario'). Each entry has status 'stolen', 'not-stolen' or "
        "'could-not-verify'. 'could-not-verify' means that database did not respond - it is NOT a "
        "negative result; retry later before concluding anything. Other countries are not covered."
    ),
    annotations=PAID_TOOL,
)
async def vincario_stolen_check(vin: Vin) -> StolenCheckResult:
    data = await _get_json(f"stolen-check/{quote(_clean_vin(vin), safe='')}.json")
    return _build(StolenCheckResult, **_drop_logo(data))


@mcp.tool(
    name="vincario_market_value",
    title="Vehicle Market Value",
    description=(
        "Estimate the market value of a vehicle by VIN from listings of the last 365 days in Europe and "
        "North America (price and odometer statistics per region plus the underlying listings). "
        "PAID, but NOT charged when fewer than 10 similar vehicles are found (you get an 'insufficient "
        "data' error instead). Optionally pass odometer (+ odometer_unit, default km) to also get a "
        "price adjusted to that mileage, returned as market_price.<region>.price_odometer_adjusted. "
        "response_format='concise' (default) returns the statistics only; response_format='detailed' also "
        "returns the individual listings behind them in 'records' (often hundreds of records, tens of kilobytes)."
    ),
    annotations=PAID_TOOL,
)
async def vincario_market_value(
    vin: Vin,
    odometer: Annotated[int | None, Field(ge=0, description="Current odometer reading, >= 0.")] = None,
    odometer_unit: Annotated[Literal["km", "mi"] | None, Field(description="Unit of odometer: 'km' (default) or 'mi'.")] = None,
    response_format: Annotated[
        Literal["concise", "detailed"],
        Field(
            description=(
                "'concise' (default): price and odometer statistics only. "
                "'detailed': also every individual market listing in 'records' (large)."
            )
        ),
    ] = "concise",
) -> MarketValueResult:
    params: dict[str, Any] = {}
    if odometer is not None:
        params["odometer"] = odometer
    if odometer_unit is not None:
        params["odometer_unit"] = odometer_unit
    data = await _get_json(f"vehicle-market-value/{quote(_clean_vin(vin), safe='')}.json", params)
    result = _drop_logo(data)
    if response_format == "concise":
        result.pop("records", None)
    return _build(MarketValueResult, **result)


@mcp.tool(
    name="vincario_oem_lookup",
    title="OEM VIN Lookup",
    description=(
        "Query the manufacturer's (OEM) database for a VIN: factory equipment and option codes, colour "
        "codes, engine/transmission codes, build date, steering side, EV battery data, original price "
        "and more. Richer than vincario_decode_vin; a vehicle from a market that is not enabled for your account is rejected with an error. "
        "PAID: consumes one OEM lookup. Concise by default; response_format='detailed' adds the full "
        "equipment list (large)."
    ),
    annotations=PAID_TOOL,
)
async def vincario_oem_lookup(
    vin: Vin, response_format: ResponseFormat = "concise", fields: Fields = None
) -> OemLookupResult:
    data = await _get_json(f"oem/{quote(_clean_vin(vin), safe='')}.json")
    decode, missing = _select(_flatten_decode(data.get("decode")), response_format, fields, CONCISE_OEM_FIELDS)
    return _build(
        OemLookupResult,
        vin=data.get("vin"),
        price=data.get("price"),
        price_currency=data.get("price_currency"),
        balance=data.get("balance") if response_format == "detailed" else None,
        decode=decode,
        unavailable_fields=missing,
    )


@mcp.tool(
    name="vincario_oem_history",
    title="OEM Service History",
    description=(
        "Retrieve the manufacturer's recorded service history for a VIN: visit dates, mileage, service "
        "location and the service actions performed. Useful to verify mileage and maintenance. "
        "PAID: consumes one OEM service-history lookup. A vehicle from a market that is not enabled for your account is rejected with an error."
    ),
    annotations=PAID_TOOL,
)
async def vincario_oem_history(vin: Vin) -> OemHistoryResult:
    data = await _get_json(f"oem/history/{quote(_clean_vin(vin), safe='')}.json")
    return _build(OemHistoryResult, **_drop_logo(data))


@mcp.tool(
    name="vincario_get_balance",
    title="Get Balance",
    description=(
        "FREE. Returns the remaining lookups of the account per service (API VIN Decode, API Stolen Check, "
        "API Vehicle Market Value, API OEM VIN Lookup, API OEM Service History, API OCR VIN Scanner). Use it before a batch "
        "of paid lookups."
    ),
    annotations=FREE_TOOL,
)
async def vincario_get_balance() -> BalanceResult:
    return _build(BalanceResult, balance=await _get_json("balance.json"))


@mcp.tool(
    name="vincario_list_enum",
    title="List Enum Values",
    description=(
        "FREE. List the id/value pairs of a Vincario value list: make, model, make_model (vehicles), "
        "body, color, drive, fuel, product_type or transmission. Use it to translate ids (for example "
        "'Make ID' from a detailed vincario_decode_vin) or to find valid names. make_model entries also "
        "carry make_id, model_id, make and model. 'make' and 'model' lists are long - use 'query' "
        "(substring of the value ignoring case and accents, or an exact id) and 'limit' to narrow them."
    ),
    annotations=FREE_TOOL,
)
async def vincario_list_enum(
    type: Annotated[
        Literal["make", "model", "make_model", "body", "color", "drive", "fuel", "product_type", "transmission"],
        Field(description="Which value list to return."),
    ],
    query: Annotated[str | None, Field(description="Only entries whose value contains this text (ignores case and accents) or whose id equals it.")] = None,
    limit: Annotated[int, Field(ge=1, le=2000, description="Maximum number of entries to return.")] = 200,
) -> EnumResult:
    data = await _get_json(f"decode/value-list/enum/{ENUM_PATHS[type]}.json")
    items = [item for item in (_enum_item(v) for v in data.values()) if item]
    if query:
        needle = _fold(query)
        items = [i for i in items if needle in _fold(i["value"]) or query == str(i["id"])]
    return _build(EnumResult, type=type, total=len(items), returned=min(len(items), limit), items=items[:limit])


if __name__ == "__main__":
    mcp.run(transport="streamable-http", host="0.0.0.0", port=8080, **HTTP_OPTIONS)
