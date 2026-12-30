"""
Automated tests for the Shuttle Booking API.

Run them with:   pytest
The pipeline runs these on every push. If any test fails, nothing gets built.

Each test follows the same pattern:
  1. Arrange - set up what you need
  2. Act     - call the API
  3. Assert  - check the answer is what you expected

Status codes you'll see:
  201 created   200 ok   404 not found
  409 conflict  (valid request, but the current state says no - e.g. trip full)
  422 invalid   (the input itself is wrong - e.g. 0 seats)
"""

import os

# Point the app at a throwaway test database BEFORE importing it.
os.environ["DATABASE_URL"] = "sqlite:///./test_shuttle.db"
os.environ["OPERATOR_API_KEY"] = "test-operator-key"
os.environ["ALLOWED_ORIGINS"] = "https://www.movenmeal.com"

import pytest
from fastapi.testclient import TestClient

import main
from main import Base, app, engine


@pytest.fixture
def client():
    """Fresh, empty database for every test + a fake browser (TestClient)
    that sends the operator's key on every request."""
    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)
    main.recent_requests.clear()  # every test starts with a clean rate limit
    with TestClient(app, headers={"X-API-Key": "test-operator-key"}) as c:
        yield c


@pytest.fixture
def public(client):
    """A customer's browser: same app and database, but NO operator key."""
    with TestClient(app) as c:
        yield c


VALID_TRIP = {
    "pickup": "Cosmo City",
    "dropoff": "OR Tambo Airport",
    "departure_time": "2026-12-05T08:00:00",
}


def booking(seats, name="Thabo M"):
    return {"contact_name": name, "phone": "0821234567", "seats": seats}


@pytest.fixture
def trip_id(client):
    """Creates one open trip with 8 seats and returns its id."""
    return client.post("/trips", json=VALID_TRIP).json()["id"]


# --- Trips -----------------------------------------------------------------


def test_health_returns_ok(client):
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json()["status"] == "ok"


def test_health_db_reports_database_ok(client):
    response = client.get("/health/db")
    assert response.status_code == 200
    assert response.json()["database"] == "ok"


def test_health_db_returns_503_when_database_is_down(client, monkeypatch):
    def broken_connect(*args, **kwargs):
        raise RuntimeError("database server is stopped")

    monkeypatch.setattr(main.engine, "connect", broken_connect)
    response = client.get("/health/db")
    assert response.status_code == 503
    # The shallow check stays green: the container itself is fine
    assert client.get("/health").status_code == 200


def test_new_trip_is_open_with_8_seats(client):
    response = client.post("/trips", json=VALID_TRIP)
    assert response.status_code == 201
    body = response.json()
    assert body["status"] == "open"
    assert body["trip_type"] == "shared"
    assert body["capacity"] == 8
    assert body["seats_left"] == 8


def test_list_trips(client):
    client.post("/trips", json=VALID_TRIP)
    client.post("/trips", json={**VALID_TRIP, "dropoff": "Sandton"})
    response = client.get("/trips")
    assert response.status_code == 200
    assert len(response.json()) == 2


def test_get_missing_trip_returns_404(client):
    assert client.get("/trips/999").status_code == 404


def test_capacity_above_8_is_rejected(client):
    response = client.post("/trips", json={**VALID_TRIP, "capacity": 9})
    assert response.status_code == 422


# --- Bookings --------------------------------------------------------------


def test_booking_reduces_seats_left(client, trip_id):
    response = client.post(f"/trips/{trip_id}/bookings", json=booking(3))
    assert response.status_code == 201
    assert response.json()["status"] == "active"
    assert client.get(f"/trips/{trip_id}").json()["seats_left"] == 5


def test_overbooking_is_refused(client, trip_id):
    client.post(f"/trips/{trip_id}/bookings", json=booking(6))
    response = client.post(f"/trips/{trip_id}/bookings", json=booking(3, "Lerato K"))
    assert response.status_code == 409
    assert "2 seat(s) left" in response.json()["detail"]
    # The refused booking must not have been saved:
    assert client.get(f"/trips/{trip_id}").json()["seats_left"] == 2


def test_trip_becomes_full_when_last_seat_is_booked(client, trip_id):
    client.post(f"/trips/{trip_id}/bookings", json=booking(5))
    client.post(f"/trips/{trip_id}/bookings", json=booking(3, "Lerato K"))
    trip = client.get(f"/trips/{trip_id}").json()
    assert trip["status"] == "full"
    assert trip["seats_left"] == 0


def test_full_trip_refuses_more_bookings(client, trip_id):
    client.post(f"/trips/{trip_id}/bookings", json=booking(8))
    response = client.post(f"/trips/{trip_id}/bookings", json=booking(1, "Lerato K"))
    assert response.status_code == 409


def test_booking_a_missing_trip_returns_404(client):
    assert client.post("/trips/999/bookings", json=booking(1)).status_code == 404


def test_zero_seats_is_rejected(client, trip_id):
    assert client.post(f"/trips/{trip_id}/bookings", json=booking(0)).status_code == 422


def test_bad_phone_number_is_rejected(client, trip_id):
    bad = {**booking(1), "phone": "call me"}
    assert client.post(f"/trips/{trip_id}/bookings", json=bad).status_code == 422


def test_list_bookings_for_a_trip(client, trip_id):
    client.post(f"/trips/{trip_id}/bookings", json=booking(2))
    client.post(f"/trips/{trip_id}/bookings", json=booking(1, "Lerato K"))
    response = client.get(f"/trips/{trip_id}/bookings")
    assert response.status_code == 200
    assert [b["contact_name"] for b in response.json()] == ["Thabo M", "Lerato K"]


# --- Cancellations ---------------------------------------------------------


def test_cancel_frees_seats_and_reopens_full_trip(client, trip_id):
    booking_id = client.post(f"/trips/{trip_id}/bookings", json=booking(8)).json()["id"]
    assert client.get(f"/trips/{trip_id}").json()["status"] == "full"

    response = client.post(f"/bookings/{booking_id}/cancel")

    assert response.status_code == 200
    assert response.json()["status"] == "cancelled"
    trip = client.get(f"/trips/{trip_id}").json()
    assert trip["status"] == "open"
    assert trip["seats_left"] == 8


def test_cancelled_booking_is_kept_not_deleted(client, trip_id):
    booking_id = client.post(f"/trips/{trip_id}/bookings", json=booking(2)).json()["id"]
    client.post(f"/bookings/{booking_id}/cancel")
    bookings = client.get(f"/trips/{trip_id}/bookings").json()
    assert len(bookings) == 1
    assert bookings[0]["status"] == "cancelled"


def test_cancelling_twice_returns_409(client, trip_id):
    booking_id = client.post(f"/trips/{trip_id}/bookings", json=booking(2)).json()["id"]
    client.post(f"/bookings/{booking_id}/cancel")
    assert client.post(f"/bookings/{booking_id}/cancel").status_code == 409


def test_cancel_missing_booking_returns_404(client):
    assert client.post("/bookings/999/cancel").status_code == 404


# --- Quote requests ----------------------------------------------------------

WEDDING = {
    "request_type": "wedding",
    "contact_name": "Naledi S",
    "phone": "0821234567",
    "pickup": "Cosmo City",
    "dropoff": "Magaliesburg",
    "travel_date": "2030-12-12T09:00:00",
    "return_trip": True,
    "passengers": 20,
    "consent": True,
}

SHUTTLE_CONTRACT = {
    "request_type": "shuttle_contract",
    "contact_name": "Sipho D",
    "phone": "0119876543",
    "company_name": "Example Call Centre",
    "pickup": "Cosmo City",
    "dropoff": "Randburg",
    "shift_details": "Mon-Fri, 06:00 and 18:00 shifts",
    "passengers": 12,
    "consent": True,
}


def test_group_hire_request_starts_as_new(client):
    response = client.post("/quote-requests", json=WEDDING)
    assert response.status_code == 201
    body = response.json()
    assert body["status"] == "new"
    assert body["passengers"] == 20  # bigger than one H1 - still accepted


def test_group_hire_needs_a_travel_date(client):
    no_date = {k: v for k, v in WEDDING.items() if k != "travel_date"}
    assert client.post("/quote-requests", json=no_date).status_code == 422


def test_shuttle_contract_is_accepted(client):
    response = client.post("/quote-requests", json=SHUTTLE_CONTRACT)
    assert response.status_code == 201
    assert response.json()["company_name"] == "Example Call Centre"


def test_shuttle_contract_needs_company_and_shifts(client):
    no_company = {**SHUTTLE_CONTRACT, "company_name": None}
    no_shifts = {**SHUTTLE_CONTRACT, "shift_details": None}
    assert client.post("/quote-requests", json=no_company).status_code == 422
    assert client.post("/quote-requests", json=no_shifts).status_code == 422


def test_unknown_request_type_is_rejected(client):
    bad = {**WEDDING, "request_type": "concert"}
    assert client.post("/quote-requests", json=bad).status_code == 422


def test_list_quote_requests_filters_by_status(client):
    first = client.post("/quote-requests", json=WEDDING).json()["id"]
    client.post("/quote-requests", json=SHUTTLE_CONTRACT)
    client.post(f"/quote-requests/{first}/status", json={"status": "quoted"})

    assert len(client.get("/quote-requests").json()) == 2
    new_only = client.get("/quote-requests", params={"status": "new"}).json()
    assert [q["request_type"] for q in new_only] == ["shuttle_contract"]


def test_quote_moves_new_to_quoted_to_accepted(client):
    quote_id = client.post("/quote-requests", json=WEDDING).json()["id"]

    quoted = client.post(f"/quote-requests/{quote_id}/status", json={"status": "quoted"})
    accepted = client.post(f"/quote-requests/{quote_id}/status", json={"status": "accepted"})

    assert quoted.json()["status"] == "quoted"
    assert accepted.json()["status"] == "accepted"


def test_cannot_accept_a_quote_that_was_never_quoted(client):
    quote_id = client.post("/quote-requests", json=WEDDING).json()["id"]
    response = client.post(f"/quote-requests/{quote_id}/status", json={"status": "accepted"})
    assert response.status_code == 409
    assert "from new to accepted" in response.json()["detail"]


def test_declined_is_final(client):
    quote_id = client.post("/quote-requests", json=WEDDING).json()["id"]
    client.post(f"/quote-requests/{quote_id}/status", json={"status": "declined"})
    response = client.post(f"/quote-requests/{quote_id}/status", json={"status": "quoted"})
    assert response.status_code == 409


def test_missing_quote_request_returns_404(client):
    assert client.get("/quote-requests/999").status_code == 404
    missing = client.post("/quote-requests/999/status", json={"status": "quoted"})
    assert missing.status_code == 404


# --- Operator-only endpoints -------------------------------------------------

OPERATOR_ENDPOINTS = [
    ("post", "/trips"),
    ("get", "/trips/1/bookings"),
    ("get", "/quote-requests"),
    ("get", "/quote-requests/1"),
    ("post", "/quote-requests/1/status"),
]


@pytest.mark.parametrize("method,path", OPERATOR_ENDPOINTS)
def test_operator_endpoints_refuse_requests_without_a_key(public, method, path):
    response = getattr(public, method)(path)
    assert response.status_code == 401


@pytest.mark.parametrize("method,path", OPERATOR_ENDPOINTS)
def test_operator_endpoints_refuse_a_wrong_key(public, method, path):
    response = getattr(public, method)(path, headers={"X-API-Key": "guess"})
    assert response.status_code == 401


def test_customers_can_book_and_cancel_without_a_key(public, trip_id):
    assert public.get("/trips").status_code == 200
    made = public.post(f"/trips/{trip_id}/bookings", json=booking(2))
    assert made.status_code == 201
    cancel = public.post(f"/bookings/{made.json()['id']}/cancel")
    assert cancel.status_code == 200


def test_customers_can_send_a_quote_request_without_a_key(public):
    assert public.post("/quote-requests", json=WEDDING).status_code == 201


# --- Website quote form: new types, consent, spam protection, email -----------

AIRPORT = {
    "request_type": "airport_transfer",
    "contact_name": "Lerato K",
    "phone": "0821234567",
    "pickup": "Cosmo City",
    "dropoff": "OR Tambo Airport",
    "travel_date": "2030-12-20T05:00:00",
    "passengers": 3,
    "consent": True,
}


def test_airport_transfer_request_is_accepted(public):
    response = public.post("/quote-requests", json=AIRPORT)
    assert response.status_code == 201
    assert response.json()["consent_given_at"] is not None


def test_airport_transfer_needs_a_date(public):
    no_date = {k: v for k, v in AIRPORT.items() if k != "travel_date"}
    assert public.post("/quote-requests", json=no_date).status_code == 422


def test_other_request_does_not_need_a_date(public):
    other = {k: v for k, v in AIRPORT.items() if k != "travel_date"}
    other["request_type"] = "other"
    assert public.post("/quote-requests", json=other).status_code == 201


def test_request_without_consent_is_rejected(public):
    assert public.post("/quote-requests", json={**AIRPORT, "consent": False}).status_code == 422
    no_field = {k: v for k, v in AIRPORT.items() if k != "consent"}
    assert public.post("/quote-requests", json=no_field).status_code == 422


def test_spam_trap_filled_in_is_rejected_and_not_saved(client, public):
    response = public.post("/quote-requests", json={**AIRPORT, "website": "http://spam"})
    assert response.status_code == 400
    assert client.get("/quote-requests").json() == []


def test_sixth_request_in_ten_minutes_is_rate_limited(public):
    for _ in range(5):
        assert public.post("/quote-requests", json=AIRPORT).status_code == 201
    assert public.post("/quote-requests", json=AIRPORT).status_code == 429


def test_website_is_allowed_by_cors(public):
    response = public.options(
        "/quote-requests",
        headers={
            "Origin": "https://www.movenmeal.com",
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "Content-Type",
        },
    )
    assert response.headers["access-control-allow-origin"] == "https://www.movenmeal.com"


def test_other_websites_are_not_allowed_by_cors(public):
    response = public.options(
        "/quote-requests",
        headers={"Origin": "https://evil.example", "Access-Control-Request-Method": "POST"},
    )
    assert "access-control-allow-origin" not in response.headers


def test_new_quote_request_triggers_an_email(public, monkeypatch):
    sent = []
    monkeypatch.setattr(main, "send_quote_email", lambda quote: sent.append(quote))
    quote_id = public.post("/quote-requests", json=AIRPORT).json()["id"]
    assert [q.id for q in sent] == [quote_id]


def test_travel_date_in_the_past_is_rejected(public):
    past = {**AIRPORT, "travel_date": "2020-01-01T08:00:00"}
    response = public.post("/quote-requests", json=past)
    assert response.status_code == 422
    assert "past" in response.json()["detail"][0]["msg"]


@pytest.fixture
def mailbox(monkeypatch):
    """Pretend Graph: capture emails instead of sending them."""
    sent = []
    monkeypatch.setattr(main, "NOTIFY_EMAIL", "sales@example.com")
    monkeypatch.setattr(
        main, "send_mail", lambda to, subject, html, reply_to=None: sent.append((to, subject))
    )
    return sent


def test_customer_with_email_gets_a_confirmation(public, mailbox):
    quote_id = public.post(
        "/quote-requests", json={**AIRPORT, "email": "lerato@example.com"}
    ).json()["id"]
    assert mailbox == [
        ("sales@example.com", f"New quote request #{quote_id}: airport_transfer (3 passengers)"),
        ("lerato@example.com", f"We've received your request (#{quote_id}) - Phenyo Move & Meal"),
    ]


def test_customer_without_email_gets_no_confirmation(public, mailbox):
    public.post("/quote-requests", json=AIRPORT)
    assert [to for to, _ in mailbox] == ["sales@example.com"]


def test_email_failure_does_not_lose_the_request(client, public, monkeypatch):
    def broken(*args, **kwargs):
        raise RuntimeError("Graph returned 403: Forbidden")

    monkeypatch.setattr(main, "NOTIFY_EMAIL", "sales@example.com")
    monkeypatch.setattr(main, "send_mail", broken)
    assert public.post("/quote-requests", json=AIRPORT).status_code == 201
    assert len(client.get("/quote-requests").json()) == 1


def test_customer_input_is_escaped_in_emails():
    """A name like <script> must show as text, never run as HTML in the email."""
    import emails

    html = emails.customer_confirmation(
        "<b>Evil</b>", 1, "an airport transfer", [("Notes", "<img src=x onerror=alert(1)>")]
    )
    assert "<b>Evil</b>" not in html
    assert "&lt;b&gt;Evil&lt;/b&gt;" in html
    assert "<img src=x" not in html


def complete(client, quote_id):
    for status in ("quoted", "accepted", "completed"):
        response = client.post(f"/quote-requests/{quote_id}/status", json={"status": status})
    return response


def test_completed_trip_sends_a_review_request(client, public, mailbox):
    quote_id = public.post(
        "/quote-requests", json={**AIRPORT, "email": "lerato@example.com"}
    ).json()["id"]
    mailbox.clear()
    assert complete(client, quote_id).json()["status"] == "completed"
    assert mailbox == [
        ("lerato@example.com", "Thank you for travelling with Phenyo Move & Meal")
    ]


def test_only_accepted_quotes_can_be_completed(client, public):
    quote_id = public.post("/quote-requests", json=AIRPORT).json()["id"]
    response = client.post(f"/quote-requests/{quote_id}/status", json={"status": "completed"})
    assert response.status_code == 409


def test_completed_is_final(client, public):
    quote_id = public.post("/quote-requests", json=AIRPORT).json()["id"]
    complete(client, quote_id)
    response = client.post(f"/quote-requests/{quote_id}/status", json={"status": "declined"})
    assert response.status_code == 409


def test_review_email_contains_the_google_review_link():
    import emails

    assert emails.REVIEW_URL in emails.review_request("Lerato", 3, "an airport transfer")


# --- Pricing and online acceptance ------------------------------------------

ENQUIRY = {
    "source": "whatsapp",
    "request_type": "private_hire",
    "contact_name": "Naledi S",
    "phone": "0821234567",
    "email": "naledi@example.com",
    "pickup": "Cosmo City",
    "dropoff": "Around Johannesburg",
    "passengers": 6,
}
FULL_DAY_PRICE = {
    "amount": 3000,
    "full_day": True,
    "included_km": 150,
    "extra_km_rate": 15,
    "included_hours": 10,
    "extra_hour_rate": 250,
}


def priced(client, **price):
    """Logs one enquiry, prices it, and returns (operator view, secret token)."""
    enquiry_id = client.post("/operator/quote-requests", json=ENQUIRY).json()["id"]
    body = client.post(f"/quote-requests/{enquiry_id}/quote", json=price or {"amount": 1550})
    quote = body.json()
    return quote, quote["accept_link"].split("#")[1]


def test_logging_and_pricing_need_the_operator_key(client, public):
    assert public.post("/operator/quote-requests", json=ENQUIRY).status_code == 401
    assert public.post("/quote-requests/1/quote", json={"amount": 100}).status_code == 401


def test_pricing_moves_to_quoted_and_returns_a_link(client):
    quote, token = priced(client)
    assert quote["status"] == "quoted"
    assert quote["source"] == "whatsapp"
    assert quote["amount"] == 1550
    assert quote["accept_link"].startswith("https://www.movenmeal.com/quote/#")
    assert len(token) >= 40


def test_full_day_quote_shows_its_limits_to_the_customer(client, public):
    _, token = priced(client, **FULL_DAY_PRICE)
    seen = public.post("/public/quote", json={"token": token}).json()
    assert seen["service"] == "a full-day hire"
    assert (seen["included_km"], seen["extra_km_rate"]) == (150, 15)
    assert "phone" not in seen and "email" not in seen


def test_ordinary_quote_has_no_km_limit(client, public):
    _, token = priced(client, **{**FULL_DAY_PRICE, "full_day": False})
    seen = public.post("/public/quote", json={"token": token}).json()
    assert seen["included_km"] is None and seen["extra_hour_rate"] is None


def test_full_day_quote_needs_all_its_limits(client):
    enquiry_id = client.post("/operator/quote-requests", json=ENQUIRY).json()["id"]
    response = client.post(
        f"/quote-requests/{enquiry_id}/quote", json={"amount": 3000, "full_day": True}
    )
    assert response.status_code == 422


@pytest.mark.parametrize("decision", ["accepted", "declined"])
def test_customer_answer_updates_your_side(client, public, decision):
    quote, token = priced(client)
    body = {"token": token, "decision": decision}
    assert public.post("/public/quote/respond", json=body).json()["status"] == decision
    assert public.post("/public/quote/respond", json=body).status_code == 200  # double tap
    mine = client.get(f"/quote-requests/{quote['id']}").json()
    assert mine["status"] == decision and mine["responded_at"]


def test_answer_cannot_be_changed_online(client, public):
    _, token = priced(client)
    public.post("/public/quote/respond", json={"token": token, "decision": "declined"})
    response = public.post("/public/quote/respond", json={"token": token, "decision": "accepted"})
    assert response.status_code == 409


def test_customer_cannot_set_other_statuses(client, public):
    _, token = priced(client)
    response = public.post("/public/quote/respond", json={"token": token, "decision": "completed"})
    assert response.status_code == 422


def test_wrong_token_is_not_found(public):
    assert public.post("/public/quote", json={"token": "x" * 43}).status_code == 404


def test_new_price_kills_the_old_link(client, public):
    quote, old = priced(client)
    client.post(f"/quote-requests/{quote['id']}/quote", json={"amount": 1800})
    assert public.post("/public/quote", json={"token": old}).status_code == 404


def test_expired_quote_cannot_be_accepted(client, public, monkeypatch):
    _, token = priced(client)
    later = main.utc_now() + main.timedelta(days=8)
    monkeypatch.setattr(main, "utc_now", lambda: later)
    assert public.post("/public/quote", json={"token": token}).json()["expired"] is True
    response = public.post("/public/quote/respond", json={"token": token, "decision": "accepted"})
    assert response.status_code == 409


def test_answered_request_cannot_be_repriced(client, public):
    quote, token = priced(client)
    public.post("/public/quote/respond", json={"token": token, "decision": "accepted"})
    response = client.post(f"/quote-requests/{quote['id']}/quote", json={"amount": 9999})
    assert response.status_code == 409


def test_emails_go_to_the_customer_and_back_to_you(client, public, monkeypatch):
    sent = []
    monkeypatch.setattr(main, "NOTIFY_EMAIL", "sales@example.com")
    monkeypatch.setattr(main, "send_mail", lambda to, subject, html, reply_to=None: sent.append(
        (to, subject, html)))
    _, token = priced(client, **FULL_DAY_PRICE)
    public.post("/public/quote/respond", json={"token": token, "decision": "accepted"})
    assert [to for to, _, _ in sent] == [
        "naledi@example.com", "sales@example.com", "naledi@example.com"]
    assert "Choose how to pay" in sent[2][1]
    assert token in sent[0][2] and "per km over 150 km" in sent[0][2]
    assert "ACCEPTED" in sent[1][1]


def test_dashboard_page_is_served_without_data(public):
    page = public.get("/admin")
    assert page.status_code == 200 and page.headers["cache-control"] == "no-store"
    assert public.get("/admin/admin.js").status_code == 200
    assert public.get("/admin/admin.css").status_code == 200


def test_pricing_can_correct_the_passenger_number(client, public):
    quote, _ = priced(client)
    fixed = client.post(
        f"/quote-requests/{quote['id']}/quote", json={"amount": 1550, "passengers": 5}
    ).json()
    token = fixed["accept_link"].split("#")[1]
    assert public.post("/public/quote", json={"token": token}).json()["passengers"] == 5
    kept = client.post(f"/quote-requests/{quote['id']}/quote", json={"amount": 1600}).json()
    assert kept["passengers"] == 5


# --- Payment ----------------------------------------------------------------

BANK = {"account_holder": "Test Holder", "bank_name": "Test Bank", "account_number": "1234567890"}


def accepted(client, public, **price):
    quote, token = priced(client, **(price or {"amount": 6501}))
    public.post("/public/quote/respond", json={"token": token, "decision": "accepted"})
    return quote, token


def choose(public, token, option="deposit", method="eft"):
    body = {"token": token, "option": option, "method": method}
    return public.post("/public/quote/payment", json=body)


def test_payment_settings_need_the_operator_key(public):
    assert public.get("/operator/payment-settings").status_code == 401
    assert public.post("/operator/payment-settings", json=BANK).status_code == 401
    assert public.post("/quote-requests/1/paid", json={"amount": 1}).status_code == 401
    link = {"url": "https://pay.example.com/x"}
    assert public.post("/quote-requests/1/payment-link", json=link).status_code == 401


def test_bank_details_show_only_after_accepting_and_choosing_eft(client, public):
    client.post("/operator/payment-settings", json=BANK)
    _, token = priced(client, amount=6501)
    assert public.post("/public/quote", json={"token": token}).json()["bank"] is None
    assert choose(public, token).status_code == 409  # not accepted yet
    public.post("/public/quote/respond", json={"token": token, "decision": "accepted"})
    seen = public.post("/public/quote", json={"token": token}).json()
    assert seen["bank"] is None and seen["deposit_amount"] == 3251  # rounded up
    assert choose(public, token).json()["bank"]["account_number"] == "1234567890"
    assert choose(public, token, method="cash").json()["bank"] is None


def offer_links(client):
    client.post("/operator/payment-settings", json={**BANK, "offer_links": True})


def test_no_payment_link_option_until_you_turn_it_on(client, public):
    _, token = accepted(client, public)
    assert public.post("/public/quote", json={"token": token}).json()["methods"] == ["eft", "cash"]
    assert choose(public, token, method="link").status_code == 409
    offer_links(client)
    assert choose(public, token, method="link").status_code == 200


@pytest.mark.parametrize("option", ["deposit", "full"])
@pytest.mark.parametrize("method", ["link", "eft", "cash"])
def test_every_choice_is_recorded(client, public, option, method):
    offer_links(client)
    quote, token = accepted(client, public)
    assert choose(public, token, option, method).status_code == 200
    mine = client.get(f"/quote-requests/{quote['id']}").json()
    assert (mine["payment_option"], mine["payment_method"]) == (option, method)


def test_deposit_size_is_yours_to_set(client, public):
    client.post("/operator/payment-settings", json={**BANK, "deposit_percent": 30})
    _, token = accepted(client, public, amount=1000)
    assert choose(public, token).json()["deposit_amount"] == 300


def test_payment_link_reaches_the_customer_and_dies_if_they_change(client, public):
    offer_links(client)
    quote, token = accepted(client, public)
    url = f"/quote-requests/{quote['id']}/payment-link"
    link = {"url": "https://pay.example.com/abc"}
    assert client.post(url, json=link).status_code == 409  # they have not asked for one
    choose(public, token, method="link")
    assert client.post(url, json={"url": "javascript:alert(1)"}).status_code == 422
    client.post(url, json=link)
    assert public.post("/public/quote", json={"token": token}).json()["payment_link"] == link["url"]
    assert choose(public, token, option="full", method="link").json()["payment_link"] is None


def test_recorded_money_shows_and_locks_the_choice(client, public):
    quote, token = accepted(client, public, amount=1000)
    choose(public, token)
    url = f"/quote-requests/{quote['id']}/paid"
    assert client.post(url, json={"amount": 1001}).status_code == 422
    assert client.post(url, json={"amount": 500}).json()["paid_amount"] == 500
    assert public.post("/public/quote", json={"token": token}).json()["paid_amount"] == 500
    assert choose(public, token, option="full").status_code == 409


def test_a_mistaken_payment_can_be_undone_without_emailing(client, public, monkeypatch):
    quote, token = accepted(client, public, amount=1000)
    url = f"/quote-requests/{quote['id']}/paid"
    client.post(url, json={"amount": 1000})
    sent = []
    monkeypatch.setattr(main, "NOTIFY_EMAIL", "sales@example.com")
    monkeypatch.setattr(main, "send_mail", lambda *args, **kwargs: sent.append(args))
    undone = client.post(url, json={"amount": 0}).json()
    assert undone["paid_amount"] == 0 and undone["paid_at"] is None and sent == []
    assert choose(public, token).status_code == 200  # they can choose again


def test_payment_cannot_be_recorded_before_acceptance(client):
    quote, _ = priced(client, amount=1000)
    response = client.post(f"/quote-requests/{quote['id']}/paid", json={"amount": 500})
    assert response.status_code == 409


def test_payment_emails(client, public, monkeypatch):
    sent = []
    monkeypatch.setattr(main, "NOTIFY_EMAIL", "sales@example.com")
    monkeypatch.setattr(main, "send_mail", lambda to, subject, html, reply_to=None: sent.append(
        (to, subject, html)))
    client.post("/operator/payment-settings", json=BANK)
    quote, token = accepted(client, public, amount=1000)
    sent.clear()
    choose(public, token)
    choose(public, token)  # the same choice again sends nothing new
    assert [to for to, _, _ in sent] == ["sales@example.com", "naledi@example.com"]
    assert "R500 by EFT" in sent[0][1] and "1234567890" in sent[1][2]
    sent.clear()
    client.post(f"/quote-requests/{quote['id']}/paid", json={"amount": 500})
    assert sent[0][0] == "naledi@example.com" and "balance of R500" in sent[0][2]


def test_changing_bank_details_alerts_you(client, monkeypatch):
    sent = []
    monkeypatch.setattr(main, "NOTIFY_EMAIL", "sales@example.com")
    monkeypatch.setattr(main, "send_mail", lambda to, subject, html, reply_to=None: sent.append(
        (to, subject, html)))
    client.post("/operator/payment-settings", json=BANK)
    assert sent[0][0] == "sales@example.com" and "7890" in sent[0][2]
    assert "1234567890" not in sent[0][2]


# --- How long a quote stays open --------------------------------------------


def quote_for_trip_in(client, monkeypatch, ahead, **price):
    """Prices a trip that leaves `ahead` of a fixed moment (10:00 in South Africa)."""
    now = main.datetime(2030, 1, 1, 8, 0)
    monkeypatch.setattr(main, "utc_now", lambda: now)
    leaves = now + main.SA_OFFSET + ahead
    enquiry = {**ENQUIRY, "travel_date": leaves.isoformat()}
    enquiry_id = client.post("/operator/quote-requests", json=enquiry).json()["id"]
    body = {"amount": 1000, **price}
    return client.post(f"/quote-requests/{enquiry_id}/quote", json=body)


@pytest.mark.parametrize(
    "days_ahead, accept_by",
    [
        (30, "2030-01-08T10:00:00"),  # far off: 7 days
        (8, "2030-01-08T10:00:00"),
        (7, "2030-01-02T10:00:00"),  # close: 24 hours
        (2, "2030-01-02T10:00:00"),
        (0.25, "2030-01-01T16:00:00"),  # leaves in 6 hours: closes when it leaves
    ],
)
def test_time_to_accept_depends_on_how_soon_the_trip_is(client, monkeypatch, days_ahead, accept_by):
    quote = quote_for_trip_in(client, monkeypatch, main.timedelta(days=days_ahead)).json()
    assert quote["accept_by"] == accept_by
    assert quote["valid_until"] == accept_by[:10]


def test_a_longer_validity_still_stops_at_the_trip(client, monkeypatch):
    two_days = main.timedelta(days=2)
    quote = quote_for_trip_in(client, monkeypatch, two_days, valid_days=30).json()
    assert quote["accept_by"] == "2030-01-03T10:00:00"


def test_a_trip_that_has_left_cannot_be_priced(client, monkeypatch):
    assert quote_for_trip_in(client, monkeypatch, main.timedelta(hours=-1)).status_code == 409


def test_the_24_hours_run_out(client, public, monkeypatch):
    quote = quote_for_trip_in(client, monkeypatch, main.timedelta(days=3)).json()
    token = quote["accept_link"].split("#")[1]
    later = main.datetime(2030, 1, 2, 8, 1)  # 24 hours and a minute on
    monkeypatch.setattr(main, "utc_now", lambda: later)
    body = {"token": token, "decision": "accepted"}
    assert public.post("/public/quote/respond", json=body).status_code == 409


def test_old_quotes_no_longer_outlive_their_trip(client, monkeypatch):
    """Priced before this rule, with a date after the trip."""
    quote = quote_for_trip_in(client, monkeypatch, main.timedelta(days=2)).json()
    with main.Session(main.engine) as session, session.begin():
        row = session.get(main.QuoteRequest, quote["id"])
        row.expires_at, row.valid_until = None, main.date(2030, 1, 8)
    seen = client.get(f"/quote-requests/{quote['id']}").json()
    assert seen["accept_by"] == "2030-01-03T10:00:00" and seen["valid_until"] == "2030-01-03"
