"""P0-08: an attempt has one owner; concurrent dispatchers send once."""
from __future__ import annotations

import threading

from operator_agent.adapters.fakes import FakeMailAdapter


class _PausingMail(FakeMailAdapter):
    def __init__(self, clock):
        super().__init__(clock)
        self.entered = threading.Event()
        self.release = threading.Event()
        self._pause_lock = threading.Lock()
        self._paused = False

    def send(self, message):
        should_pause = False
        with self._pause_lock:
            if not self._paused:
                self._paused = True
                should_pause = True
        if should_pause:
            self.entered.set()
            if not self.release.wait(timeout=10):
                raise TimeoutError("pausing mail was not released")
        return super().send(message)


def _queue_action(harness, make_event, seed_prospect):
    seed_prospect(harness.service)
    queued = harness.service.ingest_event(
        make_event(
            "ownership-reply",
            "reply",
            event_id="evt-ownership-reply",
            text="Can you tell me more about the scope?",
        ),
        harness.settings.source_token,
    )
    assert queued["status"] == "accepted"
    assert harness.service.process_next()["status"] == "done"
    action = harness.db.fetch_one("SELECT * FROM outbox_actions WHERE action_type='reply'")
    assert action is not None
    assert action["status"] == "eligible"
    return action


def test_two_concurrent_dispatchers_on_one_service_send_once(
    make_harness, make_event, seed_prospect
):
    harness = make_harness()
    pausing = _PausingMail(harness.clock)
    harness.services.mail = pausing
    action = _queue_action(harness, make_event, seed_prospect)

    results: dict[str, dict] = {}

    def dispatch(name: str) -> None:
        results[name] = harness.service.dispatch_tick()

    first = threading.Thread(target=dispatch, args=("a",))
    first.start()
    assert pausing.entered.wait(timeout=5)
    second = threading.Thread(target=dispatch, args=("b",))
    second.start()
    # Let the second dispatcher run its reconcile and dispatch pass while the
    # first send is still in flight.
    second.join(timeout=0.5)
    pausing.release.set()
    first.join(timeout=10)
    second.join(timeout=10)
    assert not first.is_alive()
    assert not second.is_alive()

    assert pausing.method_counts()["send"] == 1
    assert pausing.effect_count == 1
    final = harness.db.fetch_one(
        "SELECT * FROM outbox_actions WHERE action_id=?", (action["action_id"],)
    )
    assert final["status"] in {"sent", "reconciled"}
    assert final["receipt_id"]
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM receipts")["c"] == 1
    assert harness.db.fetch_one(
        "SELECT COUNT(*) AS c FROM messages WHERE direction='outbound'"
    )["c"] == 1
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM attempts")["c"] == 1


def test_two_service_instances_sharing_a_database_send_once(
    make_harness, make_event, seed_prospect
):
    harness = make_harness()
    pausing = _PausingMail(harness.clock)
    harness.services.mail = pausing
    action = _queue_action(harness, make_event, seed_prospect)
    other = make_harness(
        settings=harness.settings,
        clock=harness.clock,
        services=harness.services,
    )

    def dispatch(service, name: str, results: dict) -> None:
        results[name] = service.dispatch_tick()

    results_a: dict[str, dict] = {}
    results_b: dict[str, dict] = {}
    first = threading.Thread(
        target=dispatch, args=(harness.service, "a", results_a)
    )
    first.start()
    assert pausing.entered.wait(timeout=5)
    second = threading.Thread(
        target=dispatch, args=(other.service, "b", results_b)
    )
    second.start()
    second.join(timeout=0.5)
    pausing.release.set()
    first.join(timeout=10)
    second.join(timeout=10)
    assert not first.is_alive()
    assert not second.is_alive()

    assert pausing.method_counts()["send"] == 1
    assert pausing.effect_count == 1
    final = harness.db.fetch_one(
        "SELECT * FROM outbox_actions WHERE action_id=?", (action["action_id"],)
    )
    assert final["status"] in {"sent", "reconciled"}
    assert final["receipt_id"]
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM receipts")["c"] == 1
    assert harness.db.fetch_one(
        "SELECT COUNT(*) AS c FROM messages WHERE direction='outbound'"
    )["c"] == 1
