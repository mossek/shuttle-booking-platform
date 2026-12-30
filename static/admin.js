// The operator's dashboard. Everything a customer typed is shown with textContent,
// never as HTML, so a hostile form entry can't run code next to your key.
"use strict";

// What a full-day hire starts with. You can change any of them on each quote.
const FULL_DAY = { amount: 3000, included_km: 150, extra_km_rate: 15, included_hours: 10, extra_hour_rate: 250 };

const LABELS = { new: "Needs quote", quoted: "Quoted", accepted: "Accepted", declined: "Declined", completed: "Completed" };
const SERVICES = {
  airport_transfer: "Airport transfer", private_hire: "Private hire", shuttle_contract: "Staff shuttle",
  tourism: "Tour", wedding: "Wedding", funeral: "Funeral", party: "Party / event", other: "Other",
};

const $ = (id) => document.getElementById(id);
let quotes = [];
let filter = "new";

// A mouse wheel over a focused number box silently counts it up or down (5 passengers
// becomes 1 while scrolling the page), so let go of the box as soon as the wheel moves.
document.addEventListener("wheel", (event) => {
  if (event.target.type === "number") event.target.blur();
}, { passive: true });

function el(tag, attrs = {}, ...children) {
  const node = document.createElement(tag);
  for (const [name, value] of Object.entries(attrs)) {
    if (name === "text") node.textContent = value;
    else if (name.startsWith("on")) node.addEventListener(name.slice(2), value);
    else if (value !== false && value != null) node.setAttribute(name, value === true ? "" : value);
  }
  node.append(...children.filter(Boolean));
  return node;
}

function say(text, isError = false) {
  $("message").textContent = text;
  $("message").className = isError ? "error" : "";
}

async function api(path, body) {
  const response = await fetch(path, {
    method: body ? "POST" : "GET",
    headers: { "X-API-Key": sessionStorage.getItem("key") || "", "Content-Type": "application/json" },
    body: body ? JSON.stringify(body) : undefined,
  });
  if (response.status === 401) {
    signOut();
    throw new Error("That key was not accepted.");
  }
  const data = await response.json().catch(() => ({}));
  if (!response.ok) {
    const detail = Array.isArray(data.detail)
      ? data.detail.map((d) => `${d.loc.at(-1)}: ${d.msg}`).join("; ")
      : data.detail;
    throw new Error(detail || `Request failed (${response.status})`);
  }
  return data;
}

async function load() {
  say("Loading...");
  try {
    quotes = (await api("/quote-requests")).reverse();
    $("login").hidden = true;
    $("tools").hidden = false;
    $("filters").hidden = false;
    say("");
    render();
  } catch (error) {
    say(error.message, true);
  }
}

function signOut() {
  sessionStorage.removeItem("key");
  quotes = [];
  $("list").replaceChildren();
  $("form-area").replaceChildren();
  $("login").hidden = false;
  $("tools").hidden = true;
  $("filters").hidden = true;
}

const rand = (n) => `R${n.toLocaleString("en-ZA")}`;
// The server records when things happened in UTC: show that in South African time,
// whatever this device's clock is set to. A trip's date and time carries no time
// zone, so it is shown exactly as it was entered.
const format = (iso, timeZone) =>
  iso ? new Date(`${iso}Z`).toLocaleString("en-ZA", { dateStyle: "medium", timeStyle: "short", timeZone }) : "";
const happened = (iso) => format(iso, "Africa/Johannesburg");
const tripTime = (iso) => format(iso, "UTC");
const waNumber = (phone) => phone.replace("+", "").replace(/^0/, "27");

function render() {
  const tabs = [...Object.keys(LABELS), "all"].map((key) => {
    const rows = key === "all" ? quotes : quotes.filter((q) => q.status === key);
    const total = rows.reduce((sum, q) => sum + (q.amount || 0), 0);
    const label = `${LABELS[key] || "All"} (${rows.length})${total && key !== "all" ? " " + rand(total) : ""}`;
    return el("button", { type: "button", "aria-pressed": String(filter === key), text: label,
      onclick: () => { filter = key; $("form-area").replaceChildren(); render(); } });
  });
  $("filters").replaceChildren(...tabs);

  const shown = filter === "all" ? quotes : quotes.filter((q) => q.status === filter);
  $("list").replaceChildren(...(shown.length ? shown.map(card) : [el("p", { class: "muted", text: "Nothing here." })]));
}

const METHODS = { link: "payment link", eft: "EFT", cash: "cash" };
const chosen = (q) => (q.payment_option === "deposit" ? q.deposit_amount : q.amount);

function paymentLine(q) {
  const paid = q.paid_amount || 0;
  if (q.status === "declined" && paid) return `Cancelled with ${rand(paid)} already received`;
  if (!["accepted", "completed"].includes(q.status) || !q.amount) return "";
  if (paid >= q.amount) return `Paid in full (${rand(paid)})`;
  if (paid) return `Received ${rand(paid)}, balance ${rand(q.amount - paid)}`;
  if (!q.payment_method) return "Not paid. No payment choice yet.";
  const link = q.payment_method === "link" && !q.payment_link ? " (add the link)" : "";
  return `Not paid. Chose ${rand(chosen(q))} ${q.payment_option === "deposit" ? "deposit" : "in full"} by ${METHODS[q.payment_method]}${link}`;
}

function card(q) {
  const line = (text, cls) => (text ? el("p", { text, class: cls }) : null);
  return el("article", { class: "card" },
    el("span", { class: `badge ${q.status}`, text: LABELS[q.status] }),
    el("h2", { text: q.contact_name + (q.company_name ? `, ${q.company_name}` : "") }),
    line(`PMM-${String(q.id).padStart(4, "0")} · ${q.full_day ? "Full-day hire" : SERVICES[q.request_type]} · ${q.source} · ${happened(q.created_at)}`, "muted"),
    el("p", {},
      el("a", { href: `tel:${q.phone}`, text: q.phone }), " · ",
      el("a", { href: `https://wa.me/${waNumber(q.phone)}`, target: "_blank", rel: "noreferrer", text: "WhatsApp" }),
      q.email ? ` · ${q.email}` : " · no email"),
    line(`${q.pickup} to ${q.dropoff}`),
    line([tripTime(q.travel_date), `${q.passengers} passenger(s)`, q.return_trip ? "return" : ""].filter(Boolean).join(" · ")),
    line(q.shift_details),
    line(q.notes, "muted"),
    q.amount ? line(`${rand(q.amount)}${q.accept_by && q.status === "quoted" ? ` (${new Date(`${q.accept_by}Z`) <= new Date(Date.now() + 7200000) ? "expired" : "valid to"} ${tripTime(q.accept_by)})` : ""}`, "price") : null,
    q.full_day ? line(`${q.included_km} km and ${q.included_hours} hours included, then ${rand(q.extra_km_rate)}/km and ${rand(q.extra_hour_rate)}/hour`) : null,
    line(paymentLine(q), "price"),
    q.responded_at ? line(`Answered ${happened(q.responded_at)}`, "muted") : null,
    el("div", { class: "actions" }, ...actions(q)));
}

function actions(q) {
  const button = (text, onclick, cls) => el("button", { type: "button", text, class: cls, onclick });
  const move = (status, text, warning) => button(text, async () => {
    if (!confirm(warning || `Mark ${q.contact_name}'s request as ${status}?`)) return;
    try {
      await api(`/quote-requests/${q.id}/status`, { status });
      await load();
    } catch (error) { say(error.message, true); }
  });

  if (q.status === "new") {
    return [button("Send price", () => priceForm(q), "primary"), move("declined", "Decline")];
  }
  if (q.status === "quoted") {
    return [
      ...(q.accept_link ? linkButtons(q) : []),
      button("Change price", () => priceForm(q)),
      move("accepted", "Mark accepted"),
      move("declined", "Mark declined"),
    ];
  }
  if (q.status === "accepted") {
    return [
      ...paymentButtons(q),
      move("completed", "Mark completed", q.email
        ? `Mark completed? This emails ${q.email} asking for a Google review.`
        : "Mark this trip completed?"),
      move("declined", "Cancel booking"),
    ];
  }
  if (q.status === "completed") return paymentButtons(q);
  return [];
}

function paymentButtons(q) {
  const paid = q.paid_amount || 0;
  if (!q.amount) return [];
  const button = (text, onclick, cls) => el("button", { type: "button", text, class: cls, onclick });
  const received = (total, text) => button(text, async () => {
    const note = q.email && q.status === "accepted" ? ` This emails ${q.email} a confirmation.` : "";
    if (!confirm(`Record that ${rand(total)} has arrived from ${q.contact_name}?${note}`)) return;
    try {
      await api(`/quote-requests/${q.id}/paid`, { amount: total });
      await load();
    } catch (error) { say(error.message, true); }
  });
  const buttons = [];
  const undo = button("Undo payment record", async () => {
    if (!confirm(`Remove the ${rand(paid)} recorded for ${q.contact_name}? No email is sent.`)) return;
    try {
      await api(`/quote-requests/${q.id}/paid`, { amount: 0 });
      await load();
    } catch (error) { say(error.message, true); }
  });
  if (paid >= q.amount) return [undo];
  if (!paid && q.status === "accepted" && q.payment_method === "link") {
    buttons.push(button(q.payment_link ? "Change payment link" : "Add payment link", () => linkForm(q), "primary"));
    if (q.payment_link) {
      buttons.push(whatsappButton(q, "Send payment link on WhatsApp",
        `here is your link to pay ${rand(chosen(q))}: ${q.payment_link}`));
    }
  }
  if (!paid && q.status === "accepted" && !q.payment_method && q.accept_link) {
    buttons.push(whatsappButton(q, "Ask to pay on WhatsApp",
      `thank you for accepting. Choose how to pay here: ${q.accept_link}`));
  }
  if (!paid && q.deposit_amount < q.amount) buttons.push(received(q.deposit_amount, "Deposit received"));
  buttons.push(received(q.amount, "Paid in full"));
  if (paid) buttons.push(undo);
  return buttons;
}

function whatsappButton(q, label, message) {
  return el("a", { class: "button", target: "_blank", rel: "noreferrer", text: label,
    href: `https://wa.me/${waNumber(q.phone)}?text=${encodeURIComponent(`Hi ${q.contact_name.split(" ")[0]}, ${message}`)}` });
}

function linkForm(q) {
  showForm(`Payment link for ${q.contact_name}: ${rand(chosen(q))}`, [
    el("p", { class: "muted", text: "Create a link for this exact amount with your payment provider, then paste it here." }),
    field("Payment link (https://...)", "url", { type: "url", required: true, maxlength: 500, value: q.payment_link }),
    q.email ? checkbox(`Email it to ${q.email}`, "email_customer", true)
      : el("p", { class: "muted", text: "No email address: after saving, send it on WhatsApp." }),
  ], "Save link", async (f) => {
    const emailing = Boolean(q.email && f.elements.email_customer.checked);
    await api(`/quote-requests/${q.id}/payment-link`, { url: f.elements.url.value.trim(), email_customer: emailing });
    return emailing ? "Link saved and emailed." : "Link saved.";
  });
}

async function bankForm() {
  let now;
  try { now = (await api("/operator/payment-settings")) || {}; }
  catch (error) { say(error.message, true); return; }
  showForm("Payment details", [
    el("p", { class: "muted", text: "Customers who accept and choose EFT see these. Check the account number carefully." }),
    el("div", { class: "grid" },
      field("Account holder", "account_holder", { required: true, value: now.account_holder }),
      field("Bank", "bank_name", { required: true, value: now.bank_name }),
      field("Account number", "account_number", { required: true, inputmode: "numeric", value: now.account_number }),
      field("Branch code (optional)", "branch_code", { inputmode: "numeric", value: now.branch_code }),
      field("Deposit (%)", "deposit_percent", { type: "number", min: 1, max: 100, required: true, value: now.deposit_percent ?? 50 })),
    checkbox("Offer \"Payment link\" to customers (only once you have a payment provider)", "offer_links", now.offer_links),
  ], "Save details", async (f) => {
    const data = f.elements;
    await api("/operator/payment-settings", {
      account_holder: data.account_holder.value.trim(), bank_name: data.bank_name.value.trim(),
      account_number: data.account_number.value.replace(/\s/g, ""),
      branch_code: data.branch_code.value.replace(/\s/g, "") || null,
      deposit_percent: Number(data.deposit_percent.value),
      offer_links: data.offer_links.checked,
    });
    return "Payment details saved.";
  });
}

function linkButtons(q) {
  const message = `Hi ${q.contact_name.split(" ")[0]}, here is your quote from Phenyo Move 'n Meal for ${rand(q.amount)}. View and accept it here: ${q.accept_link}`;
  return [
    el("a", { class: "button", target: "_blank", rel: "noreferrer", text: "Send link on WhatsApp",
      href: `https://wa.me/${waNumber(q.phone)}?text=${encodeURIComponent(message)}` }),
    el("button", { type: "button", text: "Copy link", onclick: async () => {
      await navigator.clipboard.writeText(q.accept_link);
      say("Link copied.");
    } }),
  ];
}

function field(label, name, attrs = {}) {
  const tag = attrs.tag || "input";
  const input = el(tag, { ...attrs, tag: null, name, id: `f-${name}` });
  return el("div", {}, el("label", { for: `f-${name}`, text: label }), input);
}

function checkbox(label, name, checked) {
  return el("label", { class: "check" }, el("input", { type: "checkbox", name, checked }), label);
}

function showForm(title, parts, submitText, onSubmit) {
  const submit = el("button", { type: "submit", class: "primary", text: submitText });
  const form = el("form", { class: "panel" }, el("h2", { text: title }), ...parts,
    el("div", { class: "actions" }, submit,
      el("button", { type: "button", text: "Cancel", onclick: () => $("form-area").replaceChildren() })));
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    submit.disabled = true;  // a second click would send a second quote
    try {
      const done = await onSubmit(form);
      $("form-area").replaceChildren();
      await load();
      say(done);
    } catch (error) {
      say(error.message, true);
      submit.disabled = false;
    }
  });
  $("form-area").replaceChildren(form);
  form.scrollIntoView({ behavior: "smooth" });
  return form;
}

function priceForm(q) {
  const number = (label, name, value) => field(label, name, { type: "number", min: 0, step: 1, value });
  const fullDay = checkbox("Full-day hire (limited km and hours)", "full_day", q.full_day);
  const terms = el("div", { class: "grid" },
    number("Km included", "included_km", q.included_km ?? FULL_DAY.included_km),
    number("Extra km (R per km)", "extra_km_rate", q.extra_km_rate ?? FULL_DAY.extra_km_rate),
    number("Hours included", "included_hours", q.included_hours ?? FULL_DAY.included_hours),
    number("Extra hour (R)", "extra_hour_rate", q.extra_hour_rate ?? FULL_DAY.extra_hour_rate));
  terms.hidden = !q.full_day;

  const form = showForm(`Price for ${q.contact_name}`, [
    fullDay, terms,
    el("div", { class: "grid" },
      field("Price (R)", "amount", { type: "number", min: 1, step: 1, required: true, value: q.amount }),
      field("Passengers", "passengers", { type: "number", min: 1, max: 500, required: true, value: q.passengers })),
    el("p", { class: "muted", text: "The customer has 7 days to accept, or 24 hours if the trip is 7 days away or less. Never past the trip time." }),
    field("Note to the customer (optional)", "quote_note", { tag: "textarea", rows: 2, maxlength: 1000 }),
    q.email ? checkbox(`Email the quote to ${q.email}`, "email_customer", true)
      : el("p", { class: "muted", text: "No email address: after saving, send the link on WhatsApp." }),
  ], "Save quote", async (f) => {
    const data = f.elements;
    const full = data.full_day.checked;
    const whole = (name) => (full ? Number(data[name].value) : null);
    const emailing = Boolean(q.email && data.email_customer.checked);
    await api(`/quote-requests/${q.id}/quote`, {
      amount: Number(data.amount.value), full_day: full,
      included_km: whole("included_km"), extra_km_rate: whole("extra_km_rate"),
      included_hours: whole("included_hours"), extra_hour_rate: whole("extra_hour_rate"),
      quote_note: data.quote_note.value.trim() || null,
      email_customer: emailing,
      passengers: Number(data.passengers.value),
    });
    filter = "quoted";
    return emailing ? "Quote saved and emailed." : "Quote saved. Now send the link to the customer.";
  });
  form.elements.quote_note.value = q.quote_note || "";
  form.elements.full_day.addEventListener("change", (event) => {
    terms.hidden = !event.target.checked;
    const amount = form.elements.amount;
    if (event.target.checked && !amount.value) amount.value = FULL_DAY.amount;
  });
}

function enquiryForm() {
  const options = (map) => Object.entries(map).map(([value, text]) => el("option", { value, text }));
  const source = field("Came in by", "source", { tag: "select" });
  source.lastChild.append(...options({ whatsapp: "WhatsApp", phone: "Phone", email: "Email" }));
  const service = field("Service", "request_type", { tag: "select" });
  service.lastChild.append(...options(SERVICES));

  showForm("Add enquiry", [
    el("div", { class: "grid" }, source, service,
      field("Name", "contact_name", { required: true, maxlength: 100 }),
      field("Phone", "phone", { required: true, inputmode: "tel" }),
      field("Email (optional)", "email", { type: "email" }),
      field("Passengers", "passengers", { type: "number", min: 1, max: 500, required: true }),
      field("Pick-up", "pickup", { required: true, maxlength: 100 }),
      field("Drop-off", "dropoff", { required: true, maxlength: 100 }),
      field("Date and time (optional)", "travel_date", { type: "datetime-local" })),
    checkbox("Return trip", "return_trip", false),
    field("Notes (optional)", "notes", { tag: "textarea", rows: 2, maxlength: 1000 }),
  ], "Save enquiry", async (f) => {
    const data = f.elements;
    await api("/operator/quote-requests", {
      source: data.source.value, request_type: data.request_type.value,
      contact_name: data.contact_name.value.trim(), phone: data.phone.value.replace(/[\s()-]/g, ""),
      email: data.email.value.trim() || null, passengers: Number(data.passengers.value),
      pickup: data.pickup.value.trim(), dropoff: data.dropoff.value.trim(),
      travel_date: data.travel_date.value || null, return_trip: data.return_trip.checked,
      notes: data.notes.value.trim() || null,
    });
    filter = "new";
    return "Enquiry saved.";
  });
}

$("login").addEventListener("submit", (event) => {
  event.preventDefault();
  sessionStorage.setItem("key", $("key").value.trim());
  $("key").value = "";
  load();
});
$("refresh").addEventListener("click", load);
$("add").addEventListener("click", enquiryForm);
$("bank").addEventListener("click", bankForm);
$("signout").addEventListener("click", () => { signOut(); say(""); });
if (sessionStorage.getItem("key")) load();
