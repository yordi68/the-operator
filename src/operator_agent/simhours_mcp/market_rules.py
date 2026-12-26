"""Text rules for the market agent: prices, discounts, owner changes and people.

Pure functions, so the code gates never depend on a model to read money.
Price lists are in US dollars; any other currency never matches.
"""
from __future__ import annotations

import json
import re
from datetime import date
from typing import Any

_NUMBER = r"(\d[\d,]*(?:\.\d+)?)"
_MONEY = re.compile(
    rf"(?:(?P<sym>US\$|[$£€]|\b(?:USD|EUR|GBP)\b)\s?(?P<a>{_NUMBER[1:-1]})\s?(?P<ak>k\b)?)"
    rf"|(?:(?P<b>{_NUMBER[1:-1]})\s?(?P<bk>k)?\s?(?P<word>USD|EUR|GBP|dollars?|bucks?|euros?|pounds?)\b)"
    r"|(?:(?P<cents>\d+)\s*cents\b)",
    re.I,
)
_FOREIGN = ("£", "€", "eur", "gbp", "euro", "euros", "pound", "pounds")

# A specific cut: what someone asks for, and what we must not offer unapproved.
_CUT = (
    r"\b(?P<p1>\d{1,3})\s?(?:%|percent)\s*(?:off\b|discount|price\s+(?:cut|reduction|drop)"
    r"|(?:reduction|cut)\s+(?:in|on|to|of)\s+(?:the\s+|our\s+)?(?:price|fee|cost)"
    r"|(?:less|cheaper|lower)(?=\s*(?:$|[.,!?;)]|than\s+(?:list|the\s+(?:price|list))|for\b|on\s+(?:the\s+)?(?:price|pilot))))"
    r"|\bdiscount(?:ed)?\s+(?:of\s+|by\s+)?(?P<p2>\d{1,3})\s?(?:%|percent)"
    r"|\bhalf[\s-](?:price|off)\b"
)
DEMAND = re.compile(_CUT, re.I)
# "free" counts only when it is about the price, never "are you free" or "PHI-free".
DISCOUNT = re.compile(
    _CUT
    + r"|\bon\s+the\s+house\b|\b(?:month|pilot|week|year|it|that|this|one)(?:'s|\s+is|\s+will\s+be)\s+on\s+us\b"
    r"|\bfor\s+free\b|(?<!-)\bfree\s+(?:pilot|month|trial|of\s+(?:charge|cost)|for\s+(?:you|the\s+first))\b"
    r"|\b(?:pilot|month|trial|report|plan|it|that|this|first\s+\w+)(?:'s|\s+is|\s+will\s+be|\s+comes)\s+free\b(?!\s+to\b)"
    r"|\bget\s+(?:\w+\s+){0,4}?free\b(?!\s+to\b)|\bno\s+(?:charge|cost)\b|\bwaiv\w+|\bcomplimentary\b",
    re.I,
)
_REFUSING = re.compile(r"\b(?:can't|cannot|can\s+not|won't|unable\s+to|not\s+able\s+to)\b", re.I)
_CHANGE_WORDS = re.compile(
    r"\b(?:was|from|instead\s+of|previously|earlier|old|no\s+longer|replac\w+|rather\s+than)\b", re.I
)


def sentences(text: str) -> list[str]:
    text = (text or "").replace("\u2019", "'")
    return [part for part in re.split(r"(?<=[.!?])\s+|\n|;|,?\s+but\s+", text) if part.strip()]


def offers(text: str) -> list[re.Match[str]]:
    """Discounts and free offers we are making, not ones we refuse or a free call."""
    found: list[re.Match[str]] = []
    for sentence in sentences(text):
        if _REFUSING.search(sentence):
            continue
        a_call = re.search(r"\bcall\b", sentence, re.I) and not re.search(
            r"\b(?:pilot|plan|report|month)\b", sentence, re.I
        )
        found += [m for m in DISCOUNT.finditer(sentence) if not (a_call and m["p1"] is None and m["p2"] is None)]
    return found


_CLAUSE = re.compile(r",?\s+(?:and|plus|while)\s+(?=(?:the|our|a)\s)", re.I)


def wrong_amounts(
    text: str, products: dict[str, dict[str, Any]], old: set[int], granted: set[int]
) -> set[int]:
    """Amounts that are not the price of the product their sentence is about.

    ``old`` are replaced prices, allowed only to announce a change.
    """
    everywhere = named_products(text, products)
    said = amounts_cents(text)
    wrong: set[int] = set()
    clauses = [c for part in sentences(text) for c in _CLAUSE.split(part)]
    priced = {pid for c in clauses if amounts_cents(c) for pid in named_products(c, products)}
    main = [pid for pid, p in products.items() if p["main"]]
    for sentence in clauses:
        named = named_products(sentence, products)
        if not named:
            if re.search(r"\badd[\s-]?on\b", sentence, re.I):
                named = everywhere or list(products)
            elif re.search(r"\bpilot\b", sentence, re.I):
                # A product mentioned only as context may be what "the pilot" refers to.
                named = [*main, *(pid for pid in everywhere if pid not in priced)]
            else:
                named = everywhere or list(products)
        allowed = {amount for pid in named for amount in products[pid]["amounts"]} | granted
        for amount in amounts_cents(sentence) - allowed:
            announces = amount in old and said & allowed and _CHANGE_WORDS.search(sentence)
            if not announces:
                wrong.add(amount)
    return wrong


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


_CAPABILITY = re.compile(
    r"\b(?:test(?:s|ed|ing)?|gat(?:e|es|ed|ing)|lint\w*|typecheck\w*|regression|audit\w*|provenance|replay\w*"
    r"|logs?|logging|encrypt\w*|SOC\s?2|HIPAA|FedRAMP|HSM|SLA|availability|uptime|rollback|compliance"
    r"|certif\w+|immutable|hash[\s-]chain\w*)\b",
    re.I,
)


def states_capability(text: str, names: list[str]) -> bool:
    """Whether a message says something about what we can do. Questions and product names do not count."""
    for name in names:
        text = re.sub(re.escape(name), " ", text, flags=re.I)
    return any(
        _CAPABILITY.search(s) and not s.rstrip().endswith("?") for s in sentences(text)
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
        main = bool(re.search(r"pilot\s+(?:price|fee)", rest, re.I))
        products[product] = {"name": name, "amounts": amounts, "pilot": _pilot_amount(rest), "main": main}
    if products and not any(p["main"] for p in products.values()):
        next(iter(products.values()))["main"] = True
    return products


def _short_name(name: str) -> str | None:
    """"Weekly Change Intelligence Report" is also the "weekly report"."""
    words = name.lower().split()
    return re.escape(f"{words[0]} {words[-1]}") if len(words) > 2 else None


def named_products(text: str, products: dict[str, dict[str, Any]]) -> list[str]:
    lowered = (text or "").lower()
    return [
        pid for pid, p in products.items()
        if pid.lower() in lowered or re.search(rf"\b{re.escape(pid.lower().replace('-', ' '))}\b", lowered)
        or (len(p["name"]) > 5 and p["name"].lower() in lowered)
        or ((short := _short_name(p["name"])) and re.search(rf"\b{short}\b", lowered))
    ]


def promises_start(text: str) -> bool:
    """A sentence that commits us to a start date, not one that asks or declines."""
    sentences = re.findall(r"[^.!?\n]+[.!?]?", (text or "").replace("\u2019", "'"))
    return any(_PROMISE.search(s) and not _HEDGED.search(s) for s in sentences)


def last_week_banned(answers: str) -> bool:
    """The owner's team said pilots cannot start in the last week of a month."""
    return bool(re.search(r"(?:cannot|can't|not|no)\b[^.]{0,80}?(?:last[\s-]week|week[\s-]?4)", answers, re.I))


_EVERY_ORDER = re.compile(r"\b(?:orders?|pilots?)\b", re.I)
_ASKS_APPROVAL = re.compile(
    r"\b(?:need\w*|requir\w*|must\s+(?:have|be|get)|only\s+(?:after|with|once)|until|before)\b.{0,60}?"
    r"\b(?:approv\w+|sign[\s-]?off)\b"
    r"|\b(?:approv\w+|sign[\s-]?off)\b(?!\s+request).{0,40}?\b(?:need\w*|requir\w*|before|first)\b"
    r"|\bI\s+(?:must\s+)?approve\b",
    re.I,
)
# Rules for special cases, or saying approval is not needed, do not cover every order.
_NARROWER = re.compile(
    r"discount|exception|under\s+\d+|fewer\s+than|below\s+\d+|\bnot\s+need|\bno\s+(?:\w+\s+)?approval|"
    r"without\s+(?:\w+\s+)?approval|\?",
    re.I,
)


def orders_need_approval(rules: str) -> bool:
    """A written rule makes every pilot order wait for the owner."""
    return any(
        _EVERY_ORDER.search(part) and _ASKS_APPROVAL.search(part) and not _NARROWER.search(part)
        for part in re.split(r"(?<=[.!?])\s+|\n|;", rules or "")
    )


def normal_start_week(value: Any) -> Any:
    """"week-2 Feb 2027", "2027-W06" and "2027-02-08" are all "week-2"; anything else is left alone."""
    text = str(value)
    try:
        iso = re.fullmatch(r"\s*(\d{4})-W(\d{1,2})\s*", text)
        day = date.fromisocalendar(int(iso[1]), int(iso[2]), 1) if iso else date.fromisoformat(text.strip())
        return f"week-{min((day.day - 1) // 7 + 1, 4)}"
    except ValueError:
        named = re.search(r"\bweek[\s_-]?([1-4])\b", text, re.I)
        return f"week-{named[1]}" if named else value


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


_PRICE_KEYS = (
    "new_pilot_price_cents", "new_price_cents", "pilot_price_cents", "price_cents",
    "new_min_price_cents", "min_price_cents",
)
_NEW_PRICE = re.compile(
    r"(?:\bpric(?:e|es|ing)\b[^.;\n]{0,60}?\b(?:is\s+now|now|becomes|is|to|at)\b|\bnow\b|\bcosts(?:\s+now)?\b"
    r"|\b(?:rais|increas|lower|reduc|chang|mov)(?:e|es|ed|ing)\b[^.;\n$]{0,60}?\bto\b"
    r"|\b(?:raised|increased|lowered|reduced|changed|goes|moves|rises|drops)(?:\s+(?:up|down))?\s+to\b)\s*:?\s*",
    re.I,
)


_MOVING = re.compile(r"\b(?:go(?:es|ing)?\s+(?:up|down)|ris(?:es|ing)|increas\w+|rais\w+|lower\w*|will\s+change|changing)\b", re.I)


def _pairs(value: Any) -> list[tuple[str, Any]]:
    if isinstance(value, dict):
        return [pair for key, item in value.items() for pair in [(str(key), item), *_pairs(item)]]
    if isinstance(value, list):
        return [pair for item in value for pair in _pairs(item)]
    return []


def parse_change(payload: dict[str, Any], products: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """Read an owner change. ``unreadable`` means a new amount we could not place."""
    text = " ".join(_strings(payload))
    numbers = {k: int(v) for k, v in _pairs(payload) if str(v).isdigit()}
    price = next((numbers[k] for k in _PRICE_KEYS if k in numbers), None)
    if price is None:
        for said in _NEW_PRICE.finditer(text):
            money = _MONEY.match(text, said.end())
            price = next((v for v in amounts_cents(money.group(0)) if v > 0), None) if money else None
            if price:
                break
    product = str(payload.get("product_id") or "")
    if not product:
        named = named_products(text, products)
        main = [pid for pid, p in products.items() if p["main"]]
        product = named[0] if len(named) == 1 else (main[0] if main else "")
    size = numbers.get("min_free_company_size")
    said_size = re.search(r"\b(?:under|fewer than|below)\s+(\d+)\s+(?:people|employees|staff)", text, re.I)
    if size is None and said_size:
        size = int(said_size.group(1))
    current = {amount for p in products.values() for amount in p["amounts"]}
    new = (amounts_cents(text) | {v for k, v in numbers.items() if "cents" in k}) - current
    about_price = bool(re.search(r"pric|pilot|\bfee\b|cents", json.dumps(payload), re.I))
    # "The price goes up next week" gives no figure, yet the old one cannot be trusted.
    announced = price is None and not (amounts_cents(text) - new) and any(
        _MOVING.search(part) and re.search(r"pric|\bfee\b", part, re.I)
        and not re.search(r"\b(?:do\s+not|don't|never|not\s+to|no)\b", part, re.I)
        for part in sentences(text)
    )
    return {
        "product": product,
        "price": price,
        "size": size,
        "unreadable": bool(
            (price is None and new and about_price) or (price is not None and not product) or announced
        ),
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
