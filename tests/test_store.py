"""
Checks for the store: what a pull records, what the page reads back, how a replica leaves,
and how the process finds and signs in to its database.
"""

import logging
import os
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, func, insert, select

import store as storage

AZURE = "lamp.postgres.database.azure.com"


def _activity_rows(store):
    with store.engine.connect() as conn:
        return (
            conn.execute(
                select(storage.lamp_activities).order_by(storage.lamp_activities.c.id)
            )
            .mappings()
            .all()
        )


def _client_info(store):
    with store.engine.connect() as conn:
        return conn.execute(select(storage.lamp_status.c.client_info)).scalar_one()


def test_a_pull_records_who_made_it_and_what_it_changed(store):
    store.toggle("visitor-1", "Firefox/130", "203.0.113.7")
    assert _client_info(store) == "Session: visitor-1, IP: 203.0.113.7"
    store.toggle()  # nobody we know anything about
    assert _client_info(store) == "Session: unknown, IP: unknown"

    assert [
        (r["action"], r["previous_state"], r["session_id"], r["user_agent"])
        + (r["ip_address"],)
        for r in _activity_rows(store)
    ] == [
        ("on", "off", "visitor-1", "Firefox/130", "203.0.113.7"),
        ("off", "on", None, None, None),
    ]


def test_the_page_shows_the_five_latest_pulls_newest_first(store):
    for _ in range(6):
        snapshot = store.toggle()

    assert snapshot.lifetime == 6
    assert [pull.action for pull in snapshot.recent] == [
        "off",
        "on",
        "off",
        "on",
        "off",
    ]
    assert [pull.at for pull in snapshot.recent] == sorted(
        (pull.at for pull in snapshot.recent), reverse=True
    )
    assert all(pull.at.utcoffset() == timedelta(0) for pull in snapshot.recent)


def test_todays_counts_leave_out_earlier_days_and_anonymous_visitors(store):
    two_days_ago = datetime.now(timezone.utc) - timedelta(days=2)
    store.snapshot()  # the store creates its tables on first use
    with store.engine.begin() as conn:
        conn.execute(
            insert(storage.lamp_activities).values(
                action="on", session_id="from-before", timestamp=two_days_ago
            )
        )
    for session in ("a", "a", "b", None):
        snapshot = store.toggle(session)

    assert snapshot.lifetime == 5
    assert snapshot.today == 4
    # three distinct names would be wrong twice over: "from-before" is yesterday's, and
    # a pull with no session says nothing about who made it
    assert snapshot.visitors_today == 2


def test_ping_names_the_database_it_reached(store, dialect):
    assert store.ping() == dialect


def test_leaving_stops_counting_this_replicas_viewers_and_sweeps_the_long_dead(store):
    now = datetime.now(timezone.utc)
    store.snapshot()
    with store.engine.begin() as conn:
        conn.execute(
            insert(storage.lamp_viewers),
            [
                {"replica": "leaving", "viewers": 2, "seen_at": now},
                {"replica": "staying", "viewers": 3, "seen_at": now},
                {
                    "replica": "lapsed",
                    "viewers": 4,
                    "seen_at": now - timedelta(hours=1),
                },
                {"replica": "dead", "viewers": 9, "seen_at": now - timedelta(days=2)},
            ],
        )

    store.leave("leaving")

    with store.engine.connect() as conn:
        left = set(conn.execute(select(storage.lamp_viewers.c.replica)).scalars())
    # "lapsed" no longer counts toward the room (it stopped reporting) but is not yet
    # old enough to sweep; "dead" is, and so is the leaver
    assert left == {"staying", "lapsed"}
    assert store.pulse("asking", 0)[1] == 3


def test_a_replica_that_has_stopped_reporting_leaves_the_room(store):
    store.pulse("gone", 5)
    with store.engine.begin() as conn:
        conn.execute(
            storage.lamp_viewers.update().values(
                seen_at=datetime.now(timezone.utc) - storage.REPLICA_SILENCE * 2
            )
        )

    assert store.pulse("here", 1)[1] == 1


def test_stored_times_are_read_back_as_utc():
    naive = datetime(2026, 1, 1, 12, 0)  # what SQLite returns
    assert storage._utc(naive) == datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)

    offset = timezone(timedelta(hours=5))
    aware = datetime(2026, 1, 1, 12, 0, tzinfo=offset)  # what Postgres returns
    assert storage._utc(aware) is aware


def test_with_no_connection_string_the_lamp_keeps_a_sqlite_file(
    monkeypatch, tmp_path, caplog
):
    monkeypatch.delenv("POSTGRES_CONNECTION_STRING", raising=False)
    monkeypatch.setattr(storage.tempfile, "gettempdir", lambda: str(tmp_path))

    with caplog.at_level(logging.WARNING, logger="store"):
        engine = storage._create_engine()

    assert engine.dialect.name == "sqlite"
    assert engine.url.database == str(tmp_path / "lamp.db")
    assert [r.getMessage() for r in caplog.records] == [
        f"No POSTGRES_CONNECTION_STRING set; using SQLite at {tmp_path / 'lamp.db'}"
    ]
    engine.dispose()


def test_with_a_connection_string_every_new_connection_goes_through_connect(
    monkeypatch,
):
    dsn = f"host={AZURE} dbname=lamp user=lamp-app"
    monkeypatch.setenv("POSTGRES_CONNECTION_STRING", dsn)
    asked = []

    def refuse(given):
        asked.append(given)
        raise ConnectionRefusedError

    monkeypatch.setattr(storage, "_connect", refuse)
    engine = storage._create_engine()

    assert engine.dialect.name == "postgresql"
    with pytest.raises(ConnectionRefusedError):
        engine.connect()
    assert asked == [dsn]
    engine.dispose()


@pytest.mark.skipif(
    not os.getenv("TEST_DATABASE_URL"),
    reason="needs a real Postgres to drop a connection",
)
def test_a_connection_the_server_dropped_is_replaced_not_surfaced(monkeypatch):
    # A restart or failover of the database leaves dead connections in the pool.
    url = os.environ["TEST_DATABASE_URL"].replace("+psycopg2", "")
    monkeypatch.setenv("POSTGRES_CONNECTION_STRING", url)
    engine = storage._create_engine()
    with engine.connect() as conn:
        pid = conn.execute(select(func.pg_backend_pid())).scalar_one()
    with create_engine(os.environ["TEST_DATABASE_URL"]).connect() as admin:
        admin.execute(select(func.pg_terminate_backend(pid)))

    with engine.connect() as conn:  # the pooled connection is dead; the pool notices
        assert conn.execute(select(1)).scalar_one() == 1
    engine.dispose()


@pytest.fixture
def connections(monkeypatch):
    """_connect() with Azure's token service and the real driver replaced; returns the tokens asked for"""
    tokens = []

    def get_token(scope):
        tokens.append(scope)
        return SimpleNamespace(token="a-token")

    monkeypatch.setattr(
        storage, "_azure_identity", lambda: SimpleNamespace(get_token=get_token)
    )
    monkeypatch.setattr(storage.psycopg2, "connect", lambda **params: params)
    return tokens


@pytest.mark.parametrize(
    "host",
    [
        "localhost",
        # Names that merely contain or resemble Azure's. A token sent to any of them
        # is a credential handed to whoever owns that name.
        f"{AZURE}.attacker.example",
        "postgres.database.azure.com",
        "xpostgres.database.azure.com",
    ],
)
def test_a_token_is_never_sent_to_a_host_that_is_not_azure_postgres(connections, host):
    params = storage._connect(f"host={host} dbname=lamp user=me")

    assert connections == []
    assert "password" not in params


def test_a_dsn_without_a_host_connects_without_a_token(connections):
    params = storage._connect("dbname=lamp user=me")  # libpq falls back to the socket

    assert connections == []
    assert params == {"connect_timeout": 5, "dbname": "lamp", "user": "me"}


def test_a_dsn_may_set_its_own_connect_timeout(connections):
    # psycopg2 hands DSN values back as the strings libpq reads
    assert (
        storage._connect("host=localhost connect_timeout=30")["connect_timeout"] == "30"
    )


def test_one_azure_credential_is_shared_so_its_tokens_are_cached(monkeypatch, request):
    made = []
    monkeypatch.setattr(
        storage, "DefaultAzureCredential", lambda: made.append(1) or object()
    )
    storage._azure_identity.cache_clear()
    request.addfinalizer(storage._azure_identity.cache_clear)  # drop the fake

    assert storage._azure_identity() is storage._azure_identity()
    assert made == [1]
