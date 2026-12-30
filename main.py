"""
Shuttle Booking API
-------------------
Bookings and quote requests for Phenyo Move 'n Meal.

The idea in one paragraph:
  You (the operator) create a TRIP: a journey the H1 could make, with 8
  passenger seats. Customers make BOOKINGS on that trip: one person books
  1 to 8 seats. When every seat is taken the trip becomes "full" - that is
  your signal to run it. Cancelling is free: the booking is marked
  "cancelled" (never deleted) and its seats become available again.

  Shuttle contracts (staff transport) and group hire (tourism, weddings,
  funerals, parties) need a price first, so customers send a QUOTE REQUEST.
  You price it yourself and move it through: new -> quoted -> accepted/declined.
  Sending a price creates a secret link where the customer can accept or decline.

Endpoints (* = operator only, needs the X-API-Key header):
  GET  /health                      "Am I alive?" + which version is running
* POST /trips                       operator creates a shared trip
  GET  /trips                       list trips, with seats left
  GET  /trips/{id}                  one trip
  POST /trips/{id}/bookings         customer books seats (no overbooking)
* GET  /trips/{id}/bookings         operator sees who booked
  POST /bookings/{id}/cancel        free cancellation
  POST /quote-requests              customer asks for a quote
* GET  /quote-requests              operator sees requests (?status=new)
* GET  /quote-requests/{id}         one request
* POST /quote-requests/{id}/status  operator moves a request to its next status
* POST /quote-requests/{id}/quote   operator sets the price and gets the accept link
* POST /operator/quote-requests     operator logs a WhatsApp / phone / email enquiry
  POST /public/quote                customer views a quote (needs the link's token)
  POST /public/quote/respond        customer accepts or declines it
  POST /public/quote/payment        customer picks deposit or full, and link, EFT or cash
* POST /quote-requests/{id}/payment-link  operator adds the link a customer asked for
* POST /quote-requests/{id}/paid    operator records money received
* GET  /operator/payment-settings   banking details and deposit size
* POST /operator/payment-settings   change them (you are emailed when they change)
  GET  /admin                       operator's dashboard (asks for the key)

Where the data lives:
  DATABASE_URL environment variable. Not set -> local SQLite file shuttle.db.
  Set (docker-compose / Azure) -> PostgreSQL. Same image everywhere (12-factor).
"""

import enum
import json
import logging
import math
import os
import secrets
import time
import urllib.error
import urllib.request
from collections import defaultdict, deque
from datetime import UTC, date, datetime, timedelta, timezone
from pathlib import Path
from typing import Literal

from fastapi import BackgroundTasks, Depends, FastAPI, HTTPException, Request, Security
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.security import APIKeyHeader
from pydantic import BaseModel, Field, model_validator
from sqlalchemy import (
    Date,
    DateTime,
    Enum,
    ForeignKey,
    Integer,
    String,
    create_engine,
    event,
    func,
    select,
    text,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column

import emails

# ---------------------------------------------------------------------------
# 1. Configuration - from environment variables, with safe defaults
# ---------------------------------------------------------------------------
DATABASE_URL = os.getenv("DATABASE_URL", "sqlite:///./shuttle.db")
APP_VERSION = os.getenv("APP_VERSION", "dev")

# The operator's key. Not set = every operator endpoint is locked ("fail closed").
OPERATOR_API_KEY = os.getenv("OPERATOR_API_KEY", "")

# Websites allowed to call this API from a browser (comma-separated), e.g.
# "https://www.movenmeal.com,https://movenmeal.com". Empty = none.
ALLOWED_ORIGINS = [o.strip() for o in os.getenv("ALLOWED_ORIGINS", "").split(",") if o.strip()]

# Where new quote requests are emailed (a Microsoft 365 mailbox). Empty = no email.
NOTIFY_EMAIL = os.getenv("NOTIFY_EMAIL", "")

# The page on the website where a customer accepts or declines a quote. The secret
# token goes after "#", so it is never sent to (or logged by) the web server.
QUOTE_PAGE_URL = os.getenv("QUOTE_PAGE_URL", "https://www.movenmeal.com/quote/")

# South Africa is UTC+2 all year (no daylight saving), so a fixed offset is enough.
SA_TIME = timezone(timedelta(hours=2), "SAST")

# Our own log lines ("email sent", "could not email") go to the container's
# console, where Log stream and Log Analytics pick them up.
log = logging.getLogger("shuttle")
log.setLevel(logging.INFO)
if not log.handlers:
    _handler = logging.StreamHandler()
    _handler.setFormatter(logging.Formatter("%(levelname)s: %(message)s"))
    log.addHandler(_handler)

# Monitoring. In Azure, Terraform sets APPLICATIONINSIGHTS_CONNECTION_STRING, and
# then every request (URL, status code, how long it took), every crash, every call
# to the database and Microsoft Graph, and our own "shuttle" log lines go to
# Application Insights. On your laptop and in the tests it isn't set: nothing is sent.
if os.getenv("APPLICATIONINSIGHTS_CONNECTION_STRING"):
    from azure.monitor.opentelemetry import configure_azure_monitor

    configure_azure_monitor(logger_name="shuttle")

# The H1 has 9 seats; one is the driver's. This is a business rule, so it
# lives in ONE named place instead of the number 8 scattered through the code.
H1_PASSENGER_SEATS = 8

# How to log in to the database:
#   "password" (default): the username/password inside DATABASE_URL, used on
#                         your laptop, in Docker, and in tests
#   "entra"   (Azure):    no password; get a short-lived Entra token instead
DATABASE_AUTH = os.getenv("DATABASE_AUTH", "password")
ENTRA_DB_SCOPE = "https://ossrdbms-aad.database.windows.net/.default"

engine = create_engine(DATABASE_URL, pool_pre_ping=True, pool_recycle=1800)

if DATABASE_AUTH == "entra":
    from azure.identity import DefaultAzureCredential

    credential = DefaultAzureCredential()

    # Runs every time SQLAlchemy opens a NEW connection to the database:
    # fetch a fresh token and hand it over as the password.
    @event.listens_for(engine, "do_connect")
    def provide_entra_token(dialect, conn_rec, cargs, cparams):
        cparams["password"] = credential.get_token(ENTRA_DB_SCOPE).token


# ---------------------------------------------------------------------------
# 2. Allowed values ("enums")
#    An Enum is a fixed list of allowed values. The database and the API both
#    refuse anything else, so a typo like "ful" can never be saved.
# ---------------------------------------------------------------------------
class TripType(str, enum.Enum):
    shared = "shared"    # seats filled by different customers; runs when full
    private = "private"  # one customer hires the whole bus (comes from a quote later)


class TripStatus(str, enum.Enum):
    open = "open"            # still has seats
    full = "full"            # every seat booked -> run the trip
    cancelled = "cancelled"  # you decided not to run it


class BookingStatus(str, enum.Enum):
    active = "active"
    cancelled = "cancelled"


class RequestType(str, enum.Enum):
    shuttle_contract = "shuttle_contract"  # staff transport, recurring shifts
    tourism = "tourism"
    wedding = "wedding"
    funeral = "funeral"
    party = "party"
    airport_transfer = "airport_transfer"  # OR Tambo / Lanseria
    private_hire = "private_hire"
    other = "other"


# These need a date. A shuttle contract has shifts instead; "other" is open-ended.
DATED_REQUEST_TYPES = {
    RequestType.tourism,
    RequestType.wedding,
    RequestType.funeral,
    RequestType.party,
    RequestType.airport_transfer,
    RequestType.private_hire,
}


class EnquirySource(str, enum.Enum):
    website = "website"
    whatsapp = "whatsapp"
    phone = "phone"
    email = "email"


class QuoteStatus(str, enum.Enum):
    new = "new"            # just arrived, nobody has looked at it
    quoted = "quoted"      # you sent the customer a price
    accepted = "accepted"  # customer said yes
    declined = "declined"  # customer said no, or you can't do it
    completed = "completed"  # the trip happened - customer is asked for a review


# Which status changes are allowed. Anything not listed is refused with 409.
# This is a small "state machine": it stops mistakes like accepting a request
# that was never quoted, or re-opening one that was already declined.
QUOTE_TRANSITIONS: dict[QuoteStatus, set[QuoteStatus]] = {
    QuoteStatus.new: {QuoteStatus.quoted, QuoteStatus.declined},
    QuoteStatus.quoted: {QuoteStatus.accepted, QuoteStatus.declined},
    QuoteStatus.accepted: {QuoteStatus.completed, QuoteStatus.declined},
    QuoteStatus.declined: set(),  # final
    QuoteStatus.completed: set(),  # final
}


# ---------------------------------------------------------------------------
# 3. Database tables
# ---------------------------------------------------------------------------
class Base(DeclarativeBase):
    pass


class Trip(Base):
    """One journey the H1 could make."""

    __tablename__ = "trips"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    pickup: Mapped[str] = mapped_column(String(100))
    dropoff: Mapped[str] = mapped_column(String(100))
    departure_time: Mapped[datetime] = mapped_column(DateTime)
    trip_type: Mapped[TripType] = mapped_column(Enum(TripType), default=TripType.shared)
    capacity: Mapped[int] = mapped_column(Integer, default=H1_PASSENGER_SEATS)
    status: Mapped[TripStatus] = mapped_column(Enum(TripStatus), default=TripStatus.open)


class Booking(Base):
    """One person reserving seats on one trip."""

    __tablename__ = "bookings"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    # FOREIGN KEY: every booking must point at a trip that exists.
    # The database itself enforces this, not just our Python code.
    trip_id: Mapped[int] = mapped_column(ForeignKey("trips.id"), index=True)
    contact_name: Mapped[str] = mapped_column(String(100))
    phone: Mapped[str] = mapped_column(String(20))
    email: Mapped[str | None] = mapped_column(String(254), nullable=True)
    seats: Mapped[int] = mapped_column(Integer)
    status: Mapped[BookingStatus] = mapped_column(
        Enum(BookingStatus), default=BookingStatus.active
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=lambda: datetime.now(UTC).replace(tzinfo=None)
    )


class QuoteRequest(Base):
    """A customer asking for a price: a shuttle contract or a group hire."""

    __tablename__ = "quote_requests"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    request_type: Mapped[RequestType] = mapped_column(Enum(RequestType))
    contact_name: Mapped[str] = mapped_column(String(100))
    phone: Mapped[str] = mapped_column(String(20))
    email: Mapped[str | None] = mapped_column(String(254), nullable=True)
    company_name: Mapped[str | None] = mapped_column(String(150), nullable=True)
    pickup: Mapped[str] = mapped_column(String(100))
    dropoff: Mapped[str] = mapped_column(String(100))
    # Group hire: the date of the event. Shuttle contract: not used.
    travel_date: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    return_trip: Mapped[bool] = mapped_column(default=False)
    # Shuttle contract: e.g. "Mon-Fri, 06:00 and 18:00 shifts". Group hire: not used.
    shift_details: Mapped[str | None] = mapped_column(String(300), nullable=True)
    # Any group size is accepted - a 20-person wedding is a lead, not an error.
    passengers: Mapped[int] = mapped_column(Integer)
    notes: Mapped[str | None] = mapped_column(String(1000), nullable=True)
    status: Mapped[QuoteStatus] = mapped_column(Enum(QuoteStatus), default=QuoteStatus.new)
    # POPIA: when the customer agreed to us storing their details. Empty for
    # requests made before the consent checkbox existed.
    consent_given_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=lambda: datetime.now(UTC).replace(tzinfo=None)
    )

    # Where the enquiry came from (see EnquirySource).
    source: Mapped[str] = mapped_column(String(20), default="website", server_default="website")
    # The price you sent, in whole rands. Empty until quoted.
    amount: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Full-day hire only: what the price includes, and what going over costs.
    full_day: Mapped[bool] = mapped_column(default=False, server_default=text("false"))
    included_km: Mapped[int | None] = mapped_column(Integer, nullable=True)
    extra_km_rate: Mapped[int | None] = mapped_column(Integer, nullable=True)
    included_hours: Mapped[int | None] = mapped_column(Integer, nullable=True)
    extra_hour_rate: Mapped[int | None] = mapped_column(Integer, nullable=True)
    quote_note: Mapped[str | None] = mapped_column(String(1000), nullable=True)
    valid_until: Mapped[date | None] = mapped_column(Date, nullable=True)
    # The secret in the customer's accept link. A new one is made for every new
    # price, so an old link can never accept a price you have since changed.
    public_token: Mapped[str | None] = mapped_column(
        String(64), nullable=True, unique=True, index=True
    )
    quoted_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    responded_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # How an accepted customer chose to pay, and what has actually arrived.
    payment_option: Mapped[str | None] = mapped_column(String(10), nullable=True)
    payment_method: Mapped[str | None] = mapped_column(String(10), nullable=True)
    payment_link: Mapped[str | None] = mapped_column(String(500), nullable=True)
    paid_amount: Mapped[int | None] = mapped_column(Integer, nullable=True)
    paid_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # The exact moment the price lapses (UTC). valid_until keeps just the day.
    expires_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    @property
    def paid(self) -> int:
        return self.paid_amount or 0


class PaymentSettings(Base):
    """One row: where EFT customers pay, and how big a deposit is. Kept in the
    database, not in the code, so banking details never reach the repository."""

    __tablename__ = "payment_settings"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    account_holder: Mapped[str] = mapped_column(String(100))
    bank_name: Mapped[str] = mapped_column(String(50))
    account_number: Mapped[str] = mapped_column(String(30))
    branch_code: Mapped[str | None] = mapped_column(String(10), nullable=True)
    deposit_percent: Mapped[int] = mapped_column(Integer, default=50)
    # Off until you have a payment provider: customers never see an option you cannot honour.
    offer_links: Mapped[bool] = mapped_column(default=False, server_default=text("false"))


# ---------------------------------------------------------------------------
# 4. Request/response shapes (JSON). Pydantic rejects bad input with HTTP 422
#    before our code even runs.
# ---------------------------------------------------------------------------
class TripIn(BaseModel):
    pickup: str = Field(min_length=1, max_length=100, examples=["Cosmo City"])
    dropoff: str = Field(min_length=1, max_length=100, examples=["OR Tambo Airport"])
    departure_time: datetime = Field(examples=["2026-12-05T08:00:00"])
    capacity: int = Field(default=H1_PASSENGER_SEATS, ge=1, le=H1_PASSENGER_SEATS)


class TripOut(BaseModel):
    id: int
    pickup: str
    dropoff: str
    departure_time: datetime
    trip_type: TripType
    capacity: int
    status: TripStatus
    seats_left: int  # calculated, not stored - see seats_booked() below


class BookingIn(BaseModel):
    contact_name: str = Field(min_length=1, max_length=100, examples=["Thabo M"])
    # Digits, optionally starting with +. 10 to 15 characters covers 0821234567
    # and +27821234567.
    phone: str = Field(pattern=r"^\+?[0-9]{10,14}$", examples=["0821234567"])
    email: str | None = Field(
        default=None, max_length=254, pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$"
    )
    seats: int = Field(ge=1, le=H1_PASSENGER_SEATS, examples=[3])


class BookingOut(BaseModel):
    id: int
    trip_id: int
    contact_name: str
    phone: str
    email: str | None
    seats: int
    status: BookingStatus
    created_at: datetime


class QuoteRequestFields(BaseModel):
    """The fields a quote request has, shared by what comes in and what goes out."""

    request_type: RequestType = Field(examples=["wedding"])
    contact_name: str = Field(min_length=1, max_length=100, examples=["Naledi S"])
    phone: str = Field(pattern=r"^\+?[0-9]{10,14}$", examples=["0821234567"])
    email: str | None = Field(
        default=None, max_length=254, pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$"
    )
    company_name: str | None = Field(default=None, max_length=150)
    pickup: str = Field(min_length=1, max_length=100, examples=["Cosmo City"])
    dropoff: str = Field(min_length=1, max_length=100, examples=["Magaliesburg"])
    travel_date: datetime | None = Field(default=None, examples=["2026-12-12T09:00:00"])
    return_trip: bool = False
    shift_details: str | None = Field(default=None, max_length=300)
    passengers: int = Field(ge=1, le=500, examples=[20])
    notes: str | None = Field(default=None, max_length=1000)


class QuoteRequestIn(QuoteRequestFields):
    """What a customer sends. Only NEW requests are checked against these rules,
    so changing a rule later never makes old rows unreadable."""

    # POPIA: the customer must tick "I agree" before we store their details.
    consent: bool = Field(examples=[True])
    # Spam trap: a field hidden on the website. People never see it, so they
    # leave it empty; simple bots fill in every field they find.
    website: str = Field(default="", max_length=200)

    @model_validator(mode="after")
    def check_details_for_request_type(self):
        """Rules that depend on more than one field (so Field() can't do them)."""
        if not self.consent:
            raise ValueError("consent is required to process your request")
        if self.request_type == RequestType.shuttle_contract:
            if not self.company_name:
                raise ValueError("company_name is required for a shuttle contract")
            if not self.shift_details:
                raise ValueError("shift_details is required for a shuttle contract")
        elif self.request_type in DATED_REQUEST_TYPES and self.travel_date is None:
            raise ValueError("travel_date is required for this type of trip")
        if self.travel_date and self.travel_date.date() < datetime.now(SA_TIME).date():
            raise ValueError("travel_date cannot be in the past")
        return self


class QuoteRequestOut(QuoteRequestFields):
    id: int
    status: QuoteStatus
    created_at: datetime
    consent_given_at: datetime | None


class QuoteStatusIn(BaseModel):
    status: QuoteStatus


class OperatorQuoteOut(QuoteRequestOut):
    """What YOU see: the request plus the price and the customer's accept link."""

    source: EnquirySource
    amount: int | None
    full_day: bool
    included_km: int | None
    extra_km_rate: int | None
    included_hours: int | None
    extra_hour_rate: int | None
    quote_note: str | None
    valid_until: date | None
    quoted_at: datetime | None
    responded_at: datetime | None
    payment_option: str | None
    payment_method: str | None
    payment_link: str | None
    paid_amount: int | None
    paid_at: datetime | None
    accept_link: str | None = None
    deposit_amount: int | None = None
    accept_by: datetime | None = None  # South African time


class OperatorEnquiryIn(QuoteRequestFields):
    """An enquiry you type in yourself. No consent box or past-date rule: you are
    recording a conversation that already happened."""

    source: EnquirySource = EnquirySource.whatsapp


class PriceIn(BaseModel):
    amount: int = Field(gt=0, le=10_000_000, examples=[3000])
    full_day: bool = False
    included_km: int | None = Field(default=None, gt=0, le=5000)
    extra_km_rate: int | None = Field(default=None, ge=0, le=1000)
    included_hours: int | None = Field(default=None, gt=0, le=24)
    extra_hour_rate: int | None = Field(default=None, ge=0, le=10_000)
    quote_note: str | None = Field(default=None, max_length=1000)
    # Leave empty for the automatic rule in quote_window().
    valid_days: int | None = Field(default=None, ge=1, le=90)
    email_customer: bool = True
    passengers: int | None = Field(default=None, ge=1, le=500)  # to correct a wrong number

    @model_validator(mode="after")
    def check_full_day_terms(self):
        terms = (self.included_km, self.extra_km_rate, self.included_hours, self.extra_hour_rate)
        if self.full_day and any(value is None for value in terms):
            raise ValueError(
                "a full-day quote needs included_km, extra_km_rate, "
                "included_hours and extra_hour_rate"
            )
        return self


class TokenIn(BaseModel):
    token: str = Field(min_length=20, max_length=64)


class RespondIn(TokenIn):
    decision: QuoteStatus

    @model_validator(mode="after")
    def only_accept_or_decline(self):
        if self.decision not in (QuoteStatus.accepted, QuoteStatus.declined):
            raise ValueError("decision must be accepted or declined")
        return self


class BankDetails(BaseModel):
    account_holder: str = Field(min_length=2, max_length=100)
    bank_name: str = Field(min_length=2, max_length=50)
    account_number: str = Field(pattern=r"^\d{6,20}$")
    branch_code: str | None = Field(default=None, pattern=r"^\d{4,10}$")


class PaymentSettingsIn(BankDetails):
    deposit_percent: int = Field(default=50, ge=1, le=100)
    offer_links: bool = False


class ChoosePaymentIn(TokenIn):
    option: Literal["deposit", "full"]
    method: Literal["link", "eft", "cash"]


class PaymentLinkIn(BaseModel):
    # https only: this becomes a button on the customer's page.
    url: str = Field(pattern=r"^https://\S+$", max_length=500)
    email_customer: bool = True


class PaidIn(BaseModel):
    amount: int = Field(ge=0, description="Total received so far, in rands. 0 undoes a mistake.")


class PublicQuoteOut(BaseModel):
    """What the holder of the link sees. No phone number or email address."""

    reference: str
    first_name: str
    service: str
    pickup: str
    dropoff: str
    travel_date: datetime | None
    return_trip: bool
    passengers: int
    amount: int
    full_day: bool
    included_km: int | None
    extra_km_rate: int | None
    included_hours: int | None
    extra_hour_rate: int | None
    quote_note: str | None
    valid_until: date
    accept_by: datetime  # South African time
    status: QuoteStatus
    expired: bool
    methods: list[str]  # the ways of paying on offer
    deposit_amount: int
    payment_option: str | None
    payment_method: str | None
    payment_link: str | None
    paid_amount: int
    bank: BankDetails | None  # only once accepted, and only if they chose EFT


# ---------------------------------------------------------------------------
# 5. Helpers
# ---------------------------------------------------------------------------
def seats_booked(session: Session, trip_id: int) -> int:
    """Total seats in ACTIVE bookings for a trip. Cancelled bookings don't count.

    We calculate this every time instead of storing a "seats_left" column:
    a stored number can drift out of sync with the bookings; a sum can't.
    """
    total = session.scalar(
        select(func.coalesce(func.sum(Booking.seats), 0)).where(
            Booking.trip_id == trip_id, Booking.status == BookingStatus.active
        )
    )
    return int(total)


def trip_out(session: Session, trip: Trip) -> TripOut:
    return TripOut(
        id=trip.id,
        pickup=trip.pickup,
        dropoff=trip.dropoff,
        departure_time=trip.departure_time,
        trip_type=trip.trip_type,
        capacity=trip.capacity,
        status=trip.status,
        seats_left=trip.capacity - seats_booked(session, trip.id),
    )


def lock_trip(session: Session, trip_id: int) -> Trip:
    """Load a trip AND lock its row until this transaction ends.

    Why the lock (the race condition):
      Two customers book the last 2 seats at the same moment. Without a lock,
      both read "6 of 8 taken", both pass the check, both save -> 10 on 8 seats.
      with_for_update() becomes SELECT ... FOR UPDATE in PostgreSQL: the second
      request WAITS at this line until the first one commits, then reads the
      new total and is correctly refused.
      (SQLite ignores FOR UPDATE, but SQLite only allows one writer at a time
      anyway, so it is safe there too.)
    """
    trip = session.scalar(select(Trip).where(Trip.id == trip_id).with_for_update())
    if trip is None:
        raise HTTPException(status_code=404, detail="Trip not found")
    return trip


# ---------------------------------------------------------------------------
# 6. The app. Tables are created and changed by Alembic migrations
#    (migrations/versions/), which the container runs before it starts.
# ---------------------------------------------------------------------------
app = FastAPI(title="Shuttle Booking API", version=APP_VERSION)

# Record every request in Application Insights (see "Monitoring" near the top).
# FastAPI was imported before monitoring started, so we switch it on for this app here.
if os.getenv("APPLICATIONINSIGHTS_CONNECTION_STRING"):
    from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor

    FastAPIInstrumentor.instrument_app(app)

# CORS: browsers only let movenmeal.com call this API if the API says it may.
# Only the customer endpoints need it; the operator key is never sent from a browser.
app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_methods=["GET", "POST"],
    allow_headers=["Content-Type"],
)

# Adds an "Authorize" button to /docs where you paste the key.
api_key_header = APIKeyHeader(name="X-API-Key", auto_error=False)


def require_operator(api_key: str | None = Security(api_key_header)) -> None:
    """Allow the request only if it carries the operator's key."""
    # compare_digest takes the same time whether the first or last character is
    # wrong, so an attacker can't guess the key one character at a time.
    if not (
        OPERATOR_API_KEY and api_key and secrets.compare_digest(api_key, OPERATOR_API_KEY)
    ):
        raise HTTPException(status_code=401, detail="Operator API key required")


OPERATOR_ONLY = [Depends(require_operator)]

# ---------------------------------------------------------------------------
# 7. Endpoints
#    "with Session(engine) as session, session.begin():" opens ONE transaction:
#    if anything inside raises an error, everything is rolled back; if it
#    finishes normally, everything is committed together. All or nothing.
# ---------------------------------------------------------------------------
@app.get("/health")
def health():
    """Shallow check: is the app process up? Container Apps' liveness and readiness
    probes call this. It deliberately does NOT touch the database: if the database
    is down, restarting a healthy container over and over wouldn't fix anything."""
    return {"status": "ok", "version": APP_VERSION}


@app.get("/health/db")
def health_db():
    """Deep check: can the API reach its database? The Azure availability test
    calls this every few minutes, so we hear about a database outage (or a stopped
    server) before a customer does."""
    try:
        with engine.connect() as connection:
            connection.execute(text("SELECT 1"))
    except Exception:
        log.exception("Database health check failed")
        raise HTTPException(status_code=503, detail="Database unreachable") from None
    return {"status": "ok", "database": "ok", "version": APP_VERSION}


@app.post("/trips", response_model=TripOut, status_code=201, dependencies=OPERATOR_ONLY)
def create_trip(trip_in: TripIn):
    with Session(engine) as session, session.begin():
        trip = Trip(**trip_in.model_dump(), trip_type=TripType.shared)
        session.add(trip)
        session.flush()  # sends the INSERT so the database gives us trip.id
        return trip_out(session, trip)


@app.get("/trips", response_model=list[TripOut])
def list_trips():
    with Session(engine) as session:
        trips = session.scalars(select(Trip).order_by(Trip.departure_time)).all()
        return [trip_out(session, t) for t in trips]


@app.get("/trips/{trip_id}", response_model=TripOut)
def get_trip(trip_id: int):
    with Session(engine) as session:
        trip = session.get(Trip, trip_id)
        if trip is None:
            raise HTTPException(status_code=404, detail="Trip not found")
        return trip_out(session, trip)


@app.post("/trips/{trip_id}/bookings", response_model=BookingOut, status_code=201)
def create_booking(trip_id: int, booking_in: BookingIn):
    with Session(engine) as session, session.begin():
        trip = lock_trip(session, trip_id)  # 404 if missing; locks the row

        # Rule: only open trips take bookings.
        # 409 Conflict = "your request is valid, but the current state says no".
        if trip.status != TripStatus.open:
            raise HTTPException(status_code=409, detail=f"Trip is {trip.status.value}")

        # Rule: no overbooking.
        seats_left = trip.capacity - seats_booked(session, trip.id)
        if booking_in.seats > seats_left:
            raise HTTPException(
                status_code=409,
                detail=f"Only {seats_left} seat(s) left on this trip",
            )

        booking = Booking(trip_id=trip.id, **booking_in.model_dump())
        session.add(booking)

        # Rule: full means go.
        if booking_in.seats == seats_left:
            trip.status = TripStatus.full

        session.flush()
        return BookingOut.model_validate(booking, from_attributes=True)


@app.get(
    "/trips/{trip_id}/bookings", response_model=list[BookingOut], dependencies=OPERATOR_ONLY
)
def list_bookings(trip_id: int):
    with Session(engine) as session:
        if session.get(Trip, trip_id) is None:
            raise HTTPException(status_code=404, detail="Trip not found")
        bookings = session.scalars(
            select(Booking).where(Booking.trip_id == trip_id).order_by(Booking.created_at)
        ).all()
        return [BookingOut.model_validate(b, from_attributes=True) for b in bookings]


@app.post("/bookings/{booking_id}/cancel", response_model=BookingOut)
def cancel_booking(booking_id: int):
    with Session(engine) as session, session.begin():
        booking = session.get(Booking, booking_id)
        if booking is None:
            raise HTTPException(status_code=404, detail="Booking not found")
        if booking.status == BookingStatus.cancelled:
            raise HTTPException(status_code=409, detail="Booking is already cancelled")

        trip = lock_trip(session, booking.trip_id)

        # Soft delete: keep the row, change its status.
        booking.status = BookingStatus.cancelled

        # Freed seats re-open a full trip. A private hire has only one booking,
        # so cancelling it cancels the whole trip.
        if trip.trip_type == TripType.private:
            trip.status = TripStatus.cancelled
        elif trip.status == TripStatus.full:
            trip.status = TripStatus.open

        session.flush()
        return BookingOut.model_validate(booking, from_attributes=True)


# --- Quote requests ----------------------------------------------------------
def quote_out(quote: QuoteRequest) -> QuoteRequestOut:
    return QuoteRequestOut.model_validate(quote, from_attributes=True)


def payment_settings(session: Session) -> PaymentSettings | None:
    return session.get(PaymentSettings, 1)


def deposit_for(amount: int, settings: PaymentSettings | None) -> int:
    percent = settings.deposit_percent if settings else 50
    return math.ceil(amount * percent / 100)


def operator_out(quote: QuoteRequest, session: Session) -> OperatorQuoteOut:
    result = OperatorQuoteOut.model_validate(quote, from_attributes=True)
    if quote.public_token:
        result.accept_link = f"{QUOTE_PAGE_URL}#{quote.public_token}"
    if quote.amount:
        result.deposit_amount = deposit_for(quote.amount, payment_settings(session))
    result.accept_by = accept_by(quote)
    if result.accept_by:
        result.valid_until = result.accept_by.date()
    return result


def reference_number(quote_id: int) -> str:
    return f"PMM-{quote_id:04d}"


def utc_now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def sa_today() -> date:
    return datetime.now(SA_TIME).date()


# Trip times are typed and stored as South African time; everything else is UTC.
SA_OFFSET = SA_TIME.utcoffset(None)
QUOTE_DAYS = 7


def departs_at(quote: QuoteRequest) -> datetime | None:
    return quote.travel_date - SA_OFFSET if quote.travel_date else None


def quote_window(departs: datetime | None, now: datetime) -> timedelta:
    """7 days to answer, or 24 hours when the trip is 7 days away or less."""
    if departs is None or departs - now > timedelta(days=QUOTE_DAYS):
        return timedelta(days=QUOTE_DAYS)
    return timedelta(hours=24)


def deadline(quote: QuoteRequest) -> datetime | None:
    """The last moment to accept (UTC). Never after the trip itself leaves."""
    ends = quote.expires_at
    if ends is None and quote.valid_until:  # priced before expires_at existed
        ends = datetime.combine(quote.valid_until + timedelta(days=1), datetime.min.time())
        ends -= SA_OFFSET
    departs = departs_at(quote)
    return min(ends, departs) if ends and departs else ends


def accept_by(quote: QuoteRequest) -> datetime | None:
    ends = deadline(quote)
    return ends + SA_OFFSET if ends else None


def is_expired(quote: QuoteRequest) -> bool:
    ends = deadline(quote)
    return bool(ends and ends <= utc_now())


# Rate limit: at most 5 quote requests per visitor (IP address) per 10 minutes.
# Kept in memory, which is fine with one replica (max_replicas = 1).
RATE_LIMIT, RATE_WINDOW_SECONDS = 5, 600
recent_requests: dict[str, deque[float]] = defaultdict(deque)


def client_ip(request: Request) -> str:
    # Behind Container Apps' ingress, the visitor's address is the first entry
    # in X-Forwarded-For; request.client is the ingress itself.
    forwarded = request.headers.get("x-forwarded-for", "")
    return forwarded.split(",")[0].strip() or (request.client.host if request.client else "")


def check_rate_limit(ip: str) -> None:
    now = time.monotonic()
    times = recent_requests[ip]
    while times and now - times[0] > RATE_WINDOW_SECONDS:
        times.popleft()
    if len(times) >= RATE_LIMIT:
        raise HTTPException(status_code=429, detail="Too many requests, try again later")
    times.append(now)


SERVICE_LABELS = {
    RequestType.airport_transfer: "an airport transfer",
    RequestType.shuttle_contract: "a corporate / staff shuttle",
    RequestType.private_hire: "a private shuttle",
    RequestType.wedding: "wedding transport",
    RequestType.funeral: "funeral transport",
    RequestType.party: "party or event transport",
    RequestType.tourism: "a tour or travel package",
    RequestType.other: "transport",
}


def send_mail(to: str, subject: str, html: str, reply_to: str | None = None) -> None:
    """Send a branded HTML email FROM the NOTIFY_EMAIL mailbox via Microsoft Graph.

    The app logs in with its managed identity. Exchange only lets it send as
    NOTIFY_EMAIL (the "Shuttle sales mailbox" scope), to any recipient.
    """
    from azure.identity import DefaultAzureCredential

    token = DefaultAzureCredential().get_token("https://graph.microsoft.com/.default").token
    message = {
        "subject": subject,
        "body": {"contentType": "HTML", "content": html},
        "toRecipients": [{"emailAddress": {"address": to}}],
        "attachments": [emails.logo_attachment()],
    }
    if reply_to:
        message["replyTo"] = [{"emailAddress": {"address": reply_to}}]
    graph_request = urllib.request.Request(
        f"https://graph.microsoft.com/v1.0/users/{NOTIFY_EMAIL}/sendMail",
        data=json.dumps({"message": message, "saveToSentItems": True}).encode(),
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        method="POST",
    )
    try:
        urllib.request.urlopen(graph_request, timeout=15)
    except urllib.error.HTTPError as error:
        # Graph explains WHY in the response body - keep it, it's the useful part.
        detail = error.read().decode(errors="replace")[:500]
        raise RuntimeError(f"Graph returned {error.code}: {detail}") from None


def trip_rows(quote: QuoteRequestOut) -> list[tuple[str, str]]:
    """The request as label/value pairs for the email summary table."""
    when = f"{quote.travel_date:%a %d %b %Y, %H:%M}" if quote.travel_date else ""
    return [
        ("Service", SERVICE_LABELS[quote.request_type].capitalize()),
        ("Company", quote.company_name or ""),
        ("Shifts", quote.shift_details or ""),
        ("Pick-up", quote.pickup),
        ("Drop-off", quote.dropoff),
        ("Date and time", when),
        ("Return trip", "Yes" if quote.return_trip else ""),
        ("Passengers", str(quote.passengers)),
        ("Notes", quote.notes or ""),
    ]


def send_quote_email(quote: QuoteRequestOut) -> None:
    """Email the new request to you, and a confirmation to the customer.

    Runs AFTER the response is sent (a background task), so a slow or failing
    email never stops the customer's request from being saved.
    """
    if not NOTIFY_EMAIL:
        return
    service = SERVICE_LABELS[quote.request_type]
    rows = trip_rows(quote)

    # 1. To you (sales@). "Reply" goes straight to the customer if they gave an email.
    contact_rows = [("Name", quote.contact_name), ("Phone", quote.phone),
                    ("Email", quote.email or "")]
    try:
        send_mail(
            NOTIFY_EMAIL,
            f"New quote request #{quote.id}: {quote.request_type.value} "
            f"({quote.passengers} passengers)",
            emails.sales_notification(
                quote.id, service, quote.contact_name, quote.phone,
                contact_rows + rows, customer_emailed=bool(quote.email),
            ),
            reply_to=quote.email,
        )
        log.info("Emailed quote request %s to %s", quote.id, NOTIFY_EMAIL)
    except Exception as error:  # noqa: BLE001 - any email failure is logged, never raised
        # Never lose the request over an email problem - it's saved either way.
        log.error("Could not email quote request %s: %s", quote.id, error)

    # 2. To the customer, only if they gave an email address.
    if not quote.email:
        return
    try:
        send_mail(
            quote.email,
            f"We've received your request (#{quote.id}) - {emails.COMPANY}",
            emails.customer_confirmation(
                quote.contact_name.split()[0], quote.id, service, rows
            ),
        )
        log.info("Sent confirmation for quote request %s to the customer", quote.id)
    except Exception as error:  # noqa: BLE001 - any email failure is logged, never raised
        log.error("Could not send confirmation for quote request %s: %s", quote.id, error)


def send_review_request(quote: QuoteRequestOut) -> None:
    """After a completed trip, thank the customer and ask for a Google review."""
    if not NOTIFY_EMAIL or not quote.email:
        return
    try:
        send_mail(
            quote.email,
            f"Thank you for travelling with {emails.COMPANY}",
            emails.review_request(
                quote.contact_name.split()[0], quote.id, SERVICE_LABELS[quote.request_type]
            ),
        )
        log.info("Sent review request for quote request %s", quote.id)
    except Exception as error:  # noqa: BLE001 - any email failure is logged, never raised
        log.error("Could not send review request for quote request %s: %s", quote.id, error)


@app.post("/quote-requests", response_model=QuoteRequestOut, status_code=201)
def create_quote_request(
    quote_in: QuoteRequestIn, request: Request, background_tasks: BackgroundTasks
):
    if quote_in.website:
        raise HTTPException(status_code=400, detail="Invalid request")
    check_rate_limit(client_ip(request))
    with Session(engine) as session, session.begin():
        quote = QuoteRequest(
            **quote_in.model_dump(exclude={"consent", "website"}),
            consent_given_at=datetime.now(UTC).replace(tzinfo=None),
        )
        session.add(quote)
        session.flush()
        result = quote_out(quote)
    background_tasks.add_task(send_quote_email, result)
    return result


@app.get("/quote-requests", response_model=list[OperatorQuoteOut], dependencies=OPERATOR_ONLY)
def list_quote_requests(status: QuoteStatus | None = None):
    with Session(engine) as session:
        query = select(QuoteRequest).order_by(QuoteRequest.created_at)
        if status is not None:
            query = query.where(QuoteRequest.status == status)
        return [operator_out(q, session) for q in session.scalars(query).all()]


@app.get(
    "/quote-requests/{quote_id}", response_model=OperatorQuoteOut, dependencies=OPERATOR_ONLY
)
def get_quote_request(quote_id: int):
    with Session(engine) as session:
        quote = session.get(QuoteRequest, quote_id)
        if quote is None:
            raise HTTPException(status_code=404, detail="Quote request not found")
        return operator_out(quote, session)


@app.post(
    "/quote-requests/{quote_id}/status",
    response_model=OperatorQuoteOut,
    dependencies=OPERATOR_ONLY,
)
def change_quote_status(
    quote_id: int, change: QuoteStatusIn, background_tasks: BackgroundTasks
):
    with Session(engine) as session, session.begin():
        quote = session.get(QuoteRequest, quote_id)
        if quote is None:
            raise HTTPException(status_code=404, detail="Quote request not found")
        if change.status not in QUOTE_TRANSITIONS[quote.status]:
            raise HTTPException(
                status_code=409,
                detail=f"Cannot move a quote request from {quote.status.value} "
                f"to {change.status.value}",
            )
        quote.status = change.status
        if change.status in (QuoteStatus.accepted, QuoteStatus.declined):
            quote.responded_at = utc_now()
        session.flush()
        result = operator_out(quote, session)
    # Trip done: thank the customer and ask for a review (after the response is sent).
    if result.status == QuoteStatus.completed:
        background_tasks.add_task(send_review_request, result)
    return result


# --- Pricing a request, and the customer's answer ----------------------------
def price_rows(quote: PublicQuoteOut) -> list[tuple[str, str]]:
    """The price and, for a full-day hire, what it includes."""
    rows = [("Price", f"R{quote.amount:,}")]
    if quote.full_day:
        rows += [
            ("Includes", f"Up to {quote.included_km} km and {quote.included_hours} hours"),
            ("Extra distance", f"R{quote.extra_km_rate:,} per km over {quote.included_km} km"),
            (
                "Extra time",
                f"R{quote.extra_hour_rate:,} per hour over {quote.included_hours} hours",
            ),
        ]
    rows.append(("Note", quote.quote_note or ""))
    rows.append(("Valid until", f"{quote.accept_by:%d %b %Y at %H:%M}"))
    return rows


def public_out(quote: QuoteRequest, session: Session) -> PublicQuoteOut:
    settings = payment_settings(session)
    show_bank = settings and quote.status == QuoteStatus.accepted and quote.payment_method == "eft"
    return PublicQuoteOut(
        deposit_amount=deposit_for(quote.amount, settings),
        payment_option=quote.payment_option,
        payment_method=quote.payment_method,
        payment_link=quote.payment_link if quote.payment_method == "link" else None,
        paid_amount=quote.paid,
        bank=BankDetails.model_validate(settings, from_attributes=True) if show_bank else None,
        reference=reference_number(quote.id),
        first_name=(quote.contact_name.split() or ["there"])[0],
        service="a full-day hire" if quote.full_day else SERVICE_LABELS[quote.request_type],
        pickup=quote.pickup,
        dropoff=quote.dropoff,
        travel_date=quote.travel_date,
        return_trip=quote.return_trip,
        passengers=quote.passengers,
        amount=quote.amount,
        full_day=quote.full_day,
        included_km=quote.included_km,
        extra_km_rate=quote.extra_km_rate,
        included_hours=quote.included_hours,
        extra_hour_rate=quote.extra_hour_rate,
        quote_note=quote.quote_note,
        valid_until=accept_by(quote).date(),
        accept_by=accept_by(quote),
        methods=methods_on_offer(settings),
        status=quote.status,
        expired=quote.status == QuoteStatus.quoted and is_expired(quote),
    )


def send_price_email(email: str, quote: PublicQuoteOut, link: str) -> None:
    if not NOTIFY_EMAIL:
        return
    try:
        send_mail(
            email,
            f"Your quote {quote.reference} - {emails.COMPANY}",
            emails.customer_quote(
                quote.first_name, quote.reference, quote.service, price_rows(quote), link
            ),
        )
        log.info("Emailed quote %s to the customer", quote.reference)
    except Exception as error:  # noqa: BLE001 - any email failure is logged, never raised
        log.error("Could not email quote %s: %s", quote.reference, error)


def send_answer_email(quote: OperatorQuoteOut) -> None:
    """Tell you the moment a customer accepts or declines online."""
    if not NOTIFY_EMAIL:
        return
    reference = reference_number(quote.id)
    try:
        send_mail(
            NOTIFY_EMAIL,
            f"Quote {reference} {quote.status.value.upper()} by {quote.contact_name}",
            emails.sales_answer(
                reference, quote.status.value, quote.contact_name, quote.phone, quote.amount
            ),
            reply_to=quote.email,
        )
    except Exception as error:  # noqa: BLE001 - any email failure is logged, never raised
        log.error("Could not send the answer for quote %s: %s", reference, error)


@app.post(
    "/operator/quote-requests",
    response_model=OperatorQuoteOut,
    status_code=201,
    dependencies=OPERATOR_ONLY,
)
def log_enquiry(enquiry: OperatorEnquiryIn):
    with Session(engine) as session, session.begin():
        quote = QuoteRequest(**enquiry.model_dump(exclude={"source"}), source=enquiry.source.value)
        session.add(quote)
        session.flush()
        return operator_out(quote, session)


@app.post(
    "/quote-requests/{quote_id}/quote",
    response_model=OperatorQuoteOut,
    dependencies=OPERATOR_ONLY,
)
def price_quote(quote_id: int, price: PriceIn, background_tasks: BackgroundTasks):
    with Session(engine) as session, session.begin():
        quote = session.scalar(
            select(QuoteRequest).where(QuoteRequest.id == quote_id).with_for_update()
        )
        if quote is None:
            raise HTTPException(status_code=404, detail="Quote request not found")
        if quote.status not in (QuoteStatus.new, QuoteStatus.quoted):
            raise HTTPException(
                status_code=409, detail=f"Cannot re-price a {quote.status.value} request"
            )
        now, departs = utc_now(), departs_at(quote)
        if departs and departs <= now:
            raise HTTPException(
                status_code=409,
                detail="The trip date and time on this enquiry have already passed",
            )
        quote.amount = price.amount
        if price.passengers is not None:
            quote.passengers = price.passengers
        quote.full_day = price.full_day
        # Km and hour limits only ever appear on a full-day hire.
        for field in ("included_km", "extra_km_rate", "included_hours", "extra_hour_rate"):
            setattr(quote, field, getattr(price, field) if price.full_day else None)
        quote.quote_note = price.quote_note or None
        chosen = timedelta(days=price.valid_days) if price.valid_days else None
        ends = now + (chosen or quote_window(departs, now))
        quote.expires_at = min(ends, departs) if departs else ends
        quote.valid_until = (quote.expires_at + SA_OFFSET).date()
        quote.public_token = secrets.token_urlsafe(32)
        quote.quoted_at = utc_now()
        quote.status = QuoteStatus.quoted
        session.flush()
        result = operator_out(quote, session)
        customer_view = public_out(quote, session)
    if price.email_customer and result.email:
        background_tasks.add_task(send_price_email, result.email, customer_view, result.accept_link)
    return result


def find_by_token(session: Session, token: str, lock: bool = False) -> QuoteRequest:
    query = select(QuoteRequest).where(QuoteRequest.public_token == token)
    quote = session.scalar(query.with_for_update() if lock else query)
    if quote is None:
        raise HTTPException(status_code=404, detail="Quote not found")
    return quote


# The token travels in the request body, not the address, so it stays out of logs.
@app.post("/public/quote", response_model=PublicQuoteOut)
def view_quote(body: TokenIn):
    with Session(engine) as session:
        return public_out(find_by_token(session, body.token), session)


@app.post("/public/quote/respond", response_model=PublicQuoteOut)
def respond_to_quote(body: RespondIn, background_tasks: BackgroundTasks):
    with Session(engine) as session, session.begin():
        quote = find_by_token(session, body.token, lock=True)
        if quote.status == body.decision:  # a double tap on the button
            return public_out(quote, session)
        if quote.status != QuoteStatus.quoted:
            raise HTTPException(status_code=409, detail="This quote has already been answered")
        if is_expired(quote):
            raise HTTPException(status_code=409, detail="This quote has expired")
        quote.status = body.decision
        quote.responded_at = utc_now()
        session.flush()
        result = public_out(quote, session)
        for_operator = operator_out(quote, session)
    background_tasks.add_task(send_answer_email, for_operator)
    if body.decision == QuoteStatus.accepted and for_operator.email:
        background_tasks.add_task(
            email_customer_payment, for_operator.email, result, for_operator.accept_link,
            "Choose how to pay", "Thank you for accepting. Choose a deposit or full payment, "
            f"by {methods_text(result.methods)}, to secure your booking.",
        )
    return result


# --- Payment -----------------------------------------------------------------
PAY_OPTIONS = {"deposit": "Deposit", "full": "Full amount"}
PAY_METHODS = {"link": "Payment link", "eft": "EFT", "cash": "Cash"}


def methods_on_offer(settings: PaymentSettings | None) -> list[str]:
    links = bool(settings and settings.offer_links)
    return [method for method in PAY_METHODS if method != "link" or links]


def methods_text(methods: list[str]) -> str:
    names = {"link": "payment link", "eft": "EFT", "cash": "cash"}
    words = [names[method] for method in methods]
    return f"{', '.join(words[:-1])} or {words[-1]}"


def chosen_amount(quote: PublicQuoteOut) -> int:
    return quote.deposit_amount if quote.payment_option == "deposit" else quote.amount


def payment_rows(quote: PublicQuoteOut) -> list[tuple[str, str]]:
    rows = [("Quote total", f"R{quote.amount:,}"), ("Reference", quote.reference)]
    if quote.paid_amount:
        rows.append(("Received", f"R{quote.paid_amount:,}"))
        rows.append(("Balance", f"R{quote.amount - quote.paid_amount:,}"))
    elif quote.payment_option:
        rows.append(("To pay now", f"R{chosen_amount(quote):,}"))
        rows.append(("Paying by", PAY_METHODS[quote.payment_method]))
    else:
        rows.append(("Deposit", f"R{quote.deposit_amount:,}"))
    if quote.bank and not quote.paid_amount:
        rows += [
            ("Account holder", quote.bank.account_holder),
            ("Bank", quote.bank.bank_name),
            ("Account number", quote.bank.account_number),
            ("Branch code", quote.bank.branch_code or ""),
        ]
    return rows


def email_customer_payment(
    email: str, quote: PublicQuoteOut, link: str, title: str, intro: str, label: str = "Open"
) -> None:
    if not NOTIFY_EMAIL:
        return
    try:
        send_mail(
            email,
            f"{title} - quote {quote.reference} - {emails.COMPANY}",
            emails.customer_payment(
                quote.first_name, title, intro, payment_rows(quote), link, label
            ),
        )
    except Exception as error:  # noqa: BLE001 - any email failure is logged, never raised
        log.error("Could not email payment details for %s: %s", quote.reference, error)


def email_sales(subject: str, message: str, reply_to: str | None = None) -> None:
    if not NOTIFY_EMAIL:
        return
    try:
        send_mail(NOTIFY_EMAIL, subject, emails.sales_note(subject, message), reply_to=reply_to)
    except Exception as error:  # noqa: BLE001 - any email failure is logged, never raised
        log.error("Could not send '%s': %s", subject, error)


def lock_quote(session: Session, quote_id: int) -> QuoteRequest:
    quote = session.scalar(
        select(QuoteRequest).where(QuoteRequest.id == quote_id).with_for_update()
    )
    if quote is None:
        raise HTTPException(status_code=404, detail="Quote request not found")
    return quote


@app.post("/public/quote/payment", response_model=PublicQuoteOut)
def choose_payment(body: ChoosePaymentIn, background_tasks: BackgroundTasks):
    with Session(engine) as session, session.begin():
        quote = find_by_token(session, body.token, lock=True)
        if quote.status != QuoteStatus.accepted:
            raise HTTPException(status_code=409, detail="Accept the quote before paying")
        if quote.paid:
            raise HTTPException(status_code=409, detail="A payment has already been recorded")
        if body.method not in methods_on_offer(payment_settings(session)):
            raise HTTPException(status_code=409, detail="Payment links are not available yet")
        if (quote.payment_option, quote.payment_method) == (body.option, body.method):
            return public_out(quote, session)  # nothing changed: send no new emails
        quote.payment_option, quote.payment_method = body.option, body.method
        quote.payment_link = None  # an earlier link was for a different choice
        session.flush()
        result = public_out(quote, session)
        mine = operator_out(quote, session)

    amount = chosen_amount(result)
    todo = " Add the payment link in your dashboard." if body.method == "link" else ""
    background_tasks.add_task(
        email_sales,
        f"Quote {result.reference}: {mine.contact_name} will pay R{amount:,} by "
        f"{PAY_METHODS[body.method]}",
        f"{PAY_OPTIONS[body.option]} of R{amount:,} by {PAY_METHODS[body.method]}. "
        f"Phone {mine.phone}.{todo}",
        mine.email,
    )
    if mine.email and body.method == "eft" and result.bank:
        background_tasks.add_task(
            email_customer_payment, mine.email, result, mine.accept_link, "How to pay by EFT",
            "Please use your quote number as the payment reference. Your booking is "
            "confirmed once the money reaches us.",
        )
    return result


@app.post(
    "/quote-requests/{quote_id}/payment-link",
    response_model=OperatorQuoteOut,
    dependencies=OPERATOR_ONLY,
)
def add_payment_link(quote_id: int, body: PaymentLinkIn, background_tasks: BackgroundTasks):
    with Session(engine) as session, session.begin():
        quote = lock_quote(session, quote_id)
        if quote.status != QuoteStatus.accepted or quote.payment_method != "link":
            raise HTTPException(status_code=409, detail="This customer did not ask for a link")
        quote.payment_link = body.url
        session.flush()
        result = operator_out(quote, session)
        view = public_out(quote, session)
    if body.email_customer and result.email:
        background_tasks.add_task(
            email_customer_payment, result.email, view, body.url, "Your payment link",
            "Use the button below to pay. Your booking is confirmed once the money reaches us.",
            f"Pay R{chosen_amount(view):,}",
        )
    return result


@app.post(
    "/quote-requests/{quote_id}/paid",
    response_model=OperatorQuoteOut,
    dependencies=OPERATOR_ONLY,
)
def record_payment(quote_id: int, body: PaidIn, background_tasks: BackgroundTasks):
    with Session(engine) as session, session.begin():
        quote = lock_quote(session, quote_id)
        if quote.status not in (QuoteStatus.accepted, QuoteStatus.completed) or not quote.amount:
            raise HTTPException(status_code=409, detail="Only an accepted quote can be paid")
        if body.amount > quote.amount:
            raise HTTPException(status_code=422, detail="That is more than the quote total")
        if body.amount == quote.paid:
            return operator_out(quote, session)
        received_more = body.amount > quote.paid
        quote.paid_amount = body.amount
        quote.paid_at = utc_now() if body.amount else None
        session.flush()
        result = operator_out(quote, session)
        view = public_out(quote, session)
    if received_more and result.email and result.status == QuoteStatus.accepted:
        balance = view.amount - view.paid_amount
        intro = "We have received your payment and your booking is confirmed."
        if balance:
            intro += f" The balance of R{balance:,} is payable on the day of transport."
        background_tasks.add_task(
            email_customer_payment, result.email, view, result.accept_link,
            "Booking confirmed", intro,
        )
    return result


@app.get(
    "/operator/payment-settings",
    response_model=PaymentSettingsIn | None,
    dependencies=OPERATOR_ONLY,
)
def get_payment_settings():
    with Session(engine) as session:
        settings = payment_settings(session)
        return settings and PaymentSettingsIn.model_validate(settings, from_attributes=True)


@app.post(
    "/operator/payment-settings", response_model=PaymentSettingsIn, dependencies=OPERATOR_ONLY
)
def save_payment_settings(body: PaymentSettingsIn, background_tasks: BackgroundTasks):
    with Session(engine) as session, session.begin():
        settings = payment_settings(session) or PaymentSettings(id=1)
        for name, value in body.model_dump().items():
            setattr(settings, name, value)
        session.add(settings)
    # Customers pay into this account, so you hear about every change to it.
    background_tasks.add_task(
        email_sales,
        "Banking details on your quote page were changed",
        f"EFT customers now see {body.bank_name}, account ending {body.account_number[-4:]}, "
        f"with a {body.deposit_percent}% deposit. If this was not you, change your operator key.",
    )
    return body


# --- Operator dashboard ------------------------------------------------------
# The page itself holds no data: it asks for your key and calls the API with it.
STATIC = Path(__file__).parent / "static"
ADMIN_HEADERS = {
    "Cache-Control": "no-store",
    "Content-Security-Policy": (
        "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
        "img-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'"
    ),
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
    "X-Robots-Tag": "noindex",
}


@app.get("/admin", include_in_schema=False)
def admin_page():
    return FileResponse(STATIC / "admin.html", headers=ADMIN_HEADERS)


@app.get("/admin/admin.js", include_in_schema=False)
def admin_script():
    return FileResponse(STATIC / "admin.js", media_type="text/javascript", headers=ADMIN_HEADERS)


@app.get("/admin/admin.css", include_in_schema=False)
def admin_style():
    return FileResponse(STATIC / "admin.css", media_type="text/css", headers=ADMIN_HEADERS)
