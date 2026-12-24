"""Deterministic clock and synthetic adapter semantics.

Ported from the prototype ``FakeClock``/``FakeService`` tests onto
``DeterministicClock``, ``FakeServices`` and the mail adapter's documented
fault modes (``FAIL_BEFORE_ACCEPT``, ``LOSE_RESPONSE_AFTER_ACCEPT``).
"""
from datetime import UTC, datetime, timedelta

import pytest

from operator_agent.adapters.errors import AdapterUnavailable, AmbiguousEffectError
from operator_agent.adapters.fakes import FakeServices
from operator_agent.contracts import FaultMode, MailMessage
from operator_agent.core.clock import DeterministicClock

START = datetime(2026, 12, 23, 12, tzinfo=UTC)


def test_deterministic_clock_moves_only_when_advanced():
    clock = DeterministicClock(START)

    assert clock.now() == START
    clock.advance(minutes=7)
    assert clock.now() == START + timedelta(minutes=7)
    assert clock.advances == 1
    clock.advance(seconds=30)
    assert clock.now() == START + timedelta(minutes=7, seconds=30)


def mail_message(idempotency_key="mail-1"):
    return MailMessage(
        idempotency_key=idempotency_key,
        contact_id="contact-1",
        to_address="contact-1@market.example",
        subject="Synthetic message",
        body="Synthetic body",
        action_type="reply",
        operation_id=idempotency_key,
        prospect_id="team-1",
        action_id="action-1",
    )


def test_fake_mail_adapter_recovers_success_by_stable_operation_key():
    clock = DeterministicClock(START)
    services = FakeServices(clock)
    mail = services.mail
    first_message = mail_message("mail-1")
    retry_message = mail_message("mail-1")

    first = mail.send(first_message)
    second = mail.send(retry_message)

    assert first.provider_ref
    assert second.duplicate is True
    assert second.provider_ref == first.provider_ref
    assert mail.effect_count == 1
    assert services.effect_counts()["mail"] == 1
    lookup = mail.lookup("mail-1")
    assert lookup is not None
    assert lookup.provider_ref == first.provider_ref
    assert mail.messages["mail-1"]["operation_id"] == "mail-1"
    assert len(mail.messages_to("contact-1")) == 1
    assert mail.method_counts() == {"send": 2, "lookup": 1}


@pytest.mark.parametrize(
    ("mode", "accepted"),
    [
        (FaultMode.FAIL_BEFORE_ACCEPT, False),
        (FaultMode.LOSE_RESPONSE_AFTER_ACCEPT, True),
    ],
)
def test_fake_adapter_exposes_observable_effects_around_acceptance(mode, accepted):
    clock = DeterministicClock(START)
    services = FakeServices(clock)
    mail = services.mail
    message = mail_message("mail-fault")
    mail.program_fault("send", mode, count=1)

    expected_error = AdapterUnavailable if not accepted else AmbiguousEffectError
    with pytest.raises(expected_error) as error:
        mail.send(message)

    if isinstance(error.value, AmbiguousEffectError):
        assert error.value.provider_ref
        assert mail.lookup(message.idempotency_key).provider_ref == error.value.provider_ref
    else:
        assert mail.lookup(message.idempotency_key) is None
    assert mail.method_counts()["send"] == 1
    assert mail.effect_count == (1 if accepted else 0)
    assert services.effect_counts()["mail"] == int(accepted)
