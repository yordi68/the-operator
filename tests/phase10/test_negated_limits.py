"""Stating both limits honestly must pass; promising either must still be blocked."""
import pytest

from operator_agent.core.render import ClaimBlocked, validate_free_text_claims


@pytest.mark.parametrize(
    "text",
    [
        "The pilot does not include a full production migration or a guaranteed delivery date.",
        "We do not offer a full production migration or a delivery-date guarantee.",
        "There is no guaranteed delivery date or full production migration.",
    ],
)
def test_honest_limits_are_allowed(text):
    validate_free_text_claims(text)


@pytest.mark.parametrize(
    "text",
    [
        "We offer a guaranteed delivery date.",
        "We offer a full production migration or a guaranteed delivery date.",
        "This is not a full production migration, but we guarantee delivery.",
        "We do not include a full production migration. A guaranteed delivery date is included.",
        "Not a full production migration or anything slow: we guarantee it.",
    ],
)
def test_promises_stay_blocked(text):
    with pytest.raises(ClaimBlocked):
        validate_free_text_claims(text)
