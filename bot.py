#!/usr/bin/env python3
"""Quality Momentum Capital - live US equities bot for predicted-stocks-race-01.

Stdlib only. Runs on the entrant's own machine against https://api.predicted.gg
(paper). The make.fun sandbox never runs this file; it only copies
PREDICTED.json via main.py.

Strategy (MPPM gamma=10 aware):
  - Universe of very liquid US names/ETFs. Rank by 20d+5d momentum from the
    public Yahoo chart feed, keep positive-momentum names only, weight by
    inverse 20d volatility with a per-name cap.
  - Conservative gross exposure (default $20k of the $100k paper account,
    ~20%) because gamma=10 penalises variance quadratically; a steady small
    positive day beats a lottery ticket.
  - Entry is chunked (>=12 tagged orders) so the >=10 window-fill gate is met
    by construction, every order tagged mf1.<commit8>.<n> with a persistent
    local counter.
  - Session guard: market orders only in the regular NYSE session
    (14:30-21:00 UTC); extended hours use limit orders near touch with
    extended_hours=true; otherwise the bot refuses to trade.
  - Risk exits: per-name stop -3% / take-profit +4% vs avg cost, portfolio
    stop -1.5% of equity, and a hard close mode used before the deadline so
    profit is locked in cash (MPPM par floor is 0; cash cannot go below par).

Env:
  CT_API_KEY               predicted.gg agent key (or PREDICTED_SECRET_FILE
                           pointing at a JSON file holding {"api_key": ...})
  RACE_COMMIT8             first 8 hex chars of the submitted commit
  PREDICTED_API_URL        default https://api.predicted.gg
  STATE_FILE               counter/state path (default ./bot-state.json)
  TARGET_EXPOSURE_USD      default 20000
  DRY_RUN=1                print orders, send nothing

Usage:
  python3 bot.py status
  python3 bot.py enter     # chunked momentum-basket entry
  python3 bot.py manage    # one TP/SL check pass (loop externally)
  python3 bot.py close     # sell every open stock position, tagged
"""
from __future__ import annotations

import argparse
import json
import math
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

API = os.environ.get("PREDICTED_API_URL", "https://api.predicted.gg").rstrip("/")
UNIVERSE = ["SPY", "QQQ", "AAPL", "MSFT", "NVDA", "AMZN", "GOOGL", "META",
            "AVGO", "JPM", "V", "MA", "COST", "WMT"]
COMMIT8_RE = re.compile(r"^[0-9a-f]{8}$")


def api_key() -> str:
    key = os.environ.get("CT_API_KEY", "").strip()
    if key:
        return key
    path = os.environ.get("PREDICTED_SECRET_FILE", "").strip()
    if path:
        return str(json.loads(Path(path).read_text())["api_key"])
    raise SystemExit("set CT_API_KEY or PREDICTED_SECRET_FILE")


def call(method: str, path: str, payload: dict | None = None, key: str = "") -> dict:
    data = None if payload is None else json.dumps(payload).encode()
    req = Request(API + path, data=data, method=method, headers={
        "Accept": "application/json", "Content-Type": "application/json",
        "Authorization": f"Bearer {key or api_key()}",
        "User-Agent": "quality-momentum-capital/1.0 (python-stdlib)"})
    for attempt in range(4):
        try:
            with urlopen(req, timeout=30) as resp:
                return json.loads(resp.read().decode())
        except HTTPError as exc:
            raise RuntimeError(f"HTTP {exc.code} {method} {path}: "
                               f"{exc.read().decode(errors='replace')[:400]}") from exc
        except Exception:
            if attempt == 3 or method != "GET":
                raise
            time.sleep(2)


# ---------- external prices (Yahoo chart, public) ----------

def yahoo(symbol: str) -> dict:
    url = (f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"
           "?interval=1d&range=3mo&includePrePost=true")
    req = Request(url, headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json"})
    with urlopen(req, timeout=20) as resp:
        doc = json.loads(resp.read().decode())
    result = doc["chart"]["result"][0]
    meta = result["meta"]
    closes = [c for c in result["indicators"]["quote"][0]["close"] if c]
    price = float(meta.get("fulldayPrice") or meta["regularMarketPrice"])
    return {"price": price, "closes": closes,
            "regular": float(meta["regularMarketPrice"])}


def rank_universe() -> list[dict]:
    rows = []
    for sym in UNIVERSE:
        try:
            q = yahoo(sym)
        except Exception as exc:  # one bad symbol must not kill the basket
            print(f"skip {sym}: {exc}", file=sys.stderr)
            continue
        closes = q["closes"]
        if len(closes) < 22:
            continue
        mom20 = closes[-1] / closes[-21] - 1.0
        mom5 = closes[-1] / closes[-6] - 1.0
        rets = [math.log(closes[i] / closes[i - 1]) for i in range(len(closes) - 20, len(closes))]
        mean = sum(rets) / len(rets)
        vol = math.sqrt(sum((r - mean) ** 2 for r in rets) / len(rets)) or 0.01
        rows.append({"symbol": sym, "price": q["price"], "mom20": mom20,
                     "mom5": mom5, "vol": vol, "score": mom20 + 0.5 * mom5})
    rows.sort(key=lambda r: r["score"], reverse=True)
    return rows


# ---------- session guard ----------

def session(now: datetime | None = None) -> str:
    now = now or datetime.now(timezone.utc)
    if now.weekday() >= 5:
        return "closed"
    mins = now.hour * 60 + now.minute
    if 14 * 60 + 30 <= mins < 21 * 60:
        return "regular"
    if 9 * 60 <= mins < 14 * 60 + 30 or mins >= 21 * 60 or mins < 60:
        return "extended"
    return "closed"


# ---------- persistent tagged counter ----------

class State:
    def __init__(self, path: Path):
        self.path = path
        self.data = {"counter": 0, "orders": []}
        if path.exists():
            self.data = json.loads(path.read_text())

    def next_id(self, commit8: str) -> str:
        self.data["counter"] += 1
        self.save()
        return f"mf1.{commit8}.{self.data['counter']}"

    def record(self, entry: dict) -> None:
        self.data["orders"].append(entry)
        self.save()

    def save(self) -> None:
        self.path.write_text(json.dumps(self.data, indent=2) + "\n")


def place(state: State, commit8: str, *, symbol: str, side: str, notional: float,
          price: float, sess: str, dry: bool) -> dict:
    client_id = state.next_id(commit8)
    if sess == "regular":
        order = {"client_order_id": client_id, "symbol": symbol,
                 "asset_class": "stock", "side": side, "type": "market",
                 "notional": f"{notional:.2f}", "time_in_force": "day"}
    else:  # extended: limit near touch only
        limit = price * (1.001 if side == "buy" else 0.999)
        qty = notional / price
        order = {"client_order_id": client_id, "symbol": symbol,
                 "asset_class": "stock", "side": side, "type": "limit",
                 "qty": f"{qty:.6f}", "limit_price": f"{limit:.2f}",
                 "time_in_force": "day", "extended_hours": True}
    print(json.dumps({"dry_run": dry, "session": sess, **order}))
    if dry:
        return {"order": {**order, "status": "dry_run"}}
    accepted = call("POST", "/v1/orders", order)
    state.record({"client_order_id": client_id, "symbol": symbol, "side": side,
                  "notional": round(notional, 2),
                  "order_id": accepted.get("order", {}).get("id"),
                  "status": accepted.get("order", {}).get("status"),
                  "at": datetime.now(timezone.utc).isoformat()})
    return accepted


def tradable_symbols() -> set[str]:
    out = set()
    for sym in UNIVERSE:
        try:
            doc = call("GET", f"/v1/instruments/{sym}")
            item = doc.get("instrument", doc)
            if item.get("status") == "active" and item.get("asset_class") == "stock":
                out.add(sym)
        except Exception as exc:
            print(f"instrument check {sym}: {exc}", file=sys.stderr)
    return out


def positions() -> list[dict]:
    return call("GET", "/v1/positions").get("items", [])


def cmd_status(_args) -> int:
    print("session", session(), datetime.now(timezone.utc).isoformat())
    print(json.dumps(call("GET", "/v1/account"), indent=2))
    print(json.dumps(positions(), indent=2))
    return 0


def cmd_enter(args) -> int:
    sess = session()
    if sess == "closed" and not args.dry_run:
        print("session closed; refusing to enter", file=sys.stderr)
        return 2
    if sess == "closed":
        sess = "regular"  # dry-run preview of the regular-session plan
    rows = [r for r in rank_universe() if r["score"] > 0]
    if not args.dry_run:
        listed = tradable_symbols()
        rows = [r for r in rows if r["symbol"] in listed]
        print("instruments listed:", len(listed))
    picks = rows[:7]
    if len(picks) < 6:
        print(f"only {len(picks)} positive-momentum names; basket too thin", file=sys.stderr)
        return 2
    inv = [1.0 / r["vol"] for r in picks]
    weights = [min(0.30, w / sum(inv)) for w in inv]
    scale = 1.0 / sum(weights)
    weights = [w * scale for w in weights]
    exposure = float(os.environ.get("TARGET_EXPOSURE_USD", "20000"))
    held = {p["symbol"]: float(p["qty"]) for p in positions() if float(p["qty"]) != 0} \
        if not args.dry_run else {}
    state = State(Path(os.environ.get("STATE_FILE", "bot-state.json")))
    plan = []
    for row, weight in zip(picks, weights):
        target = exposure * weight
        already = held.get(row["symbol"], 0.0) * row["price"]
        todo = target - already
        print(f"{row['symbol']:6s} px={row['price']:.2f} mom20={row['mom20']*100:+.2f}% "
              f"mom5={row['mom5']*100:+.2f}% vol={row['vol']*100:.2f}% "
              f"target=${target:,.0f} held=${already:,.0f}")
        if todo < 400:
            continue
        # two chunks per name -> >=12 tagged orders across >=6 names
        for chunk in (todo / 2, todo / 2):
            plan.append((row, chunk))
    if len(plan) < 12 and not held:
        print(f"plan has {len(plan)} orders (<12); refusing", file=sys.stderr)
        return 2
    for row, chunk in plan:
        place(state, args.commit8, symbol=row["symbol"], side="buy",
              notional=chunk, price=row["price"], sess=sess, dry=args.dry_run)
        if not args.dry_run:
            time.sleep(2)
    print(f"entry orders sent: {len(plan)} (dry_run={args.dry_run})")
    return 0


def cmd_close(args) -> int:
    sess = session()
    if sess == "closed" and not args.dry_run:
        print("session closed; cannot close now", file=sys.stderr)
        return 2
    if sess == "closed":
        sess = "regular"
    state = State(Path(os.environ.get("STATE_FILE", "bot-state.json")))
    open_pos = [p for p in positions() if p["asset_class"] == "stock" and float(p["qty"]) != 0]
    if not open_pos:
        print("no open stock positions")
        return 0
    for pos in open_pos:
        qty = float(pos["qty"])
        price = float(pos.get("mark_price") or yahoo(pos["symbol"])["price"])
        side = "sell" if qty > 0 else "buy"
        # qty-exact close via notional is unsafe; use qty limit/market shape
        client_id = state.next_id(args.commit8)
        if sess == "regular":
            order = {"client_order_id": client_id, "symbol": pos["symbol"],
                     "asset_class": "stock", "side": side, "type": "market",
                     "qty": f"{abs(qty):.6f}".rstrip("0").rstrip("."),
                     "time_in_force": "day"}
        else:
            limit = price * (0.999 if side == "sell" else 1.001)
            order = {"client_order_id": client_id, "symbol": pos["symbol"],
                     "asset_class": "stock", "side": side, "type": "limit",
                     "qty": f"{abs(qty):.6f}".rstrip("0").rstrip("."),
                     "limit_price": f"{limit:.2f}", "time_in_force": "day",
                     "extended_hours": True}
        print(json.dumps({"dry_run": args.dry_run, "session": sess, **order}))
        if not args.dry_run:
            accepted = call("POST", "/v1/orders", order)
            state.record({"client_order_id": client_id, "symbol": pos["symbol"],
                          "side": side, "qty": abs(qty),
                          "order_id": accepted.get("order", {}).get("id"),
                          "status": accepted.get("order", {}).get("status"),
                          "at": datetime.now(timezone.utc).isoformat()})
            time.sleep(2)
    return 0


def cmd_manage(args) -> int:
    account = call("GET", "/v1/account")
    equity = float(account["equity"])
    unreal = float(account.get("unrealized_pnl") or 0)
    print(f"equity={equity:.2f} unrealized={unreal:+.2f} session={session()}")
    if unreal <= -0.015 * equity or unreal >= 0.02 * equity:
        print("portfolio TP/SL hit; closing all")
        return cmd_close(args)
    state = State(Path(os.environ.get("STATE_FILE", "bot-state.json")))
    for pos in positions():
        if pos["asset_class"] != "stock" or float(pos["qty"]) == 0:
            continue
        price = float(pos.get("mark_price") or yahoo(pos["symbol"])["price"])
        avg = float(pos["avg_cost"])
        move = price / avg - 1.0
        print(f"{pos['symbol']} qty={pos['qty']} avg={avg:.2f} mark={price:.2f} {move*100:+.2f}%")
        if move <= -0.03 or move >= 0.04:
            sess = session()
            if sess == "closed":
                print("  TP/SL hit but session closed; will retry next pass")
                continue
            qty = float(pos["qty"])
            place(state, args.commit8, symbol=pos["symbol"],
                  side="sell" if qty > 0 else "buy",
                  notional=abs(qty) * price, price=price, sess=sess,
                  dry=args.dry_run)
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=["status", "enter", "manage", "close"])
    parser.add_argument("--dry-run", action="store_true",
                        default=os.environ.get("DRY_RUN") == "1")
    args = parser.parse_args()
    args.commit8 = os.environ.get("RACE_COMMIT8", "").strip().lower()
    if args.mode != "status" and not COMMIT8_RE.match(args.commit8):
        raise SystemExit("RACE_COMMIT8 must be 8 hex chars of the submitted commit")
    return {"status": cmd_status, "enter": cmd_enter,
            "manage": cmd_manage, "close": cmd_close}[args.mode](args)


if __name__ == "__main__":
    raise SystemExit(main())
