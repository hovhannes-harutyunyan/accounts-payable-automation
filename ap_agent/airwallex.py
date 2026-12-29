"""Sandbox-only Airwallex feasibility probe. All transfer writes use a Day 1 approval."""

from . import offline
import json
import re
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from urllib.parse import urlencode

from .database import WorkflowError


HOST = "api.sandbox.airwallex.com"
API_VERSION = "2024-09-27"
COMPANY = "Sandbox Papier GmbH"
NUMBER = "SANDBOX-EUR-001"
# Synthetic account number, German bank code and ISO 13616 check digits.
_bban = "37040044" + "0000000071"
IBAN = f"DE{98 - int(_bban + '131400') % 97:02d}{_bban}"
AMOUNT_MINOR = 1000
SIMULATIONS = ("PROCESSING", "SENT", "PAID", "FAILED", "CANCELLED", "OVERDUE")


class ProviderError(RuntimeError):
    """Safe to display. Never include response bodies, credentials or bank details."""


def sandbox_credentials():
    raise ProviderError("Offline edition has no provider credentials.")


def identifier(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", value):
        raise ProviderError("invalid provider identifier")
    return value


def wire_json(payload):
    if payload is None:
        return None
    if not isinstance(payload.get("transfer_amount"), Decimal):
        return json.dumps(payload)
    # Emit the exact JSON number without a binary float conversion.
    rest = dict(payload)
    amount = rest.pop("transfer_amount")
    if not amount.is_finite() or amount <= 0 or amount.as_tuple().exponent != -2:
        raise ProviderError("Invalid transfer amount precision.")
    return "{" + '"transfer_amount":' + format(amount, "f") + "," + json.dumps(rest)[1:]


class Airwallex:
    def __init__(self):
        self.token = None

    def _request(self, method, path, *, payload=None, credentials=None):
        headers = {"Content-Type": "application/json", "x-api-version": API_VERSION}
        if credentials:
            headers.update(credentials)
        elif self.token:
            headers["Authorization"] = "Bearer " + self.token
        else:
            raise ProviderError("sandbox login required")
        # HTTPSConnection neither follows redirects nor retries a POST.
        connection = offline.connection(HOST, timeout=15)
        try:
            connection.request(method, "/api/v1/" + path,
                               body=wire_json(payload), headers=headers)
            response = connection.getresponse()
            if not 200 <= response.status < 300:
                raise ProviderError(f"sandbox returned HTTP {response.status} for {path.split('?')[0]}")
            data = json.loads(response.read(), parse_float=Decimal)
            if not isinstance(data, dict):
                raise ProviderError("unexpected sandbox response")
            return data
        except (OSError, offline.HTTPException, ValueError) as exc:
            raise ProviderError(f"sandbox request did not complete ({type(exc).__name__})") from None
        finally:
            connection.close()

    def login(self):
        client_id, secret = sandbox_credentials()
        result = self._request("POST", "authentication/login",
                               credentials={"x-client-id": client_id, "x-api-key": secret})
        token = result.get("token")
        if not isinstance(token, str) or not token.strip():
            raise ProviderError("login returned no access token")
        self.token = token

    def _create_beneficiary(self, beneficiary):
        result = self._request("POST", "beneficiaries/create",
                               payload={"beneficiary": beneficiary, "transfer_methods": ["LOCAL"]})
        actual = result.get("beneficiary")
        bank = actual.get("bank_details") if isinstance(actual, dict) else None
        if not isinstance(bank, dict) or any(bank.get(k) != v for k, v in beneficiary["bank_details"].items()):
            raise ProviderError("sandbox beneficiary differs from the approved account")
        return identifier(result.get("id"))

    def submit(self, db, payment_id):
        row = db.sandbox_instruction(payment_id)
        if row["state"] != "prepared":
            raise WorkflowError("payment already claimed; reconcile the existing attempt")
        if (row["number"], row["beneficiary"], row["destination"], row["amount_minor"], row["currency"]) != (
                NUMBER, COMPANY, IBAN, AMOUNT_MINOR, "EUR"):
            raise WorkflowError("only the synthetic EUR feasibility instruction is supported")
        return self._submit_approved(db, row, lambda: None)

    def _submit_approved(self, db, row, revalidate):
        payment_id = row["id"]
        beneficiary = {
            "entity_type": "COMPANY", "company_name": row["beneficiary"],
            "address": {"country_code": "DE", "city": "Berlin", "postcode": "10115",
                        "street_address": "Teststrasse 7"},
            "bank_details": {"bank_country_code": "DE", "account_currency": "EUR",
                             "account_name": row["beneficiary"], "iban": row["destination"]},
        }
        contact_id = self._create_beneficiary(beneficiary)
        with db._write():
            revalidate()
            db.claim_sandbox_transfer(payment_id, contact_id)
        # Inline the immutable approved routing details. A saved contact can be edited remotely.
        payload = {"beneficiary": beneficiary, "request_id": row["idempotency_key"],
                   "transfer_amount": Decimal(row["amount_minor"]).scaleb(-2), "source_currency": "EUR",
                   "transfer_currency": "EUR", "transfer_method": "LOCAL",
                   "reason": "bill_payment", "reference": row["number"], "fee_paid_by":"PAYER"}
        try:
            result = self._request("POST", "transfers/create", payload=payload)
            self._observe(db, row, result)
        except ProviderError:
            db.mark_sandbox_uncertain(payment_id)
            raise

    @staticmethod
    def _observe(db, row, result):
        if not isinstance(result, dict) or result.get("request_id") != row["idempotency_key"]:
            raise ProviderError("provider request ID differs from the stored attempt")
        transfer_id = identifier(result.get("id"))
        if row["transfer_id"] not in (None, transfer_id):
            raise ProviderError("provider transfer ID mismatch")
        beneficiary = result.get("beneficiary")
        bank = beneficiary.get("bank_details") if isinstance(beneficiary, dict) else None
        if (not isinstance(bank, dict) or bank.get("iban") != row["destination"]
                or bank.get("account_name") != row["beneficiary"]
                or result.get("transfer_amount") != Decimal(row["amount_minor"]).scaleb(-2)
                or result.get("transfer_currency") != row["currency"] or result.get("reference") != row["number"]):
            raise ProviderError("provider transfer differs from the approved instruction")
        status = result.get("status")
        stamp = result.get("updated_at")
        try:
            observed = datetime.fromisoformat(stamp)
            if observed.tzinfo is None:
                raise ValueError
            updated_at = observed.astimezone(timezone.utc).isoformat(timespec="microseconds")
        except (TypeError, ValueError, OverflowError):
            raise ProviderError("missing or invalid provider update time") from None
        if not isinstance(status, str) or not re.fullmatch("[A-Z_]{1,40}", status):
            raise ProviderError("invalid provider status")
        short_ref = result.get("short_reference_id")
        if short_ref is not None:
            short_ref = identifier(short_ref)
            if row["short_reference_id"] not in (None, short_ref):
                raise ProviderError("provider short reference differs from the stored transfer")
        funding = result.get("funding")
        if funding is not None and not isinstance(funding, dict):
            raise ProviderError("invalid provider funding details")
        funding_status = funding.get("status") if funding else None
        if funding_status is not None and (
                not isinstance(funding_status, str) or not re.fullmatch("[A-Z_]{1,40}", funding_status)):
            raise ProviderError("invalid provider funding status")
        amounts=[]
        for field,currency_field in (("amount_beneficiary_receives","transfer_currency"),("fee_amount","fee_currency"),
                                     ("amount_payer_pays","source_currency")):
            value=result.get(field)
            if value is None:
                amounts.extend([None,None])
                continue
            currency=result.get(currency_field)
            if (type(value) not in (int,Decimal) or not isinstance(currency,str) or currency not in {"EUR","GBP","USD"}
                    or not Decimal(value).is_finite() or not 0<=value<=Decimal("92233720368547758.07")
                    or value*100!=int(value*100)):
                raise ProviderError("Invalid provider cost or currency.")
            amounts.extend([int(value*100),currency])
        with db._write() as conn:
            db.observe_sandbox_transfer(row["id"],transfer_id,status,short_ref or row["short_reference_id"],updated_at,funding_status)
            if any(a is not None for a in amounts):
                prior=conn.execute("SELECT beneficiary_minor,beneficiary_currency,fee_minor,fee_currency,payer_minor,payer_currency FROM transfer_cost_observations WHERE payment_id=? AND provider_time=? AND source='Provider lookup'",(row["id"],updated_at)).fetchone()
                if prior and any(a is not None and b is not None and a!=b for a,b in zip(amounts,prior)):
                    raise ProviderError("Provider cost conflicts with the retained observation.")
                merged=[a if a is not None else b for a,b in zip(amounts,prior or [None]*6)]
                if not prior or tuple(merged)!=tuple(prior):
                    conn.execute("INSERT OR REPLACE INTO transfer_cost_observations VALUES (?,?,?,?,?,?,?,?,?)",
                                 (row["id"],updated_at,*merged,"Provider lookup"))
                    db._record("payment",row["id"],"sandbox.cost_observed","sandbox",provider_time=updated_at)
        return status, funding_status

    def reconcile(self, db, payment_id):
        row = db.sandbox_instruction(payment_id)
        if not row["beneficiary_id"]:
            raise WorkflowError("no sandbox submission to reconcile")
        if row["transfer_id"]:
            result = self._request("GET", "transfers/" + identifier(row["transfer_id"]))
        else:
            query = urlencode({"request_id": row["idempotency_key"], "page": 0, "page_size": 2})
            page = self._request("GET", "transfers?" + query)
            items = page.get("items")
            if not isinstance(items, list) or len(items) != 1:
                raise ProviderError("lookup did not identify exactly one transfer; keep attempt open")
            result = items[0]
        observed = self._observe(db, row, result)
        stored = db.sandbox_instruction(payment_id)
        if observed != (stored["status"], stored["funding_status"]):
            raise ProviderError("provider statuses differ from the retained SQLite observation")
        return stored

    def simulate(self, db, payment_id, status):
        if status not in SIMULATIONS:
            raise WorkflowError("unsupported simulation status")
        row = self.reconcile(db, payment_id)
        payload = {"next_status": status}
        if status == "FAILED":
            payload["failure_type"] = "ACCOUNT_CLOSED"
        path = "simulation/transfers/" + identifier(row["transfer_id"]) + "/transition"
        result = self._request("POST", path, payload=payload)
        self._observe(db, row, result)
        return self.reconcile(db, payment_id)
