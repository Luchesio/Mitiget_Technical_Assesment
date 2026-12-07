"""Live demo: two people click at the same moment – exactly one wins, the other gets 409.

Run against a running server that has the demo data (``python manage.py seed_demo``)::

    python scripts/race_demo.py
    python scripts/race_demo.py --base-url http://127.0.0.1:8000 --rounds 5

Each round builds a fresh finding through the public API, then fires two requests at
exactly the same instant (a thread barrier releases both together) for three scenarios:

  A. two auditors both click "verify"
  B. an auditor clicks "verify" while a second auditor, on a stale page, clicks "reopen"
  C. on a verified finding, an auditor clicks "reopen" while the audit admin clicks "close"
"""

from __future__ import annotations

import argparse
import sys
import threading
from datetime import date, timedelta

import httpx

PASSWORD = "Passw0rd!"


class Api:
    def __init__(self, base: str, username: str):
        self.username = username
        self.client = httpx.Client(base_url=f"{base.rstrip('/')}/api/v1", timeout=30)
        r = self.client.post("/auth/token/", json={"username": username, "password": PASSWORD})
        if r.status_code != 200:
            sys.exit(f"Login failed for {username}: {r.text}\nDid you run `python manage.py seed_demo`?")
        self.client.headers["Authorization"] = f"Bearer {r.json()['access']}"

    def get(self, url, **kw):
        r = self.client.get(url, **kw)
        r.raise_for_status()
        return r.json()

    def post(self, url, json=None, expect=(200, 201)):
        r = self.client.post(url, json=json)
        if r.status_code not in expect:
            sys.exit(f"{self.username} POST {url} -> {r.status_code}: {r.text}")
        return r.json()


def prepare_finding(ada: Api, admin: Api, head: Api, chioma: Api, title: str) -> dict:
    """draft → open → management_response → action_in_progress, with one completed action."""
    dept = ada.get("/org-nodes/", params={"node_type": "department", "search": "Payments"})["results"][0]
    f = ada.post(
        "/findings/", {"department": dept["id"], "title": title, "description": "Race demo", "severity": "moderate"}
    )
    f = ada.post(f"/findings/{f['id']}/transition/", {"action": "open", "version": f["version"]})
    f = admin.post(f"/findings/{f['id']}/transition/", {"action": "request_response", "version": f["version"]})
    chioma_id = chioma.get("/auth/me/")["id"]
    action = head.post(
        f"/findings/{f['id']}/actions/",
        {"title": "Fix it", "owner": chioma_id, "due_date": (date.today() + timedelta(days=10)).isoformat()},
    )
    f = head.get(f"/findings/{f['id']}/")
    f = head.post(f"/findings/{f['id']}/transition/", {"action": "start_actions", "version": f["version"]})
    chioma.post(f"/corrective-actions/{action['id']}/complete/", {"completion_note": "Done, evidence REF-1"})
    return ada.get(f"/findings/{f['id']}/")


def race(label: str, finding_id: str, calls: list[tuple[Api, dict]]) -> bool:
    barrier = threading.Barrier(len(calls))
    results: list[tuple[str, dict, int, dict]] = [None] * len(calls)  # type: ignore[list-item]

    def worker(i: int, api: Api, body: dict):
        barrier.wait()  # release all requests at the same instant
        r = api.client.post(f"/findings/{finding_id}/transition/", json=body)
        results[i] = (api.username, body, r.status_code, r.json())

    threads = [threading.Thread(target=worker, args=(i, api, body)) for i, (api, body) in enumerate(calls)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    print(f"\n  {label}")
    for username, body, code, payload in results:
        outcome = f"-> {payload['state']} (v{payload['version']})" if code == 200 else f"-> {payload['error']['code']}"
        print(f"    {username:<14} {body['action']:<8} v{body['version']}  HTTP {code} {outcome}")
    wins = sum(1 for r in results if r[2] == 200)
    conflicts = sum(1 for r in results if r[2] == 409)
    ok = wins == 1 and conflicts == len(calls) - 1
    print(f"    {'PASS' if ok else 'FAIL'}: {wins} succeeded, {conflicts} got 409 Conflict")
    return ok


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    parser.add_argument("--rounds", type=int, default=1)
    args = parser.parse_args()

    ada, tunde = Api(args.base_url, "auditor.ada"), Api(args.base_url, "auditor.tunde")
    admin, head, chioma = (
        Api(args.base_url, "audit.admin"),
        Api(args.base_url, "head.payments"),
        Api(args.base_url, "officer.chioma"),
    )

    all_ok = True
    for n in range(1, args.rounds + 1):
        print(f"\n=== Round {n} ===")
        f = prepare_finding(ada, admin, head, chioma, f"Race demo A{n}")
        v = f["version"]
        all_ok &= race(
            "A. Two auditors click VERIFY at the same moment",
            f["id"],
            [(ada, {"action": "verify", "version": v}), (tunde, {"action": "verify", "version": v})],
        )

        f = prepare_finding(ada, admin, head, chioma, f"Race demo B{n}")
        v = f["version"]
        all_ok &= race(
            "B. VERIFY vs REOPEN from a stale page (without versions, both could succeed)",
            f["id"],
            [
                (ada, {"action": "verify", "version": v}),
                (tunde, {"action": "reopen", "version": v, "reason": "Evidence looks incomplete"}),
            ],
        )

        verified = ada.get(f"/findings/{f['id']}/")
        v = verified["version"]
        all_ok &= race(
            "C. On a verified finding: auditor REOPENs while audit admin CLOSEs",
            f["id"],
            [
                (tunde, {"action": "reopen", "version": v, "reason": "Sample re-test failed"}),
                (admin, {"action": "close", "version": v}),
            ],
        )

    print("\nAll races behaved correctly." if all_ok else "\nSome races did not behave as expected!")
    sys.exit(0 if all_ok else 1)


if __name__ == "__main__":
    main()
