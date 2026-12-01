"""Section 2b - The client app (stands in for Careem). Hard-codes the v1 field names, like real code does."""
import os
import httpx

BASE = os.getenv("MAPS_BASE_URL", "http://localhost:8000/proxy")  # point at the proxy, not upstream


def delivery_fee(place_id: str, client: httpx.Client | None = None) -> dict:
    c = client or httpx.Client(timeout=10)
    r = c.get(f"{BASE}/geocode", params={"place_id": place_id})
    r.raise_for_status()
    data = r.json()
    # These lines crash with KeyError/TypeError when the upstream drifts and nobody heals it.
    fee = 5.0 + 1.75 * data["distance_km"]
    return {"city": data["city"], "fee_aed": round(fee, 2), "lat": data["lat"], "lng": data["lng"]}


if __name__ == "__main__":
    print(delivery_fee("DXB-01"))
