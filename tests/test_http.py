"""
Checks for what a browser, a probe or an attacker sees over HTTP: the headers on the page,
the errors, the room's limit, and what a pull records about the visitor who made it.
"""

import json
import logging
import time

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from opentelemetry.trace import SpanKind
from sqlalchemy import create_engine, select

import main
import store as storage

TOGGLE = "/api/v1/lamp/toggle"
STATUS = "/api/v1/lamp/status"
EVENTS = "/api/v1/lamp/events"


@pytest.mark.parametrize("path", ["/", "/lamp.js", "/style.css"])
def test_the_page_and_its_assets_are_never_cached_and_never_sniffed(client, path):
    response = client.get(path)

    assert response.status_code == 200
    # no-cache means revalidate, so a deploy never pairs old JS with new HTML
    assert response.headers["cache-control"] == "no-cache"
    assert response.headers["content-security-policy"] == "default-src 'self'"
    assert response.headers["x-content-type-options"] == "nosniff"


def test_an_unknown_path_is_a_404_and_not_the_page(client):
    assert client.get("/no-such-file.js").status_code == 404


def test_an_unhandled_error_tells_the_caller_nothing_but_is_logged_in_full(
    client, monkeypatch, caplog
):
    secret = "postgresql://lamp:hunter2@db.internal/lamp"

    def explode(*_):
        raise RuntimeError(f"could not connect to {secret}")

    monkeypatch.setattr(main.store, "toggle", explode)
    # Without this the test client re-raises, as a server would log and carry on
    with TestClient(main.app, raise_server_exceptions=False) as lenient:
        with caplog.at_level(logging.ERROR, logger="main"):
            response = lenient.post(TOGGLE)

    assert response.status_code == 500
    assert response.json() == {"detail": "Internal server error"}
    assert "hunter2" not in response.text
    [record] = [r for r in caplog.records if r.name == "main"]
    assert "POST" in record.getMessage() and TOGGLE in record.getMessage()
    assert secret in "".join(
        str(part) for part in (record.exc_info[1], record.getMessage())
    )


def test_the_room_turns_people_away_when_it_is_full(client, monkeypatch):
    assert (
        client.get(STATUS).status_code == 200
    )  # the lamp has been seen, so only the room can say no
    monkeypatch.setattr(main, "MAX_VIEWERS", 3)
    main.hub.viewers = 3

    # Streamed, so a wrongly admitted visitor fails the status check instead of
    # waiting on a stream that never ends
    with client.stream("GET", EVENTS) as response:
        assert response.status_code == 503
        assert json.loads(response.read()) == {"detail": "The room is full"}


@pytest.mark.parametrize(
    ("seated", "admitted"),
    [
        (main.MAX_VIEWERS - 1, True),
        (main.MAX_VIEWERS, False),
        (main.MAX_VIEWERS + 1, False),
    ],
)
def test_the_room_holds_exactly_max_viewers(monkeypatch, seated, admitted):
    monkeypatch.setattr(main, "hub", main.Hub())
    main.hub.viewers = seated

    if admitted:
        main.room_has_space()
    else:
        with pytest.raises(HTTPException) as refused:
            main.room_has_space()
        assert refused.value.status_code == 503


def test_the_last_seat_in_the_room_is_still_taken(client, monkeypatch):
    assert client.get(STATUS).status_code == 200
    monkeypatch.setattr(main, "MAX_VIEWERS", 3)
    main.hub.viewers = 2

    with client.stream("GET", EVENTS) as response:
        assert response.headers["content-type"].startswith("text/event-stream")
        data = next(line for line in response.iter_lines() if line.startswith("data:"))

    assert json.loads(data.removeprefix("data:"))["is_on"] is False


def test_events_are_refused_while_the_lamp_is_unreachable(client, monkeypatch):
    monkeypatch.setattr(main, "hub", main.Hub())  # a replica with nothing to show yet
    monkeypatch.setattr(
        main, "store", storage.Store(create_engine("sqlite:////nonexistent/lamp.db"))
    )

    with client.stream("GET", EVENTS) as response:
        assert response.status_code == 503
        assert json.loads(response.read()) == {
            "detail": "The lamp is unreachable right now"
        }


def test_a_pull_records_the_visitor_it_came_from(client, store):
    headers = {"X-Session-ID": "visitor-7", "User-Agent": "Lampbrowser/1.0"}

    on = client.post(TOGGLE, headers=headers).json()

    assert on["recent"][0]["action"] == "on"
    with store.engine.connect() as conn:
        [pull] = conn.execute(select(storage.lamp_activities)).mappings().all()
        client_info = conn.execute(
            select(storage.lamp_status.c.client_info)
        ).scalar_one()
    assert (pull["session_id"], pull["user_agent"], pull["action"]) == (
        "visitor-7",
        "Lampbrowser/1.0",
        "on",
    )
    # Starlette's test client reports itself as the host "testclient"
    assert pull["ip_address"] == "testclient"
    assert client_info == "Session: visitor-7, IP: testclient"


def test_a_long_user_agent_is_clipped_but_a_fitting_one_is_not(client, store):
    # The column is unbounded TEXT, so 500 is the app's own limit, not a column size
    for agent in ("u" * 5000, "v" * 499):
        assert client.post(TOGGLE, headers={"User-Agent": agent}).status_code == 200

    with store.engine.connect() as conn:
        stored = (
            conn.execute(
                select(storage.lamp_activities.c.user_agent).order_by(
                    storage.lamp_activities.c.id
                )
            )
            .scalars()
            .all()
        )
    assert stored == ["u" * 500, "v" * 499]


def test_a_pull_that_comes_too_soon_never_asks_the_database(client, monkeypatch):
    asked = []
    real_toggle = main.store.toggle
    monkeypatch.setattr(
        main.store, "toggle", lambda *a: asked.append(a) or real_toggle(*a)
    )
    assert client.post(TOGGLE).status_code == 200
    monkeypatch.setattr(main, "TOGGLE_COOLDOWN_SECONDS", 60)

    refused = client.post(TOGGLE)

    assert (refused.status_code, refused.json()) == (
        429,
        {"detail": "Someone just pulled the cord"},
    )
    assert len(asked) == 1


def test_health_names_the_database_it_reached(client, dialect):
    assert client.get("/health").json() == {"status": "healthy", "database": dialect}


def test_a_probe_is_not_traced_but_a_request_is_traced_down_to_the_database(
    client, spans
):
    assert client.get("/livez").json() == {"status": "alive"}
    assert spans.get_finished_spans() == ()  # probes would be most of the traffic

    client.get("/health")

    finished = spans.get_finished_spans()
    [request] = [s for s in finished if s.kind == SpanKind.SERVER]
    [ping] = [s for s in finished if s.name == "store.ping"]
    assert request.name == "GET /health"
    assert ping.context.trace_id == request.context.trace_id


def test_the_status_route_serves_a_copy_with_the_room_counted_in(client, store):
    store.pulse("another-replica", 4)  # the replica's own loop is what learns of it
    deadline = time.monotonic() + 5
    while main.hub.elsewhere != 4 and time.monotonic() < deadline:
        time.sleep(0.01)

    assert client.get(STATUS).json()["viewers"] == 4
    assert main.hub.snapshot.viewers == 0  # the shared snapshot is not edited in place
