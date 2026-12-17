"""Read target accounts. Adapted from pinned ibkr ghostfolio.py:116,189.

Token exchange and the guarded activity import use POST.
"""

import json
import logging
import re
import time
from collections import defaultdict
from collections.abc import Callable, Sequence
from copy import deepcopy
from datetime import UTC, datetime
from decimal import Decimal, localcontext
from functools import partial
from typing import cast
from urllib.parse import quote

import requests

from ghostfolio_boursedirect_sync.models import (
    Activity,
    ActivityIndex,
    ExistingActivity,
    Settings,
)

INACTIVE_TAGS = {"0c077abd-eca2-4cbb-818c-6cefbf2d169a", "f2e868af-8333-459f-b161-cbc6544c24bd"}
log = logging.getLogger(__name__)


def activity_is_active(value: object) -> bool:
    """IBKR ghostfolio.py:152: validate flags/tags before applying eligibility."""
    if not isinstance(value, dict):
        raise RuntimeError("activities_unavailable")
    account = value.get("account")
    if account is None:
        account = {}
    if not isinstance(account, dict):
        raise RuntimeError("activities_unavailable")
    active = True
    for context in (value, account):
        for flag in ("isDraft", "isExcluded"):
            if flag in context:
                if type(context[flag]) is not bool:
                    raise RuntimeError("activities_unavailable")
                active = active and not context[flag]
        tags = context.get("tags", [])
        if not isinstance(tags, list):
            raise RuntimeError("activities_unavailable")
        for tag in tags:
            if not isinstance(tag, dict) or not isinstance(tag.get("id"), str) or not tag["id"].strip():
                raise RuntimeError("activities_unavailable")
            active = active and tag["id"] not in INACTIVE_TAGS
    return active


def identity_marker(comment: str) -> str:
    return comment.partition("\n")[0]


def parse_identity(comment: str, kind: str) -> bool:
    """IBKR ghostfolio.py:76; BD v1/v2 remain legacy manual-match evidence."""
    if not comment.startswith("BD#v"):
        return False
    marker, separator, notes = comment.partition("\n\n")
    if ("\n" in marker or "\r" in comment
            or (separator and (not notes or notes.startswith("\n")
                               or re.search(r"(?m)^BD#", notes)))):
        raise RuntimeError("invalid_identity")
    if re.fullmatch(r"BD#v1#[A-Za-z0-9-]+#[0-9a-f]{64}", marker):
        return False
    if re.fullmatch(r"BD#v2#[0-9a-f]{64}#[0-9a-f]{64}", marker):
        return False
    match = re.fullmatch(r"BD#v3#[A-Za-z0-9]+:(BUY|SELL|DIVIDEND):[A-Za-z0-9._-]+", marker)
    if match is None or match[1] != kind:
        raise RuntimeError("invalid_identity")
    return True


def exact_number(value: object) -> Decimal:
    """Reject redaction, booleans and float-rounded adapters at the boundary."""
    if isinstance(value, bool) or not isinstance(value, (Decimal, int)):
        raise RuntimeError("activities_unavailable")
    result = Decimal(value)
    if not result.is_finite() or result < 0:
        raise RuntimeError("activities_unavailable")
    return result


def activity_instant(value: object) -> datetime:
    if not isinstance(value, str):
        raise RuntimeError("activities_unavailable")
    try:
        instant = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise RuntimeError("activities_unavailable") from None
    if instant.tzinfo is None:
        raise RuntimeError("activities_unavailable")
    return instant


def index_existing_activities(data: object, *, now: datetime | None = None) -> ActivityIndex:
    """IBKR ghostfolio.py:259: complete evidence, global occupancy, active holdings.

    The BD adaptation keeps exact wire numbers in every mode, not only previews.
    Indexing performs no HTTP and never mutates caller-provided JSON.
    """
    if not isinstance(data, dict):
        raise RuntimeError("activities_unavailable")
    raw_rows, count = data.get("activities"), data.get("count")
    if not isinstance(raw_rows, list) or type(count) is not int or count != len(raw_rows):
        raise RuntimeError("activities_unavailable")
    instant = now or datetime.now(UTC)
    rows: list[ExistingActivity] = []
    identities: dict[str, list[ExistingActivity]] = defaultdict(list)
    positions: dict[tuple[str, str], Decimal] = defaultdict(Decimal)
    seen_ids: set[str] = set()
    for raw in raw_rows:
        if not isinstance(raw, dict):
            raise RuntimeError("activities_unavailable")
        comment_is_null = raw.get("comment") is None
        comment = raw.get("comment")
        if comment is None:
            comment = ""
        kind, row_id = raw.get("type"), raw.get("id")
        account_id = raw.get("accountId")
        if account_id is None:
            account_id = ""
        if (not isinstance(comment, str) or not isinstance(kind, str) or not kind.strip()
                or not isinstance(row_id, str) or not row_id.strip() or row_id in seen_ids
                or not isinstance(account_id, str)):
            raise RuntimeError("activities_unavailable")
        seen_ids.add(row_id)
        owned = parse_identity(comment, kind)
        profile = raw["assetProfile"] if "assetProfile" in raw else raw.get("SymbolProfile")
        if kind in ("BUY", "SELL", "DIVIDEND"):
            if (not isinstance(profile, dict)
                    or any(not isinstance(profile.get(key), str) or not profile[key].strip()
                           for key in ("symbol", "dataSource"))):
                raise RuntimeError("activities_unavailable")
        elif not isinstance(profile, dict):
            profile = {}
        profile = cast(dict[str, object], profile)
        symbol = profile.get("symbol", "")
        source = profile.get("dataSource", "")
        isin = profile.get("isin")
        currency = raw.get("currency") or profile.get("currency")
        if (not isinstance(symbol, str) or not isinstance(source, str)
                or not isinstance(currency, str) or not currency.strip()
                or (isin is not None and not isinstance(isin, str))):
            raise RuntimeError("activities_unavailable")
        eligible = activity_is_active(raw)
        day = activity_instant(raw.get("date"))
        raw_tags = raw.get("tags", [])
        if (not isinstance(raw_tags, list)
                or any(not isinstance(tag, dict) or not isinstance(tag.get("id"), str)
                       or not tag["id"].strip() for tag in raw_tags)):
            raise RuntimeError("activities_unavailable")
        row = ExistingActivity(
            row_id, account_id, day, kind, exact_number(raw.get("quantity")),
            exact_number(raw.get("unitPrice")), exact_number(raw.get("fee")),
            currency, symbol, source, comment, isin,
            eligible and day <= instant and source == "YAHOO",
            tuple(tag["id"] for tag in raw_tags),
            comment_is_null,
        )
        rows.append(row)
        if owned:
            identities[identity_marker(comment)].append(row)
        if row.active and kind in ("BUY", "SELL"):
            key = (account_id, symbol)
            previous = positions[key]
            with localcontext() as context:
                context.prec = max(28, sum(len(v.as_tuple().digits) + abs(cast(int, v.as_tuple().exponent))
                                           for v in (previous, row.quantity)) + 2)
                positions[key] = previous + (-row.quantity if kind == "SELL" else row.quantity)
    return ActivityIndex(tuple(rows), {key: tuple(value) for key, value in identities.items()},
                         dict(positions), tuple(deepcopy(raw_rows)))


class GhostfolioAccessError(RuntimeError):
    """A redacted authentication or connection failure."""


def _check_auth_status(response: requests.Response) -> None:
    if response.status_code in (401, 403):
        raise GhostfolioAccessError(f"ghostfolio_auth_failed HTTP {response.status_code}")


def _retry_read(operation: str, send: Callable[[], requests.Response]) -> requests.Response:
    """Retry safe requests only, using the IBKR ibkr.py:_ibkr_get pattern."""
    for delay in (1, 2, 4):
        try:
            return send()
        except (requests.ConnectionError, requests.Timeout):
            log.warning("Ghostfolio %s: connection or timeout error; retry in %d s", operation, delay)
            time.sleep(delay)
    return send()


def read_activities(settings: Settings, token: str, retry_transport: bool = True) -> ActivityIndex:
    """IBKR ghostfolio.py:208: one full GET, count check and no response-URL trust."""
    try:
        send = partial(requests.get,
            f"{settings.ghost_host}/api/v1/activities",
            headers={"Authorization": f"Bearer {token}"},
            timeout=(10, 60), allow_redirects=False,
        )
        response = _retry_read("activities", send) if retry_transport else send()
    except (requests.ConnectionError, requests.Timeout):
        raise GhostfolioAccessError("ghostfolio_unreachable") from None
    except requests.RequestException:
        raise RuntimeError("activities_unavailable") from None
    _check_auth_status(response)
    if not 200 <= response.status_code < 300:
        raise RuntimeError(f"activities_unavailable HTTP {response.status_code}")
    try:
        data: object = json.loads(response.content, parse_float=Decimal)
    except (ValueError, UnicodeError):
        raise RuntimeError("activities_unavailable") from None
    return index_existing_activities(data)


def lookup_symbol(settings: Settings, token: str, isin: str) -> str | None:
    """Approved BD adapter: legacy scripts/community_connect.py:92-100.

    The spec requires exactly one EUR result. Activities use YAHOO, so a
    different provider cannot supply the selected symbol. Never log API bodies.
    """
    try:
        response = _retry_read("symbol lookup", lambda: requests.get(
            f"{settings.ghost_host}/api/v1/symbol/lookup",
            params={"query": isin}, headers={"Authorization": f"Bearer {token}"},
            timeout=(10, 60), allow_redirects=False,
        ))
    except (requests.ConnectionError, requests.Timeout):
        raise GhostfolioAccessError("ghostfolio_unreachable") from None
    except requests.RequestException:
        log.warning("Security lookup failed isin=%s reason=transport", isin)
        return None
    # Pinned IBKR ghostfolio.py:562 reports HTTP failures; BD omits response bodies.
    _check_auth_status(response)
    if not 200 <= response.status_code < 300:
        log.warning("Security lookup failed isin=%s HTTP %s", isin, response.status_code)
        return None
    try:
        body: object = response.json()
    except ValueError:
        log.warning("Security lookup failed isin=%s reason=invalid_response", isin)
        return None
    items = body.get("items") if isinstance(body, dict) else None
    if not isinstance(items, list) or any(not isinstance(item, dict) for item in items):
        log.warning("Security lookup failed isin=%s reason=invalid_response", isin)
        return None
    eur = [item for item in items if item.get("currency") == "EUR"]
    if len(eur) != 1 or eur[0].get("dataSource") != "YAHOO":
        return None
    symbol = eur[0].get("symbol")
    if (not isinstance(symbol, str) or not symbol.strip()
            or any(ord(c) < 32 or ord(c) == 127 for c in symbol)):
        log.warning("Security lookup failed isin=%s reason=invalid_response", isin)
        return None
    return symbol


def exchange_token(settings: Settings) -> str:
    if settings.ghost_token is not None:
        return settings.ghost_token
    try:
        # Anonymous login validates an existing token and signs a JWT.
        response = _retry_read("token exchange", lambda: requests.post(
            f"{settings.ghost_host}/api/v1/auth/anonymous",
            json={"accessToken": settings.ghost_access_token},
            timeout=(10, 30),
            allow_redirects=False,
        ))
    except (requests.ConnectionError, requests.Timeout):
        raise GhostfolioAccessError("ghostfolio_unreachable") from None
    except requests.RequestException:
        raise RuntimeError("invalid_configuration Ghostfolio authentication") from None
    _check_auth_status(response)
    if not 200 <= response.status_code < 300:
        raise RuntimeError(f"invalid_configuration HTTP {response.status_code}")
    try:
        body: object = response.json()
    except ValueError:
        raise RuntimeError("invalid_configuration Ghostfolio authentication") from None
    token = body.get("authToken") if isinstance(body, dict) else None
    if not isinstance(token, str) or re.fullmatch(r"[\x21-\x7e]+", token) is None:
        raise RuntimeError("invalid_configuration Ghostfolio authentication")
    return token



def decimal_json(payload: object) -> str:
    """Keep exact JSON numbers without treating a retained note as a number.

    Reuse the v1 marker mechanism, selecting a marker absent from string data.
    """
    marker = "__DECIMAL__"
    strings = json.dumps(payload, default=str, allow_nan=False)
    while marker in strings:
        marker = "_" + marker
    encoded = json.dumps(payload, default=lambda number: f"{marker}{number:f}__",
                         separators=(",", ":"), allow_nan=False)
    return re.sub(r'"' + re.escape(marker) + r'(-?[0-9]+(?:\.[0-9]+)?)__"', r"\1", encoded)


def import_activities(settings: Settings, token: str, activities: Sequence[Activity]) -> None:
    """Create activities, then confirm every row with one complete read.

    A successful POST is not proof of persistence. Any transport, HTTP or
    readback uncertainty stops this run. The caller must not resend.
    """
    rows = list(activities)
    if not rows:
        return
    payload_rows: list[dict[str, object]] = []
    for activity in rows:
        payload_rows.append({
            "accountId": activity.account_id,
            "comment": activity.comment,
            "currency": activity.currency,
            "dataSource": activity.data_source,
            "date": activity.date,
            "fee": activity.fee,
            "quantity": activity.quantity,
            "symbol": activity.symbol,
            "type": activity.type,
            "unitPrice": activity.unit_price,
        })
    # Decimal values remain JSON numbers. The marker replacement avoids binary
    # float conversion while keeping Ghostfolio DTO validation numeric.
    encoded = decimal_json(payload_rows)
    access_error: GhostfolioAccessError | None = None
    try:
        response = requests.post(
            f"{settings.ghost_host}/api/v1/import",
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
            data='{"activities":' + encoded + "}",
            timeout=(10, 120), allow_redirects=False,
        )
        _check_auth_status(response)
        uncertain = not 200 <= response.status_code < 300
    except GhostfolioAccessError as exc:
        access_error = exc
        uncertain = True
    except requests.RequestException:
        uncertain = True
    # Only an uncertain POST gets a delayed confirmation read. Never resend.
    if uncertain:
        time.sleep(5)
    try:
        confirmed = read_activities(settings, token)
    except RuntimeError:
        raise (access_error or RuntimeError("import_unconfirmed")) from None
    for activity in rows:
        matches = confirmed.identities.get(identity_marker(activity.comment), ())
        if len(matches) != 1:
            raise access_error or RuntimeError("import_unconfirmed")
        row = matches[0]
        if not (
            row.comment == activity.comment
            and row.account_id == activity.account_id
            and row.type == activity.type
            and row.symbol == activity.symbol
            and row.data_source == activity.data_source
            and row.currency == activity.currency
            and row.quantity == activity.quantity
            and row.unit_price == activity.unit_price
            and row.fee == activity.fee
            and row.date == activity_instant(activity.date)
        ):
            raise access_error or RuntimeError("import_unconfirmed")


def update_reviewed_activity(settings: Settings, token: str, payload: dict[str, object]) -> None:
    """One request only. Caller durably journals before this whitelisted PUT."""
    if settings.dry_run:
        raise RuntimeError("invalid_configuration correction in simulation")
    expected = {"id", "accountId", "currency", "date", "type", "comment", "symbol", "dataSource",
                "quantity", "unitPrice", "fee", "tags"}
    if set(payload) != expected or not isinstance(payload["id"], str):
        raise RuntimeError("review_unavailable")
    encoded = decimal_json(payload)
    try:
        response = requests.put(
            f"{settings.ghost_host}/api/v1/activities/{quote(payload['id'], safe='')}",
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
            data=encoded, timeout=(10, 120), allow_redirects=False,
        )
    except requests.RequestException:
        raise RuntimeError("import_unconfirmed") from None
    _check_auth_status(response)
    if not 200 <= response.status_code < 300:
        raise RuntimeError("import_unconfirmed")


def read_cash_account(settings: Settings, token: str, account_id: str) -> dict[str, object]:
    """Read exact native account fields. Reject missing or redacted evidence."""
    try:
        response = _retry_read("cash account", lambda: requests.get(
            f"{settings.ghost_host}/api/v1/account/{quote(account_id, safe='')}",
            headers={"Authorization": f"Bearer {token}"},
            # Match the IBKR account-detail read limit.
            timeout=(10, 120), allow_redirects=False,
        ))
        _check_auth_status(response)
        if not 200 <= response.status_code < 300:
            raise RuntimeError("cash_unavailable")
        body: object = json.loads(response.content, parse_float=Decimal)
    except (requests.ConnectionError, requests.Timeout):
        raise GhostfolioAccessError("ghostfolio_unreachable") from None
    except (requests.RequestException, ValueError, UnicodeError):
        raise RuntimeError("cash_unavailable") from None
    if (not isinstance(body, dict) or body.get("id") != account_id or body.get("currency") != "EUR"
            or not isinstance(body.get("name"), str) or "platformId" not in body
            or (body["platformId"] is not None and not isinstance(body["platformId"], str))
            or isinstance(body.get("balance"), bool) or not isinstance(body.get("balance"), (int, Decimal))
            or not Decimal(body["balance"]).is_finite()):
        raise RuntimeError("cash_unavailable")
    return body


def update_cash_balance(settings: Settings, token: str, account_id: str, balance: Decimal) -> str:
    """Port of IBKR ghostfolio.py:651–729; exact Decimal and confirmed readback.

    Omit optional comment and tags to retain them. Send the PUT once.
    Never log response bodies, account metadata or transport exception text.
    """
    if not balance.is_finite():
        raise RuntimeError("cash_unavailable")
    account = read_cash_account(settings, token, account_id)
    if account["balance"] == balance:
        return "unchanged"
    if settings.dry_run:
        return "simulated"
    payload = {key: account[key] for key in ("currency", "id", "name", "platformId")}
    payload["balance"] = balance
    try:
        response = requests.put(
            f"{settings.ghost_host}/api/v1/account/{quote(account_id, safe='')}",
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
            data=decimal_json(payload), timeout=(10, 30), allow_redirects=False,
        )
    except requests.RequestException:
        raise RuntimeError("cash_unavailable") from None
    _check_auth_status(response)
    if not 200 <= response.status_code < 300:
        raise RuntimeError("cash_unavailable")
    try:
        confirmed = read_cash_account(settings, token, account_id)
    except GhostfolioAccessError:
        raise RuntimeError("cash_unavailable") from None
    if confirmed["balance"] != balance:
        raise RuntimeError("cash_unavailable")
    return "updated"


def find_account(settings: Settings, token: str) -> str:
    try:
        response = _retry_read("account list", lambda: requests.get(
            f"{settings.ghost_host}/api/v1/account",
            headers={"Authorization": f"Bearer {token}"},
            timeout=(10, 120),
            allow_redirects=False,
        ))
    except (requests.ConnectionError, requests.Timeout):
        raise GhostfolioAccessError("ghostfolio_unreachable") from None
    except requests.RequestException:
        raise RuntimeError("invalid_configuration Ghostfolio accounts") from None
    _check_auth_status(response)
    if not 200 <= response.status_code < 300:
        raise RuntimeError(f"invalid_configuration HTTP {response.status_code}")
    try:
        body: object = response.json()
    except ValueError:
        raise RuntimeError("invalid_configuration Ghostfolio accounts") from None
    accounts = body.get("accounts") if isinstance(body, dict) else body
    if not isinstance(accounts, list) or any(not isinstance(a, dict) for a in accounts):
        raise RuntimeError("invalid_configuration Ghostfolio accounts")
    matches = [a for a in accounts if a.get("name") == settings.ghost_account_name]
    if len(matches) != 1 or not isinstance(matches[0].get("id"), str) or not matches[0]["id"]:
        raise RuntimeError("invalid_configuration GHOST_ACCOUNT_NAME")
    try:
        active = activity_is_active({"account": matches[0]})
    except RuntimeError:
        raise RuntimeError("invalid_configuration GHOST_ACCOUNT_NAME") from None
    if not active:
        raise RuntimeError("invalid_configuration GHOST_ACCOUNT_NAME")
    account_id: str = matches[0]["id"]
    return account_id
