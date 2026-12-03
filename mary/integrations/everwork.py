"""Creator-operated business data from the local EverWork service."""
from __future__ import annotations

import base64
import csv
import io
import json
import os
from http.client import HTTPConnection, HTTPException
from urllib.parse import urlencode

DATA_ACTIONS = frozenset({"everwork.saved", "everwork.collect", "everwork.awards", "everwork.quotes"})
ACTIONS = DATA_ACTIONS | {"everwork.followup"}
_MAX_BYTES = 16 * 1024 * 1024


class EverWorkError(RuntimeError):
    def __init__(self, message: str, status: int = 503):
        super().__init__(message)
        self.status = status


def bridge_args(args):
    if not args:
        return {}
    if len(args) != 1 or not isinstance(args[0], dict):
        raise ValueError("Expected one EverWork form.")
    return args[0]


class EverWorkClient:
    def __init__(self, port: int, password: str):
        self.port = port
        credentials = base64.b64encode(f"everwork:{password}".encode()).decode("ascii")
        self._authorization = "Basic " + credentials

    @classmethod
    def configured(cls):
        port = os.getenv("MARY_EVERWORK_PORT", "")
        password = os.getenv("EVERWORK_ADMIN_PASSWORD", "")
        if not port.isdecimal() or not 1 <= int(port) <= 65535 or not password:
            raise EverWorkError("Start Mary's local EverWork launcher to connect this workspace.")
        return cls(int(port), password)

    def _request(self, method, path, data=None, *, csv_export=False, timeout=8):
        connection = HTTPConnection("127.0.0.1", self.port, timeout=timeout)
        headers = {"Authorization": self._authorization, "Accept": "text/csv" if csv_export else "application/json"}
        body = None
        if data is not None:
            body = json.dumps(data).encode()
            headers["Content-Type"] = "application/json"
        try:
            connection.request(method, "/api/admin/" + path, body, headers)
            response = connection.getresponse()
            raw = response.read(_MAX_BYTES + 1)
            if len(raw) > _MAX_BYTES:
                raise EverWorkError("The EverWork response is too large to load.", 413)
            if csv_export and response.status == 200:
                return response.status, raw.decode("utf-8-sig")
            payload = json.loads(raw)
            if not isinstance(payload, dict):
                raise ValueError("Expected an object")
            if response.status >= 300:
                raise EverWorkError(str(payload.get("error") or "EverWork could not complete the request.")[:400], response.status)
            return response.status, payload
        except (OSError, HTTPException) as error:
            raise EverWorkError("EverWork did not respond. Check that the local service is running and retry.") from error
        except (UnicodeError, ValueError) as error:
            raise EverWorkError("EverWork returned unreadable data.", 502) from error
        finally:
            connection.close()

    def saved(self):
        _, data = self._request("GET", "leads")
        return {"leads": data["leads"]}

    def collect(self, location, radius, category):
        _, search = self._request("POST", "leads/search", {
            "location": location, "radius": radius, "category": category,
        }, timeout=50)
        added = existing = skipped = 0
        for lead in search["leads"]:
            try:
                status, _ = self._request("POST", "leads", lead)
            except EverWorkError as error:
                if error.status != 400:
                    raise EverWorkError(
                        f"Collection stopped after {added} new saves. Run it again to finish. {error}", error.status
                    ) from error
                skipped += 1
                continue
            if status == 201:
                added += 1
            else:
                existing += 1
        return {"added": added, "existing": existing, "skipped": skipped, "found": len(search["leads"])}

    def awards(self, city):
        _, result = self._request("GET", "awards?" + urlencode({"city": city}), timeout=14)
        return {"awards": result["awards"]}

    def quotes(self):
        _, export = self._request("GET", "requests.csv", csv_export=True)
        quotes = []
        for row in csv.DictReader(io.StringIO(export, newline="")):
            quotes.append({
                "reference": row["Reference"], "city": row["City"], "company": row["Company"],
                "received": row["Received at (UTC)"], "estimate": row["Estimate (USD)"],
                "services": json.loads(row["Services"]),
            })
        return quotes

    def perform(self, action, values, command):
        if action == "everwork.collect":
            return self.collect(values.get("location"), values.get("radius", 5), values.get("category", "all"))
        if action == "everwork.saved":
            return self.saved()
        if action == "everwork.awards":
            return self.awards(values.get("city", ""))
        quotes = self.quotes()
        if action == "everwork.quotes":
            return {"quotes": quotes, "quote_port": self.port}
        if action != "everwork.followup":
            raise ValueError("Unknown EverWork action.")
        reference = values.get("reference")
        quote = next((row for row in quotes if row["reference"] == reference), None)
        if quote is None:
            raise EverWorkError("Select a saved EverWork quote.", 404)
        task = command.add(
            f"Review {quote['city']} cleaning estimate · ${quote['estimate']}",
            notes=f"EverWork quote {reference}", source_key="everwork:" + reference,
        )
        return {"created": task["created"], "task_id": task["id"]}
