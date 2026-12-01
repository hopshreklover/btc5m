"""Can the 1-hour Up/Down markets be paired with the 15m/5m markets that end with them?

Prints, for recent hours, whether a 1h market exists under the usual slug, how it
says it resolves, its starting/final prices, and those of the 15m and 5m markets
ending at the same moment. Pairing only works if they settle on the same price.

  python research/hourly_check.py [COIN] [HOURS]
"""
import json
import sys
import time

sys.path.insert(0, ".")
from btc5m.history import GAMMA, _get_json


def event(slug):
    try:
        payload = _get_json(GAMMA.format(slug=slug), 2)
    except Exception as exc:  # noqa: BLE001
        return None, repr(exc)
    ev = payload[0] if isinstance(payload, list) and payload else None
    return ev, None


if __name__ == "__main__":
    coin = sys.argv[1] if len(sys.argv) > 1 else "btc"
    hours = int(sys.argv[2]) if len(sys.argv) > 2 else 6
    now = int(time.time())
    shown_rules = False
    for k in range(2, 2 + hours):
        h = now // 3600 * 3600 - k * 3600
        ev, err = event(f"{coin}-updown-1h-{h}")
        if ev is None:
            print(f"{time.strftime('%m-%d %H:%M', time.gmtime(h))} 1h: not found {err or ''}")
            continue
        m = (ev.get("markets") or [{}])[0]
        meta = ev.get("eventMetadata") or {}
        if not shown_rules:
            shown_rules = True
            print("slug:", ev.get("slug"))
            print("rules:", (m.get("description") or "")[:500].replace("\n", " "))
            print("resolutionSource:", m.get("resolutionSource"), "| config:", m.get("cryptoMarketConfig"))
        e15, _ = event(f"{coin}-updown-15m-{h + 2700}")
        e5, _ = event(f"{coin}-updown-5m-{h + 3300}")
        m15 = (e15 or {}).get("eventMetadata") or {}
        m5 = (e5 or {}).get("eventMetadata") or {}
        print(f"{time.strftime('%m-%d %H:%M', time.gmtime(h))} 1h start {meta.get('priceToBeat')} "
              f"final {meta.get('finalPrice')} | 15m final {m15.get('finalPrice')} | "
              f"5m final {m5.get('finalPrice')} | outcomes {m.get('outcomePrices')}")
    _ = json
