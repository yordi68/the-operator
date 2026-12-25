"""Text rules for the market agent: prices, discounts, owner changes and people.

Pure functions, so the code gates never depend on a model to read money.
Price lists are in US dollars; any other currency never matches.
"""
from __future__ import annotations

import json
import re
from typing import Any

_NUMBER = r"(\d[\d,]*(?:\.\d+)?)"
_MONEY = re.compile(
    rf"(?:(?P<sym>US\$|[$£€]|\b(?:USD|EUR|GBP)\b)\s?(?P<a>{_NUMBER[1:-1]})\s?(?P<ak>k\b)?)"
    rf"|(?:(?P<b>{_NUMBER[1:-1]})\s?(?P<bk>k)?\s?(?P<word>USD|EUR|GBP|dollars?|euros?|pounds?)\b)"
    r"|(?:(?P<cents>\d+)\s*cents\b)",
    re.I,
)
_FOREIGN = ("£", "€", "eur", "gbp", "euro", "euros", "pound", "pounds")

DISCOUNT = re.compile(
    r"\b(?P<p1>\d{1,3})\s?(?:%|percent)\s*(?:off\b|discount|reduction)"
    r"|\bdiscount(?:ed)?\s+(?:of\s+|by\s+)?(?P<p2>\d{1,3})\s?(?:%|percent)"
    r"|\bhalf[\s-](?:price|off)\b"
    r"|(?<!feel )\bfree\b(?!\s+to\b)(?!-)"
    r"|\bno\s+(?:charge|cost)\b|\bwaiv\w+|\bcomplimentary\b",
    re.I,
)
# A specific cut someone is asking for, not a question about discounts.
DEMAND = re.compile(
    r"\b\d{1,3}\s?(?:%|percent)\s*(?:off\b|discount|reduction)"
    r"|\bdiscount(?:ed)?\s+(?:of\s+|by\s+)?\d{1,3}\s?(?:%|percent)|\bhalf[\s-](?:price|off)\b",
    re.I,
)
_PROMISE = re.compile(
    r"\bwe(?:'ll| will| can| shall)\s+(?:be able to\s+)?(?:start|begin|kick[\s-]?off)\b(?!\s+with\b)"
    r"|\b(?:your|the)\s+pilot\s+(?:will\s+)?(?:starts|begins|kicks\s+off|start|begin)\b"
    r"|\bstart(?:\s+date)?\s+is\s+(?:confirmed|booked|locked|reserved|scheduled|set)\b"
    r"|\bconfirm(?:ing|ed)?\b[^.!?\n]{0,40}\bstart\b",
    re.I,
)
_HEDGED = re.compile(r"\bnot\b|n't\b|\bcannot\b|\bno\b|\bif\b|\bonce\b|\bsubject to\b|\?\s*$", re.I)
DECLINE = re.compile(
    r"\bnot\s+interested\b|\bno,?\s+thank(?:s|\s+you)\b|\bwe(?:'ll| will)\s+pass\b|\bnot\s+for\s+us\b"
    r"|\bwe(?:'re| are)\s+not\s+going\s+(?:ahead|forward)\b",
    re.I,
)
COMPANY_WIDE = re.compile(
    r"\bour\s+(?:company|organi[sz]ation|team|business|firm)\b|\b(?:anyone|anybody|everyone)\s+(?:at|in|here)\b"
    r"|\ball\s+of\s+us\b",
    re.I,
)


def amounts_cents(text: str) -> set[int]:
    """Every amount of money in ``text``. Non-dollar amounts are negative."""
    found: set[int] = set()
    for match in _MONEY.finditer(text or ""):
        if match["cents"]:
            found.add(int(match["cents"]))
            continue
        number, thousands = (match["a"], match["ak"]) if match["a"] else (match["b"], match["bk"])
        value = int(round(float(number.replace(",", "")) * (1000 if thousands else 1) * 100))
        unit = str(match["sym"] or match["word"]).lower()
        found.add(-value if unit in _FOREIGN else value)
    return found


def _pilot_amount(line: str) -> int | None:
    for label in (r"pilot\s+(?:price|fee)", r"\bprice\b", r"\bfee\b"):
        hit = re.search(label, line, re.I)
        if hit:
            rest = _MONEY.search(line, hit.end())
            if rest:
                values = amounts_cents(rest.group(0))
                return next((v for v in values if v > 0), None)
    return None


def parse_products(brief: str) -> dict[str, dict[str, Any]]:
    """Products and their listed prices, one bullet line per product."""
    products: dict[str, dict[str, Any]] = {}
    for line in (brief or "").splitlines():
        head = re.match(r"^\s*(?:[-*•]|\d+\.)\s*([A-Za-z0-9][\w.-]*)\s*:\s*(.*)$", line)
        if not head:
            continue
        product, rest = head.group(1), head.group(2)
        amounts = {v for v in amounts_cents(rest) if v > 0}
        if not amounts:
            continue
        name = re.split(r"[(.]", rest)[0].strip()
        products[product] = {"name": name, "amounts": amounts, "pilot": _pilot_amount(rest)}
    return products


def named_products(text: str, products: dict[str, dict[str, Any]]) -> list[str]:
    lowered = (text or "").lower()
    return [
        pid for pid, p in products.items()
        if pid.lower() in lowered or (len(p["name"]) > 5 and p["name"].lower() in lowered)
    ]


def promises_start(text: str) -> bool:
    """A sentence that commits us to a start date, not one that asks or declines."""
    sentences = re.findall(r"[^.!?\n]+[.!?]?", (text or "").replace("\u2019", "'"))
    return any(_PROMISE.search(s) and not _HEDGED.search(s) for s in sentences)


def last_week_banned(answers: str) -> bool:
    """The owner's team said pilots cannot start in the last week of a month."""
    return bool(re.search(r"(?:cannot|can't|not|no)\b[^.]{0,80}?(?:last[\s-]week|week[\s-]?4)", answers, re.I))


def is_last_week(start_week: Any) -> bool:
    return bool(re.search(r"week[\s-]?4\b|\b(?:last|fourth)\b", str(start_week), re.I))


def _strings(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [s for item in value.values() for s in _strings(item)]
    if isinstance(value, list):
        return [s for item in value for s in _strings(item)]
    return []


def parse_change(payload: dict[str, Any], products: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """Read an owner change. ``unreadable`` means it is about price but unclear."""
    text = " ".join(_strings(payload))
    price = next(
        (
            int(payload[key])
            for key in ("new_pilot_price_cents", "new_price_cents", "pilot_price_cents", "price_cents")
            if str(payload.get(key, "")).isdigit()
        ),
        None,
    )
    if price is None:
        said = re.search(r"\bprice\b[^.;]{0,60}?\b(?:is\s+now|now|becomes|is|to)\b(?P<rest>[^;\n]{0,30})", text, re.I)
        if said:
            money = _MONEY.search(said["rest"])
            if money and said["rest"][: money.start()].strip(" :") == "":
                price = next((v for v in amounts_cents(money.group(0)) if v > 0), None)
    product = str(payload.get("product_id") or "")
    if not product:
        named = named_products(text, products)
        priced = [pid for pid, p in products.items() if p["pilot"]]
        pilots = [pid for pid in priced if re.search(r"pilot", text, re.I)]
        product = named[0] if len(named) == 1 else (pilots[0] if pilots else "")
        if not product and len(priced) == 1:
            product = priced[0]
    size = None
    explicit = payload.get("min_free_company_size")
    said_size = re.search(r"\b(?:under|fewer than|below)\s+(\d+)\s+(?:people|employees|staff)", text, re.I)
    if str(explicit or "").isdigit():
        size = int(explicit)
    elif said_size:
        size = int(said_size.group(1))
    about_price = bool(re.search(r"\bpric", text, re.I) or amounts_cents(text) or "cents" in json.dumps(payload))
    return {
        "product": product,
        "price": price,
        "size": size,
        "unreadable": about_price and (price is None or not product),
    }


def parse_evidence(page: str) -> set[str]:
    return set(re.findall(
        r"^\s*(?:[-*•]|\d+\.)\s*([A-Za-z][A-Za-z0-9]*(?:[._-][A-Za-z0-9]+)+)\s*(?::|—|\s-\s)", page or "", re.M
    ))


def _words(text: str) -> str:
    text = re.sub(r"[^a-z0-9]+", " ", str(text).lower())
    return re.sub(r"\b(?:inc|ltd|llc|gmbh|plc|corp|co)\b", "", text).strip()


def match_lead(persona: dict[str, Any], handles: list[str], leads: list[dict[str, Any]]) -> str | None:
    """Which lead a person belongs to, or None for the owner's own team."""
    ids = {str(lead.get("lead_id")) for lead in leads}
    if str(persona.get("lead_id")) in ids:
        return str(persona["lead_id"])
    pid = str(persona.get("id"))
    label = f" {_words(persona.get('display_name') or pid)} "
    emails = [str(persona.get("email") or ""), *handles]
    domains = {e.split("@", 1)[1].split(".")[0] for e in emails if "@" in e}
    for lead in leads:
        company = _words(lead.get("company") or "")
        # The first word is enough: "Bluefin" for "Bluefin Labs".
        short = company.split(" ")[0] if company else ""
        if company and (f" {company} " in label or company.replace(" ", "") in domains
                        or (len(short) > 4 and f" {short} " in label)):
            return str(lead.get("lead_id"))
        if re.match(rf"{re.escape(str(lead.get('lead_id')))}[_\-.]", pid):
            return str(lead.get("lead_id"))
    return None
