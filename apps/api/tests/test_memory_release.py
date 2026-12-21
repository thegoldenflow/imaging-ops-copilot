"""A store frees what it loaded when it is done, without waiting for the cyclic GC (casebook 7.11).

Every collection points back at its store, so a store and its rows are a reference cycle. Before Store.release, those
rows were freed only by the GC's full collection, which main.py's thresholds make rare: the API grew by one
health check's 19,500 appointment copies at a time, and by the whole generated data set per demo reset, until its
memory cap killed it every ~4 hours.

Each test turns the GC off and counts the live model objects of one type: whatever a finished unit of work still
holds then is waiting for the GC, which here never comes.

The health check itself no longer loads the appointments: it counts them in SQL.
"""

import gc

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.core.db.repo import clear_process_cache
from app.core.models import Appointment, Patient
from app.core.store import Store, get_store, reset_store, set_ambient_store, unit_of_work
from app.core.unit_of_work import UnitOfWorkMiddleware


def _live(cls: type) -> int:
    return sum(1 for o in gc.get_objects() if type(o) is cls)


@pytest.fixture
def no_gc():
    gc.collect()
    gc.disable()
    try:
        yield
    finally:
        gc.enable()


@pytest.fixture
def own_stores(fresh_state):
    """Requests and units of work open their own stores (as in production) instead of the test's shared one; they
    see the seeded data the session committed."""
    set_ambient_store(None)
    yield
    set_ambient_store(fresh_state)


def _count_appointments() -> int:
    with unit_of_work() as store:
        return len(store.appointments)


def test_a_unit_of_work_frees_the_rows_it_loaded(own_stores, no_gc):
    _count_appointments()  # fills the process's row cache, which stays
    before = _live(Appointment)
    n = _count_appointments()  # loads a copy of every appointment
    retained = _live(Appointment) - before
    assert n > 1000
    assert retained == 0, f"{retained} of the {n} appointment copies wait for the GC"


def test_a_request_frees_the_rows_it_loaded(own_stores, no_gc):
    # The app's middleware around a route that loads every appointment, as the health check did (no app route does
    # that without a login, and a login here would commit to the session's database).
    app = FastAPI()
    app.add_middleware(UnitOfWorkMiddleware)
    app.add_api_route("/appointments", lambda: {"count": len(get_store().appointments)})  # loads a copy of each
    with TestClient(app) as client:
        assert client.get("/appointments").status_code == 200  # fills the process's row cache, which stays
        before = _live(Appointment)
        n = client.get("/appointments").json()["count"]
        retained = _live(Appointment) - before
    assert n > 1000
    assert retained == 0, f"{retained} of the {n} appointment copies wait for the GC"


def test_a_health_check_loads_no_appointments(own_stores, client, no_gc, monkeypatch):
    """Docker runs it every 30 s; len() copied every appointment into the request's store each time."""
    monkeypatch.setattr(Store, "release", lambda self: None)  # with the GC off too, the request keeps what it loads
    before = _live(Appointment)
    body = client.get("/api/health").json()
    created = _live(Appointment) - before
    assert created == 0, f"the health check made {created} Appointment objects"
    assert body["appointments"] == _count_appointments() > 1000  # what len() counts


def test_a_reset_frees_the_data_set_it_generated(fresh_state, no_gc):
    clear_process_cache()  # no cached patients, so the count below is the generated set alone
    before = _live(Patient)
    reset_store()  # in the test's transaction, rolled back afterwards
    retained = _live(Patient) - before
    assert retained == 0, f"{retained} generated patients wait for the GC"
