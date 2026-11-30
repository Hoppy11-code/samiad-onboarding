"""What happens to each booking on every run. See the build spec, "End-to-end flows".

Every write (Xero, HubSpot, SharePoint, email) goes through `self.write()`, so
shadow mode can run the whole thing for real while changing nothing.
"""
from __future__ import annotations

import logging
import os
import re
import traceback
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

from . import documents as docs
from . import emails
from .clients.hubspot import DEAL_FEE_FIELDS, DEAL_PROPS, HubSpot
from .clients.microsoft import Graph, Teams
from .clients.xero import Xero, invoice_line_signature
from .config import Settings
from .rules import (Action, Basis, BlockedError, Chain, Line, Student, ZERO, PIPELINE_MINISTAY,
                    B2B_PIPELINES, billing_basis, booking_lines, decide, half_paid, money,
                    payment_status, total_of)
from .store import Store

log = logging.getLogger("samiad")
ONE_HOUR = timedelta(hours=1)


def _safe(name: str) -> str:
    """SharePoint won't take  \" * : < > ? / \\ |  in names."""
    return re.sub(r'[\\/:*?"<>|#%]+', "-", name).strip(" .") or "Unnamed"


def pre_arrival_links(ministay: bool) -> dict:
    """Links for the 50% email. Ministay has its own pre-arrival pack and never
    falls back to the summer one; the English test is shared unless overridden."""
    pre = "MINISTAY_" if ministay else ""
    test = os.environ.get("ENGLISH_TEST_URL", "")
    if ministay:
        test = os.environ.get("MINISTAY_ENGLISH_TEST_URL", test)
    return {"pre_arrival_guide_url": os.environ.get(f"{pre}PRE_ARRIVAL_GUIDE_URL", ""),
            "pre_arrival_page_url": os.environ.get(f"{pre}PRE_ARRIVAL_PAGE_URL", ""),
            "english_test_url": test}


def lines_signature(lines) -> list[tuple[str, str]]:
    return sorted((" ".join(l.description.split()), str(l.amount)) for l in lines)


def lines_hash(lines) -> str:
    import hashlib
    return hashlib.sha256(repr(lines_signature(lines)).encode()).hexdigest()[:16]


def OWN_NUMBER(deal_id: str, number: str) -> bool:
    """Invoice numbers this service creates for a deal: 123, 123-1, 123-CN1."""
    return re.fullmatch(rf"{deal_id}(-(CN)?\d+)?", number) is not None


def _year(value) -> str | None:
    """HubSpot number fields arrive as '2027' or '2027.0'."""
    if value in (None, ""):
        return None
    try:
        return str(int(float(value)))
    except ValueError:
        return None


def _sig(e) -> str:
    """An error's signature for 'alert once': without the ids, dates and times that change each run."""
    return re.sub(r"[0-9a-f]{8}-[0-9a-f-]{27,}|\d+", "#", str(e))[:120]


def _hs_time(value) -> datetime | None:
    if not value:
        return None
    s = str(value)
    if s.isdigit():
        return datetime.fromtimestamp(int(s) / 1000, tz=timezone.utc)
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


class Service:
    def __init__(self, settings: Settings, hubspot: HubSpot, xero: Xero, graph: Graph,
                 teams: Teams, store: Store, now: datetime | None = None):
        self.s, self.hs, self.xero, self.graph, self.teams, self.store = (
            settings, hubspot, xero, graph, teams, store)
        self.now = now or datetime.now(timezone.utc)
        self.summary: list[str] = []

    # ------------------------------------------------------------------
    # plumbing
    # ------------------------------------------------------------------
    def write(self, deal_id: str, what: str, fn, *args, **kwargs):
        """Do a write, or in shadow mode just record what would have happened."""
        self.store.log(deal_id, what, {"args": [str(a)[:200] for a in args]}, shadow=self.s.shadow_mode)
        if self.s.shadow_mode:
            log.info("[shadow] %s %s", deal_id, what)
            return None
        return fn(*args, **kwargs)

    # state is kept separately in shadow mode, so a shadow trial never changes live behaviour
    def sget(self, key: str, default=None):
        return self.store.get(("shadow:" if self.s.shadow_mode else "") + key, default)

    def sset(self, key: str, value) -> None:
        self.store.set(("shadow:" if self.s.shadow_mode else "") + key, value)

    def once(self, key: str, signature: str) -> bool:
        """True the first time a (key, signature) pair is seen: stops hourly repeats."""
        if self.sget(f"once:{key}") == signature:
            return False
        self.sset(f"once:{key}", signature)
        return True

    def alert(self, deal_id: str, title: str, lines: list[str], once_sig: str | None = None,
              links: list[tuple[str, str]] = ()):
        if once_sig is not None and not self.once(f"alert:{deal_id}:{title}", once_sig):
            return
        link = ("Open deal", self.deal_url(deal_id)) if deal_id else None
        try:
            self.teams.post(title, lines, link, links=list(links))
        except Exception:  # never let a Teams hiccup stop the run
            log.exception("Teams post failed")

    def announce(self, ctx: "Ctx", done: str, target: Decimal, chain: Chain | None, created: bool):
        """Tell HQ a booking was invoiced or changed: what happened, the Xero check, and the files."""
        n = len(ctx.students)
        lines = [f"{ctx.customer} · {n} student{'s' if n != 1 else ''} · £{target} ({ctx.basis.value})",
                 f"Xero: {done}"]
        if chain is None:
            lines.append("Trial run: nothing was actually created in Xero, SharePoint or email.")
        elif chain.invoiced == target:
            lines.append(f"✅ Checked in Xero: this booking's invoices now total £{chain.invoiced}, "
                         "matching HubSpot.")
        else:
            lines.append(f"⚠️ Xero shows £{chain.invoiced} for this booking but HubSpot says £{target}. "
                         "Please check Xero.")
        pending = (self._pending_dir() / _safe(ctx.deal_id)).exists()
        lines.append("Documents: SharePoint wouldn't take them yet; they'll be saved to the booking's folder "
                     "automatically once it does." if chain is not None and pending else
                     "Documents: Confirmation & Invoice (Word + PDF) and visa letters (Word) are in the "
                     "booking's folder." if chain is not None else
                     f"Documents: saved on the trial computer in data/shadow/{ctx.deal_id}.")
        lines.append(f"Emailed to {ctx.owner['name']} with the PDF; Xero emailed the invoice and payment link.")
        title = (f"{'TRIAL - ' if chain is None else ''}"
                 f"{'Booking invoiced' if created else 'Booking updated'}: {ctx.name}")
        folder = self.folder_url(ctx)
        self.alert(ctx.deal_id, title, lines,
                   links=[("Open documents folder", folder)] if folder else [])

    def deal_url(self, deal_id: str) -> str:
        return f"https://app-eu1.hubspot.com/contacts/{self.s.hubspot_portal_id}/record/0-3/{deal_id}"

    def set_status(self, deal_id: str, status: str):
        key = f"status:{deal_id}"
        if self.sget(key) == status:
            return
        self.sset(key, status)
        self.write(deal_id, f"status: {status}", self.hs.update, "deals", deal_id,
                   {"samiad_status": status[:250]})

    # ------------------------------------------------------------------
    # the hourly run
    # ------------------------------------------------------------------
    def run(self) -> None:
        try:
            self.retry_pending_uploads()
        except Exception:
            log.exception("retrying pending uploads failed")
        retry_unsent = {k.split(":", 1)[1] for k in self.store.keys("unsent:") if self.store.get(k)} \
            if not self.s.shadow_mode and hasattr(self.store, "keys") else set()
        for d in sorted(self.s.resend_deals):   # one-off re-sends asked for in Railway Variables
            if not self.sget(f"resent:{d}"):
                try:
                    log.info(self.queue_resend(d))
                    retry_unsent.add(d)
                except Exception:
                    log.exception("couldn't queue re-send for %s", d)
                self.sset(f"resent:{d}", True)
        cursor = _hs_time(self.sget("cursor")) or (self.now - timedelta(hours=2))
        quiet_until = self.now - timedelta(minutes=10)  # leave half-finished edits alone
        window = cursor - timedelta(minutes=15)
        retry: set[str] = set(self.sget("deferred", [])) | retry_unsent  # waiting, blocked, errored, unsent
        from_hubspot: set[str] = set()
        from_xero: set[str] = set()

        # 0. student sync: changed students -> their deals
        for c in self.hs.students_modified_since(window):
            modified = _hs_time(c["properties"].get("lastmodifieddate"))
            if modified and modified > quiet_until:
                retry.update(self.hs.contact_deals(c["id"]))   # look again next run
                continue
            from_hubspot.update(self.hs.contact_deals(c["id"]))

        # deals changed directly (stage moved to Closed Won, approve ticked, agent basis etc.)
        for d in self.hs.closed_won_deals_modified_since(window):
            from_hubspot.add(d["id"])
        # agents whose billing basis was just set: re-check their blocked deals (already in retry)

        # payments: Xero invoices changed since last run -> their deals
        for inv in self.xero.invoices_modified_since(window):
            m = re.match(r"^(\d{9,13})(?:-(?:CN)?\d+)?$", inv.get("InvoiceNumber", ""))
            if m:
                from_xero.add(m.group(1))

        next_retry: set[str] = set()
        for deal_id in sorted(retry | from_hubspot | from_xero):
            try:
                result = self.process(deal_id, xero_changed=deal_id in from_xero)
                if result in ("defer", "blocked"):
                    next_retry.add(deal_id)
                self.sset(f"errors:{deal_id}", 0)
            except Exception as e:
                log.exception("deal %s failed", deal_id)
                self.store.log(deal_id, "error", traceback.format_exc()[-2000:], self.s.shadow_mode)
                n = (self.sget(f"errors:{deal_id}") or 0) + 1
                self.sset(f"errors:{deal_id}", n)
                if n < 6:
                    next_retry.add(deal_id)
                self.alert(deal_id, "Booking automation hit an error",
                           [f"Deal {deal_id}: {str(e)[:300]}",
                            "It will retry next hour." if n < 6 else "Gave up after 6 tries: needs a person."],
                           once_sig=f"{_sig(e)}:{n >= 6}")
        self.sset("deferred", sorted(next_retry))
        self.sset("cursor", quiet_until.isoformat())

    # ------------------------------------------------------------------
    # one booking
    # ------------------------------------------------------------------
    def process(self, deal_id: str, xero_changed: bool = True) -> str | None:
        if self.s.only_deals and deal_id not in self.s.only_deals:
            return None  # testing: only the listed deals
        deal = self.hs.get("deals", deal_id, DEAL_PROPS)
        p = deal["properties"]
        name = p.get("dealname") or deal_id
        managed = (p.get("samiad_managed") or "").lower() == "true"

        if p.get("dealstage") not in self.hs.closed_won_stages():
            if managed:
                self.alert(deal_id, "Invoiced booking is no longer Closed Won",
                           [f"{name}: the deal was moved out of Closed Won after it was invoiced. "
                            "Nothing has been changed in Xero; please check."], once_sig=p.get("dealstage"))
            return None
        if (p.get("samiad_status") or "").startswith("Not managed") or \
                (self.sget(f"status:{deal_id}") or "").startswith("Not managed"):
            return None

        # safeguard: only act once the deal has sat at Closed Won for an hour
        entered = _hs_time(p.get("hs_v2_date_entered_current_stage")) or _hs_time(p.get("closedate"))
        if not managed and (entered is None or self.now - entered < ONE_HOUR):
            return "defer"

        # everything below up to the Xero reads uses HubSpot only
        contacts = self.hs.deal_contacts(deal_id)
        students = [Student(c["id"], dict(c["properties"])) for c in contacts
                    if (c["properties"].get("contact_type") or "") == "Student"]
        parent = next((c for c in contacts if (c["properties"].get("contact_type") or "").startswith("Parent")), None)
        company = self.hs.deal_primary_company(deal_id)
        pipeline = p.get("pipeline") or ""
        b2b = pipeline in B2B_PIPELINES
        for st in students:
            st.props["_nights"] = docs.nights(st)

        # only this season's bookings: Visiting year must say the season on the deal AND on every
        # student. Anything else is left alone, so older deals are never invoiced by mistake.
        season = self.s.season_label
        if _year(p.get("visiting_year")) != season:
            return None
        student_years = [_year(st.p("visiting_year")) for st in students]

        try:
            wrong = [st.name for st, y in zip(students, student_years) if y != season]
            if wrong:
                raise BlockedError(f"Visiting year on {', '.join(wrong)} isn't {season} "
                                   "(blank, or an old student record is attached)")
            if students and not all(docs.parse_date(st.p("arrival_dats")) for st in students):
                raise BlockedError("A student has no arrival date")
            basis = billing_basis(pipeline, (company or {}).get("properties", {}).get("billing_basis"))
            if b2b and not company:
                raise BlockedError("No agent company is attached to this deal")
            if not b2b and not parent:
                raise BlockedError("No Parent / Guardian contact is attached to this deal")
            lines = booking_lines(students, basis)
            owner = self.hs.owner(p.get("hubspot_owner_id")) if p.get("hubspot_owner_id") else None
            if not owner or not owner.get("email"):
                raise BlockedError("The deal has no owner")
            if self.s.test_email_to:  # testing: everything goes to one inbox
                owner = {**owner, "email": self.s.test_email_to}
        except BlockedError as e:
            self.set_status(deal_id, f"Blocked: {e}")
            self.alert(deal_id, "Booking can't be invoiced yet", [f"{name}: {e}"], once_sig=str(e))
            return "blocked"

        # skip the Xero reads when nothing that matters has changed (saves the daily API budget)
        fingerprint = "|".join([basis.value, p.get("approve_change") or "", p.get("dealstage") or "",
                                *[f"{l.description}={l.amount}" for l in lines]])
        if managed and not xero_changed and self.sget(f"fp:{deal_id}") == fingerprint \
                and not self.sget(f"unsent:{deal_id}"):
            return None

        # cutover: never touch bookings invoiced before switch-on
        if not managed:
            foreign = [n for n in self.xero.any_invoice_for_deal(deal_id) if not OWN_NUMBER(deal_id, n)]
            if foreign:
                self.set_status(deal_id, "Not managed - invoiced before switch-on ("
                                + ", ".join(foreign[:3]) + ")")
                return None

        customer = (company["properties"].get("name") if b2b else
                    f"{parent['properties'].get('firstname') or ''} {parent['properties'].get('lastname') or ''}".strip())
        agent_emails = [c["properties"]["email"] for c in contacts
                        if (c["properties"].get("contact_type") or "").startswith("Agent") and c["properties"].get("email")]
        ctx = Ctx(deal_id, name, p, basis, students, lines, company, parent, b2b, customer, owner,
                  pipeline == PIPELINE_MINISTAY, agent_emails)

        # Rule 0: the deal's fee fields are the sum of its students' (HubSpot then works out the
        # deal's net/gross "Calculated" totals itself; those refuse writes). invoice_amount is ours.
        target = total_of(lines)
        updates = {}
        for student_prop, deal_prop in DEAL_FEE_FIELDS.items():
            val = sum((money(s.p(student_prop)) for s in students), ZERO)
            if money(p.get(deal_prop)) != val:
                updates[deal_prop] = str(val)
        if money(p.get("invoice_amount")) != target:
            updates["invoice_amount"] = str(target)
        if updates:
            try:
                self.write(deal_id, f"deal fees from students {updates}", self.hs.update, "deals",
                           deal_id, updates)
            except Exception as e:
                self.alert(deal_id, "Couldn't update deal totals",
                           [f"{name}: {str(e)[:200]}", "Invoicing carried on using the students' fees."],
                           once_sig=_sig(e))

        chain, raw = self.xero.chain(deal_id)
        if chain.base is None and (managed or chain.docs):
            # we invoiced this before, but the base invoice is gone (voided/deleted): don't recreate
            self.set_status(deal_id, "Blocked: base invoice missing or voided in Xero")
            self.alert(deal_id, "Invoice missing in Xero",
                       [f"{name}: invoice {deal_id} was voided or deleted in Xero.",
                        "Nothing new has been created. Please check and re-raise by hand if needed."],
                       once_sig="no-base")
            return None
        base_match = True
        if chain.base:
            base_match = invoice_line_signature(raw[chain.base.number]) == lines_signature(lines)
        decision = decide(chain, lines, self.s.approval_threshold, base_lines_match=base_match)

        # stop a Xero quirk turning into an hourly "REVISED" loop
        if decision.action is Action.EDIT_BASE and not decision.void_topups and \
                self.sget(f"edited:{deal_id}") == fingerprint:
            self.alert(deal_id, "Invoice lines won't match", [
                f"{name}: invoice {deal_id} was edited but Xero still shows different lines.",
                "No further changes or emails will be sent until someone checks it."], once_sig=fingerprint)
            return None

        # approval is tied to one specific change
        sig = f"{decision.action.value}:{decision.amount}"
        ticked = (p.get("approve_change") or "").lower() == "true"
        approved = ticked and self.sget(f"pending:{deal_id}") == sig
        if ticked and not approved:
            self.write(deal_id, "clear stale approval tick", self.hs.update, "deals", deal_id,
                       {"approve_change": "false"})
            if decision.needs_approval:
                self.alert(deal_id, "Approval cleared - the change has moved on",
                           [f"{name}: the tick was for a different change. Now needed: "
                            f"{decision.action.value} of £{decision.amount}. Please tick again."], once_sig=sig)
        if decision.needs_approval and not approved:
            self.sset(f"pending:{deal_id}", sig)
            self.set_status(deal_id, f"Waiting for approval: {decision.action.value} £{decision.amount}")
            self.alert(deal_id, "Booking change needs approval",
                       [f"{name}: {decision.action.value} of £{decision.amount}.",
                        *[f"Why: {r}" for r in decision.reasons],
                        "To approve, tick 'Approve change' on the deal. It goes through on the next run."],
                       once_sig=sig)
            return "blocked"

        changed = decision.action is not Action.NONE
        done = ""
        if decision.action is Action.CREATE_BASE:
            done = self.create_base(ctx, target)
        elif decision.action is Action.EDIT_BASE:
            done = self.edit_base(ctx, chain, raw, decision)
            self.sset(f"edited:{deal_id}", fingerprint)
        elif decision.action is Action.TOP_UP:
            done = self.top_up(ctx, chain, decision.amount)
        elif decision.action is Action.CREDIT:
            done = self.credit(ctx, chain, raw, decision.amount)

        if changed:
            self.sset(f"pending:{deal_id}", None)
            if approved:
                self.write(deal_id, "clear approval", self.hs.update, "deals", deal_id, {"approve_change": "false"})
            if not self.s.shadow_mode:
                chain, raw = self.xero.chain(deal_id)  # read back: proves what Xero now holds
            self.announce(ctx, done, target, None if self.s.shadow_mode else chain,
                          created=decision.action is Action.CREATE_BASE)

        unsent = self.sget(f"unsent:{deal_id}")
        if not changed and unsent:
            self.send_out(ctx, Decimal(unsent["total"]), unsent.get("revised"),
                          tuple(unsent["invoice"]) if unsent.get("invoice") else None)
            self.alert(deal_id, f"Confirmation sent (delayed): {name}",
                       [f"{ctx.customer}: the confirmation and invoice emails that didn't go out "
                        f"earlier have now been sent to {ctx.owner['name']}."])

        self.payments(ctx, chain)
        self.sset(f"fp:{deal_id}", fingerprint)
        if not (self.sget(f"status:{deal_id}") or "").startswith("OK"):
            self.set_status(deal_id, "OK")
        return None

    # ------------------------------------------------------------------
    # Xero actions
    # ------------------------------------------------------------------
    def xero_contact(self, ctx: "Ctx") -> str:
        if ctx.b2b:
            rec, obj = ctx.company, "companies"
        else:
            rec, obj = ctx.parent, "contacts"
        existing = rec["properties"].get("xero_contact_id") or ""
        if self.s.shadow_mode:
            return existing or "shadow-contact"
        acct = f"HS-{'C' if ctx.b2b else 'P'}-{rec['id']}"
        if ctx.b2b:
            emails, domain = ctx.agent_emails, rec["properties"].get("domain") or ""
        else:
            emails, domain = [rec["properties"].get("email") or ""], ""
        cid = self.xero.find_or_create_contact(ctx.customer, existing, acct,
                                               emails=[e for e in emails if e], domain=domain)
        if cid != existing:
            self.hs.update(obj, rec["id"], {"xero_contact_id": cid})
        return cid

    def send_xero_invoice_to_owner(self, ctx: "Ctx", contact_id: str, invoice_id: str):
        self.write(ctx.deal_id, f"set Xero contact email to {ctx.owner['email']}",
                   self.xero.set_contact_email, contact_id, ctx.owner["email"])
        self.write(ctx.deal_id, "Xero emails invoice to deal owner", self.xero.email_invoice, invoice_id)

    def send_out(self, ctx: "Ctx", total: Decimal, revised: str | None, invoice: tuple | None):
        """Documents + salesperson email + Xero's invoice email. Remembered until it has all gone,
        so if anything fails part-way it is finished on a later run instead of being lost."""
        key = f"unsent:{ctx.deal_id}"
        self.sset(key, {"total": str(total), "revised": revised, "invoice": list(invoice) if invoice else None})
        self.file_and_send_confirmation(ctx, total, revised=revised)
        if invoice:
            self.send_xero_invoice_to_owner(ctx, *invoice)
        self.sset(key, None)

    def queue_resend(self, deal_id: str) -> str:
        """Re-send the confirmation and the Xero invoice email for a booking (e.g. after a failure
        before this safety net existed). Goes out on the deal's next run."""
        chain, raw = self.xero.chain(deal_id)
        if chain.base is None:
            return f"{deal_id}: no invoice in Xero, nothing to re-send"
        latest = [chain.base, *chain.topups][-1]
        inv = raw[latest.number]
        self.sset(f"unsent:{deal_id}", {"total": str(chain.invoiced), "revised": None,
                                        "invoice": [inv["Contact"]["ContactID"], inv["InvoiceID"]]})
        return f"{deal_id}: queued confirmation £{chain.invoiced} + Xero email for invoice {latest.number}"

    def create_base(self, ctx: "Ctx", target: Decimal):
        contact_id = self.xero_contact(ctx)
        due = date.today() + timedelta(days=self.s.payment_terms_days)
        inv = self.write(ctx.deal_id, f"create invoice {ctx.deal_id} £{target}", self.xero.create_invoice,
                         contact_id=contact_id, number=ctx.deal_id, reference=ctx.name, lines=ctx.lines,
                         codes=self.s.account_codes, ministay=ctx.ministay, due=due,
                         idem=f"create-{ctx.deal_id}")
        self.write(ctx.deal_id, "mark deal managed", self.hs.update, "deals", ctx.deal_id, {
            "samiad_managed": "true", "xero_invoice_number": ctx.deal_id,
            "invoiced_date": date.today().isoformat(), "invoice_amount": str(target)})
        self.send_out(ctx, target, None, (contact_id, inv["InvoiceID"]) if inv else None)
        done = f"Invoice {ctx.deal_id} created for £{target} ({ctx.basis.value})."
        self.note(ctx, done)
        return done

    def edit_base(self, ctx: "Ctx", chain: Chain, raw: dict, decision):
        for num in decision.void_topups:
            self.write(ctx.deal_id, f"void unpaid top-up {num}", self.xero.void_invoice, raw[num]["InvoiceID"])
        base = raw[chain.base.number]
        self.write(ctx.deal_id, f"edit invoice {chain.base.number} to £{decision.amount}",
                   self.xero.replace_invoice_lines, base["InvoiceID"], ctx.lines, self.s.account_codes,
                   ctx.ministay, f"edit-{ctx.deal_id}-{lines_hash(ctx.lines)}")
        reason = f"invoice updated from £{chain.invoiced} to £{decision.amount}"
        self.send_out(ctx, decision.amount, reason, (base["Contact"]["ContactID"], base["InvoiceID"]))
        done = f"Invoice {chain.base.number} edited: {reason}."
        self.note(ctx, done)
        return done

    def top_up(self, ctx: "Ctx", chain: Chain, amount: Decimal):
        number = chain.next_number(credit=False)
        contact_id = self.xero_contact(ctx)
        line = Line(f"{ctx.name} - booking change {date.today():%d %b %Y}", amount, "topup", "")
        inv = self.write(ctx.deal_id, f"create top-up {number} £{amount}", self.xero.create_invoice,
                         contact_id=contact_id, number=number, reference=ctx.name, lines=[line],
                         codes={**self.s.account_codes, "topup": self.s.account_codes[
                             "course_ministay" if ctx.ministay else "topup"]},
                         ministay=ctx.ministay, due=date.today() + timedelta(days=self.s.payment_terms_days),
                         idem=f"topup-{number}")
        reason = f"price up £{amount}, top-up invoice {number}"
        self.send_out(ctx, chain.invoiced + amount, reason, (contact_id, inv["InvoiceID"]) if inv else None)
        done = f"Top-up invoice {number} raised for £{amount}."
        self.note(ctx, done)
        return done

    def credit(self, ctx: "Ctx", chain: Chain, raw: dict, amount: Decimal):
        number = chain.next_number(credit=True)
        contact_id = self.xero_contact(ctx)
        cn = self.write(ctx.deal_id, f"create credit note {number} £{amount}", self.xero.create_credit_note,
                        contact_id=contact_id, number=number, reference=ctx.name,
                        description=f"{ctx.name} - booking change {date.today():%d %b %Y}", amount=amount,
                        code=self.s.account_codes["course_ministay" if ctx.ministay else "course"],
                        idem=f"credit-{number}")
        remaining = amount
        for doc in [chain.base, *chain.topups]:
            if remaining <= ZERO or doc is None:
                break
            due = money(raw[doc.number].get("AmountDue"))
            take = min(due, remaining)
            if take > ZERO and cn:
                self.write(ctx.deal_id, f"allocate £{take} of {number} to {doc.number}",
                           self.xero.allocate_credit, cn["CreditNoteID"], raw[doc.number]["InvoiceID"], take)
            remaining -= take
        if remaining > ZERO:
            self.alert(ctx.deal_id, "Refund due", [
                f"{ctx.name}: credit note {number} for £{amount} leaves £{remaining} overpaid.",
                "A refund (or carrying it forward) needs a person to arrange."], once_sig=number)
        reason = f"price down £{amount}, credit note {number}"
        self.send_out(ctx, chain.invoiced - amount, reason, None)
        done = f"Credit note {number} raised for £{amount}."
        self.note(ctx, done)
        return done

    def note(self, ctx: "Ctx", text: str):
        self.write(ctx.deal_id, "note on deal", self.hs.add_deal_note, ctx.deal_id, f"[Automation] {text}")

    # ------------------------------------------------------------------
    # documents
    # ------------------------------------------------------------------
    def folder(self, ctx: "Ctx") -> str:
        group = _safe(ctx.customer) if ctx.b2b else "B2C"
        return f"{self.s.sharepoint_folder}/{group}/{_safe(ctx.name)} - {ctx.deal_id}"

    def next_version(self, ctx: "Ctx", kind: str) -> int:
        key = f"ver:{ctx.deal_id}:{kind}"
        v = (self.sget(key) or 0) + 1
        self.sset(key, v)
        return v

    def booking_docs(self, ctx: "Ctx", total: Decimal, received=ZERO, outstanding=ZERO) -> docs.BookingDocs:
        return docs.BookingDocs(ctx.deal_id, ctx.name, ctx.basis, ctx.students, ctx.customer,
                                ctx.owner["name"], ctx.owner["email"], total, received, outstanding)

    def save(self, ctx: "Ctx", filename: str, data: bytes):
        """File a document in the booking's folder. If SharePoint refuses (full, down), the file is
        kept on the service's disk and retried every run, so emails never wait on SharePoint."""
        folder = self.folder(ctx)
        if self.s.shadow_mode:
            out = self.s.data_dir / "shadow" / _safe(ctx.deal_id)
            out.mkdir(parents=True, exist_ok=True)
            (out / filename).write_bytes(data)
        try:
            self.write(ctx.deal_id, f"upload {filename}", self._upload, folder, filename, data)
        except Exception as e:
            log.exception("upload of %s for %s failed; kept for retry", filename, ctx.deal_id)
            self._keep_for_retry(ctx.deal_id, folder, filename, data)
            self.alert(ctx.deal_id, "Couldn't save documents to SharePoint", [
                f"{ctx.name}: {str(e)[:200]}",
                "Emails still went out with the PDF attached. The files are kept safe and will be saved "
                "to the booking folder automatically once SharePoint accepts them."], once_sig=_sig(e))

    def _pending_dir(self):
        return self.s.data_dir / "pending_uploads"

    def _keep_for_retry(self, deal_id, folder, filename, data):
        d = self._pending_dir() / _safe(deal_id)
        d.mkdir(parents=True, exist_ok=True)
        (d / "_folder.txt").write_text(folder)
        (d / filename).write_bytes(data)

    def retry_pending_uploads(self):
        root = self._pending_dir()
        if self.s.shadow_mode or not root.exists():
            return
        for d in sorted(p for p in root.iterdir() if p.is_dir()):
            folder = (d / "_folder.txt").read_text()
            try:
                for f in sorted(d.iterdir()):
                    if f.name != "_folder.txt":
                        self.write(d.name, f"upload {f.name} (retry)", self._upload, folder, f.name, f.read_bytes())
                        f.unlink()
            except Exception as e:
                log.warning("pending uploads for %s still failing: %s", d.name, e)
                continue
            (d / "_folder.txt").unlink()
            d.rmdir()
            self.alert(d.name, "Documents saved to SharePoint",
                       [f"Deal {d.name}: the documents that couldn't be saved earlier are now in the folder."])

    def _upload(self, folder, filename, data):
        self.graph.ensure_folder(folder)
        return self.graph.upload(folder, filename, data)

    def file_and_send_confirmation(self, ctx: "Ctx", total: Decimal, revised: str | None):
        b = self.booking_docs(ctx, total)
        v = self.next_version(ctx, "confirmation")
        stem = f"Confirmation & Invoice v{v} - {_safe(ctx.name)}"
        word = docs.confirmation_docx(b)
        pdf = docs.to_pdf(word)
        self.save(ctx, f"{stem}.docx", word)
        self.save(ctx, f"{stem}.pdf", pdf)
        # visa letters: Word only, ready for edits or early sending from Teams
        vv = self.next_version(ctx, "visa")
        for i, st in enumerate(ctx.students):
            self.save(ctx, f"Visa Letter v{vv} - {_safe(st.name)}.docx",
                      docs.visa_docx(b, i, ministay=ctx.ministay))
        html = emails.render("confirmation.html", owner_first=ctx.owner["name"].split(" ")[0],
                             deal_name=ctx.name, deal_id=ctx.deal_id, customer_name=ctx.customer,
                             total=docs.gbp(total), basis=ctx.basis.value, revised=bool(revised),
                             reason=revised, folder_url=self.folder_url(ctx), folder_name=self.folder(ctx))
        subject = f"{'REVISED ' if revised else ''}Confirmation & invoice - {ctx.name} ({ctx.deal_id})"
        self.write(ctx.deal_id, f"email confirmation to {ctx.owner['email']}", self.graph.send_mail,
                   self.s.mail_from, [ctx.owner["email"]], subject, html, [(f"{stem}.pdf", pdf)])

    def folder_url(self, ctx: "Ctx") -> str:
        if self.s.shadow_mode:
            return ""
        return self.graph.folder_url(self.folder(ctx))

    # ------------------------------------------------------------------
    # payments, receipts and the 50% pack
    # ------------------------------------------------------------------
    def payments(self, ctx: "Ctx", chain: Chain):
        if chain.base is None:
            return
        p = ctx.props
        status = payment_status(chain).value
        paid, outstanding = chain.paid, chain.outstanding
        last_paid = money(self.sget(f"paid:{ctx.deal_id}", p.get("total_paid")))
        updates = {}
        if money(p.get("total_paid")) != paid:
            updates["total_paid"] = str(paid)
        # remaining_balance is a HubSpot calculated property (it rejects writes), so it isn't set here
        if (p.get("payment_status") or "") != status:
            updates["payment_status"] = status
        if updates:
            self.write(ctx.deal_id, f"payment fields {updates}", self.hs.update, "deals", ctx.deal_id, updates)

        if paid > last_paid:
            b = self.booking_docs(ctx, chain.invoiced, paid, outstanding)
            word = docs.receipt_docx(b)
            pdf = docs.to_pdf(word)
            stem = f"Receipt {date.today():%Y-%m-%d} - {_safe(ctx.name)}"
            self.save(ctx, f"{stem}.docx", word)
            self.save(ctx, f"{stem}.pdf", pdf)
            html = emails.render("receipt.html", owner_first=ctx.owner["name"].split(" ")[0],
                                 deal_name=ctx.name, deal_id=ctx.deal_id, customer_name=ctx.customer,
                                 received=docs.gbp(paid), outstanding=docs.gbp(outstanding))
            self.write(ctx.deal_id, f"email receipt to {ctx.owner['email']}", self.graph.send_mail,
                       self.s.mail_from, [ctx.owner["email"]], f"Receipt - {ctx.name} ({ctx.deal_id})",
                       html, [(f"{stem}.pdf", pdf)])
            self.sset(f"paid:{ctx.deal_id}", str(paid))

        if half_paid(chain) and not p.get("visa_pack_sent_date") and not self.sget(f"visa:{ctx.deal_id}"):
            self.send_visa_pack(ctx, chain)

    def send_visa_pack(self, ctx: "Ctx", chain: Chain):
        folder = self.folder(ctx)
        vv = self.sget(f"ver:{ctx.deal_id}:visa") or 1
        b = self.booking_docs(ctx, chain.invoiced)
        words = []
        for i, st in enumerate(ctx.students):
            fname = f"Visa Letter v{vv} - {_safe(st.name)}.docx"
            word = None if self.s.shadow_mode else self.graph.download(folder, fname)  # staff edits win
            words.append((fname, word or docs.visa_docx(b, i, ministay=ctx.ministay)))
        missing = [f for f, w in words if docs.MINISTAY_ADDRESS_PLACEHOLDER in docs.docx_text(w)]
        if missing:
            self.alert(ctx.deal_id, "Ministay visa letters need the address", [
                f"{ctx.name} has reached 50% but {len(missing)} visa letter(s) still say "
                f"{docs.MINISTAY_ADDRESS_PLACEHOLDER}.",
                "Type the address into the Word file(s) in Teams; the pack goes out on the next run."],
                once_sig=str(len(missing)))
            return
        attachments = [(f.replace(".docx", ".pdf"), docs.to_pdf(w)) for f, w in words]
        html = emails.render("fifty_percent.html", owner_first=ctx.owner["name"].split(" ")[0],
                             deal_name=ctx.name, deal_id=ctx.deal_id, customer_name=ctx.customer,
                             received=docs.gbp(chain.paid), total=docs.gbp(chain.invoiced),
                             visa_count=len(attachments),
                             **pre_arrival_links(ctx.ministay))
        self.write(ctx.deal_id, f"email visa pack to {ctx.owner['email']}", self.graph.send_mail,
                   self.s.mail_from, [ctx.owner["email"]],
                   f"Visa letters & pre-arrival - {ctx.name} ({ctx.deal_id})", html, attachments)
        self.sset(f"visa:{ctx.deal_id}", date.today().isoformat())  # before anything else can fail
        self.write(ctx.deal_id, "set visa_pack_sent_date", self.hs.update, "deals", ctx.deal_id,
                   {"visa_pack_sent_date": date.today().isoformat()})
        self.note(ctx, "50% paid: visa letters and pre-arrival pack emailed to the deal owner.")


class Ctx:
    """Everything known about one booking during a run."""

    def __init__(self, deal_id, name, props, basis, students, lines, company, parent, b2b,
                 customer, owner, ministay, agent_emails=()):
        self.deal_id, self.name, self.props, self.basis = deal_id, name, props, basis
        self.students, self.lines, self.company, self.parent = students, lines, company, parent
        self.b2b, self.customer, self.owner, self.ministay = b2b, customer, owner, ministay
        self.agent_emails = list(agent_emails)  # the agent's people on the deal: helps find their Xero contact
